// Dev only (FLOTILLA_MOCK=1 npm run dev): fixture answers for the flotilla API, shaped as the spec fixes
// them, so the page can be checked without `flotilla serve`. Never part of the build.
import { createHash, randomUUID } from 'node:crypto';
import type { IncomingMessage, ServerResponse } from 'node:http';
import { crc32, deflateSync } from 'node:zlib';
import type { Plugin } from 'vite';
import { sanitizeLocalNext } from '../src/api/auth';
import type { Pair } from '../src/entities/graph/model';
import { SESSION_NAME_RE, deriveChildName } from '../src/entities/sessions/childName';
import type { SecretRequest } from '../src/entities/sessions/chat';
import {
  IMPORT_DRIVERS,
  type ImportConversation,
  type ImportDriver,
} from '../src/entities/sessions/importSessions';
import type {
  AnyDriver,
  CacheWarmth,
  ColdCacheStatus,
  Driver,
  DriverApproval,
} from '../src/entities/sessions/model';
import type { WorkspaceFact, WorkspaceStarredFile } from '../src/entities/workspaces/model';
import {
  type NativeAgentSettings,
  type NativeAutoCompact,
  type NativeAutoCompactDraft,
  type NativeAutoCompactOptions,
  validNativeAutoCompact,
} from '../src/entities/settings/nativeAgentSettings';
import type { ToolStatus } from '../src/entities/settings/model';
import { STARRED_SECTIONS, type StarredSettings } from '../src/entities/starred/model';

const mockTools: ToolStatus[] = [
  {
    name: 'git',
    category: 'required',
    available: true,
    path: '/usr/bin/git',
    version: 'git version 2.53.0',
    install_hint: 'sudo apt install git',
  },
  {
    name: 'claude',
    category: 'driver',
    available: true,
    path: '/home/alice/.local/bin/claude',
    version: '2.1.326 (Claude Code)',
    install_hint: 'npm install -g @anthropic-ai/claude-code',
  },
  {
    name: 'codex',
    category: 'driver',
    available: true,
    path: '/usr/bin/codex',
    version: 'codex-cli 0.167.0',
    install_hint: 'npm install -g @openai/codex',
  },
  {
    name: 'agy',
    category: 'driver',
    available: true,
    path: '/home/alice/.local/bin/agy',
    version: '1.6.4',
    install_hint: 'Install Antigravity CLI (agy) and add it to PATH',
  },
  {
    name: 'opencode',
    category: 'driver',
    available: false,
    path: null,
    version: null,
    install_hint: 'curl -fsSL https://opencode.ai/install | bash',
  },
  {
    name: 'codebase-memory-mcp',
    category: 'optional',
    available: true,
    path: '/home/alice/.local/bin/codebase-memory-mcp',
    version: 'codebase-memory-mcp 0.13.0',
    install_hint: 'Install codebase-memory-mcp on PATH or set FLOTILLA_CODEBASE_MEMORY_BIN',
  },
  {
    name: 'rtk',
    category: 'optional',
    available: false,
    path: null,
    version: null,
    install_hint: 'Install rtk on PATH or set FLOTILLA_RTK_BIN',
  },
  {
    name: 'docker',
    category: 'optional',
    available: true,
    path: '/usr/bin/docker',
    version: 'Docker version 29.1.3',
    install_hint: 'sudo apt install docker.io',
  },
];

const starredSettings = Object.fromEntries(
  STARRED_SECTIONS.map((section) => [section, true]),
) as StarredSettings;
const uiState: Record<string, unknown> = {};
const uiStateRevs: Record<string, number> = {};

const T0 = Date.parse('2026-11-15T00:00:00.000Z');
const at = (seconds: number) => new Date(T0 + seconds * 1000).toISOString();
/** Seconds before the dev server started, so the activity's elapsed time ticks from a small value. */
const ago = (seconds: number) => new Date(Date.now() - seconds * 1000).toISOString();

const tokens = (input: number, output: number, write5m: number, read: number) => ({
  input,
  output,
  cache_write_5m: write5m,
  cache_write_1h: 0,
  cache_read: read,
});

const usage = (busy: number, cost: number | null) => ({
  busy_s: busy,
  model_s: busy * 0.6,
  tools_s: busy * 0.4,
  wall_s: busy * 3,
  tokens: tokens(1600, 45_000, 120_000, 2_400_000),
  cost_usd: cost,
});

const harness = { state: 'current', behind: 0, since: null, loaded: at(1) };

type MockNote = {
  id: string;
  text: string;
  done: boolean;
  ts: string;
  updated_ts: string | null;
  done_ts: string | null;
};

let noteSeq = 0;
const note = (text: string, done = false): MockNote => ({
  id: `n${++noteSeq}`,
  text,
  done,
  ts: at(300 + noteSeq),
  updated_ts: done ? at(900 + noteSeq) : null,
  done_ts: done ? at(900 + noteSeq) : null,
});

/** The round-2 fields of a board session (specs/flotilla-round2.md F2, R3, T1, W3, K2). */
const extras = (
  flags: string[],
  model: string | null,
  effort: string | null,
  workspaces: string[],
  notes: MockNote[],
) => ({
  role: 'worker',
  native_spawn: null,
  native_auto_compact: null,
  attention: [] as string[],
  activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: at(200) } as Record<
    string,
    unknown
  > | null,
  flags,
  claude_name: model ? 'board-frontend' : null,
  model,
  effort,
  workspaces,
  notes,
  context: model ? { used: 734_000, window: 1_000_000, pct: 73.4 } : null,
  weekly_share: model
    ? {
        pct: 4.2,
        window: 'seven_day',
        account_pct: 42.0,
        session_cost_usd: 3.4172,
        account_cost_usd: 34.172,
        since: at(0),
        resets_at: at(7 * 86_400),
      }
    : null,
  running_subagents: [] as { id: string; name: string }[],
  summary: '',
  draft: '',
  draft_version: '',
  compactions: 0,
  background_tasks: [] as Record<string, unknown>[],
  movable_tools: [] as Record<string, unknown>[],
  parent: null as string | null,
  title: null as string | null,
  isolated: false,
  notify_parent: false,
  new_message_alert: null as boolean | null,
  new_message_alert_minutes: null as number | null,
  new_message_alert_since: null as string | null,
  chat_seen_ts: null as string | null,
  guardrails: null as 'off' | 'observe' | 'ask' | null,
  codebase_memory: null as boolean | null,
  rtk_filter: null as boolean | null,
  redirect_questions_to_manager: null as boolean | null,
  redirect_approvals_to_manager: null as boolean | null,
  cold_cache_guard: null as boolean | null,
  cache_warmth: null as CacheWarmth | null,
  cold_cache_status: null as ColdCacheStatus | null,
  manager_start_session: null as 'off' | 'ask' | 'on' | null,
  manager_edit_peers: null as 'off' | 'ask' | 'on' | null,
  manager_control_sessions: null as 'off' | 'ask' | 'on' | null,
  manager_forget_sessions: null as 'off' | 'ask' | 'on' | null,
});

/**
 * sdk-only DR4: every session names its driver and what it can do. The Claude driver can do
 * everything; c1 stands for a later driver ("gemini") with fewer capabilities, to show the badge
 * and the hidden features.
 */
const ALL_CAPABILITIES = Object.fromEntries(
  [
    'streaming',
    'images',
    'questions',
    'subagents',
    'native_spawn',
    'native_auto_compact',
    'delegates',
    'interrupt',
    'set_model',
    'set_effort',
    'usage_left',
    'thinking',
    'compaction',
    'background_tool',
  ].map((flag) => [flag, true]),
);

const board: {
  harness_sha: string;
  default_efforts: Record<string, string>;
  driver_models: Record<string, { models: { id: string; name: string }[]; default: string | null }>;
  driver_capabilities: Record<string, Record<string, boolean>>;
  sessions: Record<string, Record<string, unknown>>;
} = {
  harness_sha: 'b3c0ffee',
  default_efforts: { claude: 'high', codex: 'medium' },
  driver_capabilities: {
    claude: {
      ...ALL_CAPABILITIES,
      snapshots: true,
      compact_clear: true,
      subagents: true,
      background_tool: true,
      questions: true,
      thinking: true,
      compaction: true,
      set_effort: true,
    },
    codex: {
      ...ALL_CAPABILITIES,
      snapshots: true,
      compact_clear: true,
      subagents: false,
      native_spawn: false,
      background_tool: false,
      questions: true,
      thinking: true,
      compaction: true,
      set_effort: true,
    },
    antigravity: {
      ...ALL_CAPABILITIES,
      snapshots: true,
      compact_clear: false,
      subagents: false,
      background_tool: false,
      questions: true,
      thinking: false,
      compaction: false,
      set_effort: false,
    },
    opencode: {
      ...Object.fromEntries(Object.keys(ALL_CAPABILITIES).map((key) => [key, false])),
      streaming: true,
      questions: true,
      interrupt: true,
    },
  },
  driver_models: {
    claude: {
      default: 'opus',
      models: [
        { id: 'opus', name: 'Opus' },
        { id: 'sonnet', name: 'Sonnet' },
      ],
    },
    codex: {
      default: 'gpt-5.4',
      models: [
        { id: 'gpt-5.4', name: 'GPT-5.4' },
        { id: 'gpt-5.4-mini', name: 'GPT-5.4 Mini' },
      ],
    },
    antigravity: {
      default: 'gemini-3-pro-high',
      models: [
        { id: 'gemini-3-pro-high', name: 'Gemini 3 Pro High' },
        { id: 'gemini-2.5-flash', name: 'Gemini 2.5 Flash' },
        { id: 'claude-opus-4-6-thinking', name: 'Claude Opus 4.6 Thinking' },
      ],
    },
    opencode: {
      default: null,
      models: [],
    },
  },
  sessions: {
    w1: {
      agent: 'claude',
      screen: 'flotilla_w1',
      dir: '/home/alice/flotilla/sessions/w1',
      started: at(0),
      running: true,
      status: 'busy',
      session_id: '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e',
      harness,
      usage: usage(1834.2, 3.4172),
      ...extras(
        ['frontend', 'urgent'],
        'claude-opus-5-5',
        'high',
        ['w1'],
        [
          note('Check the **chat** at 390 px', true),
          note('Ask about `result_ts` in the tools\n- second line\n- third line'),
        ],
      ),
      activity: {
        kind: 'tool',
        phase: 'tool',
        tool_use_id: 'toolu_w1_bash',
        tool: 'Bash',
        input: JSON.stringify({ command: 'npm test -- --run', description: 'Run it' }),
        since: ago(34),
      },
      // background-tool D8: the running Bash call can be moved to the background.
      movable_tools: [{ tool_use_id: 'toolu_w1_bash', tool: 'Bash', since: ago(31) }],
      summary: [
        'Owns the **board frontend**: routes, the session page, the chat and the grid.',
        '',
        '- Reviews go to `w2`',
        '- Specs live in `specs/flotilla-round3.md`',
        '- Never pushes; the lead merges',
      ].join('\n'),
      compactions: 1,
      flotilla_code: {
        state: 'stale',
        runner_commit: 'a1b2c3d4e5f6',
        serve_commit: 'f9e8d7c6b5a4',
      },
      auto_reload_status: {
        state: 'blocked',
        enabled: true,
        pending_changes: ['code'],
        change_details: ['Flotilla code stale (a1b2c3d -> f9e8d7c)'],
        reasons: ['Session busy', 'Active turn'],
        next_in_seconds: null,
        idle_seconds: null,
        idle_threshold_seconds: 360,
      },
      auto_hibernate_status: {
        state: 'blocked',
        enabled: true,
        reasons: ['Session busy', 'Active turn'],
        next_in_seconds: null,
        idle_seconds: null,
        idle_threshold_seconds: 14400,
      },
      cache_warmth: {
        state: 'warm',
        idle_seconds: 0,
        ttl_seconds: 300,
        remaining_seconds: 300,
        ttl_source: 'default',
      },
      cold_cache_status: {
        enabled: false,
        holding: false,
        reason: 'disabled',
        min_tokens: 50_000,
        idle_threshold_seconds: 300,
        context_used: 734_000,
        idle_seconds: 0,
        held_count: 0,
        held_wakeups: [],
      },
      mcp_activity: {
        attached: ['flotilla', 'codebase-memory-mcp'],
        counts: { flotilla: 5, 'codebase-memory-mcp': 3 },
        recent: [
          {
            server: 'codebase-memory-mcp',
            tool: 'search_graph',
            ts: ago(18),
            duration_ms: 77,
            status: 'ok',
          },
          {
            server: 'flotilla',
            tool: 'peers',
            ts: ago(95),
            duration_ms: 14,
            status: 'ok',
          },
        ],
      },
    },
    w2: {
      agent: 'claude',
      screen: 'flotilla_w2',
      dir: '/home/alice/projects/a-rather-long-folder-name/with/many/levels/below/it',
      started: at(60),
      running: true,
      status: 'waiting',
      session_id: '7d1e2f3a-4b5c-4d6e-8f7a-9b0c1d2e3f4a',
      harness: { state: 'stale', behind: 1, since: at(900), loaded: at(61) },
      usage: usage(42.5, null),
      ...extras(['review'], 'claude-sonnet-5', 'xhigh', ['w1', 'w2'], []),
      summary: 'Reviews frontend MRs against the spec.',
      // handoff-reason: its last Safe compact got no handoff, with the recorded reason.
      compact: 'missing',
      compact_reason: 'the agent reported an error: Prompt is too long',
      attention: ['waiting', 'stale harness', 'refused'],
      auto_reload_status: {
        state: 'waiting_idle',
        enabled: true,
        pending_changes: ['role', 'rtk'],
        change_details: ['Role changed -> manager', 'RTK filter changed -> On'],
        reasons: ['Idle 2m / 6m'],
        next_in_seconds: 240,
        idle_seconds: 120,
        idle_threshold_seconds: 360,
      },
      auto_hibernate_status: {
        state: 'waiting_idle',
        enabled: true,
        reasons: ['Idle 2m / 240m'],
        next_in_seconds: 14280,
        idle_seconds: 120,
        idle_threshold_seconds: 14400,
      },
      cache_warmth: {
        state: 'warm',
        idle_seconds: 120,
        ttl_seconds: 300,
        remaining_seconds: 180,
        ttl_source: 'default',
      },
      cold_cache_status: {
        enabled: false,
        holding: false,
        reason: 'disabled',
        min_tokens: 50_000,
        idle_threshold_seconds: 300,
        context_used: 734_000,
        idle_seconds: 120,
        held_count: 0,
        held_wakeups: [],
      },
      mcp_activity: {
        attached: ['flotilla'],
        counts: { flotilla: 2 },
        recent: [
          {
            server: 'flotilla',
            tool: 'inbox',
            ts: ago(140),
            duration_ms: 21,
            status: 'ok',
          },
        ],
      },
      activity: {
        kind: 'tool',
        phase: 'waiting_input',
        tool: 'Bash',
        input: JSON.stringify({ command: 'git push', description: 'Push it' }),
        since: ago(80),
      },
    },
    t1: {
      agent: 'claude',
      screen: 'claude-t1',
      dir: '/tmp/proj',
      started: at(120),
      running: false,
      status: 'unknown',
      session_id: null,
      harness: { state: 'unknown', behind: null, since: null, loaded: null },
      usage: usage(0, 0),
      ...extras([], null, null, [], []),
      attention: [],
    },
    c1: {
      agent: 'codex',
      screen: 'flotilla_c1',
      dir: '/tmp/work',
      started: at(180),
      running: true,
      status: 'unknown',
      session_id: null,
      harness: { state: 'unknown', behind: null, since: null, loaded: null },
      usage: {
        busy_s: 0,
        model_s: 0,
        tools_s: 0,
        wall_s: 0,
        tokens: tokens(0, 0, 0, 0),
        cost_usd: 0,
      },
      ...extras(['backend', 'urgent'], 'gpt-5.5', 'medium', [], [note('Codex login')]),
      role: 'verifier',
      activity: null,
    },
  },
};

/** Two more busy sessions, between turns and waiting on subagents (spec V1). */
board.sessions.w3 = {
  ...board.sessions.w2,
  screen: 'flotilla_w3',
  status: 'busy',
  harness,
  attention: [],
  summary: 'Writes the tests for round 3.',
  activity: { kind: 'idle', phase: 'model', tool: null, input: null, since: ago(12) },
};
board.sessions.w4 = {
  ...board.sessions.w3,
  screen: 'flotilla_w4',
  summary: 'Leads round 3.',
  activity: {
    kind: 'tool',
    phase: 'subagents',
    tool: 'Agent',
    input: JSON.stringify({ description: 'Write the tests' }),
    since: ago(300),
    names: ['test-writer', 'implementer'],
  },
  movable_tools: [{ tool_use_id: 'toolu_w4_agent', tool: 'Agent', since: ago(300) }],
};
board.sessions.bg1 = {
  ...board.sessions.w3,
  screen: 'flotilla_bg1',
  status: 'idle',
  summary: 'Waits for index rebuild and CI pipeline.',
  activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(420) },
  cold_cache_guard: true,
  cache_warmth: {
    state: 'cold',
    idle_seconds: 420,
    ttl_seconds: 300,
    remaining_seconds: 0,
    ttl_source: 'default',
  },
  cold_cache_status: {
    enabled: true,
    holding: true,
    reason: 'cold_high_context',
    min_tokens: 50_000,
    idle_threshold_seconds: 300,
    context_used: 734_000,
    idle_seconds: 420,
    held_count: 2,
    held_wakeups: [
      {
        category: 'alert',
        kind: 'graph',
        preview: 'You can now message w2.',
        from: null,
        id: null,
        ts: ago(90),
      },
      {
        category: 'peer',
        kind: 'info',
        preview: 'FYI index rebuild progress looks healthy.',
        from: 'w1',
        id: 'm10',
        ts: ago(45),
      },
    ],
  },
  background_tasks: [
    {
      id: 'b_shell_1',
      kind: 'shell',
      command: 'until grep -qE "^EXIT ..." data/rebuild_flnpatbd.log; do sleep 60; done',
      waits_for: null,
      started_at: ago(420),
    },
    {
      id: 'b_mon_1',
      kind: 'monitor',
      command: 'python3 watch_ci.py 48942',
      waits_for: 'GitLab CI pipeline 48942 completion',
      started_at: ago(180),
    },
  ],
};

for (const session of Object.values(board.sessions)) {
  delete session.agent;
  Object.assign(session, { driver: 'claude', capabilities: { ...ALL_CAPABILITIES } });
}
// handoff-reason: w2 lists its snapshots, one of them saved by a Compact that got no handoff.
Object.assign(board.sessions.w2.capabilities as Record<string, boolean>, { snapshots: true });
Object.assign(board.sessions.c1, {
  driver: 'gemini',
  capabilities: { streaming: false, interrupt: true, set_model: true, thinking: false },
});

/** Showcase sessions for the Starred overview and board (specs/starred.md D7). */
const implementerRun = {
  id: 'run_imp_tests',
  session: 'implementer',
  name: 'unit-suite',
  log: '/home/alice/flotilla/sessions/implementer/unit-suite.log',
  pid: 41205,
  stall_minutes: 10,
  started_ts: ago(240),
  state: 'running' as const,
  progress: {
    done: 78,
    total: 100,
    unit: 'tests',
    rate: '4 tests/s',
    eta: '6 s',
    eta_seconds: 6,
  },
  pause_reason: null,
  summary: null,
  last_progress_ts: ago(2),
  last_line_ts: ago(2),
  ended_ts: null,
  outcome: null,
  last_lines: '[78/100] PASS test_starred_ticker.spec.ts',
};

const backfillRun = {
  id: 'run_pb_backfill',
  session: 'photo-backfill',
  name: 'backfill',
  log: '/home/alice/flotilla/sessions/photo-backfill/backfill.flotilla.log',
  pid: 3929245,
  stall_minutes: 15,
  started_ts: ago(10800),
  state: 'stalled' as const,
  progress: {
    done: 683,
    total: 4000,
    unit: 'ranges',
    rate: '92k docs/s',
    eta: '15 h',
    eta_seconds: 54000,
  },
  pause_reason: null,
  summary: null,
  last_progress_ts: ago(980),
  last_line_ts: ago(980),
  ended_ts: null,
  outcome: null,
  last_lines:
    'FLOTILLA_PROGRESS {"done": 683, "total": 4000, "unit": "ranges", "rate": "92k docs/s"}',
};

const parityRun = {
  id: 'run_cd_parity',
  session: 'codex-driver',
  name: 'parity-sync',
  log: '/home/alice/flotilla/sessions/codex-driver/parity-sync.log',
  pid: 51802,
  stall_minutes: 15,
  started_ts: ago(1800),
  state: 'paused' as const,
  progress: {
    done: 14,
    total: 20,
    unit: 'endpoints',
    rate: null,
    eta: '30 min',
    eta_seconds: 1800,
    paused: true,
    pause_reason: 'waiting for rate limit',
  },
  pause_reason: 'waiting for rate limit',
  summary: null,
  last_progress_ts: ago(320),
  last_line_ts: ago(320),
  ended_ts: null,
  outcome: null,
  last_lines:
    'FLOTILLA_PROGRESS {"done": 14, "total": 20, "paused": true, "pause_reason": "waiting for rate limit"}',
};

const e2eSmokeRun = {
  id: 'run_tr_e2e',
  session: 'test-runner',
  name: 'e2e-smoke',
  log: '/home/alice/flotilla/sessions/test-runner/e2e-smoke.log',
  pid: 61402,
  stall_minutes: 10,
  started_ts: ago(420),
  state: 'running' as const,
  progress: {
    done: 64,
    total: 100,
    unit: 'specs',
    rate: '2 specs/s',
    eta: '18 s',
    eta_seconds: 18,
  },
  pause_reason: null,
  summary: null,
  last_progress_ts: ago(3),
  last_line_ts: ago(3),
  ended_ts: null,
  outcome: null,
  last_lines: '[64/100] PASS test_starred_compact.spec.ts',
};

const indexRebuildRun = {
  id: 'run_db_index',
  session: 'db-migrator',
  name: 'index-rebuild',
  log: '/home/alice/flotilla/sessions/db-migrator/index-rebuild.log',
  pid: 62819,
  stall_minutes: 15,
  started_ts: ago(2400),
  state: 'running' as const,
  progress: {
    done: 312,
    total: 500,
    unit: 'shards',
    rate: '8 shards/min',
    eta: '23 min',
    eta_seconds: 1380,
  },
  pause_reason: null,
  summary: null,
  last_progress_ts: ago(11),
  last_line_ts: ago(11),
  ended_ts: null,
  outcome: null,
  last_lines:
    'FLOTILLA_PROGRESS {"done": 312, "total": 500, "unit": "shards", "rate": "8 shards/min"}',
};

Object.assign(board.sessions, {
  implementer: {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_implementer',
    dir: '/home/alice/flotilla-wt/starred',
    started: ago(7200),
    running: true,
    status: 'busy',
    session_id: 'imp-1111-2222-3333',
    harness,
    usage: usage(2420, 4.82),
    ...extras(['frontend', 'phase-1'], 'claude-opus-5-5', 'high', ['w1'], []),
    context: { used: 420_000, window: 1_000_000, pct: 42.0 },
    summary: 'Builds the Starred tab, ActivityTicker, and rollover duration formatters.',
    runs: [implementerRun],
    activity: {
      kind: 'tool',
      phase: 'tool',
      tool_use_id: 'toolu_imp_live',
      tool: 'Bash',
      input: JSON.stringify({ command: 'npm test', description: 'Run frontend tests' }),
      since: ago(3),
    },
  },
  manager: {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_manager',
    dir: '/home/alice/flotilla',
    started: ago(14400),
    running: true,
    status: 'waiting',
    session_id: 'mgr-4444-5555-6666',
    harness,
    usage: usage(1120, 2.14),
    ...extras(['lead'], 'claude-opus-5-5', 'high', ['w1'], []),
    role: 'manager',
    attention: ['waiting'],
    context: { used: 310_000, window: 1_000_000, pct: 31.0 },
    summary: 'Coordinates Phase 1 prototype and Phase 2 backend plan.',
    activity: {
      kind: 'tool',
      phase: 'waiting_input',
      tool: 'ask_user',
      input: JSON.stringify({ question: 'Which DB for phase 2 index?' }),
      since: ago(95),
    },
  },
  'photo-backfill': {
    driver: 'antigravity',
    capabilities: { ...ALL_CAPABILITIES, background_tool: false },
    screen: 'flotilla_photo-backfill',
    dir: '/home/alice/photo-registry',
    started: ago(18000),
    running: true,
    status: 'busy',
    session_id: 'pb-7777-8888-9999',
    harness,
    usage: usage(3890, 3.15),
    ...extras(['warehouse', 'backfill'], 'gemini-3.5-pro', 'high', [], []),
    context: { used: 640_000, window: 1_000_000, pct: 64.0 },
    summary: 'Backfills 4000 photo ranges into the warehouse with tracked run.',
    runs: [backfillRun],
    background_tasks: [
      {
        id: 'bg_pb_1',
        kind: 'shell',
        command: 'python3 backfill_ranges.py --resume',
        waits_for: 'backfill_ranges.py',
        started_at: ago(3600),
      },
    ],
    activity: {
      kind: 'idle',
      phase: 'idle',
      tool: null,
      input: null,
      since: ago(980),
    },
  },
  'codex-driver': {
    driver: 'codex',
    capabilities: {
      ...ALL_CAPABILITIES,
      subagents: false,
      native_spawn: false,
      background_tool: false,
    },
    screen: 'flotilla_codex-driver',
    dir: '/home/alice/flotilla-wt/codex-parity',
    started: ago(9000),
    running: true,
    status: 'busy',
    session_id: 'cd-aaaa-bbbb-cccc',
    harness,
    usage: usage(1540, 1.95),
    ...extras(['codex', 'parity'], 'gpt-5.5', 'medium', [], []),
    context: { used: 280_000, window: 400_000, pct: 70.0 },
    summary: 'Implements Codex driver parity (snapshots, usage_left, tool calls).',
    runs: [parityRun],
    activity: {
      kind: 'text',
      phase: 'model',
      tool: null,
      input: null,
      since: ago(14),
    },
  },
  'usage-watcher': {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_usage-watcher',
    dir: '/home/alice/flotilla',
    started: ago(10800),
    running: true,
    status: 'idle',
    session_id: 'uw-dddd-eeee-ffff',
    harness,
    usage: usage(480, 0.84),
    ...extras(['quota'], 'claude-sonnet-5', 'medium', [], []),
    role: 'verifier',
    attention: ['error', 'overdue'],
    error: { text: 'usage limit, resets 4:36', ts: ago(180) },
    auto_continue: null,
    continue_week_left_pct: null,
    continue_plan: {
      state: 'waiting',
      at: new Date(Date.now() + 47 * 60_000).toISOString(),
      windows: ['five_hour'],
      reason: null,
      week_left: 0.42,
      week_left_pct: 20,
    },
    context: { used: 190_000, window: 200_000, pct: 95.0 },
    summary: 'Monitors 5h and 7d quota windows and reset schedules.',
    activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(180) },
  },
  researcher: {
    driver: 'antigravity',
    capabilities: { ...ALL_CAPABILITIES, background_tool: false },
    screen: 'flotilla_researcher',
    dir: '/home/alice/flotilla',
    started: ago(21600),
    running: true,
    status: 'idle',
    session_id: 'rs-0000-1111-2222',
    harness,
    usage: usage(920, 1.62),
    ...extras(['research'], 'gemini-3.5-pro', 'high', [], []),
    context: { used: 512_000, window: 1_000_000, pct: 51.2 },
    summary: 'Researches orchestrator architectures and Jetski internals.',
    activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(314) },
  },
  'test-runner': {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_test-runner',
    dir: '/home/alice/flotilla-wt/starred',
    started: ago(5400),
    running: true,
    status: 'busy',
    session_id: 'tr-1234-5678-9012',
    harness,
    usage: usage(1320, 2.08),
    ...extras(['tests'], 'claude-sonnet-5', 'medium', ['w1'], []),
    context: { used: 310_000, window: 1_000_000, pct: 31.0 },
    summary: 'Runs Playwright smoke and full pytest integration suite.',
    runs: [e2eSmokeRun],
    activity: {
      kind: 'tool',
      phase: 'tool',
      tool_use_id: 'toolu_tr_live',
      tool: 'Bash',
      input: JSON.stringify({ command: 'pytest tests/e2e' }),
      since: ago(19),
    },
  },
  'doc-sync': {
    driver: 'codex',
    capabilities: {
      ...ALL_CAPABILITIES,
      subagents: false,
      native_spawn: false,
      background_tool: false,
    },
    screen: 'flotilla_doc-sync',
    dir: '/home/alice/flotilla',
    started: ago(12600),
    running: true,
    status: 'idle',
    session_id: 'ds-2345-6789-0123',
    harness,
    usage: usage(640, 0.94),
    ...extras(['docs'], 'gpt-5.5', 'low', [], []),
    context: { used: 140_000, window: 400_000, pct: 35.0 },
    summary: 'Keeps panel-ui.md and design.md aligned with shipped code.',
    activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(740) },
  },
  'lint-bot': {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_lint-bot',
    dir: '/home/alice/flotilla-wt/starred',
    started: ago(3600),
    running: true,
    status: 'busy',
    session_id: 'lb-3456-7890-1234',
    harness,
    usage: usage(410, 0.62),
    ...extras(['ci'], 'claude-haiku-5', 'low', [], []),
    context: { used: 95_000, window: 200_000, pct: 47.5 },
    summary: 'Verifies typecheck, eslint, prettier, and vite build.',
    activity: {
      kind: 'tool',
      phase: 'tool',
      tool_use_id: 'toolu_lb_live',
      tool: 'Bash',
      input: JSON.stringify({ command: 'npm run lint' }),
      since: ago(8),
    },
  },
  'db-migrator': {
    driver: 'antigravity',
    capabilities: { ...ALL_CAPABILITIES, background_tool: false },
    screen: 'flotilla_db-migrator',
    dir: '/home/alice/db-migrations',
    started: ago(16200),
    running: true,
    status: 'busy',
    session_id: 'dm-4567-8901-2345',
    harness,
    usage: usage(2110, 2.74),
    ...extras(['migrations'], 'gemini-3.5-pro', 'high', [], []),
    context: { used: 520_000, window: 1_000_000, pct: 52.0 },
    summary: 'Rebuilds shard indexes across 500 database partitions.',
    runs: [indexRebuildRun],
    activity: {
      kind: 'tool',
      phase: 'tool',
      tool_use_id: 'toolu_dm_live',
      tool: 'Read',
      input: JSON.stringify({ file_path: 'schema.sql' }),
      since: ago(11),
    },
  },
  'nightly-qa': {
    driver: 'claude',
    capabilities: { ...ALL_CAPABILITIES },
    screen: 'flotilla_nightly-qa',
    dir: '/home/alice/flotilla',
    started: ago(28800),
    running: false,
    status: 'unknown',
    session_id: 'nq-5678-9012-3456',
    harness,
    usage: usage(1890, 2.35),
    ...extras(['qa'], 'claude-sonnet-5', 'medium', [], []),
    context: { used: 240_000, window: 1_000_000, pct: 24.0 },
    summary: 'Nightly regression sweep finished and archived.',
    activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(7200) },
  },
  'implementer-auth': {
    driver: 'antigravity',
    capabilities: { ...board.driver_capabilities.antigravity },
    screen: 'flotilla_implementer-auth',
    dir: '/home/alice/flotilla-wt/starred',
    started: ago(1800),
    running: true,
    status: 'busy',
    session_id: 'ia-6789-0123-4567',
    harness,
    usage: usage(310, 0.48),
    ...extras(['frontend'], 'gemini-3-pro-high', null, [], []),
    parent: 'implementer',
    title: 'Auth research',
    isolated: false,
    notify_parent: true,
    context: { used: 120_000, window: 1_000_000, pct: 12.0 },
    summary: 'Audits token refresh flow and auth boundaries.',
    activity: {
      kind: 'tool',
      phase: 'tool',
      tool_use_id: 'toolu_ia_1',
      tool: 'Read',
      input: JSON.stringify({ file_path: 'auth.py' }),
      since: ago(15),
    },
  },
  'implementer-scratch': {
    driver: 'codex',
    capabilities: { ...board.driver_capabilities.codex },
    screen: 'flotilla_implementer-scratch',
    dir: '/home/alice/flotilla-wt/starred',
    started: ago(900),
    running: true,
    status: 'idle',
    session_id: 'is-7890-1234-5678',
    harness,
    usage: usage(95, 0.14),
    ...extras([], 'gpt-5.4', 'medium', [], []),
    parent: 'implementer',
    title: 'Scratchpad',
    isolated: true,
    notify_parent: false,
    context: { used: 42_000, window: 400_000, pct: 10.5 },
    summary: 'Isolated scratch checks.',
    activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ago(120) },
  },
});

