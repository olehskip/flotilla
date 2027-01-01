// @vitest-environment jsdom
import { App, ConfigProvider } from 'antd';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import * as router from '../../app/router';
import { markSessionSeen, setMessageAlertSettings } from '../sessions/model';
import * as board from '../sessions/board';
import * as messages from '../messages/model';
import * as model from './model';
import { alert, message, request } from './notify.fixtures';
import { NotifyProvider, useNotify } from './NotifyProvider';
import { setPrefs } from './prefs';
import { Bell } from './Bell';
import { ALERT_TITLES, alertColor, Toasts, useOpenAlert } from './Toasts';
import * as viewport from '../../ui/useNarrow';
import * as countdown from '../deploy/DeployCountdown';

const empty = {
  enabled: true,
  pending: [],
  linked: null,
  kinds: {} as model.Telegram['kinds'],
  muted_until: null,
};
const sessions = Object.fromEntries(
  ['a', 'b', 'c', 'd'].map((name) => [
    name,
    { id: name, name, workspaces: name === 'a' ? ['ws1'] : [] },
  ]),
);
beforeEach(() => {
  setPrefs({ on: true, messages: false, mutedUntil: 0, workspace: null, kinds: null });
  vi.spyOn(board, 'useBoard').mockReturnValue({
    board: { data: { sessions, workspaces: {} } },
    workspaces: { data: [{ id: 'ws1', name: 'WS1', sessions: ['a'] }] },
  } as unknown as ReturnType<typeof board.useBoard>);
  vi.spyOn(viewport, 'useNarrow').mockReturnValue(true);
  vi.spyOn(countdown, 'useDeployCountdown').mockReturnValue(null);
  vi.spyOn(messages, 'fetchMessagesAfter').mockResolvedValue({ items: [], cursor: 'm' });
  vi.spyOn(model, 'fetchUserAlerts').mockResolvedValue({ items: [], cursor: 'a' });
  vi.spyOn(model, 'fetchTelegram').mockResolvedValue(empty);
});

async function mount(children?: React.ReactNode) {
  let current: ReturnType<typeof useNotify>;
  function View() {
    current = useNotify();
    return children;
  }
  await act(async () => {
    render(
      <App>
        <NotifyProvider>
          <View />
        </NotifyProvider>
      </App>,
    );
  });
  async function poll(...items: messages.MessageRow[]) {
    vi.mocked(messages.fetchMessagesAfter).mockResolvedValueOnce({ items, cursor: 'next' });
    await act(async () => {
      await current.refreshMessages();
    });
  }
  return {
    get state() {
      return current;
    },
    poll,
    ids: () => current.toasts.map((t) => t.id),
  };
}

it('D2 closes all shown and waiting cards and marks both alerts seen', async () => {
  const seen = vi.fn(async (_url: string, _init: RequestInit) => Response.json({}));
  vi.stubGlobal('fetch', seen);
  const page = await mount(<Toasts />);
  act(() => setPrefs({ messages: true }));
  await page.poll(message('mid'));
  vi.mocked(model.fetchUserAlerts).mockResolvedValue({
    items: [alert('agent_alert', {}, { id: 'shown' }), alert('agent_alert', {}, { id: 'waiting' })],
    cursor: 'a2',
  });
  await act(async () => {
    await page.state.refreshAlerts();
  });
  expect(page.ids().sort()).toEqual(['a:shown', 'a:waiting', 'm:mid:new']);
  expect(screen.getByText('2 more waiting')).toBeTruthy();
  fireEvent.click(screen.getByText('Close all'));
  expect(page.ids()).toEqual([]);
  await waitFor(() =>
    expect(seen.mock.calls.map(([url, init]) => init.method + ' ' + url).sort()).toEqual([
      'POST /api/user-alerts/shown/seen',
      'POST /api/user-alerts/waiting/seen',
    ]),
  );
});

