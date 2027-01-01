import { client, json, read, post, postItem } from '../../api/client';
import type { Driver } from '../sessions/model';
import type {
  EditableRetention,
  NativeAgentSettings,
  NativeAutoCompact,
} from './nativeAgentSettings';

export const MANAGER_POLICIES = [
  { field: 'manager_start_session', label: 'Start sessions' },
  { field: 'manager_edit_peers', label: 'Edit managed peers' },
  { field: 'manager_control_sessions', label: 'Control managed sessions' },
  { field: 'manager_forget_sessions', label: 'Forget managed sessions' },
] as const;
export type ManagerPolicy = (typeof MANAGER_POLICIES)[number]['field'];

export const MANAGER_MODE_LABELS = { off: 'Off', ask: 'Ask', on: 'On' } as const;
export type ManagerMode = keyof typeof MANAGER_MODE_LABELS;
function modeOptions<T extends string>(labels: Record<string, T>) {
  return Object.entries(labels).map(([value, label]) => ({ value, label }));
}
export const MANAGER_MODE_OPTIONS = modeOptions(MANAGER_MODE_LABELS);

export const NATIVE_SPAWN_LABELS = { allow: 'Allow', ask: 'Ask', off: 'Off' } as const;
export type NativeSpawnMode = keyof typeof NATIVE_SPAWN_LABELS;
export const NATIVE_SPAWN_OPTIONS = modeOptions(NATIVE_SPAWN_LABELS);

/** Include inheritance alongside explicit choices, even when the modes match. */
export function nativeSpawnOptions(board: NativeSpawnMode = 'allow') {
  return [
    { value: 'inherit', label: `Board default (${NATIVE_SPAWN_LABELS[board]})` },
    ...NATIVE_SPAWN_OPTIONS,
  ];
}

/** Host-enforced guardrail modes (guardrails D1). */
export const GUARDRAIL_MODES = ['off', 'observe', 'ask'] as const;
export type GuardrailMode = (typeof GUARDRAIL_MODES)[number];

/** Global mode for host and session resource pressure monitoring. */
export type ResourceMode = 'off' | 'alert' | 'auto_stop';

type Metric = 'mem_pct' | 'swap_gib' | 'load';
type Threshold = `resource_warn_${Metric | 'rss_pct' | 'cpu_pct'}` | `resource_critical_${Metric}`;
/** Resource pressure thresholds (null turns a rule off) and the global mode. */
export type ResourceSettings = Record<Threshold, number | null> & {
  resource_mode: ResourceMode;
  resource_auto_stop: boolean;
  resource_oom_kill: boolean;
};

/** The board's settings, one value for all sessions (background-tool D10). */
export type Settings = ResourceSettings &
  Record<ManagerPolicy, ManagerMode> & {
    retro_enabled: boolean;
    retro_time: string;
    retro_hours: number;
    retro_synthesis: boolean;
    retro_driver: Driver | '';
    retro_model: string;
    retro_telegram: boolean;
    auto_background_minutes: number;
    compact_context_tokens: number;
    auto_continue: boolean;
    continue_week_left_pct: number;
    pause_five_hour_pct: number;
    pause_weekly_pct: number;
    draft_wait_seconds: number;
    auto_reload: boolean;
    auto_hibernate: boolean;
    auto_hibernate_minutes: number;
    cold_cache_guard: boolean;
    cold_cache_min_tokens: number;
    cold_cache_idle_seconds: number;
    delegate_agy: boolean;
    delegate_models: Partial<Record<Driver, string>>;
    delegate_codebase_memory: boolean;
    codebase_memory: boolean;
    native_spawn: NativeSpawnMode;
    new_message_alert: boolean;
    new_message_alert_minutes: number;
    guardrails: GuardrailMode;
    rtk_filter: boolean;
    redirect_questions_to_manager: boolean;
    redirect_approvals_to_manager: boolean;
  };

/** The choices of "Move a running tool to the background after", in minutes; 0 is off. */
export const AUTO_BACKGROUND_MINUTES = [0, 1, 2, 3, 5, 10] as const;

export const fetchSettings = read<Settings>('/api/settings');

/** Save settings; the reply is all the settings as now logged. */
export const saveSettings = post<Partial<Settings>, Settings>('/api/settings');

export const fetchNativeAgentSettings = read<NativeAgentSettings>('/api/native-agent-settings');

export const saveNativeAutoCompact = postItem<
  NativeAutoCompact,
  { auto_compact: NativeAutoCompact }
>('/api/native-agent-settings/{driver}/auto-compact');

export const saveNativeRetention = postItem<number, EditableRetention>(
  '/api/native-agent-settings/{driver}/retention',
  'days',
);

export type ToolCategory = 'required' | 'driver' | 'optional';

export type ToolStatus = {
  name: string;
  category: ToolCategory;
  available: boolean;
  path: string | null;
  version: string | null;
  install_hint: string;
};

export type StartupWarningSeverity = 'error' | 'warning';

export type StartupWarning = {
  id: string;
  severity: StartupWarningSeverity;
  title: string;
  detail: string;
  fix_hint: string;
  tool?: string | null;
};

export type ToolsResponse = {
  tools: ToolStatus[];
  startup_warnings: StartupWarning[];
};

/** Read availability, versions, paths, and install hints for host tools. */
export function fetchTools(signal: AbortSignal, refresh = false): Promise<ToolsResponse> {
  return json(
    client.GET('/api/tools', { params: { query: { refresh: refresh ? '1' : undefined } }, signal }),
  );
}
