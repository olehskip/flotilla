// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import { Readable } from 'node:stream';
import type { Connect, ViteDevServer } from 'vite';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { SharedTabsState, SharedUiState, UiStateResponse } from './uiState';

const path = '/api/ui-state';
const request = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>();
const writes = () =>
  request.mock.calls.flatMap(([, init]) =>
    init?.method === 'PUT' ? [JSON.parse(String(init.body))] : [],
  );
let ui: typeof import('./uiState');

// Use the dev API for revision checks, retries and competing writes.
beforeEach(async () => {
  vi.resetModules();
  // Fresh stores register page-lifetime listeners on the same jsdom window.
  const page = vi.spyOn(window, 'addEventListener');
  const doc = vi.spyOn(document, 'addEventListener');
  localStorage.clear();
  sessionStorage.clear();
  history.replaceState(null, '', '/');
  const { mockApi } = await import('../../dev/mock');
  let middleware: Connect.NextHandleFunction;
  const server = {
    middlewares: {
      use(fn: Connect.NextHandleFunction) {
        middleware = fn;
      },
    },
  };
  const configure = mockApi().configureServer!;
  if (typeof configure !== 'function') throw Error('Expected mock middleware');
  await configure.call({} as never, server as unknown as ViteDevServer);
  request.mockReset().mockImplementation(
    (url, init) =>
      new Promise((resolve, reject) => {
        const req = Object.assign(Readable.from(init?.body ? [init.body] : []), {
          url,
          method: init?.method ?? 'GET',
        });
        const res = {
          statusCode: 200,
          setHeader: vi.fn(),
          end(body: string) {
            resolve(new Response(body, { status: this.statusCode }));
          },
        };
        middleware(req as Connect.IncomingMessage, res as never, reject);
      }),
  );
  vi.stubGlobal('fetch', request);
  vi.useFakeTimers();
  ui = await import('./uiState');
  return () => {
    for (const [type, fn] of page.mock.calls)
      if (type === 'pagehide' || type === 'popstate') window.removeEventListener(type, fn);
    for (const [type, fn] of doc.mock.calls)
      if (type === 'visibilitychange') document.removeEventListener(type, fn);
  };
});
afterEach(() => {
  vi.useRealTimers();
});

async function put(state: UiStateResponse['state'], seed = false): Promise<UiStateResponse> {
  const response = await request(path, { method: 'PUT', body: JSON.stringify({ state, seed }) });
  expect(response.status).toBe(200);
  return response.json();
}
async function poll(store = ui) {
  const { state, revs } = await store.fetchUiState();
  store.applyRemoteUiState(state, undefined, revs);
}
const tab = (id: string, url = '/sessions/' + id, pinned = false) => ({
  id,
  url,
  pinned,
  from: null,
});
const pin = tab('pin', '/sessions/pin', true);
const list = (...tabs: SharedTabsState['tabs']): SharedTabsState => ({ tabs, closed: [] });
const urls = (state?: SharedTabsState) => state?.tabs.map((t) => t.url);
const saved = async () => (await ui.fetchUiState()).state;
const local = (key: string, value: unknown) =>
  localStorage.setItem(
    'flotilla.' + key,
    typeof value === 'string' ? value : JSON.stringify(value),
  );

it('serves empty state, seeds once and increments only changed revisions', async () => {
  expect(await ui.fetchUiState()).toEqual({ state: {}, revs: {} });
  const state = { thinking: 'full', starred_layout: 'rows' } as const;
  const seeded = { state, revs: { thinking: 1, starred_layout: 1 } };
  expect(await put(state, true)).toEqual(seeded);
  expect(await put({ thinking: 'off' }, true)).toEqual(seeded);
  const updated = {
    state: { ...state, thinking: 'off' },
    revs: { thinking: 2, starred_layout: 1 },
  };
  expect(await put({ thinking: 'off' })).toEqual(updated);
  expect(await ui.fetchUiState()).toEqual(updated);
});

