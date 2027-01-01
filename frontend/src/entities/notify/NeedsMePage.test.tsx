// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App } from 'antd';
import { beforeEach, expect, it, vi } from 'vitest';
import * as tabs from '../../app/tabs';
import * as board from '../sessions/board';
import * as sessions from '../sessions/model';
import * as resource from '../sessions/useSessionResource';
import * as notify from './NotifyProvider';
import * as model from './model';
import { AlertCard } from './AlertCard';
import { AlertView } from './NotifyDrawer';
import { NeedsMePage } from './NeedsMePage';
import { alert, badgeInbox, request, run, ts } from './notify.fixtures';

const sessionMap = Object.fromEntries(
  ['w1', 'w2', 'stopped', 'incapable'].map((name) => [
    name,
    {
      name,
      id: name,
      running: name !== 'stopped',
      capabilities: { questions: name !== 'incapable' },
      attention: [],
      flags: [],
      workspaces: [],
    },
  ]),
);
const refresh = vi.fn(async () => {});
const refreshAlerts = vi.fn(async () => {});
const refreshTelegram = vi.fn(async () => {});
const openDrawer = vi.fn();
const recordAlertSeen = vi.fn();
const read = { seen: true };
const done = { resolved: true };
const intruder = alert(
  'telegram_intruder',
  { user_id: 77, username: 'mallory', text: 'hello' },
  { session: null },
);
const incident = alert(
  'provider_incident',
  { incident_id: 'issue', hold_generation: 2, status: 'held', cause: 'account_hold' },
  { session: null, seen: true },
);
const secret = alert('secret_request', {
  secret_request_id: 'secret',
  env_var: 'API_KEY',
  name: 'API_KEY',
  label: 'Key',
  state: 'pending',
});
const prompt = alert('question', {}, { id: 'Deploy now?' });

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(notify, 'useNotify').mockReturnValue({
    alerts: [],
    refreshAlerts,
  } as unknown as ReturnType<typeof notify.useNotify>);
  vi.spyOn(tabs, 'useTabQueryUrl').mockReturnValue({
    read: () => new URLSearchParams(location.search),
    write: (params) => {
      history.replaceState(null, '', '/needs-me?' + params);
      window.dispatchEvent(new Event('popstate'));
    },
    subscribe: (listener) => {
      window.addEventListener('popstate', listener);
      return () => window.removeEventListener('popstate', listener);
    },
  });
  vi.spyOn(board, 'useBoard').mockReturnValue({
    board: { data: { sessions: sessionMap } },
    refresh,
  } as unknown as ReturnType<typeof board.useBoard>);
  vi.spyOn(sessions, 'fetchRuns').mockResolvedValue([]);
  vi.spyOn(tabs, 'usePageActive').mockReturnValue(true);
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json({ text: 'Log line', truncated: false })),
  );
});

async function page(
  alerts: model.UserAlert[] = [],
  search = '',
  pending: model.TelegramRequest[] = [],
) {
  history.replaceState(null, '', '/needs-me' + search);
  const state = {
    alerts,
    telegram: { data: { pending } },
    refreshAlerts,
    refreshTelegram,
    recordAlertSeen,
    openDrawer,
  } as unknown as ReturnType<typeof notify.useNotify>;
  vi.spyOn(notify, 'useNotify').mockReturnValue(state);
  vi.spyOn(notify, 'useOptionalNotify').mockReturnValue(state);
  const view = render(
    <App>
      <NeedsMePage />
    </App>,
  );
  await act(async () => {});
  return view;
}

it('D8 keeps new badges optional on plain, inline, bell and compact cards', () => {
  const entry = alert('agent_alert');
  const { rerender } = render(<AlertCard alert={entry}>body</AlertCard>);
  expect(screen.queryByText('new')).toBeNull();
  expect(screen.queryByRole('button')).toBeNull();
  const action = <button>Mark read</button>;
  rerender(
    <AlertCard alert={entry} action={action} showNewBadge>
      body
    </AlertCard>,
  );
  expect(screen.getByText('new')).toBeTruthy();
  expect(screen.getByText('Mark read').closest('.ant-flex-justify-space-between')).toBeTruthy();
  for (const a of [{ ...entry, seen: true }, alert('question', { dismissed_ts: ts })]) {
    rerender(
      <AlertCard alert={a} action={action} showNewBadge>
        body
      </AlertCard>,
    );
    expect(screen.queryByText('new')).toBeNull();
    expect(screen.getByText('Mark read')).toBeTruthy();
  }
  rerender(
    <AlertCard alert={entry} action={action} open={vi.fn()}>
      body
    </AlertCard>,
  );
  expect(screen.getByText('new')).toBeTruthy();
  expect(screen.getByText('Mark read')).toBeTruthy();
  rerender(
    <AlertCard alert={entry} compact>
      body
    </AlertCard>,
  );
  expect(screen.getByText('ALERT')).toBeTruthy();
  expect(screen.getByText('body')).toBeTruthy();
});