it('D9 routes ordinary, overdue and refused messages through filters and quiet mode', async () => {
  const initial = [message('old'), message('transition', 'ask')];
  vi.mocked(messages.fetchMessagesAfter).mockResolvedValueOnce({ items: initial, cursor: 'first' });
  const page = await mount(<Bell />);
  expect(page.state.missed).toEqual([]);
  expect(page.ids()).toEqual([]);
  const bell = () => screen.getByRole('button', { name: /Notifications/ });
  fireEvent.click(bell());
  fireEvent.click(await screen.findByText(/^Missed/));
  expect(await screen.findByText(/Messages between sessions/)).toBeTruthy();
  await page.poll(
    ...initial,
    message('first', 'ask'),
    message('second'),
    message('third', 'tell'),
    {
      via: 'user',
      key: 'user',
      kind: null,
      from: 'user',
      to: 'a',
      sent: initial[0].sent,
      text: 'user',
    },
    message('ref', 'refuse'),
    message('late', 'ask', 'overdue'),
  );
  expect(page.state.missed).toEqual(['third', 'second', 'first']);
  expect(page.ids().sort()).toEqual([expect.stringMatching(/^m:late:(new|overdue)$/), 'm:ref:new']);
  vi.mocked(model.fetchUserAlerts).mockResolvedValue({ items: [alert('question')], cursor: 'a2' });
  vi.mocked(model.fetchTelegram).mockResolvedValue({ ...empty, pending: [request('first')] });
  await act(async () => {
    await Promise.all([page.state.refreshAlerts(), page.state.refreshTelegram()]);
  });
  expect(page.ids()).toContain('a:question');
  expect(page.ids().filter((id) => id.startsWith('t:'))).toHaveLength(1);
  expect(screen.getByText('Missed (3)')).toBeTruthy();
  for (const key of ['first', 'second', 'third']) expect(document.body.textContent).toContain(key);
  expect(bell().getAttribute('aria-label')).not.toContain('toasts off');
  expect(bell().classList.contains('flotilla-bell-quiet')).toBe(false);
  expect(document.querySelector('.ant-badge-count')?.getAttribute('title')).toBe('5');
  await page.poll(message('transition', 'ask', 'overdue'));
  expect(page.ids()).toContain('m:transition:overdue');
  expect(page.state.missed).toEqual(['third', 'second', 'first']);
  const previous = page.ids();
  act(() => setPrefs({ workspace: 'ws1', kinds: ['ask'] }));
  await page.poll(
    message('other'),
    { ...message('outside', 'ask'), from: 'c', to: 'd' },
    { ...message('refused', 'refuse'), from: 'c', to: 'd' },
    message('match', 'ask'),
  );
  expect(page.state.missed).toEqual(['match', 'third', 'second', 'first']);
  expect(page.ids()).toEqual(previous);
  act(() => setPrefs({ on: false, kinds: null, workspace: null }));
  await page.poll(
    message('old', 'info', 'overdue'),
    message('ordinary'),
    message('rejected', 'refuse'),
    message('overdue', 'ask', 'overdue'),
  );
  expect(page.state.missed).toHaveLength(8);
  expect(page.state.missed.slice(0, 4).sort()).toEqual(['old', 'ordinary', 'overdue', 'rejected']);
  expect(bell().classList.contains('flotilla-bell-quiet')).toBe(true);
  expect(page.ids()).toEqual(previous);
  act(() => setPrefs({ on: true, mutedUntil: Date.now() + 600000 }));
  await page.poll(message('muted', 'refuse'));
  expect(page.state.missed).toHaveLength(9);
  expect(page.state.missed[0]).toBe('muted');
  expect(page.ids()).toEqual(previous);
  expect(bell().classList.contains('flotilla-bell-quiet')).toBe(true);
});

