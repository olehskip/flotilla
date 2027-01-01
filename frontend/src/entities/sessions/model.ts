import { formatTimestamp } from '#board-ui';
import * as api from '../../api/client';
import type { Note } from '../notes/model';
import type { ProcessItem } from '../processes/model';
import type { ManagerMode, ManagerPolicy, Settings } from '../settings/model';
import type { NativeAutoCompact } from '../settings/nativeAgentSettings';
import type { Watch } from '../watches/model';
import type { ManagedWorktree } from '../worktrees/model';
import type { Workspace } from '../workspaces/model';
import type { AskQuestion } from './chat';

type Text<K extends string> = Record<K, string>;
type NullableText<K extends string> = Record<K, string | null>;
type OptionalText<K extends string> = Partial<NullableText<K>>;
type Numbers<K extends string> = Record<K, number>;

export type Tokens = Numbers<
  'input' | 'output' | 'cache_write_5m' | 'cache_write_1h' | 'cache_read'
>;
export type UsageSummary = Numbers<'busy_s' | 'model_s' | 'tools_s' | 'wall_s'> & {
  cache_hit_rate?: number | null;
  tokens: Tokens;
  cost_usd: number | null;
};
type Revision = 'current' | 'stale' | 'unknown';
export type Harness = NullableText<'since' | 'loaded'> & {
  state: Revision | 'pending';
  behind: number | null;
};
export type FlotillaCode = NullableText<'runner_commit' | 'serve_commit'> & { state: Revision };
type AutomaticStatus = {
  enabled: boolean;
  reasons: string[];
  next_in_seconds: number | null;
  idle_seconds: number | null;
  idle_threshold_seconds: number;
};
export type AutoReloadStatus = AutomaticStatus & {
  state: 'current' | 'waiting_idle' | 'blocked' | 'disabled' | 'reloading';
  pending_changes: string[];
  change_details: string[];
};
export type AutoHibernateStatus = AutomaticStatus & {
  state: 'disabled' | 'sleeping' | 'waiting_idle' | 'blocked' | 'stopped';
};
export type McpCall = Text<'server' | 'tool' | 'status'> & {
  ts: string | null;
  duration_ms: number | null;
  source?: string;
  session?: string | null;
};
export type McpActivity = { attached: string[]; counts: Record<string, number>; recent: McpCall[] };

export const DRIVERS = ['claude', 'antigravity', 'codex', 'opencode'] as const;
export type Driver = (typeof DRIVERS)[number];
export type AnyDriver = Driver;

export function availableCapabilities(
  registry: Board['driver_capabilities'],
  sessions: Board['sessions'] | undefined,
) {
  const capabilities = { ...registry };
  for (const row of Object.values(sessions ?? {})) {
    if (row.capabilities) capabilities[row.driver] ??= row.capabilities;
  }
  return capabilities;
}

const DRIVER_NAMES: Record<AnyDriver, string> = {
  claude: 'Claude',
  antigravity: 'Antigravity',
  codex: 'Codex',
  opencode: 'OpenCode',
};

export const driverName = (driver: string) =>
  DRIVERS.includes(driver as AnyDriver) ? DRIVER_NAMES[driver as AnyDriver] : driver;

/** What a session's driver can do (sdk-only DR1); the page shows a feature only when its flag is set. */
export const CAPABILITIES = [
  'streaming',
  'images',
  'questions',
  'subagents',
  'native_spawn',
  'native_auto_compact',
  'interrupt_subagent',
  'recent_subagents',
  'tasks_cover_reload_work',
  'delegates',
  'interrupt',
  'set_model',
  'set_effort',
  'usage_left',
  'thinking',
  'compaction',
  'snapshots',
  'fork',
  'compact_clear',
  'background_tool',
] as const;
export type Capability = (typeof CAPABILITIES)[number];
export type Capabilities = Partial<Record<Capability, boolean>>;

export const ROLES = ['worker', 'verifier', 'manager'] as const;
export type Role = (typeof ROLES)[number];

export const ATTENTION_REASONS = [
  'waiting',
  'error',
  'idle with open messages',
  'overdue',
  'stale harness',
  'stale flotilla',
  'refused',
] as const;
export type AttentionReason = (typeof ATTENTION_REASONS)[number];

/** The phase describes what the agent is waiting for and narrows its activity fields. */
export type Activity = {
  kind: 'tool' | 'text' | 'idle';
  /** The id of the open call `tool` names; null otherwise, and absent from an older server. */
  tool_use_id?: string | null;
  tool: string | null;
  input: string | null;
  since: string | null;
} & (
  | { phase: 'tool'; tool: string; input: string; command?: string | null; summary?: string | null }
  | { phase: 'preparing'; tool: string | null }
  | { phase: 'background'; count: number; input: string }
  | { phase: 'subagents'; names: string[] }
  | { phase: 'retrying'; detail?: string | null }
  | { phase: 'model'; detail?: string | null }
  | { phase: 'typing' | 'waiting_input' | 'idle' }
);
export type ProviderIncident = {
  id: string;
  scope: string;
  status: 'held' | 'recovering';
  cause: 'account_hold' | 'quota';
  resets_at: string | null;
};
export type ForkedFrom = { source_id: string; source_name: string; inform_fork: boolean };
export type ImportedFrom = { driver: AnyDriver; session_id: string; path: string };
export type StartedBy = { session_id: string; session_name: string; mode: 'ask' | 'on' };
export type WeeklyShare = Numbers<'pct' | 'account_pct' | 'session_cost_usd' | 'account_cost_usd'> &
  Text<'window' | 'since'> & {
    resets_at: string | null;
  };
