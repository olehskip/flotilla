import { expect, it } from 'vitest';
import * as model from './model';
import {
  countNeedsMe,
  NEEDS_ME_FILTERS,
  NEEDS_ME_FILTER_LABELS,
  parseNeedsMeFilter,
  selectNeedsMe,
} from './needsMe';
import { alert, badgeInbox, request, run, ts } from './notify.fixtures';

const managers = ['session_start', 'peer_graph', 'session_control'] as const;
const telegram = [
  'question',
  'secret_request',
  'long_tool',
  'usage',
  'session_error',
  'run',
  'agent_alert',
  'resource',
  'oom_kill',
  'new_message',
  'guardrail',
  'provider_incident',
] as const;
const kinds = [
  ...telegram.slice(0, 4),
  'telegram_intruder',
  ...telegram.slice(4),
  ...managers,
] as const;
const unknown = alert('bug_report');

it('D4 registers categories, Telegram routing and default preferences', () => {
  expect(model.USER_ALERT_KINDS).toEqual(kinds);
  expect(model.TELEGRAM_KINDS).toEqual([...telegram, 'messages']);
  expect(model.defaultAlerts).toEqual(Object.fromEntries(kinds.map((kind) => [kind, true])));
  expect(model.ALERT_TITLES).toMatchObject({
    question: 'QUESTION',
    agent_alert: 'ALERT',
    session_control: 'SESSION CONTROL',
  });
  for (const kind of [...kinds, 'bug_report'] as const) {
    const entry = alert(kind);
    const category = ['question', 'secret_request', ...managers].includes(kind)
      ? 'questions'
      : kind === 'agent_alert'
        ? 'agent_alerts'
        : 'alerts';
    expect(model.alertNeedsMeCategory(entry)).toBe(category);
    if (category !== 'alerts') expect(model.alertSpec(entry).needsMe).toBe(category);
  }
});

it('D4 labels unknown alerts without registering them', () => {
  expect(model.alertSpec(unknown)).toEqual({ title: 'BUG REPORT' });
  expect(model.alertSpec({ ...unknown, kind: 'custom_weird_kind' as model.UserAlertKind })).toEqual(
    { title: 'CUSTOM WEIRD KIND' },
  );
  expect(model.alertTitle(unknown)).toBe('BUG REPORT');
  expect(model.alertTitle(unknown, true)).toBe('BUG REPORT');
  expect(model.alertColor(unknown)).toBe('error');
  expect(model.alertSource(unknown)).toBe('w1');
  expect(model.alertSource({ ...unknown, session: null })).toBe('flotilla');
  expect(model.isManagerApproval(unknown)).toBe(false);
  expect(model.ALERT_TITLES).not.toHaveProperty('bug_report');
});

it('D4 labels permissions, resource severity, escalation and alert sources', () => {
  expect(model.alertTitle(alert('question', { kind: 'permission' }))).toBe('PERMISSION');
  const critical = alert('resource', { level: 'critical' });
  expect(model.alertTitle(critical)).toBe('RESOURCE CRITICAL');
  expect(model.alertTitle(critical, true)).toBe('CRITICAL');
  expect(model.alertColor(alert('guardrail'))).toBe('warning');
  expect(
    model.alertSource(
      alert('telegram_intruder', { username: 'bob', user_id: 7 }, { session: null }),
    ),
  ).toBe('Telegram @bob');
  expect(model.isManagerApproval(alert('question'))).toBe(false);
  expect(
    model.escalation(
      alert('question', { escalated_ts: ts, escalated_from: 'mgr', escalated_reason: 'busy' }),
    ),
  ).toBe('Escalated from mgr: busy');
});

it.each([undefined, 'default', 'urgent'] as const)('D14 agent alert with level %s', (level) => {
  const entry = alert('agent_alert', { level });
  expect(model.alertColor(entry)).toBe(level === 'urgent' ? 'error' : 'warning');
  expect(model.alertTitle(entry)).toBe(level === 'urgent' ? 'URGENT ALERT' : 'ALERT');
  if (level === 'urgent') expect(model.alertTitle(entry, true)).toBe('URGENT');
});

