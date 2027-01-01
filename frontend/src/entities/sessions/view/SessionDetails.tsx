import * as BoardUI from '#board-ui';
import * as Ant from 'antd';
import { Button, Flex } from 'antd';
import * as React from 'react';
import { useEffect, useState } from 'react';
import { Link } from '../../../app/router';
import { getSharedValue, setSharedValue, subscribeUiStateKey } from '../../../app/uiState';
import { SpeaksWithEditor } from '../../graph/SpeaksWith';
import * as settings from '../../settings/model';
import type { NativeAgentSettings } from '../../settings/nativeAgentSettings';
import { SessionWorkspaces } from '../../workspaces/SessionWorkspaces';
import { useBoard } from '../board';
import * as Cells from '../cells';
import { FlagsEditor, usedFlags } from '../flags';
import * as api from '../model';
import { ModelEffort } from '../ModelEffort';
import { activeOverridePills } from '../sessionSettings';
import { SessionSummary } from '../summary';
import type { SessionLayout } from './SessionLayout';
const subscribeDetails = (listener: () => void) => subscribeUiStateKey('session_details', listener);
const getDetailsShown = () => getSharedValue('session_details') ?? false;
/** Child agent settings (title, isolate, notify parent) inside Details. */
function ChildSettingsControls({ session }: { session: api.SessionRow }) {
  const { refresh } = useBoard();
  const act = BoardUI.useAction();
  const key = `child-settings:${session.id ?? session.name}`;
  const title = session.title ?? '';
  const [draft, setDraft] = useState({ title, value: title });
  if (draft.title !== title) setDraft({ title, value: title });
  const pending = act.pending(key);
  const error = act.error(key);
  const update = (patch: api.ChildSettingsInput) => {
    act.clearError(key);
    void act.run(key, (signal) => api.setChildSettings(session.name, patch, signal), {
      name: 'Update agent settings for',
      target: session.name,
      timeoutMs: 15_000,
      success: null,
      inlineError: true,
      refresh,
    });
  };
  const trimmed = draft.value.trim();
  const titleDirty = trimmed !== title;
  const save = () => titleDirty && update({ title: trimmed || null });
  function toggle(label: string, props: Ant.SwitchProps) {
    return (
      <label
        className="pk-text-secondary"
        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}
      >
        <Ant.Switch size="small" aria-label={label} loading={pending} {...props} />
        <span>{label}</span>
      </label>
    );
  }
  return (
    <Flex gap={16} align="center" wrap>
      <Flex gap={6} align="center">
        <span className="pk-text-secondary">Title</span>
        <Ant.Input
          size="small"
          aria-label="Agent title"
          value={draft.value}
          disabled={pending}
          placeholder={session.name}
          style={{ width: 200 }}
          onChange={(event) => {
            setDraft({ title, value: event.target.value });
            act.clearError(key);
          }}
          onPressEnter={save}
        />
        {titleDirty && (
          <Button size="small" loading={pending} onClick={save}>
            Save
          </Button>
        )}
      </Flex>
      {toggle('Isolate', {
        checked: !!session.isolated,
        onChange: (isolated) =>
          update(
            isolated && session.notify_parent ? { isolated, notify_parent: false } : { isolated },
          ),
      })}
      {toggle(`Tell ${session.parent} when it answers`, {
        checked: !!session.notify_parent,
        onChange: (notify_parent) => update({ notify_parent }),
        disabled: !!session.isolated,
      })}
      {error && <Ant.Typography.Text type="danger">{error}</Ant.Typography.Text>}
    </Flex>
  );
}
export function useSessionDetails(layout: SessionLayout, openSettings: () => void) {
  const { name, session, active, row, level, compact, narrow, allRows } = layout;
  const { board, refresh, workspaces, graphEdges } = useBoard();
  const act = BoardUI.useAction();
  const detailsShown = React.useSyncExternalStore(subscribeDetails, getDetailsShown);
  const toggleDetails = () => setSharedValue('session_details', !detailsShown);
  const [detailsModal, setDetailsModal] = useState(false);
  const reportedModels = board.data?.driver_models?.[session.driver];
  const { sessionNames } = layout;
  const shared = { name, refresh };
  const headerAttention = session.attention.filter((reason) => reason !== 'stale flotilla');
  const spawnKey = `session-settings:${name}:native_spawn`;
  const spawnMode = session.native_spawn ?? board.data?.native_spawn ?? 'allow';
  const spawnSelector = session.kind !== 'screen' && api.can(session, 'native_spawn') && (
    <Ant.Select<settings.NativeSpawnMode | 'inherit'>
      aria-label="Subagents"
      size="small"
      style={{ width: 146 }}
      popupMatchSelectWidth={false}
      value={session.native_spawn ?? 'inherit'}
      labelRender={() => `Subagents: ${settings.NATIVE_SPAWN_LABELS[spawnMode]}`}
      options={settings.nativeSpawnOptions(board.data?.native_spawn)}
      loading={act.pending(spawnKey)}
      disabled={act.pending(spawnKey)}
      onChange={(mode) =>
        void act.run(
          spawnKey,
          (signal) => api.setNativeSpawnSettings(name, mode === 'inherit' ? null : mode, signal),
          { name: 'Save native subagent spawning for', target: name, success: null, refresh },
        )
      }
    />
  );
  const { load: loadNative, data: native } = BoardUI.useResource<NativeAgentSettings>();
  const customNativePolicy =
    session.kind !== 'screen' &&
    api.can(session, 'native_auto_compact') &&
    session.native_auto_compact?.mode === 'custom';
  useEffect(() => {
    if (!active || !customNativePolicy) return;
    const start = setTimeout(() => void loadNative(settings.fetchNativeAgentSettings), 0);
    return () => clearTimeout(start);
  }, [active, customNativePolicy, loadNative]);
  const nativeCompactUnit = customNativePolicy
    ? native?.drivers[session.driver]?.auto_compact_options?.unit
    : undefined;
  const overridePills = activeOverridePills(session, nativeCompactUnit);
  const codeTag = (
    <Cells.FlotillaCodeTag code={session.flotilla_code} reloadStatus={session.auto_reload_status} />
  );
  const errorProps = { error: session.error, continuePlan: session.continue_plan };
  const attention = headerAttention.length > 0 && (
    <Cells.AttentionTags attention={headerAttention} {...errorProps} />
  );
  const cache = { warmth: session.cache_warmth, coldCache: session.cold_cache_status };
  const context = (
    <>
      <Cells.ContextBar context={session.context} />
      <Cells.WeeklyShareBadge share={session.weekly_share} />
      <Cells.CacheWarmthBadge {...cache} {...shared} />
    </>
  );
  const modelProps = { session: row, refresh, reportedModels };
  const controls = (
    <>
      <ModelEffort key={session.driver} {...modelProps} />
      {spawnSelector}
    </>
  );
  const secondary = (text: string) => (
    <span className="pk-text-secondary pk-truncate" title={text}>
      {text}
    </span>
  );
  const driver = session.driver && secondary(api.driverName(session.driver));
  const readOnlyModel = !session.running || !api.can(session, 'set_model');
  const model = session.model && secondary(session.model);
  const editSettings = () => {
    setDetailsModal(false);
    openSettings();
  };
  const workspacesList = workspaces.data ?? [];
  const details = (
    <Flex vertical gap={8} className="flotilla-session-details">
      {session.worktree && (
        <Flex gap={8} align="center" wrap>
          <Link to="/worktrees">Worktrees</Link>
          <span className="pk-mono">{session.worktree.branch}</span>
        </Flex>
      )}
      {narrow && (
        <>
          <Flex gap={8} align="center" wrap>
            <span className="pk-text-secondary">Context</span>
            {context}
            {codeTag}
            {attention}
          </Flex>
          <Flex gap={8} align="center" wrap>
            {driver}
            {controls}
            {readOnlyModel && model}
          </Flex>
        </>
      )}
      {session.parent && <ChildSettingsControls session={row} />}
      <Flex gap={16} align="center" wrap>
        <Flex gap={8} align="center" wrap>
          <span className="pk-text-secondary">Flags</span>
          <FlagsEditor {...shared} flags={session.flags} allFlags={usedFlags(allRows)} />
        </Flex>
        <SessionWorkspaces {...shared} ids={session.workspaces} workspaces={workspacesList} />
        <Flex gap={8} align="center" wrap>
          <span className="pk-text-secondary">Speaks with</span>
          <SpeaksWithEditor {...shared} sessions={sessionNames} pairs={graphEdges.data?.edges} />
        </Flex>
      </Flex>
      {overridePills.length > 0 && (
        <div className="flotilla-override-strip">
          {overridePills.map((pill) => (
            <button
              key={pill.key}
              type="button"
              className="flotilla-override-pill"
              onClick={editSettings}
            >
              {pill.label}
            </button>
          ))}
        </div>
      )}
      <SessionSummary name={name} summary={session.summary} refresh={refresh} />
    </Flex>
  );
  const modalDetails = compact || narrow || level === 2;
  const openDetails = () => (modalDetails ? setDetailsModal(true) : toggleDetails());
  const detailsDialog = (
    <Ant.Modal
      title={`Details of ${name}`}
      open={detailsModal}
      onCancel={() => setDetailsModal(false)}
      footer={null}
      styles={
        narrow
          ? { body: { maxHeight: '70dvh', overflowY: 'auto', overscrollBehavior: 'contain' } }
          : undefined
      }
      destroyOnHidden
    >
      {details}
    </Ant.Modal>
  );
  const badges = { driver, model, readOnlyModel, controls, context, attention, codeTag };
  return { detailsDialog, details, openDetails, toggleDetails, detailsShown, modalDetails, badges };
}
