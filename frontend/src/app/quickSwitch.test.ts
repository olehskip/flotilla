import { expect, it } from 'vitest';
import { isChatFindKey, activeSessionOfUrl, isCommandQuery, matchActions } from './quickSwitch';

it('D5 accepts only Ctrl or Cmd + F outside composition', () => {
  for (const mods of [{ ctrlKey: true }, { metaKey: true }, { ctrlKey: true, metaKey: true }])
    expect(isChatFindKey({ code: 'KeyF', ...mods })).toBe(true);
  for (const mods of [
    { ctrlKey: false },
    { altKey: true },
    { shiftKey: true },
    { isComposing: true },
    { code: 'KeyK' },
    { code: 'keyf' },
  ])
    expect(isChatFindKey({ code: 'KeyF', ctrlKey: true, ...mods })).toBe(false);
});
it.each([
  ['/sessions/w1', 'w1'],
  ['/sessions/w1/agents/c1', 'c1'],
  ['/sessions/w1/agents/c2', 'w1'],
  ['/sessions/w1/agents/missing', 'w1'],
  ['/sessions/unknown', null],
  ['/overview', null],
  ['/', null],
])('D7 resolves %s to %s', (url, name) => {
  expect(
    activeSessionOfUrl(url!, {
      w1: { parent: null },
      c1: { parent: 'w1' },
      c2: { parent: 'other' },
    }),
  ).toBe(name);
});
const actions = [
  { id: 'kw', label: 'Jump to waiting', keywords: ['reload', 'restart'] },
  { id: 'sub', label: 'Force reload now', keywords: ['refresh'] },
  { id: 'pref', label: 'Reload current session', keywords: ['restart'], shortcut: 'R' },
  { id: 'dis', label: 'Reload disabled', disabled: true },
];
it('D7 distinguishes commands, ranks prefixes before substrings and keywords, and merges highlights', () => {
  expect(['>reload', '  > ', '', 'worker >', 'reload'].map(isCommandQuery)).toEqual([
    true,
    true,
    false,
    false,
    false,
  ]);
  expect(matchActions(actions, '>').map((a) => a.id)).toEqual(['kw', 'sub', 'pref']);
  expect(matchActions(actions, '> rel')).toMatchObject([
    { id: 'pref', labelRanges: [[0, 3]], shortcut: 'R' },
    { id: 'sub', labelRanges: [[6, 9]] },
    { id: 'kw', labelRanges: [] },
  ]);
  expect(matchActions(actions, 'reload').map((a) => a.id)).toEqual(['pref', 'sub', 'kw']);
  expect(matchActions(actions, '> rel load')[0].labelRanges).toEqual([[0, 6]]);
});
it('D11 returns distinct enabled matches with sorted disjoint ranges inside each label', () => {
  for (const query of [
    '',
    '>',
    ' rel ',
    '> re lo',
    'r e',
    '> force now',
    'missing',
    ...actions.flatMap((a) => a.label.split(' ')),
  ]) {
    const ids = new Set(actions.filter((a) => !a.disabled).map((a) => a.id));
    for (const m of matchActions(actions, query)) {
      expect(ids.delete(m.id)).toBe(true);
      let prev = -1;
      for (const [start, end] of m.labelRanges) {
        expect(start).toBeGreaterThan(prev);
        expect(end).toBeGreaterThan(start);
        expect(end).toBeLessThanOrEqual(m.label.length);
        prev = end;
      }
    }
  }
});