export type BoardRunningSubagent = {
  id: string;
  name: string;
  kind?: 'delegate';
  reported?: boolean;
};
type SessionActivity = {
  activity: Activity | null;
  background_tasks?: BackgroundTask[];
  runs?: TrackedRun[];
  movable_tools?: MovableTool[];
  auto_reload_status?: AutoReloadStatus | null;
  auto_hibernate_status?: AutoHibernateStatus | null;
  cache_warmth?: CacheWarmth | null;
  cold_cache_status?: ColdCacheStatus | null;
  mcp_activity?: McpActivity | null;
};
type BoardSwitch =
  | 'delegate_agy'
  | 'codebase_memory'
  | 'rtk_filter'
  | 'redirect_questions_to_manager'
  | 'redirect_approvals_to_manager'
  | 'cold_cache_guard';
type Overrides<Key extends keyof Settings> = { [K in Key]: Settings[K] | null };
type SessionOverrides = ChildSettings &
  Record<BoardSwitch, boolean | null> &
  Overrides<ManagerPolicy | 'draft_wait_seconds' | 'auto_reload' | 'native_spawn' | 'guardrails'> &
  ContinueSettings &
  HibernateSettings &
  MessageAlertSettings;
type SessionDetails = Text<'driver' | 'dir' | 'started' | 'summary'> &
  NullableText<'session_id' | 'claude_name' | 'model' | 'effort'> &
  OptionalText<'screen' | 'repo' | 'branch' | 'parent'> &
  OptionalText<'hibernated_ts' | 'auto_hibernate_since'> &
  OptionalText<'chat_seen_ts' | 'chat_read_ts'> & {
    started_by?: StartedBy;
    /** The stable id, kept through renames (night R2). */
    id?: string;
    kind?: 'sdk' | 'screen';
    agent?: string;
    /** What the driver can do; a missing flag counts as false. */
    capabilities?: Capabilities;
    role: Role;
    running: boolean;
    hibernated?: boolean;
    waking?: boolean;
    /** Reload holds sends for the replacement runner while the old runner exits. */
    reloading?: boolean;
    provider_incident?: ProviderIncident;
    /** Claude's registry status; 'shell' still comes from screen sessions in old logs. */
    status: 'idle' | 'busy' | 'waiting' | 'shell' | 'unknown';
    harness: Harness;
    flotilla_code?: FlotillaCode;
    usage: UsageSummary;
    attention: AttentionReason[];
    worktree?: ManagedWorktree | null;
    /** The user's flags, in the order set (spec F2). */
    flags: string[];
    workspaces: string[];
    notes: Note[];
    /** How full the context window is (spec X1); `window` and `pct` are null for an unknown model. */
    context: { used: number; window: number | null; pct: number | null } | null;
    weekly_share?: WeeklyShare | null;
    running_subagents?: BoardRunningSubagent[];
    draft?: string;
    draft_version?: string;
    draft_wait_held?: {
      count: number;
      release_at: string;
      previews: { kind: string; sender?: string; id?: string }[];
    } | null;
    compactions: number;
    /** Null inherits the board threshold, zero disables automatic compaction. */
    compact_context_tokens?: number | null;
    /** Whether its connected runner can compact by itself; null while none is connected. */
    auto_compact_ready?: boolean | null;
    compact?: 'handoff' | 'missing' | null;
    /** Why the handoff failed, when `compact` is `missing` and a reason was recorded; else null. */
    compact_reason?: string | null;
    compact_dismissed?: boolean;
    switch_progress?: {
      phase: 'stopping' | 'handoff' | 'starting' | 'resuming';
      started: string;
      reason: string | null;
    };
    error?: { text: string; ts: string } | null;
    usage_pause?: {
      until: string;
      driver: string;
      window?: 'pause_five_hour_pct' | 'pause_weekly_pct';
    } | null;
    continue_plan?: ContinuePlan | null;
    /** Details of the last automatic reload, or null when none. */
    auto_reload_last?: {
      ts: string;
      from_commit: string | null;
      commit: string | null;
      reasons?: string[];
    } | null;
    native_auto_compact?: NativeAutoCompact | null;
    /** ISO timestamp when unread alerting last turned on for this session, or null. */
    new_message_alert_since?: string | null;
    chat_unread_count?: number;
    delegates_running?: number;
    forked_from?: ForkedFrom;
    imported_from?: ImportedFrom | null;
  };
