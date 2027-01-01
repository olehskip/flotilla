import { readStored, writeStored } from './storage';
import { subscriptions } from '../ui/board/subscriptions';
import { useSyncExternalStore } from 'react';
import { handleUnauthorized } from '../api/http';
import { MAX_RECENT } from './quickSwitch';
import {
  ACTIVE_TAB_KEY,
  MAX_CLOSED,
  isTabRoute,
  overviewUrl,
  paneTabs,
  routeKey,
} from './tabRoutes';

/** Debounce window before batching local UI state changes into one `PUT /api/ui-state`. */
export const UI_STATE_DEBOUNCE_MS = 300;
const RETRY_BASE_MS = 500;
const RETRY_MAX_MS = 15_000;
const REQUEST_TIMEOUT_MS = 10_000;
const MAX_CONFLICT_RETRIES = 8;
type SharedClosedTab = { url: string; from: string | null };
type SharedTab = SharedClosedTab & { id: string; pinned: boolean };

/** Shared open tabs and recently closed history synced across browsers and devices. */
export type SharedTabsState = {
  tabs: SharedTab[];
  closed: SharedClosedTab[];
};

type SharedPaneTab = (typeof paneTabs)[number];
/** Per-session grid pane view configuration shared across devices. */
export type SharedPaneState = {
  tab: SharedPaneTab;
  strips: { doing: boolean; notes: boolean };
  collapsed?: boolean;
};

/**
 * Whole-board shared UI state mirrored on `flotilla serve` under `/api/ui-state`. `tabs` is the
 * tab list of builds that keep pages in tabs: this build only reads it, once, to seed
 * `session_tabs`, and never writes it.
 */
export type SharedUiState = {
  tabs: SharedTabsState;
  session_tabs: SharedTabsState;
  recent_sessions: string[];
  thinking: 'off' | 'short' | 'full';
  chat_visibility: Partial<Omit<ChatVisibility, 'thinking'>> & {
    sessions?: Record<string, Partial<ChatVisibility>>;
  };
  sessions_sort: string | null;
  session_details: boolean;
  panes: Record<string, SharedPaneState>;
  workspace_blocks: Record<string, boolean>;
  starred_layout: 'cards' | 'rows';
  starred_density: 'comfortable' | 'compact';
  starred_seen: Record<string, number>;
};

export type ChatVisibility = {
  thinking: SharedUiState['thinking'];
  delegates: boolean;
  tools: boolean;
};

type Key = keyof SharedUiState;
type UiOp<K extends Key> = (current: SharedUiState[K] | undefined) => SharedUiState[K] | undefined;

/** Payload returned by `GET /api/ui-state`. */
export type UiStateResponse = {
  state: Partial<SharedUiState>;
  revs?: Partial<Record<Key, number>>;
};

type State = UiStateResponse['state'];

type Revs = Partial<Record<Key, number>>;
type Batch = Partial<{ [K in Key]: UiOp<K>[] }>;
type Seed = { snapshot: State; extra: UiOp<'session_tabs'>[] };

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a))
    return Array.isArray(b) && a.length === b.length && a.every((v, i) => deepEqual(v, b[i]));
  if (!isPlainObject(a) || !isPlainObject(b)) return false;
  const keys = Object.keys(a);
  return (
    keys.length === Object.keys(b).length &&
    keys.every((k) => Object.hasOwn(b, k) && deepEqual(a[k], b[k]))
  );
}

function address(value: unknown) {
  return typeof value === 'string' && value.startsWith('/') ? overviewUrl(value) : null;
}