for (const [name, session] of Object.entries(board.sessions)) {
  session.id ??= `mock-session-${name}`;
}

const reviewArtifacts = [
  {
    path: 'specs/b.md',
    mtime: ago(120),
    content:
      '# Review plan\nThe reviewer can comment on this paragraph and follow the [project link][project].\n\n- First item\n\n- Second item\n\n| Choice | Result |\n| --- | --- |\n| A | B |\n\n```text\nfirst line\n\nlast line\n```\n\n[project]: https://example.com\n',
  },
  { path: 'specs/a.md', mtime: ago(3600), content: '# Earlier plan\n\nAnother review artifact.\n' },
  {
    path: 'decision_log.md',
    mtime: ago(1800),
    content: '# Decisions\n\nUse the existing chat queue.\n',
  },
  { path: 'docs/design.md', mtime: ago(14400), content: '# Design\n\nA short design note.\n' },
];

const transcriptUsage = (scale: number) => ({
  wall_s: 100 * scale,
  model_s: 17 * scale,
  tools_s: 14 * scale,
  busy_s: 31 * scale,
  tools: {
    Bash: { calls: 1 * scale, seconds: 10 * scale },
    Read: { calls: 2 * scale, seconds: 4 * scale },
  },
  slowest: [
    { tool: 'Bash', seconds: 10, at: at(6) },
    { tool: 'Read', seconds: 3, at: at(20) },
    { tool: 'Read', seconds: 1, at: at(20) },
  ],
  tokens: tokens(16 * scale, 45 * scale, 100 * scale, 200 * scale),
  by_model: {
    'claude-opus-5-5': {
      ...tokens(16 * scale, 45 * scale, 100 * scale, 200 * scale),
      cost_usd: 0.001504 * scale,
    },
  },
  cost_usd: 0.001504 * scale,
});

const sessionUsage = {
  session: transcriptUsage(1),
  subagents: [
    {
      id: 'a044fd2d1e477355e',
      description:
        'Review the board frontend against the spec and list every finding with its file',
      ...transcriptUsage(2),
    },
  ],
  total: {
    ...transcriptUsage(3),
    by_model: {
      'claude-opus-5-5': { ...tokens(48, 135, 300, 600), cost_usd: 0.004512 },
      'claude-unknown-9': { ...tokens(5, 9, 0, 0), cost_usd: null },
    },
    cost_usd: null,
  },
};

/** Flotilla messages (M2, M4, M7): an MCP ask and its answer, a CLI line and an unseen refusal. */
const flotillaMessage = (
  id: string,
  sent: number,
  from: string,
  to: string,
  kind: string,
  text: string,
  extra: Record<string, unknown>,
) => ({
  via: 'flotilla',
  id,
  sent: at(sent),
  from,
  to,
  kind,
  text,
  card: null,
  re: null,
  state: 'open',
  summary: null,
  seen: [],
  delivery: 'peer',
  delivered_ts: null,
  stuck_reason: extra.state === 'answered' || extra.state === 'closed' ? null : 'busy',
  closed_ts: null,
  redelivered_ts: null,
  ...extra,
});

const flotillaMessages: Record<string, unknown>[] = [
  flotillaMessage(
    'm7',
    0,
    'c1',
    'manager',
    'ask',
    'Should weekly usage limits pause idle background tasks?',
    {
      sent: ago(2 * 86_400),
      state: 'overdue',
      delivered_ts: ago(2 * 86_400 - 5),
    },
  ),
  flotillaMessage(
    'm6',
    0,
    'w1',
    'bg1',
    'ask',
    'Please check whether index rebuild finished cleanly.',
    {
      sent: ago(90),
      state: 'open',
      delivered_ts: ago(85),
    },
  ),
  flotillaMessage('m5', 0, 'w3', 'w2', 'ask', 'Can you re-check the phone layout before merge?', {
    sent: ago(1500),
    state: 'overdue',
    delivered_ts: ago(1495),
  }),
  flotillaMessage(
    'm4',
    70,
    'w2',
    'w1',
    'refuse',
    'Out of my scope: I review MRs; ask c1 about the backend.',
    {
      re: 'm3',
      state: 'closed',
      delivered_ts: at(72),
      user_seen: false,
    },
  ),
  flotillaMessage('m3', 65, 'w1', 'w2', 'ask', 'Can you fix the queue route in the backend?', {
    state: 'answered',
    delivered_ts: at(66),
  }),
  flotillaMessage('m2', 60, 'c1', 'w1', 'info', 'The codex session is up.', {
    delivery: 'inline',
    state: 'closed',
  }),
  flotillaMessage('m1', 55, 'w1', 'w2', 'tell', 'Spec round 3 is in.', {
    state: 'closed',
  }),
];

let messagesVersion = 1;

/** New messages arrive every 6 s, five times, so the corner toasts show (spec O1). */
const arrivals = [
  ['w2', 'w1', 'info', 'The review of MR 21 is done: **two** findings.'],
  ['c1', 'w2', 'ask', 'Which spec covers the queue?'],
  ['w1', 'c1', 'answer', 'Round 2, section Q.'],
  ['w2', 'c1', 'refuse', 'Out of my scope: ask w1 about the backend.'],
  ['w1', 'w2', 'task', 'Please re-check the grid at 390 px.'],
];
const arrivalTimer = setInterval(() => {
  const next = arrivals.shift();
  if (!next) return clearInterval(arrivalTimer);
  const [from, to, kind, text] = next;
  flotillaMessages.unshift({
    via: 'flotilla',
    id: `m${10 + arrivals.length}`,
    sent: new Date().toISOString(),
    from,
    to,
    kind,
    text,
    card: null,
    re: kind === 'answer' ? 'm3' : null,
    state: 'open',
    summary: null,
    seen: [],
    delivery: 'peer',
    delivered_ts: null,
    stuck_reason: 'busy',
    closed_ts: null,
    redelivered_ts: null,
  });
  messagesVersion += 1;
}, 6000);
arrivalTimer?.unref?.();

const driverApprovals: DriverApproval[] = [
  {
    id: 'da1',
    session: 'w1',
    session_id: 'w1',
    driver_question_id: 'perm_w1_1',
    tool_use_id: 'toolu_perm_1',
    tool: 'Bash',
    question: 'Guardrail (destructive_command): git push origin main',
    questions: [
      {
        question: 'Guardrail (destructive_command): git push origin main',
        header: 'Permission',
        multiSelect: false,
        allowOther: false,
        options: [
          { label: 'Allow', optionId: 'allow', kind: 'allow_once' },
          { label: 'Deny', optionId: 'deny', kind: 'reject_once' },
        ],
      },
    ],
    ts: ago(180),
    routed_to: 'manager',
    routed_to_id: 'manager',
    routed_message_id: 'm901',
    escalated_ts: null,
    escalated_reason: null,
    resolved_ts: ago(150),
    resolution_reason: 'answered',
    answer: 'Deny',
    decision_kind: 'reject_once',
    answered_via: 'manager',
    answered_by: 'manager',
    answered_by_id: 'manager',
  },
];

/** User alerts (spec O5) and the Telegram link (TG2, TG5, TG6). */
const userAlerts: Record<string, unknown>[] = [
  {
    id: 'a1',
    kind: 'question',
    session: 'w1',
    text: 'Which layout should the grid use on phones?',
    ts: new Date(Date.now() - 60_000).toISOString(),
    data: {
      tool_use_id: 'toolu_ask_1',
      questions: [
        {
          question: 'Which layout should the grid use on phones?',
          header: 'Grid',
          multiSelect: false,
          options: [
            { label: 'One column', description: 'panes stacked' },
            { label: 'Two columns', description: 'side by side, smaller' },
          ],
        },
      ],
    },
    seen_ts: null,
    resolved_ts: null,
  },
  {
    id: 'a2',
    kind: 'long_tool',
    session: 'w2',
    text: 'Bash has run for 12 min: npm test -- --run',
    ts: new Date(Date.now() - 120_000).toISOString(),
    data: {
      tool_use_id: 'toolu_bash_9',
      tool: 'Bash',
      input: 'npm test -- --run',
      since: new Date(Date.now() - 12 * 60_000).toISOString(),
    },
    seen_ts: null,
    resolved_ts: null,
  },
  {
    id: 'a3',
    kind: 'usage',
    session: null,
    text: '8% of the 5-hour limit left',
    ts: new Date(Date.now() - 300_000).toISOString(),
    data: { limit: '5-hour', threshold: 10, remaining: 8, resets_at: null, resets: '2:50am' },
    seen_ts: new Date(Date.now() - 200_000).toISOString(),
    resolved_ts: null,
  },
  {
    id: 'a4',
    kind: 'telegram_intruder',
    session: null,
    text: 'An unknown Telegram user wrote to the bot',
    ts: new Date(Date.now() - 30_000).toISOString(),
    data: {
      user_id: 777001,
      username: 'stranger',
      name: 'Some One',
      chat_type: 'private',
      text: '/start',
    },
    seen_ts: null,
    resolved_ts: null,
  },
  {
    id: 'a5',
    kind: 'secret_request',
    session: 'w1',
    session_id: 'mock-session-w1',
    text: 'Secret requested: Stripe API key',
    ts: at(45),
    data: {
      secret_request_id: 'sr_mock_open',
      name: 'stripe_key',
      label: 'Stripe API key',
      description: 'Needed for checkout tests',
      env_var: 'STRIPE_KEY',
      target_file: '.env',
      state: 'pending',
      file_path: null,
      target_file_written: false,
      provided_ts: null,
      declined_ts: null,
      decline_reason: null,
      revoked_ts: null,
    },
    seen_ts: null,
    resolved_ts: null,
  },
];
let alertsVersion = 1;

const secretRequests: SecretRequest[] = [
  {
    id: 'sr_mock_done',
    session: 'w1',
    session_id: 'mock-session-w1',
    name: 'sentry_dsn',
    label: 'Sentry DSN',
    description: null,
    env_var: 'SENTRY_DSN',
    target_file: null,
    state: 'provided',
    file_path: '/tmp/flotilla-mock/secrets/mock-session-w1/sr_mock_done-sentry_dsn.env',
    target_file_written: false,
    ts: at(35),
    provided_ts: at(37),
    declined_ts: null,
    decline_reason: null,
    revoked_ts: null,
  },
  {
    id: 'sr_mock_open',
    session: 'w1',
    session_id: 'mock-session-w1',
    name: 'stripe_key',
    label: 'Stripe API key',
    description: 'Needed for checkout tests',
    env_var: 'STRIPE_KEY',
    target_file: '.env',
    state: 'pending',
    file_path: null,
    target_file_written: false,
    ts: at(45),
    provided_ts: null,
    declined_ts: null,
    decline_reason: null,
    revoked_ts: null,
  },
];

function syncSecretRequest(row: SecretRequest) {
  for (const item of chat) {
    const sr = (item as { secret_request?: SecretRequest }).secret_request;
    if (sr?.id === row.id) Object.assign(sr, row);
  }
  const alert = userAlerts.find(
    (item) =>
      item.kind === 'secret_request' &&
      (item.data as { secret_request_id?: string }).secret_request_id === row.id,
  );
  if (alert) {
    Object.assign(alert.data as Record<string, unknown>, {
      state: row.state,
      file_path: row.file_path,
      target_file_written: row.target_file_written,
      provided_ts: row.provided_ts,
      declined_ts: row.declined_ts,
      decline_reason: row.decline_reason,
      revoked_ts: row.revoked_ts,
    });
    if (row.state !== 'pending' && !alert.resolved_ts) {
      alert.resolved_ts = row.provided_ts ?? row.declined_ts ?? row.revoked_ts;
    }
  }
  alertsVersion += 1;
}

/** Simulate a fresh nomination in the same forum on every toast round. */
function telegramRequest(userId: number, username: string, name: string) {
  return {
    request_id: randomUUID(),
    chat_id: -1001234567890,
    user_id: userId,
    username,
    name,
    first_name: name,
    ts: new Date().toISOString(),
  };
}

const telegram = {
  enabled: true,
  linked: null as Record<string, unknown> | null,
  pending: [telegramRequest(4242, 'alice', 'Alice')],
  kinds: {
    question: true,
    secret_request: true,
    long_tool: true,
    usage: true,
    resource: true,
    oom_kill: true,
    new_message: true,
    guardrail: false,
    messages: false,
  },
  muted_until: null as string | null,
  blocked: [] as number[],
};

let toastRound = 0;

/**
 * Mock only (`POST /api/mock/toasts`): one of each toast kind at once, with new ids each call, so
 * an open page toasts them all at its next poll (spec phone-toasts).
 */
function makeToasts() {
  toastRound += 1;
  const id = (name: string) => `toast-${toastRound}-${name}`;
  const now = new Date().toISOString();
  const message = (name: string, from: string, to: string, kind: string, text: string) => ({
    via: 'flotilla',
    id: id(name),
    sent: now,
    from,
    to,
    kind,
    text,
    card: null,
    re: null,
    state: 'open',
    summary: null,
    seen: [],
    delivery: 'peer',
    delivered_ts: null,
    stuck_reason: 'busy',
    closed_ts: null,
    redelivered_ts: null,
  });
  flotillaMessages.unshift(
    message('tell', 'w1', 'w2', 'tell', `Round ${toastRound} of the spec is in.`),
    {
      ...message('overdue', 'w2', 'w1', 'ask', 'Is the queue route fixed yet?'),
      state: 'overdue',
    },
    { ...message('refuse', 'w2', 'c1', 'refuse', 'Out of my scope: ask w1.'), user_seen: false },
  );
  messagesVersion += 1;
  const alert = (name: string, kind: string, session: string | null, text: string, data = {}) => ({
    id: id(name),
    kind,
    session,
    text,
    ts: now,
    data,
    seen_ts: null,
    resolved_ts: null,
  });
  userAlerts.unshift(
    alert('question', 'question', 'w1', 'Ship the phone toasts today?', {
      source: 'flotilla',
      question_id: id('q'),
      options: ['Yes', 'No'],
      multi: false,
    }),
    alert('intruder', 'telegram_intruder', null, 'An unknown Telegram user wrote to the bot', {
      user_id: 900000 + toastRound,
      username: `stranger${toastRound}`,
      name: 'Some One',
      chat_type: 'private',
      text: '/start',
    }),
    alert('long-tool', 'long_tool', 'w2', 'Bash has run for 20 min: npm run build', {
      tool_use_id: id('bash'),
      tool: 'Bash',
      input: 'npm run build',
      since: new Date(Date.now() - 20 * 60_000).toISOString(),
    }),
    alert('usage-low', 'usage', null, '3% of the 5-hour limit left', {
      limit: '5-hour',
      threshold: 5,
      remaining: 3,
      resets_at: null,
      resets: '2:50am',
    }),
    alert('usage-high', 'usage', null, '40% of the weekly limit left', {
      limit: 'weekly',
      remaining: 40,
      resets_at: null,
      resets: 'Mon 9:00am',
    }),
  );
  alertsVersion += 1;
  if (!telegram.linked) {
    telegram.pending = [telegramRequest(5000 + toastRound, `asker${toastRound}`, 'Asker')];
  }
}

const messages = [
  {
    sent: ago(45),
    from: 'w1',
    to: 'w2',
    kind: 'session',
    summary: 'latest graph diff',
    text: 'Pushed the graph traffic layer updates for review.',
    seen: ['out', 'in'],
  },
  {
    sent: ago(210),
    from: 'w1',
    to: 'w2',
    kind: 'session',
    summary: 'edge weights check',
    text: 'Verified log-width edges and overdue dashes.',
    seen: ['out', 'in'],
  },
  {
    sent: ago(900),
    from: 'w2',
    to: 'w1',
    kind: 'session',
    summary: 'review notes',
    text: 'Tested filters at 390 px width.',
    seen: ['out', 'in'],
  },
  {
    sent: ago(2400),
    from: 'acme-worker-01',
    to: 'w1',
    kind: 'session',
    summary: null,
    text: 'External repo hook noticed change.',
    seen: ['in'],
  },
  {
    sent: ago(7200),
    from: 'w3',
    to: 'w1',
    kind: 'session',
    summary: null,
    text: 'Sent outside direct graph pair to verify warning line.',
    seen: ['out', 'in'],
  },
  {
    sent: at(50),
    from: 'w1/a044fd2d1e477355e',
    to: 'w1',
    kind: 'session',
    summary: 'found two issues',
    text: 'Two findings:\n1. the table has no count\n2. the popup misses its tag',
    seen: ['out'],
  },
  {
    sent: at(45),
    from: 'w1',
    to: 'a044fd2d1e477355e',
    kind: 'agent',
    summary: null,
    text: 'check the fix',
    seen: ['out'],
  },
  {
    sent: at(40),
    from: 'w2',
    to: 'w1',
    kind: 'session',
    summary: 'review done',
    text: 'two findings',
    seen: ['out', 'in'],
  },
  {
    sent: at(10),
    from: 'w1',
    to: 'w2',
    kind: 'session',
    summary: 'please review',
    text: 'please review MR 19 when you have a moment; the diff touches the poller and the board',
    seen: ['out', 'in'],
  },
  {
    sent: at(0),
    from: 'acme-worker-01',
    to: 'w1',
    kind: 'session',
    summary: null,
    text: 'please review MR 19',
    seen: ['in'],
  },
];

function isAllowedPair(names: string[], a: string, b: string): boolean {
  const expanded = expandPairs(names);
  const [lo, hi] = a <= b ? [a, b] : [b, a];
  return expanded.some(([x, y]) => x === lo && y === hi);
}

function graph(agents: boolean, since?: string | null) {
  const flotilla = board.sessions as Record<string, { running: boolean }>;
  const flotillaNames = Object.keys(flotilla).sort();
  const sinceMs = since ? Date.parse(since) : NaN;
  const combined = [
    ...(flotillaMessages as {
      from: string;
      to: string;
      kind?: string;
      sent: string;
      via?: string;
      state?: string;
    }[]),
    ...messages.map((m) => ({ ...m, via: 'claude', state: undefined as string | undefined })),
  ];
  const items = combined.filter(
    (item) =>
      agents || (item.kind !== 'agent' && !item.from.includes('/') && !item.to.includes('/')),
  );
  const edges = new Map<
    string,
    {
      from: string;
      to: string;
      count: number;
      last: string;
      open: number;
      overdue: number;
      allowed: boolean;
    }
  >();
  const windowLast = new Map<string, string>();
  const openLast = new Map<string, string>();
  for (const item of items) {
    const inWindow = !since || !Number.isFinite(sinceMs) || Date.parse(item.sent) >= sinceMs;
    const isOpen = item.via === 'flotilla' && (item.state === 'open' || item.state === 'overdue');
    if (!inWindow && !isOpen) continue;
    const key = `${item.from}|${item.to}`;
    const edge = edges.get(key) ?? {
      from: item.from,
      to: item.to,
      count: 0,
      last: item.sent,
      open: 0,
      overdue: 0,
      allowed: isAllowedPair(flotillaNames, item.from, item.to),
    };
    if (inWindow) {
      edge.count += 1;
      const prev = windowLast.get(key);
      if (!prev || Date.parse(item.sent) > Date.parse(prev)) {
        windowLast.set(key, item.sent);
      }
    }
    if (isOpen) {
      edge.open += 1;
      if (item.state === 'overdue') edge.overdue += 1;
      const prevOpen = openLast.get(key);
      if (!prevOpen || Date.parse(item.sent) > Date.parse(prevOpen)) {
        openLast.set(key, item.sent);
      }
    }
    edges.set(key, edge);
  }
  for (const [key, edge] of edges.entries()) {
    edge.last = windowLast.get(key) ?? openLast.get(key) ?? edge.last;
  }
  const ids = new Set([...flotillaNames, ...items.flatMap((item) => [item.from, item.to])]);
  return {
    nodes: [...ids].sort().map((id) => ({
      id,
      flotilla: id in flotilla,
      running: id in flotilla ? flotilla[id].running : null,
    })),
    edges: [...edges.values()].sort((a, b) =>
      `${a.from}|${a.to}`.localeCompare(`${b.from}|${b.to}`),
    ),
    // The graph.json pairs expanded to sessions: who may speak to whom.
    graph: expandPairs(flotillaNames),
  };
}

/** graph.json: pairs of session names, `*` for every session. */
let graphPairs: Pair[] = [
  ['w1', 'w2'],
  ['c1', '*'],
];

function expandPairs(names: string[]): [string, string][] {
  const found = new Set<string>();
  for (const [start, end] of graphPairs) {
    for (const one of start === '*' ? names : [start]) {
      for (const other of end === '*' ? names : [end]) {
        if (one !== other && names.includes(one) && names.includes(other)) {
          found.add([one, other].sort().join('|'));
        }
      }
    }
  }
  return [...found].sort().map((key) => key.split('|') as [string, string]);
}

const samePair = (pair: Pair, a: string, b: string) =>
  (pair[0] === a && pair[1] === b) || (pair[0] === b && pair[1] === a);

/** Read or edit graph pairs as serve answers them. */
async function pairRoute(req: IncomingMessage, url: URL, res: ServerResponse) {
  if (req.method === 'GET') return send(res, 200, { edges: graphPairs });
  if (req.method === 'POST' || req.method === 'PATCH') {
    const { a, b, manages } = JSON.parse(await readBody(req)) as {
      a: string;
      b: string;
      manages?: boolean;
    };
    if (req.method === 'PATCH') {
      const index = graphPairs.findIndex((pair) => samePair(pair, a, b));
      if (index < 0) return send(res, 404, { detail: `graph.json has no pair ${a} <-> ${b}` });
      if (typeof manages !== 'boolean') return send(res, 422, { detail: 'Expected boolean' });
      const [one, other] = graphPairs[index];
      graphPairs[index] = [one, other, { manages }];
      return send(res, 200, { pair: [a, b], manages });
    }
    if (a === b && a !== '*')
      return send(res, 409, { detail: 'a pair needs two different sessions' });
    const unknown = [a, b].find((party) => party !== '*' && !(party in board.sessions));
    if (unknown) return send(res, 409, { detail: `unknown session ${unknown}` });
    const isolatedParty = [a, b].find((party) => party !== '*' && board.sessions[party]?.isolated);
    if (isolatedParty) {
      return send(res, 409, {
        detail: `cannot add graph pair for isolated session ${isolatedParty}`,
      });
    }
    const added = !graphPairs.some((pair) => samePair(pair, a, b));
    const managerPair = [
      [a, b],
      [b, a],
    ].find(([name, peer]) => board.sessions[name]?.role === 'manager' && peer !== '*');
    const peer = managerPair?.[1];
    const defaultManages =
      peer === undefined
        ? undefined
        : peer !== 'implementer' && board.sessions[peer]?.role !== 'manager';
    const value = manages ?? defaultManages;
    if (added)
      graphPairs = [...graphPairs, value === undefined ? [a, b] : [a, b, { manages: value }]];
    return send(res, 200, { pair: [a, b], added });
  }
  const a = url.searchParams.get('a') ?? '';
  const b = url.searchParams.get('b') ?? '';
  if (!graphPairs.some((pair) => samePair(pair, a, b))) {
    return send(res, 404, { detail: `graph.json has no pair ${a} <-> ${b}` });
  }
  graphPairs = graphPairs.filter((pair) => !samePair(pair, a, b));
  return send(res, 200, { pair: [a, b], removed: true });
}

const workspaces: {
  id: string;
  name: string;
  sessions: string[];
  notes: MockNote[];
  facts: WorkspaceFact[];
  starred_files: WorkspaceStarredFile[];
}[] = [
  {
    id: 'w1',
    name: 'Board round 2',
    sessions: ['w1', 'w2'],
    notes: [note('Merge r2-fe')],
    facts: [],
    starred_files: [],
  },
  { id: 'w2', name: 'Reviews', sessions: ['w2'], notes: [], facts: [], starred_files: [] },
];
let workspaceSeq = workspaces.length;
let factSeq = 0;

const bash = (command: string) => JSON.stringify({ command, description: 'Run it' });

/** Older turns every 10 minutes before the conversation below, so search and jumps have pages. */
const older = Array.from({ length: 400 }, (_, index) => {
  const ts = at(-3600 * 20 - (400 - index) * 600);
  const step = Math.floor(index / 2);
  return index % 2 === 0
    ? { kind: 'user', ts, text: `Step ${step}: check the build of part ${step % 7}` }
    : {
        kind: 'assistant',
        ts,
        text: `Done with step ${step}; the **build** of part ${step % 7} passes.`,
      };
});

