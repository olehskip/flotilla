import { expect, it } from 'vitest';
import { SESSION_TABS, sessionPath } from '../../app/router';
import { readAlert } from '../notify/model';

it('D7 exposes Questions at its session path', () => {
  expect(SESSION_TABS).toContain('questions');
  expect(sessionPath('x', 'questions')).toBe('/sessions/x/questions');
});

it('D7 places Questions after Chat with only Agents allowed between them', () => {
  const chat = SESSION_TABS.indexOf('chat');
  const questions = SESSION_TABS.indexOf('questions');
  expect(chat).toBeGreaterThanOrEqual(0);
  expect(questions).toBeGreaterThan(chat);
  expect([[], ['agents']]).toContainEqual(SESSION_TABS.slice(chat + 1, questions));
});

it.each([
  [
    'known-id',
    { session: 'oldname', session_id: 's1' },
    (s: string) => (s === 's1' ? 'newname' : s),
    'newname',
  ],
  [
    'missing-id',
    { session: 'oldname' },
    (s: string) => (s === 'oldname' ? 'fromname' : s),
    'fromname',
  ],
  ['null-session', { session: null }, (s: string) => 'named:' + s, null],
  [
    'unknown-id',
    { session: 'oldname', session_id: 'gone' },
    (s: string) => (s === 'oldname' ? 'fallbackname' : s),
    'fallbackname',
  ],
] as const)('D7 resolves the question alert session for %s', (_, fields, nameOf, expected) => {
  const alert = readAlert(
    {
      id: 'ua1',
      kind: 'question',
      text: 'Which branch?',
      data: {},
      seen: false,
      resolved: false,
      seen_ts: null,
      resolved_ts: null,
      ts: '2026-12-06T10:00:00Z',
      ...fields,
    },
    nameOf,
  );
  expect(alert.session).toBe(expected);
});
