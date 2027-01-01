import { arrayMove } from '@dnd-kit/sortable';
import { readStored, writeStored } from './storage';
import { subscriptions } from '../ui/board/subscriptions';
import { usePopupsOpen, type TableQueryUrlAdapter } from '#board-ui';
import { createContext, useContext, useMemo, useSyncExternalStore } from 'react';
import { renameRecent } from './quickSwitch';
import {
  ACTIVE_TAB_KEY,
  MAX_CLOSED,
  artifactTabId,
  browserAddress,
  isTabRoute,
  overviewUrl,
  pathOf,
  routeKey,
  searchOf,
} from './tabRoutes';
import {
  getSharedValue,
  isUiStateHydrated,
  subscribeUiStateHydrated,
  subscribeUiStateKey,
  updateSharedValue,
  type SharedTabsState,
} from './uiState';

export { pathOf, routeKey, searchOf };
type ClosedTab = SharedTabsState['closed'][number];
type SharedTab = SharedTabsState['tabs'][number];
type HistoryMode = 'push' | 'replace';
// Selection, pages and scroll stay local to the browser.
export type Tab = SharedTab & { used: number; scroll: number };
export type Page = { id: string; url: string; scroll: number };
export type TabsState = {
  tabs: Tab[];
  active: string | null;
  closed: ClosedTab[];
  pages: Page[];
  page: string;
};

export const MAX_TABS = 15;
const SESSIONS_LIST = '/sessions';

let sequence = 0;
const newId = () => `t${Date.now().toString(36)}${(sequence++).toString(36)}`;
const hashOf = (url: string) => url.match(/#.*$/)?.[0] ?? '';
const phonePageScroller = () =>
  globalThis.document?.querySelector?.<HTMLElement>('.flotilla-shell-phone > .flotilla-page');
const viewScroll = () => phonePageScroller()?.scrollTop ?? globalThis.window?.scrollY ?? 0;
const pageId = (url: string) => `page:${routeKey(url)}`;

const pageUrl = (url: string) => (pathOf(url) === '/' ? `${SESSIONS_LIST}${url.slice(1)}` : url);
function byId<T extends { id: string }>(items: T[], id: string | null) {
  return items.find((item) => item.id === id);
}
function patch<T extends { id: string }>(items: T[], id: string, updates: Partial<T>) {
  return items.map((item) => (item.id === id ? { ...item, ...updates } : item));
}
function route<T extends ClosedTab & { id?: string }>(items: T[], key: string, except?: string) {
  return items.find((item) => (!except || item.id !== except) && routeKey(item.url) === key);
}
const readActiveId = () => readStored(ACTIVE_TAB_KEY) || null;

const scrolls = new Map<string, number>();
const usedTimes = new Map<string, number>();
const home = { id: pageId(SESSIONS_LIST), url: SESSIONS_LIST, scroll: 0 };
let state: TabsState = { tabs: [], active: null, closed: [], pages: [home], page: home.id };
let initialHandled = false;
type Focus = { activeId?: string; focusRoute?: string; history?: HistoryMode };
function focusTab(activeId: string, focusRoute?: string) {
  return { activeId, focusRoute, usedIds: [activeId] };
}
let pendingFocus: Focus = {};
const { subscribe, notify } = subscriptions();

// Capture initial direct URL without calling replaceState/commit before uiState hydrates.
const initialUrl = overviewUrl(browserAddress());
// Start on a direct page without mounting Sessions while shared tabs load.
if (initialUrl && !isTabRoute(initialUrl)) state = withSlotPage(state, initialUrl);
const activeTab = (from = state) => byId(from.tabs, from.active);
const slotPage = (from = state) => byId(from.pages, from.page) ?? from.pages[0];
export function currentUrl(from: TabsState) {
  return activeTab(from)?.url ?? slotPage(from).url;
}

function withSlotPage(from: TabsState, raw: string, keepQuery = false): TabsState {
  const url = pageUrl(raw),
    id = pageId(url);
  const known = byId(from.pages, id);
  if (!known) return { ...from, pages: [...from.pages, { id, url, scroll: 0 }], page: id };
  const keep = url === known.url || (keepQuery && url === pathOf(known.url));
  return { ...from, page: id, pages: keep ? from.pages : patch(from.pages, id, { url }) };
}
function withLeavingScroll() {
  const scroll = viewScroll();
  if (state.active === null) return { ...state, pages: patch(state.pages, state.page, { scroll }) };
  return { ...state, tabs: patch(state.tabs, state.active, { scroll }) };
}
function rememberTabMetrics() {
  for (const { id, scroll, used } of state.tabs) {
    scrolls.set(id, scroll);
    usedTimes.set(id, used);
  }
}

function syncBrowserUrl(url: string, history: HistoryMode = 'replace'): void {
  const browser = globalThis.window?.history;
  if (!browser || !url || url === browserAddress()) return;
  const write = (history === 'push' && browser.pushState) || browser.replaceState;
  if (!write) return;
  write.call(browser, null, '', url);
  if (typeof Event === 'function') window.dispatchEvent?.(new Event('flotilla:urlchange'));
}

function commitLocal(next: TabsState, history: HistoryMode = 'replace'): void {
  state = next;
  rememberTabMetrics();
  writeStored(ACTIVE_TAB_KEY, next.active ?? slotPage(next).url);
  syncBrowserUrl(currentUrl(next), history);
  notify();
}

let scrollRestore = 0;

function restoreScroll(scroll: number): void {
  const restore = ++scrollRestore;
  globalThis.requestAnimationFrame?.(() => {
    if (restore !== scrollRestore) return;
    const scroller = phonePageScroller();
    if (scroller) scroller.scrollTop = scroll;
    else window.scrollTo?.(0, scroll);
  });
}

function showPage(rawUrl: string, history: HistoryMode, keepQuery = true): void {
  const sameView = state.active === null && state.page === pageId(pageUrl(rawUrl));
  const next = withSlotPage(withLeavingScroll(), rawUrl, keepQuery);
  commitLocal({ ...next, active: null }, history);
  if (!sameView) restoreScroll(slotPage(next).scroll);
}

const closedWithout = (closed: ClosedTab[], key: string): ClosedTab[] =>
  closed.filter((item) => routeKey(item.url) !== key);

const pinnedFirst = (tabs: SharedTab[]) =>
  tabs.sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned));