it('sanitizes legacy keys independently and seeds only shared data', async () => {
  const alpha = tab('t3', '/sessions/alpha');
  const beta = { url: '/sessions/beta', from: '/sessions' };
  local('tabs', {
    tabs: [tab('t1', '/starred?x=1', true), tab('t2', '/overview'), { ...alpha, used: 300 }],
    active: 't3',
    closed: [{ url: '/starred' }, beta],
  });
  local('recent-sessions', ['alpha', '', 123, 'beta']);
  local('thinking', 'full');
  local('sessions-sort', '-cost');
  local('session-details', '1');
  const pane = { tab: 'chat', strips: { doing: true, notes: false }, collapsed: false };
  local('panes', { alpha: pane, bad: { tab: 'invalid' } });
  local('workspace-blocks', { 'w1:sessions': true, 'w1:notes': 'bad' });
  local('starred.layout', 'rows');
  local('starred.density', 'compact');
  local('starred.seen', { alpha: 42, neg: -1, bool: true });
  await poll();
  await ui.flushUiState();
  expect(writes()).toEqual([
    expect.objectContaining({
      seed: true,
      state: {
        session_tabs: { tabs: [alpha], closed: [beta] },
        recent_sessions: ['alpha', 'beta'],
        thinking: 'full',
        sessions_sort: '-cost',
        session_details: true,
        panes: { alpha: pane },
        workspace_blocks: { 'w1:sessions': true },
        starred_layout: 'rows',
        starred_density: 'compact',
        starred_seen: { alpha: 42 },
      },
    }),
  ]);
  expect(localStorage.getItem('flotilla.active-tab')).toBe('t3');
});

it('skips corrupt JSON and invalid choices', async () => {
  local('tabs', '{corrupt');
  local('thinking', 'loud');
  local('starred.density', 'compact');
  await poll();
  await ui.flushUiState();
  expect(writes()).toEqual([
    { state: { starred_density: 'compact' }, base_revs: { starred_density: 0 }, seed: true },
  ]);
});

it('ignores legacy storage when the server already has state', async () => {
  local('thinking', 'full');
  local('starred.layout', 'rows');
  ui.applyRemoteUiState({ thinking: 'short' });
  await ui.flushUiState();
  expect(ui.isUiStateHydrated()).toBe(true);
  expect(ui.getSharedValue('thinking')).toBe('short');
  expect(ui.getSharedValue('starred_layout')).toBeUndefined();
  expect(writes()).toEqual([]);
});

it.each([true, false])(
  'protects edits made before and during hydration (unmodified legacy key: %s)',
  async (extra) => {
    local('thinking', 'full');
    local('starred.layout', 'rows');
    if (extra) local('starred.density', 'compact');
    ui.setSharedValue('thinking', 'short');
    ui.subscribeUiStateHydrated(() => ui.setSharedValue('starred_layout', 'cards'));
    await poll();
    await ui.flushUiState();
    expect(
      writes()
        .filter((w) => w.seed)
        .map((w) => w.state),
    ).toEqual(extra ? [{ starred_density: 'compact' }] : []);
    expect(await saved()).toEqual({
      thinking: 'short',
      starred_layout: 'cards',
      ...(extra ? { starred_density: 'compact' } : {}),
    });
  },
);

