// @vitest-environment jsdom
import { EntityPopupProvider, createEntityRegistry } from '#board-ui';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App } from 'antd';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { viewLabelWithBadge } from '../../app/GroupSwitch';
import * as nav from '../../app/navGroups';
import { parseRoute } from '../../app/router';
import { routeKey, isTabRoute } from '../../app/tabRoutes';
import { VIEW_ICONS } from '../../app/viewIcons';
import { Shell } from '../../app/Shell';
import * as tabs from '../../app/tabs';
import * as viewport from '../../ui/useNarrow';
import * as board from '../sessions/board';
import * as notify from './NotifyProvider';
import { NeedsMePage } from './NeedsMePage';
import * as sessions from '../sessions/model';
import { alert, badgeInbox, request } from './notify.fixtures';

vi.mock('../../app/QuickSwitcher', () => ({ useOpenQuickSwitcher: () => vi.fn() }));
vi.mock('../../app/auth', () => ({ useAuth: () => ({ auth: null }) }));
vi.mock('../usage/provider', () => ({ useUsageLeft: () => ({ usage: { data: null } }) }));
vi.mock('../settings/DoctorWarningBanner', () => ({ DoctorWarningBanner: () => null }));
vi.mock('../settings/toolsStore', () => ({ refreshDoctorTools: vi.fn() }));
vi.mock('../sessions/SessionsPage', () => ({ SessionsPage: () => null }));
vi.mock('../sessions/SessionPage', () => ({ SessionPage: () => null }));
vi.mock('./Bell', () => ({ Bell: () => null }));

it('D1 lists Needs me as a standalone page with a hidden inbox icon and no remembered group', () => {
  expect(nav.NAV_ITEMS).toEqual([
    'sessions',
    'overview',
    'needs-me',
    'resources',
    'worktrees',
    'harness',
    'usage-left',
    'settings',
    'other',
  ]);
  expect(nav.PAGE_VIEWS).toContain('needs-me');
  expect(['needs-me', 'usage-left', 'sessions', 'overview'].map(nav.viewLabel)).toEqual([
    'Needs me',
    'Usage',
    'Sessions',
    'Overview',
  ]);
  expect(nav.navItemOf('needs-me')).toBe('needs-me');
  expect(nav.groupOf('needs-me')).toBeNull();
  expect(nav.navItemPath('needs-me')).toBe('/needs-me');
  const write = vi.spyOn(Storage.prototype, 'setItem');
  nav.rememberView('needs-me');
  expect(write).not.toHaveBeenCalled();
  expect(Object.keys(VIEW_ICONS)).toEqual(
    expect.arrayContaining([
      'sessions',
      'resources',
      'runs',
      'watches',
      'processes',
      'files',
      'workspaces',
      'worktrees',
      'other',
      'messages',
      'graph',
      'cards',
      'stats',
      'harness',
      'usage-left',
      'settings',
      'grid',
    ]),
  );
  const { container } = render(VIEW_ICONS['needs-me']);
  expect(container.querySelector('.anticon-inbox')?.getAttribute('aria-hidden')).toBe('true');
});

it('D2 uses one page key for all filters and rejects nested routes', () => {
  expect(parseRoute('/needs-me')).toEqual({ view: 'needs-me' });
  expect(parseRoute('/needs-me/extra')).toEqual({ view: null });
  for (const path of ['/needs-me', '/needs-me?filter=runs']) {
    expect(isTabRoute(path)).toBe(false);
    expect(routeKey(path)).toBe('needs-me');
  }
});

it('D3 renders positive visible counts with default or custom titles', () => {
  const res = render(viewLabelWithBadge('Resources', 2, true));
  expect(screen.getByTitle('2 forgotten jobs').textContent).toBe('2');
  res.unmount();
  const { rerender } = render(viewLabelWithBadge('Needs me', 3, true, '3 items needing you'));
  expect(screen.getByTitle('3 items needing you').textContent).toBe('3');
  for (const [count, show] of [
    [0, true],
    [-2, true],
    [3, false],
  ] as const) {
    rerender(viewLabelWithBadge('Needs me', count, show));
    expect(document.body.textContent).toBe('Needs me');
  }
});

function setupNavigation() {
  vi.spyOn(board, 'useBoard').mockReturnValue({
    board: { data: { sessions: {}, forgotten_jobs: 2 } },
    workspaces: { data: [] },
  } as unknown as ReturnType<typeof board.useBoard>);
  vi.spyOn(tabs, 'useTabs').mockReturnValue({
    tabs: [],
    active: null,
    closed: [],
    pages: [{ id: 'home', url: '/sessions', scroll: 0 }],
    page: 'home',
  });
  const narrow = vi.spyOn(viewport, 'useNarrow').mockReturnValue(false);
  const client = new QueryClient();
  function view(key = 0, page = false) {
    return (
      <QueryClientProvider client={client}>
        <App>
          <EntityPopupProvider registry={createEntityRegistry([])}>
            <Shell key={key} />
            {page && <NeedsMePage />}
          </EntityPopupProvider>
        </App>
      </QueryClientProvider>
    );
  }
  return { narrow, view };
}