// A legacy page can still be this browser's active address, but never a shared tab.
function legacyTabs(raw: unknown): SharedTabsState | undefined {
  if (!isPlainObject(raw) || !Array.isArray(raw.tabs)) return;
  const ids = new Map<string, string>();
  const routes = new Map<string, SharedTab>();
  for (const item of raw.tabs) {
    if (!isPlainObject(item)) continue;
    const { id } = item;
    const url = address(item.url);
    if (!url || typeof id !== 'string' || !id || ids.has(id)) continue;
    if (!isTabRoute(url)) {
      ids.set(id, url);
      continue;
    }
    const key = routeKey(url);
    const prev = routes.get(key);
    if (!prev || (!prev.pinned && item.pinned))
      routes.set(key, { id, url, pinned: !!item.pinned, from: address(item.from) });
    ids.set(id, routes.get(key)!.id);
  }
  if (!routes.size) return;
  const closed: SharedClosedTab[] = [];
  for (const item of Array.isArray(raw.closed) ? raw.closed : []) {
    if (!isPlainObject(item)) continue;
    const url = address(item.url);
    if (!url || !isTabRoute(url) || routes.has(routeKey(url))) continue;
    closed.push({ url, from: address(item.from) });
    if (closed.length === MAX_CLOSED) break;
  }
  const active = typeof raw.active === 'string' && ids.get(raw.active);
  if (active && readStored(ACTIVE_TAB_KEY) == null) writeStored(ACTIVE_TAB_KEY, active);
  return { tabs: [...routes.values()], closed };
}

function choice<T extends string>(...values: T[]) {
  return (value: unknown) => values.find((v) => v === value);
}
const paneTab = choice(...paneTabs);
function json<T>(name: string, parse: (value: unknown) => T | undefined) {
  return { name, read: (raw: string) => parse(JSON.parse(raw)) };
}
function record<T>(name: string, parse: (entry: unknown) => T | undefined) {
  return json(name, (raw) => {
    if (!isPlainObject(raw)) return;
    const result: Record<string, T> = {};
    for (const [key, value] of Object.entries(raw)) {
      const entry = parse(value);
      if (entry !== undefined) result[key] = entry;
    }
    return result;
  });
}
type Schema = {
  [K in Key]: { name: string; read: (raw: string) => SharedUiState[K] | undefined } | null;
};
const UI_STATE_SCHEMA: Schema = {
  tabs: null, // Read-only fallback for older builds.
  session_tabs: json('tabs', legacyTabs),
  recent_sessions: json('recent-sessions', (raw) =>
    Array.isArray(raw)
      ? raw.filter((v) => typeof v === 'string' && v).slice(0, MAX_RECENT)
      : undefined,
  ),
  thinking: { name: 'thinking', read: choice('off', 'short', 'full') },
  chat_visibility: null,
  sessions_sort: {
    name: 'sessions-sort',
    read: (raw) => {
      const value = raw.trim();
      return value && value.length <= 64 ? value : undefined;
    },
  },
  session_details: {
    name: 'session-details',
    read: (raw) => (raw === '1' ? true : raw === '0' ? false : undefined),
  },
  panes: record('panes', (entry) => {
    if (!isPlainObject(entry)) return;
    const tab = paneTab(entry.tab);
    if (!tab) return;
    const strips = isPlainObject(entry.strips) ? entry.strips : {};
    return {
      tab,
      strips: { doing: !!strips.doing, notes: !!strips.notes },
      collapsed: !!entry.collapsed,
    };
  }),
  workspace_blocks: record('workspace-blocks', (v) => (typeof v === 'boolean' ? v : undefined)),
  starred_layout: { name: 'starred.layout', read: choice('cards', 'rows') },
  starred_density: { name: 'starred.density', read: choice('comfortable', 'compact') },
  starred_seen: record('starred.seen', (v) =>
    typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : undefined,
  ),
};
const keys = Object.keys(UI_STATE_SCHEMA) as Key[];
const present = (obj: State | Batch) =>
  keys.filter((k) => Object.hasOwn(obj, k) && obj[k] !== undefined);

