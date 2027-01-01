import { it, expect } from 'vitest';
import {
  activeOverridePills,
  changedSettingKeys,
  parseCompactLimit,
  type SessionOverrideInput,
  type SessionSettingsDraft,
} from './sessionSettings';

const defaults = {
  guardrails: null,
  compact_context_tokens: null,
  auto_continue: null,
  continue_week_left_pct: null,
  auto_reload: null,
  auto_hibernate: null,
  auto_hibernate_minutes: null,
  delegate_agy: null,
  new_message_alert: null,
  new_message_alert_minutes: null,
} as SessionSettingsDraft;
it('D4 hides null, missing, and undefined overrides', () => {
  for (const input of [
    defaults,
    {},
    { guardrails: undefined, auto_reload: undefined, context: undefined },
  ])
    expect(activeOverridePills(input)).toEqual([]);
});
it.each([
  [{ guardrails: 'off' }, 'guardrails', 'Guardrails: off'],
  [{ guardrails: 'observe' }, 'guardrails', 'Guardrails: observe'],
  [{ compact_context_tokens: 0 }, 'compact', 'Compact: off'],
  [{ compact_context_tokens: 500, context: null }, 'compact', 'Compact: 500'],
  [
    { compact_context_tokens: 150000, context: { window: 0 } },
    'compact',
    expect.stringMatching(/^Compact: (?:150(?:\.0)?[kK]|150[, ]?000)$/),
  ],
  [{ auto_continue: false, continue_week_left_pct: 20 }, 'continue', 'Auto-continue: off'],
  [{ auto_continue: true }, 'continue', 'Auto-continue: on'],
  [{ continue_week_left_pct: 15 }, 'continue', 'Auto-continue: 15% left'],
  [{ auto_reload: false }, 'reload', 'Auto-reload: off'],
  [{ auto_hibernate: false, auto_hibernate_minutes: 30 }, 'hibernate', 'Hibernate: off'],
  [{ auto_hibernate_minutes: 45 }, 'hibernate', 'Hibernate: 45m'],
  [{ auto_hibernate: true }, 'hibernate', 'Hibernate: on'],
  [{ delegate_agy: true }, 'delegate', 'Delegate: on'],
  [{ new_message_alert: false, new_message_alert_minutes: 5 }, 'message_alert', 'Msg alert: off'],
  [{ new_message_alert: true }, 'message_alert', 'Msg alert: on'],
  [{ new_message_alert_minutes: 3 }, 'message_alert', 'Msg alert: 3m'],
] as const)('D4/D6 %j changes only %s', (fields, key, label) => {
  const input = { ...defaults, ...fields };
  expect(activeOverridePills(input as SessionOverrideInput)).toEqual([{ key, label }]);
  expect(changedSettingKeys(defaults, input)).toEqual([key]);
});
it('D4/D11 keeps each subset of overrides in canonical order with no duplicates', () => {
  const cases = [
    [{ guardrails: 'ask' }, 'guardrails', 'Guardrails: ask'],
    [{ compact_context_tokens: 150000 }, 'compact', 'Compact: 75%'],
    [
      { auto_continue: true, continue_week_left_pct: 20 },
      'continue',
      'Auto-continue: on (20% left)',
    ],
    [{ auto_reload: true }, 'reload', 'Auto-reload: on'],
    [{ auto_hibernate: true, auto_hibernate_minutes: 30 }, 'hibernate', 'Hibernate: 30m'],
    [{ delegate_agy: false }, 'delegate', 'Delegate: off'],
    [
      { new_message_alert: true, new_message_alert_minutes: 5 },
      'message_alert',
      'Msg alert: on (5m)',
    ],
  ] as const;
  for (let mask = 0; mask < 128; mask++) {
    const subset = cases.filter((_, i) => mask & (1 << i));
    const fields = Object.assign({}, ...subset.map(([entry]) => entry));
    expect(activeOverridePills({ ...fields, context: { window: 200000 } })).toEqual(
      subset.map(([, key, label]) => ({ key, label })),
    );
    expect(changedSettingKeys(defaults, { ...defaults, ...fields }).sort()).toEqual(
      subset.map(([, key]) => key).sort(),
    );
  }
});
it('D6 accepts direct token counts or percentages, rejecting invalid limits', () => {
  expect(parseCompactLimit('150000', null)).toBe(150000);
  expect(parseCompactLimit('75', 200000)).toBe(150000);
  expect(parseCompactLimit('0', null)).toBeNull();
  for (const value of ['0', '   ', 'not-a-number', '-50'])
    expect(parseCompactLimit(value, 200000)).toBeNull();
});