it.each(managers)('D4 only pending %s approvals need action', (kind) => {
  for (const status of [
    undefined,
    'pending_approval',
    'starting',
    'started',
    'applied',
    'denied',
    'failed',
  ] as const) {
    const entry = alert(kind, { request_id: 'req', status });
    expect(model.isManagerApproval(entry)).toBe(true);
    expect(model.alertNeedsMe(entry)).toBe(status === 'pending_approval');
    expect(model.alertNeedsMe({ ...entry, seen: true })).toBe(status === 'pending_approval');
    expect(model.alertNeedsMe({ ...entry, resolved: true })).toBe(false);
  }
});

it.each([true, false])('D4 handles interactive alerts when seen=%s', (seen) => {
  for (const resolved of [true, false]) {
    const flags = { seen, resolved };
    expect(model.alertNeedsMe(alert('question', {}, flags))).toBe(!resolved);
    expect(model.alertNeedsMe(alert('question', { dismissed_ts: ts }, flags))).toBe(false);
    for (const state of [undefined, null, 'pending', 'provided', 'declined', 'revoked']) {
      expect(
        model.alertNeedsMe(
          alert('secret_request', { secret_request_id: 'secret', state: state as string }, flags),
        ),
      ).toBe(!resolved && (state == null || state === 'pending'));
    }
    for (const status of ['held', 'recovering', 'closed'] as const) {
      expect(
        model.alertNeedsMe(
          alert('provider_incident', { incident_id: 'issue', hold_generation: 1, status }, flags),
        ),
      ).toBe(!seen || (!resolved && status === 'held'));
    }
    for (const kind of [
      'agent_alert',
      'run',
      'long_tool',
      'usage',
      'telegram_intruder',
      'session_error',
      'resource',
      'oom_kill',
      'new_message',
      'guardrail',
      'bug_report',
    ] as const) {
      expect(model.alertNeedsMe(alert(kind, {}, flags))).toBe(
        !seen && !(kind === 'run' && resolved),
      );
    }
  }
});

const active = { filter: 'all', showHandled: false } as const;
const pending = [request('first')];
const ids = (rows: { id: string }[]) => rows.map((row) => row.id);
const states = ['stalled', 'running', 'paused', 'failed', 'ended'] as const;
const runs = states.map((state) => run(state));
const read = { seen: true };
const closed = { resolved: true };
const newer = '2026-12-28T11:00:00Z';

it('D4 omits orphaned, empty and unaddressable questions but retains read durable ones', () => {
  const alerts = [
    alert('question', {}, { session: null }),
    alert('question', {}, { questions: [] }),
    alert('question', {}, { data: { source: 'driver', kind: 'permission' } }),
    alert('question', {}, read),
  ];
  expect(selectNeedsMe(alerts, [], [], active).questions).toEqual([alerts[3]]);
  expect(countNeedsMe(alerts, [])).toBe(1);
});

it('D5 counts actions, unread alerts and Telegram requests independently of healthy runs', () => {
  const alerts = [
    alert('question', {}, read),
    alert('question', {}, closed),
    alert('secret_request', { secret_request_id: 's', state: 'pending' }, read),
    alert('session_start', { status: 'denied' }),
    alert('agent_alert'),
    alert('agent_alert', {}, read),
    alert('run'),
    alert('provider_incident', { status: 'held', incident_id: 'i', hold_generation: 1 }, read),
  ];
  expect(countNeedsMe([], [])).toBe(0);
  expect(countNeedsMe([], pending)).toBe(1);
  expect(countNeedsMe(alerts, pending)).toBe(6);
  expect(
    selectNeedsMe(alerts, pending, [run('running'), run('paused')], active).counts,
  ).toMatchObject({ all: 6, runs: 0 });
});

it('D5 includes only current unread failures once, alongside stalled runs', () => {
  const failed = ['current', 'old', 'closed', 'wrong', 'silent'].map((id) => run('failed', { id }));
  const alerts = failed
    .slice(0, 4)
    .map(({ id }) =>
      alert(
        'run',
        { run_id: id, state: id === 'wrong' ? 'ended' : 'failed' },
        { id, resolved: id === 'closed', ts: id === 'old' ? '2026-12-28T09:59:59Z' : ts },
      ),
    );
  const select = () => selectNeedsMe(alerts, [], [...failed, run('stalled')], active);
  expect(ids(select().runs)).toEqual(['stalled', 'current']);
  expect(ids(select().alerts)).not.toContain('current');
  alerts[0].seen = true;
  expect(ids(select().runs)).toEqual(['stalled']);
});

