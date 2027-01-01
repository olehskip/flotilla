// @vitest-environment jsdom
import { useResource } from '#board-ui';
import { fireEvent, render, renderHook, screen } from '@testing-library/react';
import { App } from 'antd';
import { expect, it, vi } from 'vitest';
import * as countdown from '../deploy/DeployCountdown';
import * as board from '../sessions/board';
import { Bell } from './Bell';
import * as model from './model';
import { NotifyDrawer } from './NotifyDrawer';
import * as notify from './NotifyProvider';
import { useNotifyPrefs } from './prefs';
import { Toasts } from './Toasts';

const oomAttributed = model.readAlert(
  {
    id: 'ua-oom-1',
    kind: 'oom_kill',
    session: 'worker',
    session_id: 'sid-w',
    text: 'OOM kill on local host (worker): python3 (pid 4210)',
    ts: '2026-12-25T16:55:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: {
      oom_id: 'ok1',
      source: 'dmesg',
      kind: 'process',
      host: null,
      pid: 4210,
      comm: 'python3',
      command: 'python3 train.py',
      rss_bytes: 2147483648,
      rss_mb: 2048,
    },
  },
  (s) => s,
);

const oomRemoteUnattr = model.readAlert(
  {
    id: 'ua-oom-2',
    kind: 'oom_kill',
    session: null,
    session_id: null,
    text: 'OOM kill on worker1.example.test (unattributed host process): java (pid 777)',
    ts: '2026-12-25T16:56:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: {
      oom_id: 'ok2',
      source: 'dmesg',
      kind: 'process',
      host: 'worker1.example.test',
      pid: 777,
      comm: 'java',
    },
  },
  (s) => s,
);

const oomLocalUnattr = model.readAlert(
  {
    id: 'ua-oom-3',
    kind: 'oom_kill',
    session: null,
    session_id: null,
    text: 'OOM kill on local host (unattributed host process)',
    ts: '2026-12-25T16:57:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: { oom_id: 'ok3', source: 'cgroup', kind: 'host', host: null, inferred: true },
  },
  (s) => s,
);

const alertDocker = model.readAlert(
  {
    id: 'ua-docker',
    kind: 'oom_kill',
    session: 'worker',
    session_id: 'sid-w',
    text: 'OOM kill on worker1.example.test',
    ts: '2026-12-25T16:55:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: {
      oom_id: 'ok1',
      source: 'docker',
      kind: 'container',
      host: 'worker1.example.test',
      pid: null,
      comm: 'trainer-box',
      command: 'python train.py --gpu',
      container: 'abcdef123456',
      image: 'pytorch:latest',
      finished_at: '2026-12-25T16:55:00Z',
      rss_bytes: 4294967296,
      rss_mb: 4096,
      run_id: 'r1',
      run_name: 'backfill',
    },
  },
  (s) => s,
);

const alertUnattr = model.readAlert(
  {
    id: 'ua-unattr',
    kind: 'oom_kill',
    session: null,
    session_id: null,
    text: 'OOM kill on local host',
    ts: '2026-12-25T16:56:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: {
      oom_id: 'ok2',
      source: 'dmesg',
      kind: 'process',
      host: null,
      pid: 9876,
      comm: 'bigproc',
      command: 'bigproc --all',
      rss_bytes: 1073741824,
      rss_mb: 1024,
    },
  },
  (s) => s,
);

const alertRunOom = model.readAlert(
  {
    id: 'ua-run-oom',
    kind: 'run',
    session: 'worker',
    session_id: 'sid-w',
    text: 'Run train-job failed: OOM-killed',
    ts: '2026-12-25T16:57:01Z',
    seen_ts: null,
    resolved_ts: null,
    data: {
      run_id: 'r1',
      name: 'train-job',
      state: 'failed',
      outcome: 'OOM-killed',
      oom_killed: true,
      oom_kill_id: 'ok1',
    },
  },
  (s) => s,
);

