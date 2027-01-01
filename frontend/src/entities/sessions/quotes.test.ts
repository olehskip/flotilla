import { expect, it } from 'vitest';
import {
  formatQuote,
  formatQuoteTime,
  insertQuoteAt,
  parseCitationHeader,
  parseCitations,
  resolveCitationTarget,
} from './quotes';

const ts = '2026-12-15T10:34:00Z';
const first = '> [12:34 · assistant #42]\n> Cache invalidates on write.';
const second = '> [12:35 · manager #45]\n> Deploy after suite passes.';

it.each([
  [ts, '12:34'],
  ['2026-07-15T10:34:00Z', '13:34'],
  ['2026-12-15T22:00:00Z', '00:00'],
  ['2026-07-15T21:00:00Z', '00:00'],
  [null, null],
  [undefined, null],
  ['', null],
  ['not-a-date', null],
])('formats %s in Kyiv time', (input, expected) => {
  expect(formatQuoteTime(input)).toBe(expected);
});

it.each([
  ['\n  Line 1\r\n\r\n  Line 2\n\n', '>   Line 1\n>\n>   Line 2'],
  ['Line 1\n  \nLine 2', '> Line 1\n>   \n> Line 2'],
  ['A\rB', '> A\n> B'],
  ['   \n\t\n ', ''],
  ['', ''],
])('preserves indentation and trims outer blank lines in %j', (text, body) => {
  expect(formatQuote({ text, ts, source: 'assistant', index: 42 })).toBe(
    body && '> [12:34 · assistant #42]\n' + body,
  );
});

it.each([
  [null, 'Bash', 7, '[Bash #7]'],
  [ts, null, null, '[12:34]'],
  [ts, '', 42, '[12:34 #42]'],
  [ts, '[]#·', 42, '[12:34 #42]'],
  [null, '[]#·', 42, '[#42]'],
  [null, null, null, ''],
  [null, '[]#·', null, ''],
  [ts, 'a[b]#1·\nc', 3, '[12:34 · a b 1 c #3]'],
  [ts, 'you', 0, '[12:34 · you #0]'],
] as const)('sanitizes attribution %s %s %s', (ts, source, index, header) => {
  expect(formatQuote({ text: 'note', ts, source, index })).toBe(
    (header && '> ' + header + '\n') + '> note',
  );
});

it.each([-1, 1.5, NaN, Infinity])('omits invalid index %s', (index) => {
  expect(formatQuote({ text: 'hi', ts, source: 'you', index })).toBe('> [12:34 · you]\n> hi');
});

it.each([
  ['', 0, 0, '', ''],
  ['Hello', 5, 5, 'Hello\n\n', ''],
  ['BeforeAfter', 6, 6, 'Before\n\n', 'After'],
  ['Before old After', 7, 10, 'Before \n\n', ' After'],
  ['Before old After', 10, 7, 'Before \n\n', ' After'],
  ['Hello', 99, -5, '', ''],
  ['Hello', 99, 99, 'Hello\n\n', ''],
  ['Hello', -5, -1, '', 'Hello'],
  ['A\n', 2, 2, 'A\n\n', ''],
  ['A\n\n', 3, 3, 'A\n\n', ''],
] as const)('inserts a separate block into %j at %i..%i', (draft, start, end, before, after) => {
  const prefix = before + first + '\n\n';
  expect(insertQuoteAt(draft, start, end, first)).toEqual({
    text: prefix + after,
    caret: prefix.length,
  });
});

it('gathers successive quotes with exactly one blank line', () => {
  const { text, caret } = insertQuoteAt('', 0, 0, first);
  const both = first + '\n\n' + second + '\n\n';
  expect(insertQuoteAt(text, caret, caret, second)).toEqual({ text: both, caret: both.length });
  for (const suffix of ['\nB', '\n\nB'])
    expect(insertQuoteAt(suffix, 0, 0, first).text).toBe(first + '\n\nB');
  expect(insertQuoteAt('A\n\nB', 2, 2, first).text).toBe('A\n\n' + first + '\n\nB');
});

it.each([
  ['[12:34 · assistant #42]', '12:34', 'assistant', 42, ''],
  ['[12:34 #42]', '12:34', null, 42, ''],
  ['[12:34] Inline line', '12:34', null, null, 'Inline line'],
  ['[#42]', null, null, 42, ''],
  ['[12:34 · manager]', '12:34', 'manager', null, ''],
  ['[Bash #7]', null, 'Bash', 7, ''],
  ['[00:00 · you #0]', '00:00', 'you', 0, ''],
] as const)('parses header %s', (line, time, source, index, inlineText) => {
  expect(parseCitationHeader(line)).toEqual({ time, source, index, inlineText });
});

it.each([
  '[#42](https://example.com)',
  '[12:34](https://youtu.be/x)',
  '[12:34]: https://example.com',
  '[TODO] fix',
  '[25:99] bad',
  '[24:00] bad',
  '[12:60] bad',
  'plain text',
  '',
])('rejects non-header %s', (line) => {
  expect(parseCitationHeader(line)).toBeNull();
});