const context = { session: null, sessions: new Set(['w1']) };
it.each([
  alert('session_start', { request_id: 'req', status: 'denied', name: 'w2' }, done),
  { ...intruder, ...done },
  { ...incident, ...done, seen: false, data: { ...incident.data, status: 'closed' as const } },
  alert('run', { run_id: 'job', state: 'failed' }),
  alert('oom_kill', { comm: 'python', pid: 10 }),
  alert('guardrail', { rule: 'restricted', command: 'example' }),
  alert('bug_report', {}, { text: 'Found a bug' }),
])('D8 forwards inline actions and new badges for $kind', (entry) => {
  render(<AlertView {...context} alert={entry} inlineCard action={<button>Mark read</button>} />);
  expect(screen.getByText('Mark read')).toBeTruthy();
  expect(screen.getByText('new')).toBeTruthy();
  if (entry.resolved) expect(screen.queryByText('resolved')).toBeNull();
  if (entry.kind === ('bug_report' as model.UserAlertKind)) {
    expect(screen.getByText('BUG REPORT')).toBeTruthy();
    expect(document.body.textContent).toContain('Found a bug');
  }
});

it('D8 distinguishes inline resource titles from drawer labels and closes dismissed questions', () => {
  const warning = alert('resource', { level: 'warning' });
  const { rerender } = render(<AlertView {...context} alert={warning} />);
  expect(screen.getByText('WARNING')).toBeTruthy();
  expect(screen.queryByText('RESOURCE WARNING')).toBeNull();
  for (const level of ['warning', 'critical'] as const) {
    rerender(<AlertView {...context} alert={alert('resource', { level })} inlineCard />);
    expect(screen.getByText('RESOURCE ' + level.toUpperCase())).toBeTruthy();
  }
  rerender(<AlertView {...context} alert={alert('question', { dismissed_ts: ts })} inlineCard />);
  expect(screen.getByText('Dismissed')).toBeTruthy();
  expect(screen.queryByText(/^(Submit|Dismiss)$/)).toBeNull();
});

it('D8 handles every alert inline and marks one card read without opening the drawer', async () => {
  const mark = vi.mocked(fetch);
  const driver = ['w1', 'stopped', 'incapable'].map((session) =>
    alert(
      'question',
      {},
      {
        session,
        id: session + ' prompt?',
        seen: true,
        data: { driver_question_id: session, kind: 'permission', source: 'driver' },
        questions: [{ question: session + ' prompt?', options: ['Allow once', 'Deny once'] }],
      },
    ),
  );
  const approvals = (['session_start', 'peer_graph', 'session_control'] as const).map((kind) =>
    alert(kind, {
      request_id: kind,
      status: 'pending_approval',
      name: 'worker',
      action: 'add',
      a: 'w1',
      b: 'w2',
      target_name: 'w1',
      tool: 'reload_session',
    }),
  );
  const ordinary = (
    [
      'agent_alert',
      'run',
      'oom_kill',
      'guardrail',
      'resource',
      'session_error',
      'usage',
      'long_tool',
      'new_message',
    ] as const
  ).map((kind) => alert(kind, {}, { text: kind + ' detail' }));
  await page([prompt, ...driver, secret, ...approvals, incident, intruder, ...ordinary], '', [
    request('tg'),
  ]);
  expect(screen.getAllByText('Submit')).toHaveLength(2);
  expect(screen.getAllByText('Dismiss')).toHaveLength(1);
  for (const name of ['Allow', 'Deny']) expect(screen.getAllByText(name)).toHaveLength(3);
  for (const name of [
    'Provide',
    'Decline',
    'Decline with reason',
    'Accept',
    'Reject',
    'Resume queued work',
    'Block',
    'TELEGRAM',
  ])
    expect(screen.getByText(name)).toBeTruthy();
  expect(document.querySelector('input[type=password]')).toBeTruthy();
  expect(document.body.textContent).toMatch(/alice/i);
  expect(document.body.textContent).not.toMatch(/(stopped|incapable) prompt/);
  for (const row of ordinary) expect(document.body.textContent).toContain(row.text);
  expect(document.querySelector('a[href="/sessions/w1"]')).toBeTruthy();
  const buttons = screen.getAllByText('Mark read');
  expect(buttons).toHaveLength(15);
  fireEvent.click(buttons[0]);
  await waitFor(() => expect(refreshAlerts).toHaveBeenCalled());
  expect(mark).toHaveBeenCalledOnce();
  expect(mark).toHaveBeenCalledWith(
    expect.stringMatching(/^\/api\/user-alerts\/[^/]+\/seen$/),
    expect.objectContaining({ method: 'POST' }),
  );
  expect(openDrawer).not.toHaveBeenCalled();
});

