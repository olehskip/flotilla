import { expect, it } from 'vitest';
import { visibleUsageLimits, effectiveLimit, type RateLimit } from './model';
const now = Date.parse('2026-12-16T12:00:00Z');
const past = now / 1000 - 60,
  future = now / 1000 + 1800;
function limit(
  type: string,
  resets_at: RateLimit['resets_at'],
  updated: string | null = null,
  checked: string | null = null,
): RateLimit {
  return {
    type,
    resets_at,
    updated,
    checked,
    status: 'allowed',
    source_session: null,
    utilization: 0.2,
  };
}
it('D10 keeps only active individual quota warnings and blocks, including undated blocks', () => {
  const quota = limit('agy_individual_quota', future);
  const blocked = { ...quota, status: 'rejected', utilization: 1 } as const;
  const limits = [
    limit('five_hour', future),
    limit('agy_gemini_5h', past),
    { ...blocked, resets_at: past },
    { ...blocked, resets_at: '2026-12-16T11:00:00Z' },
    quota,
    { ...quota, status: null, resets_at: null },
    blocked,
    { ...quota, status: 'allowed_warning', utilization: 0.85 },
    { ...blocked, resets_at: null },
  ] satisfies RateLimit[];
  expect(visibleUsageLimits(limits, now)).toEqual([...limits.slice(0, 2), ...limits.slice(6)]);
});
it('D11 filters by effective status only for individual quota, preserving input order', () => {
  for (const status of [null, 'allowed', 'allowed_warning', 'rejected'] as const) {
    const limits = [null, past, future].flatMap((reset) =>
      ['agy_individual_quota', 'agy_gemini_5h', 'five_hour', 'seven_day', 'codex_5h'].map(
        (type) => ({ ...limit(type, reset), status }),
      ),
    );
    expect(visibleUsageLimits(limits, now)).toEqual(
      limits.filter(
        (l) =>
          l.type !== 'agy_individual_quota' ||
          ['rejected', 'allowed_warning'].includes(effectiveLimit(l, now).status ?? ''),
      ),
    );
  }
});
it('D10 retires long-expired buckets only when their provider has newer checks', () => {
  const checked = '2026-12-31T00:08:57Z';
  const limits = [
    limit('agy_gemini_5h', '2026-12-31T02:14:59Z', checked, checked),
    limit('agy_3p_5h', null, '2026-12-20T18:30:10Z', checked),
    limit('agy_gemini_argon_wtu_weekly', '2026-11-30T20:15:03Z', '2026-11-23T20:15:03Z'),
    limit(
      'agy_gemini_weekly',
      '2026-12-30T23:00:00Z',
      '2026-12-30T22:00:00Z',
      '2026-12-30T22:00:00Z',
    ),
    limit('five_hour', '2026-12-10T05:40:00Z', '2026-12-10T03:01:55Z'),
    limit('seven_day', '2026-12-15T23:00:00Z', '2026-12-09T23:06:17Z'),
    limit('codex_five_hour', '2026-12-10T07:29:42Z', '2026-12-10T03:17:24Z'),
    limit(
      'codex_seven_day',
      '2027-01-06T01:57:42Z',
      '2026-12-30T23:54:54Z',
      '2026-12-30T23:54:54Z',
    ),
  ];
  expect(visibleUsageLimits(limits, Date.parse('2026-12-31T00:10:00Z')).map((l) => l.type)).toEqual(
    [
      'agy_gemini_5h',
      'agy_3p_5h',
      'agy_gemini_weekly',
      'five_hour',
      'seven_day',
      'codex_seven_day',
    ],
  );
});
it('D10 keeps idle and freshly reset windows without later checks', () => {
  const idle = [
    limit('five_hour', '2026-12-06T15:00:00Z', '2026-12-06T10:55:45Z'),
    limit('seven_day', '2026-12-08T23:00:00Z', '2026-12-04T21:13:50Z'),
  ];
  const reset = [
    limit('agy_gemini_5h', '2026-12-20T18:00:00Z', '2026-12-20T13:25:26Z'),
    limit('agy_gemini_weekly', '2026-12-20T13:28:31Z', '2026-12-18T20:58:36Z'),
  ];
  expect(visibleUsageLimits(idle, Date.parse('2026-12-10T00:00:00Z'))).toEqual(idle);
  expect(visibleUsageLimits(reset, Date.parse('2026-12-20T13:29:00Z'))).toEqual(reset);
});