it('splits separate citations from the reply and preserves inline text and whitespace', () => {
  const reply = 'Can we keep it warm?';
  expect(parseCitations([first, second, reply].join('\n\n'))).toEqual([
    {
      kind: 'citation',
      citation: {
        time: '12:34',
        source: 'assistant',
        index: 42,
        text: 'Cache invalidates on write.',
        raw: first,
      },
    },
    {
      kind: 'citation',
      citation: {
        time: '12:35',
        source: 'manager',
        index: 45,
        text: 'Deploy after suite passes.',
        raw: second,
      },
    },
    { kind: 'text', text: reply },
  ]);
  const raw = '> [12:34] First\n> Second';
  expect(parseCitations(raw)).toEqual([
    {
      kind: 'citation',
      citation: { time: '12:34', source: null, index: null, text: 'First\nSecond', raw },
    },
  ]);
  expect(parseCitations('> [12:34 · assistant #42]\n>   indented\n>\n>   ')).toMatchObject([
    { kind: 'citation', citation: { text: '  indented\n\n  ' } },
  ]);
  expect(parseCitations('')).toEqual([]);
  const fence = '```\ncode\n```';
  expect(parseCitations(fence + '\n\n' + first)).toMatchObject([
    { kind: 'text', text: expect.stringContaining(fence) },
    { kind: 'citation', citation: { index: 42 } },
  ]);
});

it.each([
  '> ordinary quote',
  '> [#42](https://example.com)\n> details',
  '> [12:34 · assistant #42]',
  '```md\n' + first + '\n```',
  '~~~\n' + first + '\n~~~',
  '> normal line\n' + first,
])('keeps Markdown intact in %j', (text) => {
  expect(parseCitations(text)).toEqual([{ kind: 'text', text }]);
});

it.each([
  [20, 22, true],
  [20, 20, true],
  [20, 24, true],
  [20, 5, false],
  [20, 25, null],
  [20, -1, null],
  [0, 3, true],
  [0, 5, false],
  [0, 20, false],
  [0, 25, null],
] as const)('resolves page starting at %i and citation #%i', (from, index, inPage) => {
  const items = Array.from({ length: 5 }, () => ({ kind: 'assistant', ts }));
  expect(
    resolveCitationTarget(
      { index, time: '12:34', text: 'x' },
      items,
      from,
      25,
      index === 24 ? null : 24,
    ),
  ).toEqual(inPage === null ? null : { index, inPage });
});

it.each(['turn', 'compaction'])(
  'prefers matching earlier text, then recency, skipping %s',
  (kind) => {
    const items = [
      { kind: 'assistant', ts, text: 'needle matches older item' },
      { kind: 'assistant', ts, text: 'The cache invalidates here' },
      { kind, ts },
      { kind: 'user', ts, text: 'cache invalidates' },
    ];
    const lookup = (text: string, citing: number | null = 13, time: string | null = '12:34') =>
      resolveCitationTarget({ index: null, time, text }, items, 10, 14, citing);
    expect(lookup('cache invalidates')).toEqual({ index: 11, inPage: true });
    expect(lookup('needle matches')).toEqual({ index: 10, inPage: true });
    expect(lookup('no match')).toEqual({ index: 11, inPage: true });
    expect(lookup('needle', 10)).toBeNull();
    expect(lookup('needle', 13, '19:00')).toBeNull();
    expect(lookup('needle', 13, null)).toBeNull();
    expect(lookup('needle', null)).toEqual({ index: 10, inPage: true });
    expect(
      resolveCitationTarget(
        { index: null, time: '12:34', text: 'cache warmed' },
        [
          { kind: 'tool', ts, tool: 'Bash', result: 'exit 0: cache warmed' },
          { kind, ts },
        ],
        10,
        12,
        12,
      ),
    ).toEqual({ index: 10, inPage: true });
  },
);

it.each(['\n', '\r', '\r\n'])('round-trips multiline quotes with separator %j', (separator) => {
  for (const [index, source] of ['', '   ', '[]#·', 'assistant', 'a[b]#1·\nc'].entries()) {
    for (const text of [
      'Привіт 日本語',
      '> nested\n\n  \n\t# [abc]',
      '```\n~~~\n[12:34 · a #1] text',
    ]) {
      const ts = new Date(index * 500_000_000_000).toISOString();
      const raw = formatQuote({
        source,
        index,
        ts,
        text: [' ', '', text, '\t'].join('\n').replaceAll('\n', separator),
      });
      expect(parseCitations(raw)).toMatchObject([
        { kind: 'citation', citation: { index, text, time: formatQuoteTime(ts) } },
      ]);
    }
  }
});

it.each(['', 'Hello', 'abc\n\ndef'])('preserves text outside every selection in %j', (draft) => {
  const offsets = [-5, ...Array.from({ length: draft.length + 1 }, (_, i) => i), 99];
  for (const a of offsets)
    for (const b of offsets) {
      const lo = Math.max(0, Math.min(a, b)),
        hi = Math.max(0, Math.min(draft.length, Math.max(a, b)));
      expect(insertQuoteAt(draft, a, b, '')).toEqual({ text: draft, caret: hi });
      const { text, caret } = insertQuoteAt(draft, a, b, first);
      expect(Number.isInteger(caret) && caret >= 0 && caret <= text.length).toBe(true);
      expect(text.startsWith(draft.slice(0, lo))).toBe(true);
      expect(text.endsWith(draft.slice(hi))).toBe(true);
      expect(text).toContain(first);
    }
});
