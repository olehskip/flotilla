// @vitest-environment jsdom
import { render } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { StarredCard, type StarredDensity, type StarredLayout } from './StarredCard';
import type { StarredCardData } from './model';

const settings = {
  last_reply: true,
  activity: true,
  runs: true,
  tasks: true,
  pending: true,
  peer_traffic: true,
  health: true,
  live_feed: true,
  summary: true,
  model: true,
};
const card: StarredCardData = {
  hidden: false,
  overdue_count: 0,
  id: 'id-p1',
  name: 'p1',
  driver: 'claude',
  model: 'claude-opus-4-6',
  status: 'idle',
  status_since: null,
  attention: [],
  needs_user: false,
  error: null,
  activities: [],
  last_reply: 'recent reply',
  last_reply_ts: null,
  runs: [],
  tasks_done: 0,
  tasks_total: 0,
  active_task: null,
  subagents: [],
  background_tasks: [],
  open_questions: [],
  peer_open_in: 0,
  peer_open_out: 0,
  peer_messages: [
    {
      id: 'm1',
      direction: 'in',
      peer: 'p2',
      kind: 'ask',
      text: 'peer message',
      ts: '2026-11-22T00:00:00.000Z',
    },
  ],
  context: null,
  cost_today_usd: 0.25,
  capabilities: {},
  children: [
    {
      name: 'p1-auth',
      title: 'Auth research',
      driver: 'antigravity',
      model: 'gemini-2.5-pro',
      status: 'waiting',
      needs_user: true,
      isolated: true,
      cost_today_usd: 0.1,
    },
  ],
  seq: 1,
};

function show(layout: StarredLayout, density: StarredDensity) {
  return render(
    <StarredCard
      card={card}
      settings={settings}
      layout={layout}
      density={density}
      unread={0}
      onOpen={vi.fn()}
    />,
  ).container;
}

/** D7, starred D8. */
it('omits reply, peer, health and model details only on compact cards', () => {
  const full = show('cards', 'comfortable');
  const compact = show('cards', 'compact');
  expect(compact.textContent).toContain('p1');
  for (const text of ['recent reply', 'peer message']) {
    expect(full.textContent).toContain(text);
    expect(compact.textContent).not.toContain(text);
  }
  for (const selector of ['.flotilla-starred-health', '.flotilla-starred-model']) {
    expect(full.querySelector(selector)).not.toBeNull();
    expect(compact.querySelector(selector)).toBeNull();
  }
});

/** D7, starred D15. */
it.each([
  ['rows', 'comfortable'],
  ['cards', 'compact'],
  ['cards', 'comfortable'],
] as const)('shows child agents in %s at %s density', (layout, density) => {
  const view = show(layout, density);
  expect(view.textContent).toContain('Auth research');
  if (layout === 'cards' && density === 'comfortable') {
    expect(view.textContent).toMatch(/needs attention|waiting/i);
  }
});
