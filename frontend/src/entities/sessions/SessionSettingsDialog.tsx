import { ChatVisibilityFields } from '../settings/ChatVisibilityFields';
import { useVisibilityDraft } from './chatVisibility';
import { SettingFieldRow } from '../settings/SettingFieldRow';
import { formatTimestamp, orEmpty, ResourceStatus, useAction, useResource } from '#board-ui';
import { Button, Divider, Flex, Input, InputNumber, Modal, Typography } from 'antd';
import { Fragment, useEffect, useState, type ComponentProps, type ReactNode } from 'react';
import { wantsBackground } from '../../app/router';
import { settingHelp, settingsTabs, useSettingsFields } from '../settings/SettingsControls';
import * as defaults from '../settings/model';
import type { ManagerPolicy, NativeSpawnMode } from '../settings/model';
import { NativeAutoCompactControl } from '../settings/NativeAutoCompactControl';
import {
  type NativeAutoCompact,
  type NativeAutoCompactDraft,
  validNativeAutoCompact,
} from '../settings/nativeAgentSettings';
import { useOptionalBoard } from './board';
import * as cells from './cells';
import { formatTokens } from './format';
import { SessionRuntime } from './PromptInspector';
import { StartedByLink } from './SessionLink';
import * as api from './model';
import type { SessionRow, SessionRole } from './model';
import {
  SETTING_FIELDS,
  changedSettingKeys,
  parseCompactLimit,
  type SessionSettingKey,
  type SessionSettingsDraft,
} from './sessionSettings';
import {
  SESSION_SECTION_META,
  visibleSessionSections,
  type SessionSettingsSection,
} from './sessionSettingsSections';

const isManagerPolicy = (key: SessionSettingKey): key is ManagerPolicy =>
  defaults.MANAGER_POLICIES.some(({ field }) => field === key);
function useDefaults<T>(fetcher: (signal: AbortSignal) => Promise<T>, enabled = true) {
  const resource = useResource<T>();
  const { load } = resource;
  useEffect(() => {
    if (!enabled) return;
    const start = setTimeout(() => void load(fetcher), 0);
    return () => clearTimeout(start);
  }, [enabled, load, fetcher]);
  return resource;
}

const options = (labels: Record<string, string>) =>
  Object.entries(labels).map(([value, label]) => ({ value, label }));
const limits = options({ inherit: 'Use board default', off: 'Off', custom: 'Custom limit' });
type CompactMode = 'inherit' | 'off' | 'custom';

type OtherSettingsDraft = Omit<SessionSettingsDraft, 'native_auto_compact'>;
type AppliedSettings = Partial<
  OtherSettingsDraft & { native_auto_compact: NativeAutoCompact | null }
>;

function currentSettings(session: SessionRow): OtherSettingsDraft {
  const fields = Object.values(SETTING_FIELDS)
    .flat()
    .filter((field) => field !== 'native_auto_compact');
  return Object.fromEntries(
    fields.map((field) => [field, session[field] ?? null]),
  ) as OtherSettingsDraft;
}

/** Show how the current context compares with the selected compact limit. */
function LimitStatus({ session, limit }: { session: SessionRow; limit: number | null }) {
  const used = session.context?.used ?? null;
  const window = session.context?.window ?? null;
  const tooOld = session.auto_compact_ready === false;
  return (
    <>
      <Text>Context now: {used === null ? 'unknown' : amount(used, window)}</Text>
      {limit !== null && limit > 0 && used !== null && (
        <Text type={used >= limit ? 'warning' : 'success'}>
          {used >= limit
            ? `Already past the limit by ${amount(used - limit, window)}. ${tooOld ? '' : 'It compacts at the next idle point, which can be right after Save.'}`
            : `Not past the limit: ${amount(limit - used, window)} left.`}
        </Text>
      )}
      {tooOld && limit !== 0 && (
        <Text type="warning">
          This session&apos;s runner is too old for automatic compact. Reload the session first.
        </Text>
      )}
    </>
  );
}

function percentOf(tokens: number, window: number): number {
  return Math.round((tokens / window) * 1000) / 10;
}