function legacyState(): State {
  const state: State = {};
  for (const key of keys) {
    const field = UI_STATE_SCHEMA[key];
    if (!field) continue;
    const raw = readStored('flotilla.' + field.name);
    if (raw == null) continue;
    try {
      const value = field.read(raw);
      if (value !== undefined) state[key] = value as never;
    } catch {
      /* Skip corrupt legacy JSON independently. */
    }
  }
  return state;
}
const server: State = {},
  shared: State = {},
  revs: Revs = {},
  epochs: Revs = {};
const pending: Batch = {},
  flight: Batch = {};
let seed: Seed | null = null;
let hydrated = false;
let needsRefresh = false;
let suppressSchedule = false;
let flushTimer: ReturnType<typeof setTimeout> | null = null;
let flushQueue: Promise<void> | null = null;
let retryAttempt = 0;
let conflictRetries = 0;

const keyListeners = new Map(keys.map((key) => [key, subscriptions()]));
const hydratedListeners = subscriptions();
const saveFailureListeners = subscriptions();

class UiStateHttpError extends Error {
  readonly status: number;
  constructor({ status, statusText }: Response) {
    super(`${status} ${statusText}`.trim());
    this.status = status;
  }
}
async function requestState(init: RequestInit) {
  const response = await fetch('/api/ui-state', {
    ...init,
    credentials: 'same-origin',
    headers: { Accept: 'application/json', ...init.headers },
  });
  if (response.status === 401) {
    handleUnauthorized(response, (await response.json?.().catch(() => null)) ?? null);
    throw new UiStateHttpError(response);
  }
  const conflict = init.method === 'PUT' && response.status === 409;
  if (!response.ok && !conflict) throw new UiStateHttpError(response);
  const body: UiStateResponse = await response.json();
  return { conflict, body };
}

/** Fetch the current shared UI state and per-key revisions from `serve`. */
export async function fetchUiState(signal?: AbortSignal): Promise<UiStateResponse> {
  return (await requestState({ signal })).body;
}

const timeout = () => globalThis.AbortSignal?.timeout?.(REQUEST_TIMEOUT_MS);
export function subscribeUiStateKey(key: Key, listener: () => void) {
  return keyListeners.get(key)!.subscribe(listener);
}
export const subscribeUiStateHydrated = hydratedListeners.subscribe;
export const subscribeUiStateSaveFailures = saveFailureListeners.subscribe;
function notify(key: Key) {
  keyListeners.get(key)!.notify();
}
export function snapshotUiStateEpochs(): Revs {
  return { ...epochs };
}
export function isUiStateHydrated() {
  return hydrated;
}
export function useUiStateHydrated() {
  return useSyncExternalStore(subscribeUiStateHydrated, isUiStateHydrated);
}
export function getSharedValue<K extends Key>(key: K) {
  return shared[key];
}

function applyOps<K extends Key>(value: SharedUiState[K] | undefined, ops?: UiOp<K>[]) {
  for (const op of ops ?? []) {
    const next = op(value);
    if (next !== undefined) value = next;
  }
  return value;
}
function effective<K extends Key>(key: K) {
  return applyOps<K>(applyOps<K>(server[key], flight[key]), pending[key]);
}
function publish(key: Key, value = effective(key), replaceEqual = false) {
  const changed = !deepEqual(shared[key], value);
  if (!changed && !replaceEqual) return false;
  if (value === undefined) delete shared[key];
  else shared[key] = value as never;
  return changed;
}

function copyKey<T extends State | Revs, K extends Key>(target: T, source: T, key: K) {
  if (Object.hasOwn(source, key) && source[key] !== undefined) target[key] = source[key];
  else delete target[key];
}

