import { client, json, read, post } from '../../api/client';

/** `GET /api/harness` (spec C6): the harness file, its logged versions and the sessions per state. */
export type HarnessInfo = {
  path: string | null;
  sha1: string | null;
  /** The file's mtime, UTC; null when unconfigured or the file does not exist. */
  changed: string | null;
  /** Logged versions of the file, newest first. */
  versions: { ts: string; sha1: string }[];
  /** Sessions per harness state; `pending` ones count as stale. */
  sessions: { current: number; stale: number; unknown: number };
};

export type ReloadResult = { name: string; ok: boolean; message: string };

/** The harness file and how many sessions loaded its current version. */
export const fetchHarness = read<HarnessInfo>('/api/harness');

/** Restart every idle, running session with a stale harness, one by one (C5, round 4 D5). */
export function reloadStale(signal: AbortSignal): Promise<ReloadResult[]> {
  return json(client.POST('/api/reload-stale', { body: {}, signal }));
}

/** Restart the named sessions one after another; busy, stopped, unknown and inactive legacy ones are skipped with why. */
export const reloadSessions = post<string[], ReloadResult[]>('/api/reload-sessions', 'names');