it('D6 accepts only exact filter keys', () => {
  expect(NEEDS_ME_FILTERS).toEqual(['all', 'questions', 'agent_alerts', 'runs', 'alerts']);
  expect(NEEDS_ME_FILTER_LABELS).toEqual({
    all: 'All',
    questions: 'Questions & Approvals',
    agent_alerts: 'Agent alerts',
    runs: 'Tracked runs',
    alerts: 'Alerts',
  });
  expect(NEEDS_ME_FILTERS.map(parseNeedsMeFilter)).toEqual(NEEDS_ME_FILTERS);
  for (const bad of [null, undefined, '', 'unknown', 'ALL', 'Questions'])
    expect(parseNeedsMeFilter(bad)).toBe('all');
});

it('D6 counts visible and handled items by section, even with no matches', () => {
  const alerts = [
    alert('question', {}, read),
    alert('question', {}, { id: 'done', resolved: true, ts: newer }),
    alert('secret_request', { state: 'provided' }),
    alert('agent_alert'),
    alert('agent_alert', {}, { id: 'read', seen: true }),
    alert('session_error'),
    alert('run', {}, read),
    { ...unknown, ts: newer },
  ];
  const current = selectNeedsMe(alerts, pending, runs, active);
  const all = selectNeedsMe(alerts, pending, runs, { ...active, showHandled: true });
  expect(current.counts).toEqual({ all: 6, questions: 2, agent_alerts: 1, runs: 1, alerts: 2 });
  expect(current.handledCounts).toEqual({
    all: 8,
    questions: 2,
    agent_alerts: 1,
    runs: 4,
    alerts: 1,
  });
  expect(all.counts).toEqual({ all: 14, questions: 4, agent_alerts: 2, runs: 5, alerts: 3 });
  expect(all.handledCounts).toEqual(current.handledCounts);
  for (const selection of [current, all]) {
    expect(selection.pendingTelegram).toEqual(pending);
    expect(selection.visibleSections).toEqual(NEEDS_ME_FILTERS.slice(1));
  }
  expect(ids(current.questions)).toEqual(['question']);
  expect(ids(current.agentAlerts)).toEqual(['agent_alert']);
  expect(ids(current.alerts)).toEqual(['bug_report', 'session_error']);
  expect(ids(current.runs)).toEqual(['stalled']);
  expect(ids(all.questions)).toEqual(['question', 'done', 'secret_request']);
  expect(ids(all.agentAlerts)).toEqual(['agent_alert', 'read']);
  expect(ids(all.alerts)).toEqual(['bug_report', 'session_error', 'run']);
  expect(ids(all.runs)).toEqual(states);
  expect(selectNeedsMe([], [], [], active).visibleSections).toEqual([]);
  expect(selectNeedsMe(alerts.slice(3), [], [], active).visibleSections).toEqual([
    'agent_alerts',
    'alerts',
  ]);
  for (const filter of ['runs', 'agent_alerts'] as const)
    expect(selectNeedsMe([], [], [], { ...active, filter }).visibleSections).toEqual([filter]);
});

it('D6 sorts by active status or run priority, then newest timestamp and id', () => {
  const dates = { bad: 'invalid', b: ts, a: ts, new: newer };
  const questions = Object.entries(dates).map(([id, ts]) => alert('question', {}, { id, ts }));
  questions.push(
    alert('question', {}, { id: 'done', resolved: true }),
    alert('question', {}, { id: 'later', resolved: true, ts: newer }),
  );
  const telegram = Object.entries(dates).map(([id, ts]) => ({ ...request(id), ts }));
  const running = telegram
    .slice(1)
    .map(({ request_id: id, ts }) => run('running', { id, started_ts: ts }));
  const result = selectNeedsMe(
    questions,
    telegram,
    [...running, ...runs.filter((r) => r.state !== 'running')],
    { ...active, showHandled: true },
  );
  expect(ids(result.questions)).toEqual(['new', 'a', 'b', 'bad', 'later', 'done']);
  expect(result.pendingTelegram.map((r) => r.request_id)).toEqual(['new', 'a', 'b', 'bad']);
  expect(ids(result.runs)).toEqual(['stalled', 'new', 'a', 'b', 'paused', 'failed', 'ended']);
});

