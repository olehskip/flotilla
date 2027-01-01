// @vitest-environment jsdom
import { EntityPopupProvider, createEntityRegistry } from '#board-ui';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { expect, it, vi } from 'vitest';
import * as tabs from '../../app/tabs';
import * as viewport from '../../ui/useNarrow';
import { backTarget, sessionBackTarget, SessionPage } from './SessionPage';

vi.mock('./board', () => ({ useBoard: () => ({ workspaces: { data: [] } }) }));
vi.mock('./SessionView', () => ({
  SessionView: ({ headerStart }: { headerStart: ReactNode }) => headerStart,
}));

const team = [{ id: 'team', name: 'Team planning', sessions: [], notes: [] }];
const chat = { name: 'B', tab: 'chat' } as const;

it.each([
  [{ childTab: 'agents', childAgent: 'helper' }, '/sessions/B/agents/worker/agents', 'Agents'],
  [{ childTab: 'agents' }, '/sessions/B/agents/worker', 'Chat'],
  [{ childTab: 'specs' }, '/sessions/B/agents/worker', 'Chat'],
  [{ childTab: 'git' }, '/sessions/B/agents/worker', 'Chat'],
  [{ childTab: 'chat' }, '/sessions/B', 'B'],
  [{}, '/sessions/B', 'B'],
] as const)(
  'D7 steps back within a child before its parent and origin for %j',
  (route, to, label) => {
    expect(
      sessionBackTarget(team, '/sessions/A', {
        name: 'B',
        tab: 'agents',
        agent: 'parent-helper',
        child: 'worker',
        ...route,
      }),
    ).toEqual({ to, label });
  },
);

it('D7 returns from a parent subagent to Agents', () => {
  expect(
    sessionBackTarget(team, '/workspaces/team?cols=2', {
      name: 'B',
      tab: 'agents',
      agent: 'helper',
    }),
  ).toEqual({ to: '/sessions/B/agents', label: 'Agents' });
});

it.each([
  'agents',
  'specs',
  'git',
  'overview',
  'usage',
  'messages',
  'memory',
  'notes',
  'questions',
] as const)('D7 returns from %s to parent Chat', (tab) => {
  expect(sessionBackTarget(team, '/workspaces/team?cols=2', { name: 'B', tab })).toEqual({
    to: '/sessions/B',
    label: 'Chat',
  });
});

it.each([
  null,
  '/sessions/A',
  '/sessions/B',
  '/sessions/B/specs?path=docs%2Freport.md',
  '/sessions/A/agents/worker/agents/helper',
])('D7 returns from Chat to the remembered list for origin %s', (from) => {
  vi.spyOn(tabs, 'sessionsListUrl').mockReturnValue('/sessions?q=remembered');
  expect(sessionBackTarget(team, from, chat)).toEqual({
    to: '/sessions?q=remembered',
    label: 'Sessions',
  });
});

it.each([
  ['/sessions?q=explicit', 'Sessions', team],
  ['/workspaces/team?cols=2', 'Team planning', team],
  ['/messages?after=10', 'Messages', team],
  ['/cards', 'Cards', team],
  ['/graph', 'Graph', team],
  ['/stats', 'Stats', team],
  ['/workspaces/team?cols=2', 'Workspace', []],
] as const)('D7 preserves Chat origin %s with label %s', (to, label, workspaces) => {
  expect(sessionBackTarget([...workspaces], to, chat)).toEqual({ to, label });
});

it.each([
  [true, '←'],
  [false, '← Chat'],
] as const)('D7 names the Specs header back link when narrow is %s', (narrow, visible) => {
  vi.spyOn(viewport, 'useNarrow').mockReturnValue(narrow);
  const tab = { id: 'B', url: '/sessions/B/specs', from: '/sessions/A', active: true };
  const { container } = render(
    <tabs.TabContext.Provider value={tab}>
      <EntityPopupProvider registry={createEntityRegistry([])}>
        <SessionPage name="B" tab="specs" agent={null} openSections={vi.fn()} />
      </EntityPopupProvider>
    </tabs.TabContext.Provider>,
  );
  const link = screen.getByRole('link', { name: 'Back to Chat' });
  expect(Array.from(container.querySelectorAll('a.flotilla-back'))).toEqual([link]);
  expect(link.getAttribute('href')).toBe('/sessions/B');
  expect(link.getAttribute('title')).toBe('Back to Chat');
  expect(link.getAttribute('aria-label')).toBe('Back to Chat');
  expect(link.textContent).toBe(visible);
});

it.each([
  ['/sessions/A', 'A'],
  ['/workspaces/team?cols=2', 'Team planning'],
])('D7 keeps the grid destination %s', (to, label) => {
  expect(backTarget(team, to)).toEqual({ to, label });
});