it('coalesces for 300 ms, serializes writes and flushes with keepalive on hide', async () => {
  await put({ thinking: 'off', starred_density: 'comfortable' });
  await poll();
  request.mockClear();
  const first = request.getMockImplementation()!;
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  request.mockImplementationOnce(async (...args) => {
    await wait;
    return first(...args);
  });
  ui.setSharedValue('thinking', 'short');
  ui.setSharedValue('thinking', 'full');
  ui.setSharedValue('starred_density', 'compact');
  await vi.advanceTimersByTimeAsync(299);
  expect(writes()).toEqual([]);
  await vi.advanceTimersByTimeAsync(1);
  expect(writes()).toEqual([
    {
      state: { thinking: 'full', starred_density: 'compact' },
      base_revs: { thinking: 1, starred_density: 1 },
    },
  ]);
  ui.setSharedValue('starred_layout', 'rows');
  await vi.advanceTimersByTimeAsync(300);
  expect(writes()).toHaveLength(1);
  release();
  await ui.flushUiState();
  expect(writes()).toHaveLength(2);
  expect(writes()[1].state).toEqual({ starred_layout: 'rows' });
  ui.setSharedValue('sessions_sort', '-cost');
  window.dispatchEvent(new Event('pagehide'));
  await ui.flushUiState();
  expect(request).toHaveBeenLastCalledWith(path, expect.objectContaining({ keepalive: true }));
  expect(writes().at(-1).state).toEqual({ sessions_sort: '-cost' });
  ui.setSharedValue('session_details', true);
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  document.dispatchEvent(new Event('visibilitychange'));
  await vi.advanceTimersByTimeAsync(0);
  expect(request).toHaveBeenLastCalledWith(path, expect.objectContaining({ keepalive: true }));
  expect(writes().at(-1).state).toEqual({ session_details: true });
});

it('applies sibling keys while protecting pending, in-flight and newer local edits from stale polls', async () => {
  await put({ thinking: 'off' });
  await poll();
  ui.setSharedValue('thinking', 'full');
  ui.applyRemoteUiState({ thinking: 'off', starred_layout: 'rows' }, undefined, { thinking: 1 });
  expect(ui.getSharedValue('thinking')).toBe('full');
  expect(ui.getSharedValue('starred_layout')).toBe('rows');
  const flush = ui.flushUiState();
  ui.applyRemoteUiState({ thinking: 'short', starred_density: 'compact' }, undefined, {
    thinking: 1,
  });
  expect(ui.getSharedValue('thinking')).toBe('full');
  expect(ui.getSharedValue('starred_density')).toBe('compact');
  await flush;
  const epochs = ui.snapshotUiStateEpochs();
  ui.setSharedValue('thinking', 'short');
  await ui.flushUiState();
  ui.applyRemoteUiState({ thinking: 'off', starred_layout: 'cards' }, epochs, { thinking: 3 });
  expect(ui.getSharedValue('thinking')).toBe('short');
  expect(ui.getSharedValue('starred_layout')).toBe('cards');
});

it('updates subscriptions and mounted views for shared keys', async () => {
  const { useThinkingMode } = await import('../entities/sessions/thinking');
  const { useSavedSort } = await import('../entities/sessions/sortChoice');
  const { useTabs } = await import('./tabs');
  ui.applyRemoteUiState({ tabs: list(pin), thinking: 'off', sessions_sort: 'name' });
  const view = renderHook(() => [useThinkingMode(), useSavedSort(), urls(useTabs())]);
  expect(view.result.current).toEqual(['off', 'name', [pin.url]]);
  const next: Partial<SharedUiState> = {
    tabs: list(pin, tab('s2')),
    recent_sessions: ['beta', 'alpha'],
    thinking: 'full',
    sessions_sort: '-cost',
    session_details: true,
    panes: { alpha: { tab: 'notes', strips: { doing: true, notes: true }, collapsed: true } },
    workspace_blocks: { 'w1:sessions': true },
    starred_layout: 'rows',
    starred_density: 'compact',
    starred_seen: { alpha: 9 },
  };
  const keys = Object.keys(next) as (keyof SharedUiState)[];
  const fired = new Set<string>();
  for (const key of keys) ui.subscribeUiStateKey(key, () => fired.add(key));
  act(() => ui.applyRemoteUiState(next));
  expect(fired).toEqual(new Set(keys));
  for (const key of keys) expect(ui.getSharedValue(key)).toEqual(next[key]);
  expect(view.result.current).toEqual(['full', '-cost', [pin.url, '/sessions/s2']]);
});