it('D9 clears overdue toasts and retains just the newest 200 missed messages', async () => {
  vi.mocked(messages.fetchMessagesAfter).mockResolvedValueOnce({
    items: [message('late', 'ask')],
    cursor: 'first',
  });
  const page = await mount();
  await page.poll(message('late', 'ask', 'overdue'));
  expect(page.ids()).toEqual(['m:late:overdue']);
  await page.poll(message('late', 'ask', 'closed'));
  expect(page.ids()).toEqual([]);
  await page.poll(...Array.from({ length: 210 }, (_, i) => message('k' + i)));
  expect(page.state.missed).toEqual(Array.from({ length: 200 }, (_, i) => 'k' + (209 - i)));
});

it('D8 persists the Bell messages switch on phones', async () => {
  await mount(<Bell />);
  fireEvent.click(screen.getByRole('button', { name: /Notifications/ }));
  fireEvent.click(await screen.findByText('Settings'));
  const toggle = await screen.findByRole('switch', { name: 'Messages between sessions' });
  expect(toggle.getAttribute('aria-checked')).toBe('false');
  fireEvent.click(toggle);
  expect(JSON.parse(localStorage.getItem('flotilla.notify')!)).toMatchObject({
    messages: true,
    messagesChosen: true,
  });
});

it.each(['approve', 'reject'] as const)(
  'D23 preserves pending requests on failure and sends the replacement identity on %s',
  async (step) => {
    const page = await mount(<Bell />);
    const alice = request('first');
    const bob = { ...request('replacement'), first_name: 'Bob', username: null, user_id: 43 };
    const refresh = async (data: model.Telegram | null) => {
      vi.mocked(model.fetchTelegram).mockResolvedValue(data as model.Telegram);
      await act(async () => {
        await page.state.refreshTelegram();
      });
    };
    await refresh({ ...empty, pending: [alice] });
    await refresh(null);
    expect(page.state.telegram.error).toBe('Empty Telegram settings response');
    expect(page.state.telegram.data?.pending).toEqual([alice]);
    await refresh({ ...empty, pending: [bob] });
    fireEvent.click(screen.getByRole('button', { name: /Notifications/ }));
    expect(await screen.findByText(/Bob/)).toBeTruthy();
    expect(screen.queryByText(/alice/i)).toBeNull();
    const decision = vi.fn(async (_url: string, _init: RequestInit) => Response.json({}));
    vi.stubGlobal('fetch', decision);
    fireEvent.click(screen.getByText(step === 'approve' ? 'Accept' : 'Reject'));
    await waitFor(() => expect(decision).toHaveBeenCalledOnce());
    const [[url, post]] = decision.mock.calls;
    expect(post.method).toBe('POST');
    expect(url).toBe('/api/telegram/' + step);
    expect(JSON.parse(String(post.body))).toEqual({
      chat_id: bob.chat_id,
      request_id: bob.request_id,
    });
    await refresh({ ...empty, linked: { ...bob, name: 'Bob' } });
    fireEvent.click(screen.getByText('Telegram'));
    expect(document.body.textContent).toContain('Bob');
  },
);