export type Session = SessionDetails & SessionActivity & Partial<SessionOverrides>;
export type DriverModels = {
  models: { id: string; name: string }[];
  default: string | null;
};
/** Delegation and codebase memory default to on. Other switches default to off. */
export type Board = Partial<Record<BoardSwitch, boolean>> &
  Partial<Pick<Settings, 'native_spawn' | 'new_message_alert'>> &
  Partial<Pick<Settings, 'cold_cache_min_tokens' | 'cold_cache_idle_seconds'>> & {
    harness_sha: string | null;
    artifact_roots?: string[];
    sessions: Record<string, Session>;
    driver_models?: Partial<Record<string, DriverModels>>;
    driver_capabilities?: Partial<Record<string, Partial<Capabilities>>>;
    default_efforts?: Partial<Record<string, string>>;
    codebase_memory_available?: boolean;
    /** How many jobs look forgotten; null before the first process sample. */
    forgotten_jobs?: number | null;
  };
export type SessionRow = Session & { name: string };
export type ToolCall = { tool: string; seconds: number; at: string };
export type TranscriptUsage = UsageSummary & {
  tools: Record<string, { calls: number; seconds: number }>;
  slowest: ToolCall[];
  by_model: Record<string, Tokens & { cost_usd: number | null }>;
};
export type SubagentUsage = TranscriptUsage & { id: string; description: string };
export type SessionUsage = Record<'session' | 'total', TranscriptUsage> & {
  subagents: SubagentUsage[];
};

export { can } from './capabilities';

/** The board: every flotilla session with its state and usage (spec D1). */
export const fetchBoard = api.read<Board>('/api/board');

