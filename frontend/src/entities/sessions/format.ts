const pad = (value: number) => String(value).padStart(2, '0');

function clampSeconds(seconds: number): number {
  return Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
}

function formatWholeRollover(whole: number): string {
  if (whole < 60) return `${whole} s`;
  const minutes = Math.floor(whole / 60);
  if (minutes < 60) return `${minutes} min ${pad(whole % 60)} s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ${pad(minutes % 60)} min`;
  return `${Math.floor(hours / 24)} d ${hours % 24} h`;
}

/** Render elapsed seconds as `42 s`, `2 min 05 s`, `1 h 30 min` or `1 d 6 h`. */
export function formatElapsed(seconds: number): string {
  return formatWholeRollover(Math.floor(clampSeconds(seconds)));
}

/** Render seconds as `<0.1 s`, `42.0 s`, `3 min 05 s`, `2 h 07 min` or `1 d 6 h`. */
export function formatDuration(seconds: number): string {
  const safe = clampSeconds(seconds);
  const tenths = Math.round(safe * 10);
  if (tenths === 0) return '<0.1 s';
  if (tenths < 600) return `${(tenths / 10).toFixed(1)} s`;
  return formatWholeRollover(Math.round(safe));
}

const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const grouped = new Intl.NumberFormat('en-US');

/** Render a token count as `12.3K`. */
export function formatTokens(count: number): string {
  return compact.format(count);
}

/** Render a token count with digit grouping. */
export function formatCount(count: number): string {
  return grouped.format(count);
}

/** Render USD as `$0`, `$0.0015` or `$12.34`. */
export function formatCost(usd: number): string {
  if (usd === 0) return '$0';
  return usd >= 1 ? `$${usd.toFixed(2)}` : `$${usd.toFixed(4)}`;
}