it('loads a direct URL without replacing it or creating tabs before hydration', async () => {
  history.replaceState(null, '', '/sessions/alpha?tab=notes#top');
  const replace = vi.spyOn(history, 'replaceState');
  const { useTabs, routeKey } = await import('./tabs');
  expect(routeKey('/sessions/alpha?tab=notes')).toBe(routeKey('/sessions/alpha'));
  expect(ui.isUiStateHydrated()).toBe(false);
  expect(renderHook(useTabs).result.current.tabs).toEqual([]);
  expect(location.pathname + location.search + location.hash).toBe('/sessions/alpha?tab=notes#top');
  expect(replace).not.toHaveBeenCalled();
});

it('preserves active tab and scroll through rename, then selects a surviving neighbour without pushing history', async () => {
  history.replaceState(null, '', '/sessions/alpha');
  local('active-tab', 'alpha');
  const tabs = await import('./tabs');
  const gamma = tab('gamma');
  ui.applyRemoteUiState({ session_tabs: list(pin, tab('alpha'), gamma) });
  vi.stubGlobal('scrollY', 420);
  tabs.activate('gamma');
  tabs.activate('alpha');
  const push = vi.spyOn(history, 'pushState'),
    replace = vi.spyOn(history, 'replaceState');
  const view = renderHook(tabs.useTabs);
  act(() =>
    ui.applyRemoteUiState({ session_tabs: list(pin, tab('alpha', '/sessions/beta'), gamma) }),
  );
  expect(view.result.current.active).toBe('alpha');
  expect(view.result.current.tabs[1].scroll).toBe(420);
  expect(location.pathname).toBe('/sessions/beta');
  expect(replace).toHaveBeenCalled();
  replace.mockClear();
  act(() => ui.applyRemoteUiState({ session_tabs: list(pin, gamma) }));
  const active = view.result.current.active;
  expect(['gamma', 'pin']).toContain(active);
  expect(localStorage.getItem('flotilla.active-tab')).toBe(active);
  expect(location.pathname).toBe('/sessions/' + active);
  expect(replace).toHaveBeenCalled();
  expect(push).not.toHaveBeenCalled();
});

it.each([
  ['', '', '', 0],
  ['', '?tab=git', '?tab=git', 1],
  ['?tab=git', '', '?tab=git', 0],
] as const)(
  'focuses an existing tab with stored query "%s" and direct query "%s"',
  async (stored, direct, expected, count) => {
    history.replaceState(null, '', '/sessions/a' + direct);
    const tabs = await import('./tabs');
    await put({ session_tabs: list(pin, tab('a', '/sessions/a' + stored)) });
    request.mockClear();
    await poll();
    await ui.flushUiState();
    const view = renderHook(tabs.useTabs).result.current;
    expect(view.active).toBe('a');
    expect(localStorage.getItem('flotilla.active-tab')).toBe('a');
    expect(urls(view)).toEqual([pin.url, '/sessions/a' + expected]);
    expect(urls((await saved()).session_tabs)).toEqual(urls(view));
    expect(writes()).toHaveLength(count);
  },
);

it('opens a new direct URL and removes its route from closed tabs', async () => {
  history.replaceState(null, '', '/sessions/gamma');
  const tabs = await import('./tabs');
  const beta = { url: '/sessions/beta', from: '/sessions' };
  await put({
    session_tabs: { tabs: [pin], closed: [beta, { url: '/sessions/gamma?tab=git', from: null }] },
  });
  request.mockClear();
  await poll();
  await ui.flushUiState();
  const view = renderHook(tabs.useTabs).result.current;
  expect(tabs.currentUrl(view)).toBe('/sessions/gamma');
  expect(urls(view)).toEqual([pin.url, '/sessions/gamma']);
  expect(view.closed).toEqual([beta]);
  expect(writes()).toHaveLength(1);
  expect(writes()[0].state.session_tabs.closed).toEqual([beta]);
  expect(urls((await saved()).session_tabs)).toEqual(urls(view));
});

