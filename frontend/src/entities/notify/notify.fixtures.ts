import type { MessageRow } from '../messages/model';
import type { TrackedRun } from '../sessions/model';
import type { TelegramRequest, UserAlert, UserAlertKind } from './model';

export const ts = '2026-12-28T10:00:00Z';

export function alert(
  kind: UserAlertKind | 'bug_report',
  data: UserAlert['data'] = {},
  patch: Partial<UserAlert> = {},
): UserAlert {
  const id = patch.id ?? kind;
  return {
    id,
    kind: kind as UserAlertKind,
    session: 'w1',
    text: id,
    ts,
    seen: false,
    resolved: false,
    questions: kind === 'question' ? [{ question: id, options: [] }] : [],
    data: { ...(kind === 'question' && { source: 'flotilla', question_id: id }), ...data },
    ...patch,
  };
}

export function message(
  key: string,
  kind = 'info',
  state: 'open' | 'overdue' | 'closed' = 'open',
): MessageRow {
  return {
    via: 'flotilla',
    key,
    id: key,
    from: 'a',
    to: 'b',
    kind,
    state,
    text: key,
    sent: ts,
    delivery: 'peer',
    card: null,
    re: null,
  };
}

export function request(request_id: string): TelegramRequest {
  return {
    request_id,
    chat_id: -1001234567890,
    user_id: 42,
    username: 'alice',
    first_name: 'Alice',
    ts,
  };
}

export function run(state: TrackedRun['state'], patch: Partial<TrackedRun> = {}): TrackedRun {
  return {
    id: state,
    name: state,
    state,
    session: 'w1',
    log: 'run.log',
    pid: 42,
    pid_start: 99999,
    started_ts: ts,
    last_progress_ts: ts,
    last_line_ts: ts,
    ended_ts: null,
    outcome: null,
    stall_minutes: 15,
    progress: null,
    last_lines: null,
    ...patch,
  };
}

export function badgeInbox() {
  const unread = [
    alert('agent_alert', {}, { id: 'Ordinary update' }),
    alert('agent_alert', { level: 'urgent' }, { id: 'Urgent update' }),
    alert('resource', { level: 'warning' }, { id: 'Warning' }),
    alert('resource', { level: 'critical' }, { id: 'Critical' }),
  ];
  return {
    unread,
    alerts: [
      alert('question'),
      alert('session_start', { request_id: 'start', status: 'pending_approval', name: 'worker' }),
      ...unread,
    ],
    pending: [request('tg')],
  };
}
