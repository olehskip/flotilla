import type { useConfirmAction } from '#board-ui';
import { createSnapshot } from '../../ui/createSnapshot';
import type { SessionRow } from '../sessions/model';
import { affectedSubagents, confirmationEffect, RELOAD_TIMEOUT_MS } from '../sessions/operations';
import { reloadSessions, reloadStale, type ReloadResult } from './model';

type Confirm = ReturnType<typeof useConfirmAction>;

export const RELOAD_STALE_KEY = 'reload-stale';
export const RELOAD_PICKED_KEY = 'reload-picked';

/**
 * The results of the last "reload all stale", kept outside the Harness page so a background run
 * that ends while another tab is open still shows them when the page comes back (spec F4).
 */
const lastResults = createSnapshot<ReloadResult[] | null>(null);

/** The results of the last "reload all stale" of this page load, or null. */
export const useLastReloadResults = lastResults.useValue;

/** Batch reload never forces a busy turn or a running delegate to stop. */
function reloadEffect(sessions: SessionRow[], description: string) {
  const affected = sessions
    .filter(
      (row) =>
        row.status === 'idle' && row.kind !== 'screen' && !row.reloading && !row.delegates_running,
    )
    .flatMap((row) => affectedSubagents(row));
  return confirmationEffect(description, affected);
}

/**
 * Restart every idle, running session with a stale harness, one after another
 * (spec C5). The server picks eligible sessions again when the action runs.
 */
export function reloadAllStale(
  confirm: Confirm,
  sessions: SessionRow[],
  refresh: () => Promise<unknown>,
) {
  const names = sessions.map((row) => row.name);
  const reloaded = (results: ReloadResult[]) => results.filter((result) => result.ok).length;
  return confirm.run({
    key: RELOAD_STALE_KEY,
    title: `Reload ${names.length} stale ${names.length === 1 ? 'session' : 'sessions'}?`,
    effect: reloadEffect(
      sessions,
      `flotilla restarts ${names.join(', ')} one after another with the current CLAUDE.md. Conversations stay and background tasks end. Sessions with running delegates are skipped.`,
    ),
    okText: 'Reload stale sessions',
    name: 'Reload',
    target: 'the stale sessions',
    action: async (signal) => {
      const results = await reloadStale(signal);
      lastResults.set(results);
      return results;
    },
    timeoutMs: RELOAD_TIMEOUT_MS * Math.max(1, names.length),
    background: true,
    success: (results) =>
      results.length
        ? `Reloaded ${reloaded(results)} of ${results.length} stale sessions`
        : 'No session needed a reload',
    refresh,
  });
}

/** The success text of a batch reload: how many reloaded, and each skipped session with why. */
function pickedSummary(results: ReloadResult[]) {
  const skipped = results.filter((result) => !result.ok);
  const done = `Reloaded ${results.length - skipped.length} of ${results.length} sessions`;
  return skipped.length
    ? `${done}; skipped: ${skipped.map((result) => `${result.name} (${result.message})`).join(', ')}`
    : done;
}

/**
 * Restart the checked sessions one after another, sorted by name, never interrupting a turn
 * (reload-picked D8): a session busy, stopped or not on a runner when its turn comes is skipped.
 */
export function reloadPicked(
  confirm: Confirm,
  sessions: SessionRow[],
  refresh: () => Promise<unknown>,
) {
  const sorted = sessions.map((row) => row.name).sort();
  return confirm.run({
    key: RELOAD_PICKED_KEY,
    title: `Reload ${sorted.length} ${sorted.length === 1 ? 'session' : 'sessions'}?`,
    effect: reloadEffect(
      sessions,
      `flotilla restarts ${sorted.join(', ')} one after another with the current code, prompts and CLAUDE.md. Conversations stay and background tasks end. Busy, stopped and inactive legacy sessions and sessions with running delegates are skipped.`,
    ),
    okText: 'Reload sessions',
    name: 'Reload',
    target: 'the picked sessions',
    action: (signal) => reloadSessions(sorted, signal),
    timeoutMs: RELOAD_TIMEOUT_MS * Math.max(1, sorted.length),
    background: true,
    success: pickedSummary,
    refresh,
  });
}