it('renames open, closed and recent session references in one shared write', async () => {
  history.replaceState(null, '', '/sessions/alpha');
  const tabs = await import('./tabs');
  await put({
    session_tabs: {
      tabs: [pin, tab('a', '/sessions/alpha?tab=notes')],
      closed: [{ url: '/grid?s=alpha,other', from: '/overview' }],
    },
    recent_sessions: ['alpha', 'other'],
  });
  request.mockClear();
  await poll();
  tabs.renameSessionTabs('alpha', 'beta');
  await ui.flushUiState();
  expect(await saved()).toEqual({
    session_tabs: {
      tabs: [pin, tab('a', '/sessions/beta?tab=notes')],
      closed: [{ url: '/grid?s=beta%2Cother', from: '/overview' }],
    },
    recent_sessions: ['beta', 'other'],
  });
  expect(writes()).toHaveLength(1);
  for (const key of ['flotilla.tabs', 'flotilla.recent-sessions'])
    expect(localStorage.getItem(key)).toBeNull();
});

it('drops provisional tabs when another browser seeds only preferences', async () => {
  local('tabs', list(pin));
  const tabs = await import('./tabs');
  await put({ thinking: 'short' });
  ui.applyRemoteUiState({});
  await ui.flushUiState();
  expect(renderHook(tabs.useTabs).result.current.tabs).toEqual([]);
  expect(ui.getSharedValue('session_tabs')).toBeUndefined();
  expect(ui.getSharedValue('thinking')).toBe('short');
});

it('merges concurrent opens and map edits after stale revisions without changing either selection', async () => {
  const a = await import('./tabs');
  const pane = { tab: 'chat', strips: { doing: false, notes: false } } as const;
  await put({
    session_tabs: list(pin),
    panes: { s1: pane },
    workspace_blocks: { sessions: false },
    starred_seen: { s1: 5 },
  });
  await poll();
  vi.resetModules();
  const other = await import('./uiState'),
    b = await import('./tabs');
  await poll(other);
  a.openUrl('/sessions/alpha');
  await vi.advanceTimersByTimeAsync(400);
  await ui.flushUiState();
  b.openUrl('/workspaces/w1');
  await other.flushUiState();
  await poll();
  expect((await ui.fetchUiState()).revs?.session_tabs).toBe(3);
  const git = { tab: 'git', strips: { doing: true, notes: false } } as const;
  const notes = { tab: 'notes', strips: { doing: false, notes: true } } as const;
  ui.updateSharedValue('panes', (v) => ({ ...v, s2: git }));
  ui.updateSharedValue('workspace_blocks', (v) => ({ ...v, notes: true }));
  ui.updateSharedValue('starred_seen', (v) => ({ ...v, s2: 10 }));
  await ui.flushUiState();
  other.updateSharedValue('panes', (v) => ({ ...v, s3: notes }));
  other.updateSharedValue('workspace_blocks', (v) => ({ ...v, messages: true }));
  other.updateSharedValue('starred_seen', (v) => ({ ...v, s3: 12 }));
  await other.flushUiState();
  await poll();
  await poll(other);
  const state = await saved();
  expect(urls(state.session_tabs)?.sort()).toEqual(['/sessions/alpha', pin.url, '/workspaces/w1']);
  expect(state.panes).toEqual({ s1: pane, s2: git, s3: notes });
  expect(state.workspace_blocks).toEqual({ sessions: false, notes: true, messages: true });
  expect(state.starred_seen).toEqual({ s1: 5, s2: 10, s3: 12 });
  for (const [store, tabs, active] of [
    [ui, a, '/sessions/alpha'],
    [other, b, '/workspaces/w1'],
  ] as const) {
    const view = renderHook(tabs.useTabs).result.current;
    expect(tabs.currentUrl(view)).toBe(active);
    expect(urls(view)).toEqual(urls(state.session_tabs));
    for (const key of ['panes', 'workspace_blocks', 'starred_seen'] as const)
      expect(store.getSharedValue(key)).toEqual(state[key]);
  }
});

