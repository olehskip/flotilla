import { formatTimestamp } from '#board-ui';
import { read } from '../../api/client';

export type LimitStatus = 'allowed' | 'allowed_warning' | 'rejected';

type WindowInfo = { type: string; resets_at: number | string | null };
type Report = { utilization: number | null; status: LimitStatus | null };

/** Utilization is a fraction. checked is the last poll, updated the last change. */
export type RateLimit = WindowInfo &
  Report & {
    updated: string | null;
    checked: string | null;
    source_session: string | null;
  };
export type Rejection = WindowInfo & { ts: string; session: string | null };
export type UsagePoint = Rejection & Report;

export type UsageLeft = {
  limits: RateLimit[];
  history: UsagePoint[];
  last_rejection: Rejection | null;
};
type Raw = Record<string, unknown>;
const text = (value: unknown): string | null => (typeof value === 'string' ? value : null);
const rows = (value: unknown): Raw[] => (Array.isArray(value) ? value : []);

function windowInfo(raw: Raw): WindowInfo {
  const reset = raw.resets_at ?? raw.resetsAt;
  return {
    type:
      text(raw.rate_limit_type) ?? (raw.type === 'rate_limit' ? null : text(raw.type)) ?? 'unknown',
    resets_at: typeof reset === 'number' ? reset : text(reset),
  };
}

function event(raw: Raw): Rejection {
  return {
    ...windowInfo(raw),
    ts: text(raw.ts) ?? '',
    session: text(raw.session) ?? text(raw.source_session),
  };
}

function report(raw: Raw, history = false): Report {
  const value = raw.utilization;
  const utilization = typeof value === 'number' ? (value > 1 ? value / 100 : value) : null;
  // Transcript rejections have neither utilization nor status.
  const status = text(raw.status) as LimitStatus | null;
  return { utilization, status: status ?? (history && utilization === null ? 'rejected' : null) };
}

const readUsage = read<Raw>('/api/usage-left');

export async function fetchUsageLeft(signal: AbortSignal): Promise<UsageLeft> {
  const raw = await readUsage(signal);
  return {
    limits: rows(raw.limits).map((item) => ({
      ...windowInfo(item),
      ...report(item),
      updated: text(item.updated),
      checked: text(item.checked),
      source_session: text(item.source_session) ?? text(item.session),
    })),
    history: rows(raw.history)
      .map((item) => ({ ...event(item), ...report(item, true) }))
      .filter((point) => point.ts),
    last_rejection: raw.last_rejection ? event(raw.last_rejection as Raw) : null,
  };
}

export function toMs(value: number | string | null | undefined): number | null {
  if (value == null) return null;
  if (typeof value === 'number') return value < 1e12 ? value * 1000 : value;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

export const LIMIT_NAMES: Record<string, string> = {
  five_hour: 'Claude: Five hours',
  seven_day: 'Claude: Seven days',
  seven_day_opus: 'Claude: Seven days, Opus',
  seven_day_sonnet: 'Claude: Seven days, Sonnet',
  overage: 'Claude: Overage',
  codex_five_hour: 'Codex: Five hours',
  codex_seven_day: 'Codex: Seven days',
  agy_gemini_5h: 'Antigravity: Gemini (5h)',
  agy_gemini_weekly: 'Antigravity: Gemini (7d)',
  agy_3p_5h: 'Antigravity: Claude & GPT (5h)',
  agy_3p_weekly: 'Antigravity: Claude & GPT (7d)',
  agy_gemini_argon_wtu_weekly: 'Antigravity: Gemini Argon (7d)',
  agy_individual_quota: 'Antigravity: individual quota',
};
export const KNOWN_ORDER: readonly string[] = Object.keys(LIMIT_NAMES);

export function limitName(type: string): string {
  if (Object.hasOwn(LIMIT_NAMES, type)) return LIMIT_NAMES[type];
  if (type.startsWith('agy_')) return `Antigravity: ${type.slice(4).replace(/_/g, ' ')}`;
  return type.replace(/_/g, ' ');
}

function rank(type: string) {
  const index = KNOWN_ORDER.indexOf(type);
  return index < 0 ? KNOWN_ORDER.length : index;
}
export function compareLimitTypes(a: string, b: string): number {
  return rank(a) - rank(b) || limitName(a).localeCompare(limitName(b)) || a.localeCompare(b);
}

export type LimitProvider = 'Claude' | 'Codex' | 'Antigravity';

export function limitProvider(type: string): LimitProvider {
  if (type.startsWith('agy_')) return 'Antigravity';
  return type.startsWith('codex_') ? 'Codex' : 'Claude';
}

const RETIRED_LIMIT_GAP_MS = 24 * 60 * 60 * 1000;

function limitSeenMs(limit: RefreshableLimit): number | null {
  const times = [limit.checked, limit.updated]
    .map((ts) => (typeof ts === 'string' && ts ? Date.parse(ts) : NaN))
    .filter(Number.isFinite);
  return times.length ? times.reduce((max, time) => (time > max ? time : max)) : null;
}

export const current = (limit: RateLimit, now: number) => {
  const resets = toMs(limit.resets_at);
  return resets === null || resets > now;
};

export const effectiveLimit = (limit: RateLimit, now: number): RateLimit =>
  current(limit, now) ? limit : { ...limit, utilization: 0, status: 'allowed' };

export function visibleUsageLimits(limits: RateLimit[], now: number): RateLimit[] {
  const providerLatest = new Map<LimitProvider, number>();
  for (const limit of limits) {
    if (limit.type === 'agy_individual_quota') continue;
    const seen = limitSeenMs(limit);
    if (seen === null) continue;
    const prov = limitProvider(limit.type);
    const prev = providerLatest.get(prov);
    if (prev === undefined || seen > prev) providerLatest.set(prov, seen);
  }
  return limits.filter((limit) => {
    if (limit.type === 'agy_individual_quota') {
      const effective = effectiveLimit(limit, now);
      return effective.status === 'rejected' || effective.status === 'allowed_warning';
    }
    const resets = toMs(limit.resets_at);
    if (resets === null || resets > now) return true;
    const seen = limitSeenMs(limit);
    const latest = providerLatest.get(limitProvider(limit.type));
    return (
      seen === null ||
      latest === undefined ||
      latest - Math.max(seen, resets) < RETIRED_LIMIT_GAP_MS
    );
  });
}

export function usageLevel(limits: RateLimit[], now: number): 'warning' | 'rejected' | null {
  const live = limits.filter((limit) => current(limit, now));
  if (live.some((limit) => limit.status === 'rejected')) return 'rejected';
  if (live.some((limit) => limit.status === 'allowed_warning')) return 'warning';
  return null;
}

export type RefreshableLimit = Pick<RateLimit, 'checked' | 'updated'>;

export function latestRefreshMs(limits: readonly RefreshableLimit[]): number | null {
  const times = limits.map(limitSeenMs).filter((time): time is number => time !== null);
  return times.length ? times.reduce((max, time) => (time > max ? time : max)) : null;
}

export function refreshedAt(limits: readonly RefreshableLimit[]): string | null {
  const ms = latestRefreshMs(limits);
  return ms === null ? null : (formatTimestamp(ms)?.slice(11, 16) ?? null);
}