it.each([
  ['standalone', true, true],
  ['fullscreen', true, true],
  ['ios', true, true],
  ['browser', true, false],
  ['standalone', false, false],
] as const)('shows page reload in %s mode, phone=%s, visible=%s', (mode, phone, visible) => {
  const { narrow, view } = setupNavigation();
  narrow.mockReturnValue(phone);
  vi.spyOn(notify, 'useNotify').mockReturnValue({
    alerts: [alert('question')],
    telegram: { data: { pending: [] } },
  } as unknown as ReturnType<typeof notify.useNotify>);
  const matchMedia = window.matchMedia.bind(window);
  vi.spyOn(window, 'matchMedia').mockImplementation((query) => {
    const media = matchMedia(query);
    if (query.includes(`(display-mode: ${mode})`)) {
      Object.defineProperty(media, 'matches', { value: true });
    }
    return media;
  });
  if (mode === 'ios') {
    vi.stubGlobal('navigator', { userAgent: navigator.userAgent, standalone: true });
  }
  render(view());
  const reload = screen.queryByRole('button', { name: 'Reload page' });
  if (!visible) {
    expect(reload).toBeNull();
    return;
  }
  const find = screen.getByRole('button', { name: 'Go to a session' });
  const questions = screen.getByRole('button', { name: '1 pending question' });
  expect(questions.nextElementSibling).toBe(reload);
  expect(find.previousElementSibling).toBe(reload);
  const refresh = vi.fn();
  vi.stubGlobal('location', { reload: refresh });
  fireEvent.click(reload!);
  expect(refresh).toHaveBeenCalledTimes(1);
});

it('D3 updates the desktop and phone badges independently of forgotten jobs', async () => {
  const { narrow, view } = setupNavigation();
  const state = {
    alerts: [
      alert('question', {}, { seen: true }),
      alert('question', {}, { resolved: true }),
      alert('agent_alert'),
      alert('agent_alert', {}, { seen: true }),
    ],
    telegram: { data: { pending: [request('tg')] } },
  };
  const current = vi
    .spyOn(notify, 'useNotify')
    .mockReturnValue(state as unknown as ReturnType<typeof notify.useNotify>);
  const { rerender } = render(view());
  expect(screen.getByTitle('2 forgotten jobs').textContent).toBe('2');
  const badge = screen.getByText('Needs me').parentElement!.querySelector('sup')!;
  expect(badge.textContent).toBe('3');
  expect(badge.title).toBeTruthy();
  expect(badge.title).not.toContain('forgotten jobs');
  current.mockReturnValueOnce({
    alerts: [],
    telegram: { data: { pending: [] } },
  } as unknown as ReturnType<typeof notify.useNotify>);
  rerender(view(1));
  expect(screen.getByText('Needs me').parentElement!.querySelector('sup')).toBeNull();
  narrow.mockReturnValue(true);
  rerender(view(2));
  fireEvent.click(screen.getByRole('button', { name: 'Sections' }));
  const menu = await screen.findByRole('navigation', { name: 'Sections' });
  expect(within(menu).getByRole('button', { name: /Needs me/ }).textContent).toContain('3');
});

it.each([false, true])(
  'D1-D4 changes the Needs me badge from the page, phone=%s',
  async (phone) => {
    const { narrow, view } = setupNavigation();
    narrow.mockReturnValue(phone);
    const { alerts, pending, unread } = badgeInbox();
    const state = { alerts, telegram: { data: { pending } } };
    const current = state as unknown as ReturnType<typeof notify.useNotify>;
    vi.spyOn(notify, 'useNotify').mockReturnValue(current);
    vi.spyOn(notify, 'useOptionalNotify').mockReturnValue(current);
    vi.spyOn(sessions, 'fetchRuns').mockResolvedValue([]);
    vi.spyOn(tabs, 'usePageActive').mockReturnValue(true);
    vi.spyOn(tabs, 'useTabQueryUrl').mockReturnValue({
      read: () => new URLSearchParams('filter=agent_alerts'),
      write: vi.fn(),
      subscribe: () => () => {},
    });
    const key = 'flotilla.needs-me-badge';
    localStorage.removeItem(key);
    window.dispatchEvent(new StorageEvent('storage', { key, storageArea: localStorage }));
    const { unmount } = render(view(0, true));
    async function checkBadge(count: number) {
      if (phone) fireEvent.click(screen.getByRole('button', { name: 'Sections' }));
      const scope = phone
        ? within(await screen.findByRole('navigation', { name: 'Sections' }))
        : screen;
      if (count) {
        const badge = scope.getByTitle(count + ' items needing you');
        // jsdom does not finish the rolling digit transition.
        fireEvent.transitionEnd(within(badge).getByText(String(count)));
        await waitFor(() => expect(badge.textContent).toBe(String(count)));
      } else expect(scope.queryByTitle(/items needing you/)).toBeNull();
      if (phone) fireEvent.click(screen.getByRole('button', { name: /close/i }));
    }
    async function choose(label: string) {
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Badge alerts' }));
      fireEvent.click(await screen.findByText(label));
    }
    await checkBadge(7);
    await choose('Urgent alerts only');
    await checkBadge(5);
    expect(JSON.parse(localStorage.getItem(key)!)).toEqual({ mode: 'urgent' });
    unmount();
    const next = render(view(1, true));
    await checkBadge(5);
    await choose('All alerts');
    await checkBadge(7);
    await choose('No alerts');
    await checkBadge(3);
    const invalid = JSON.stringify({ mode: 'unexpected' });
    localStorage.setItem(key, invalid);
    act(() => {
      window.dispatchEvent(
        new StorageEvent('storage', { key, newValue: invalid, storageArea: localStorage }),
      );
    });
    await checkBadge(7);
    await choose('No alerts');
    state.alerts = unread;
    state.telegram.data.pending = [];
    next.rerender(view(2, true));
    await checkBadge(0);
    state.alerts = [];
    next.rerender(view(3, true));
    await checkBadge(0);
    await choose('All alerts');
    localStorage.removeItem(key);
  },
);