it.each(['network', '503'])(
  'retains the optimistic tab across a %s failure and retries',
  async (failure) => {
    const tabs = await import('./tabs');
    await put({ session_tabs: list(pin) });
    await poll();
    if (failure === 'network') request.mockRejectedValueOnce(new TypeError('offline'));
    else request.mockResolvedValueOnce(new Response(null, { status: 503 }));
    tabs.openUrl('/sessions/a');
    await ui.flushUiState();
    expect(urls((await saved()).session_tabs)).toEqual([pin.url]);
    expect(urls(ui.getSharedValue('session_tabs'))).toEqual([pin.url, '/sessions/a']);
    await vi.advanceTimersByTimeAsync(500);
    expect(writes()).toHaveLength(3);
    await ui.flushUiState();
    expect(urls((await saved()).session_tabs)).toEqual([pin.url, '/sessions/a']);
    expect(urls(renderHook(tabs.useTabs).result.current)).toEqual([pin.url, '/sessions/a']);
  },
);

it('keeps repeated tab switches local on both devices', async () => {
  const a = await import('./tabs');
  await put({ session_tabs: list(pin) });
  await poll();
  for (let i = 0; i < 6; i++) a.openUrl('/sessions/s' + i + '?tab=chat', { background: true });
  await ui.flushUiState();
  vi.resetModules();
  const other = await import('./uiState'),
    b = await import('./tabs');
  await poll(other);
  const before = await ui.fetchUiState();
  const ids = before.state.session_tabs!.tabs.map((t) => t.id);
  expect(ids).toHaveLength(7);
  request.mockClear();
  for (let i = 0; i < 50; i++) {
    a.activate(ids[i % 7]);
    b.activate(ids[(i + 2) % 7]);
    await vi.advanceTimersByTimeAsync(320);
    if (i % 10 === 0) {
      await poll();
      await poll(other);
    }
  }
  expect(writes()).toEqual([]);
  expect(await ui.fetchUiState()).toEqual(before);
  const left = renderHook(a.useTabs).result.current,
    right = renderHook(b.useTabs).result.current;
  expect(urls(left)).toEqual(urls(right));
  expect(left.active).not.toBe(right.active);
});

it.each(['direct', 'click'])(
  'adopts the winning seed and replays only the %s navigation',
  async (mode) => {
    if (mode === 'direct') history.replaceState(null, '', '/sessions/q');
    local('tabs', list(tab('legacy')));
    const tabs = await import('./tabs');
    if (mode === 'click') tabs.openUrl('/sessions/q');
    await put({ session_tabs: list(pin, tab('a1'), tab('a2'), tab('w', '/workspaces/wa')) });
    request.mockClear();
    ui.applyRemoteUiState({});
    await ui.flushUiState();
    expect(writes().filter((w) => w.seed)).toHaveLength(1);
    const view = renderHook(tabs.useTabs).result.current;
    expect(tabs.currentUrl(view)).toBe('/sessions/q');
    expect(urls(view)).toEqual(urls((await saved()).session_tabs));
    expect(urls(view)?.sort()).toEqual([
      '/sessions/a1',
      '/sessions/a2',
      pin.url,
      '/sessions/q',
      '/workspaces/wa',
    ]);
  },
);

it('retries a failed seed as a seed and never overwrites another browser’s values', async () => {
  local('thinking', 'full');
  local('tabs', list(tab('legacy')));
  const tabs = await import('./tabs');
  request.mockRejectedValueOnce(new TypeError('offline'));
  ui.applyRemoteUiState({});
  await vi.advanceTimersByTimeAsync(0);
  const winner = await put({ thinking: 'off', session_tabs: list(pin, tab('winner')) });
  await vi.advanceTimersByTimeAsync(500);
  await ui.flushUiState();
  expect(
    writes()
      .filter((w) => w.state.thinking === 'full')
      .map((w) => w.seed),
  ).toEqual([true, true]);
  expect(await ui.fetchUiState()).toEqual(winner);
  expect(ui.getSharedValue('thinking')).toBe('off');
  expect(urls(renderHook(tabs.useTabs).result.current)).toEqual([pin.url, '/sessions/winner']);
});