function cappedShared(tabs: SharedTab[], keep: (string | null)[]): SharedTab[] {
  let rest = tabs;
  while (rest.length > MAX_TABS) {
    const candidates = rest.filter((item) => !item.pinned && !keep.includes(item.id));
    if (!candidates.length) break;
    const oldest = candidates.reduce((a, b) =>
      (usedTimes.get(a.id) ?? 0) <= (usedTimes.get(b.id) ?? 0) ? a : b,
    );
    rest = rest.filter((item) => item.id !== oldest.id);
  }
  return rest;
}
function filterTabs(base: SharedTabsState, keep: (url: string) => boolean) {
  const tabs = base.tabs.filter((item) => keep(item.url));
  const closed = base.closed.filter((item) => keep(item.url));
  if (tabs.length === base.tabs.length && closed.length === base.closed.length) return null;
  return { tabs, closed };
}

function mapAddresses<T extends ClosedTab>(item: T, map: (url: string) => string) {
  return { ...item, url: map(item.url), from: item.from ? map(item.from) : null };
}
function normalizeRemoteTabs(remote: SharedTabsState) {
  const seenIds = new Set<string>();
  const tabs: Tab[] = [];
  const dropped = new Map<string, string>();
  const now = Date.now();
  for (const item of remote.tabs) {
    if (!item.id || seenIds.has(item.id)) continue;
    seenIds.add(item.id);
    const { id, url, from } = mapAddresses(item, overviewUrl);
    if (!isTabRoute(url)) {
      dropped.set(id, url);
      continue;
    }
    const used = usedTimes.get(id) ?? now;
    usedTimes.set(id, used);
    tabs.push({ id, url, from, pinned: !!item.pinned, used, scroll: scrolls.get(id) ?? 0 });
  }
  const closed: ClosedTab[] = remote.closed
    .map(({ url, from }) => mapAddresses({ url, from }, overviewUrl))
    .filter((item) => isTabRoute(item.url))
    .slice(0, MAX_CLOSED);
  return { tabs, closed, dropped };
}

