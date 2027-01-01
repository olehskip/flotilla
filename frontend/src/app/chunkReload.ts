/**
 * Reload once when a page piece (a code chunk) is missing after a deploy (spec chunk-reload). A
 * build empties `dist` and names chunks by hash, so a page loaded before it asks for chunks that
 * are gone. No React, antd or kit imports, so the tests run it in node.
 */

export const RELOAD_KEY = 'flotilla.chunk-reload-at';
export const RELOAD_WINDOW_MS = 60_000;

/** The window parts these functions use, so the tests can pass a fake. */
type ReloadWindow = {
  sessionStorage: Storage;
  location: { reload(): void };
};

const MISSING_CHUNK_MESSAGES = [
  'Failed to fetch dynamically imported module',
  'Importing a module script failed',
  'error loading dynamically imported module',
];

/** Whether a reload is allowed: none stored, a bad or future time, or the last one a minute ago. */
export function shouldReload(lastAt: number | null, now: number): boolean {
  if (lastAt === null || typeof lastAt !== 'number' || !Number.isFinite(lastAt)) return true;
  if (lastAt > now) return true;
  return now - lastAt >= RELOAD_WINDOW_MS;
}

/** Whether the error says a dynamically imported module could not be loaded. */
export function isMissingChunk(error: unknown): boolean {
  if (error === null || error === undefined) return false;
  let message: unknown;
  try {
    message = error instanceof Error ? error.message : (error as { message?: unknown }).message;
    if (typeof message !== 'string') message = String(error);
  } catch {
    return false;
  }
  return MISSING_CHUNK_MESSAGES.some((text) => (message as string).includes(text));
}

/** The time of the last automatic reload, or null when none is stored or storage fails. */
export function readReloadAt(win: Pick<ReloadWindow, 'sessionStorage'>): number | null {
  try {
    const raw = win.sessionStorage.getItem(RELOAD_KEY);
    if (raw === null) return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  } catch {
    return null;
  }
}

/** Stores `now` and reads it back; false when storage throws or keeps another value. */
function writeReloadAt(win: Pick<ReloadWindow, 'sessionStorage'>, now: number): boolean {
  try {
    win.sessionStorage.setItem(RELOAD_KEY, String(now));
    return win.sessionStorage.getItem(RELOAD_KEY) === String(now);
  } catch {
    return false;
  }
}

/**
 * Reloads the page when `shouldReload` allows it and the time was stored and read back; true if it
 * did. Storage that fails never reloads, so a blocked sessionStorage cannot loop.
 */
/** Windows already reloading: a second boundary hitting the same missing chunk waits for that reload. */
const reloading = new WeakSet<object>();

/** Whether reloadOnce already started a reload of this window. */
export function reloadPending(win: ReloadWindow): boolean {
  return reloading.has(win);
}

export function reloadOnce(win: ReloadWindow, now: number = Date.now()): boolean {
  if (!shouldReload(readReloadAt(win), now)) return false;
  if (!writeReloadAt(win, now)) return false;
  reloading.add(win);
  win.location.reload();
  return true;
}