export function boardRows(board: Board): SessionRow[] {
  return Object.entries(board.sessions)
    .map(([name, session]) => ({ ...session, name }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function tokenTotal(tokens: Tokens): number {
  return (
    tokens.input + tokens.output + tokens.cache_write_5m + tokens.cache_write_1h + tokens.cache_read
  );
}

type Reply = { message: string };

/** `typing` and `failed` are states of items typed into screens, in old logs. */
export const QUEUE_STATES = ['queued', 'typing', 'sent', 'failed', 'cancelled'] as const;
type Delivery = Text<'id' | 'text' | 'ts'> & NullableText<'sent_ts' | 'reason'>;
export type QueueItem = Delivery & {
  state: (typeof QUEUE_STATES)[number];
  /** Oldest first. Empty when next, absent when no longer held by the driver. */
  waiting_behind?: QueuedInput[];
};
export type QueuedInput = { kind: 'user' | 'peer' | 'alert'; ref: string | null };

function inputCount(kind: QueuedInput['kind'], count: number): string {
  if (kind === 'user') return `${count} of your messages`;
  if (kind === 'peer') return count === 1 ? '1 peer message' : `${count} peer messages`;
  return count === 1 ? '1 alert' : `${count} alerts`;
}

export function waitingBehindLabel(ahead: QueuedInput[]): string {
  if (!ahead.length) return 'next';
  const parts = (['peer', 'user', 'alert'] as const)
    .map((kind) => [kind, ahead.filter((input) => input.kind === kind).length] as const)
    .filter(([, count]) => count > 0)
    .map(([kind, count]) => inputCount(kind, count));
  const last = parts.pop()!;
  return `waiting behind ${parts.length ? `${parts.join(', ')} and ${last}` : last}`;
}

export function queuedInputLabel(input: QueuedInput): string {
  if (input.kind === 'alert') return 'an alert';
  const noun = input.kind === 'peer' ? 'peer message' : 'your message';
  return input.ref ? `${noun} ${input.ref}` : noun;
}

export function nextInLine(queue: QueueItem[]): QueuedInput | null {
  const newest = [...queue].reverse().find((item) => item.state === 'sent');
  return newest?.waiting_behind?.[0] ?? null;
}

const sessionPost = <Input, Result = Input>(action: api.SessionAction<'post'>, key?: string) =>
  api.postItem<Input, Result>(`/api/sessions/{name}/${action}`, key);

const send = sessionPost<object, { id: string; state: 'queued' }>('send');
export function sendText(
  name: string,
  text: string,
  signal: AbortSignal,
  reviewSessionId?: string,
  expectedDraftVersion?: string,
) {
  const body = reviewSessionId
    ? { text, preserve_draft: true, expected_session_id: reviewSessionId }
    : { text, expected_draft_version: expectedDraftVersion };
  return send(name, body, signal);
}

export const saveSessionDraft = (
  name: string,
  text: string,
  draftVersion: string,
  signal?: AbortSignal,
) =>
  api.json<{ draft: string }>(
    api.client.PUT('/api/sessions/{name}/draft', {
      params: { path: { name } },
      body: { text, draft_version: draftVersion },
      signal,
    }),
  );

export const queuedImageUrl = (name: string, id: string, k: number) =>
  api.sessionPath(name, `queue/${encodeURIComponent(id)}/images/${k}`);

/** A running subagent: its runner reports it running, or it was written to in the last 60 s. */
export type RunningSubagent = Text<'id' | 'description'> & {
  last_activity: Activity | null;
  since: string | null;
};
export type AgentTask = Text<'id' | 'subject'> & {
  activeForm?: string | null;
  status: 'pending' | 'in_progress' | 'completed' | 'skipped' | 'failed';
};
export type BackgroundTask = Text<'id' | 'kind' | 'command' | 'started_at'> & {
  waits_for: string | null;
};
export type MovableTool = { tool_use_id: string; tool: string; since: string };

export const RUN_STATES = ['running', 'paused', 'stalled', 'ended', 'failed'] as const;
export type RunState = (typeof RUN_STATES)[number];
export type RunProgress = OptionalText<'unit' | 'rate' | 'eta' | 'note' | 'pause_reason'> &
  Partial<Record<'paused' | 'finished' | 'failed', boolean>> & {
    /** null only when the run's first progress line was its final one, without `done` */
    done: number | null;
    total?: number | null;
    eta_seconds?: number | null;
    summary?: Record<string, unknown> | null;
  };
export type TrackedRun = Text<'id' | 'name' | 'log' | 'started_ts'> &
  NullableText<'last_progress_ts' | 'last_line_ts' | 'ended_ts' | 'outcome'> & {
    session?: string;
    pid: number | null;
    pid_start?: number | null;
    stall_minutes: number;
    state: RunState;
    progress: RunProgress | null;
    pause_reason?: string | null;
    summary?: Record<string, unknown> | null;
    last_lines: string | string[] | null;
    from_before_restart?: boolean;
    oom_killed?: boolean;
    oom_kill_id?: string | null;
  };

export const isLiveRun = (run: Pick<TrackedRun, 'state'>) =>
  run.state === 'running' || run.state === 'paused' || run.state === 'stalled';

/** Whether a run ended with its own `"finished": true` line, not just by its process exiting. */
export const isFinishedRun = (run: Pick<TrackedRun, 'state' | 'progress'>) =>
  run.state === 'ended' && run.progress?.finished === true;

export const runRate = (run: Pick<TrackedRun, 'progress'> & Partial<Pick<TrackedRun, 'state'>>) =>
  run.state && !isLiveRun({ state: run.state }) ? null : run.progress?.rate || null;

export function formatRunCount(progress: RunProgress): string {
  const done = progress.done ?? '-';
  return progress.total == null ? String(done) : `${done}/${progress.total}`;
}

/** Round down so an unfinished run never shows 100%. */
export function runProgressPercent(progress: RunProgress | null | undefined): number | null {
  if (!progress || progress.done === null || progress.total == null || progress.total <= 0)
    return null;
  return Math.max(0, Math.min(100, Math.floor((progress.done / progress.total) * 100)));
}

export function runLastLinesText(lastLines: string | string[] | null | undefined): string {
  if (!lastLines) return '';
  return Array.isArray(lastLines) ? lastLines.join('\n') : lastLines;
}

type PausableRun = Partial<Pick<TrackedRun, 'pause_reason' | 'progress'>>;
type TimedRun = Pick<TrackedRun, 'progress'> &
  Partial<Pick<TrackedRun, 'state' | 'last_progress_ts' | 'last_line_ts' | 'started_ts'>>;

export function runEndClock(run: TimedRun): string | null {
  if (run.state && !isLiveRun({ state: run.state })) return null;
  const etaSeconds = run.progress?.eta_seconds;
  if (typeof etaSeconds !== 'number' || !Number.isFinite(etaSeconds) || etaSeconds < 0) {
    return null;
  }
  const baseTs = run.last_progress_ts ?? run.last_line_ts ?? run.started_ts;
  const baseMs = baseTs ? Date.parse(baseTs) : Number.NaN;
  if (!Number.isFinite(baseMs)) return null;
  const endIso = new Date(baseMs + etaSeconds * 1000).toISOString();
  return (formatTimestamp(endIso) ?? '').slice(11, 16) || null;
}

export function formatRunEta(run: TimedRun): string | null {
  if (run.state && !isLiveRun({ state: run.state })) return null;
  const etaText = run.progress?.eta?.trim() || null;
  const endTime = runEndClock(run);
  return etaText && endTime ? `${etaText} (${endTime})` : (etaText ?? endTime);
}

export function formatRunPause(run: PausableRun): string {
  const reason = (run.pause_reason ?? run.progress?.pause_reason)?.trim();
  return reason ? `paused: ${reason}` : 'paused';
}

export function formatRunSummary(run: TimedRun & PausableRun & { name: string }): string {
  const { progress, name, state } = run;
  const parts = [name];
  if (progress) {
    const pct = runProgressPercent(progress);
    const unit = progress.unit ? ` ${progress.unit}` : '';
    parts[0] += ` ${formatRunCount(progress)}${unit}${pct === null ? '' : ` (${pct}%)`}`;
    const rate = runRate(run);
    if (rate) parts.push(rate);
    const eta = formatRunEta(run);
    if (eta) parts.push(`ETA ${eta}`);
  }
  if (state === 'paused') parts.push(formatRunPause(run));
  return parts.join(' · ');
}

export function formatRunLiveSummary(run: TrackedRun): string {
  const summary = formatRunSummary(run);
  return run.state === 'stalled' ? `${summary} (stalled)` : summary;
}
export type SessionStatusColor = 'processing' | 'warning' | 'cyan' | 'default';

type StatusFields = Pick<Session, 'status' | 'reloading' | 'waking' | 'background_tasks' | 'runs'>;
type StatusInfo = { label: string; color: SessionStatusColor; tips: string[] };
export function sessionStatusInfo(session: StatusFields): StatusInfo {
  const { status, reloading, waking, background_tasks, runs } = session;
  if (waking) return { label: 'waking', color: 'processing', tips: [] };
  if (reloading) return { label: 'reloading', color: 'processing', tips: [] };
  const tasks = background_tasks ?? [];
  const live = runs?.filter(isLiveRun) ?? [];
  const tips = [
    ...live.map(formatRunLiveSummary),
    ...tasks.map((task) => `${task.kind}: ${task.waits_for || task.command}`),
  ];
  const idle = status === 'idle';
  const parts: string[] = [];
  if (live.length) parts.push(`${live.length} ${live.length === 1 ? 'run' : 'runs'}`);
  if (tasks.length) {
    const count = `${tasks.length} background`;
    parts.push(idle ? `waiting on ${count} ${tasks.length === 1 ? 'task' : 'tasks'}` : count);
  }
  const busy = status === 'busy' || (idle && live.some((run) => run.state === 'running'));
  const warning = status === 'waiting' || (idle && live.some((run) => run.state === 'stalled'));
  const background = idle && !live.length && tasks.length;
  const color = warning ? 'warning' : busy ? 'processing' : background ? 'cyan' : 'default';
  const label = parts.length ? `${status} · ${parts.join(idle ? ', ' : ' · ')}` : status;
  return { label, color, tips };
}

export function formatRunFinalSummary(summary: Record<string, unknown> | null | undefined): string {
  if (!summary || typeof summary !== 'object') return '';
  return Object.entries(summary)
    .map(([key, value]) => {
      const text =
        value !== null && typeof value === 'object'
          ? JSON.stringify(value)
          : String(value).replace(/\s+/g, ' ').trim();
      return `${key}=${text}`;
    })
    .join(', ');
}

export const fetchRuns = api.read<TrackedRun[]>('/api/runs');
export type Doing = SessionActivity & {
  tasks: AgentTask[];
  subagents: RunningSubagent[];
  watches?: Watch[];
  /** The session's processes and containers, heaviest first; empty before the first sample. */
  jobs?: ProcessItem[];
};

const sessionAction = <T = Reply>(action: api.SessionAction<'post'>) =>
  api.itemAction<T>(`/api/sessions/{name}/${action}`);

export const fetchSessionUsage = api.sessionGet<SessionUsage>('usage');
export const fetchQueue = api.sessionGet<QueueItem[]>('queue');
export const fetchDoing = api.sessionGet<Doing>('doing');
export const fetchHandoffPacket = api.sessionGet<HandoffStatePacket>('handoff-packet');
export const fetchSnapshots = api.sessionGet<Snapshot[]>('snapshots');
export const fetchSubagents = api.sessionGet<Subagent[]>('subagents');
export const fetchCompactions = api.sessionGet<Compaction[]>('compactions');
export const fetchMemory = api.sessionGet<Memory>('memory');

export const interruptSession = sessionAction('interrupt');
export const stopSession = sessionAction('stop');
export const resumeSession = sessionAction('resume');
export const forgetSession = sessionAction('forget');
export const undoMemory = sessionAction<unknown>('memory/undo');
export const dismissHandoffWarning = sessionAction<{ ok: true }>('handoff-warning/dismiss');
export const resumeUsage = sessionAction<{ ok: boolean }>('resume-usage');
export const flushWakeups = sessionAction<FlushWakeupsResult>('flush-wakeups');

type Editable = { flags: string[]; model: string; role: SessionRole };
const sessionField = <K extends keyof Editable>(key: K) =>
  sessionPost<Editable[K], Pick<Editable, K>>(key, key);

export const renameSession = sessionPost<string, Reply>('rename', 'name');
export const setSummary = sessionPost<string, { summary: string }>('summary', 'text');
export const setFlags = sessionField('flags');
export const setModel = sessionField('model');
export const reloadSession = sessionPost<boolean, Reply>('reload', 'interrupt');
export const saveMemoryIndex = sessionPost<string, unknown>('memory-index', 'text');
export const allowAutoContinue = sessionPost<string, ContinueSettings>(
  'allow-auto-continue',
  'error_ts',
);
export const markSessionRead = sessionPost<string, { chat_read_ts: string | null }>('read', 'ts');

export const createChildAgent = sessionPost<NewChildAgentInput, CreatedChildAgent>('agents');
export const setChildSettings = sessionPost<ChildSettingsInput, ChildSettings>('child-settings');
export const uploadImage = sessionPost<{ name: string; media_type: string; data: string }, Upload>(
  'uploads',
);

export const backgroundTool = api.sessionItemAction<{ backgrounded: boolean }>(
  '/api/sessions/{name}/tools/{tool_use_id}/background',
);
export const cancelQueued = api.sessionItemAction(
  '/api/sessions/{name}/queue/{send_id}/{action}',
  {},
  'cancel',
);
export const deleteMemoryFile = api.sessionItemAction('/api/sessions/{name}/memory/{file}/delete');
export const stopSubagent = api.sessionItemAction<Reply>(
  '/api/sessions/{name}/subagents/{agent_id}/stop',
);
export const restoreSnapshot = api.sessionItemAction<SnapshotReply>(
  '/api/sessions/{name}/snapshots/{version}/restore',
  { interrupt: true },
);

/** A saved conversation of a session (Safe compact): numbered per session, newest first in a list. */
export type Snapshot = Text<'version' | 'ts' | 'session_id'> &
  NullableText<'model' | 'effort' | 'claude_version' | 'flotilla_commit'> &
  NullableText<'restored_from' | 'handoff_reason'> &
  Numbers<'files' | 'bytes'> & {
    driver?: string;
    context_pct: number | null;
    cost_usd: number | null;
    reason: 'clear' | 'restore' | 'switch-agent';
    handoff: boolean;
  };
export type Handoff = { version: string; ts: string; text: string };
export type SnapshotReply = { ok: true; message: string; snapshot: string | null };

export function clearSession(name: string, prompt: string, signal: AbortSignal, compact = false) {
  const body = {
    interrupt: true,
    ...(prompt.trim() ? { prompt } : {}),
    ...(compact ? { compact } : {}),
  };
  return sessionPost<object, SnapshotReply>('clear')(name, body, signal);
}

export type HandoffStatePacket = {
  session: Pick<SessionRow, 'name' | 'driver' | 'model' | 'dir' | 'summary'>;
  git:
    | (Text<'repo_root' | 'branch' | 'diff_stat'> & {
        head: string | null;
        is_worktree: boolean;
        status: string[];
        status_truncated: number;
      })
    | null;
  cards: { id: string; title: string; state: string; spec: string | null }[];
  tasks: { subject: string; status: string }[];
  notes: { id: string; text: string }[];
  starred_files: { kind: 'path' | 'abs'; value: string }[];
  workspaces: Required<Pick<Workspace, 'id' | 'name' | 'facts' | 'starred_files'>>[];
  recent_handoff: { version: string; ts: string | null; excerpt: string } | null;
  formatted: string;
};

type SwitchAgent = Pick<NewSession, 'driver' | 'model' | 'effort'> & {
  from_driver?: string;
  prompt?: string;
  interrupt?: boolean;
  include_state_packet?: boolean;
};
export const switchAgent = sessionPost<SwitchAgent, Reply>('switch-agent');

export const MISSING_COMPACT_HANDOFF =
  'Compact handoff unavailable. Restore the saved snapshot to recover the previous conversation.';

export function missingHandoffText(reason?: string | null): string {
  return reason
    ? `Compact handoff unavailable: ${reason}. Restore the saved snapshot to recover the previous conversation.`
    : MISSING_COMPACT_HANDOFF;
}

export const fetchHandoff = (name: string, version: string, signal: AbortSignal) =>
  api.json<Handoff>(
    api.client.GET('/api/sessions/{name}/snapshots/{version}/handoff', {
      params: { path: { name, version } },
      signal,
    }),
  );

const SNAPSHOT_TIME = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short' });

export const snapshotTime = (ts: string) => SNAPSHOT_TIME.format(new Date(ts));

export function setEffort(name: string, effort: Effort, interrupt: boolean, signal: AbortSignal) {
  return sessionPost<object, { effort: string }>('effort')(name, { effort, interrupt }, signal);
}

export const answerQuestion = api.sessionItem<Record<string, string>>(
  '/api/sessions/{name}/questions/{question_id}/answer',
  'answers',
);

/** Hook delivery goes to the subagent directly, main delivery via its parent. */
export type SubagentSend = Delivery & {
  via: 'hook' | 'main';
  state: 'queued' | 'forwarded' | 'sent' | 'failed';
};
export type DelegateAccess = 'full' | 'edit' | 'read';
export type NewChildAgentInput = OptionalText<'name' | 'model' | 'prompt' | 'dir' | 'base'> &
  ChildSettingsInput & {
    driver?: Driver;
    effort?: Effort | null;
    worktree?: boolean;
    fork_from?: string;
    inform_fork?: boolean;
  };
export type CreatedChildAgent = Text<'name' | 'id' | 'parent' | 'message'> &
  ChildSettings & {
    driver: Driver;
    forked_from?: ForkedFrom;
  };
export type ChildSettingsInput = Partial<ChildSettings>;
export type ChildSettings = {
  title: string | null;
  isolated: boolean;
  /** Whether a child agent sends turn-completion/error alerts to its parent. */
  notify_parent: boolean;
};
export type Subagent = OptionalText<'model' | 'error'> &
  NullableText<'started' | 'updated' | 'type'> & {
    id: string;
    kind?: 'delegate';
    agent?: string;
    access?: DelegateAccess;
    cwd?: string;
    started_by?: 'agent' | 'user';
    notify_session?: boolean;
    notify_lifecycle?: boolean;
    status?: 'running' | 'done' | 'failed' | 'timeout' | 'stopped';
    description: string;
    state: 'running' | 'finished' | 'done' | 'stopped' | 'failed';
    activity: Activity | null;
    tokens: number;
    cost_usd: number | null;
    context?: Session['context'];
    latest?: { ts: string | null; kind: 'tool' | 'text' | 'thinking'; text: string } | null;
    steps?: number;
    sends: SubagentSend[];
  };

export const subagentChatPath = (name: string, id: string) =>
  api.sessionPath(name, `subagents/${encodeURIComponent(id)}/chat`);

export const sendToSubagent = api.sessionItem<string, SubagentSend>(
  '/api/sessions/{name}/subagents/{agent_id}/send',
  'text',
);

export const livePath = (name: string) => api.sessionPath(name, 'live');

export function driverModelOptions(reported: DriverModels | undefined) {
  return reported?.models.map(({ id, name }) => {
    const isDefault = id === reported.default;
    const namedDefault = isDefault && /\bdefault\b/i.test(name);
    const label = name === id || (id === 'default' && namedDefault) ? name : `${name} (${id})`;
    return { value: id, label: isDefault && !namedDefault ? `${label} (default)` : label };
  });
}

export { SESSION_NAME_RE, deriveChildName } from './childName';

export const CLAUDE_MODELS = ['opus', 'sonnet', 'haiku'] as const;

export const MODEL_SUGGESTIONS: Record<Driver, { value: string }[]> = {
  claude: CLAUDE_MODELS.map((value) => ({ value })),
  antigravity: [
    'gemini-4-neon-high',
    'gemini-4-neon-xhigh',
    'gemini-4-neon-medium',
    'gemini-4-carbon-high',
    'gemini-4-carbon-medium',
    'gemini-4-hydrogen-high',
    'gemini-4-hydrogen-medium',
    'claude-opus-5-5-medium',
    'claude-sonnet-5-5-medium',
  ].map((value) => ({ value })),
  codex: [],
  opencode: [],
};

export const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'] as const;
export type Effort = (typeof EFFORTS)[number];

export const SUMMARY_CHARS = 2000;

/** One row of `POST /api/sessions` (spec C7, C10, C11); absent keys take the server's defaults. */
export type NewSession = Partial<Text<'model' | 'dir' | 'repo' | 'base' | 'task' | 'summary'>> & {
  name: string;
  driver: AnyDriver;
  role: Role;
  effort?: Effort;
  speaks_to: string[];
};

export type NewSessionResult =
  { name: string; ok: true; message: string } | { name: string; ok: false; detail: string };

export const createSessions = api.post<NewSession[], NewSessionResult[]>(
  '/api/sessions',
  'sessions',
);

export type Compaction = Record<'pre_tokens' | 'post_tokens' | 'duration_ms', number | null> & {
  ts: string;
  trigger: 'auto' | 'manual' | null;
  auto: boolean;
};
export type MemoryFile = Text<'file' | 'text' | 'mtime'> &
  NullableText<'name' | 'description' | 'type'>;

/** Claude Code's memory of the session's project: the index and the files, newest first (Z2). */
export type Memory = { dir: string; index: string | null; files: MemoryFile[] };
export type MemoryFields = Text<'name' | 'description' | 'type' | 'text'>;

export const saveMemoryFile = api.sessionItem<Partial<MemoryFields>>(
  '/api/sessions/{name}/memory/{file}',
);

export const createMemoryFile = (
  name: string,
  file: string,
  fields: MemoryFields,
  signal: AbortSignal,
) => sessionPost<object, unknown>('memory')(name, { file, ...fields }, signal);

export type Upload = { path: string; media_type: string; bytes: number };

export function showsHandoffWarning(
  session: Pick<SessionRow, 'compact' | 'compact_dismissed'>,
): boolean {
  return session.compact === 'missing' && !session.compact_dismissed;
}
export type ContinuePlan = NullableText<'at' | 'reason'> & {
  state: 'off' | 'waiting' | 'waiting_report' | 'due' | 'sent' | 'skipped';
  windows: string[];
  week_left: number | null;
  week_left_pct: number;
};

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function continueTime(at: Date, now: Date): string {
  const time = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
  const sameDay = at.toDateString() === now.toDateString() && !Number.isNaN(at.getTime());
  return sameDay ? time : `${MONTHS[at.getMonth()]} ${at.getDate()} ${time}`;
}

const percent = (share: number) => `${Math.floor(share * 100)}%`;

const WAITING_REPORT = 'Continues when a usage report shows the limit has reset';
const SKIPPED_TEXT: Record<string, string> = {
  weekly_unknown: 'Not continued: weekly usage unknown',
  stopped: 'Not continued: the session was stopped',
  repeat: 'Not continued: the limit was hit again soon after an automatic continue',
};

export function continuePlanText(plan: ContinuePlan | null, now: Date): string | null {
  if (plan === null) return null;
  switch (plan.state) {
    case 'off':
      return 'Automatic continue is off';
    case 'waiting': {
      if (plan.at === null) return WAITING_REPORT;
      const when = continueTime(new Date(plan.at), now);
      const start = `Continues ${when.includes(' ') ? when : `at ${when}`}`;
      if (plan.week_left_pct === 0) return start;
      const left = plan.week_left === null ? 'unknown' : percent(plan.week_left);
      return `${start} if more than ${plan.week_left_pct}% of the week is left (now ${left})`;
    }
    case 'waiting_report':
      return WAITING_REPORT;
    case 'due':
      return 'Continuing now';
    case 'sent':
      return 'Continued automatically';
    case 'skipped':
      if (plan.reason === 'weekly_low' && plan.week_left !== null) {
        return `Not continued: ${percent(plan.week_left)} of the week left, needs more than ${plan.week_left_pct}%`;
      }
      return SKIPPED_TEXT[plan.reason ?? ''] ?? 'Not continued';
  }
}

type ContinueSettings = Overrides<'auto_continue' | 'continue_week_left_pct'> &
  Partial<Overrides<'pause_five_hour_pct' | 'pause_weekly_pct'>>;
export type SessionRole = 'worker' | 'manager';

const override = <K extends keyof Session & keyof Settings>(action: api.SessionSetting, key: K) => {
  type Value = Settings[K] | null;
  return sessionPost<Value, Record<K, Value>>(`${action}-settings`, key);
};

export const setDraftWait = override('draft-wait', 'draft_wait_seconds');
export const deliverHeld = sessionPost<object, { released: number }>('deliver-held');
export const setCompactContextTokens = override('compact', 'compact_context_tokens');
export const setReloadSettings = override('reload', 'auto_reload');
export const setDelegateSettings = override('delegate', 'delegate_agy');
export const setCodebaseMemorySettings = override('codebase-memory', 'codebase_memory');
export const setRtkSettings = override('rtk', 'rtk_filter');
export const setQuestionRedirectSettings = override(
  'question-redirect',
  'redirect_questions_to_manager',
);
export const setApprovalRedirectSettings = override(
  'approval-redirect',
  'redirect_approvals_to_manager',
);
export const setColdCacheSettings = override('cold-cache', 'cold_cache_guard');
export const setContinueSettings = sessionPost<ContinueSettings>('continue-settings');
export const setGuardrailSettings = sessionPost<Overrides<'guardrails'>>('guardrail-settings');
export const setMessageAlertSettings = sessionPost<MessageAlertSettings>('message-alert-settings');
export const setHibernateSettings = sessionPost<HibernateSettings>('hibernate-settings');
export const setSessionRole = sessionField('role');
export const setNativeSpawnSettings = override('native-spawn', 'native_spawn');

export function setManagerPolicy<K extends ManagerPolicy>(
  name: string,
  field: K,
  mode: ManagerMode | null,
  signal: AbortSignal,
): Promise<Record<K, ManagerMode | null>> {
  const action = field.replaceAll('_', '-') as Extract<api.SessionSetting, `manager-${string}`>;
  return override(action, field)(name, mode, signal);
}

/** Save the override for the driver this form was opened on. */
export function setNativeAutoCompactSettings(
  name: string,
  driver: string,
  native_auto_compact: NativeAutoCompact | null,
  signal: AbortSignal,
) {
  return sessionPost<object, { native_auto_compact: NativeAutoCompact | null }>(
    'native-auto-compact-settings',
  )(name, { driver, native_auto_compact }, signal);
}
export type DriverApproval = Text<'id' | 'session_id' | 'driver_question_id' | 'question' | 'ts'> &
  NullableText<'session' | 'tool_use_id' | 'tool' | 'resolved_ts'> &
  NullableText<'routed_to' | 'routed_to_id' | 'routed_message_id'> &
  NullableText<'escalated_ts' | 'escalated_reason'> &
  NullableText<'answer' | 'decision_kind' | 'answered_by' | 'answered_by_id'> & {
    questions: AskQuestion[];
    resolution_reason: 'answered' | 'cancelled' | null;
    answered_via: 'manager' | 'user' | null;
  };

export const fetchDriverApprovals = (session: string, signal: AbortSignal) =>
  api.json<DriverApproval[]>(
    api.client.GET('/api/driver-approvals', { params: { query: { session } }, signal }),
  );

export type MessageAlertSettings = Overrides<'new_message_alert' | 'new_message_alert_minutes'>;
export type SessionSeenResult = { chat_seen_ts: string | null; changed: boolean; resolved: number };

export function markSessionSeen(name: string, ts: string | null, signal?: AbortSignal) {
  const timeout = signal ?? AbortSignal.timeout(10_000);
  return sessionPost<object, SessionSeenResult>('seen')(name, ts ? { ts } : {}, timeout);
}

export type HibernateSettings = Overrides<'auto_hibernate' | 'auto_hibernate_minutes'>;
export type CacheWarmth = Numbers<'idle_seconds' | 'ttl_seconds' | 'remaining_seconds'> & {
  state: 'warm' | 'cold';
  ttl_source: 'default' | '1h';
};
export type HeldWakeup = Text<'kind' | 'preview'> &
  NullableText<'from' | 'id' | 'ts'> & {
    category: 'alert' | 'peer';
  };

export type ColdCacheReason =
  | 'not_sdk'
  | 'not_running'
  | 'disabled'
  | 'no_prompt_cache'
  | 'busy'
  | 'idle_unknown'
  | 'warm'
  | 'context_unknown'
  | 'below_min_tokens'
  | 'cold_high_context';
export type ColdCacheStatus = Numbers<'min_tokens' | 'idle_threshold_seconds' | 'held_count'> & {
  enabled: boolean;
  holding: boolean;
  reason: ColdCacheReason;
  context_used: number | null;
  idle_seconds: number | null;
  held_wakeups: HeldWakeup[];
};
export type FlushWakeupsResult = { ok: true; flushed: number; alerts: number; peers: number };