// GETs can race edits and PUTs. A PUT response always takes precedence.
function snapshot(state: State, incoming: Revs, before?: Revs, force: Key[] = []) {
  const changed: Key[] = [];
  for (const key of keys) {
    if (!force.includes(key)) {
      if (flight[key]?.length || (before && (before[key] ?? 0) !== (epochs[key] ?? 0))) continue;
      if ((incoming[key] ?? 0) < (revs[key] ?? 0)) continue;
    }
    copyKey(server, state, key);
    copyKey(revs, incoming, key);
    if (publish(key)) changed.push(key);
  }
  changed.forEach(notify);
}
function bump(key: Key) {
  epochs[key] = (epochs[key] ?? 0) + 1;
}
function schedule(delay = UI_STATE_DEBOUNCE_MS) {
  if (flushTimer !== null) clearTimeout(flushTimer);
  flushTimer = setTimeout(() => {
    flushTimer = null;
    void flushUiState();
  }, delay);
}
function retry() {
  schedule(Math.min(RETRY_BASE_MS * 2 ** retryAttempt++, RETRY_MAX_MS));
}
export function updateSharedValue<K extends Key>(key: K, transform: UiOp<K>): void {
  const next = transform(effective(key));
  const unchanged =
    hydrated && !flight[key] && !pending[key] && next !== undefined && deepEqual(next, server[key]);
  if (!unchanged) {
    pending[key] = [...(pending[key] ?? []), transform] as never;
    bump(key);
  }
  if (next !== undefined && publish(key, next, !unchanged)) notify(key);
  if (!unchanged && hydrated && !suppressSchedule) schedule();
}
export function setSharedValue<K extends Key>(key: K, value: SharedUiState[K]): void {
  updateSharedValue(key, () => value);
}
async function refreshFromServer() {
  const before = snapshotUiStateEpochs();
  try {
    const data = await fetchUiState(timeout());
    applyRemoteUiState(data.state ?? {}, before, data.revs);
    return true;
  } catch {
    return false;
  }
}
function take(selected = keys) {
  const batch: Batch = {};
  for (const key of selected)
    if (pending[key]?.length) {
      batch[key] = pending[key] as never;
      delete pending[key];
    }
  return batch;
}
function restore(batch: Batch) {
  for (const key of present(batch)) {
    const ops = batch[key];
    if (!ops?.length) continue;
    pending[key] = [...ops, ...(pending[key] ?? [])] as never;
    bump(key);
  }
}
async function send(batch: Batch, meta?: Seed, keepalive?: boolean) {
  while (true) {
    const payload: State = {},
      base: Revs = {};
    const batchKeys = present(batch);
    for (const key of batchKeys) {
      const value = applyOps(server[key], batch[key] as UiOp<Key>[]);
      if (value === undefined || (!meta && deepEqual(value, server[key]))) continue;
      payload[key] = value as never;
      base[key] = revs[key] ?? 0;
    }
    const sent = present(payload);
    if (!sent.length) {
      if (meta) seed = null;
      return;
    }
    for (const key of sent) flight[key] = batch[key] as never;
    const clear = () => {
      for (const key of sent) delete flight[key];
    };
    let result;
    try {
      result = await requestState({
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ state: payload, base_revs: base, seed: meta ? true : undefined }),
        keepalive,
        signal: timeout(),
      });
    } catch (error) {
      clear();
      if (error instanceof UiStateHttpError && error.status >= 400 && error.status < 500) {
        if (meta) seed = null;
        for (const key of batchKeys) if (publish(key)) notify(key);
        saveFailureListeners.notify();
      } else {
        restore(batch);
        if (!keepalive) retry();
      }
      return;
    }
    clear();
    const { conflict, body } = result;
    const state = body.state ?? {};
    const seeded = meta?.snapshot;
    const rejected =
      seeded &&
      !conflict &&
      keys.some((key) => (key in seeded ? !deepEqual(state[key], seeded[key]) : key in state));
    if (conflict) restore(batch);
    else {
      retryAttempt = conflictRetries = 0;
      if (meta) seed = null;
      // When another browser won the seed, only replay actual tab edits.
      if (meta && rejected) restore({ session_tabs: meta.extra });
    }
    snapshot(state, body.revs ?? {}, undefined, keys);
    if (!conflict && !rejected) {
      if (present(pending).length) schedule();
      return;
    }
    if (keepalive) return;
    if (conflict) {
      if (conflictRetries >= MAX_CONFLICT_RETRIES) return retry();
      conflictRetries++;
    }
    batch = take();
    meta = undefined;
    if (!present(batch).length) return;
  }
}
function enqueueFlushTask(task: () => Promise<void>): Promise<void> {
  const safe = (flushQueue ? flushQueue.then(task) : task()).catch(() => {});
  const tracked = safe.finally(() => {
    if (flushQueue === tracked) flushQueue = null;
  });
  flushQueue = tracked;
  return safe;
}
function hydrateEmpty() {
  const local = legacyState();
  const changed: Key[] = [];
  for (const key of present(local)) {
    if (key !== 'session_tabs' && pending[key]?.length) {
      delete local[key];
      continue;
    }
    const value =
      key === 'session_tabs' ? applyOps(local.session_tabs, pending.session_tabs) : local[key];
    if (publish(key, value)) changed.push(key);
  }
  hydrated = suppressSchedule = true;
  try {
    changed.forEach(notify);
    hydratedListeners.notify();
  } finally {
    suppressSchedule = false;
  }
  // Synchronous hydration edits supersede legacy values. Tabs compose with the direct URL.
  const batch: Batch = {},
    snapshot: State = {};
  for (const key of present(local)) {
    if (key === 'session_tabs' || pending[key]?.length) continue;
    const value = local[key];
    snapshot[key] = value as never;
    batch[key] = [() => value] as never;
  }
  const extra = pending.session_tabs ?? [];
  const ops = local.session_tabs ? [() => local.session_tabs, ...extra] : extra;
  const tabs = applyOps<'session_tabs'>(undefined, ops);
  if (tabs !== undefined) {
    batch.session_tabs = ops;
    snapshot.session_tabs = tabs;
    if (publish('session_tabs', tabs)) notify('session_tabs');
  }
  delete pending.session_tabs;
  if (present(batch).length) {
    const meta = { snapshot, extra };
    seed = meta;
    void enqueueFlushTask(() => send(batch, meta));
  }
  if (present(pending).length) schedule();
}
export function applyRemoteUiState(remote: State, before?: Revs, remoteRevs: Revs = {}): void {
  needsRefresh = false;
  const first = !hydrated;
  const populated = present(remote).length > 0;
  if (first && !populated) return hydrateEmpty();
  hydrated = true;
  let force: Key[] = [];
  if (seed && populated) {
    force = present(seed.snapshot);
    for (const key of force) delete pending[key];
    restore({ session_tabs: seed.extra });
    seed = null;
  }
  snapshot(remote, remoteRevs, before, force);
  if (first) hydratedListeners.notify();
  if (!flushQueue && flushTimer === null && keys.some((k) => pending[k] || flight[k])) schedule();
}
export function flushUiState(opts?: { keepalive?: boolean }): Promise<void> {
  if (flushTimer !== null) clearTimeout(flushTimer);
  flushTimer = null;
  if (!hydrated) return flushQueue ?? Promise.resolve();
  return enqueueFlushTask(async () => {
    if (needsRefresh && !opts?.keepalive && !(await refreshFromServer())) return retry();
    if (seed) {
      const batch = take(present(seed.snapshot));
      if (present(batch).length) return send(batch, seed, opts?.keepalive);
      seed = null;
    }
    return send(take(), undefined, opts?.keepalive);
  });
}
function flushOnHide() {
  if (hydrated) void flushUiState({ keepalive: true });
}
globalThis.window?.addEventListener('pagehide', flushOnHide);

globalThis.document?.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') {
    flushOnHide();
    needsRefresh = true;
  } else if (document.visibilityState === 'visible' && needsRefresh && hydrated) {
    void refreshFromServer();
  }
});
