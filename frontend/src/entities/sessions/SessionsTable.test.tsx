// @vitest-environment jsdom
import { EntityPopupProvider, createEntityRegistry } from '#board-ui';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { App } from 'antd';
import { afterEach, expect, it, vi } from 'vitest';
import { TabContext } from '../../app/tabs';
import { BoardProvider } from './board';
import type { SessionRow } from './model';
import { TABLE_DEFAULTS, type TableValues } from './sessionColumns';
import { SessionsTable } from './SessionsTable';

function session(name: string, extra: Partial<SessionRow> = {}): SessionRow {
  return {
    name,
    id: `id-${name}`,
    driver: 'claude',
    role: 'worker',
    screen: `flotilla_${name}`,
    dir: `/work/${name}`,
    started: '2026-12-12T10:00:00.000Z',
    running: true,
    status: 'idle',
    session_id: null,
    harness: { state: 'current', behind: null, since: null, loaded: null },
    usage: {
      busy_s: 0,
      model_s: 0,
      tools_s: 0,
      wall_s: 0,
      tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 },
      cost_usd: 1,
    },
    attention: [],
    activity: null,
    flags: [],
    claude_name: null,
    model: null,
    effort: null,
    workspaces: [],
    notes: [],
    context: null,
    summary: '',
    compactions: 0,
    background_tasks: [],
    runs: [],
    title: null,
    isolated: false,
    notify_parent: false,
    ...extra,
  };
}

const rows = [
  session('p1'),
  session('p1-auth', { parent: 'p1', title: 'Auth research', status: 'busy', isolated: true }),
  session('p_gone-child', { parent: 'p_gone', title: 'Workspace orphan' }),
];

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

function show(patch: Partial<TableValues> = {}) {
  const sessions = Object.fromEntries(rows.map((row) => [row.name, row]));
  vi.stubGlobal('fetch', async (url: string) => {
    if (url === '/api/board') return Response.json({ sessions, flags: [], graph: { edges: [] } });
    if (url === '/api/workspaces') return Response.json([]);
    if (url === '/api/graph') return Response.json({ pairs: [] });
    throw new Error(`Unexpected request to ${url}`);
  });
  const value = { ...TABLE_DEFAULTS, ...patch };
  const query = {
    value,
    query: value,
    set: vi.fn(),
    reset: vi.fn(),
    activeCount: 0,
    isFiltered: false,
    valueFiltered: false,
    resetKey: '',
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <App>
        <EntityPopupProvider registry={createEntityRegistry([])}>
          <BoardProvider>
            <TabContext.Provider value={{ id: 't1', url: '/sessions', from: null, active: true }}>
              <SessionsTable
                title="Sessions"
                rows={rows}
                query={query}
                workspaceFilter
                empty="No sessions"
              />
            </TabContext.Provider>
          </BoardProvider>
        </EntityPopupProvider>
      </App>
    </QueryClientProvider>,
  );
}

function names() {
  return Array.from(document.querySelectorAll('tr[data-row-key]'), (row) =>
    row.getAttribute('data-row-key'),
  ).sort();
}

/** D7, sessions D15. */
it('keeps orphans visible and expands child agents under their parent', async () => {
  show();
  await screen.findAllByRole('table');
  expect(names()).toEqual(['p1', 'p_gone-child']);
  const parent = screen.getByRole('row', { name: /p1/ });
  fireEvent.click(within(parent).getByRole('button', { name: /expand/i }));
  expect((await screen.findByText('Auth research')).closest('tr')?.classList).toContain(
    'ant-table-expanded-row',
  );
});

/** D7, sessions D15. */
it('expands a parent when the search matches a child title', async () => {
  show({ q: 'Auth research' });
  await screen.findAllByRole('table');
  expect(names()).toContain('p1');
  expect((await screen.findByText('Auth research')).closest('tr')?.classList).toContain(
    'ant-table-expanded-row',
  );
});

/** D7, sessions D15. */
it('lists all three rows when showing child agents', async () => {
  show({ children: true });
  await screen.findAllByRole('table');
  expect(names()).toEqual(['p1', 'p1-auth', 'p_gone-child']);
});