function sharedTabs(): SharedTabsState | undefined {
  return getSharedValue('session_tabs') ?? getSharedValue('tabs');
}
// A bare path preserves a reused tab's query. Explicit history and active-tab moves use the exact URL.
function visit(base: SharedTabsState, url: string, id?: string) {
  const key = routeKey(url);
  const hit = id ? byId(base.tabs, id) : route(base.tabs, key);
  if (!hit) return null;
  const keep = hit.url === url || (!id && url === pathOf(hit.url));
  const closed = closedWithout(base.closed, key);
  if (keep && closed.length === base.closed.length) return null;
  return { tabs: keep ? base.tabs : patch(base.tabs, hit.id, { url }), closed };
}
function focusLocal(id: string, history: HistoryMode, used: number) {
  const left = withLeavingScroll();
  commitLocal({ ...left, tabs: patch(left.tabs, id, { used }), active: id }, history);
}

// Keep focus and history local while the shared transform replays against newer snapshots.
function mutateTabs(
  transform: (base: SharedTabsState) => SharedTabsState | null,
  opts: Focus & { usedIds?: string[]; scrollId?: string; scrollValue?: number } = {},
): void {
  const now = Date.now();
  for (const id of opts.usedIds ?? []) usedTimes.set(id, now);
  if (opts.scrollId !== undefined) scrolls.set(opts.scrollId, opts.scrollValue ?? 0);
  pendingFocus = opts;

  const fallbackBase = {
    tabs: state.tabs.map(({ id, url, pinned, from }) => ({ id, url, pinned, from })),
    closed: state.closed,
  };
  let appliedLocally = false;

  updateSharedValue('session_tabs', (current) => {
    const old = current === undefined ? getSharedValue('tabs') : undefined;
    const raw = current ?? old ?? fallbackBase;
    const base = filterTabs(raw, isTabRoute) ?? raw;
    const next = transform(base) ?? (base === raw && old === undefined ? null : base);
    if (!next) return current;
    appliedLocally = true;
    return next;
  });

  if (!appliedLocally) {
    const focus = opts.activeId ?? (opts.focusRoute && route(state.tabs, opts.focusRoute)?.id);
    if (focus && focus !== state.active && byId(state.tabs, focus))
      focusLocal(focus, opts.history ?? 'replace', now);
  }
  pendingFocus = {};
}
function applyInitialUrl(base: TabsState) {
  initialHandled = true;
  if (!initialUrl || pathOf(initialUrl) === '/') return commitLocal(base);
  if (!isTabRoute(initialUrl))
    return commitLocal({ ...withSlotPage(base, initialUrl), active: null });
  const hit = route(base.tabs, routeKey(initialUrl));
  if (hit && !visit(base, initialUrl)) return commitLocal({ ...base, active: hit.id });
  state = base;
  if (!hit) return openNew(initialUrl, 'initial');
  mutateTabs((current) => visit(current, initialUrl), focusTab(hit.id));
}
function withStoredPage(base: TabsState, stored: string | null): TabsState {
  return stored?.startsWith('/') ? withSlotPage(base, stored) : base;
}

// Before session_tabs is saved, migrate the old list and move its active page into the slot.
function reconcileRemoteTabs(): void {
  const remote = sharedTabs();
  if (!remote) return commitLocal({ ...state, tabs: [], closed: [], active: null });
  const { activeId, focusRoute, history } = pendingFocus;
  const leaving = activeTab();
  const prevIndex = leaving ? state.tabs.indexOf(leaving) : -1;
  const prevRoute = focusRoute ?? (initialHandled && leaving ? routeKey(leaving.url) : null);
  const { tabs, closed, dropped } = normalizeRemoteTabs(remote);
  const stored = initialHandled ? null : readActiveId();
  let base = withStoredPage(state, stored);
  let preferred =
    activeId ?? (initialHandled ? state.active : stored && !stored.startsWith('/') ? stored : null);
  const droppedUrl = preferred ? dropped.get(preferred) : undefined;
  if (droppedUrl) {
    base = withSlotPage(base, droppedUrl, false);
    preferred = null;
  }
  // Follow the same tab, its replacement at the same route, or finally its neighbour.
  const active =
    preferred === null && !focusRoute
      ? null
      : (byId(tabs, preferred)?.id ??
        (prevRoute ? route(tabs, prevRoute)?.id : undefined) ??
        tabs[Math.min(prevIndex, tabs.length - 1)]?.id ??
        null);
  const next: TabsState = { ...base, tabs, active, closed };
  if (!initialHandled && isUiStateHydrated()) applyInitialUrl(next);
  else commitLocal(next, history);
  const unsaved = getSharedValue('session_tabs') === undefined;
  if ((unsaved || filterTabs(remote, isTabRoute)) && isUiStateHydrated()) mutateTabs(() => null);
}