it('D9 polls every three seconds while active, preserving equal run references', async () => {
  const polling = vi.spyOn(resource, 'useSessionResource');
  vi.mocked(sessions.fetchRuns).mockImplementation(async () => [run('running')]);
  const { rerender } = await page();
  const [load, options] = polling.mock.calls[0];
  expect(options).toMatchObject({ intervalMs: 3000, enabled: true });
  const signal = new AbortController().signal;
  const first = await load(signal, null);
  expect(first).toEqual([run('running')]);
  expect(await load(signal, first)).toBe(first);
  vi.mocked(tabs.usePageActive).mockReturnValue(false);
  polling.mockClear();
  rerender(
    <App>
      <NeedsMePage />
    </App>,
  );
  expect(polling.mock.calls[0][1].enabled).toBe(false);
});

it('D9 displays run details and opens logs by button and name', async () => {
  vi.mocked(sessions.fetchRuns).mockResolvedValue([
    run('running', {
      name: 'Backfill index',
      progress: {
        done: 40,
        total: 100,
        unit: 'rows',
        rate: '10 rows/s',
        eta: '6s',
        note: 'Shard 2 of 5',
      },
      from_before_restart: true,
    }),
    run('paused', { name: 'Nightly sync', session: 'w2', pause_reason: 'quota limit' }),
    run('failed', { oom_killed: true, outcome: 'exit 137', summary: { processed: 50 } }),
  ]);
  await page([], '?handled=1');
  for (const label of [
    'running',
    'paused',
    'failed',
    'before restart',
    'OOM-killed',
    '10 rows/s',
    '6s',
    'Shard 2 of 5',
    'paused: quota limit',
    'exit 137',
    'processed=50',
  ])
    expect(document.body.textContent).toContain(label);
  for (const name of ['w1', 'w2'])
    expect(document.querySelector('a[href="/sessions/' + name + '"]')).toBeTruthy();
  expect(document.querySelectorAll('.ant-progress')).toHaveLength(1);
  const buttons = screen.getAllByText('View log');
  expect(buttons).toHaveLength(3);
  fireEvent.click(buttons[0]);
  expect(await screen.findByText('Backfill index · Log')).toBeTruthy();
  for (const label of ['Search log', 'Copy log path'])
    expect(screen.getByLabelText(label)).toBeTruthy();
  expect(screen.getByText('Stop')).toBeTruthy();
  fireEvent.click(screen.getByText('Nightly sync'));
  expect(await screen.findByText('Nightly sync · Log')).toBeTruthy();
});

it('D10 toggles handled cards in the URL, marks all read and refreshes every source', async () => {
  const mark = vi.mocked(fetch);
  const alerts = [alert('agent_alert'), alert('agent_alert', {}, { ...read, id: 'handled note' })];
  const { rerender } = await page(alerts);
  expect(screen.getByRole('heading', { name: 'Needs me', level: 1 })).toBeTruthy();
  const all = () => screen.getByText('Mark all read').closest('button')!;
  expect(all().disabled).toBe(false);
  const toggle = screen.getByLabelText('Show handled');
  expect(toggle.getAttribute('aria-checked')).toBe('false');
  expect(screen.queryByText('handled note')).toBeNull();
  fireEvent.click(toggle);
  expect(screen.getByText('handled note')).toBeTruthy();
  expect(location.search).toBe('?handled=1');
  fireEvent.click(toggle);
  expect(location.search).toBe('');
  fireEvent.click(all());
  await waitFor(() => expect(mark).toHaveBeenCalledOnce());
  expect(mark).toHaveBeenCalledWith(
    '/api/user-alerts/seen',
    expect.objectContaining({ method: 'POST' }),
  );
  vi.mocked(sessions.fetchRuns).mockClear();
  fireEvent.click(screen.getByText('Refresh'));
  await waitFor(() => expect(sessions.fetchRuns).toHaveBeenCalled());
  for (const fn of [refreshAlerts, refreshTelegram, refresh]) expect(fn).toHaveBeenCalled();
  alerts[0].seen = true;
  rerender(
    <App>
      <NeedsMePage />
    </App>,
  );
  expect(all().disabled).toBe(true);
});