/** A conversation over days with a Markdown answer, tool groups and a running call (C1, P2). */
/** A PNG of `width` × `height` from a colour per pixel, for the chat's images (IM1, IM2). */
function png(width: number, height: number, pixel: (x: number, y: number) => number[]): Buffer {
  const chunk = (type: string, data: Buffer) => {
    const body = Buffer.concat([Buffer.from(type), data]);
    const length = Buffer.alloc(4);
    length.writeUInt32BE(data.length);
    const sum = Buffer.alloc(4);
    sum.writeUInt32BE(crc32(body));
    return Buffer.concat([length, body, sum]);
  };
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header.set([8, 2, 0, 0, 0], 8);
  const rows = Buffer.alloc((width * 3 + 1) * height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) rows.set(pixel(x, y), y * (width * 3 + 1) + 1 + x * 3);
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', header),
    chunk('IDAT', deflateSync(rows)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

/** A wide "screenshot": a top bar, a sidebar and rows, in the logo's colours. */
const screenshot = png(1280, 720, (x, y) => {
  if (y < 56) return [31, 95, 139];
  if (x < 220) return [63, 143, 196];
  if (y % 80 < 3 || x % 160 < 2) return [156, 201, 230];
  return y > 600 && x > 1000 ? [224, 164, 58] : [245, 247, 250];
});
/** A tall image: a gradient with a gold disc. */
const portrait = png(360, 640, (x, y) =>
  (x - 180) ** 2 + (y - 200) ** 2 < 90 ** 2
    ? [224, 164, 58]
    : [31 + (y >> 3), 95 + (x >> 4), 139 + (y >> 4)],
);
const imageOf = (bytes: Buffer, k: number) => ({ k, media_type: 'image/png', bytes: bytes.length });
/** The images uploaded to send, by their path (IM4). */
const uploads = new Map<string, Buffer>();
/** The bytes of each chat item's images, by the item (IM2). */
const imageBytes = new Map<object, Buffer[]>();
const withImages = <T extends object>(item: T, images: Buffer[]) => {
  const shown = { ...item, images: images.map((bytes, k) => imageOf(bytes, k)) };
  imageBytes.set(shown, images);
  return shown;
};

const driverNames: Record<AnyDriver, string> = {
  claude: 'Claude',
  antigravity: 'Antigravity',
  codex: 'Codex',
  opencode: 'OpenCode',
};
const switchedChat = new Map<
  string,
  { kind: 'notice' | 'user'; ts: string; text: string; from_driver?: string; driver?: AnyDriver }[]
>();

const chat = [
  ...older,
  {
    kind: 'compaction',
    ts: at(-3600 * 20 - 30),
    trigger: 'auto',
    pre_tokens: 517_342,
    duration_ms: 84_200,
    summary: [
      '## Summary',
      '',
      '1. The user asked for the **board frontend** round 3.',
      '2. Done so far: routes, the session page, tabs.',
      '',
      'Pending: compactions and memory.',
    ].join('\n'),
  },
  { kind: 'user', ts: at(-3600 * 20), text: 'Look at the board frontend and list what is off.' },
  {
    kind: 'thinking',
    ts: at(-3600 * 20 + 5),
    text: 'The user wants a list of what is off. Start with the shell and the styles.',
  },
  {
    kind: 'assistant',
    ts: at(-3600 * 20 + 5),
    text: 'Reading the code first.',
  },
  ...['src/app/Shell.tsx', 'src/styles.css'].map((path, index) => ({
    kind: 'tool',
    ts: at(-3600 * 20 + 6 + index),
    tool: 'Read',
    input: JSON.stringify({ file_path: `/home/alice/flotilla/frontend/${path}` }),
    result: `1\timport x from 'y';\n2\t${'line\n'.repeat(60)}`,
    result_ts: at(-3600 * 20 + 7 + index),
    error: false,
    id: `toolu_read_${index}`,
  })),
  {
    kind: 'tool',
    ts: at(-3600 * 20 + 9),
    tool: 'Bash',
    input: bash('npm run typecheck'),
    result: 'error TS2307: Cannot find module',
    result_ts: at(-3600 * 20 + 21),
    error: true,
    id: 'toolu_bash_1',
  },
  {
    kind: 'thinking',
    ts: at(-3600 * 20 + 30),
    text: [
      'Typecheck fails on a missing module, so the routes were never wired.',
      'Shell.tsx renders every page at once; there is no router at all.',
      'ChatTab.tsx boxes every item and shows the text raw, without Markdown.',
      'The styles look fine apart from the chat column, which has no max width.',
      'I should list these in a table, then a short plan: routes first, then the chat.',
      'A code sample helps to show the long line that has to scroll sideways in the chat column, so the user sees how code blocks behave when a line is far wider than the column.',
    ].join('\n'),
  },
  {
    kind: 'assistant',
    ts: at(-3600 * 20 + 30),
    text: [
      'Found **three** things:',
      '',
      '| File | Issue |',
      '| --- | --- |',
      '| `Shell.tsx` | no routes |',
      '| `ChatTab.tsx` | boxed items, no Markdown |',
      '',
      '```ts',
      "const veryLongLine = 'this line is long enough to scroll sideways in the code block of the chat, which keeps its width';",
      '```',
      '',
      '1. Add routes',
      '2. See [the spec](https://example.com/spec) <b>raw html stays text</b>',
    ].join('\n'),
  },
  // turn-cost D14, D17: a closed turn that started two subagents; `turn_updates` grows their cost.
  {
    kind: 'turn',
    ts: at(-3600 * 20 + 30),
    calls: 6,
    cost_usd: 0.42,
    context: 312_000,
    tokens: 1_870_000,
    context_added: 14_200,
    open: false,
    subagents: 2,
    subagents_cost_usd: 1.1,
  },
  // chat-asks: an ask_user call with the explanation written after it (the card shows below the
  // turn's last text), then the answer as serve sends it (shown as an answer card).
  { kind: 'user', ts: at(-600), text: 'Plan the routes before you add them.' },
  {
    kind: 'tool',
    ts: at(-595),
    tool: 'mcp__flotilla__ask_user',
    input: JSON.stringify({
      question: 'Which base path should the routes use?\nThe proxy strips one of them.',
      options: ['/board', '/'],
      multi: false,
    }),
    result: '{"id": "q900"}' as string | null,
    result_ts: at(-595) as string | null,
    error: false,
    id: 'toolu_ask_user_routes',
    user_question: {
      id: 'q900',
      question: 'Which base path should the routes use?\nThe proxy strips one of them.',
      options: ['/board', '/'],
      multi: false,
      answer: '/board' as string | string[] | null,
      answered_ts: at(-300) as string | null,
    },
  },
  {
    kind: 'assistant',
    ts: at(-594),
    text: 'The proxy in front of the board strips a prefix, so the routes depend on which one it keeps. I asked which; meanwhile I read the router.',
  },
  {
    kind: 'tool',
    ts: at(-593),
    tool: 'Read',
    input: JSON.stringify({ file_path: 'frontend/src/app/router.tsx' }),
    result: 'export const routes = [];',
    result_ts: at(-592),
    error: false,
    id: 'toolu_read_routes',
  },
  { kind: 'assistant', ts: at(-590), text: 'The router has no routes yet; I wait for the answer.' },
  {
    kind: 'turn',
    ts: at(-590),
    calls: 3,
    cost_usd: 0.05,
    context: 315_000,
    tokens: 950_000,
    context_added: 3_000,
    open: false,
  },
  {
    kind: 'user',
    ts: at(-300),
    text: 'Answer to your question q900 ("Which base path should the routes use?"): /board\nAnd keep the old links working.',
  },
  { kind: 'assistant', ts: at(-290), text: 'Routes go under `/board`; old links redirect.' },
  {
    kind: 'turn',
    ts: at(-290),
    calls: 1,
    cost_usd: 0.02,
    context: 316_000,
    tokens: 320_000,
    context_added: 1_000,
    open: false,
  },
  {
    kind: 'message',
    ts: at(10),
    from: 'w2',
    text: 'please review MR 19 when you have a moment',
  },
  withImages({ kind: 'user', ts: at(20), text: 'Go ahead and fix them.\nKeep the tests green.' }, [
    screenshot,
  ]),
  {
    kind: 'notice',
    ts: at(22),
    text: 'Background task "npm run build" finished with exit code 0.',
  },
  {
    kind: 'alert',
    ts: at(25),
    alert: 'summary',
    text: 'Your summary changed. You are now responsible for: the board frontend.',
  },
  withImages(
    {
      kind: 'tool',
      ts: at(28),
      tool: 'Read',
      input: JSON.stringify({ file_path: '/tmp/screens/board-390.png' }),
      result: 'Read 2 images',
      result_ts: at(29),
      error: false,
      id: 'toolu_read_png',
    },
    [portrait, screenshot],
  ),
  {
    kind: 'tool',
    ts: at(30),
    tool: 'Edit',
    input: JSON.stringify({ file_path: '/home/alice/flotilla/frontend/src/app/Shell.tsx' }),
    result: 'ok',
    result_ts: at(31),
    error: false,
    id: 'toolu_edit_1',
  },
  {
    kind: 'thinking',
    ts: at(38),
    text: [
      'The edit is in. Run the tests before saying anything.',
      'If the router tests fail, check the base path first.',
      'Then the chat tests.',
      'Then the grid.',
    ].join('\n'),
  },
  {
    kind: 'tool',
    ts: at(40),
    tool: 'Bash',
    input: bash('npm test -- --run'),
    result: null,
    result_ts: null,
    error: false,
    id: 'toolu_bash_2',
  },
  // ask-user-in-chat D17: an answered ask_user call (picked options and free text), and an open one.
  {
    kind: 'tool',
    ts: at(42),
    tool: 'mcp__flotilla__ask_user',
    input: JSON.stringify({
      question: 'Which checks should the phone pass?',
      options: ['Typecheck', 'Lint', 'Build'],
      multi: true,
    }),
    result: '{"id": "q_mock_done"}' as string | null,
    result_ts: at(42) as string | null,
    error: false,
    id: 'toolu_ask_user_done',
    user_question: {
      id: 'q_mock_done',
      question: 'Which checks should the phone pass?',
      options: ['Typecheck', 'Lint', 'Build'],
      multi: true,
      answer: 'Typecheck, Build, a manual look at 390 px' as string | string[] | null,
      answered_ts: at(43) as string | null,
    },
  },
  {
    kind: 'tool',
    ts: at(43),
    tool: 'mcp__flotilla__ask_user',
    input: JSON.stringify({
      question: 'Start point for the faiss index update?',
      options: [
        'Start a week ago; new group in faiss-index-updater (reuses the key var)',
        'Start 2025-11-03 (full year catch-up); new group in faiss-index-updater',
      ],
      multi: false,
    }).slice(0, 200),
    result: '{"id": "q_mock_open"}' as string | null,
    result_ts: at(43) as string | null,
    error: false,
    id: 'toolu_ask_user_open',
    user_question: {
      id: 'q_mock_open',
      question: 'Start point for the faiss index update?',
      options: [
        'Start a week ago; new group in faiss-index-updater (reuses the key var)',
        'Start 2025-11-03 (full year catch-up); new group in faiss-index-updater',
      ],
      multi: false,
      answer: null as string | string[] | null,
      answered_ts: null as string | null,
    },
  },
  {
    kind: 'tool',
    ts: at(35),
    tool: 'mcp__flotilla__request_secret',
    input: JSON.stringify({
      name: 'sentry_dsn',
      label: 'Sentry DSN',
    }),
    result: JSON.stringify({
      id: 'sr_mock_done',
      name: 'sentry_dsn',
      label: 'Sentry DSN',
      description: null,
      env_var: 'SENTRY_DSN',
      target_file: null,
      state: 'pending',
    }) as string | null,
    result_ts: at(35) as string | null,
    error: false,
    id: 'toolu_request_secret_done',
    secret_request: { ...secretRequests[0] },
  },
  {
    kind: 'tool',
    ts: at(45),
    tool: 'mcp__flotilla__request_secret',
    input: JSON.stringify({
      name: 'stripe_key',
      label: 'Stripe API key',
      description: 'Needed for checkout tests',
      target_file: '.env',
    }),
    result: JSON.stringify({
      id: 'sr_mock_open',
      name: 'stripe_key',
      label: 'Stripe API key',
      description: 'Needed for checkout tests',
      env_var: 'STRIPE_KEY',
      target_file: '.env',
      state: 'pending',
    }) as string | null,
    result_ts: at(45) as string | null,
    error: false,
    id: 'toolu_request_secret_open',
    secret_request: { ...secretRequests[1] },
  },
  // Round 4 D16: an open AskUserQuestion with its questions; answerable in w1 (SDK), read-only elsewhere.
  {
    kind: 'tool',
    ts: at(44),
    tool: 'AskUserQuestion',
    input: JSON.stringify({ questions: [{ question: 'Which layout for the Agents tab?' }] }).slice(
      0,
      200,
    ),
    result: null as string | null,
    result_ts: null as string | null,
    error: false,
    id: 'toolu_ask_1',
    questions: [
      {
        question: 'Which layout for the Agents tab?',
        header: 'Layout',
        multiSelect: false,
        options: [
          { label: 'Table, then chat', description: 'A click opens the agent in place' },
          { label: 'Side by side', description: 'List left, chat right' },
        ],
      },
      {
        question: 'Which checks should run before the merge?',
        header: 'Checks',
        multiSelect: true,
        options: [
          { label: 'Typecheck' },
          { label: 'Lint' },
          { label: 'Build', description: 'vite build into dist' },
        ],
      },
    ],
  },
  {
    kind: 'tool',
    ts: at(44),
    tool: 'mcp__flotilla__delegate',
    input: JSON.stringify({
      prompt: 'Run targeted pytest and verify AgentsTab delegate rendering',
      access: 'edit',
    }).slice(0, 200),
    result: JSON.stringify({ id: 'd1', status: 'running', agent: 'antigravity' }),
    result_ts: at(44),
    error: false,
    id: 'toolu_delegate_1',
    agent_id: 'd1',
  }, // turn-cost D12: the open turn, re-sent from the cursor on each poll.
  {
    kind: 'turn',
    ts: at(44),
    calls: 6,
    cost_usd: 0.1875,
    context: 330_400,
    tokens: 1_640_000,
    context_added: 9_800,
    open: true,
    subagents: 1,
    subagents_cost_usd: 0.0412,
  },
];

type MockQueueItem = {
  id: string;
  text: string;
  state: 'queued' | 'typing' | 'sent' | 'failed' | 'cancelled';
  ts: string;
  sent_ts: string | null;
  reason: string | null;
};

/**
 * w1's older sends, long sent or cancelled: more than the phone's 20-item history list,
 * with one text sent twice in a row (spec message-history).
 */
const olderSends: MockQueueItem[] = Array.from({ length: 22 }, (_, index) => ({
  id: `u-${22 - index}`,
  text:
    index === 10 || index === 11
      ? 'Run the tests again.'
      : index === 19
        ? 'Read the spec first, then list what the tests check, then write the code, then run the whole suite and tell me what failed, with the names of the failing tests and their messages.'
        : `Earlier message ${index + 1}.`,
  state: index === 3 ? 'cancelled' : 'sent',
  ts: at(-3600 + index * 60),
  sent_ts: index === 3 ? null : at(-3590 + index * 60),
  reason: null,
}));

/** Each session's send queue (Q4); w1 has one of each pending state. */
const queues: Record<string, MockQueueItem[]> = {
  w1: [
    ...olderSends,
    {
      id: 'u0',
      text: 'A prompt Claude took mid-turn; the chat never shows it as its own item.',
      state: 'sent',
      ts: at(14),
      sent_ts: at(15),
      reason: null,
    },
    {
      id: 'u1',
      text: 'Go ahead and fix them.\nKeep the tests green.',
      state: 'sent',
      ts: at(19),
      sent_ts: at(20),
      reason: null,
    },
    {
      id: 'u2',
      text: 'Also check the narrow screen.',
      state: 'failed',
      ts: at(50),
      sent_ts: null,
      reason: 'not seen in the transcript',
    },
    {
      id: 'u3',
      text: 'Then run the build.',
      state: 'typing',
      ts: at(60),
      sent_ts: null,
      reason: null,
    },
    {
      id: 'u4',
      text: 'And push nothing.',
      state: 'queued',
      ts: at(61),
      sent_ts: null,
      reason: null,
    },
  ],
};
let queueSeq = 4;

/**
 * The host's processes (`GET /api/processes`): one item of each owner, jobs of w1, w2 and t1, and
 * remote jobs of w1 and w2 on worker1.
 */
const GiB = 1024 ** 3;
const processBase = {
  host: null as string | null,
  pingable: true,
  pinged_ts: null as string | null,
  ping_seconds: 10,
  pids: [] as number[],
  container: null as string | null,
  name: null as string | null,
  image: null as string | null,
  uid: 1000 as number | null,
  heavy: false,
  forgotten: null as string | null,
  summary: null as string | null,
  run: null as Record<string, unknown> | null,
  no_summary: null as boolean | null,
  stoppable: true,
};
const processItems: Array<typeof processBase & Record<string, unknown> & { command: string }> = [
  {
    ...processBase,
    key: '41001:9000100',
    kind: 'process',
    pid: 41001,
    start: 9000100,
    pids: [41001, 41002],
    command: 'python train.py --epochs 40',
    owner: 'flotilla',
    session: 'w1',
    session_id: 'w1-stable',
    age_seconds: 5400,
    cpu_pct: 96.4,
    mem_bytes: 2.4 * GiB,
    heavy: true,
    summary: 'training the ranker for the ingest tests',
    no_summary: false,
  },
  {
    ...processBase,
    key: '41020:9000400',
    kind: 'process',
    pid: 41020,
    start: 9000400,
    pids: [41020],
    command: 'redis-server --port 6380',
    owner: 'flotilla',
    session: 'w1',
    session_id: 'w1-stable',
    age_seconds: 1900,
    cpu_pct: 0.4,
    mem_bytes: 52 * 1024 ** 2,
    no_summary: true,
    pinged_ts: ago(120),
  },
  {
    ...processBase,
    key: 'worker1.remote.example.com/52001:880000',
    host: 'worker1.remote.example.com',
    kind: 'process',
    pid: 52001,
    start: 880000,
    pids: [52001, 52002, 52003],
    command: 'python speed_modules.py --workers 16',
    owner: 'flotilla',
    session: 'w1',
    session_id: 'w1-stable',
    age_seconds: 3 * 3600,
    cpu_pct: 1645,
    mem_bytes: 38 * GiB,
    heavy: true,
    no_summary: true,
  },
  {
    ...processBase,
    key: 'worker1.remote.example.com/c:5d6e7f8a9b0c',
    host: 'worker1.remote.example.com',
    kind: 'container',
    pid: null,
    start: null,
    uid: null,
    container: '5d6e7f8a9b0c',
    name: 'speed1',
    image: 'speed-bench:latest',
    command: 'python bench.py',
    owner: 'flotilla',
    session: 'w2',
    session_id: 'w2-stable',
    age_seconds: 1500,
    cpu_pct: 210,
    mem_bytes: 3 * GiB,
    heavy: true,
    no_summary: false,
    summary: 'benchmarks the speed modules on worker1',
  },
  {
    ...processBase,
    key: 'c:3f2a9b1c7d4e',
    kind: 'container',
    pid: null,
    start: null,
    uid: null,
    container: '3f2a9b1c7d4e',
    name: 'pg-test',
    image: 'postgres:16',
    command: 'docker-entrypoint.sh postgres',
    owner: 'flotilla',
    session: 'w2',
    session_id: 'w2-stable',
    age_seconds: 300,
    cpu_pct: 2.1,
    mem_bytes: 180 * 1024 ** 2,
    no_summary: false,
  },
  {
    ...processBase,
    key: '38800:7000000',
    kind: 'process',
    pid: 38800,
    start: 7000000,
    pids: [38800],
    command: 'sleep 86400',
    owner: 'flotilla',
    session: 't1',
    session_id: 't1-stable',
    age_seconds: 4 * 3600,
    cpu_pct: 0,
    mem_bytes: 1.2 * 1024 ** 2,
    forgotten: 'stopped',
    no_summary: true,
  },
  {
    ...processBase,
    key: '30500:6000000',
    kind: 'process',
    pid: 30500,
    start: 6000000,
    pids: [30500],
    command: 'node /tmp/scratch/serve.js',
    owner: 'flotilla',
    session: 'gone',
    session_id: '0000dead',
    age_seconds: 26 * 3600,
    cpu_pct: 0.1,
    mem_bytes: 80 * 1024 ** 2,
    forgotten: 'off_board',
    no_summary: true,
    pingable: false,
  },
  {
    ...processBase,
    key: '45000:9100000',
    kind: 'process',
    pid: 45000,
    start: 9100000,
    pids: [45000],
    command: "python3 -c 'while True: pass'",
    owner: 'self',
    pingable: false,
    session: null,
    session_id: null,
    age_seconds: 120,
    cpu_pct: 99.8,
    mem_bytes: 9 * 1024 ** 2,
    heavy: true,
  },
  {
    ...processBase,
    key: '2200:400',
    kind: 'process',
    pid: 2200,
    start: 400,
    uid: 999,
    command: '/usr/bin/clickhouse-server --config-file=/etc/clickhouse-server/config.xml',
    owner: 'other',
    pingable: false,
    session: null,
    session_id: null,
    age_seconds: 40 * 86400,
    cpu_pct: 35,
    mem_bytes: 6.5 * GiB,
    heavy: true,
    stoppable: false,
  },
  {
    ...processBase,
    key: 'c:9a8b7c6d5e4f',
    kind: 'container',
    pid: null,
    start: null,
    uid: null,
    container: '9a8b7c6d5e4f',
    name: 'elastic-7f3e',
    image: 'elasticsearch:8.13.0',
    command: '/bin/tini -- /usr/local/bin/docker-entrypoint.sh',
    owner: 'nomad',
    pingable: false,
    session: null,
    session_id: null,
    age_seconds: 12 * 86400,
    cpu_pct: 14,
    mem_bytes: 4 * GiB,
    heavy: true,
    stoppable: false,
  },
  {
    ...processBase,
    key: '1500:200',
    kind: 'process',
    pid: 1500,
    start: 200,
    command: 'python -m flotilla serve',
    owner: 'flotilla serve',
    pingable: false,
    session: null,
    session_id: null,
    age_seconds: 2 * 86400,
    cpu_pct: 12,
    mem_bytes: 310 * 1024 ** 2,
    heavy: true,
    stoppable: false,
  },
];
let processStopSeq = 0;
let processPingSeq = 0;

/** The hosts sessions reached over ssh: worker1 answers, worker2 does not. */
const remoteHosts = () => [
  {
    host: 'worker2.remote.example.com',
    sampled_ts: ago(3600),
    error: 'ssh: connect to host worker2.remote.example.com port 255: Connection timed out',
    error_since: ago(1500),
    this_host: false,
    cpus: 32,
    cpu_pct: 12,
    mem_total: 251 * GiB,
    mem_used: 40 * GiB,
    mem_free: 211 * GiB,
    docker_error: null,
  },
  {
    host: 'worker1.remote.example.com',
    sampled_ts: ago(30),
    error: null,
    error_since: null,
    this_host: false,
    cpus: 64,
    cpu_pct: 40,
    mem_total: 503 * GiB,
    mem_used: 120 * GiB,
    mem_free: 380 * GiB,
    docker_error: null,
  },
];

type StopBody = { pid?: number; start?: number; container?: string; host?: string };

/**
 * One stop as `/api/processes/stop` does it: the reply, or the status and refusal. The remote
 * speed_modules job fails over ssh, to show a refusal.
 */
async function stopOne(
  body: StopBody,
): Promise<{ status: number; reply?: Record<string, unknown>; detail?: string }> {
  if ((body.pid === undefined) === (body.container === undefined))
    return { status: 422, detail: 'give either pid and start or container' };
  const host = body.host ?? null;
  const on = host ? ` on ${host}` : '';
  const index = processItems.findIndex(
    (item) =>
      item.host === host &&
      (body.container !== undefined ? item.container === body.container : item.pid === body.pid),
  );
  const item = processItems[index];
  if (!item)
    return {
      status: 404,
      detail:
        body.container !== undefined
          ? `no container ${body.container}${on}`
          : `no process ${body.pid}${on}`,
    };
  if (item.kind === 'container' && !item.stoppable)
    return { status: 409, detail: `container ${item.container}${on} has no flotilla label` };
  if (item.owner === 'flotilla serve')
    return { status: 409, detail: `pid ${item.pid} is flotilla serve` };
  if (!item.stoppable) return { status: 409, detail: `pid ${item.pid} belongs to another user` };
  if (item.kind === 'process' && item.start !== body.start)
    return { status: 409, detail: `pid ${item.pid}${on} is no longer the process listed` };
  if (item.command.startsWith('python speed_modules'))
    return { status: 500, detail: `ssh to ${host} failed: Connection timed out` };
  // The redis job ignores SIGTERM, to show the killed outcome.
  if (item.command.startsWith('redis')) await new Promise((resolve) => setTimeout(resolve, 2000));
  processItems.splice(processItems.indexOf(item), 1);
  processStopSeq += 1;
  return {
    status: 200,
    reply: {
      id: `p${processStopSeq}`,
      outcome:
        item.kind === 'container'
          ? 'stopped'
          : item.command.startsWith('redis')
            ? 'killed'
            : 'terminated',
      pids: item.pids,
    },
  };
}

const PING_MS = processBase.ping_seconds * 1000;
const hhmm = (ms: number) => new Date(ms).toISOString().slice(11, 16);

/** One ping as `/api/processes/ping` does it: refused within `ping_seconds` of the job's last ping. */
function pingOne(key: string): { key: string; id: string | null; error: string | null } {
  const item = processItems.find((each) => each.key === key);
  if (!item) return { key, id: null, error: 'no such job in the last sample' };
  if (item.owner !== 'flotilla') return { key, id: null, error: 'not a flotilla job' };
  if (!item.pingable) return { key, id: null, error: 'no session to tell' };
  const last = item.pinged_ts ? Date.parse(item.pinged_ts) : null;
  if (last !== null && Date.now() < last + PING_MS)
    return {
      key,
      id: null,
      error: `pinged at ${hhmm(last)} UTC already; again from ${hhmm(last + PING_MS)} UTC`,
    };
  processPingSeq += 1;
  item.pinged_ts = new Date().toISOString();
  return { key, id: `g${processPingSeq}`, error: null };
}

/** `GET /api/processes` from the items above. */
function processesReply() {
  return {
    sampled_ts: ago(3),
    interval_seconds: 10,
    host: { cpus: 32, cpu_pct: 41.5, mem_total: 128 * GiB, mem_used: 71 * GiB, mem_free: 57 * GiB },
    items: processItems,
    forgotten: processItems.filter((item) => item.forgotten !== null).length,
    docker_error: null,
    remote: remoteHosts(),
  };
}

/** A session's items, for its Doing panel's Jobs. */
function sessionJobs(name: string) {
  return processItems.filter((item) => item.owner === 'flotilla' && item.session === name);
}

/** What w1 is doing (X2); other sessions do nothing. */
const doing = {
  activity: board.sessions.w1.activity,
  get movable_tools() {
    return board.sessions.w1.movable_tools;
  },
  get jobs() {
    return sessionJobs('w1');
  },
  get auto_reload_status() {
    return board.sessions.w1.auto_reload_status ?? null;
  },
  get auto_hibernate_status() {
    return board.sessions.w1.auto_hibernate_status ?? null;
  },
  get cache_warmth() {
    return board.sessions.w1.cache_warmth ?? null;
  },
  get cold_cache_status() {
    return board.sessions.w1.cold_cache_status ?? null;
  },
  get mcp_activity() {
    return board.sessions.w1.mcp_activity ?? null;
  },
  tasks: [
    { id: '1', subject: 'Read the code', activeForm: 'Reading the code', status: 'completed' },
    { id: '2', subject: 'Fix the routes', activeForm: 'Fixing the routes', status: 'in_progress' },
    { id: '3', subject: 'Run the tests', activeForm: 'Running the tests', status: 'pending' },
  ],
  subagents: [
    {
      id: 'a044fd2d1e477355e',
      description: 'Review the board frontend against the spec',
      last_activity: {
        kind: 'tool',
        phase: 'tool',
        tool: 'Read',
        input: JSON.stringify({ file_path: '/home/alice/flotilla/frontend/src/app/Shell.tsx' }),
        since: ago(20),
      },
      since: at(42),
    },
    {
      id: 'd1',
      kind: 'delegate',
      type: 'antigravity · gemini-3-pro-high',
      access: 'edit',
      description: 'Run targeted pytest and verify AgentsTab delegate rendering',
      last_activity: {
        kind: 'tool',
        phase: 'tool',
        tool: 'run_command',
        input: 'npm run typecheck',
        since: ago(12),
      },
      since: at(48),
    },
  ],
  background_tasks: [
    {
      id: 'b_cron_1',
      kind: 'cron',
      command: 'Check rebuild status',
      waits_for: '*/5 * * * * (recurring)',
      started_at: ago(300),
    },
  ],
};

type MockMemoryFile = {
  file: string;
  name: string | null;
  description: string | null;
  type: string | null;
  text: string;
  mtime: string;
};
type MockMemory = { index: string | null; files: MockMemoryFile[] };

/** The memory folders by session (Z2, Z4); w1 has an index and two files. */
const memories: Record<string, MockMemory> = {
  w1: {
    index:
      '# Memory\n\n- [User role](user_role.md) — the user runs flotilla\n- [Build](build.md) — how the frontend is checked',
    files: [
      {
        file: 'build.md',
        name: 'Build',
        description: 'How the frontend is checked',
        type: 'project',
        text: 'Run `npm run typecheck`, `npm run lint` and `npm run build`.\n\n| Check | Time |\n| --- | --- |\n| build | 0.7 s |',
        mtime: at(400),
      },
      {
        file: 'user_role.md',
        name: 'User role',
        description: 'Who the user is',
        type: 'user',
        text: 'The user runs **flotilla** and reviews every change.',
        mtime: at(-86_400),
      },
    ],
  },
};
/** The folder as it was before each change, newest last, for Undo (Z4). */
const memoryTrash: Record<string, MockMemory[]> = {};

const FLAG = /^[a-z0-9][a-z0-9_-]{0,23}$/;

/** Round 4 D7: w1's subagents, one running and one done; subagent-direct D8: a send of each kind. */
const subagents: {
  id: string;
  state: string;
  activity: unknown;
  updated: string;
  sends: Record<string, unknown>[];
  [key: string]: unknown;
}[] = [
  {
    id: 'a044fd2d1e477355e',
    type: 'reviewer',
    description: 'Review the board frontend against the spec',
    state: 'running',
    activity: doing.subagents[0].last_activity,
    started: at(42),
    updated: ago(20),
    tokens: tokens(800, 12_000, 40_000, 600_000),
    cost_usd: 0.8123,
    sends: [
      {
        id: 's1',
        text: 'Also check the Agents tab.',
        via: 'hook',
        state: 'queued',
        ts: ago(10),
        sent_ts: null,
        reason: null,
      },
    ],
  },
  {
    id: 'b19c33e0aa7f21c4d',
    type: 'general-purpose',
    description: 'Find where the chat cursor is computed',
    state: 'done',
    activity: null,
    started: at(10),
    updated: at(30),
    tokens: tokens(300, 4_000, 9_000, 120_000),
    cost_usd: 0.1544,
    sends: [
      {
        id: 's2',
        text: 'And where it is reset.',
        via: 'main',
        state: 'forwarded',
        ts: ago(30),
        sent_ts: null,
        reason: null,
      },
    ],
  },
  {
    id: 'd1',
    kind: 'delegate',
    agent: 'antigravity',
    access: 'edit',
    status: 'running',
    error: null,
    type: 'antigravity · gemini-3-pro-high',
    description: 'Run targeted pytest and verify AgentsTab delegate rendering',
    state: 'running',
    activity: doing.subagents[1].last_activity,
    started: at(48),
    updated: ago(5),
    tokens: 18_400,
    cost_usd: 0.0412,
    started_by: 'agent',
    notify_session: true,
    notify_lifecycle: false,
    sends: [],
  },
  {
    id: 'd2',
    kind: 'delegate',
    agent: 'antigravity',
    access: 'read',
    status: 'timeout',
    error: 'timed out after 1800s',
    type: 'antigravity · gemini-2.5-flash',
    description: 'Scan docs/decisions.md for ACP notes',
    state: 'failed',
    activity: null,
    started: at(2),
    updated: at(28),
    tokens: 9_100,
    cost_usd: 0.0115,
    started_by: 'agent',
    notify_session: true,
    notify_lifecycle: false,
    sends: [],
  },
];

const agentChat = (id: string) => [
  { kind: 'user', ts: at(42), text: `Task for ${id}: review the board frontend against the spec.` },
  { kind: 'thinking', ts: at(43), text: 'Start with the router, then the chat.' },
  {
    kind: 'tool',
    ts: at(44),
    tool: 'Read',
    input: JSON.stringify({ file_path: '/home/alice/flotilla/frontend/src/app/router.tsx' }),
    result: 'export function navigate(...)',
    result_ts: at(45),
    error: false,
    id: `toolu_${id}_1`,
  },
  { kind: 'assistant', ts: at(46), text: 'The router is fine. **Next**: the chat tab.' }, // turn-cost D15, D17: a subagent's turn whose model has no price.
  {
    kind: 'turn',
    ts: at(46),
    calls: 1,
    cost_usd: null,
    context: 45_200,
    tokens: 45_900,
    context_added: 45_400,
    open: false,
  },
];
const agentChats: Record<string, Record<string, unknown>[]> = Object.fromEntries(
  subagents.map((agent) => [agent.id, agentChat(agent.id)]),
);
const subagentsBySession: Record<string, typeof subagents> = {
  w1: subagents,
};
function finishMockDelegate(agent: (typeof subagents)[number], replyText: string) {
  setTimeout(() => {
    if (agent.state !== 'running') return;
    const now = new Date().toISOString();
    const items = agentChats[agent.id] ?? [];
    items.push(
      { kind: 'thinking', ts: now, text: 'Checking the workspace and drafting the reply.' },
      { kind: 'assistant', ts: now, text: replyText },
    );
    const queued = (agent.sends as { state: string; text: string; sent_ts?: string | null }[]).find(
      (item) => item.state === 'queued',
    );
    if (queued) {
      queued.state = 'sent';
      queued.sent_ts = now;
      items.push({ kind: 'user', ts: now, text: queued.text });
      agent.updated = now;
      agent.latest = { ts: now, kind: 'text', text: 'Continuing queued follow-up…' };
      finishMockDelegate(agent, `Follow-up reply for "${queued.text.trim().slice(0, 80)}".`);
      return;
    }
    agent.state = 'done';
    agent.status = 'done';
    agent.activity = null;
    agent.latest = null;
    agent.updated = now;
    agent.tokens = Number(agent.tokens ?? 0) + 4_200;
    agent.cost_usd = Number((Number(agent.cost_usd ?? 0) + 0.018).toFixed(4));
    agent.context = { used: 38_400, window: 1_000_000, pct: 3.8 };
  }, 900);
}

/** Round 4 D15: two windows from w1's runner, 7 days of reports and one transcript rejection. */
const HOUR = 3_600_000;
const nextReset = (period: number) => Math.ceil(Date.now() / period) * period;
const usageHistory = (() => {
  const points: Record<string, unknown>[] = [];
  const start = Date.now() - 7 * 24 * HOUR;
  for (let time = start; time < Date.now(); time += 2 * HOUR) {
    const five = ((time % (5 * HOUR)) / (5 * HOUR)) * 0.9;
    points.push({
      ts: new Date(time).toISOString(),
      type: 'five_hour',
      utilization: +five.toFixed(2),
      status: five >= 0.8 ? 'allowed_warning' : 'allowed',
      resets_at: (Math.ceil(time / (5 * HOUR)) * 5 * HOUR) / 1000,
      session: 'w1',
    });
    const week = ((time - start) / (7 * 24 * HOUR)) * 0.73;
    points.push({
      ts: new Date(time + 60_000).toISOString(),
      type: 'seven_day',
      utilization: +week.toFixed(2),
      status: 'allowed',
      resets_at: nextReset(7 * 24 * HOUR) / 1000,
      session: 'w1',
    });
  }
  points.push({
    ts: new Date(Date.now() - 50 * HOUR).toISOString(),
    type: 'five_hour',
    utilization: null,
    status: 'rejected',
    resets_at: (Date.now() - 47 * HOUR) / 1000,
    session: 'w2',
  });
  return points;
})();

function usageLeft() {
  return {
    limits: [
      {
        type: 'five_hour',
        utilization: 0.86,
        status: 'allowed_warning',
        resets_at: nextReset(5 * HOUR) / 1000,
        updated: ago(40),
        source_session: 'w1',
      },
      {
        type: 'seven_day',
        utilization: 0.73,
        status: 'allowed',
        resets_at: nextReset(7 * 24 * HOUR) / 1000,
        updated: ago(40),
        source_session: 'w1',
      },
    ],
    history: usageHistory,
    last_rejection: {
      ts: new Date(Date.now() - 50 * HOUR).toISOString(),
      type: 'five_hour',
      resets_at: (Date.now() - 47 * HOUR) / 1000,
      session: 'w2',
    },
  };
}

/** Round 4 D14: one writer for every open /live stream; each turn's final items join the chat. */
const liveClients = new Set<ServerResponse>();
let liveTimer: ReturnType<typeof setTimeout> | undefined;
let liveTurn = 0;

function liveSend(event: Record<string, unknown>) {
  for (const client of liveClients) client.write(`data: ${JSON.stringify(event)}\n\n`);
}

function liveRun() {
  if (!liveClients.size || liveTurn >= 30) {
    liveTimer = undefined;
    return;
  }
  liveTurn += 1;
  const thinking = `Turn ${liveTurn}: check what changed.\nThen answer briefly.`;
  const text = `Streamed answer ${liveTurn}: the **build** passes.\n\n- first item\n- second item\n\n\`\`\`sh\nnpm run build\nnpm test\n\`\`\`\n\nDone.`;
  const steps: (() => void)[] = [];
  for (const word of thinking.split(/(?<= )/)) {
    steps.push(() => liveSend({ type: 'delta', block: 'thinking', index: 0, text: word }));
  }
  for (const word of text.split(/(?<= )/)) {
    steps.push(() => liveSend({ type: 'delta', block: 'text', index: 1, text: word }));
  }
  steps.push(() => {
    liveSend({ type: 'block_end' });
    const ts = new Date().toISOString();
    chat.push({ kind: 'thinking', ts, text: thinking }, { kind: 'assistant', ts, text });
  });
  let index = 0;
  const tick = () => {
    if (index < steps.length) {
      steps[index++]();
      liveTimer = setTimeout(tick, 120);
    } else liveTimer = setTimeout(liveRun, 9000);
  };
  liveTimer = setTimeout(tick, 1500);
}

/**
 * How the next move to the background answers (background-tool D1, D2): moved, gone (the agent
 * answers false) or fail (the agent answers an error); `POST /api/mock/background {answer}` sets it.
 */
let backgroundAnswer: 'moved' | 'gone' | 'fail' = 'moved';

/** The settings page's values (background-tool D10). */
const settings = {
  auto_background_minutes: 0,
  auto_continue: true,
  continue_week_left_pct: 20,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50_000,
  cold_cache_idle_seconds: 300,
  delegate_agy: true,
  delegate_models: {} as Record<string, string>,
  delegate_codebase_memory: false,
  codebase_memory: true,
  native_spawn: 'allow',
  resource_mode: 'alert' as 'off' | 'alert' | 'auto_stop',
  resource_warn_mem_pct: 15 as number | null,
  resource_warn_swap_gib: 8 as number | null,
  resource_warn_load: 1.5 as number | null,
  resource_warn_rss_pct: 25 as number | null,
  resource_warn_cpu_pct: 50 as number | null,
  resource_critical_mem_pct: 5 as number | null,
  resource_critical_swap_gib: 32 as number | null,
  resource_critical_load: 4 as number | null,
  resource_auto_stop: false,
  resource_oom_kill: true,
  new_message_alert: false,
  new_message_alert_minutes: 5,
  guardrails: 'off' as 'off' | 'observe' | 'ask',
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  manager_start_session: 'off' as 'off' | 'ask' | 'on',
  manager_edit_peers: 'off' as 'off' | 'ask' | 'on',
  manager_control_sessions: 'off' as 'off' | 'ask' | 'on',
  manager_forget_sessions: 'off' as 'off' | 'ask' | 'on',
};

const nativeAgentSettings: NativeAgentSettings = {
  drivers: {
    claude: {
      auto_compact: { mode: 'default' },
      auto_compact_options: {
        modes: ['default', 'custom', 'off'],
        unit: 'percent',
        maximum: 100,
        integer: false,
      },
      retention: { mode: 'days', days: 30, configured: false, error: null },
    },
    antigravity: {
      auto_compact: { mode: 'default' },
      auto_compact_options: {
        modes: ['default', 'custom'],
        unit: 'percent',
        maximum: 100,
        integer: true,
      },
      retention: { mode: 'manual' },
    },
    codex: {
      auto_compact: { mode: 'default' },
      auto_compact_options: {
        modes: ['default', 'custom'],
        unit: 'tokens',
        maximum: Number.MAX_SAFE_INTEGER,
        integer: true,
      },
      retention: { mode: 'manual' },
    },
  },
};

const nativeCompactOverrides = new WeakMap<
  Record<string, unknown>,
  Map<string, NativeAutoCompact | null>
>();

/** Validate a mock policy with the same mode and range the UI advertises. */
function isNativeCompactPolicy(
  value: unknown,
  options: NativeAutoCompactOptions,
): value is NativeAutoCompact {
  if (typeof value !== 'object' || value === null || Array.isArray(value) || !('mode' in value))
    return false;
  const keys = Object.keys(value);
  if (value.mode === 'custom') {
    if (keys.length !== 2 || !('value' in value) || typeof value.value !== 'number') return false;
  } else if (keys.length !== 1) {
    return false;
  }
  return validNativeAutoCompact(value as NativeAutoCompactDraft, options);
}

function moveToBackground(
  name: string,
  session: Record<string, unknown>,
  id: string,
): [number, unknown] {
  if (!(session.capabilities as Record<string, boolean>).background_tool) {
    return [
      409,
      { detail: `the ${String(session.driver)} driver cannot move a tool to the background` },
    ];
  }
  if (!session.running) return [409, { detail: `${name} is not running` }];
  if (backgroundAnswer === 'fail') {
    return [502, { detail: 'the agent could not move it: background tasks are disabled' }];
  }
  const movable =
    (session.movable_tools as { tool_use_id: string; tool: string; since: string }[]) ?? [];
  const call = movable.find((item) => item.tool_use_id === id);
  if (backgroundAnswer === 'gone' || !call) return [200, { backgrounded: false }];
  session.movable_tools = movable.filter((item) => item !== call);
  if (call.tool === 'Bash') {
    session.background_tasks = [
      ...((session.background_tasks as unknown[]) ?? []),
      {
        id: `b_${id}`,
        kind: 'shell',
        command: 'npm test -- --run',
        waits_for: null,
        started_at: call.since,
      },
    ];
    session.activity = { kind: 'text', phase: 'model', tool: null, input: null, since: ago(0) };
    if (name === 'w1') doing.activity = session.activity as typeof doing.activity;
  }
  return [200, { backgrounded: true }];
}

/** The round-4 routes (specs/flotilla-round4.md D7, D12-D16); true when one answered. */
async function round4(req: IncomingMessage, res: ServerResponse, path: string): Promise<boolean> {
  const sessionRoute = path.match(/^\/api\/sessions\/([^/]+)\/(.+)$/);
  if (req.method === 'GET' && path === '/api/usage-left') {
    send(res, 200, usageLeft());
    return true;
  }
  if (req.method === 'GET' && path === '/api/deploy-notice') {
    send(res, 200, { notice: null, boot: 'mock', page: null });
    return true;
  }
  if (req.method === 'GET' && path === '/api/version') {
    // Dev bakes no build, so the page never compares and shows no deploy notice (D24).
    send(res, 200, { serve_commit: null, page: null, changes: null });
    return true;
  }
  if (!sessionRoute) return false;
  const name = decodeURIComponent(sessionRoute[1]);
  const rest = sessionRoute[2];
  const session = board.sessions[name];
  if (!session) {
    if (/^(subagents|agents|child-settings|live|questions|tools)/.test(rest)) {
      send(res, 404, { detail: `unknown session ${name}` });
      return true;
    }
    return false;
  }
  if (req.method === 'GET' && rest === 'live') {
    if (!(session.capabilities as Record<string, boolean>).streaming || !session.running) {
      send(res, 404, { detail: `${name} does not stream` });
      return true;
    }
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
    res.write(': connected\n\n');
    liveClients.add(res);
    const keepAlive = setInterval(() => res.write(': keep-alive\n\n'), 15_000);
    req.on('close', () => {
      clearInterval(keepAlive);
      liveClients.delete(res);
    });
    if (!liveTimer) liveRun();
    return true;
  }
  if (req.method === 'GET' && rest === 'subagents') {
    send(res, 200, subagentsBySession[name] ?? []);
    return true;
  }
  if (req.method === 'POST' && rest === 'agents') {
    const body = JSON.parse(await readBody(req)) as {
      title?: string | null;
      name?: string | null;
      driver?: string;
      model?: string | null;
      effort?: string | null;
      prompt?: string | null;
      dir?: string | null;
      isolated?: boolean;
      notify_parent?: boolean;
    };
    if (session.parent) {
      send(res, 409, { detail: 'cannot create a child agent inside another child agent' });
      return true;
    }
    const isolated = body.isolated === true;
    const notifyParent = body.notify_parent === true;
    if (isolated && notifyParent) {
      send(res, 409, { detail: 'isolated child agent cannot notify parent' });
      return true;
    }
    const driver = (body.driver ?? 'antigravity') as Driver;
    if (!['antigravity', 'claude', 'codex'].includes(driver)) {
      send(res, 409, { detail: `unknown driver ${driver}` });
      return true;
    }
    const title = typeof body.title === 'string' && body.title.trim() ? body.title.trim() : null;
    if (title && title.length > 200) {
      send(res, 409, { detail: 'title must be at most 200 characters' });
      return true;
    }
    const dir =
      body.dir !== undefined && body.dir !== null
        ? body.dir.trim()
        : String(session.dir ?? '/home/alice/flotilla');
    if (!dir || dir.includes('missing')) {
      send(res, 409, { detail: `dir is not a directory: ${body.dir}` });
      return true;
    }
    const existing = new Set(Object.keys(board.sessions));
    let childName = typeof body.name === 'string' ? body.name.trim() : '';
    if (childName) {
      if (!SESSION_NAME_RE.test(childName)) {
        send(res, 409, {
          detail:
            'name must be 1-48 lowercase letters, digits, - or _, starting with a letter or digit',
        });
        return true;
      }
      if (existing.has(childName)) {
        send(res, 409, { detail: `session ${childName} already exists` });
        return true;
      }
    } else {
      childName =
        deriveChildName(name, title ?? '1', existing) || deriveChildName(name, '1', existing);
    }
    const now = new Date().toISOString();
    const prompt = typeof body.prompt === 'string' && body.prompt.trim() ? body.prompt : null;
    const id = `child-${Date.now().toString(36)}`;
    board.sessions[childName] = {
      id,
      driver,
      capabilities: { ...(board.driver_capabilities[driver] ?? {}) },
      screen: `flotilla_${childName}`,
      dir,
      started: now,
      running: true,
      status: prompt ? 'busy' : 'idle',
      session_id: `${id}-conv`,
      harness,
      usage: usage(0, 0),
      ...extras(
        [],
        typeof body.model === 'string' && body.model.trim() ? body.model.trim() : null,
        typeof body.effort === 'string' && body.effort ? body.effort : null,
        [],
        [],
      ),
      parent: name,
      title,
      isolated,
      notify_parent: notifyParent,
      summary: '',
      activity: {
        kind: 'idle',
        phase: prompt ? 'model' : 'idle',
        tool: null,
        input: null,
        since: now,
      },
    };
    if (!isolated && !graphPairs.some((pair) => samePair(pair, childName, name))) {
      graphPairs = [...graphPairs, [childName, name]];
    }
    send(res, 200, {
      name: childName,
      id,
      parent: name,
      title,
      driver,
      isolated,
      notify_parent: notifyParent,
      message: `started child agent ${childName}`,
    });
    return true;
  }
  if (req.method === 'POST' && rest === 'child-settings') {
    if (!session.parent) {
      send(res, 409, { detail: `${name} is not a child agent` });
      return true;
    }
    const body = JSON.parse(await readBody(req)) as Record<string, unknown>;
    if (body.isolated === null || body.notify_parent === null) {
      send(res, 422, { detail: 'isolated and notify_parent cannot be null' });
      return true;
    }
    const nextIsolated =
      typeof body.isolated === 'boolean' ? body.isolated : Boolean(session.isolated);
    const nextNotifyParent =
      typeof body.notify_parent === 'boolean' ? body.notify_parent : Boolean(session.notify_parent);
    if (nextIsolated && nextNotifyParent) {
      send(res, 409, { detail: 'isolated child agent cannot notify parent' });
      return true;
    }
    if ('title' in body) {
      const nextTitle =
        typeof body.title === 'string' && body.title.trim() ? body.title.trim() : null;
      if (nextTitle && nextTitle.length > 200) {
        send(res, 409, { detail: 'title must be at most 200 characters' });
        return true;
      }
      session.title = nextTitle;
    }
    const wasIsolated = Boolean(session.isolated);
    session.isolated = nextIsolated;
    session.notify_parent = nextNotifyParent;
    if (!wasIsolated && nextIsolated) {
      graphPairs = graphPairs.filter((pair) => pair[0] !== name && pair[1] !== name);
    } else if (wasIsolated && !nextIsolated && typeof session.parent === 'string') {
      if (!graphPairs.some((pair) => samePair(pair, name, session.parent as string))) {
        graphPairs = [...graphPairs, [name, session.parent]];
      }
    }
    send(res, 200, {
      title: (session.title as string | null) ?? null,
      isolated: nextIsolated,
      notify_parent: nextNotifyParent,
    });
    return true;
  }
  const agentRoute = rest.match(/^subagents\/([^/]+)\/(chat|send|stop)$/);
  if (agentRoute) {
    const id = decodeURIComponent(agentRoute[1]);
    const list = subagentsBySession[name] ?? [];
    const agent = list.find((item) => item.id === id);
    const items = agentChats[id];
    if (!agent || !items) {
      send(res, 404, { detail: `unknown subagent ${id}` });
      return true;
    }
    if (req.method === 'GET' && agentRoute[2] === 'chat') {
      const url = new URL(req.url ?? '/', 'http://mock');
      const after = Number(url.searchParams.get('after') ?? 0);
      send(res, 200, { items: items.slice(after), from: after, cursor: String(items.length) });
    } else if (req.method === 'POST' && agentRoute[2] === 'send') {
      const text = (JSON.parse(await readBody(req)) as { text: string }).text;
      if (!text.trim()) send(res, 409, { detail: 'empty text' });
      else if (agent.kind === 'delegate' && agent.state === 'running') {
        const ts = new Date().toISOString();
        const item = {
          id: `s${Date.now()}`,
          text,
          via: 'hook' as const,
          state: 'queued' as const,
          ts,
          sent_ts: null,
          reason: null,
        };
        (agent.sends as (typeof item)[]).push(item);
        send(res, 200, item);
      } else if (agent.kind === 'delegate') {
        const ts = new Date().toISOString();
        items.push({ kind: 'user', ts, text });
        agent.state = 'running';
        agent.status = 'running';
        agent.error = null;
        agent.updated = ts;
        agent.latest = { ts, kind: 'text', text: 'Continuing conversation…' };
        finishMockDelegate(agent, `Follow-up reply for "${text.trim().slice(0, 80)}".`);
        send(res, 200, {
          id: `d-${id}-${Date.now()}`,
          text,
          via: 'hook',
          state: 'sent',
          ts,
          sent_ts: ts,
          reason: null,
        });
      } else {
        const ts = new Date().toISOString();
        const running = agent.state === 'running';
        const item = {
          id: `s${Date.now()}`,
          text,
          via: running ? 'hook' : 'main',
          state: running ? 'queued' : 'forwarded',
          ts,
          sent_ts: null,
          reason: null,
        };
        agent.sends.push(item);
        agent.updated = ts;
        send(res, 200, item);
      }
    } else if (req.method === 'POST') {
      if (agent.state !== 'running') {
        send(res, 409, { detail: `${id} is not running` });
      } else {
        agent.state = 'stopped';
        if (agent.kind === 'delegate') agent.status = 'stopped';
        agent.activity = null;
        send(res, 200, {
          message: `stopped ${agent.kind === 'delegate' ? 'delegate' : 'the task of'} ${id}`,
        });
      }
    } else return false;
    return true;
  }
  const toolRoute = rest.match(/^tools\/([^/]+)\/background$/);
  if (req.method === 'POST' && toolRoute) {
    send(res, ...moveToBackground(name, session, decodeURIComponent(toolRoute[1])));
    return true;
  }
  const answerRoute = rest.match(/^questions\/([^/]+)\/answer$/);
  if (req.method === 'POST' && answerRoute) {
    const id = decodeURIComponent(answerRoute[1]);
    const item = chat.find((entry) => 'id' in entry && entry.id === id) as
      Record<string, unknown> | undefined;
    if (!(session.capabilities as Record<string, boolean>).questions) {
      send(res, 409, { detail: `${name} cannot take answers` });
    } else if (!item || item.result !== null) {
      send(res, 409, { detail: `no open question ${id}` });
    } else {
      const { answers } = JSON.parse(await readBody(req)) as { answers: Record<string, string> };
      item.result = `Your questions have been answered: ${Object.entries(answers)
        .map(([question, answer]) => `"${question}"="${answer}"`)
        .join(', ')}`;
      item.result_ts = new Date().toISOString();
      for (const alert of userAlerts) {
        if ((alert.data as { tool_use_id?: string }).tool_use_id === id) {
          alert.resolved_ts = item.result_ts;
          alertsVersion += 1;
        }
      }
      send(res, 200, { ok: true });
    }
    return true;
  }
  return false;
}

function send(res: ServerResponse, status: number, body: unknown) {
  res.statusCode = status;
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify(body));
}

type MockStarredStatus = 'working' | 'idle' | 'waiting' | 'error' | 'stopped';

type MockStarredActivity = {
  id: string;
  text: string;
  started_ts: string;
  duration_s?: number | null;
};

type MockStarredQuestion = {
  id: string;
  question: string;
  options: string[] | null;
  multi: boolean;
};

type MockStarredPeerMessage = {
  id: string;
  ts: string;
  direction: 'in' | 'out';
  peer: string;
  kind: string;
  text: string;
  open?: boolean;
  overdue?: boolean;
};

type MockStarredFeedItem = {
  id: string;
  ts: string;
  session: string;
  kind: 'message' | 'run' | 'question' | 'error';
  text: string;
  target?: string | null;
};

type MockStarredOverlay = {
  status: MockStarredStatus;
  status_since: string | null;
  error: { text: string; ts: string; resets_at?: string | null } | null;
  activities: MockStarredActivity[];
  last_reply: string | null;
  last_reply_ts: string | null;
  tasks_done: number;
  tasks_total: number;
  active_task: string | null;
  subagents: Record<string, unknown>[];
  open_questions: MockStarredQuestion[];
  overdue_count: number;
  overdue_reason?: string | null;
  peer_open_in: number;
  peer_open_out: number;
  peer_messages: MockStarredPeerMessage[];
  seq: number;
};

const IMP_SCRIPT = [
  'thinking',
  'reading runs.py',
  'editing ChatTab.tsx',
  'running Bash: npm test',
  'searching the web',
  'calling track_run',
  'started test-writer',
  '→ agy_flotilla: info …',
];

let impScriptIndex = 2;
let impActivitySeq = 3;
let starredFeedSeq = 10;

const starredOverlays: Record<string, MockStarredOverlay> = {
  implementer: {
    status: 'working',
    status_since: ago(480),
    error: null,
    activities: [
      { id: 'imp-act-1', text: 'thinking', started_ts: ago(22), duration_s: 6 },
      { id: 'imp-act-2', text: 'reading runs.py', started_ts: ago(16), duration_s: 11 },
      { id: 'imp-act-3', text: 'editing ChatTab.tsx', started_ts: ago(3), duration_s: null },
    ],
    last_reply: [
      'Wired `formatElapsed` rollover across `activity.ts` and `StarredCard`.',
      '',
      'All 78 unit tests pass so far; finishing integration checks next.',
    ].join('\n'),
    last_reply_ts: ago(35),
    tasks_done: 3,
    tasks_total: 5,
    active_task: 'Wire Starred tab and rollover formatters',
    subagents: [
      {
        id: 'a_tw_1',
        description: 'test-writer: formatElapsed and StarredPage checks',
        last_activity: {
          kind: 'tool',
          phase: 'tool',
          tool: 'Bash',
          input: JSON.stringify({ command: 'npm run typecheck' }),
          since: ago(18),
        },
        since: ago(90),
      },
    ],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 1,
    peer_open_out: 1,
    peer_messages: [
      {
        id: 'pm_imp_1',
        ts: ago(45),
        direction: 'out',
        peer: 'agy_flotilla',
        kind: 'info',
        text: 'Shared formatters and /api/starred mock fixtures are ready.',
        open: false,
      },
      {
        id: 'pm_imp_2',
        ts: ago(15),
        direction: 'in',
        peer: 'codex-driver',
        kind: 'ask',
        text: 'Should turn errors carry resets_at in ISO UTC?',
        open: true,
      },
    ],
    seq: 1,
  },
  manager: {
    status: 'waiting',
    status_since: ago(95),
    error: null,
    activities: [
      { id: 'mgr-act-1', text: 'reading specs/starred.md', started_ts: ago(140), duration_s: 12 },
      { id: 'mgr-act-2', text: '→ implementer: task …', started_ts: ago(120), duration_s: 8 },
      { id: 'mgr-act-3', text: 'waiting for you', started_ts: ago(95), duration_s: null },
    ],
    last_reply: [
      'Phase 1 prototype layout is ready for review.',
      '',
      'Waiting on your choice for the phase 2 index store before queuing backend tasks.',
    ].join('\n'),
    last_reply_ts: ago(95),
    tasks_done: 2,
    tasks_total: 4,
    active_task: 'Lock Phase 2 storage decision',
    subagents: [],
    open_questions: [
      {
        id: 'q_mgr_db',
        question: 'Which DB for phase 2 index?',
        options: ['PostgreSQL', 'SQLite WAL'],
        multi: false,
      },
      {
        id: 'q_mgr_checks',
        question: 'Which checks before Phase 2 merge?',
        options: ['Playwright smoke', 'Full pytest suite'],
        multi: true,
      },
    ],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 1,
    peer_messages: [
      {
        id: 'pm_mgr_1',
        ts: ago(120),
        direction: 'out',
        peer: 'implementer',
        kind: 'task',
        text: 'Ship Phase 1 mock prototype on port 5185.',
        open: true,
      },
      {
        id: 'pm_mgr_2',
        ts: ago(240),
        direction: 'in',
        peer: 'researcher',
        kind: 'answer',
        text: 'Single combined /api/starred poll keeps UI under 1 req / 2 s.',
        open: false,
      },
    ],
    seq: 1,
  },
  'photo-backfill': {
    status: 'working',
    status_since: ago(10800),
    error: null,
    activities: [
      { id: 'pb-act-1', text: 'calling track_run', started_ts: ago(1010), duration_s: 4 },
      { id: 'pb-act-2', text: 'reading backfill.log', started_ts: ago(995), duration_s: 7 },
      { id: 'pb-act-3', text: 'waiting on shard lock', started_ts: ago(980), duration_s: null },
    ],
    last_reply: [
      'Range 683 wrote 142k docs before checkpoint.',
      '',
      'Log has not advanced for 16 min; process is still alive waiting on shard lock.',
    ].join('\n'),
    last_reply_ts: ago(980),
    tasks_done: 1,
    tasks_total: 3,
    active_task: 'Monitor backfill ranges 683..4000',
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [
      {
        id: 'pm_pb_1',
        ts: ago(1800),
        direction: 'out',
        peer: 'manager',
        kind: 'info',
        text: 'Started backfill run (4000 ranges, stall 15 min).',
        open: false,
      },
    ],
    seq: 1,
  },
  'codex-driver': {
    status: 'working',
    status_since: ago(900),
    error: null,
    activities: [
      { id: 'cd-act-1', text: 'reading codex_driver.py', started_ts: ago(65), duration_s: 14 },
      { id: 'cd-act-2', text: 'editing app_server.py', started_ts: ago(42), duration_s: 21 },
      { id: 'cd-act-3', text: 'thinking', started_ts: ago(14), duration_s: null },
    ],
    last_reply:
      'Token/cost parity adapter wired; pausing parity-sync until rate-limit window resets.',
    last_reply_ts: ago(50),
    tasks_done: 4,
    tasks_total: 6,
    active_task: 'Wire usage_left and delta streaming',
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 1,
    peer_open_out: 1,
    peer_messages: [
      {
        id: 'pm_cd_1',
        ts: ago(40),
        direction: 'out',
        peer: 'implementer',
        kind: 'info',
        text: 'Snapshots restore by thread_id works; testing cost calculation next.',
        open: false,
      },
      {
        id: 'pm_cd_2',
        ts: ago(15),
        direction: 'in',
        peer: 'implementer',
        kind: 'tell',
        text: 'Check formatElapsed for >24h resets too.',
        open: true,
      },
    ],
    seq: 1,
  },
  'usage-watcher': {
    status: 'error',
    status_since: ago(180),
    error: {
      text: 'usage limit, resets 4:36',
      ts: ago(180),
      resets_at: new Date(Date.now() + 2 * 3600_000).toISOString(),
    },
    activities: [
      { id: 'uw-act-1', text: 'reading usage_left', started_ts: ago(220), duration_s: 5 },
      {
        id: 'uw-act-2',
        text: 'running Bash: check_quota.py',
        started_ts: ago(205),
        duration_s: 18,
      },
      { id: 'uw-act-3', text: '→ manager: info …', started_ts: ago(182), duration_s: 2 },
    ],
    last_reply: [
      'Hit Claude 5h usage limit on retry.',
      '',
      'Error: usage limit, resets 4:36. Waiting to resume batch.',
    ].join('\n'),
    last_reply_ts: ago(180),
    tasks_done: 1,
    tasks_total: 2,
    active_task: null,
    subagents: [],
    open_questions: [],
    overdue_count: 1,
    overdue_reason: 'at a usage limit',
    peer_open_in: 1,
    peer_open_out: 0,
    peer_messages: [
      {
        id: 'pm_uw_1',
        ts: ago(720),
        direction: 'in',
        peer: 'manager',
        kind: 'ask',
        text: 'Confirm 5h window reset time before resuming batch.',
        open: true,
        overdue: true,
      },
    ],
    seq: 1,
  },
  researcher: {
    status: 'idle',
    status_since: ago(314),
    error: null,
    activities: [
      { id: 'rs-act-1', text: 'searching the web', started_ts: ago(361), duration_s: 12 },
      { id: 'rs-act-2', text: 'reading jetski.md', started_ts: ago(349), duration_s: 28 },
      {
        id: 'rs-act-3',
        text: 'editing orchestrators-design.md',
        started_ts: ago(321),
        duration_s: 7,
      },
    ],
    last_reply: [
      'Checked 14 orchestrator architectures and Jetski internals across 3 harness layers.',
      'Compared polling budgets, card density, and long-reply clamping behaviour on 390 px screens.',
      '',
      '1. Single combined /api/starred poll keeps UI under 1 req / 2 s.',
      '2. FIFO 3-line ticker avoids card height jitter during fast tool bursts.',
      '',
      'Conclusion: use CSS slide-up mask for the ticker and truncate last_reply from the start so the final verdict stays visible.',
    ].join('\n'),
    last_reply_ts: ago(314),
    tasks_done: 3,
    tasks_total: 3,
    active_task: null,
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [
      {
        id: 'pm_rs_1',
        ts: ago(320),
        direction: 'out',
        peer: 'manager',
        kind: 'answer',
        text: 'Single combined /api/starred poll keeps UI under 1 req / 2 s.',
        open: false,
      },
    ],
    seq: 1,
  },
  t1: {
    status: 'stopped',
    status_since: ago(4200),
    error: null,
    activities: [],
    last_reply: 'Stopped cleanly after saving snapshot v3.',
    last_reply_ts: ago(4200),
    tasks_done: 0,
    tasks_total: 0,
    active_task: null,
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
  'test-runner': {
    status: 'working',
    status_since: ago(420),
    error: null,
    activities: [
      { id: 'tr-act-1', text: 'reading conftest.py', started_ts: ago(65), duration_s: 12 },
      { id: 'tr-act-2', text: 'running Bash: npm run build', started_ts: ago(40), duration_s: 19 },
      {
        id: 'tr-act-3',
        text: 'running Bash: pytest tests/e2e',
        started_ts: ago(19),
        duration_s: null,
      },
    ],
    last_reply: '64 of 100 e2e specs green so far; running compact viewport checks.',
    last_reply_ts: ago(55),
    tasks_done: 2,
    tasks_total: 3,
    active_task: 'Verify e2e smoke suite',
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
  'doc-sync': {
    status: 'idle',
    status_since: ago(740),
    error: null,
    activities: [
      { id: 'ds-act-1', text: 'reading styles.css', started_ts: ago(780), duration_s: 16 },
      { id: 'ds-act-2', text: 'editing panel-ui.md', started_ts: ago(760), duration_s: 20 },
    ],
    last_reply: 'Updated panel-ui.md local classes table and synced route notes.',
    last_reply_ts: ago(740),
    tasks_done: 2,
    tasks_total: 2,
    active_task: null,
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
  'lint-bot': {
    status: 'working',
    status_since: ago(120),
    error: null,
    activities: [
      {
        id: 'lb-act-1',
        text: 'running Bash: npm run typecheck',
        started_ts: ago(38),
        duration_s: 14,
      },
      { id: 'lb-act-2', text: 'running Bash: npm run lint', started_ts: ago(8), duration_s: null },
    ],
    last_reply: 'Typecheck passed with zero errors; linting starred components next.',
    last_reply_ts: ago(25),
    tasks_done: 2,
    tasks_total: 3,
    active_task: 'Run eslint and prettier checks',
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
  'db-migrator': {
    status: 'working',
    status_since: ago(2400),
    error: null,
    activities: [
      { id: 'dm-act-1', text: 'calling track_run', started_ts: ago(45), duration_s: 4 },
      { id: 'dm-act-2', text: 'reading schema.sql', started_ts: ago(11), duration_s: null },
    ],
    last_reply: 'Partition 312/500 indexed cleanly with zero lock contention.',
    last_reply_ts: ago(180),
    tasks_done: 1,
    tasks_total: 2,
    active_task: 'Rebuild 500 database shard indexes',
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
  'nightly-qa': {
    status: 'stopped',
    status_since: ago(7200),
    error: null,
    activities: [
      { id: 'nq-act-1', text: 'running Bash: pytest -q', started_ts: ago(7320), duration_s: 118 },
    ],
    last_reply: 'Nightly QA sweep complete: 1376 passed, 0 failed.',
    last_reply_ts: ago(7200),
    tasks_done: 4,
    tasks_total: 4,
    active_task: null,
    subagents: [],
    open_questions: [],
    overdue_count: 0,
    peer_open_in: 0,
    peer_open_out: 0,
    peer_messages: [],
    seq: 1,
  },
};

const starredFeed: MockStarredFeedItem[] = [
  {
    id: 'feed-1',
    ts: ago(15),
    session: 'codex-driver',
    kind: 'message',
    text: 'ask: Should turn errors carry resets_at in ISO UTC?',
    target: 'implementer',
  },
  {
    id: 'feed-2',
    ts: ago(45),
    session: 'implementer',
    kind: 'message',
    text: 'info: Shared formatters and /api/starred mock fixtures are ready.',
    target: 'agy_flotilla',
  },
  {
    id: 'feed-3',
    ts: ago(95),
    session: 'manager',
    kind: 'question',
    text: 'asks: Which DB for phase 2 index?',
  },
  {
    id: 'feed-4',
    ts: ago(180),
    session: 'usage-watcher',
    kind: 'error',
    text: 'usage limit, resets 4:36',
  },
  {
    id: 'feed-5',
    ts: ago(320),
    session: 'codex-driver',
    kind: 'run',
    text: 'parity-sync paused: waiting for rate limit (14/20 endpoints)',
  },
  {
    id: 'feed-6',
    ts: ago(980),
    session: 'photo-backfill',
    kind: 'run',
    text: 'backfill stalled at 683/4000 ranges (17%)',
  },
];

function pushFeed(item: Omit<MockStarredFeedItem, 'id'>) {
  starredFeed.unshift({ id: `feed-${++starredFeedSeq}`, ...item });
  if (starredFeed.length > 40) starredFeed.length = 40;
}

/** Let a module-level timer run without keeping node alive, so `vite build` (which loads this file) exits. */
const background = (timer: ReturnType<typeof setInterval>) =>
  (timer as unknown as { unref?: () => void }).unref?.();

/** Advance implementer's activity ticker every 4.5 s (specs/starred.md D7). */
background(
  setInterval(() => {
    const overlay = starredOverlays.implementer;
    if (!overlay || overlay.status !== 'working') return;
    const now = new Date().toISOString();
    impScriptIndex = (impScriptIndex + 1) % IMP_SCRIPT.length;
    const text = IMP_SCRIPT[impScriptIndex];
    const prev = overlay.activities[overlay.activities.length - 1];
    const finalized = prev
      ? {
          ...prev,
          duration_s: Math.max(1, Math.round((Date.now() - Date.parse(prev.started_ts)) / 1000)),
        }
      : null;
    const history = finalized
      ? [...overlay.activities.slice(0, -1), finalized]
      : [...overlay.activities];
    overlay.activities = [
      ...history,
      { id: `imp-act-${++impActivitySeq}`, text, started_ts: now, duration_s: null },
    ].slice(-3);
    if (implementerRun.progress) {
      const nextDone = implementerRun.progress.done >= 99 ? 78 : implementerRun.progress.done + 1;
      implementerRun.progress.done = nextDone;
      implementerRun.progress.eta_seconds = Math.max(1, Math.round((100 - nextDone) / 4));
      implementerRun.progress.eta = `${implementerRun.progress.eta_seconds} s`;
      implementerRun.last_progress_ts = now;
      implementerRun.last_line_ts = now;
    }
    overlay.seq += 1;
  }, 4500),
);

const LIVE_PEER_CHAT: [string, string, string, string][] = [
  [
    'codex-driver',
    'implementer',
    'info',
    'Added resets_at + delta streaming; parity suite 42/42 passing.',
  ],
  ['implementer', 'codex-driver', 'tell', 'Awesome, StarredCard ticker and peer feed look clean.'],
  ['codex-driver', 'implementer', 'ask', 'Did you keep formatDuration .toFixed(1) under 60 s?'],
  [
    'implementer',
    'codex-driver',
    'answer',
    'Yes, only formatElapsed uses whole seconds; >= 24 h rolls to d h in both.',
  ],
  ['codex-driver', 'implementer', 'info', 'Rebased onto main; checking image upload parity next.'],
];
let livePeerIdx = 0;

/** Generate live peer-to-peer messages every 6.5 s between codex-driver and implementer. */
background(
  setInterval(() => {
    const [from, to, kind, text] = LIVE_PEER_CHAT[livePeerIdx % LIVE_PEER_CHAT.length];
    livePeerIdx += 1;
    const ts = new Date().toISOString();
    const baseId = `pm_live_${livePeerIdx}`;
    const sender = starredOverlays[from];
    const receiver = starredOverlays[to];
    if (sender) {
      sender.peer_messages = [
        {
          id: `${baseId}_out`,
          ts,
          direction: 'out' as const,
          peer: to,
          kind,
          text,
          open: kind === 'ask',
        },
        ...sender.peer_messages,
      ].slice(0, 4);
      sender.seq += 1;
    }
    if (receiver) {
      receiver.peer_messages = [
        {
          id: `${baseId}_in`,
          ts,
          direction: 'in' as const,
          peer: from,
          kind,
          text,
          open: kind === 'ask',
        },
        ...receiver.peer_messages,
      ].slice(0, 4);
      receiver.seq += 1;
    }
    pushFeed({ ts, session: from, kind: 'message', text: `${kind}: ${text}`, target: to });
  }, 6500),
);

type MockRun = {
  state: 'running' | 'paused' | 'stalled' | 'ended' | 'failed';
  [key: string]: unknown;
};

function deriveStatus(name: string, session: Record<string, unknown>): MockStarredStatus {
  const overlay = starredOverlays[name];
  if (overlay) return overlay.status;
  if (!session.running) return 'stopped';
  if (session.error) return 'error';
  if (session.status === 'waiting') return 'waiting';
  if (session.status === 'busy') return 'working';
  return 'idle';
}

function buildStarredResponse() {
  const buildCard = (name: string, session: Record<string, unknown>) => {
    const overlay = starredOverlays[name];
    const status = deriveStatus(name, session);
    const runs = (session.runs as MockRun[] | undefined) ?? [];
    const attention = (session.attention as string[]) ?? [];
    const openQuestions = overlay?.open_questions ?? [];
    const overdueCount = overlay?.overdue_count ?? 0;
    const error =
      overlay?.error ??
      ((session.error as { text: string; ts: string } | null | undefined)
        ? { ...(session.error as { text: string; ts: string }), resets_at: null }
        : null);
    const hasStalledRun = runs.some((run) => run.state === 'stalled');
    const needsUser =
      openQuestions.length > 0 || error !== null || overdueCount > 0 || hasStalledRun;
    const fallbackActivity = session.activity as Record<string, unknown> | null;
    const activities: MockStarredActivity[] =
      overlay?.activities ??
      (fallbackActivity && fallbackActivity.phase !== 'idle'
        ? [
            {
              id: `${name}-act`,
              text:
                fallbackActivity.phase === 'model'
                  ? 'thinking'
                  : fallbackActivity.phase === 'typing'
                    ? 'typing'
                    : fallbackActivity.phase === 'waiting_input'
                      ? 'waiting for you'
                      : String(fallbackActivity.tool ?? 'working'),
              started_ts: String(fallbackActivity.since ?? ago(10)),
              duration_s: null,
            },
          ]
        : []);
    const usageObj = session.usage as { cost_usd: number | null };
    return {
      name,
      driver: String(session.driver ?? 'claude'),
      model: (session.model as string | null) ?? null,
      status,
      status_since: overlay?.status_since ?? (fallbackActivity?.since as string | null) ?? null,
      needs_user: needsUser,
      attention,
      flotilla_code: session.flotilla_code,
      auto_reload_status: session.auto_reload_status ?? null,
      error,
      activities,
      last_reply: overlay?.last_reply ?? (String(session.summary ?? '') || null),
      last_reply_ts: overlay?.last_reply_ts ?? null,
      runs,
      tasks_done: overlay?.tasks_done ?? 0,
      tasks_total: overlay?.tasks_total ?? 0,
      active_task: overlay?.active_task ?? null,
      subagents: overlay?.subagents ?? [],
      background_tasks: (session.background_tasks as unknown[]) ?? [],
      open_questions: openQuestions,
      overdue_count: overdueCount,
      overdue_reason: overdueCount > 0 ? (overlay?.overdue_reason ?? 'receiver idle') : null,
      peer_open_in: overlay?.peer_open_in ?? 0,
      peer_open_out: overlay?.peer_open_out ?? 0,
      peer_messages: overlay?.peer_messages ?? [],
      context:
        (session.context as { used: number; window: number | null; pct: number | null } | null) ??
        null,
      cost_today_usd: usageObj?.cost_usd ?? null,
      capabilities: (session.capabilities as Record<string, boolean>) ?? {},
      children: [] as {
        name: string;
        title: string | null;
        driver: string | null;
        model: string | null;
        status: MockStarredStatus;
        needs_user: boolean;
        isolated: boolean;
        cost_today_usd: number | null;
      }[],
      seq: overlay?.seq ?? 1,
    };
  };

  const cards = Object.entries(board.sessions)
    .filter(
      ([, session]) => !(typeof session.parent === 'string' && session.parent in board.sessions),
    )
    .map(([name, session]) => {
      const card = buildCard(name, session);
      const childEntries = Object.entries(board.sessions).filter(
        ([, child]) => child.parent === name,
      );
      for (const [childName, childSession] of childEntries) {
        const childCard = buildCard(childName, childSession);
        card.children.push({
          name: childName,
          title: (childSession.title as string | null) ?? null,
          driver: childCard.driver,
          model: childCard.model,
          status: childCard.status,
          needs_user: childCard.needs_user,
          isolated: Boolean(childSession.isolated),
          cost_today_usd: childCard.cost_today_usd,
        });
        if (childCard.needs_user) card.needs_user = true;
        if (childCard.cost_today_usd !== null) {
          card.cost_today_usd = +((card.cost_today_usd ?? 0) + childCard.cost_today_usd).toFixed(4);
        }
      }
      return card;
    });

  const statusOrder: Record<MockStarredStatus, number> = {
    waiting: 0,
    error: 1,
    working: 2,
    idle: 3,
    stopped: 4,
  };
  cards.sort((a, b) => {
    if (a.needs_user !== b.needs_user) return a.needs_user ? -1 : 1;
    const byStatus = statusOrder[a.status] - statusOrder[b.status];
    return byStatus !== 0 ? byStatus : a.name.localeCompare(b.name);
  });

  const summary = {
    working: cards.filter((card) => card.status === 'working').length,
    waiting: cards.filter((card) => card.status === 'waiting').length,
    runs: cards.reduce(
      (sum, card) =>
        sum +
        card.runs.filter(
          (run) => run.state === 'running' || run.state === 'paused' || run.state === 'stalled',
        ).length,
      0,
    ),
    cost_today_usd: +cards.reduce((sum, card) => sum + (card.cost_today_usd ?? 0), 0).toFixed(2),
  };

  return { summary, cards, feed: starredFeed, settings: starredSettings };
}

async function readBody(req: IncomingMessage): Promise<string> {
  let body = '';
  for await (const chunk of req) body += chunk;
  return body;
}

let mockAuthAuthenticated = true;
let mockAuthUser = 'flotilla';

async function handle(req: IncomingMessage, res: ServerResponse) {
  const url = new URL(req.url ?? '/', 'http://mock');
  const path = url.pathname;
  if (req.method === 'GET' && path === '/auth/me') {
    res.setHeader('Cache-Control', 'no-store');
    return send(res, 200, {
      authenticated: mockAuthAuthenticated,
      mode: 'local',
      user: mockAuthAuthenticated ? mockAuthUser : null,
      email: null,
      groups: [],
      login_url: '/auth/login',
      logout_url: mockAuthAuthenticated ? '/auth/logout' : null,
    });
  }
  if (req.method === 'POST' && path === '/auth/login') {
    res.setHeader('Cache-Control', 'no-store');
    let body: { username?: unknown; password?: unknown; next?: unknown } = {};
    try {
      body = JSON.parse(await readBody(req)) as typeof body;
    } catch {
      body = {};
    }
    const username = typeof body.username === 'string' ? body.username.trim() : '';
    const password = typeof body.password === 'string' ? body.password : '';
    if (username !== 'flotilla' || !password) {
      return send(res, 401, { detail: 'Invalid username or password' });
    }
    mockAuthAuthenticated = true;
    mockAuthUser = username;
    const next = sanitizeLocalNext(typeof body.next === 'string' ? body.next : '/');
    return send(res, 200, { authenticated: true, user: mockAuthUser, next });
  }
  if (path === '/auth/logout') {
    res.setHeader('Cache-Control', 'no-store');
    if (req.method !== 'POST') return send(res, 405, { detail: 'Method Not Allowed' });
    mockAuthAuthenticated = false;
    return send(res, 200, { ok: true, redirect_url: '/auth/login' });
  }
  if (!mockAuthAuthenticated && path.startsWith('/api')) {
    res.setHeader('Cache-Control', 'no-store');
    return send(res, 401, { detail: 'Authentication required', login_url: '/auth/login' });
  }
  if (req.method === 'GET' && path === '/api/board')
    return send(res, 200, {
      ...board,
      delegate_agy: settings.delegate_agy,
      codebase_memory: settings.codebase_memory,
      codebase_memory_available: true,
      native_spawn: settings.native_spawn,
      new_message_alert: settings.new_message_alert,
      rtk_filter: settings.rtk_filter,
      redirect_questions_to_manager: settings.redirect_questions_to_manager,
      redirect_approvals_to_manager: settings.redirect_approvals_to_manager,
      cold_cache_guard: settings.cold_cache_guard,
      cold_cache_min_tokens: settings.cold_cache_min_tokens,
      cold_cache_idle_seconds: settings.cold_cache_idle_seconds,
      forgotten_jobs: processesReply().forgotten,
    });
  if (req.method === 'GET' && path === '/api/processes') return send(res, 200, processesReply());
  if (req.method === 'POST' && path === '/api/processes/stop') {
    const result = await stopOne(JSON.parse(await readBody(req)) as StopBody);
    return send(res, result.status, result.reply ?? { detail: result.detail });
  }
  if (req.method === 'POST' && path === '/api/processes/stop-many') {
    const { targets } = JSON.parse(await readBody(req)) as { targets?: StopBody[] };
    if (!Array.isArray(targets) || !targets.length || targets.length > 200)
      return send(res, 422, { detail: 'give 1 to 200 targets' });
    const results = await Promise.all(
      targets.map(async (target) => {
        const result = await stopOne(target);
        return {
          target,
          status: result.status,
          reply: result.reply ?? null,
          error: result.detail ?? null,
        };
      }),
    );
    return send(res, 200, { results });
  }
  if (req.method === 'POST' && path === '/api/processes/ping') {
    const { keys } = JSON.parse(await readBody(req)) as { keys?: string[] };
    if (!Array.isArray(keys) || !keys.length || keys.length > 200)
      return send(res, 422, { detail: 'give 1 to 200 keys' });
    return send(res, 200, { results: keys.map(pingOne) });
  }
  if (req.method === 'GET' && path === '/api/starred')
    return send(res, 200, buildStarredResponse());
  if (req.method === 'PATCH' && path === '/api/starred/settings') {
    const changes = JSON.parse(await readBody(req)) as Partial<StarredSettings>;
    Object.assign(starredSettings, changes);
    return send(res, 200, starredSettings);
  }
  const userQuestionMatch = path.match(/^\/api\/user-questions\/([^/]+)\/answer$/);
  if (req.method === 'POST' && userQuestionMatch) {
    const id = decodeURIComponent(userQuestionMatch[1]);
    const body = JSON.parse(await readBody(req)) as { answer: string | string[] };
    const answerText = Array.isArray(body.answer)
      ? body.answer.join(', ')
      : String(body.answer ?? '');
    const now = new Date().toISOString();
    for (const [name, overlay] of Object.entries(starredOverlays)) {
      const idx = overlay.open_questions.findIndex((q) => q.id === id);
      if (idx !== -1) {
        const [answered] = overlay.open_questions.splice(idx, 1);
        overlay.seq += 1;
        if (overlay.open_questions.length === 0 && overlay.status === 'waiting') {
          overlay.status = 'working';
          overlay.status_since = now;
          const prev = overlay.activities[overlay.activities.length - 1];
          const done = prev
            ? {
                ...prev,
                duration_s: Math.max(
                  1,
                  Math.round((Date.now() - Date.parse(prev.started_ts)) / 1000),
                ),
              }
            : null;
          overlay.activities = [
            ...(done ? [...overlay.activities.slice(0, -1), done] : overlay.activities),
            {
              id: `${name}-ans-${Date.now()}`,
              text: 'thinking',
              started_ts: now,
              duration_s: null,
            },
          ].slice(-3);
          const session = board.sessions[name];
          if (session) {
            session.status = 'busy';
            session.attention = (session.attention as string[]).filter((r) => r !== 'waiting');
          }
        }
        pushFeed({
          ts: now,
          session: name,
          kind: 'question',
          text: `answered "${answered.question}": ${answerText}`,
        });
        return send(res, 200, { ok: true });
      }
    }
    for (const item of chat) {
      const asked = (item as { user_question?: { id: string | null; answer: unknown } })
        .user_question;
      if (asked?.id === id) {
        Object.assign(asked, { answer: body.answer, answered_ts: now });
        return send(res, 200, { ok: true });
      }
    }
    const alert = userAlerts.find(
      (item) => item.id === id || (item.data as { question_id?: string }).question_id === id,
    );
    if (alert) {
      alert.resolved_ts = now;
      alertsVersion += 1;
      return send(res, 200, { ok: true });
    }
    return send(res, 404, { detail: `unknown question ${id}` });
  }
  if (await round4(req, res, path)) return;
  if (path.startsWith('/api/import/')) return importRoute(req, url, res);
  if (path === '/api/graph/edges') return pairRoute(req, url, res);
  if (req.method === 'GET' && path === '/api/graph') {
    return send(
      res,
      200,
      graph(url.searchParams.get('agents') === '1', url.searchParams.get('since')),
    );
  }
  if (req.method === 'GET' && path === '/api/messages') {
    const session = url.searchParams.get('session');
    const workspaceId = url.searchParams.get('workspace');
    const limit = Math.min(Number(url.searchParams.get('limit') ?? 200), 1000);
    // W8: a workspace's messages are those from or to any of its sessions.
    const workspace = workspaces.find((item) => item.id === workspaceId);
    if (workspaceId && !workspace) {
      return send(res, 404, { detail: `unknown workspace ${workspaceId}` });
    }
    const members = workspace ? workspace.sessions : session ? [session] : null;
    const mine = (end: string) =>
      members!.some((name) => end === name || end.startsWith(`${name}/`));
    const state = url.searchParams.get('state');
    if (state !== null && state !== 'overdue' && state !== 'refused') {
      return send(res, 422, { detail: `unknown state ${state}` });
    }
    const filtered =
      state === 'overdue'
        ? flotillaMessages.filter((m) => m.state === 'overdue')
        : state === 'refused'
          ? flotillaMessages.filter((m) => m.kind === 'refuse' && !m.user_seen)
          : [...flotillaMessages, ...messages];
    const all = filtered as {
      from: string;
      to: string;
    }[];
    const items = members ? all.filter((m) => mine(m.from) || mine(m.to)) : all;
    const after = url.searchParams.get('after');
    if (after === null) return send(res, 200, items.slice(0, limit));
    // L4: from a cursor on, only what changed since; the mock's cursor is a change counter.
    const cursor = String(messagesVersion);
    return send(res, 200, { items: after === cursor ? [] : items.slice(0, limit), cursor });
  }
  if (req.method === 'GET' && path === '/api/secret-requests') {
    res.setHeader('Cache-Control', 'private, no-store');
    const sessionName = url.searchParams.get('session');
    if (sessionName && !board.sessions[sessionName]) {
      return send(res, 404, { detail: `unknown session ${sessionName}` });
    }
    const onlyOpen = url.searchParams.get('open') === '1';
    const items = secretRequests
      .filter(
        (row) =>
          (!onlyOpen || row.state === 'pending') && (!sessionName || row.session === sessionName),
      )
      .map((row) => ({ ...row }));
    return send(res, 200, items);
  }
  const secretAction = path.match(/^\/api\/secret-requests\/([^/]+)\/(provide|decline|revoke)$/);
  if (req.method === 'POST' && secretAction) {
    res.setHeader('Cache-Control', 'private, no-store');
    const id = decodeURIComponent(secretAction[1]);
    const action = secretAction[2];
    const row = secretRequests.find((item) => item.id === id);
    if (!row) return send(res, 404, { detail: `unknown secret request ${id}` });
    const now = new Date().toISOString();
    if (action === 'provide') {
      if (row.state !== 'pending') {
        return send(res, 409, { detail: `secret request ${id} is ${row.state}` });
      }
      let body: Record<string, unknown>;
      try {
        const parsed = JSON.parse((await readBody(req)) || '{}') as unknown;
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return send(res, 422, { detail: 'invalid provide body' });
        }
        body = parsed as Record<string, unknown>;
      } catch {
        return send(res, 422, { detail: 'invalid JSON body' });
      }
      const extra = Object.keys(body).filter((k) => k !== 'value' && k !== 'write_target_file');
      if (
        extra.length ||
        typeof body.value !== 'string' ||
        !body.value.trim() ||
        body.value.includes('\0') ||
        Buffer.byteLength(body.value, 'utf8') > 65536 ||
        (body.write_target_file !== undefined && typeof body.write_target_file !== 'boolean')
      ) {
        return send(res, 422, { detail: 'invalid secret value' });
      }
      row.state = 'provided';
      row.provided_ts = now;
      row.file_path = `/tmp/flotilla-mock/secrets/${row.session_id ?? row.session ?? 'session'}/${row.id}-${row.name}.env`;
      row.target_file_written = Boolean(row.target_file && body.write_target_file !== false);
      syncSecretRequest(row);
      return send(res, 200, { ...row });
    }
    if (action === 'decline') {
      if (row.state !== 'pending') {
        return send(res, 409, { detail: `secret request ${id} is ${row.state}` });
      }
      let body: Record<string, unknown>;
      try {
        const raw = (await readBody(req)).trim();
        const parsed = raw ? (JSON.parse(raw) as unknown) : {};
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return send(res, 422, { detail: 'invalid decline body' });
        }
        body = parsed as Record<string, unknown>;
      } catch {
        return send(res, 422, { detail: 'invalid JSON body' });
      }
      const extra = Object.keys(body).filter((k) => k !== 'reason');
      if (
        extra.length ||
        (body.reason !== undefined && body.reason !== null && typeof body.reason !== 'string')
      ) {
        return send(res, 422, { detail: 'invalid decline reason' });
      }
      const reason =
        typeof body.reason === 'string' && body.reason.trim() ? body.reason.trim() : null;
      if (reason && reason.length > 500) {
        return send(res, 422, { detail: 'decline reason is too long' });
      }
      row.state = 'declined';
      row.declined_ts = now;
      row.decline_reason = reason;
      syncSecretRequest(row);
      return send(res, 200, { ...row });
    }
    if (row.state !== 'provided') {
      return send(res, 409, { detail: `secret request ${id} is ${row.state}` });
    }
    row.state = 'revoked';
    row.revoked_ts = now;
    syncSecretRequest(row);
    return send(res, 200, { ...row });
  }
  if (req.method === 'GET' && path === '/api/driver-approvals') {
    const sessionName = url.searchParams.get('session');
    if (sessionName && !board.sessions[sessionName]) {
      return send(res, 404, { detail: `unknown session ${sessionName}` });
    }
    const onlyOpen = url.searchParams.get('open') === '1';
    const items = driverApprovals.filter(
      (item) =>
        (!onlyOpen || item.resolved_ts === null) && (!sessionName || item.session === sessionName),
    );
    return send(res, 200, items);
  }
  if (req.method === 'GET' && path === '/api/user-alerts') {
    const after = url.searchParams.get('after') ?? '';
    const cursor = String(alertsVersion);
    return send(res, 200, { items: after === cursor ? [] : userAlerts, cursor });
  }
  const alertSeen = path.match(/^\/api\/user-alerts\/([^/]+)\/seen$/);
  if (req.method === 'POST' && alertSeen) {
    const alert = userAlerts.find((item) => item.id === alertSeen[1]);
    if (!alert) return send(res, 404, { detail: `unknown alert ${alertSeen[1]}` });
    alert.seen_ts ??= new Date().toISOString();
    alertsVersion += 1;
    return send(res, 200, {});
  }
  const continueSettings = path.match(/^\/api\/sessions\/([^/]+)\/continue-settings$/);
  if (req.method === 'POST' && continueSettings) {
    const name = decodeURIComponent(continueSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      auto_continue: boolean | null;
      continue_week_left_pct: number | null;
    };
    session.auto_continue = body.auto_continue;
    session.continue_week_left_pct = body.continue_week_left_pct;
    return send(res, 200, body);
  }
  const spawnSettings = path.match(/^\/api\/sessions\/([^/]+)\/native-spawn-settings$/);
  if (req.method === 'POST' && spawnSettings) {
    const name = decodeURIComponent(spawnSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (!(session.capabilities as Record<string, boolean>)?.native_spawn) {
      return send(res, 409, {
        detail: `${name}: Native subagent spawning needs a supported runner session`,
      });
    }
    const { native_spawn } = JSON.parse(await readBody(req));
    if (native_spawn !== null && !['allow', 'ask', 'off'].includes(native_spawn)) {
      return send(res, 422, { detail: 'Invalid native_spawn' });
    }
    session.native_spawn = native_spawn;
    return send(res, 200, { native_spawn });
  }
  const nativeCompactSettings = path.match(
    /^\/api\/sessions\/([^/]+)\/native-auto-compact-settings$/,
  );
  if (req.method === 'POST' && nativeCompactSettings) {
    const name = decodeURIComponent(nativeCompactSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const driver = String(session.driver);
    const options = nativeAgentSettings.drivers[driver]?.auto_compact_options;
    if (
      session.kind === 'screen' ||
      !options ||
      !(session.capabilities as Record<string, boolean>)?.native_auto_compact
    ) {
      return send(res, 409, {
        detail: 'Built-in auto-compaction needs a supported runner session',
      });
    }
    const body = JSON.parse(await readBody(req)) as Record<string, unknown>;
    if (typeof body.driver !== 'string') return send(res, 422, { detail: 'Expected a driver' });
    if (session.driver !== body.driver)
      return send(res, 409, { detail: "This session's agent changed" });
    const { native_auto_compact } = body;
    if (native_auto_compact !== null && !isNativeCompactPolicy(native_auto_compact, options)) {
      return send(res, 422, { detail: 'Invalid auto-compaction policy' });
    }
    const overrides = nativeCompactOverrides.get(session) ?? new Map();
    overrides.set(driver, native_auto_compact);
    nativeCompactOverrides.set(session, overrides);
    session.native_auto_compact = native_auto_compact;
    return send(res, 200, { native_auto_compact });
  }
  const delegateSettings = path.match(/^\/api\/sessions\/([^/]+)\/delegate-settings$/);
  if (req.method === 'POST' && delegateSettings) {
    const name = decodeURIComponent(delegateSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      delegate_agy: boolean | null;
    };
    session.delegate_agy = body.delegate_agy;
    return send(res, 200, body);
  }
  const codebaseMemorySettings = path.match(/^\/api\/sessions\/([^/]+)\/codebase-memory-settings$/);
  if (req.method === 'POST' && codebaseMemorySettings) {
    const name = decodeURIComponent(codebaseMemorySettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      codebase_memory?: boolean | null;
    };
    if (
      !('codebase_memory' in body) ||
      (body.codebase_memory !== null && typeof body.codebase_memory !== 'boolean')
    ) {
      return send(res, 422, { detail: 'Invalid codebase_memory' });
    }
    session.codebase_memory = body.codebase_memory;
    return send(res, 200, { codebase_memory: body.codebase_memory });
  }
  const guardrailSettings = path.match(/^\/api\/sessions\/([^/]+)\/guardrail-settings$/);
  if (req.method === 'POST' && guardrailSettings) {
    const name = decodeURIComponent(guardrailSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      guardrails: 'off' | 'observe' | 'ask' | null;
    };
    session.guardrails = body.guardrails;
    return send(res, 200, body);
  }
  const sessionRole = path.match(/^\/api\/sessions\/([^/]+)\/role$/);
  if (req.method === 'POST' && sessionRole) {
    const name = decodeURIComponent(sessionRole[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Role change needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as { role: 'worker' | 'manager' };
    session.role = body.role;
    return send(res, 200, body);
  }
  const rtkSettings = path.match(/^\/api\/sessions\/([^/]+)\/rtk-settings$/);
  if (req.method === 'POST' && rtkSettings) {
    const name = decodeURIComponent(rtkSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: RTK command filter needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as {
      rtk_filter: boolean | null;
    };
    session.rtk_filter = body.rtk_filter;
    return send(res, 200, { rtk_filter: body.rtk_filter });
  }
  const questionRedirectSettings = path.match(
    /^\/api\/sessions\/([^/]+)\/question-redirect-settings$/,
  );
  if (req.method === 'POST' && questionRedirectSettings) {
    const name = decodeURIComponent(questionRedirectSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Question redirect needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as {
      redirect_questions_to_manager: boolean | null;
    };
    session.redirect_questions_to_manager = body.redirect_questions_to_manager;
    return send(res, 200, {
      redirect_questions_to_manager: body.redirect_questions_to_manager,
    });
  }
  const approvalRedirectSettings = path.match(
    /^\/api\/sessions\/([^/]+)\/approval-redirect-settings$/,
  );
  if (req.method === 'POST' && approvalRedirectSettings) {
    const name = decodeURIComponent(approvalRedirectSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Approval redirect needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as {
      redirect_approvals_to_manager?: boolean | null;
    };
    if (
      !('redirect_approvals_to_manager' in body) ||
      (body.redirect_approvals_to_manager !== null &&
        typeof body.redirect_approvals_to_manager !== 'boolean')
    ) {
      return send(res, 422, { detail: 'Invalid redirect_approvals_to_manager' });
    }
    session.redirect_approvals_to_manager = body.redirect_approvals_to_manager;
    return send(res, 200, {
      redirect_approvals_to_manager: body.redirect_approvals_to_manager,
    });
  }
  const hibernateSettings = path.match(/^\/api\/sessions\/([^/]+)\/hibernate-settings$/);
  if (req.method === 'POST' && hibernateSettings) {
    const name = decodeURIComponent(hibernateSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Automatic hibernate needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as {
      auto_hibernate: boolean | null;
      auto_hibernate_minutes: number | null;
    };
    session.auto_hibernate = body.auto_hibernate;
    session.auto_hibernate_minutes = body.auto_hibernate_minutes;
    return send(res, 200, body);
  }
  const coldCacheSettings = path.match(/^\/api\/sessions\/([^/]+)\/cold-cache-settings$/);
  if (req.method === 'POST' && coldCacheSettings) {
    const name = decodeURIComponent(coldCacheSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Cold-Cache Guard needs a runner session` });
    }
    const body = JSON.parse(await readBody(req)) as Record<string, unknown>;
    if (
      !('cold_cache_guard' in body) ||
      (body.cold_cache_guard !== null && typeof body.cold_cache_guard !== 'boolean')
    ) {
      return send(res, 422, { detail: 'Invalid cold_cache_guard' });
    }
    session.cold_cache_guard = body.cold_cache_guard;
    const status = session.cold_cache_status as ColdCacheStatus | null | undefined;
    if (status) {
      const enabled =
        body.cold_cache_guard === null ? settings.cold_cache_guard : body.cold_cache_guard;
      status.enabled = enabled;
      if (!enabled) {
        status.holding = false;
        status.reason = 'disabled';
        status.held_count = 0;
        status.held_wakeups = [];
      } else if (
        status.idle_seconds != null &&
        status.idle_seconds >= status.idle_threshold_seconds &&
        status.context_used != null &&
        status.context_used >= status.min_tokens
      ) {
        status.holding = true;
        status.reason = 'cold_high_context';
      }
    }
    return send(res, 200, { cold_cache_guard: body.cold_cache_guard });
  }
  const flushWakeupsMatch = path.match(/^\/api\/sessions\/([^/]+)\/flush-wakeups$/);
  if (req.method === 'POST' && flushWakeupsMatch) {
    const name = decodeURIComponent(flushWakeupsMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.kind === 'screen') {
      return send(res, 409, { detail: `${name}: Cold-Cache Guard needs a runner session` });
    }
    const status = session.cold_cache_status as ColdCacheStatus | null | undefined;
    const items = status?.held_wakeups ?? [];
    if (items.length > 0 && !session.running) {
      return send(res, 409, { detail: `${name} is not running` });
    }
    const alerts = items.filter((item) => item.category === 'alert').length;
    const peers = items.filter((item) => item.category === 'peer').length;
    if (status) {
      status.held_wakeups = [];
      status.held_count = 0;
    }
    return send(res, 200, { ok: true, flushed: alerts + peers, alerts, peers });
  }
  const messageAlertSettings = path.match(/^\/api\/sessions\/([^/]+)\/message-alert-settings$/);
  if (req.method === 'POST' && messageAlertSettings) {
    const name = decodeURIComponent(messageAlertSettings[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      new_message_alert: boolean | null;
      new_message_alert_minutes: number | null;
    };
    const prevOn =
      session.new_message_alert === null || session.new_message_alert === undefined
        ? settings.new_message_alert
        : Boolean(session.new_message_alert);
    const nextOn =
      body.new_message_alert === null ? settings.new_message_alert : body.new_message_alert;
    session.new_message_alert = body.new_message_alert;
    session.new_message_alert_minutes = body.new_message_alert_minutes;
    if (!prevOn && nextOn) session.new_message_alert_since = new Date().toISOString();
    else if (prevOn && !nextOn) session.new_message_alert_since = null;
    return send(res, 200, body);
  }
  const sessionSeen = path.match(/^\/api\/sessions\/([^/]+)\/seen$/);
  if (req.method === 'POST' && sessionSeen) {
    const name = decodeURIComponent(sessionSeen[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse((await readBody(req)) || '{}') as { ts?: string | null };
    const targetTs = body.ts ?? new Date().toISOString();
    const currentSeen = session.chat_seen_ts as string | null;
    let resolved = 0;
    const nowIso = new Date().toISOString();
    for (const alert of userAlerts) {
      if (alert.kind === 'new_message' && alert.session === name && alert.resolved_ts === null) {
        alert.resolved_ts = nowIso;
        alert.seen_ts ??= nowIso;
        resolved += 1;
      }
    }
    if (resolved > 0) alertsVersion += 1;
    const advances = !currentSeen || Date.parse(targetTs) > Date.parse(currentSeen);
    const effectiveOn =
      session.new_message_alert === null || session.new_message_alert === undefined
        ? settings.new_message_alert
        : Boolean(session.new_message_alert);
    let changed = resolved > 0;
    if (advances && (resolved > 0 || effectiveOn)) {
      session.chat_seen_ts = targetTs;
      changed = true;
    }
    return send(res, 200, {
      chat_seen_ts: (session.chat_seen_ts as string | null) ?? null,
      changed,
      resolved,
    });
  }
  const dismissHandoff = path.match(/^\/api\/sessions\/([^/]+)\/handoff-warning\/dismiss$/);
  if (req.method === 'POST' && dismissHandoff) {
    const name = decodeURIComponent(dismissHandoff[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (session.compact !== 'missing' || session.compact_dismissed)
      return send(res, 409, { detail: `${name} has no handoff warning to dismiss` });
    session.compact_dismissed = true;
    return send(res, 200, { ok: true });
  }
  if (req.method === 'POST' && path === '/api/mock/background') {
    backgroundAnswer = (JSON.parse(await readBody(req)) as { answer: typeof backgroundAnswer })
      .answer;
    return send(res, 200, { ok: true });
  }
  if (path === '/api/ui-state') {
    if (req.method === 'GET') return send(res, 200, { state: uiState, revs: uiStateRevs });
    if (req.method === 'PUT') {
      const body = JSON.parse((await readBody(req)) || '{}') as {
        state?: Record<string, unknown>;
        base_revs?: Record<string, number>;
        seed?: boolean;
      };
      if (body.seed && Object.keys(uiState).length > 0) {
        return send(res, 200, { state: uiState, revs: uiStateRevs });
      }
      if (body.state && typeof body.state === 'object' && !Array.isArray(body.state)) {
        if (body.base_revs) {
          const conflicts = Object.keys(body.state).filter(
            (key) => (body.base_revs?.[key] ?? 0) !== (uiStateRevs[key] ?? 0),
          );
          if (conflicts.length > 0) {
            return send(res, 409, {
              detail: `stale ui_state revision for ${conflicts.join(', ')}`,
              state: uiState,
              revs: uiStateRevs,
              conflicts,
            });
          }
        }
        for (const [key, value] of Object.entries(body.state)) {
          if (JSON.stringify(uiState[key]) !== JSON.stringify(value)) {
            uiState[key] = value;
            uiStateRevs[key] = (uiStateRevs[key] ?? 0) + 1;
          }
        }
      }
      return send(res, 200, { state: uiState, revs: uiStateRevs });
    }
  }
  if (path === '/api/tools' && req.method === 'GET') {
    return send(res, 200, { tools: mockTools, startup_warnings: [] });
  }
  if (path === '/api/native-agent-settings' && req.method === 'GET') {
    return send(res, 200, nativeAgentSettings);
  }
  const nativeSettings = path.match(
    /^\/api\/native-agent-settings\/([^/]+)\/(auto-compact|retention)$/,
  );
  if (req.method === 'POST' && nativeSettings) {
    const driver = decodeURIComponent(nativeSettings[1]);
    if (!Object.hasOwn(nativeAgentSettings.drivers, driver)) {
      return send(res, 404, { detail: `unknown driver ${driver}` });
    }
    const data = nativeAgentSettings.drivers[driver];
    const body: unknown = JSON.parse(await readBody(req));
    if (nativeSettings[2] === 'auto-compact') {
      if (!data.auto_compact_options)
        return send(res, 409, { detail: 'Unsupported auto-compaction control' });
      if (!isNativeCompactPolicy(body, data.auto_compact_options)) {
        return send(res, 422, { detail: 'Invalid auto-compaction policy' });
      }
      data.auto_compact = body;
      return send(res, 200, { auto_compact: data.auto_compact });
    }
    if (data.retention.mode !== 'days') return send(res, 409, { detail: 'Manual cleanup only' });
    if (
      typeof body !== 'object' ||
      body === null ||
      !('days' in body) ||
      typeof body.days !== 'number' ||
      !Number.isSafeInteger(body.days) ||
      body.days < 1
    ) {
      return send(res, 422, { detail: 'Retention needs a positive whole number of days' });
    }
    data.retention = { mode: 'days', days: body.days, configured: true, error: null };
    return send(res, 200, data.retention);
  }
  if (path === '/api/settings') {
    if (req.method === 'GET') return send(res, 200, settings);
    if (req.method === 'POST') {
      const body = JSON.parse(await readBody(req)) as Record<string, unknown>;
      if (
        'delegate_codebase_memory' in body &&
        typeof body.delegate_codebase_memory !== 'boolean'
      ) {
        return send(res, 422, { detail: 'Invalid delegate_codebase_memory' });
      }
      if ('delegate_models' in body) {
        const models = body.delegate_models;
        if (!models || typeof models !== 'object' || Array.isArray(models)) {
          return send(res, 422, { detail: 'Invalid delegate_models' });
        }
        const trimmed: Record<string, string> = {};
        for (const [driver, value] of Object.entries(models)) {
          if (
            !['claude', 'antigravity', 'codex'].includes(driver) ||
            typeof value !== 'string' ||
            !value.trim()
          ) {
            return send(res, 422, { detail: 'Invalid delegate_models' });
          }
          trimmed[driver] = value.trim();
        }
        settings.delegate_models = trimmed;
      }
      if (typeof body.delegate_codebase_memory === 'boolean')
        settings.delegate_codebase_memory = body.delegate_codebase_memory;
      if ('native_spawn' in body) {
        const mode = body.native_spawn;
        if (mode !== 'allow' && mode !== 'ask' && mode !== 'off') {
          return send(res, 422, { detail: 'Invalid native_spawn' });
        }
        settings.native_spawn = mode;
      }
      if (typeof body.auto_continue === 'boolean') settings.auto_continue = body.auto_continue;
      if (typeof body.continue_week_left_pct === 'number')
        settings.continue_week_left_pct = body.continue_week_left_pct;
      if (typeof body.auto_reload === 'boolean') settings.auto_reload = body.auto_reload;
      if (typeof body.auto_hibernate === 'boolean') settings.auto_hibernate = body.auto_hibernate;
      if (typeof body.auto_hibernate_minutes === 'number') {
        settings.auto_hibernate_minutes = body.auto_hibernate_minutes;
      }
      if ('cold_cache_guard' in body) {
        if (typeof body.cold_cache_guard !== 'boolean') {
          return send(res, 422, { detail: 'Invalid cold_cache_guard' });
        }
        settings.cold_cache_guard = body.cold_cache_guard;
      }
      if ('cold_cache_min_tokens' in body) {
        if (
          typeof body.cold_cache_min_tokens !== 'number' ||
          !Number.isSafeInteger(body.cold_cache_min_tokens) ||
          body.cold_cache_min_tokens < 0
        ) {
          return send(res, 422, { detail: 'Invalid cold_cache_min_tokens' });
        }
        settings.cold_cache_min_tokens = body.cold_cache_min_tokens;
      }
      if ('cold_cache_idle_seconds' in body) {
        if (
          typeof body.cold_cache_idle_seconds !== 'number' ||
          !Number.isInteger(body.cold_cache_idle_seconds) ||
          body.cold_cache_idle_seconds < 1 ||
          body.cold_cache_idle_seconds > 86_400
        ) {
          return send(res, 422, { detail: 'Invalid cold_cache_idle_seconds' });
        }
        settings.cold_cache_idle_seconds = body.cold_cache_idle_seconds;
      }
      if (typeof body.delegate_agy === 'boolean') settings.delegate_agy = body.delegate_agy;
      if ('codebase_memory' in body) {
        if (typeof body.codebase_memory !== 'boolean') {
          return send(res, 422, { detail: 'Invalid codebase_memory' });
        }
        settings.codebase_memory = body.codebase_memory;
      }
      if (body.guardrails === 'off' || body.guardrails === 'observe' || body.guardrails === 'ask') {
        settings.guardrails = body.guardrails;
      }
      if ('rtk_filter' in body) {
        if (typeof body.rtk_filter !== 'boolean') {
          return send(res, 422, { detail: 'Invalid rtk_filter' });
        }
        settings.rtk_filter = body.rtk_filter;
      }
      if ('redirect_questions_to_manager' in body) {
        if (typeof body.redirect_questions_to_manager !== 'boolean') {
          return send(res, 422, { detail: 'Invalid redirect_questions_to_manager' });
        }
        settings.redirect_questions_to_manager = body.redirect_questions_to_manager;
      }
      if ('redirect_approvals_to_manager' in body) {
        if (typeof body.redirect_approvals_to_manager !== 'boolean') {
          return send(res, 422, { detail: 'Invalid redirect_approvals_to_manager' });
        }
        settings.redirect_approvals_to_manager = body.redirect_approvals_to_manager;
      }
      if (typeof body.new_message_alert === 'boolean') {
        const prev = settings.new_message_alert;
        settings.new_message_alert = body.new_message_alert;
        if (prev !== body.new_message_alert) {
          const nowIso = new Date().toISOString();
          for (const session of Object.values(board.sessions)) {
            if (session.new_message_alert === null || session.new_message_alert === undefined) {
              session.new_message_alert_since = body.new_message_alert ? nowIso : null;
            }
          }
        }
      }
      if (typeof body.new_message_alert_minutes === 'number') {
        const mins = body.new_message_alert_minutes;
        if (!Number.isInteger(mins) || mins < 0 || mins > 1440) {
          return send(res, 422, { detail: 'new_message_alert_minutes must be 0..1440' });
        }
        settings.new_message_alert_minutes = mins;
      }
      if (
        body.resource_mode === 'off' ||
        body.resource_mode === 'alert' ||
        body.resource_mode === 'auto_stop'
      ) {
        settings.resource_mode = body.resource_mode;
        settings.resource_auto_stop = body.resource_mode === 'auto_stop';
      } else if (typeof body.resource_auto_stop === 'boolean') {
        settings.resource_auto_stop = body.resource_auto_stop;
        if (body.resource_auto_stop) settings.resource_mode = 'auto_stop';
        else if (settings.resource_mode === 'auto_stop') settings.resource_mode = 'alert';
      }
      if ('resource_oom_kill' in body) {
        if (typeof body.resource_oom_kill !== 'boolean') {
          return send(res, 422, { detail: 'Invalid resource_oom_kill' });
        }
        settings.resource_oom_kill = body.resource_oom_kill;
      }
      for (const key of [
        'resource_warn_mem_pct',
        'resource_warn_swap_gib',
        'resource_warn_load',
        'resource_warn_rss_pct',
        'resource_warn_cpu_pct',
        'resource_critical_mem_pct',
        'resource_critical_swap_gib',
        'resource_critical_load',
      ] as const) {
        if (key in body) {
          const value = body[key];
          if (typeof value === 'number' || value === null) settings[key] = value;
        }
      }
      for (const key of [
        'manager_start_session',
        'manager_edit_peers',
        'manager_control_sessions',
        'manager_forget_sessions',
      ] as const) {
        if (key in body) {
          const value = body[key];
          if (value !== 'off' && value !== 'ask' && value !== 'on') {
            return send(res, 422, { detail: `${key} must be off, ask, or on` });
          }
          settings[key] = value;
        }
      }
      if (!('auto_background_minutes' in body)) return send(res, 200, settings);
      const minutes = body.auto_background_minutes;
      if (typeof minutes !== 'number' || ![0, 1, 2, 3, 5, 10].includes(minutes)) {
        return send(res, 422, {
          detail: 'auto_background_minutes must be one of 0, 1, 2, 3, 5, 10',
        });
      }
      settings.auto_background_minutes = minutes;
      return send(res, 200, settings);
    }
  }
  if (req.method === 'POST' && path === '/api/mock/toasts') {
    makeToasts();
    return send(res, 200, { ok: true });
  }
  if (req.method === 'POST' && path === '/api/mock/shake') {
    const body = JSON.parse((await readBody(req)) || '{}') as {
      action?: string;
      text?: string;
      count?: number;
      mode?: number;
    };
    const w1 = board.sessions.w1;
    const ts = new Date().toISOString();
    if (body.action === 'delta') {
      liveSend({
        type: 'delta',
        block: 'text',
        index: 1,
        text: body.text ?? ' chunk of streamed reply with **bold** and `code` tokens.\n',
      });
    } else if (body.action === 'block_end') {
      liveSend({ type: 'block_end' });
    } else if (body.action === 'tool') {
      const id = `toolu_shake_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
      chat.push({
        kind: 'tool',
        ts,
        tool: 'Bash',
        input: JSON.stringify({
          command: 'npm run typecheck && npm run test',
          description: 'Verify',
        }),
        result: `Checked 48 files cleanly.\nLine A\nLine B\nLine C`,
        result_ts: ts,
        error: false,
        id,
      });
      w1.activity = {
        kind: 'tool',
        phase: 'tool',
        tool_use_id: id,
        tool: 'Bash',
        input: JSON.stringify({ command: 'npm run typecheck -- --watch' }),
        since: ts,
      };
    } else if (body.action === 'turn') {
      liveSend({ type: 'block_end' });
      const last = chat[chat.length - 1] as Record<string, unknown> | undefined;
      if (last?.kind === 'turn' && last.open) {
        last.calls = Number(last.calls ?? 1) + 1;
        last.cost_usd = Number((Number(last.cost_usd ?? 0.05) + 0.03).toFixed(2));
        last.tokens = Number(last.tokens ?? 5000) + 1200;
      } else {
        chat.push(
          {
            kind: 'assistant',
            ts,
            text:
              body.text ??
              'Updated the scroll frame, verified on mobile viewport, and captured measurements.\n\n```ts\nconst stable = true;\n```',
          },
          {
            kind: 'turn',
            ts,
            calls: 3,
            cost_usd: 0.14,
            context: 420_000,
            tokens: 18_000,
            context_added: 6_200,
            open: true,
            subagents: 1,
            subagents_cost_usd: 0.08,
          },
        );
      }
    } else if (body.action === 'working') {
      const mode = body.mode ?? 1;
      if (mode === 0) {
        w1.status = 'idle';
        w1.activity = { kind: 'idle', phase: 'idle', tool: null, input: null, since: ts };
        w1.runs = [];
      } else if (mode === 1) {
        w1.status = 'busy';
        w1.activity = { kind: 'text', phase: 'model', tool: null, input: null, since: ts };
        w1.runs = [];
      } else {
        w1.status = 'busy';
        w1.activity = {
          kind: 'tool',
          phase: 'tool',
          tool_use_id: 'toolu_w1_shake',
          tool: 'Bash',
          input: JSON.stringify({ command: 'uv run pytest tests/test_phone_toasts.py' }),
          since: ts,
        };
        w1.runs = [
          {
            ...implementerRun,
            session: 'w1',
            name: 'e2e-check',
            state: 'running',
            last_line_ts: ts,
          },
          { ...backfillRun, session: 'w1', name: 'build-watch', state: 'stalled' },
        ];
      }
      doing.activity = w1.activity as typeof doing.activity;
    } else if (body.action === 'seed_long') {
      const n = Math.min(80, Math.max(5, body.count ?? 30));
      for (let i = 0; i < n; i++) {
        chat.push(
          {
            kind: 'user',
            ts,
            text: `Long prompt ${i}: inspect layout transitions and scrolling behavior.`,
          },
          {
            kind: 'tool',
            ts,
            tool: 'Read',
            input: JSON.stringify({ file_path: `frontend/src/file_${i}.tsx` }),
            result: Array.from({ length: 12 }, (_, k) => `${k + 1}\tline ${k} of ${i}`).join('\n'),
            result_ts: ts,
            error: false,
            id: `toolu_seed_${Date.now()}_${i}`,
          },
          {
            kind: 'assistant',
            ts,
            text: `Reply ${i}: checked **scroll container**.\n\n- bullet one\n- bullet two\n- bullet three\n\n\`\`\`css\n.flotilla-chat-scroll { overflow-y: auto; }\n\`\`\``,
          },
        );
      }
    }
    return send(res, 200, { ok: true, chatLen: chat.length });
  }
  if (path === '/api/telegram' && req.method === 'GET') {
    const { blocked: _blocked, ...shown } = telegram;
    return send(res, 200, shown);
  }
  if (path.startsWith('/api/telegram') && req.method === 'POST') {
    const body = JSON.parse((await readBody(req)) || '{}') as Record<string, unknown>;
    const step = path.slice('/api/telegram'.length);
    if (step === '') {
      if (body.kinds) Object.assign(telegram.kinds, body.kinds);
      if ('muted_until' in body) telegram.muted_until = body.muted_until as string | null;
    } else if (step === '/approve' || step === '/reject') {
      if (!Number.isInteger(body.chat_id) || typeof body.request_id !== 'string') {
        return send(res, 422, { detail: 'chat_id and request_id are required' });
      }
      const request = telegram.pending.find(
        (item) => item.chat_id === body.chat_id && item.request_id === body.request_id,
      );
      if (!request)
        return send(res, 404, { detail: `no pending request from chat ${body.chat_id}` });
      telegram.pending = [];
      if (step === '/approve') {
        const { chat_id, user_id, username, name } = request;
        telegram.linked = { chat_id, user_id, username, name };
      }
    } else if (step === '/unlink') telegram.linked = null;
    else if (step === '/block') telegram.blocked.push(Number(body.user_id));
    else return send(res, 404, { detail: 'Not Found' });
    const { blocked: _blocked, ...shown } = telegram;
    return send(res, 200, shown);
  }
  const seenMatch = path.match(/^\/api\/messages\/([^/]+)\/seen$/);
  if (req.method === 'POST' && seenMatch) {
    const message = flotillaMessages.find((m) => m.id === decodeURIComponent(seenMatch[1]));
    if (!message) return send(res, 404, { detail: `unknown message ${seenMatch[1]}` });
    message.user_seen = true;
    messagesVersion += 1;
    const refuser = board.sessions[String(message.from)];
    const unseen = flotillaMessages.some(
      (m) => m.kind === 'refuse' && m.from === message.from && !m.user_seen,
    );
    if (refuser && !unseen) {
      refuser.attention = (refuser.attention as string[]).filter((r) => r !== 'refused');
    }
    return send(res, 200, {});
  }
  const closeMsgMatch = path.match(/^\/api\/messages\/([^/]+)\/close$/);
  if (req.method === 'POST' && closeMsgMatch) {
    const id = decodeURIComponent(closeMsgMatch[1]);
    const message = flotillaMessages.find((m) => m.id === id);
    if (!message) return send(res, 404, { detail: `unknown message ${id}` });
    if (message.state === 'answered' || message.state === 'closed') {
      return send(res, 409, { detail: `${id} is ${String(message.state)}` });
    }
    const now = new Date().toISOString();
    message.state = 'closed';
    message.stuck_reason = null;
    message.closed_ts = now;
    messagesVersion += 1;
    return send(res, 200, { id, state: 'closed', closed_ts: now });
  }
  const deliverMsgMatch = path.match(/^\/api\/messages\/([^/]+)\/deliver$/);
  if (req.method === 'POST' && deliverMsgMatch) {
    const id = decodeURIComponent(deliverMsgMatch[1]);
    const message = flotillaMessages.find((m) => m.id === id);
    if (!message) return send(res, 404, { detail: `unknown message ${id}` });
    if (message.state === 'answered' || message.state === 'closed') {
      return send(res, 409, { detail: `${id} is ${String(message.state)}` });
    }
    const to = String(message.to);
    const receiver = board.sessions[to];
    if (!receiver) return send(res, 409, { detail: `unknown session ${to}` });
    if (!receiver.running) return send(res, 409, { detail: `${to} is not running` });
    const now = new Date().toISOString();
    message.redelivered_ts = now;
    messagesVersion += 1;
    return send(res, 200, { id, delivery: 'peer' });
  }
  if (req.method === 'POST' && path === '/api/reload-sessions') {
    const { names } = JSON.parse(await readBody(req)) as { names: string[] };
    return send(
      res,
      200,
      [...new Set(names)].map((name) => ({
        name,
        ok: true,
        message: `reloaded ${name}: the new harness loads with its next prompt`,
      })),
    );
  }
  const reloadMatch = path.match(/^\/api\/sessions\/([^/]+)\/reload$/);
  if (req.method === 'POST' && reloadMatch) {
    const session = board.sessions[decodeURIComponent(reloadMatch[1])];
    if (!session) return send(res, 404, { detail: `unknown session ${reloadMatch[1]}` });
    return send(res, 200, { message: `restarted ${reloadMatch[1]}` });
  }
  const packetMatch = path.match(/^\/api\/sessions\/([^/]+)\/handoff-packet$/);
  if (req.method === 'GET' && packetMatch) {
    const name = decodeURIComponent(packetMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const memberWorkspaces = workspaces
      .filter((item) => item.sessions.includes(name))
      .map((item) => ({
        id: item.id,
        name: item.name,
        facts: item.facts,
        starred_files: item.starred_files,
      }));
    const packet = {
      session: {
        name,
        driver: String(session.driver ?? session.agent ?? 'claude'),
        model: (session.model as string | null) ?? null,
        dir: String(session.dir ?? ''),
        summary: String(session.summary ?? ''),
      },
      git: {
        repo_root: String(session.dir ?? ''),
        branch: String(session.branch ?? 'main'),
        head: 'abc1234 Mock HEAD',
        is_worktree: Boolean(session.repo),
        status: [],
        status_truncated: 0,
        diff_stat: '',
      },
      cards: [],
      tasks: [],
      notes: ((session.notes as MockNote[] | undefined) ?? [])
        .filter((item) => !item.done)
        .map((item) => ({ id: item.id, text: item.text })),
      starred_files: [],
      workspaces: memberWorkspaces,
      recent_handoff: null,
      formatted: `## Session\n- Session: \`${name}\`\n- Driver: \`${String(session.driver ?? 'claude')}\`\n\n## Git\n- Branch: \`${String(session.branch ?? 'main')}\`\n- Working tree: clean`,
    };
    return send(res, 200, packet);
  }
  const switchMatch = path.match(/^\/api\/sessions\/([^/]+)\/switch-agent$/);
  if (req.method === 'POST' && switchMatch) {
    const name = decodeURIComponent(switchMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      driver: AnyDriver;
      from_driver?: AnyDriver;
      model?: string;
      effort?: string;
      prompt?: string;
      interrupt?: boolean;
      include_state_packet?: boolean;
    };
    if (!Object.hasOwn(driverNames, body.driver))
      return send(res, 422, { detail: 'unknown driver' });
    if (!session.running || session.kind === 'screen' || session.reloading)
      return send(res, 409, { detail: `${name} is unavailable for switching` });
    if (body.from_driver && session.driver !== body.from_driver)
      return send(res, 409, { detail: "this session's agent changed; reload the page" });
    if (session.driver === body.driver)
      return send(res, 409, { detail: `${name} already uses ${body.driver}` });
    if (session.status === 'busy' && !body.interrupt)
      return send(res, 409, { detail: `${name} is busy; confirm to interrupt its turn` });
    const driver = body.driver;
    if (body.model && !board.driver_capabilities[driver]?.set_model)
      return send(res, 409, { detail: `${driver} does not support model selection` });
    if (body.effort && !board.driver_capabilities[driver]?.set_effort)
      return send(res, 409, { detail: `${driver} does not support effort` });
    const model = body.model ?? board.driver_models[driver]?.default ?? null;
    const ts = new Date().toISOString();
    const from_driver = String(session.driver);
    const from = driverNames[from_driver as AnyDriver] ?? from_driver;
    const capabilities = { ...board.driver_capabilities[driver] };
    Object.assign(session, {
      driver,
      model,
      effort: body.effort ?? null,
      capabilities,
      native_auto_compact: nativeCompactOverrides.get(session)?.get(driver) ?? null,
      session_id: `mock-${crypto.randomUUID()}`,
      status: 'idle',
      activity: { kind: 'idle', phase: 'idle', tool: null, input: null, since: ts },
    });
    const modelLabel = model ? ` (${model})` : '';
    switchedChat.set(name, [
      ...(switchedChat.get(name) ?? []),
      {
        kind: 'notice',
        ts,
        text: `Switched from ${from} to ${driverNames[driver]}${modelLabel}`,
        from_driver,
        driver,
      },
      {
        kind: 'user',
        ts,
        text: ['Handoff from the previous conversation.', body.prompt].filter(Boolean).join('\n\n'),
      },
    ]);
    return send(res, 200, { ok: true, message: `switched ${name} to ${driver}`, snapshot: null });
  }
  const interruptMatch = path.match(/^\/api\/sessions\/([^/]+)\/interrupt$/);
  if (req.method === 'POST' && interruptMatch) {
    const name = decodeURIComponent(interruptMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    if (!(session.capabilities as Record<string, boolean>)?.interrupt) {
      return send(res, 409, { detail: `${name} cannot be interrupted` });
    }
    if (!session.running) return send(res, 409, { detail: `${name} is not running` });
    const now = new Date().toISOString();
    session.status = 'idle';
    session.activity = { kind: 'idle', phase: 'idle', tool: null, input: null, since: now };
    const overlay = starredOverlays[name];
    if (overlay) {
      overlay.status = 'idle';
      overlay.status_since = now;
      const last = overlay.activities[overlay.activities.length - 1];
      if (last && last.duration_s == null) {
        overlay.activities = [
          ...overlay.activities.slice(0, -1),
          {
            ...last,
            duration_s: Math.max(1, Math.round((Date.now() - Date.parse(last.started_ts)) / 1000)),
          },
        ];
      }
      overlay.seq += 1;
    }
    pushFeed({ ts: now, session: name, kind: 'run', text: 'turn interrupted by user' });
    return send(res, 200, { message: `interrupted ${name}` });
  }
  const stopMatch = path.match(/^\/api\/sessions\/([^/]+)\/stop$/);
  if (req.method === 'POST' && stopMatch) {
    const name = decodeURIComponent(stopMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    session.running = false;
    session.status = 'unknown';
    const overlay = starredOverlays[name];
    if (overlay) {
      overlay.status = 'stopped';
      overlay.status_since = new Date().toISOString();
      overlay.seq += 1;
    }
    return send(res, 200, { message: `stopped ${name}` });
  }
  const resumeMatch = path.match(/^\/api\/sessions\/([^/]+)\/resume$/);
  if (req.method === 'POST' && resumeMatch) {
    const name = decodeURIComponent(resumeMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    session.running = true;
    session.status = 'idle';
    const overlay = starredOverlays[name];
    if (overlay) {
      overlay.status = 'idle';
      overlay.status_since = new Date().toISOString();
      overlay.seq += 1;
    }
    return send(res, 200, { message: `resumed ${name}` });
  }
  const usageMatch = path.match(/^\/api\/sessions\/([^/]+)\/usage$/);
  if (req.method === 'GET' && usageMatch) {
    const name = decodeURIComponent(usageMatch[1]);
    if (!(name in board.sessions)) return send(res, 404, { detail: `unknown session ${name}` });
    return send(res, 200, sessionUsage);
  }
  // IM2: an image of a chat item, of the session or (the same images) of a subagent.
  const imageMatch = path.match(
    /^\/api\/sessions\/([^/]+)(?:\/subagents\/[^/]+)?\/chat\/(\d+)\/images\/(\d+)$/,
  );
  if (req.method === 'GET' && imageMatch) {
    const bytes = imageBytes.get(chat[Number(imageMatch[2])])?.[Number(imageMatch[3])];
    if (!bytes) return send(res, 404, { detail: 'no such image' });
    res.statusCode = 200;
    res.setHeader('Content-Type', 'image/png');
    res.setHeader('Cache-Control', 'private, max-age=31536000, immutable');
    return res.end(bytes);
  }
  const chatMatch = path.match(/^\/api\/sessions\/([^/]+)\/chat$/);
  if (req.method === 'GET' && chatMatch) {
    const name = decodeURIComponent(chatMatch[1]);
    const items = [...chat, ...(switchedChat.get(name) ?? [])];
    const session_id = board.sessions[name]?.session_id ?? null;
    const open = items.findIndex((item) => 'result' in item && item.result === null);
    const cursor = String(open === -1 ? items.length : open);
    const limit = Number(url.searchParams.get('limit') ?? 200);
    const q = url.searchParams.get('q');
    if (q) {
      const needle = q.toLowerCase();
      const matches = items
        .map((item, index) => ({ item, index }))
        .filter(({ item }) =>
          ['text', 'input', 'result'].some((field) =>
            String((item as Record<string, unknown>)[field] ?? '')
              .toLowerCase()
              .includes(needle),
          ),
        )
        .reverse()
        .slice(0, 200)
        .map(({ item, index }) => {
          const text = String(
            (item as Record<string, unknown>).text ?? (item as Record<string, unknown>).input,
          );
          const start = Math.max(0, text.toLowerCase().indexOf(needle) - 60);
          return { index, ts: item.ts, kind: item.kind, snippet: text.slice(start, start + 160) };
        });
      return send(res, 200, { matches });
    }
    const page = (from: number) => {
      const start = Math.max(0, Math.min(from, items.length - limit));
      return { items: items.slice(start, start + limit), from: start, cursor, session_id };
    };
    const around = url.searchParams.get('around');
    if (around !== null) return send(res, 200, page(Number(around) - Math.floor(limit / 2)));
    const since = url.searchParams.get('since');
    if (since !== null) {
      const first = items.findIndex((item) => item.ts >= new Date(since).toISOString());
      if (first === -1) return send(res, 200, page(items.length - limit));
      return send(res, 200, {
        items: items.slice(first, first + limit),
        from: first,
        cursor,
        session_id,
      });
    }
    // turn-cost D14b: the subagents of the closed turn still run, so their cost grows.
    const turn = items.findIndex((item) => item.kind === 'turn' && 'subagents' in item);
    const turn_updates = [
      { index: turn, subagents: 2, subagents_cost_usd: 1.1 + ((Date.now() / 1000) % 600) / 1000 },
    ];
    // ask-user-in-chat D11: every linked ask_user call, so an answer reaches a passed call.
    const user_question_updates = items.flatMap((item, index) => {
      const asked = (item as { user_question?: { id: string | null } }).user_question;
      return asked?.id ? [{ index, user_question: { ...asked } }] : [];
    });
    const secret_request_updates = items.flatMap((item, index) => {
      const sr = (item as { secret_request?: { id: string | null } }).secret_request;
      if (!sr?.id) return [];
      const current = secretRequests.find((entry) => entry.id === sr.id) ?? sr;
      return [{ index, secret_request: { ...current } }];
    });
    const after = url.searchParams.get('after');
    if (after === null) {
      return send(res, 200, {
        ...page(items.length - limit),
        turn_updates,
        user_question_updates,
        secret_request_updates,
      });
    }
    return send(res, 200, {
      items: items.slice(Number(after)),
      from: Number(after),
      cursor,
      session_id,
      turn_updates,
      user_question_updates,
      secret_request_updates,
    });
  }
  if (req.method === 'GET' && path === '/api/stats') {
    // D2: usage per day over the last `days` days, and all-time usage by session, tool and model.
    const days = Number(url.searchParams.get('days') ?? 14);
    const driverFilter = url.searchParams.get('driver');
    const today = Math.floor(Date.now() / 86_400_000);
    const mcpTools = [
      ...(driverFilter
        ? []
        : [
            {
              server: 'codebase-memory-mcp',
              tool: 'search_graph',
              source: 'Local activity',
              calls: 19,
            },
          ]),
      { server: 'flotilla', tool: 'peers', source: 'Transcript', calls: 12 },
      { server: 'codebase-memory-mcp', tool: 'search_code', source: 'Transcript', calls: 7 },
    ];
    const mcpRecent = [
      ...(driverFilter
        ? []
        : [
            {
              server: 'codebase-memory-mcp',
              tool: 'search_graph',
              ts: ago(18),
              duration_ms: 77,
              status: 'ok',
              source: 'Local activity',
              session: null,
            },
          ]),
      {
        server: 'flotilla',
        tool: 'peers',
        ts: ago(95),
        duration_ms: 14,
        status: 'ok',
        source: 'Transcript',
        session: 'w1',
      },
      {
        server: 'codebase-memory-mcp',
        tool: 'search_code',
        ts: ago(180),
        duration_ms: 142,
        status: 'error',
        source: 'Transcript',
        session: 'w2',
      },
    ];
    return send(res, 200, {
      days: Array.from({ length: days }, (_, index) => {
        const busy = Math.max(0, Math.sin((today - days + index) / 2.3)) + 0.1;
        return {
          day: new Date((today - days + 1 + index) * 86_400_000).toISOString().slice(0, 10),
          busy_s: Math.round(busy * 9000),
          cost_usd: +(busy * 31).toFixed(2),
          tokens: tokens(Math.round(busy * 90_000), Math.round(busy * 600_000), 0, 0),
          messages: Math.round(busy * 40),
        };
      }),
      sessions: [{ name: 'w1', cost_usd: 3.42, busy_s: 1834, tokens: tokens(1, 2, 3, 4) }],
      tools: [{ tool: 'Bash', calls: 120, seconds: 640 }],
      models: [{ model: 'claude-opus-5-5', tokens: tokens(1, 2, 3, 4), cost_usd: 3.42 }],
      mcp_tools: mcpTools,
      mcp_recent: mcpRecent,
    });
  }
  if (req.method === 'GET' && path === '/api/stats/hourly') {
    const from = Date.parse(url.searchParams.get('from') ?? '');
    const to = Date.parse(url.searchParams.get('to') ?? '');
    const first = Math.floor(from / 3_600_000);
    const count = Math.ceil(to / 3_600_000) - first;
    if (!(count > 0) || count > 24 * 62) {
      return send(res, 409, { detail: 'the range must be 1 to 1488 hours' });
    }
    const scale = url.searchParams.get('session') ? 0.3 : 1;
    const hours = Array.from({ length: count }, (_, index) => {
      const hour = first + index;
      const busy = Math.max(0, Math.sin(hour / 3.8)) * Math.max(0, Math.sin(hour / 29)) * scale;
      return {
        hour: new Date(hour * 3_600_000).toISOString(),
        input: Math.round(busy * 9_000),
        output: Math.round(busy * 60_000),
        cache_read: Math.round(busy * 2_400_000),
        cache_write: Math.round(busy * 180_000),
        cost_usd: busy ? +(busy * 4.2).toFixed(4) : 0,
        prompts: Math.round(busy * 9),
      };
    });
    return send(res, 200, { hours });
  }
  const queueMatch = path.match(/^\/api\/sessions\/([^/]+)\/queue(?:\/([^/]+)\/(cancel))?$/);
  if (queueMatch) {
    const name = decodeURIComponent(queueMatch[1]);
    if (!(name in board.sessions)) return send(res, 404, { detail: `unknown session ${name}` });
    const queue = (queues[name] ??= []);
    if (req.method === 'GET') return send(res, 200, queue.slice(-50));
    const item = queue.find((entry) => entry.id === queueMatch[2]);
    if (!item) return send(res, 404, { detail: `unknown item ${queueMatch[2]}` });
    if (item.state !== 'queued') return send(res, 409, { detail: `${item.id} is ${item.state}` });
    item.state = 'cancelled';
    return send(res, 200, {});
  }
  const uploadMatch = path.match(/^\/api\/sessions\/([^/]+)\/uploads$/);
  if (req.method === 'POST' && uploadMatch) {
    // IM4: a pasted, dropped or picked image, saved to send as an [image: <path>] line.
    const name = decodeURIComponent(uploadMatch[1]);
    if (!(name in board.sessions)) return send(res, 404, { detail: `unknown session ${name}` });
    const body = JSON.parse(await readBody(req)) as {
      name: string;
      media_type: string;
      data: string;
    };
    if (!['image/png', 'image/jpeg', 'image/gif', 'image/webp'].includes(body.media_type)) {
      return send(res, 409, { detail: `${body.media_type} is not an image type flotilla takes` });
    }
    const bytes = Buffer.from(body.data, 'base64');
    if (bytes.length > 20 * 1024 * 1024) return send(res, 409, { detail: 'over 20 MB' });
    const safe = body.name.replace(/[^A-Za-z0-9_.-]/g, '_');
    const stamp = new Date().toISOString().replace(/[-:.]/g, '');
    const saved = `/home/alice/flotilla/state/uploads/${name}/${stamp}-${safe}`;
    uploads.set(saved, bytes);
    return send(res, 200, { path: saved, media_type: body.media_type, bytes: bytes.length });
  }
  const artifactMatch = path.match(/^\/api\/sessions\/([^/]+)\/(artifacts?|context-links)$/);
  if (req.method === 'GET' && artifactMatch) {
    const name = decodeURIComponent(artifactMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: 'Unknown session' });
    res.setHeader('Cache-Control', 'private, no-store');
    if (artifactMatch[2] === 'context-links')
      return send(res, 200, { ahead: 0, behind: 0, specs: [], review: null });
    if (artifactMatch[2] === 'artifacts') {
      const entries = reviewArtifacts.map(({ path, mtime }) => ({ path, mtime }));
      return send(res, 200, {
        specs: entries.filter((entry) => entry.path.startsWith('specs/')),
        decision_log: entries.find((entry) => entry.path === 'decision_log.md') ?? null,
        docs: entries.filter((entry) => entry.path.startsWith('docs/')),
      });
    }
    const paths = url.searchParams.getAll('path');
    const absolute = url.searchParams.getAll('abs');
    if (paths.length + absolute.length !== 1)
      return send(res, 400, { detail: 'Select one artifact path' });
    const root = String(session.dir).replace(/\/$/, '') + '/';
    if (absolute.length && !absolute[0].startsWith(root))
      return send(res, 403, { detail: 'Artifact is outside this session' });
    const relative = paths[0] ?? absolute[0].slice(root.length);
    const artifact = reviewArtifacts.find((entry) => entry.path === relative);
    return artifact
      ? send(res, 200, {
          ...artifact,
          hash: createHash('sha256').update(artifact.content).digest('hex'),
        })
      : send(res, 404, { detail: 'Artifact not found' });
  }
  const draftMatch = path.match(/^\/api\/sessions\/([^/]+)\/draft$/);
  if (req.method === 'PUT' && draftMatch) {
    const name = decodeURIComponent(draftMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const { text, draft_version = '' } = JSON.parse(await readBody(req));
    if (typeof text !== 'string') return send(res, 422, { detail: 'text must be a string' });
    if (Buffer.byteLength(text, 'utf8') > 20 * 1024) {
      return send(res, 409, { detail: 'draft is over 20 KB' });
    }
    session.draft = text;
    session.draft_version = draft_version;
    return send(res, 200, { draft: text });
  }
  const sendMatch = path.match(/^\/api\/sessions\/([^/]+)\/send$/);
  if (req.method === 'POST' && sendMatch) {
    const name = decodeURIComponent(sendMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const { text, preserve_draft, expected_session_id, expected_draft_version } = JSON.parse(
      await readBody(req),
    ) as {
      text: string;
      expected_draft_version?: string;
      preserve_draft?: boolean;
      expected_session_id?: string;
    };
    if (
      (preserve_draft !== undefined && typeof preserve_draft !== 'boolean') ||
      (expected_session_id !== undefined && typeof expected_session_id !== 'string')
    ) {
      return send(res, 422, { detail: 'Invalid review send options' });
    }
    if (expected_session_id !== undefined && expected_session_id !== session.id) {
      return send(res, 409, { detail: 'This session has changed' });
    }
    if (!text.trim()) return send(res, 409, { detail: 'empty text' });
    if (!session.running) return send(res, 409, { detail: `${name} is not running` });
    if (
      !preserve_draft &&
      (expected_draft_version === undefined || expected_draft_version === session.draft_version)
    ) {
      session.draft = '';
      session.draft_version = '';
    }
    const id = `u${++queueSeq}`;
    const entry: MockQueueItem = {
      id,
      text,
      state: 'queued',
      ts: new Date().toISOString(),
      sent_ts: null,
      reason: null,
    };
    (queues[name] ??= []).push(entry);
    const overlay = starredOverlays[name];
    if (overlay) {
      const now = new Date().toISOString();
      if (overlay.status === 'idle' || overlay.status === 'waiting') {
        overlay.status = 'working';
        overlay.status_since = now;
        session.status = 'busy';
        const prev = overlay.activities[overlay.activities.length - 1];
        const done =
          prev && prev.duration_s == null
            ? {
                ...prev,
                duration_s: Math.max(
                  1,
                  Math.round((Date.now() - Date.parse(prev.started_ts)) / 1000),
                ),
              }
            : prev;
        overlay.activities = [
          ...(done ? [...overlay.activities.slice(0, -1), done] : []),
          { id: `${name}-send-${Date.now()}`, text: 'thinking', started_ts: now, duration_s: null },
        ].slice(-3);
      }
      overlay.seq += 1;
    }
    const paths = [...text.matchAll(/^\[image: (.+)\]$/gm)].map((match) => match[1]);
    if (paths.length) {
      // IM4, as a screen session takes it: typed, then Claude reads each image with Read.
      setTimeout(() => {
        entry.state = 'sent';
        entry.sent_ts = new Date().toISOString();
        chat.push({ kind: 'user', ts: entry.sent_ts, text });
      }, 1500);
      setTimeout(() => {
        for (const path of paths) {
          const bytes = uploads.get(path);
          const ts = new Date().toISOString();
          const read = {
            kind: 'tool',
            ts,
            tool: 'Read',
            input: JSON.stringify({ file_path: path }),
            result: 'Read image',
            result_ts: ts,
            error: false,
            id: `toolu_read_${queueSeq}_${path.length}`,
          };
          chat.push(bytes ? withImages(read, [bytes]) : read);
        }
      }, 6000);
    }
    return send(res, 200, { id, state: 'queued' });
  }
  const snapshotsMatch = path.match(/^\/api\/sessions\/([^/]+)\/snapshots$/);
  if (req.method === 'GET' && snapshotsMatch) {
    const snapshot = (
      version: string,
      seconds: number,
      handoff: boolean,
      reason: string | null,
    ) => ({
      version,
      ts: at(seconds),
      session_id: `${version}-0000-4000-8000-000000000000`,
      model: 'claude-sonnet-5',
      effort: 'xhigh',
      context_pct: 81.2,
      cost_usd: 4.21,
      claude_version: '2.1.0',
      flotilla_commit: 'b3c0ffee',
      reason: 'clear',
      restored_from: null,
      files: 3,
      bytes: 1_843_200,
      handoff,
      handoff_reason: reason,
      ...(board.sessions.w2.driver !== 'claude' ? { driver: 'claude' } : {}),
    });
    const rows = [
      snapshot('v3', 900, false, 'the agent reported an error: Prompt is too long'),
      snapshot('v2', 600, true, null),
      snapshot('v1', 300, false, null),
    ];
    return send(res, 200, snapshotsMatch[1] === 'w2' ? rows : []);
  }
  const compactionsMatch = path.match(/^\/api\/sessions\/([^/]+)\/compactions$/);
  if (req.method === 'GET' && compactionsMatch) {
    const rows = chat
      .filter((item) => item.kind === 'compaction')
      .map((item) => {
        const { ts, trigger, pre_tokens, duration_ms } = item as Record<string, unknown>;
        return { ts, trigger, pre_tokens, duration_ms };
      });
    return send(res, 200, compactionsMatch[1] === 'w1' ? rows : []);
  }
  const memoryMatch = path.match(
    /^\/api\/sessions\/([^/]+)\/(memory-index|memory(?:\/([^/]+?)(\/delete)?)?)$/,
  );
  if (memoryMatch) {
    const name = decodeURIComponent(memoryMatch[1]);
    if (!(name in board.sessions)) return send(res, 404, { detail: `unknown session ${name}` });
    const dir = `/home/alice/.claude/projects/-home-alice-flotilla-sessions-${name}/memory`;
    const folder = (memories[name] ??= { index: null, files: [] });
    if (req.method === 'GET' && memoryMatch[2] === 'memory') {
      return send(res, 200, {
        dir,
        index: folder.index,
        files: [...folder.files].sort((x, y) => y.mtime.localeCompare(x.mtime)),
      });
    }
    if (req.method !== 'POST') return send(res, 405, { detail: 'method not allowed' });
    const body = JSON.parse(await readBody(req)) as Record<string, string | undefined>;
    const trash = (memoryTrash[name] ??= []);
    const keep = () => trash.push(structuredClone(folder));
    const now = new Date().toISOString();
    if (memoryMatch[2] === 'memory-index') {
      keep();
      folder.index = body.text ?? '';
      return send(res, 200, { message: 'MEMORY.md saved' });
    }
    const file = memoryMatch[3] && decodeURIComponent(memoryMatch[3]);
    if (file === 'undo') {
      const last = trash.pop();
      if (!last) return send(res, 409, { detail: 'nothing to undo in this memory folder' });
      memories[name] = last;
      return send(res, 200, { message: 'restored the last change' });
    }
    if (!file) {
      const created = body.file ?? '';
      if (!/^[A-Za-z0-9_.-]+\.md$/.test(created) || created === 'MEMORY.md') {
        return send(res, 409, { detail: `bad memory file name ${created}` });
      }
      if (folder.files.some((item) => item.file === created)) {
        return send(res, 409, { detail: `${created} already exists` });
      }
      keep();
      folder.files.push({
        file: created,
        name: body.name ?? null,
        description: body.description ?? null,
        type: body.type ?? null,
        text: body.text ?? '',
        mtime: now,
      });
      const line = `- [${body.name}](${created}) — ${body.description}`;
      folder.index = folder.index ? `${folder.index}\n${line}` : `# Memory\n\n${line}`;
      return send(res, 200, { message: `${created} added` });
    }
    const current = folder.files.find((item) => item.file === file);
    if (!current) return send(res, 404, { detail: `no memory file ${file}` });
    keep();
    if (memoryMatch[4]) {
      folder.files = folder.files.filter((item) => item !== current);
      folder.index = (folder.index ?? '')
        .split('\n')
        .filter((line) => !line.includes(`(${file})`))
        .join('\n');
      return send(res, 200, { message: `${file} deleted` });
    }
    if (body.text === 'refuse') return send(res, 409, { detail: 'mock refusal: text "refuse"' });
    for (const field of ['name', 'description', 'type', 'text'] as const) {
      if (body[field] !== undefined) current[field] = body[field];
    }
    current.mtime = now;
    return send(res, 200, { message: `${file} saved` });
  }
  const doingMatch = path.match(/^\/api\/sessions\/([^/]+)\/doing$/);
  if (req.method === 'GET' && doingMatch) {
    const name = decodeURIComponent(doingMatch[1]);
    if (!(name in board.sessions)) return send(res, 404, { detail: `unknown session ${name}` });
    return send(
      res,
      200,
      name === 'w1'
        ? doing
        : {
            activity: board.sessions[name]?.activity ?? null,
            tasks: [],
            subagents: [],
            background_tasks: (board.sessions[name]?.background_tasks as unknown[]) ?? [],
            movable_tools: (board.sessions[name]?.movable_tools as unknown[]) ?? [],
            jobs: sessionJobs(name),
            auto_reload_status: board.sessions[name]?.auto_reload_status ?? null,
            auto_hibernate_status: board.sessions[name]?.auto_hibernate_status ?? null,
            cache_warmth: board.sessions[name]?.cache_warmth ?? null,
            cold_cache_status: board.sessions[name]?.cold_cache_status ?? null,
            mcp_activity: board.sessions[name]?.mcp_activity ?? null,
          },
    );
  }
  const summaryMatch = path.match(/^\/api\/sessions\/([^/]+)\/summary$/);
  if (req.method === 'POST' && summaryMatch) {
    const name = decodeURIComponent(summaryMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const text = (JSON.parse(await readBody(req)) as { text: string }).text.trim();
    if (text.length > 2000) {
      return send(res, 409, { detail: 'summary must be at most 2000 characters' });
    }
    session.summary = text;
    return send(res, 200, { summary: text });
  }
  const flagsMatch = path.match(/^\/api\/sessions\/([^/]+)\/flags$/);
  if (req.method === 'POST' && flagsMatch) {
    const name = decodeURIComponent(flagsMatch[1]);
    const session = board.sessions[name];
    if (!session) return send(res, 404, { detail: `unknown session ${name}` });
    const flags = [...new Set((JSON.parse(await readBody(req)) as { flags: string[] }).flags)];
    if (!flags.every((flag) => FLAG.test(flag))) {
      return send(res, 409, { detail: 'flag must match [a-z0-9][a-z0-9_-]{0,23}' });
    }
    if (flags.length > 8) return send(res, 409, { detail: 'at most 8 flags' });
    session.flags = flags;
    return send(res, 200, { flags });
  }
  if (req.method === 'GET' && path === '/api/workspaces') return send(res, 200, workspaces);
  const wsFactsGet = path.match(/^\/api\/workspaces\/([^/]+)\/facts$/);
  if (req.method === 'GET' && wsFactsGet) {
    const workspace = workspaces.find((item) => item.id === decodeURIComponent(wsFactsGet[1]));
    if (!workspace) return send(res, 404, { detail: `unknown workspace ${wsFactsGet[1]}` });
    return send(res, 200, {
      workspace: workspace.id,
      facts: workspace.facts,
      starred_files: workspace.starred_files,
    });
  }
  if (req.method === 'POST' && wsFactsGet) {
    const workspace = workspaces.find((item) => item.id === decodeURIComponent(wsFactsGet[1]));
    if (!workspace) return send(res, 404, { detail: `unknown workspace ${wsFactsGet[1]}` });
    const body = JSON.parse(await readBody(req)) as { text?: string; source?: string | null };
    const text = (body.text ?? '').trim();
    if (!text || text.length > 2000) {
      return send(res, 409, { detail: 'text must be 1-2000 characters' });
    }
    const source = body.source?.trim() ? body.source.trim() : null;
    if (source && source.length > 300) {
      return send(res, 409, { detail: 'source must be at most 300 characters' });
    }
    const fact: WorkspaceFact = {
      id: `f${++factSeq}`,
      workspace: workspace.id,
      text,
      source,
      by: 'user',
      by_session: null,
      ts: new Date().toISOString(),
      updated_ts: null,
    };
    workspace.facts.push(fact);
    return send(res, 200, { id: fact.id, fact });
  }
  const factMatch = path.match(/^\/api\/workspace-facts\/([^/]+)(?:\/(delete))?$/);
  if (req.method === 'POST' && factMatch) {
    const factId = decodeURIComponent(factMatch[1]);
    const action = factMatch[2];
    const owner = workspaces.find((item) => item.facts.some((f) => f.id === factId));
    if (!owner) return send(res, 404, { detail: `unknown fact ${factId}` });
    const idx = owner.facts.findIndex((f) => f.id === factId);
    if (action === 'delete') {
      owner.facts.splice(idx, 1);
      return send(res, 200, { id: factId });
    }
    const body = JSON.parse(await readBody(req)) as { text?: string; source?: string | null };
    const fact = owner.facts[idx];
    if (body.text !== undefined) {
      const text = body.text.trim();
      if (!text || text.length > 2000) {
        return send(res, 409, { detail: 'text must be 1-2000 characters' });
      }
      fact.text = text;
    }
    if ('source' in body) {
      const source = body.source?.trim() ? body.source.trim() : null;
      if (source && source.length > 300) {
        return send(res, 409, { detail: 'source must be at most 300 characters' });
      }
      fact.source = source;
    }
    fact.updated_ts = new Date().toISOString();
    return send(res, 200, fact);
  }
  if (req.method === 'POST' && path.startsWith('/api/workspaces')) {
    return workspaceRoute(path, JSON.parse(await readBody(req)), res);
  }
  if (req.method === 'POST' && path.startsWith('/api/notes')) {
    return noteRoute(path, JSON.parse(await readBody(req)), res);
  }
  const renameMatch = path.match(/^\/api\/sessions\/([^/]+)\/rename$/);
  if (req.method === 'POST' && renameMatch) {
    const old = decodeURIComponent(renameMatch[1]);
    const session = board.sessions[old];
    if (!session) return send(res, 404, { detail: `unknown session ${old}` });
    const body = JSON.parse(await readBody(req)) as { name: string };
    if (body.name in board.sessions)
      return send(res, 409, { detail: `the name ${body.name} is taken` });
    delete board.sessions[old];
    board.sessions[body.name] = session;
    for (const entry of Object.values(board.sessions)) {
      if (entry.parent === old) entry.parent = body.name;
    }
    return send(res, 200, { message: `renamed ${old} to ${body.name}` });
  }
  return send(res, 404, { detail: 'Not Found' });
}

function syncWorkspaceIds() {
  for (const [name, session] of Object.entries(board.sessions)) {
    session.workspaces = workspaces
      .filter((item) => item.sessions.includes(name))
      .map((item) => item.id);
  }
}

/** POST /api/workspaces, /api/workspaces/<id> and /api/workspaces/<id>/delete (W1). */
function workspaceRoute(
  path: string,
  body: { name?: string; sessions?: string[] },
  res: ServerResponse,
) {
  const [, id, action] = path.match(/^\/api\/workspaces(?:\/([^/]+))?(?:\/(delete))?$/) ?? [];
  const name = body.name?.trim();
  if (name !== undefined && (name.length < 1 || name.length > 64)) {
    return send(res, 409, { detail: 'name must be 1-64 characters' });
  }
  if (name !== undefined && workspaces.some((item) => item.name === name && item.id !== id)) {
    return send(res, 409, { detail: `workspace ${name} exists` });
  }
  if (!id) {
    if (name === undefined) return send(res, 409, { detail: 'name must be 1-64 characters' });
    const workspace = {
      id: `w${++workspaceSeq}`,
      name,
      sessions: [],
      notes: [],
      facts: [],
      starred_files: [],
    };
    workspaces.push(workspace);
    return send(res, 200, { id: workspace.id });
  }
  const workspace = workspaces.find((item) => item.id === id);
  if (!workspace) return send(res, 404, { detail: `unknown workspace ${id}` });
  if (action === 'delete') {
    workspaces.splice(workspaces.indexOf(workspace), 1);
    syncWorkspaceIds();
    return send(res, 200, {});
  }
  const unknown = body.sessions?.find((session) => !(session in board.sessions));
  if (unknown) return send(res, 409, { detail: `unknown session ${unknown}` });
  if (name !== undefined) workspace.name = name;
  if (body.sessions) workspace.sessions = [...new Set(body.sessions)];
  syncWorkspaceIds();
  return send(res, 200, workspace);
}

function noteList(id: string): MockNote[] | undefined {
  const lists = [
    ...workspaces.map((item) => item.notes),
    ...Object.values(board.sessions).map((session) => session.notes as MockNote[]),
  ];
  return lists.find((list) => list.some((item) => item.id === id));
}

/** POST /api/notes, /api/notes/<id> and /api/notes/<id>/delete (K1). */
function noteRoute(
  path: string,
  body: {
    workspace?: string;
    session?: string;
    text?: string;
    done?: boolean;
    before?: string | null;
  },
  res: ServerResponse,
) {
  const [, id, action] = path.match(/^\/api\/notes(?:\/([^/]+))?(?:\/(delete))?$/) ?? [];
  const text = body.text?.trim();
  if (text !== undefined && (text.length < 1 || text.length > 2000)) {
    return send(res, 409, { detail: 'text must be 1-2000 characters' });
  }
  if (!id) {
    const list = body.workspace
      ? workspaces.find((item) => item.id === body.workspace)?.notes
      : body.session
        ? (board.sessions[body.session]?.notes as MockNote[] | undefined)
        : undefined;
    if (!body.workspace && !body.session) {
      return send(res, 409, { detail: 'give workspace or session' });
    }
    if (!list) return send(res, body.session ? 409 : 404, { detail: 'unknown owner' });
    if (text === undefined) return send(res, 409, { detail: 'text must be 1-2000 characters' });
    const added = { ...note(text), ts: new Date().toISOString() };
    list.push(added);
    return send(res, 200, { id: added.id });
  }
  const list = noteList(id);
  const item = list?.find((entry) => entry.id === id);
  if (!list || !item) return send(res, 404, { detail: `unknown note ${id}` });
  if (action === 'delete') {
    list.splice(list.indexOf(item), 1);
    return send(res, 200, {});
  }
  if (
    body.before !== undefined &&
    body.before !== null &&
    !list.some((e) => e.id === body.before)
  ) {
    return send(res, 409, { detail: 'before must be a note of the same list' });
  }
  if (text !== undefined) item.text = text;
  if (body.done !== undefined) {
    if (body.done && !item.done) item.done_ts = new Date().toISOString();
    if (!body.done) item.done_ts = null;
    item.done = body.done;
  }
  item.updated_ts = new Date().toISOString();
  if (body.before !== undefined) {
    list.splice(list.indexOf(item), 1);
    const index = body.before === null ? list.length : list.findIndex((e) => e.id === body.before);
    list.splice(index, 0, item);
  }
  return send(res, 200, item);
}

type MockImportEntry = Omit<ImportConversation, 'already_imported_as'> & {
  exists: boolean;
};

const mockImportEntries: MockImportEntry[] = [
  {
    driver: 'claude',
    session_id: '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e',
    path: '/home/dev/projects/web-dashboard',
    exists: true,
    title: 'Polish responsive table filters and keyboard shortcuts',
    updated_ts: ago(900),
    message_count: 18,
    model: 'claude-opus-4-6',
  },
  {
    driver: 'codex',
    session_id: '0195f1a2-7b34-7000-8a11-4c2d9e8f1001',
    path: '/home/dev/projects/web-dashboard',
    exists: true,
    title: 'Add streaming CSV export for analytics views',
    updated_ts: ago(3_600),
    message_count: 11,
    model: 'gpt-5.4',
  },
  {
    driver: 'opencode',
    session_id: 'ses_01j9x4k2m8n5p7q3r6s9t1v2w3',
    path: '/home/dev/projects/api-gateway',
    exists: true,
    title: 'Refactor rate limiter middleware with sliding window counters',
    updated_ts: ago(7_200),
    message_count: 9,
    model: 'claude-sonnet-4-6',
  },
  {
    driver: 'antigravity',
    session_id: '7f4e3d2c-1b0a-4987-a654-3210fedcba98',
    path: '/home/dev/projects/api-gateway',
    exists: true,
    title: 'Trace upstream timeout spikes during canary deploys',
    updated_ts: ago(14_400),
    message_count: 14,
    model: null,
  },
  {
    driver: 'claude',
    session_id: '9a8b7c6d-5e4f-4321-8765-abcdef012345',
    path: '/home/dev/projects/cli-tools',
    exists: true,
    title: '',
    updated_ts: ago(86_400),
    message_count: 4,
    model: 'claude-sonnet-4-6',
  },
  {
    driver: 'codex',
    session_id: '0195e0b1-2c45-7000-9b22-6d3e8f7a2002',
    path: '/home/dev/projects/archived-demo',
    exists: false,
    title: 'Prototype webhook replay CLI',
    updated_ts: ago(259_200),
    message_count: 6,
    model: 'gpt-5.4-mini',
  },
];

function sendNoStore(res: ServerResponse, status: number, body: unknown) {
  res.statusCode = status;
  res.setHeader('Content-Type', 'application/json');
  res.setHeader('Cache-Control', 'private, no-store');
  res.end(JSON.stringify(body));
}

function isImportDriver(value: string): value is ImportDriver {
  return (IMPORT_DRIVERS as readonly string[]).includes(value);
}

function normalizeMockImportPath(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const expanded =
    trimmed === '~'
      ? '/home/dev'
      : trimmed.startsWith('~/')
        ? `/home/dev/${trimmed.slice(2)}`
        : trimmed;
  if (!expanded.startsWith('/')) return null;
  const collapsed = expanded.replace(/\/+/g, '/');
  return collapsed.length > 1 ? collapsed.replace(/\/+$/, '') : collapsed;
}

function suggestMockImportName(dirPath: string): string {
  const base = dirPath.split('/').filter(Boolean).pop() ?? 'session';
  let slug = base
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^[^a-z0-9]+|[-_]+$/g, '');
  if (!slug) slug = 'session';
  const fit = (maxLen: number) => slug.slice(0, maxLen).replace(/[-_]+$/g, '') || 'session';
  const taken = new Set(Object.keys(board.sessions));
  const first = fit(48);
  if (!taken.has(first)) return first;
  for (let index = 2; index < 10_000; index++) {
    const suffix = `-${index}`;
    const candidate = `${fit(48 - suffix.length)}${suffix}`;
    if (!taken.has(candidate)) return candidate;
  }
  return first;
}

function mockImportHolder(driver: ImportDriver, sessionId: string): string | null {
  for (const name of Object.keys(board.sessions).sort()) {
    const session = board.sessions[name];
    const sessionDriver = (session.driver ?? session.agent) as string | undefined;
    if (sessionDriver === driver && session.session_id === sessionId) return name;
    const imported = session.imported_from as { driver?: string; session_id?: string } | undefined;
    if (imported?.driver === driver && imported?.session_id === sessionId) return name;
  }
  return null;
}

/** Dev mock for GET /api/import/projects, GET /api/import/sessions, and POST /api/import/session. */
async function importRoute(req: IncomingMessage, url: URL, res: ServerResponse) {
  const path = url.pathname;
  if (req.method === 'GET' && path === '/api/import/projects') {
    const driverParam = url.searchParams.get('driver')?.trim() || null;
    if (driverParam && !isImportDriver(driverParam)) {
      return sendNoStore(res, 422, { detail: `unsupported import driver: ${driverParam}` });
    }
    const query = (url.searchParams.get('q') ?? '').trim().toLowerCase();
    const byPath = new Map<
      string,
      { exists: boolean; drivers: Set<ImportDriver>; session_count: number; latest_ts: string }
    >();
    for (const entry of mockImportEntries) {
      if (driverParam && entry.driver !== driverParam) continue;
      if (query && !entry.path.toLowerCase().includes(query)) continue;
      const group = byPath.get(entry.path);
      if (!group) {
        byPath.set(entry.path, {
          exists: entry.exists,
          drivers: new Set([entry.driver]),
          session_count: 1,
          latest_ts: entry.updated_ts,
        });
      } else {
        group.exists = group.exists && entry.exists;
        group.drivers.add(entry.driver);
        group.session_count += 1;
        if (entry.updated_ts > group.latest_ts) group.latest_ts = entry.updated_ts;
      }
    }
    const projects = [...byPath.entries()]
      .map(([projectPath, group]) => ({
        path: projectPath,
        exists: group.exists,
        drivers: [...group.drivers].sort(),
        session_count: group.session_count,
        latest_ts: group.latest_ts,
      }))
      .sort((a, b) => b.latest_ts.localeCompare(a.latest_ts) || a.path.localeCompare(b.path));
    return sendNoStore(res, 200, { projects, drivers: [...IMPORT_DRIVERS] });
  }

  if (req.method === 'GET' && path === '/api/import/sessions') {
    const rawPath = url.searchParams.get('path') ?? '';
    const canonical = normalizeMockImportPath(rawPath);
    if (!canonical) {
      return sendNoStore(res, 422, { detail: 'path must be an absolute directory path' });
    }
    const driverParam = url.searchParams.get('driver')?.trim() || null;
    if (driverParam && !isImportDriver(driverParam)) {
      return sendNoStore(res, 422, { detail: `unsupported import driver: ${driverParam}` });
    }
    const matching = mockImportEntries.filter(
      (entry) => entry.path === canonical && (!driverParam || entry.driver === driverParam),
    );
    const knownMissing = mockImportEntries.some(
      (entry) => entry.path === canonical && !entry.exists,
    );
    const sessions = matching
      .map((entry) => ({
        driver: entry.driver,
        session_id: entry.session_id,
        path: entry.path,
        title: entry.title,
        updated_ts: entry.updated_ts,
        message_count: entry.message_count,
        model: entry.model,
        already_imported_as: mockImportHolder(entry.driver, entry.session_id),
      }))
      .sort(
        (a, b) =>
          b.updated_ts.localeCompare(a.updated_ts) ||
          a.driver.localeCompare(b.driver) ||
          a.session_id.localeCompare(b.session_id),
      );
    return sendNoStore(res, 200, {
      path: canonical,
      exists: !knownMissing,
      suggested_name: suggestMockImportName(canonical),
      sessions,
    });
  }

  if (req.method === 'POST' && path === '/api/import/session') {
    let body: {
      path?: string;
      driver?: string;
      session_id?: string;
      name?: string | null;
      workspace?: string | null;
      summary?: string | null;
      role?: string | null;
      speaks_to?: string[] | null;
    };
    try {
      body = JSON.parse(await readBody(req));
    } catch {
      return sendNoStore(res, 422, { detail: 'invalid JSON body' });
    }
    const canonical = normalizeMockImportPath(body.path ?? '');
    if (!canonical) {
      return sendNoStore(res, 409, { detail: `path is not an existing directory: ${body.path}` });
    }
    if (!body.driver || !isImportDriver(body.driver)) {
      return sendNoStore(res, 409, { detail: `unsupported import driver: ${body.driver ?? ''}` });
    }
    const knownMissing = mockImportEntries.some(
      (entry) => entry.path === canonical && !entry.exists,
    );
    if (knownMissing) {
      return sendNoStore(res, 409, { detail: `path is not an existing directory: ${canonical}` });
    }
    const found = mockImportEntries.find(
      (entry) =>
        entry.path === canonical &&
        entry.driver === body.driver &&
        entry.session_id === body.session_id,
    );
    if (!found) {
      return sendNoStore(res, 409, {
        detail: `conversation ${body.session_id ?? ''} not found for ${body.driver} in ${canonical}`,
      });
    }
    const holder = mockImportHolder(found.driver, found.session_id);
    if (holder) {
      return sendNoStore(res, 409, {
        detail: `conversation ${found.session_id} is already on the board as ${holder}`,
      });
    }
    const rawName = (body.name ?? '').trim();
    const finalName = rawName || suggestMockImportName(canonical);
    if (!SESSION_NAME_RE.test(finalName)) {
      return sendNoStore(res, 409, {
        detail: 'name must match [a-z0-9][a-z0-9_-]{0,47}',
      });
    }
    if (finalName in board.sessions) {
      return sendNoStore(res, 409, { detail: `the name ${finalName} is taken` });
    }
    const role = body.role ?? 'worker';
    if (!['worker', 'verifier', 'manager'].includes(role)) {
      return sendNoStore(res, 409, { detail: `unknown role ${role}` });
    }
    const trimmedSummary = (body.summary ?? '').trim();
    if (trimmedSummary.length > 2000) {
      return sendNoStore(res, 409, { detail: 'summary must be at most 2000 characters' });
    }
    let workspaceId: string | null = null;
    if (body.workspace) {
      const ws =
        workspaces.find((item) => item.id === body.workspace) ??
        workspaces.find((item) => item.name === body.workspace);
      if (!ws) return sendNoStore(res, 409, { detail: `unknown workspace ${body.workspace}` });
      workspaceId = ws.id;
      if (!ws.sessions.includes(finalName)) ws.sessions.push(finalName);
    }
    const now = new Date().toISOString();
    board.sessions[finalName] = {
      id: `mock-import-${finalName}-${Date.now()}`,
      kind: 'sdk',
      agent: found.driver,
      driver: found.driver,
      capabilities: board.driver_capabilities[found.driver] ?? {},
      screen: `flotilla_${finalName}`,
      dir: canonical,
      started: now,
      running: true,
      status: 'idle',
      session_id: found.session_id,
      imported_from: {
        driver: found.driver,
        session_id: found.session_id,
        path: canonical,
      },
      harness,
      usage: usage(120, found.driver === 'antigravity' ? null : 0.42),
      ...extras(
        [],
        found.model,
        found.driver === 'claude' ? 'high' : found.driver === 'codex' ? 'medium' : null,
        workspaceId ? [workspaceId] : [],
        [],
      ),
      role,
      summary: trimmedSummary,
      claude_name: null,
    };
    return sendNoStore(res, 200, {
      ok: true,
      name: finalName,
      driver: found.driver,
      session_id: found.session_id,
      path: canonical,
      message: `imported ${found.driver} conversation ${found.session_id} as ${finalName}`,
    });
  }

  return sendNoStore(res, 404, { detail: 'Not Found' });
}

export function mockApi(): Plugin {
  const middleware = (req: IncomingMessage, res: ServerResponse, next: () => void) => {
    const pathname = req.url?.split('?', 1)[0] ?? '';
    const isMockAuth =
      pathname === '/auth/me' ||
      pathname === '/auth/logout' ||
      (pathname === '/auth/login' && req.method === 'POST');
    if (!pathname.startsWith('/api') && !isMockAuth) return next();
    void handle(req, res);
  };
  return {
    name: 'flotilla-mock-api',
    configureServer(server) {
      server.middlewares.use(middleware);
    },
    configurePreviewServer(server) {
      server.middlewares.use(middleware);
    },
  };
}