function amount(tokens: number, window: number | null): string {
  const count = `${formatTokens(tokens)} tokens`;
  return window ? `${percentOf(tokens, window)}% (${count})` : count;
}

function boardMode(on: boolean | undefined, detail?: string): string {
  if (on === undefined) return '…';
  if (!on) return 'Off';
  return detail ? `On, ${detail}` : 'On';
}

type Toggle = {
  [K in keyof OtherSettingsDraft]: OtherSettingsDraft[K] extends boolean | null ? K : never;
}[keyof OtherSettingsDraft];
type ToggleKey = {
  [K in SessionSettingKey]: (typeof SETTING_FIELDS)[K][0] extends Toggle ? K : never;
}[SessionSettingKey];
const sessionLabels: Partial<Record<Toggle, string>> = {
  auto_continue: 'Automatic continue',
  auto_reload: 'Automatic reload',
  auto_hibernate: 'Automatic hibernate',
  new_message_alert: 'New message alerts',
};
type Request = (signal: AbortSignal) => Promise<AppliedSettings>;
type NumericKey = ToggleKey | 'draft_wait';
type NumericField = Exclude<(typeof SETTING_FIELDS)[NumericKey][number], Toggle>;
const { Text, Title } = Typography;

const inherit = (label: string) => ({ value: 'inherit', label: 'Board default (' + label + ')' });
/** Keep drafts across tabs and retry only failed settings. */
export function SessionSettingsDialog({
  session,
  nativeSpawnDefault,
  initialSection = 'all',
  refresh,
  onClose,
}: {
  session: SessionRow;
  nativeSpawnDefault?: NativeSpawnMode;
  initialSection?: SessionSettingsSection;
  refresh: () => Promise<unknown>;
  onClose: () => void;
}) {
  const descriptors = useSettingsFields();
  const { labels, guardrails, pauseFields, number, policy } = descriptors;
  const act = useAction();
  const {
    driver,
    name,
    usage_pause: pause,
    auto_reload_last: lastReload,
    auto_reload_status: reload,
    auto_hibernate_status: hibernate,
    cold_cache_status: cold,
  } = session;
  const sdk = session.kind !== 'screen';
  const supportsNativeCompact = sdk && api.can(session, 'native_auto_compact');
  const nativeSettings = useDefaults(defaults.fetchNativeAgentSettings, supportsNativeCompact);
  const driverSettings = nativeSettings.data?.drivers[driver];
  const nativeOptions = driverSettings?.auto_compact_options ?? null;
  const nativeBoardPolicy = driverSettings?.auto_compact;
  const currentNative = session.native_auto_compact ?? null;
  const nativeInitial = { driver, saved: currentNative, draft: currentNative };
  const [nativeOverride, setNativeOverride] = useState<{
    driver: string;
    saved: NativeAutoCompact | null;
    draft: NativeAutoCompactDraft | null;
  }>(nativeInitial);
  if (nativeOverride.driver !== driver) {
    setNativeOverride(nativeInitial);
  }
  const [baseline, setBaseline] = useState(() => currentSettings(session));
  const [overrides, setOverrides] = useState(baseline);
  const liveSpawn = session.native_spawn ?? null;
  const [lastSpawn, setLastSpawn] = useState(liveSpawn);
  if (lastSpawn !== liveSpawn) {
    setLastSpawn(liveSpawn);
    setBaseline({ ...baseline, native_spawn: liveSpawn });
    if (overrides.native_spawn === baseline.native_spawn) {
      setOverrides({ ...overrides, native_spawn: liveSpawn });
    }
  }
  const initialLimit = overrides.compact_context_tokens;
  const [compactMode, setCompactMode] = useState<CompactMode>(
    initialLimit === null ? 'inherit' : initialLimit === 0 ? 'off' : 'custom',
  );
  const [compactText, setCompactText] = useState<string | null>(null);
  // Keep the meaning of percentages stable if a poll updates the context window.
  const [contextWindow] = useState(session.context?.window ?? null);
  const board = useDefaults(defaults.fetchSettings).data;
  const codebaseMemoryAvailable = useOptionalBoard()?.board.data?.codebase_memory_available;

  const compact = sdk && api.can(session, 'compact_clear');
  const visibleSections = visibleSessionSections(
    {
      sdk,
      manager: sdk && overrides.role === 'manager',
      nativeSpawn: sdk && api.can(session, 'native_spawn'),
      compact,
      nativeAutoCompact: supportsNativeCompact,
    },
    descriptors.sectionFor,
  );
  const [activeSection, setActiveSection] = useState<SessionSettingsSection>(initialSection);
  const current = visibleSections.find((section) => section.id === activeSection);
  const effectiveSection = current?.id ?? 'all';
  const parsedLimit =
    compactText === null ? initialLimit || null : parseCompactLimit(compactText, contextWindow);
  const customLimit = number('compact_context_tokens').valid(parsedLimit) ? parsedLimit : null;
  const boardLimit = board?.compact_context_tokens ?? null;
  const selectedLimit = compactMode === 'inherit' ? null : compactMode === 'off' ? 0 : customLimit;
  const nativeDraft = nativeOverride.draft;
  const nativePolicy =
    nativeDraft && nativeOptions && validNativeAutoCompact(nativeDraft, nativeOptions)
      ? nativeDraft
      : null;
  const draft = {
    ...overrides,
    compact_context_tokens: selectedLimit,
    native_auto_compact: nativeDraft,
  };

  const allKeys = visibleSections.flatMap((section) => section.keys);

  const dirty = changedSettingKeys(
    { ...baseline, native_auto_compact: nativeOverride.saved },
    draft,
  ).filter(
    (key) => allKeys.includes(key) && (key !== 'native_auto_compact' || nativeOptions !== null),
  );
  const actionKey = `session-settings:${name}`;
  const settingKey = (key: SessionSettingKey) =>
    key === 'native_auto_compact' ? `${actionKey}:${key}:${driver}` : `${actionKey}:${key}`;
  const pending = act.pending(actionKey);
  const valid =
    (draft.draft_wait_seconds === null ||
      number('draft_wait_seconds').valid(draft.draft_wait_seconds)) &&
    (!compact || compactMode !== 'custom' || customLimit !== null) &&
    (!dirty.includes('native_auto_compact') || nativeDraft === null || nativePolicy !== null) &&
    allKeys.every((key) => {
      const [, ...numbers] = SETTING_FIELDS[key];
      return numbers.every((field) => draft[field] === null || number(field).valid(draft[field]));
    });
  const visibility = useVisibilityDraft(name);
  const canSave = valid && (dirty.length > 0 || visibility.dirty) && !pending;

  const edit = (key: SessionSettingKey, changes: Partial<OtherSettingsDraft>) => {
    setOverrides((previous) => ({ ...previous, ...changes }));
    act.clearError(settingKey(key));
  };
  const errorOf = (key: SessionSettingKey) => act.error(settingKey(key));

  async function save() {
    if (!canSave) return;

    const failed = new Set(dirty);
    let refreshNeeded = false;
    const saveField = async (key: SessionSettingKey) => {
      const { save, label } = field(key);
      const entry = await act.run(settingKey(key), save, {
        name: 'Save ' + label.toLowerCase(),
        target: name,
        timeoutMs: 15000,
        inlineError: true,
        success: null,
      });
      if (entry.status === 'unknown') refreshNeeded = true;
      if (entry.status !== 'ok') return;
      refreshNeeded = true;
      failed.delete(key);
      const { native_auto_compact, ...changes } = entry.value;
      if (native_auto_compact === undefined)
        setBaseline((previous) => ({ ...previous, ...changes }));
      else
        setNativeOverride((previous) =>
          previous.driver === driver
            ? { ...previous, saved: native_auto_compact, draft: native_auto_compact }
            : previous,
        );
    };
    const result = await act.run(
      actionKey,
      async () => {
        // Role must be applied before newly enabled manager policies.
        if (failed.has('role')) await saveField('role');
        const remaining = dirty.filter(
          (key) => key !== 'role' && (!failed.has('role') || !isManagerPolicy(key)),
        );
        await Promise.all(remaining.map(saveField));
        if (current && [...failed].some((key) => !current.keys.includes(key)))
          setActiveSection('all');
        if (!failed.size && visibility.dirty) visibility.save();
        return !failed.size;
      },
      {
        name: 'Save session settings',
        target: name,
        success: (saved) => (saved ? `Settings saved for ${name}` : ''),
        refresh: async () => {
          if (refreshNeeded) await refresh();
        },
      },
    );
    if (result.status === 'ok' && result.value) onClose();
  }

  const planText = api.continuePlanText(session.continue_plan ?? null, new Date());
  const shownCompact =
    compactText ??
    (initialLimit
      ? String(contextWindow ? percentOf(initialLimit, contextWindow) : initialLimit)
      : '');

  const enter = () => void save();
  const invalidLimit = compactText && customLimit === null;
  const compactLabel = contextWindow
    ? 'Automatic compact percent of context'
    : 'Automatic compact context tokens';
  const numberInput = (key: NumericKey, field: NumericField) => {
    const { props, fallback } = number(field);
    const hibernate = key === 'hibernate';
    const submit = field === 'continue_week_left_pct' || key === 'message_alert';
    const placeholder = board?.[field] ?? (submit ? undefined : fallback);
    return (
      <InputNumber<number>
        {...props}
        aria-label={hibernate ? 'Idle minutes override' : props['aria-label']}
        placeholder={placeholder === undefined ? undefined : String(placeholder)}
        value={draft[field]}
        disabled={pending}
        onChange={(value) => edit(key, { [field]: value })}
        onPressEnter={submit ? enter : undefined}
      />
    );
  };

  type Row = ComponentProps<typeof SettingFieldRow<string>>;
  type Control = Row['control'];
  type Field = {
    label: string;
    save: Request;
    control: Control;
    inputs?: Row['inputs'];
    extra?: ReactNode;
  };
  type Options = { value: string | number; label: string }[];
  const radio = (
    value: string | null,
    options: Options,
    onChange: (value: string) => void,
  ): Control => ({ kind: 'radio', props: { value: value ?? 'inherit', options, onChange } });
  const choice = (
    key: ManagerPolicy | 'guardrails' | 'native_spawn' | 'role',
    label: string,
    options: Options,
    save: Request,
    extra?: ReactNode,
  ): Field => ({
    label,
    save,
    extra,
    control: radio(draft[key], options, (value) =>
      edit(key, { [key]: value === 'inherit' ? null : value }),
    ),
  });
  const pauseField = pauseFields.find((field) => field === pause?.window);
  const threshold = pauseField ? (session[pauseField] ?? board?.[pauseField]) : null;
  const windowLabel = pauseField === 'pause_five_hour_pct' ? 'five-hour' : 'weekly';
  const resumeKey = actionKey + ':resume-usage';
  const resume = () =>
    void act.run(resumeKey, (signal) => api.resumeUsage(name, signal), {
      name: 'Resume queue',
      target: name,
      success: 'Resumed queue for ' + name,
      refresh,
    });

  const hint = (text: ReactNode) => <Text type="secondary">{text}</Text>;
  const post =
    <T,>(
      setter: (name: string, value: T, signal: AbortSignal) => Promise<AppliedSettings>,
      value: T,
    ): Request =>
    (signal) =>
      setter(name, value, signal);
  const pick = <K extends keyof OtherSettingsDraft>(...keys: K[]) => {
    const result = {} as Pick<OtherSettingsDraft, K>;
    for (const key of keys) result[key] = overrides[key];
    return result;
  };
  const spawn = policy('native_spawn');
  const fields: Record<Exclude<SessionSettingKey, ManagerPolicy | ToggleKey>, Field> = {
    draft_wait: {
      label: labels.draft_wait_seconds,
      save: post(api.setDraftWait, draft.draft_wait_seconds),
      control: { kind: 'custom', content: numberInput('draft_wait', 'draft_wait_seconds') },
      extra: hint(
        'Seconds to hold messages after a draft edit. Enter 0 to disable or leave blank to inherit the board setting.',
      ),
    },
    role: choice(
      'role',
      'Role',
      options({ worker: 'Worker', manager: 'Manager' }),
      post(api.setSessionRole, draft.role as SessionRole),
      <Text type="secondary">
        Managers get manager tools (<code>start_session</code>, <code>set_pair</code>) and prompts
        after the next Reload.
      </Text>,
    ),
    guardrails: choice(
      'guardrails',
      labels.guardrails,
      [inherit(board ? guardrails[board.guardrails] : '…'), ...policy('guardrails').options],
      post(api.setGuardrailSettings, { guardrails: draft.guardrails }),
      hint(
        "Checks cross-worktree writes, killing sibling sessions' processes, and destructive shell commands. Observe logs alerts without blocking. Ask prompts Allow / Deny.",
      ),
    ),
    native_spawn: choice(
      'native_spawn',
      labels.native_spawn,
      [
        inherit(defaults.NATIVE_SPAWN_LABELS[nativeSpawnDefault ?? spawn.fallback ?? 'allow']),
        ...spawn.options,
      ],
      post(api.setNativeSpawnSettings, draft.native_spawn),
    ),
    native_auto_compact: {
      label: 'Built-in auto-compaction',
      save: (signal) => api.setNativeAutoCompactSettings(name, driver, nativePolicy, signal),
      control: {
        kind: 'custom',
        content:
          supportsNativeCompact && nativeOptions && nativeBoardPolicy ? (
            <>
              <NativeAutoCompactControl
                options={nativeOptions}
                value={nativeDraft}
                boardPolicy={nativeBoardPolicy}
                customDefault={
                  nativeOverride.saved?.mode === 'custom'
                    ? nativeOverride.saved.value
                    : nativeBoardPolicy.mode === 'custom'
                      ? nativeBoardPolicy.value
                      : null
                }
                pending={pending}
                onChange={(value) => {
                  setNativeOverride((previous) => ({ ...previous, draft: value }));
                  act.clearError(settingKey('native_auto_compact'));
                }}
                onEnter={enter}
              />
              {hint('Applies on the next Reload. Flotilla’s Safe compact uses its own settings.')}
            </>
          ) : null,
      },
    },
    compact: {
      label: labels.compact_context_tokens,
      save: post(api.setCompactContextTokens, selectedLimit),
      control: radio(compactMode, limits, (mode) => {
        setCompactMode(mode as CompactMode);
        act.clearError(settingKey('compact'));
      }),
      extra: (
        <>
          {compactMode === 'custom' && (
            <Flex gap={8} align="center" wrap>
              <Input
                aria-label={compactLabel}
                inputMode="decimal"
                placeholder={contextWindow ? '80' : 'Context tokens'}
                suffix={contextWindow ? '%' : undefined}
                status={invalidLimit ? 'error' : undefined}
                style={{ width: contextWindow ? 120 : 180 }}
                value={shownCompact}
                disabled={pending}
                onChange={(event) => {
                  setCompactText(event.target.value);
                  act.clearError(settingKey('compact'));
                }}
                onPressEnter={enter}
              />
              {invalidLimit && (
                <Text type="danger">
                  {contextWindow
                    ? 'Enter a percent from 1 to 100.'
                    : 'Enter a whole number of tokens, digits only.'}
                </Text>
              )}
              {contextWindow && (
                <Text type="secondary">
                  {customLimit === null
                    ? `of ${formatTokens(contextWindow)} tokens`
                    : `(${formatTokens(customLimit)} of ${formatTokens(contextWindow)} tokens)`}
                </Text>
              )}
            </Flex>
          )}
          {compactMode === 'inherit' && boardLimit !== null && (
            <Text type="secondary">
              Board default: {boardLimit ? amount(boardLimit, contextWindow) : 'Off'}
            </Text>
          )}
          <LimitStatus
            session={session}
            limit={compactMode === 'inherit' ? boardLimit : selectedLimit}
          />
          {hint(
            'The session compacts when idle after reaching its context limit. Its background tasks and subagents end then.',
          )}
        </>
      ),
    },
  };
  const { warning, ...shared } = settingHelp(true, codebaseMemoryAvailable);
  const saves: Record<ToggleKey, Request> = {
    question_redirect: post(api.setQuestionRedirectSettings, draft.redirect_questions_to_manager),
    approval_redirect: post(api.setApprovalRedirectSettings, draft.redirect_approvals_to_manager),
    continue: post(api.setContinueSettings, pick(...SETTING_FIELDS.continue)),
    reload: post(api.setReloadSettings, draft.auto_reload),
    hibernate: post(api.setHibernateSettings, pick(...SETTING_FIELDS.hibernate)),
    cold_cache_guard: post(api.setColdCacheSettings, draft.cold_cache_guard),
    delegate: post(api.setDelegateSettings, draft.delegate_agy),
    codebase_memory: post(api.setCodebaseMemorySettings, draft.codebase_memory),
    rtk: post(api.setRtkSettings, draft.rtk_filter),
    message_alert: post(api.setMessageAlertSettings, pick(...SETTING_FIELDS.message_alert)),
  };
  const details: Partial<Record<ToggleKey, string>> = {
    continue: board?.continue_week_left_pct
      ? `more than ${board.continue_week_left_pct}% of the week`
      : undefined,
    hibernate: board ? `${board.auto_hibernate_minutes} min` : undefined,
    cold_cache_guard: board
      ? `≥ ${formatTokens(board.cold_cache_min_tokens)} tokens, ${board.cold_cache_idle_seconds}s`
      : undefined,
    message_alert:
      board?.new_message_alert_minutes === 0
        ? 'immediately'
        : board
          ? `after ${board.new_message_alert_minutes} min`
          : undefined,
  };
  const extras: Record<ToggleKey, ReactNode> = {
    question_redirect: hint(shared.redirect_questions_to_manager),
    approval_redirect: hint(shared.redirect_approvals_to_manager),
    codebase_memory: (
      <>
        {warning}
        {hint(shared.codebase_memory)}
      </>
    ),
    rtk: hint(shared.rtk_filter),
    continue: (
      <>
        {hint(
          "Empty uses the board's value. 0 ignores the week. When a usage limit ends a turn, flotilla tells the session to continue once the limit has reset.",
        )}
        {planText && <Text>{planText}</Text>}
        {descriptors.pauseControls((field) => numberInput('continue', field))}
        {hint(
          'Empty uses the board threshold. 0 turns it off. A pause lets the current turn finish and holds queued prompts until the window resets.',
        )}

        {pause && pause.driver === driver && (
          <Flex gap={8} wrap align="center">
            <Text>
              Paused{threshold ? ` at ${threshold}% ${windowLabel} usage` : ' for usage'} until{' '}
              {formatTimestamp(pause.until)}
            </Text>
            <Button size="small" loading={act.pending(resumeKey)} onClick={resume}>
              Resume now
            </Button>
          </Flex>
        )}
      </>
    ),
    reload: (
      <>
        {hint(
          'Reloads this runner session when idle after flotilla code or launch-time settings (role, codebase memory, RTK) change, without interrupting active turns, background tasks, subagents, or open questions. Detached jobs survive.',
        )}
        {reload && <cells.AutoReloadStatusSummary status={reload} />}
        {lastReload && (
          <Text type="secondary">
            Last automatic reload: {orEmpty(formatTimestamp(lastReload.ts))}
            {lastReload.commit ? ` onto ${lastReload.commit.slice(0, 7)}` : ''}
            {lastReload.reasons?.length
              ? ` (${cells.formatReloadReasons(lastReload.reasons)})`
              : ''}
          </Text>
        )}
      </>
    ),
    hibernate: hibernate && <cells.AutoHibernateStatusSummary status={hibernate} />,
    cold_cache_guard: (
      <>
        {hint(
          'Holds low-urgency alerts, process pings, and peer FYIs/acks while this session is idle with a cold cache and high context, coalescing them onto the next urgent wake.',
        )}
        {cold && <cells.ColdCacheStatusSummary status={cold} name={name} refresh={refresh} />}
      </>
    ),
    delegate: (
      <Text type="secondary">
        Lets this runner session start and continue subagents via the <code>delegate</code> tool.
      </Text>
    ),
    message_alert: hint(
      "Empty uses the board's delay. When this session finishes a new reply and you have not viewed it within the delay, flotilla raises a board and Telegram alert.",
    ),
  };
  function isToggle(key: SessionSettingKey): key is ToggleKey {
    return Object.hasOwn(saves, key);
  }
  function field(key: SessionSettingKey): Field {
    if (isToggle(key)) {
      const [prop, numeric] = SETTING_FIELDS[key];
      const label = sessionLabels[prop] ?? labels[prop];
      const value = draft[prop];
      const modes = [
        inherit(boardMode(board?.[prop], details[key])),
        ...options({ off: 'Off', on: 'On' }),
      ];
      const control = radio(value === null ? null : value ? 'on' : 'off', modes, (mode) =>
        edit(key, { [prop]: mode === 'inherit' ? null : mode === 'on' }),
      );
      const inputs: Row['inputs'] = numeric && [[numeric, numberInput(key, numeric)]];
      return { label, save: saves[key], control, inputs, extra: extras[key] };
    }
    if (!isManagerPolicy(key)) return fields[key];
    const label = labels[key];
    return choice(
      key,
      label,
      [
        {
          value: 'inherit',
          label: `Inherit (${board ? defaults.MANAGER_MODE_LABELS[board[key] ?? 'off'] : '…'})`,
        },
        ...policy(key).options,
      ],
      (signal) => api.setManagerPolicy(name, key, draft[key], signal),
    );
  }
  const renderSetting = (key: SessionSettingKey) => {
    const { label, control, inputs, extra } = field(key);
    const props = { 'aria-label': label, control, inputs, extra };
    return <SettingFieldRow key={key} session {...props} disabled={pending} error={errorOf(key)} />;
  };
  const sectionsToRender = current ? [current] : visibleSections;
  const dot = 'flotilla-session-settings-dot';
  const tabs = [{ ...SESSION_SECTION_META.all, keys: allKeys }, ...visibleSections];
  return (
    <Modal
      title={`Session settings for ${name}`}
      open
      centered
      width={700}
      style={{ maxWidth: 'calc(100vw - 32px)' }}
      styles={{ body: { maxHeight: 'calc(100dvh - 180px)', overflowY: 'auto' } }}
      onCancel={() => {
        for (const key of dirty) act.clearError(settingKey(key));
        onClose();
      }}
      onOk={enter}
      okText="Save"
      okButtonProps={{ disabled: !canSave }}
      confirmLoading={pending}
      closable={!pending}
      keyboard={!pending}
      mask={{ closable: !pending }}
      cancelButtonProps={{ disabled: pending }}
    >
      {session.started_by && (
        <Text
          type="secondary"
          onClick={(event) => {
            if (event.defaultPrevented && !wantsBackground(event)) onClose();
          }}
        >
          <StartedByLink source={session.started_by} />
        </Text>
      )}
      {visibleSections.length > 1 &&
        settingsTabs(
          tabs,
          effectiveSection,
          setActiveSection,
          ({ keys, id }) => {
            const hasError = keys.some(errorOf);
            return (
              (hasError ||
                (visibility.dirty && (id === 'all' || id === 'general')) ||
                keys.some((key) => dirty.includes(key))) && (
                <span className={hasError ? `${dot} ${dot}--error` : dot} aria-hidden="true" />
              )
            );
          },
          true,
        )}
      {sectionsToRender.map((section, index) => (
        <Fragment key={section.id}>
          {index > 0 && <Divider />}
          <Title level={5}>{section.label}</Title>
          <Flex vertical gap={16}>
            {section.keys.includes('native_auto_compact') && (
              <ResourceStatus
                resource={nativeSettings}
                what="native agent settings"
                onRetry={() => nativeSettings.load(defaults.fetchNativeAgentSettings)}
              />
            )}
            {section.keys.map(renderSetting)}
            {section.id === 'general' && sdk && (
              <>
                <Text strong>Chat visibility</Text>
                <ChatVisibilityFields
                  draft={visibility}
                  thinking={api.can(session, 'thinking')}
                  disabled={pending}
                />
              </>
            )}
          </Flex>
        </Fragment>
      ))}
      <Divider />
      <SessionRuntime key={name} name={name} />
    </Modal>
  );
}
