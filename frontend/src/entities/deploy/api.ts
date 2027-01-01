import { getJSON } from '../../api/http';
import type { Changes, LiveVersion } from './model';

/** GET /api/version, with the commits between `since` and `until` when a range is given. */
export function fetchVersion(
  signal: AbortSignal,
  range?: { since: string; until: string },
): Promise<LiveVersion & { changes: Changes | null }> {
  const query = range
    ? `?${new URLSearchParams({ since: range.since, until: range.until }).toString()}`
    : '';
  return getJSON(`/api/version${query}`, signal);
}