function reconcileOldTabs(): void {
  if (getSharedValue('session_tabs') === undefined) reconcileRemoteTabs();
}

function handleHydrated(): void {
  if (!isUiStateHydrated() || initialHandled) return;
  if (sharedTabs()) reconcileRemoteTabs();
  else applyInitialUrl(withStoredPage(state, readActiveId()));
}
export function activate(id: string): void {
  const target = byId(state.tabs, id);
  if (id === state.active || !target) return;
  focusLocal(id, state.active === null ? 'push' : 'replace', Date.now());
  restoreScroll(target.scroll);
}

// Recheck route and pin status on every replay, including after a conflict.
function openNew(url: string, mode: 'initial' | 'pop' | 'background' | 'add' | 'reuse') {
  const current = activeTab(),
    anchorId = current?.id ?? null;
  const fallback = currentUrl(state),
    id = newId(),
    key = routeKey(url);
  const initial = mode === 'initial',
    reuse = mode === 'reuse',
    show = mode !== 'background';
  const scroll = initial || reuse ? 0 : viewScroll();
  if (!initial && !current) state = withLeavingScroll();
  mutateTabs(
    (base) => {
      if (route(base.tabs, key)) return visit(base, url) ?? (initial ? base : null);
      const anchor = byId(base.tabs, anchorId);
      if (reuse && !anchor) return null;
      const reopened = mode === 'pop' && route(base.closed, key);
      const from = initial ? null : reopened ? reopened.from : (anchor?.url ?? fallback);
      const added = { id, url, from, pinned: false };
      const closed = closedWithout(base.closed, key);
      if (reuse && anchor && !anchor.pinned)
        return { tabs: patch(base.tabs, anchor.id, { url, from }), closed };
      const tabs = [...base.tabs];
      tabs.splice(anchor ? tabs.indexOf(anchor) + 1 : tabs.length, 0, added);
      return { tabs: cappedShared(tabs, [id, anchorId]), closed };
    },
    {
      activeId: reuse ? current!.id : show ? id : undefined,
      focusRoute: show && !initial ? key : undefined,
      history: reuse || mode === 'add' ? 'push' : 'replace',
      usedIds: anchorId ? [id, anchorId] : [id],
      scrollId: !initial && current ? current.id : undefined,
      scrollValue: scroll,
    },
  );
  if (show && !initial) {
    if (phonePageScroller()) return restoreScroll(0);
    scrollRestore++;
    globalThis.window?.scrollTo?.(0, 0);
  }
}
export function openUrl(
  rawUrl: string,
  { background = false, fresh = false }: { background?: boolean; fresh?: boolean } = {},
): void {
  const url = overviewUrl(rawUrl);
  if (!isTabRoute(url)) {
    if (background) globalThis.window?.open?.(url, '_blank', 'noopener');
    else showPage(url, 'push');
    return;
  }
  const current = activeTab();
  const key = routeKey(url);

  const same = current && routeKey(current.url) === key;
  const hit = same && !background ? current : route(state.tabs, key);
  if (!hit) {
    const reuse = !fresh && current && !current.pinned;
    return openNew(url, background ? 'background' : reuse ? 'reuse' : 'add');
  }
  if (background) {
    if (artifactTabId(url) && url !== hit.url) mutateTabs((base) => visit(base, url));
    return;
  }
  const exact = same ? hit.id : undefined;
  if (!visit(state, url, exact)) return activate(hit.id);
  if (!same) {
    state = withLeavingScroll();
    rememberTabMetrics();
  }
  const reset = pathOf(url) !== pathOf(hit.url);
  mutateTabs((base) => visit(base, url, exact), {
    ...focusTab(hit.id, same ? undefined : key),
    history: same || !current ? 'push' : 'replace',
    scrollId: reset ? hit.id : undefined,
  });
  if (reset || !same) restoreScroll(reset ? 0 : hit.scroll);
}
export function openTabs(urls: string[]): void {
  const keys = new Set(urls.map(routeKey));
  const used = Date.now();
  // Reused tabs count as just used so the limit does not close them for the new ones.
  for (const item of state.tabs) {
    if (keys.has(routeKey(item.url))) usedTimes.set(item.id, used);
  }
  const ordered = state.active === null ? urls : [...urls].reverse();
  for (const url of ordered) openUrl(url, { background: true });
  openUrl(urls[0]);
}
function rewrite(base: SharedTabsState, id: string, change: (url: string) => string) {
  const target = byId(base.tabs, id);
  if (!target) return null;
  const url = change(target.url);
  return url === target.url ? null : { ...base, tabs: patch(base.tabs, id, { url }) };
}
export function replaceActive(rawUrl: string): void {
  const url = overviewUrl(rawUrl),
    current = activeTab();
  if (isTabRoute(url)) {
    if (!current) return openUrl(url);
    return mutateTabs((base) => rewrite(base, current.id, () => url), { activeId: current.id });
  }
  showPage(url, 'replace', false);
  if (current && !current.pinned)
    mutateTabs((base) =>
      byId(base.tabs, current.id)
        ? { ...base, tabs: base.tabs.filter((t) => t.id !== current.id) }
        : null,
    );
}
export function renameSessionUrl(url: string, oldName: string, newName: string): string {
  const path = pathOf(url);
  const search = searchOf(url);
  const hash = hashOf(url);
  const parts = path.split('/').slice(1);
  if (parts[0] === 'sessions' && parts[1]) {
    let changed = false;
    const indexes = parts[2] === 'agents' && parts[3] ? [1, 3] : [1];
    for (const index of indexes) {
      if (decodeURIComponent(parts[index]) !== oldName) continue;
      parts[index] = encodeURIComponent(newName);
      changed = true;
    }
    if (changed) return `/${parts.join('/')}${search ? '?' + search : ''}${hash}`;
  }
  if (parts[0] === 'grid' && search) {
    const params = new URLSearchParams(search);
    const names = params.get('s')?.split(',') ?? [];
    if (names.includes(oldName)) {
      params.set('s', names.map((name) => (name === oldName ? newName : name)).join(','));
      return `${path}?${params}${hash}`;
    }
  }
  return url;
}
export function renameSessionTabs(oldName: string, newName: string): void {
  updateSharedValue('recent_sessions', (prev) => prev && renameRecent(prev, oldName, newName));
  mutateTabs((base) => {
    let changed = false;
    const renameUrl = (url: string) => {
      const next = renameSessionUrl(url, oldName, newName);
      if (next !== url) changed = true;
      return next;
    };
    const rename = <T extends ClosedTab>(item: T) => mapAddresses(item, renameUrl);
    const tabs = base.tabs.map(rename),
      closed = base.closed.map(rename);
    return changed ? { tabs, closed } : null;
  });
}
function close(base: SharedTabsState, { id, url, from }: SharedTab) {
  const tabs = base.tabs.filter((t) => t.id !== id);
  return { tabs, closed: [{ url, from }, ...base.closed].slice(0, MAX_CLOSED) };
}
export function closeTab(id: string): void {
  const index = state.tabs.findIndex((item) => item.id === id);
  const closing = state.tabs[index];
  if (!closing || closing.pinned) return;
  scrolls.delete(id);
  const neighbour =
    id === state.active ? (state.tabs[index + 1] ?? state.tabs[index - 1]) : undefined;
  if (id === state.active && !neighbour) showPage(slotPage().url, 'replace');
  mutateTabs(
    (base) => {
      const hit = byId(base.tabs, id);
      return hit && !hit.pinned ? close(base, hit) : null;
    },
    { activeId: neighbour?.id },
  );
}
export function closeWorkspaceTabs(id: string): void {
  const key = routeKey(`/workspaces/${encodeURIComponent(id)}`);
  const ofWorkspace = (url: string) => routeKey(url) === key;
  const shown = activeTab();
  for (const item of state.tabs) if (ofWorkspace(item.url)) scrolls.delete(item.id);
  if (shown && ofWorkspace(shown.url)) showPage('/workspaces', 'replace', false);
  mutateTabs((base) => filterTabs(base, (url) => !ofWorkspace(url)));
}
export function reopenClosed(): void {
  const [last] = state.closed;
  if (!last) return;
  const key = routeKey(last.url);
  const existing = route(state.tabs, key);
  if (!existing) return openNew(last.url, 'add');

  mutateTabs((base) => {
    const closed = closedWithout(base.closed, key);
    if (closed.length === base.closed.length) return null;
    return { tabs: base.tabs, closed };
  }, focusTab(existing.id));
}
export function setPinned(id: string, pinned: boolean): void {
  mutateTabs((base) => {
    const target = byId(base.tabs, id);
    if (!target || target.pinned === pinned) return null;
    return { ...base, tabs: pinnedFirst(patch(base.tabs, id, { pinned })) };
  });
}

