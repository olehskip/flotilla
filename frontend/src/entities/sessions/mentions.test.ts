import { expect, it } from 'vitest';
import {
  applyMention,
  buildMentionCandidates,
  filterMentionCandidates,
  findMentionQuery,
  type MentionCandidate,
} from './mentions';

const sessions = [
  { name: 'implementer', running: true, status: 'idle', summary: 'Builds flotilla' },
  {
    name: 'implementer-rev',
    parent: 'implementer',
    title: 'Reviewer',
    running: true,
    status: 'busy',
    summary: 'Reviews diffs',
  },
  { name: 'manager', running: true, status: 'idle', summary: 'Coordinates cards\nSecond line' },
  { name: 'scraper', running: false, status: 'idle', summary: 'Scrapes court records' },
];
const agents = [
  {
    id: 'd1',
    kind: 'delegate',
    type: 'antigravity · gemini',
    description: 'Check CSS contrast',
    state: 'running',
    status: 'running',
  },
  { id: 'a9f2', type: 'Explore', description: 'Old search', state: 'finished' },
] as const;
const candidates = buildMentionCandidates('implementer', sessions, agents);

it.each([
  ['@', 1, 0, ''],
  ['ask @man', 8, 4, 'man'],
  ['ask @man about X', 8, 4, 'man'],
  ['(@d1', 4, 1, 'd1'],
  ['> [12:34 · assistant #1]\n> hi\n\n@sub', 35, 31, 'sub'],
  ['@man', 999, 0, 'man'],
] as const)('finds a mention before the caret in %j', (text, caret, start, query) => {
  expect(findMentionQuery(text, caret)).toEqual({ start, end: start + 1 + query.length, query });
});

it.each([
  ['alice@example.com', 17],
  ['foo@bar', 7],
  ['@man', 0],
  ['@man', -1],
  ['@ man', 5],
  ['@man ago', 8],
  ['hello', 5],
] as const)('ignores non-query %j at %i', (text, caret) => {
  expect(findMentionQuery(text, caret)).toBeNull();
});

it('excludes self and ranks active subagents, family and sessions before inactive ones', () => {
  expect(filterMentionCandidates(candidates, '')).toEqual([
    {
      kind: 'subagent',
      token: 'd1',
      label: 'Check CSS contrast',
      detail: 'antigravity · gemini · d1',
      status: 'running',
      active: true,
    },
    {
      kind: 'child',
      token: 'implementer-rev',
      label: 'Reviewer',
      detail: 'Reviews diffs',
      status: 'busy',
      active: true,
    },
    {
      kind: 'session',
      token: 'manager',
      label: 'manager',
      detail: 'Coordinates cards',
      status: 'idle',
      active: true,
    },
    {
      kind: 'subagent',
      token: 'a9f2',
      label: 'Old search',
      detail: 'Explore · a9f2',
      status: 'finished',
      active: false,
    },
    {
      kind: 'session',
      token: 'scraper',
      label: 'scraper',
      detail: 'Scrapes court records',
      status: 'stopped',
      active: false,
    },
  ]);
  expect(
    buildMentionCandidates('implementer', [], [{ ...agents[0], id: 'sub9', type: null }])[0].detail,
  ).toBe('sub9');
  const family = buildMentionCandidates('implementer-rev', sessions, []);
  expect(family).toContainEqual(expect.objectContaining({ token: 'implementer', kind: 'child' }));
  expect(family.map((c) => c.token)).not.toContain('implementer-rev');
});

it('resolves token collisions in favor of subagents then children', () => {
  const all = buildMentionCandidates(
    'implementer',
    [
      ...sessions,
      { ...sessions[0], name: 'd1' },
      { ...sessions[0], name: 'shared-x' },
      { ...sessions[1], name: 'shared-x' },
    ],
    [...agents, { ...agents[1], id: 'implementer-rev' }],
  );
  const kinds = Object.fromEntries(all.map((c) => [c.token, c.kind]));
  expect(Object.keys(kinds)).toHaveLength(all.length);
  expect(kinds).toMatchObject({
    d1: 'subagent',
    'implementer-rev': 'subagent',
    'shared-x': 'child',
  });
});

it.each([
  ['   ', ['d1', 'implementer-rev', 'manager', 'a9f2', 'scraper']],
  ['rev', ['implementer-rev']],
  ['court', ['scraper']],
  ['m', ['manager', 'implementer-rev', 'd1']],
  ['zzzz', []],
] as const)('matches token, label or detail for %j', (query, tokens) => {
  expect(filterMentionCandidates(candidates, query).map((c) => c.token)).toEqual(tokens);
});

it('sorts by match quality, activity, kind and case-insensitive token regardless of input order', () => {
  const candidate = (
    token: string,
    kind: MentionCandidate['kind'],
    label: string,
    active = true,
    detail = '',
  ): MentionCandidate => ({
    token,
    kind,
    label,
    detail,
    active,
    status: active ? 'idle' : 'stopped',
  });
  const ranked = [
    candidate('q-sub', 'subagent', 'q'),
    candidate('q-child', 'child', 'q'),
    candidate('q-sess-a', 'session', 'q'),
    candidate('Q-sess-B', 'session', 'q'),
    candidate('q-inactive-sub', 'subagent', 'qsub', false),
    candidate('c-mid-child', 'child', 'xqx'),
    candidate('a-mid-alpha', 'session', 'xqx'),
    candidate('b-mid-beta', 'session', 'xqx'),
    candidate('a-det-active', 'subagent', 'A', true, 'has q here'),
    candidate('z-det-inactive', 'session', 'Z', false, 'has q here'),
  ];
  const all = [...ranked, ...candidates];
  expect(filterMentionCandidates(all.toReversed(), 'Q')).toEqual(ranked);
  for (const query of ['', ' q ', 'M', '-', 'a', 'sub', 'd1', 'contrast', 'antigravity', 'none']) {
    const expected = all.filter((c) =>
      [c.token, c.label, c.detail].some((s) =>
        s.toLowerCase().includes(query.trim().toLowerCase()),
      ),
    );
    const matches = filterMentionCandidates(all, query);
    expect(matches).toEqual(filterMentionCandidates(all.toReversed(), query));
    expect(matches).toHaveLength(expected.length);
    expect(new Set(matches)).toEqual(new Set(expected));
  }
});

it.each([
  ['ask @man', 8, 'ask @manager ', 13],
  ['ask @man about X', 8, 'ask @manager about X', 13],
  ['ask @man, please', 8, 'ask @manager, please', 12],
  ['@manfoo', 4, '@manager foo', 9],
  ['@man\nnext', 4, '@manager\nnext', 8],
] as const)('completes %j with context-sensitive spacing', (draft, end, text, caret) => {
  expect(applyMention(draft, { start: end - 4, end, query: 'man' }, { token: 'manager' })).toEqual({
    text,
    caret,
  });
});

it.each(['', 'ask ', 'text\n', '\t'])('completes after %j without reopening the menu', (prefix) => {
  for (const query of ['', 'man', 'a_9.b:-'])
    for (const suffix of ['', ' about', 'foo', '9'])
      for (const token of ['d1', 'my-agent', 'a:b.c_1']) {
        const input = prefix + '@' + query + suffix;
        const end = prefix.length + 1 + query.length;
        const match = findMentionQuery(input, end);
        expect(match).toEqual({ start: prefix.length, end, query });
        const { text, caret } = applyMention(input, match!, { token });
        expect(text.startsWith(prefix + '@' + token)).toBe(true);
        expect(caret >= 0 && caret <= text.length).toBe(true);
        expect(findMentionQuery(text, caret)).toBeNull();
      }
});