it.each(['queued', 'duplicate', 'conflict'])(
  'merges a %s open without duplicating the route',
  async (mode) => {
    const tabs = await import('./tabs');
    await put({ session_tabs: list(pin) });
    if (mode === 'conflict') await poll();
    const existing =
      mode === 'queued' ? [tab('a'), tab('b'), tab('w', '/workspaces/w')] : [tab('x')];
    await put({ session_tabs: list(pin, ...existing) });
    request.mockClear();
    const epochs = ui.snapshotUiStateEpochs();
    tabs.openUrl('/sessions/x');
    if (mode !== 'conflict') {
      await vi.advanceTimersByTimeAsync(400);
      expect(writes()).toEqual([]);
      const { state, revs } = await ui.fetchUiState();
      ui.applyRemoteUiState(state, epochs, revs);
    }
    await ui.flushUiState();
    await poll();
    const view = renderHook(tabs.useTabs).result.current;
    expect(tabs.currentUrl(view)).toBe('/sessions/x');
    expect(urls(view)).toEqual(urls((await saved()).session_tabs));
    expect(urls(view)?.sort()).toEqual(
      mode === 'queued'
        ? ['/sessions/a', '/sessions/b', pin.url, '/sessions/x', '/workspaces/w']
        : [pin.url, '/sessions/x'],
    );
  },
);

it('refreshes before sending an edit on wake', async () => {
  const tabs = await import('./tabs');
  await put({ thinking: 'off', session_tabs: list(pin) });
  await poll();
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  document.dispatchEvent(new Event('visibilitychange'));
  await vi.advanceTimersByTimeAsync(0);
  await put({ thinking: 'full', session_tabs: list(pin, tab('beta')) });
  request.mockClear();
  visibility.mockReturnValue('visible');
  document.dispatchEvent(new Event('visibilitychange'));
  tabs.openUrl('/sessions/gamma');
  expect(request.mock.calls[0][0]).toBe(path);
  expect(request.mock.calls[0][1]?.method ?? 'GET').toBe('GET');
  await vi.advanceTimersByTimeAsync(300);
  await ui.flushUiState();
  expect(ui.getSharedValue('thinking')).toBe('full');
  expect(urls((await saved()).session_tabs)?.sort()).toEqual([
    '/sessions/beta',
    '/sessions/gamma',
    pin.url,
  ]);
  expect(urls(renderHook(tabs.useTabs).result.current)).toEqual(urls((await saved()).session_tabs));
});

it('copies old tabs only once, excluding page addresses and ignoring later old-build writes', async () => {
  const old = {
    tabs: [pin, tab('o', '/overview'), tab('alpha'), tab('w', '/workspaces/w1')],
    closed: [
      { url: '/overview', from: null },
      { url: '/sessions/beta', from: '/sessions' },
    ],
  };
  const tabs = await import('./tabs');
  await put({ tabs: old });
  request.mockClear();
  await poll();
  tabs.openUrl('/sessions/gamma', { background: true });
  await ui.flushUiState();
  const state = await saved();
  expect(state.tabs).toEqual(old);
  expect(urls(state.session_tabs)).toEqual([
    pin.url,
    '/sessions/alpha',
    '/workspaces/w1',
    '/sessions/gamma',
  ]);
  expect(state.session_tabs?.closed).toEqual([old.closed[1]]);
  tabs.closeTab('alpha');
  await ui.flushUiState();
  const edited = (await saved()).session_tabs;
  expect(urls(edited)).not.toContain('/sessions/alpha');
  expect(writes().length).toBeGreaterThan(0);
  for (const w of writes()) expect(w.state).not.toHaveProperty('tabs');
  vi.resetModules();
  const other = await import('./uiState');
  await import('./tabs');
  await poll(other);
  expect(other.getSharedValue('session_tabs')).toEqual(edited);
  const legacy = list(tab('old-build'));
  await put({ tabs: legacy });
  await poll();
  await poll(other);
  expect(await saved()).toEqual({ tabs: legacy, session_tabs: edited });
  for (const store of [ui, other]) expect(store.getSharedValue('session_tabs')).toEqual(edited);
});