export function moveTab(id: string, toIndex: number): void {
  mutateTabs((base) => {
    const index = base.tabs.findIndex((item) => item.id === id);
    if (index < 0) return null;
    const tabs = pinnedFirst(arrayMove(base.tabs, index, Math.max(0, toIndex)));
    return tabs.every((tab, i) => tab.id === base.tabs[i].id) ? null : { ...base, tabs };
  });
}
function setTabSearch(id: string, search: string): void {
  const withSearch = (url: string) => `${pathOf(url)}${search ? `?${search}` : ''}${hashOf(url)}`;
  const page = byId(state.pages, id);
  if (!page) return mutateTabs((base) => rewrite(base, id, withSearch));
  const url = withSearch(page.url);
  if (url !== page.url) commitLocal({ ...state, pages: patch(state.pages, id, { url }) });
}
export function sessionsListUrl(): string {
  return byId(state.pages, home.id)?.url ?? SESSIONS_LIST;
}

// Back/Forward never pushes. A collision closes the leaving tab unless pinned.
function onPopState() {
  const url = overviewUrl(browserAddress());
  if (!isTabRoute(url)) return showPage(url, 'replace', false);
  const key = routeKey(url),
    current = activeTab();
  const hit = route(state.tabs, key, current?.id);
  if (hit) {
    if (current?.pinned) return activate(hit.id);
    if (!current) state = withLeavingScroll();
    mutateTabs(
      (base) => {
        if (!current) return visit(base, url, hit.id);
        if (!byId(base.tabs, hit.id)) return null;
        const leaving = byId(base.tabs, current.id);
        return leaving ? close(base, leaving) : base;
      },
      focusTab(hit.id, current ? key : undefined),
    );
    return restoreScroll(hit.scroll);
  }
  if (!current || (current.pinned && key !== routeKey(current.url))) return openNew(url, 'pop');
  const id = current.id;
  mutateTabs(
    (base) => {
      const target = byId(base.tabs, id);
      if (!target) return null;
      if (route(base.tabs, key, id)) return target.pinned ? null : close(base, target);
      return { tabs: patch(base.tabs, id, { url }), closed: closedWithout(base.closed, key) };
    },
    { activeId: id, focusRoute: key },
  );
}
globalThis.window?.addEventListener?.('popstate', onPopState);

subscribeUiStateKey('session_tabs', reconcileRemoteTabs);
subscribeUiStateKey('tabs', reconcileOldTabs);
subscribeUiStateHydrated(handleHydrated);

export function useTabs(): TabsState {
  return useSyncExternalStore(subscribe, () => state);
}

export type TabView = { id: string; url: string; from: string | null; active: boolean };

export const TabContext = createContext<TabView | null>(null);

export function useTab(): TabView {
  const value = useContext(TabContext);
  if (!value) throw new Error('useTab needs a TabContext above it');
  return value;
}

export function usePageActive(): boolean {
  const popupsOpen = usePopupsOpen();
  return useTab().active && !popupsOpen;
}

export function useTabQueryUrl(): TableQueryUrlAdapter {
  const { id } = useTab();
  return useMemo<TableQueryUrlAdapter>(
    () => ({
      read: () =>
        new URLSearchParams(searchOf((byId(state.tabs, id) ?? byId(state.pages, id))?.url ?? '')),
      write: (params) => setTabSearch(id, params.toString()),
      subscribe,
    }),
    [id],
  );
}