function notifications(alerts: model.UserAlert[], drawer: notify.DrawerTarget | null = null) {
  vi.spyOn(board, 'useBoard').mockReturnValue({
    board: { data: { sessions: { worker: { name: 'worker', id: 'sid-w', workspaces: [] } } } },
    workspaces: { data: [] },
    refresh: vi.fn(),
  } as unknown as ReturnType<typeof board.useBoard>);
  vi.spyOn(countdown, 'useDeployCountdown').mockReturnValue(null);
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json({})),
  );
  const openDrawer = vi.fn();
  vi.spyOn(notify, 'useNotify').mockReturnValue({
    messages: new Map(),
    missed: [],
    clearMissed: vi.fn(),
    alerts,
    telegram: renderHook(() => useResource<model.Telegram>()).result.current,
    refreshMessages: vi.fn(),
    refreshTelegram: vi.fn(),
    refreshAlerts: vi.fn(),
    recordAlertSeen: vi.fn(),
    toasts: drawer
      ? []
      : alerts.map(({ id }, i) => ({ id: 't' + (i + 1), type: 'alert', alertId: id })),
    closeToast: vi.fn(),
    closeAllToasts: vi.fn(),
    drawer,
    openDrawer,
  });
  return openDrawer;
}

it('D7 registers OOM kills for the board and Telegram with error styling and alerts enabled', () => {
  expect([...model.USER_ALERT_KINDS]).toContain('oom_kill');
  expect([...model.TELEGRAM_KINDS]).toContain('oom_kill');
  expect(model.ALERT_TITLES.oom_kill).toBe('OOM KILL');
  expect(model.alertColor(oomAttributed)).toBe('error');
  expect(renderHook(useNotifyPrefs).result.current.alerts.oom_kill).toBe(true);
});

it('D7 labels the session, remote host and local host in toasts and opens the attributed alert', () => {
  const openDrawer = notifications([oomAttributed, oomRemoteUnattr, oomLocalUnattr]);
  render(
    <App>
      <Toasts />
    </App>,
  );
  for (const label of ['worker', 'worker1.example.test', 'local host']) {
    expect(screen.getByText(label)).toBeTruthy();
  }
  fireEvent.click(screen.getByText(oomAttributed.text));
  expect(openDrawer.mock.calls).toEqual([[{ type: 'alert', id: 'ua-oom-1' }]]);
});

it('D7 labels the session, remote host and local host in the bell', async () => {
  notifications([oomAttributed, oomRemoteUnattr, oomLocalUnattr]);
  render(
    <App>
      <Bell />
    </App>,
  );
  fireEvent.click(screen.getByRole('button', { name: /Notifications/ }));
  for (const label of ['worker', 'worker1.example.test', 'local host']) {
    expect(await screen.findByText(label)).toBeTruthy();
  }
});

it.each([
  {
    alert: alertDocker,
    tokens: [
      'OOM kill on worker1.example.test',
      'worker',
      'trainer-box',
      'abcdef123456',
      'pytorch:latest',
      'docker',
      'backfill',
      'python train.py',
    ],
  },
  {
    alert: alertUnattr,
    tokens: [
      'OOM kill on local host',
      'Unattributed host process',
      'bigproc',
      '9876',
      'dmesg',
      'bigproc --all',
    ],
  },
])('D7 displays OOM details for $alert.id in the drawer', async ({ alert, tokens }) => {
  notifications([alert], { type: 'alert', id: alert.id });
  render(
    <App>
      <NotifyDrawer />
    </App>,
  );
  const drawer = await screen.findByRole('dialog');
  for (const token of tokens) expect(drawer.textContent).toContain(token);
});

it('D7 shows an error tag for an OOM-killed run in the drawer', async () => {
  notifications([alertRunOom], { type: 'alert', id: alertRunOom.id });
  render(
    <App>
      <NotifyDrawer />
    </App>,
  );
  expect((await screen.findByText('OOM-killed', { selector: '.ant-tag-error' })).textContent).toBe(
    'OOM-killed',
  );
});
