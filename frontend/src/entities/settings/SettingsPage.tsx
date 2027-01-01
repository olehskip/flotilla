import { ChatVisibilityFields } from './ChatVisibilityFields';
import { SettingFieldRow } from './SettingFieldRow';
import { SearchOutlined } from '@ant-design/icons';
import * as Ant from 'antd';
import * as Board from '#board-ui';
import { useEffect, useState, type ReactNode } from 'react';
import { useBoard } from '../sessions/board';
import { DRIVERS, availableCapabilities, driverName } from '../sessions/model';
import { usePageActive } from '../../app/tabs';
import { setShowTabStrip, useShowTabStrip } from '../../app/tabStripPrefs';
import {
  setVSCodeHost,
  setVSCodeNewWindow,
  useVSCodeHost,
  useVSCodeNewWindow,
} from '../../app/vscodeLinks';
import type { Settings } from './model';
import * as model from './model';
import { RetroControls } from './RetroControls';
import { ResourceControls } from './ResourceControls';
import { NativeAgentSettingsSection } from './NativeAgentSettingsSection';
import { ExternalToolsSection } from './ExternalToolsSection';
import { settingHelp, settingsTabs, useSettingsFields } from './SettingsControls';
import * as sections from './settingsSections';
import { refreshDoctorTools, useDoctorTools } from './toolsStore';

const { Text, Title } = Ant.Typography;
const { SETTINGS_ITEMS, SETTINGS_SECTION_META } = sections;

const SETTINGS_POLL_MS = 30_000;

const actionKeys = SETTINGS_ITEMS.filter(
  ({ key }) =>
    ![
      'chat_visibility',
      'show_tab_strip',
      'vscode_ssh_host',
      'native_agent_settings',
      'external_tools',
    ].includes(key),
).map(({ key }) => 'settings:' + (key === 'resource_alerts' ? 'resources' : key));
const switchLabels = { checkedChildren: 'On', unCheckedChildren: 'Off' };
const groups = {
  draft_wait_seconds: ['draft wait', 'draft_wait_seconds'],
  redirect_questions_to_manager: ['question redirect'],
  redirect_approvals_to_manager: ['approval redirect'],
  auto_reload: ['automatic reload'],
  delegate_agy: ['delegating'],
  codebase_memory: ['codebase memory'],
  rtk_filter: ['RTK command filter'],
  auto_continue: ['automatic continue', 'continue_week_left_pct'],
  auto_hibernate: ['automatic hibernate', 'auto_hibernate_minutes'],
  cold_cache_guard: ['Cold-Cache Guard', 'cold_cache_min_tokens', 'cold_cache_idle_seconds'],
  new_message_alert: ['new message alert', 'new_message_alert_minutes'],
  compact_context_tokens: ['automatic compact', 'compact_context_tokens'],
} as const;
type Field = keyof typeof groups;
function isField(key: string): key is Field {
  return Object.hasOwn(groups, key);
}
const tabs = Object.values(SETTINGS_SECTION_META);

