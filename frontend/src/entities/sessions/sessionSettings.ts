import * as policy from '../settings/nativeAgentSettings';
import { formatTokens } from './format';
import { can } from './capabilities';
import type { SessionRow } from './model';

export const SETTING_FIELDS = {
  role: ['role'],
  manager_start_session: ['manager_start_session'],
  manager_edit_peers: ['manager_edit_peers'],
  manager_control_sessions: ['manager_control_sessions'],
  manager_forget_sessions: ['manager_forget_sessions'],
  guardrails: ['guardrails'],
  native_spawn: ['native_spawn'],
  native_auto_compact: ['native_auto_compact'],
  compact: ['compact_context_tokens'],
  continue: ['auto_continue', 'continue_week_left_pct', 'pause_five_hour_pct', 'pause_weekly_pct'],
  reload: ['auto_reload'],
  hibernate: ['auto_hibernate', 'auto_hibernate_minutes'],
  cold_cache_guard: ['cold_cache_guard'],
  delegate: ['delegate_agy'],
  codebase_memory: ['codebase_memory'],
  rtk: ['rtk_filter'],
  question_redirect: ['redirect_questions_to_manager'],
  approval_redirect: ['redirect_approvals_to_manager'],
  draft_wait: ['draft_wait_seconds'],
  message_alert: ['new_message_alert', 'new_message_alert_minutes'],
} as const;
export type SessionSettingKey = keyof typeof SETTING_FIELDS;
type Field = (typeof SETTING_FIELDS)[SessionSettingKey][number];
export type SessionSettingsDraft = Required<
  Pick<SessionRow, Exclude<Field, 'native_auto_compact'>>
> & {
  native_auto_compact: policy.NativeAutoCompactDraft | null;
};
export type SessionOverrideInput = Partial<SessionSettingsDraft> & {
  capabilities?: SessionRow['capabilities'];
  kind?: SessionRow['kind'];
  context?: SessionRow['context'] | null;
};
export type OverridePillKey = SessionSettingKey | 'usage_pause';
export type OverridePill = { key: OverridePillKey; label: string };

/** Read a percentage with a known context window, or an integer token count without one. */
export function parseCompactLimit(text: string, window: number | null): number | null {
  const value = text.trim();
  if (window) {
    // A comma is a decimal point only before one or two digits.
    if (!/^\d+([.,]\d{1,2})?$/.test(value)) return null;
    const percent = Number(value.replace(',', '.'));
    return percent >= 1 && percent <= 100 ? Math.round((percent / 100) * window) : null;
  }
  if (!/^\d+$/.test(value)) return null;
  const tokens = Number(value);
  return Number.isSafeInteger(tokens) && tokens >= 1 ? tokens : null;
}

function pause(value: number | null | undefined, period: string) {
  if (value != null) return value === 0 ? `${period} off` : `${value}% ${period}`;
}

/** Describe the overrides set on this session, in display order. */
export function activeOverridePills(
  session: SessionOverrideInput,
  unit?: policy.NativeAutoCompactOptions['unit'],
): OverridePill[] {
  const pills: OverridePill[] = [];
  function add(key: OverridePillKey, name: string, value?: string | boolean | null) {
    if (value == null) return;
    const label = typeof value === 'boolean' ? (value ? 'on' : 'off') : value;
    pills.push({ key, label: `${name}: ${label}` });
  }
  function toggle(key: OverridePillKey, name: string, on?: boolean | null, threshold?: string) {
    add(key, name, on && threshold ? `on (${threshold})` : (on ?? threshold));
  }
  add('guardrails', 'Guardrails', session.guardrails);
  const native = session.kind !== 'screen';
  if (native && can(session, 'native_spawn'))
    add('native_spawn', 'Subagents', session.native_spawn);
  const compact = session.native_auto_compact;
  if (native && can(session, 'native_auto_compact') && compact) {
    const show = (label: string) => add('native_auto_compact', 'Built-in compact', label);
    if (compact.mode !== 'custom') show(compact.mode);
    else if (unit && compact.value !== null)
      show(unit === 'percent' ? `${compact.value}%` : `${formatTokens(compact.value)} tokens`);
  }
  const tokens = session.compact_context_tokens;
  if (tokens != null) {
    const window = session.context?.window ?? 0;
    const limit = window > 0 ? `${Math.round((tokens / window) * 100)}%` : formatTokens(tokens);
    add('compact', 'Compact', tokens === 0 ? 'off' : limit);
  }
  const {
    continue_week_left_pct: pct,
    pause_five_hour_pct: hours,
    pause_weekly_pct: week,
  } = session;
  const left = pct == null ? undefined : `${pct}% left`;
  toggle('continue', 'Auto-continue', session.auto_continue, left);
  const limits = [pause(hours, '5h'), pause(week, 'weekly')].filter(Boolean).join(', ');
  if (limits) add('usage_pause', 'Usage pause', limits);
  add('reload', 'Auto-reload', session.auto_reload);
  const { auto_hibernate: on, auto_hibernate_minutes: idle } = session;
  add('hibernate', 'Hibernate', on === false || idle == null ? on : `${idle}m`);
  add('cold_cache_guard', 'Cold-cache guard', session.cold_cache_guard);
  add('delegate', 'Delegate', session.delegate_agy);
  add('codebase_memory', 'Codebase memory', session.codebase_memory);
  add('rtk', 'RTK', session.rtk_filter);
  add('question_redirect', 'Question redirect', session.redirect_questions_to_manager);
  add('approval_redirect', 'Approval redirect', session.redirect_approvals_to_manager);
  const wait = session.draft_wait_seconds;
  if (wait != null) add('draft_wait', 'Draft wait', wait ? `${wait}s` : false);
  const unread = session.new_message_alert_minutes;
  const delay = unread == null ? undefined : `${unread}m`;
  toggle('message_alert', 'Msg alert', session.new_message_alert, delay);
  return pills;
}

/** Find the endpoints that need a write, comparing both fields for paired overrides. */
export function changedSettingKeys(
  current: SessionSettingsDraft,
  draft: SessionSettingsDraft,
): SessionSettingKey[] {
  return (Object.keys(SETTING_FIELDS) as SessionSettingKey[]).filter((key) =>
    key === 'native_auto_compact'
      ? !policy.sameNativeAutoCompact(current.native_auto_compact, draft.native_auto_compact)
      : SETTING_FIELDS[key].some((field) => current[field] !== draft[field]),
  );
}