it.each(NEEDS_ME_FILTERS)('D7 preserves partitions, counts and order for %s', (filter) => {
  for (const showHandled of [true, false])
    for (const seen of [true, false])
      for (const resolved of [true, false]) {
        const alerts = [...kinds, 'bug_report' as const].map((kind) =>
          alert(kind, {}, { seen, resolved }),
        );
        const result = selectNeedsMe(alerts, pending, runs, { filter, showHandled });
        const buckets = [result.questions, result.agentAlerts, result.alerts];
        const selected = buckets.flat();
        expect(new Set(selected).size).toBe(selected.length);
        expect(new Set(result.runs).size).toBe(result.runs.length);
        expect(selected.every((row) => alerts.includes(row))).toBe(true);
        if (showHandled) {
          expect(new Set(selected)).toEqual(new Set(alerts));
          expect(new Set(result.runs)).toEqual(new Set(runs));
        } else expect(result.counts.all - result.counts.runs).toBe(countNeedsMe(alerts, pending));
        for (const { all, ...sections } of [result.counts, result.handledCounts])
          expect(all).toBe(Object.values(sections).reduce((a, b) => a + b));
        for (const bucket of buckets) {
          const order = bucket.map((a) => Number(!model.alertNeedsMe(a)));
          expect(order).toEqual(order.toSorted());
        }
        expect(result.runs).toEqual(runs.filter((r) => result.runs.includes(r)));
      }
});

it('D1-D3 counts urgent agent and critical resource alerts alongside all actions', () => {
  const { alerts, pending, unread } = badgeInbox();
  expect(countNeedsMe(alerts, pending)).toBe(7);
  expect(countNeedsMe(alerts, pending, {}, 'urgent')).toBe(5);
  expect(countNeedsMe([alert('agent_alert', { level: 'default' })], [], {}, 'urgent')).toBe(0);
  expect(countNeedsMe(alerts, pending, {}, 'none')).toBe(3);
  expect(countNeedsMe(unread, [], {}, 'none')).toBe(0);
});

it.each(['all', 'urgent', 'none'] as const)(
  'D6 counts only actionable prompts in %s mode',
  (mode) => {
    const sessions = {
      w1: { running: true, capabilities: { questions: true } },
      stopped: { running: false, capabilities: { questions: true } },
    } as unknown as Parameters<typeof countNeedsMe>[2];
    const permission = alert(
      'question',
      {},
      {
        seen: true,
        data: { source: 'driver', kind: 'permission', driver_question_id: 'allow' },
        questions: [{ question: 'Allow?', options: ['Allow once', 'Deny once'] }],
      },
    );
    const secret = alert('secret_request', { secret_request_id: 's', state: 'pending' }, read);
    expect(countNeedsMe([permission, secret], [], sessions, mode)).toBe(2);
    expect(
      countNeedsMe(
        [
          alert('question', { dismissed_ts: ts }),
          { ...permission, session: 'stopped', seen: false },
          alert('session_start', { status: 'denied' }, closed),
          alert('agent_alert', { level: 'urgent' }, read),
        ],
        [],
        sessions,
        mode,
      ),
    ).toBe(0);
  },
);

it('D7 counts an unread failed run alert once unless alerts are excluded', () => {
  const failed = alert('run', { run_id: 'job', state: 'failed' });
  const modes = ['all', 'urgent', 'none'] as const;
  expect(modes.map((mode) => countNeedsMe([failed], [], {}, mode))).toEqual([1, 1, 0]);
  expect(modes.map((mode) => countNeedsMe([{ ...failed, ...closed }], [], {}, mode))).toEqual([
    0, 0, 0,
  ]);
});