it('deleting a workspace closes its pinned tab and preserves other sessions', async () => {
  const tabs = await import('./tabs');
  const { remove } = await import('../entities/workspaces/operations');
  const { useConfirmAction } = await import('#board-ui');
  const confirm = renderHook(useConfirmAction).result.current;
  const workspace = { id: 'w1', name: 'Work', sessions: [], notes: [] };
  await put({ session_tabs: list(pin, tab('w', '/workspaces/w1', true), tab('alpha')) });
  await poll();
  expect(urls(renderHook(tabs.useTabs).result.current)).toEqual([
    pin.url,
    '/workspaces/w1',
    '/sessions/alpha',
  ]);
  request.mockResolvedValueOnce(Response.json({}));
  await act(async () => {
    await remove(
      {
        ...confirm,
        run: async ({ action }) => ({
          status: 'ok',
          value: await action(new AbortController().signal),
        }),
      },
      workspace,
      vi.fn(),
    );
  });
  expect(request).toHaveBeenCalledWith(
    '/api/workspaces/w1/delete',
    expect.objectContaining({ method: 'POST' }),
  );
  await ui.flushUiState();
  expect(urls((await saved()).session_tabs)).toEqual([pin.url, '/sessions/alpha']);
});

it('keeps preferences, active tab, chunk recovery and draft answers local', async () => {
  local('active-tab', 't-local');
  local('notify', { on: false, messages: false });
  local('theme', 'dark');
  sessionStorage.setItem('flotilla.chunk-reload-at', '12345');
  const original = [{ picked: ['yes'], other: '' }];
  sessionStorage.setItem('flotilla.answer-drafts', JSON.stringify({ 'a:q1': original }));
  const { setPrefs } = await import('../entities/notify/prefs');
  const { setThemeMode } = await import('./theme');
  const { reloadOnce } = await import('./chunkReload');
  const { setAnswerDraft } = await import('../entities/sessions/answerDrafts');
  await poll();
  setPrefs({ on: false, messages: false });
  setThemeMode('light');
  reloadOnce({ sessionStorage, location: { reload: vi.fn() } }, 99999);
  setAnswerDraft('a:q1', 0, { picked: ['no'], other: '' }, original);
  await vi.advanceTimersByTimeAsync(500);
  expect(writes()).toEqual([]);
  expect(localStorage.getItem('flotilla.active-tab')).toBe('t-local');
  expect(JSON.parse(localStorage.getItem('flotilla.notify')!)).toMatchObject({
    on: false,
    messages: false,
  });
  expect(localStorage.getItem('flotilla.theme')).toBe('light');
  expect(sessionStorage.getItem('flotilla.chunk-reload-at')).toBe('99999');
  expect(JSON.parse(sessionStorage.getItem('flotilla.answer-drafts')!)).toEqual({
    'a:q1': [{ picked: ['no'], other: '' }],
  });
});

it('D4 D5 hydrates session overrides and cycles only the global thinking mode with Alt+T', async () => {
  const { useChatVisibility } = await import('../entities/sessions/chatVisibility');
  const { useThinkingMode } = await import('../entities/sessions/thinking');
  await put({
    thinking: 'off',
    chat_visibility: { delegates: false, sessions: { A: { tools: false } } },
  });
  await poll();
  const view = renderHook(() => [
    useThinkingMode(),
    useChatVisibility('A'),
    useChatVisibility('B'),
  ]);
  expect(view.result.current).toEqual([
    'off',
    { thinking: 'off', delegates: false, tools: false },
    { thinking: 'off', delegates: false, tools: true },
  ]);
  act(() =>
    ui.setSharedValue('chat_visibility', {
      delegates: false,
      sessions: { A: { tools: false, thinking: 'full' } },
    }),
  );
  act(() => {
    window.dispatchEvent(
      new KeyboardEvent('keydown', { key: 't', code: 'KeyT', altKey: true, bubbles: true }),
    );
  });
  expect(view.result.current).toEqual([
    'short',
    { thinking: 'full', delegates: false, tools: false },
    { thinking: 'short', delegates: false, tools: true },
  ]);
});