export function SettingsPage({
  initialSection,
}: { initialSection?: sections.SettingsSection } = {}): ReactNode {
  const [activeSection, setActiveSection] = useState(
    () =>
      initialSection ??
      sections.parseSettingsHash(typeof window === 'undefined' ? undefined : window.location?.hash),
  );
  const [searchQuery, setSearchQuery] = useState('');
  const fields = useSettingsFields();
  const { labels, guardrails: guardrailLabels, number, policy, checked } = fields;
  type NumericField = Parameters<typeof number>[0];
  const doctorTools = useDoctorTools();
  const settings = Board.useResource<Settings>();
  const { board, refresh: refreshBoard } = useBoard();
  const act = Board.useAction();
  const showTabStrip = useShowTabStrip();
  const host = useVSCodeHost();
  const newWindow = useVSCodeNewWindow();
  const [delegateDraft, setDelegateDraft] = useState<Settings['delegate_models']>({});
  const [hostDraft, setHostDraft] = useState<string>();
  const [drafts, setDrafts] = useState<Partial<Record<NumericField, number | null>>>({});
  const pageActive = usePageActive();

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return;
    const syncFromHash = () => {
      if (window.location?.pathname && !window.location.pathname.startsWith('/settings')) return;
      setActiveSection(sections.parseSettingsHash(window.location?.hash));
      setSearchQuery('');
    };
    const events = ['hashchange', 'popstate', 'flotilla:urlchange'];
    for (const event of events) window.addEventListener(event, syncFromHash);
    return () => {
      for (const event of events) window.removeEventListener(event, syncFromHash);
    };
  }, []);

  const selectSection = (next: sections.SettingsSection) => {
    setActiveSection(next);
    setSearchQuery('');
    if (typeof window === 'undefined' || !window.location) return;
    const { hash } = SETTINGS_SECTION_META[next];
    const { location, history } = window;
    if (location.hash === hash) return;
    const base = (location.pathname ?? '') + (location.search ?? '');
    if (base && typeof history?.replaceState === 'function')
      history.replaceState(null, '', base + hash);
    else location.hash = hash;
  };
  const polling = Board.usePolling(
    (signal) => settings.load((own) => model.fetchSettings(AbortSignal.any([own, signal]))),
    { intervalMs: SETTINGS_POLL_MS, timeoutMs: 10_000, enabled: pageActive },
  );

  const data = settings.data;
  const saving = actionKeys.some((key) => act.pending(key));
  const disabled = data === null || saving;
  const runSetting = (
    key: string,
    changes: Partial<Settings>,
    opts: {
      name?: string;
      target?: string;
      success: string;
      alsoBoard?: boolean;
      alsoTools?: boolean;
      onSaved?: () => void;
    },
  ) =>
    act.run(
      `settings:${key}`,
      async (signal) => {
        const saved = await model.saveSettings(changes, signal);
        settings.update(() => saved);
        opts.onSaved?.();
        return saved;
      },
      {
        name: opts.name ?? 'Save',
        target: opts.target,
        timeoutMs: 15_000,
        success: opts.success,
        inlineError: true,
        refresh: async () => {
          polling.refresh();
          await Promise.all([
            polling.settled(),
            opts.alsoBoard && refreshBoard(),
            opts.alsoTools && refreshDoctorTools(false),
          ]);
        },
      },
    );

  const saveDelegateDefaults = (change: Partial<Settings>) =>
    void runSetting('delegate_defaults', change, {
      target: 'delegate settings',
      success: 'Delegate settings saved',
      onSaved: 'delegate_models' in change ? () => setDelegateDraft({}) : undefined,
    });

  const delegateModels = { ...data?.delegate_models };
  const capabilities = availableCapabilities(board.data?.driver_capabilities, board.data?.sessions);
  const delegateTargets = DRIVERS.filter((driver) => capabilities[driver]?.delegates);
  for (const driver of delegateTargets) {
    const value = delegateDraft[driver]?.trim();
    if (value === '') delete delegateModels[driver];
    else if (value !== undefined) delegateModels[driver] = value;
  }

  const saveResources = async (changes: Partial<model.ResourceSettings>) => {
    const outcome = await runSetting('resources', changes, {
      target: 'resource alert settings',
      success: 'Resource alert settings saved',
    });
    return outcome.status === 'ok';
  };

  const delegateError = act.error('settings:delegate_defaults');
  function controlProps(field: string) {
    return {
      'aria-label': labels[field],
      error: act.error(`settings:${field}`),
      disabled,
      loading: data === null || act.pending(`settings:${field}`),
    };
  }
  function saveField(field: Field, changes: Partial<Settings>, onSaved?: () => void) {
    const [title, ...numbers] = groups[field];
    const redirect =
      field === 'redirect_questions_to_manager' || field === 'redirect_approvals_to_manager';
    const alsoTools = field === 'codebase_memory' || field === 'rtk_filter';
    const subject = redirect ? `Worker ${title} to manager` : labels[field];
    void runSetting(field, changes, {
      target: `the ${title} setting`,
      success: numbers.length
        ? `${title[0].toUpperCase() + title.slice(1)} setting saved`
        : `${subject} ${changes[field] ? 'enabled' : 'disabled'}`,
      alsoBoard: redirect || alsoTools || field === 'cold_cache_guard',
      alsoTools,
      onSaved,
    });
  }

  function select<
    K extends model.ManagerPolicy | 'native_spawn' | 'guardrails' | 'auto_background_minutes',
  >(field: K, description: string, save: (value: Settings[K]) => Parameters<typeof runSetting>[2]) {
    const { options, fallback } = policy(field);
    const onChange = (value: Settings[K]) => {
      if (field === 'guardrails' || field === 'auto_background_minutes')
        act.clearError(`settings:${field}`);
      void runSetting(field, { [field]: value }, save(value));
    };
    const props = { value: data?.[field] ?? fallback, options, onChange };
    return (
      <SettingFieldRow
        {...controlProps(field)}
        control={{ kind: 'select', props }}
        help={description}
      />
    );
  }

  function threshold(group: Field, field: NumericField) {
    const { props, fallback, valid: inRange } = number(field);
    const current = data?.[field] ?? fallback;
    const value = drafts[field] === undefined ? current : drafts[field];
    const step =
      field === 'cold_cache_min_tokens' ? 1000 : field === 'cold_cache_idle_seconds' ? 30 : 1;
    const explicit = group === 'compact_context_tokens';
    const hibernate = group === 'auto_hibernate';
    const setDraft = (next?: number | null) => setDrafts((prev) => ({ ...prev, [field]: next }));
    const valid = inRange(value);
    const canSave = valid && !disabled && value !== current;
    function save() {
      if (!valid) return;
      if (explicit) {
        if (canSave) saveField(group, { [field]: value }, () => setDraft());
      } else {
        setDraft();
        if (value !== current) saveField(group, { [field]: value });
      }
    }
    return (
      <>
        <Ant.InputNumber<number>
          {...props}
          step={hibernate ? undefined : step}
          precision={explicit ? undefined : 0}
          value={!data && !hibernate ? null : value}
          disabled={disabled}
          onChange={(next) => {
            if (!hibernate) act.clearError(`settings:${group}`);
            setDraft(next);
          }}
          onBlur={explicit ? undefined : save}
          onPressEnter={save}
        />
        {explicit && (
          <Ant.Button onClick={save} disabled={!canSave} loading={act.pending(`settings:${group}`)}>
            Save
          </Ant.Button>
        )}
      </>
    );
  }
  const pauseControls =
    data &&
    fields.pauseControls(
      (field) => {
        const { props, fallback, valid } = number(field);
        const value = data[field] ?? fallback;
        return (
          <Ant.InputNumber<number>
            key={value}
            {...props}
            disabled={saving}
            defaultValue={value}
            onBlur={(event) => {
              const value = Number(event.currentTarget.value);
              if (valid(value) && value !== data[field]) {
                saveField('auto_continue', { [field]: value });
              }
            }}
            onPressEnter={(event) => event.currentTarget.blur()}
          />
        );
      },
      <Text type="secondary">0 turns off the threshold.</Text>,
    );
  const { warning, ...shared } = settingHelp(false, board.data?.codebase_memory_available);
  const descriptions = {
    ...shared,
    draft_wait_seconds:
      'Hold peer messages and routine notifications after a draft edit so you can send first. Sessions can override this.',
    auto_reload:
      'Idle stale runner sessions reload one at a time without interrupting active turns, background tasks, subagents, or open questions. Detached jobs (nohup/setsid, track_run) survive, and sessions can override this.',
    delegate_agy: (
      <>
        Lets runner sessions start subagents via the <code>delegate</code> tool. Turning this off
        blocks new delegate and follow-up calls. Sessions can override this.
      </>
    ),
    compact_context_tokens:
      'Context tokens. Use 0 for Off. Sessions can override this limit and compact when idle.',
    auto_continue:
      "When a usage limit ends a session's turn, flotilla tells it to continue once the limit has reset. Sessions can override this.",
    auto_hibernate:
      'Idle runner sessions go to sleep and wake when new work arrives. Sessions can override this setting.',
    new_message_alert:
      'Raise a board and Telegram alert when a session finishes a new reply and you have not viewed it within this delay. Sessions can override this.',
    cold_cache_guard:
      'Holds low-urgency alerts, process pings, and peer FYIs/acks on cold, high-context idle sessions until an urgent wake arrives or you flush them manually. Never delays urgent messages or blocks automatic reload/hibernate. Sessions can override this.',
  };
  function renderField(field: string) {
    if (!isField(field)) return controls[field];
    const [, ...numbers] = groups[field];
    const inputs = numbers.map<[(typeof numbers)[number], ReactNode]>((key) => [
      key,
      threshold(field, key),
    ]);
    const onChange = (on: boolean) => {
      if (field !== 'auto_hibernate') act.clearError(`settings:${field}`);
      saveField(field, { [field]: on });
    };
    const control =
      field === 'compact_context_tokens' || field === 'draft_wait_seconds'
        ? { kind: 'custom' as const, content: null }
        : {
            kind: 'switch' as const,
            props: { checked: data?.[field] ?? checked(field), onChange },
          };
    return (
      <SettingFieldRow
        {...controlProps(field)}
        control={control}
        inputs={inputs}
        help={descriptions[field]}
        afterInputs={field === 'auto_continue' && pauseControls}
        extra={field === 'codebase_memory' && warning}
      />
    );
  }
  const controls: Record<string, ReactNode> = {
    ...Object.fromEntries(
      model.MANAGER_POLICIES.map(({ field, label }) => [
        field,
        select(
          field,
          'Ask requires approval for each request. Managers can override this default in Session settings.',
          () => ({ name: `Save ${label.toLowerCase()}`, success: 'Setting saved' }),
        ),
      ]),
    ),
    auto_background_minutes: select(
      'auto_background_minutes',
      'For every session whose agent can do it (Claude): a Bash or Agent call of the main agent that runs this long goes to the background, and the turn goes on. Claude Code itself already moves a Bash call at its own timeout (2 min by default), so 2 min and more matter for Bash calls with a longer timeout and for Agent calls.',
      (minutes) => ({
        target: 'the background setting',
        success:
          minutes === 0
            ? 'Running tools stay in the foreground'
            : `Running tools move to the background after ${minutes} min`,
      }),
    ),
    native_spawn: select(
      'native_spawn',
      'Ask requires approval for each new native subagent. Off blocks new ones. Supported sessions can override this default. Delegation is separate.',
      () => ({
        target: 'native subagent spawning',
        success: 'Native subagent spawning saved',
        alsoBoard: true,
      }),
    ),
    guardrails: select(
      'guardrails',
      "Host-enforced checks for cross-worktree writes, killing sibling sessions' processes, and destructive shell commands. Observe logs alerts without blocking; Ask prompts Allow / Deny. Sessions can override this.",
      (mode) => ({
        target: 'the guardrails setting',
        success: `Guardrails set to ${guardrailLabels[mode]}`,
      }),
    ),
    retro_enabled: (
      <RetroControls
        key={act.error('settings:retro_enabled') ?? 'retro'}
        current={data}
        disabled={disabled}
        saving={act.pending('settings:retro_enabled')}
        error={act.error('settings:retro_enabled')}
        save={(changes) =>
          void runSetting('retro_enabled', changes, {
            target: 'daily retro settings',
            success: 'Daily retro settings saved',
          })
        }
      />
    ),
    resource_alerts: (
      <ResourceControls
        current={data}
        disabled={saving}
        saving={act.pending('settings:resources')}
        error={act.error('settings:resources')}
        onChange={() => act.clearError('settings:resources')}
        save={saveResources}
      />
    ),
    delegate_defaults: (
      <Ant.Flex vertical gap={8}>
        <Text type="secondary">
          New delegates use an explicit model first, then the current model and supported effort
          from a caller on the same driver, then these defaults. Leave a field blank to use the
          driver&apos;s native default when there is no match.
        </Text>
        {delegateTargets.map((driver) => (
          <Ant.Flex key={driver} vertical gap={4}>
            <Text>{driverName(driver)}</Text>
            <Ant.AutoComplete
              aria-label={driverName(driver) + ' delegate model'}
              allowClear
              placeholder="Native default"
              disabled={disabled}
              value={delegateDraft[driver] ?? data?.delegate_models?.[driver] ?? ''}
              options={board.data?.driver_models?.[driver]?.models.map(({ id }) => ({
                value: id,
              }))}
              onChange={(value) =>
                setDelegateDraft((draft) => ({ ...draft, [driver]: value ?? '' }))
              }
            />
          </Ant.Flex>
        ))}
        <Ant.Flex>
          <Ant.Button
            disabled={disabled || !Object.keys(delegateDraft).length}
            onClick={() => saveDelegateDefaults({ delegate_models: delegateModels })}
          >
            Save delegate models
          </Ant.Button>
        </Ant.Flex>
        <Ant.Flex gap={8} align="center">
          <Ant.Switch
            aria-label="Delegate codebase memory"
            {...switchLabels}
            checked={data?.delegate_codebase_memory ?? checked('delegate_codebase_memory')}
            disabled={disabled}
            onChange={(on) => saveDelegateDefaults({ delegate_codebase_memory: on })}
          />
          Codebase memory
        </Ant.Flex>
        <Text type="secondary">
          Independent of session memory. Only new full-access delegates can use the shared index.
          Read and edit delegates cannot. Follow-ups keep the original settings.
        </Text>
        {board.data?.codebase_memory_available === false && (
          <Text type="warning">
            Codebase memory is unavailable. Delegates will start without it until installed.
          </Text>
        )}
        {delegateError && <Text type="danger">{delegateError}</Text>}
      </Ant.Flex>
    ),
    vscode_ssh_host: (
      <Ant.Flex vertical gap={4}>
        <Ant.Flex gap={8} align="center">
          <Ant.Input
            aria-label="VS Code SSH host"
            value={hostDraft ?? host}
            onChange={(event) => setHostDraft(event.target.value)}
          />
          <Ant.Button
            disabled={hostDraft === undefined || hostDraft === host}
            onClick={() => {
              setVSCodeHost(hostDraft ?? host);
              setHostDraft(undefined);
            }}
          >
            Save
          </Ant.Button>
        </Ant.Flex>
        <Text type="secondary">
          Enter the Remote-SSH alias for the board host on this device only. Clear and save to hide
          VS Code links.
        </Text>
        <Ant.Flex gap={8} align="center">
          <Ant.Switch
            aria-label="Open folders in a new window"
            {...switchLabels}
            checked={newWindow}
            onChange={setVSCodeNewWindow}
          />
          <Text>Open folders in a new window</Text>
        </Ant.Flex>
      </Ant.Flex>
    ),
    chat_visibility: <ChatVisibilityFields />,
    show_tab_strip: (
      <SettingFieldRow
        aria-label="Show session tab bar"
        disabled={false}
        error={null}
        control={{ kind: 'switch', props: { checked: showTabStrip, onChange: setShowTabStrip } }}
        help="Show the open session tabs bar below the top navigation. Applies on this device only."
      />
    ),
  };
  const filtered = sections.filterSettingsKeys(searchQuery, activeSection, fields.items);
  const status = { resource: settings, intervalMs: SETTINGS_POLL_MS };
  const live = <Board.LiveStatus mode="polling" {...status} what="Settings" />;
  const startupWarnings = doctorTools.data?.startup_warnings ?? [];
  const hasDoctorError = startupWarnings.some((warning) => warning.severity === 'error');

  return (
    <>
      <Board.PageHeading actions={live}>
        <h1>Settings</h1>
      </Board.PageHeading>
      <div className="flotilla-settings-toolbar">
        {settingsTabs(
          tabs,
          filtered.searching ? null : activeSection,
          selectSection,
          ({ id }) =>
            id === 'tools' &&
            startupWarnings.length > 0 && (
              <span
                className={`flotilla-settings-tab-badge${hasDoctorError ? ' flotilla-settings-tab-badge--error' : ''}`}
                aria-label={`${startupWarnings.length} startup doctor warning${startupWarnings.length === 1 ? '' : 's'}`}
              >
                {startupWarnings.length}
              </span>
            ),
        )}
        <Ant.Input
          allowClear
          prefix={<SearchOutlined aria-hidden="true" />}
          aria-label="Filter settings"
          placeholder="Search settings…"
          className="flotilla-settings-search"
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
        />
      </div>
      <Board.ResourceStatus {...status} onRetry={polling.refresh} what="settings" />
      {filtered.searching && filtered.sections.length === 0 && (
        <Ant.Empty description={`No settings match "${searchQuery.trim()}".`} />
      )}
      {filtered.sections.map((sectionId) => {
        const items = fields.items.flatMap(({ section, key, label }) => {
          if (section !== sectionId || !filtered.keys.has(key)) return [];
          const children = renderField(key);
          return children ? [{ key, label, children }] : [];
        });
        return (
          <section
            key={sectionId}
            className="flotilla-settings-section"
            aria-labelledby={`settings-section-${sectionId}`}
          >
            <Title
              id={`settings-section-${sectionId}`}
              level={2}
              className="flotilla-settings-section-title"
            >
              {SETTINGS_SECTION_META[sectionId].label}
            </Title>
            {items.length > 0 && (
              <Ant.Descriptions column={1} bordered size="small" items={items} />
            )}
            {sectionId === 'lifecycle' && filtered.keys.has('native_agent_settings') && (
              <NativeAgentSettingsSection active={pageActive} intervalMs={SETTINGS_POLL_MS} />
            )}
            {sectionId === 'tools' && filtered.keys.has('external_tools') && (
              <ExternalToolsSection active={pageActive} />
            )}
          </section>
        );
      })}
    </>
  );
}