it('D10 shows nonzero counts and syncs the selected pill with the URL', async () => {
  vi.mocked(sessions.fetchRuns).mockResolvedValue([run('stalled')]);
  await page([prompt, secret, alert('session_error')]);
  const pills = Array.from(document.querySelectorAll('button[aria-pressed]'));
  const selected = () => pills.filter((p) => p.getAttribute('aria-pressed') === 'true');
  expect(pills.map((p) => p.textContent)).toEqual(
    [
      /^All.*4/,
      /^Questions & Approvals.*2/,
      /^Agent alerts$/,
      /^Tracked runs.*1/,
      /^Alerts.*1/,
    ].map((re) => expect.stringMatching(re)),
  );
  expect(selected()).toEqual([pills[0]]);
  fireEvent.click(pills[1]);
  expect(selected()).toEqual([pills[1]]);
  expect(location.search).toBe('?filter=questions');
  fireEvent.click(pills[0]);
  expect(location.search).toBe('');
});

it.each([
  ['runs', 'Tracked runs'],
  ['invalid', 'All'],
])('D10 initializes filter=%s and handled from the URL', async (filter, label) => {
  await page([], '?filter=' + filter + '&handled=1');
  expect(document.querySelector('[aria-pressed=true]')?.textContent).toBe(label);
  expect(screen.getByLabelText('Show handled').getAttribute('aria-checked')).toBe('true');
});

it.each([
  ['all', /Nothing needs you right now./],
  ['questions', /no\b.*question/i],
  ['agent_alerts', /no\b.*agent alert/i],
  ['runs', /no\b.*run/i],
  ['alerts', /no\b.*alert/i],
] as const)(
  'D10 offers handled items only in the selected empty scope %s',
  async (filter, empty) => {
    vi.mocked(sessions.fetchRuns).mockResolvedValue([run('ended')]);
    await page(
      [
        alert('question', {}, done),
        alert('agent_alert', {}, read),
        alert('session_error', {}, read),
      ],
      '?filter=' + filter,
    );
    expect(screen.getByText(empty)).toBeTruthy();
    fireEvent.click(screen.getByText('Show handled items'));
    expect(screen.queryByText(empty)).toBeNull();
  },
);

it.each(['all', 'runs'])(
  'D10 omits the shortcut for empty %s with no matching history',
  async (filter) => {
    await page(filter === 'runs' ? [alert('agent_alert', {}, read)] : [], '?filter=' + filter);
    expect(screen.getByText(/Nothing needs you right now|no\b.*run/i)).toBeTruthy();
    expect(screen.queryByText('Show handled items')).toBeNull();
  },
);

it('D10 isolates failed run polling and retries without hiding alerts', async () => {
  vi.mocked(sessions.fetchRuns).mockRejectedValueOnce(new Error('HTTP 500'));
  await page([prompt, alert('agent_alert'), alert('session_error')]);
  expect(screen.getByRole('alert').textContent).toContain('HTTP 500');
  for (const text of ['Deploy now?', 'agent_alert', 'session_error'])
    expect(document.body.textContent).toContain(text);
  fireEvent.click(screen.getByText('Retry'));
  await waitFor(() => expect(sessions.fetchRuns).toHaveBeenCalledTimes(2));
});

it('D5 preserves filters, unread cards and delivery settings when hiding alerts from the badge', async () => {
  const { alerts, pending } = badgeInbox();
  const search = '?filter=agent_alerts&handled=1';
  const delivery = '{"messages":true,"on":true}';
  localStorage.setItem('flotilla.notify', delivery);
  await page(alerts, search, pending);
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Badge alerts' }));
  fireEvent.click(await screen.findByText('No alerts'));
  expect(JSON.parse(localStorage.getItem('flotilla.needs-me-badge')!)).toEqual({ mode: 'none' });
  expect(location.search).toBe(search);
  expect(screen.getByLabelText('Show handled').getAttribute('aria-checked')).toBe('true');
  expect(document.querySelector('[aria-pressed=true]')?.textContent).toBe('Agent alerts (2)');
  const pills = Array.from(
    document.querySelectorAll('button[aria-pressed]'),
    (button) => button.textContent,
  );
  expect(pills).toEqual(
    expect.arrayContaining(['All (7)', 'Questions & Approvals (3)', 'Alerts (2)']),
  );
  for (const text of ['Ordinary update', 'Urgent update'])
    expect(screen.getByText(text)).toBeTruthy();
  expect(screen.getAllByText('Mark read')).toHaveLength(2);
  expect(recordAlertSeen).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
  expect(localStorage.getItem('flotilla.notify')).toBe(delivery);
  localStorage.removeItem('flotilla.notify');
  localStorage.removeItem('flotilla.needs-me-badge');
});