it('separates device settings from Telegram and saves message preferences locally', async () => {
  setPrefs({ messages: true });
  await mount(<Bell />);
  fireEvent.click(screen.getByRole('button', { name: 'Notifications' }));
  fireEvent.click(await screen.findByText('Settings'));
  const note = await screen.findByText('These settings apply to this device only.');
  const title = screen.getByText('Toasts');
  const toggle = screen.getByRole('switch', { name: 'Messages between sessions' });
  expect(note.compareDocumentPosition(title) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(title.compareDocumentPosition(toggle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(toggle.getAttribute('aria-checked')).toBe('true');
  fireEvent.click(toggle);
  expect(JSON.parse(localStorage.getItem('flotilla.notify')!).messages).toBe(false);
  fireEvent.click(screen.getByText('Telegram'));
  expect(
    await screen.findByText(
      'These settings are stored on the server and apply to the Telegram chat everywhere.',
    ),
  ).toBeTruthy();
});

it('keeps alert and urgent message toasts while ordinary messages go to Missed', async () => {
  vi.mocked(messages.fetchMessagesAfter).mockResolvedValueOnce({
    items: [message('m0')],
    cursor: 'first',
  });
  const page = await mount();
  await page.poll(
    message('m0', 'info', 'overdue'),
    message('m1', 'request'),
    message('ref', 'refuse'),
  );
  const items = [
    alert('question'),
    alert('long_tool', { since: new Date(Date.now() - 900000).toISOString() }),
    alert('usage', { threshold: 25, remaining: 25 }),
    alert('telegram_intruder'),
    alert('session_error'),
    alert('run'),
  ];
  vi.mocked(model.fetchUserAlerts).mockResolvedValueOnce({ items, cursor: 'next' });
  await act(async () => {
    await page.state.refreshAlerts();
  });
  expect(page.state.missed).toEqual(['m1']);
  expect(page.ids().sort()).toEqual(
    [...items.map((item) => 'a:' + item.id), 'm:ref:new', 'm:m0:overdue'].sort(),
  );
  act(() => setPrefs({ messages: true }));
  await page.poll(message('m2'));
  expect(page.state.missed).toEqual(['m1']);
  expect(page.ids()).toContain('m:m2:new');
});

function newMessage(preview = 'Ready') {
  return alert(
    'new_message',
    {
      reply_ts: '2026-12-15T10:00:00.000Z',
      first_unread_ts: '2026-12-15T10:00:00.000Z',
      unread_count: 1,
      delay_minutes: 5,
      preview,
    },
    {
      id: 'ua-nm-1',
      text: 'Unread for 5 min: ' + preview,
      seen_ts: null,
      resolved_ts: null,
      ts: '2026-12-15T10:05:00.000Z',
    },
  );
}

it('D1 registers new messages and exposes their toast and session actions', () => {
  expect(model.USER_ALERT_KINDS).toContain('new_message');
  expect(model.TELEGRAM_KINDS).toContain('new_message');
  expect(ALERT_TITLES.new_message).toBe('NEW MESSAGE');
  expect(alertColor(newMessage('All done'))).toBe('warning');
  expect(setMessageAlertSettings).toBeTypeOf('function');
  expect(markSessionSeen).toBeTypeOf('function');
});

it('D2 sends the seen timestamp, an empty body for null and a zero alert delay', async () => {
  const ts = '2026-12-15T10:05:00.000Z';
  const post = vi.fn(async (_url: string, _init: RequestInit) =>
    Response.json({ chat_seen_ts: ts, changed: true, resolved: 0 }),
  );
  vi.stubGlobal('fetch', post);
  await markSessionSeen('w1', ts);
  await markSessionSeen('w1', null);
  await setMessageAlertSettings(
    'w1',
    { new_message_alert: true, new_message_alert_minutes: 0 },
    new AbortController().signal,
  );
  expect(
    post.mock.calls.map(([url, init]) => [url, init.method, JSON.parse(String(init.body))]),
  ).toEqual([
    ['/api/sessions/w1/seen', 'POST', { ts }],
    ['/api/sessions/w1/seen', 'POST', {}],
    [
      '/api/sessions/w1/message-alert-settings',
      'POST',
      { new_message_alert: true, new_message_alert_minutes: 0 },
    ],
  ]);
});

async function raise(item: model.UserAlert, children?: React.ReactNode) {
  vi.mocked(viewport.useNarrow).mockReturnValue(false);
  const page = await mount(
    <ConfigProvider theme={{ token: { motion: false } }}>
      <Bell />
      {children}
    </ConfigProvider>,
  );
  vi.mocked(model.fetchUserAlerts).mockResolvedValue({ items: [item], cursor: 'c1' });
  await act(async () => {
    await page.state.refreshAlerts();
  });
  return page;
}

const bell = () => screen.getByRole('button', { name: /^Notifications/ });
const badge = () => document.querySelector('.ant-badge-count')?.getAttribute('title');

async function raiseForOpening(item: model.UserAlert, background?: boolean) {
  const navigate = vi.spyOn(router, 'navigate').mockImplementation(() => {});
  const post = vi.fn(async (_url: string, _init: RequestInit) => Response.json({ ok: true }));
  vi.stubGlobal('fetch', post);
  function Open() {
    const open = useOpenAlert();
    return <button onClick={() => open(item, background)}>Open alert</button>;
  }
  const page = await raise(
    newMessage(),
    <>
      <Toasts />
      <Open />
    </>,
  );
  return {
    page,
    async click() {
      await act(async () => {
        fireEvent.click(screen.getByText('Open alert'));
      });
      expect(post.mock.calls.map(([url, init]) => [url, init.method])).toEqual([
        ['/api/user-alerts/ua-nm-1/seen', 'POST'],
      ]);
      return navigate.mock.calls.map(([url, options]) => [url, options?.background]);
    },
  };
}

it('D3 removes the new message toast and clears the bell on resolution', async () => {
  const item = newMessage();
  const { page, click } = await raiseForOpening(item);
  expect(bell().getAttribute('aria-label')).toBe('Notifications, 1 new');
  expect(badge()).toBe('1');
  expect(page.ids()).toEqual(['a:ua-nm-1']);
  const ts = '2026-12-15T10:05:30.000Z';
  vi.mocked(model.fetchUserAlerts).mockResolvedValue({
    items: [{ ...item, seen: true, resolved: true, seen_ts: ts, resolved_ts: ts }],
    cursor: 'c2',
  });
  await act(async () => {
    await page.state.refreshAlerts();
  });
  expect(page.ids()).toEqual([]);
  expect(bell().getAttribute('aria-label')).toBe('Notifications');
  expect(badge()).toBeUndefined();
  expect(await click()).toEqual([['/sessions/w1', false]]);
  expect(page.state.drawer).toBeNull();
});

it.each(['allow', 'deny'])(
  'D4 clears the bell on %s without waiting for a poll',
  async (decision) => {
    vi.useFakeTimers({ toFake: ['setInterval', 'setTimeout'] });
    try {
      const item: model.UserAlert = {
        ...newMessage(),
        kind: 'session_start',
        text: 'Start worker',
        data: {
          request_id: 'r1',
          status: 'pending_approval',
          name: 'worker',
          driver: 'claude',
          speaks_to: [],
        },
      };
      const decisions: string[] = [];
      vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
        if (url === '/api/session-start-requests/r1/decision' && init.method === 'POST') {
          decisions.push(JSON.parse(String(init.body)).decision);
          return Response.json({
            request_id: 'r1',
            status: decision === 'allow' ? 'starting' : 'denied',
          });
        }
        return Response.json({ ok: true });
      });
      const page = await raise(item);
      fireEvent.click(bell());
      expect(bell().getAttribute('aria-label')).toBe('Notifications, 1 new');
      expect(badge()).toBe('1');
      await act(async () => {
        fireEvent.click(
          screen.getByRole('button', { name: new RegExp('^' + decision + '$', 'i') }),
        );
      });
      expect(bell().getAttribute('aria-label')).toBe('Notifications');
      expect(badge()).toBeUndefined();
      expect(page.state.alerts[0].seen).toBe(true);
      expect(decisions).toEqual([decision]);
    } finally {
      vi.useRealTimers();
    }
  },
);

it.each([
  ['question', 'w1', false],
  ['provider_incident', null, false],
  ['question', 'w1', true],
  ['new_message', 'w1', true],
] as const)('D5 opens %s for %s with background=%s', async (kind, session, background) => {
  const item = { ...newMessage(), kind, session };
  const { page, click } = await raiseForOpening(item, background);
  expect(await click()).toEqual(background ? [['/sessions/w1', true]] : []);
  expect(page.state.drawer).toEqual(background ? null : { type: 'alert', id: item.id });
});
