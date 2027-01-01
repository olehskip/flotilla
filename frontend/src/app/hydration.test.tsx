// @vitest-environment jsdom
import { EntityPopupProvider, createEntityRegistry } from '#board-ui';
import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BoardProvider } from '../entities/sessions/board';
import { StarredPage } from '../entities/starred/StarredPage';
import { QuickSwitcherProvider } from './QuickSwitcher';
import { TabContext, openUrl } from './tabs';
import { applyRemoteUiState, getSharedValue, isUiStateHydrated } from './uiState';

const card = {
  id: 'alpha',
  name: 'alpha',
  hidden: false,
  status: 'idle',
  seq: 5,
  attention: [],
  error: null,
  activities: [],
  runs: [],
  subagents: [],
  background_tasks: [],
  open_questions: [],
  peer_messages: [],
  workspaces: [],
};
const responses: Record<string, unknown> = {
  '/api/board': { sessions: { alpha: card }, workspaces: {} },
  '/api/workspaces': [],
  '/api/graph': { edges: [] },
  '/api/starred': {
    summary: { working: 0, waiting: 0, runs: 0, cost_today_usd: 0 },
    cards: [card],
    feed: [],
    settings: {},
  },
};
const advance = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
beforeEach(() => {
  delete responses['/api/ui-state'];
  vi.useFakeTimers();
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) =>
      url in responses ? Response.json(responses[url]) : new Response(null, { status: 500 }),
    ),
  );
});
afterEach(() => {
  vi.useRealTimers();
});

it('waits for shared state after a failed fetch before recording recent and seen sessions', async () => {
  openUrl('/sessions/alpha');
  render(
    <EntityPopupProvider registry={createEntityRegistry([])}>
      <BoardProvider>
        <QuickSwitcherProvider>
          <TabContext.Provider
            value={{ id: 'overview', url: '/overview', from: null, active: true }}
          >
            <StarredPage />
          </TabContext.Provider>
        </QuickSwitcherProvider>
      </BoardProvider>
    </EntityPopupProvider>,
  );
  await advance(0);
  expect(fetch).toHaveBeenCalledWith('/api/ui-state', expect.anything());
  expect(isUiStateHydrated()).toBe(false);
  expect(getSharedValue('recent_sessions')).toBeUndefined();
  expect(getSharedValue('starred_seen')).toBeUndefined();
  act(() => applyRemoteUiState({ recent_sessions: ['beta'], starred_seen: { beta: 3 } }));
  expect(getSharedValue('recent_sessions')).toEqual(['alpha', 'beta']);
  expect(getSharedValue('starred_seen')).toEqual({ beta: 3, alpha: 5 });
});

it('consumes prefetched UI state then polls for remote changes every three seconds', async () => {
  vi.resetModules();
  const { EntityPopupProvider } = await import('#board-ui');
  const { BoardProvider, BOARD_POLL_MS } = await import('../entities/sessions/board');
  const { getSharedValue } = await import('./uiState');
  window.flotillaPrefetch = {
    '/api/ui-state': Promise.resolve({ state: { thinking: 'off' }, revs: { thinking: 1 } }),
  };
  responses['/api/ui-state'] = {
    state: { thinking: 'full', starred_layout: 'rows' },
    revs: { thinking: 2, starred_layout: 1 },
  };
  render(
    <EntityPopupProvider registry={createEntityRegistry([])}>
      <BoardProvider>{null}</BoardProvider>
    </EntityPopupProvider>,
  );
  await advance(0);
  expect(getSharedValue('thinking')).toBe('off');
  expect(fetch).not.toHaveBeenCalledWith('/api/ui-state', expect.anything());
  expect(BOARD_POLL_MS).toBe(3000);
  await advance(3000);
  expect(getSharedValue('thinking')).toBe('full');
  expect(getSharedValue('starred_layout')).toBe('rows');
});
