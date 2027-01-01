export type QuoteInput = {
  text: string;
  ts?: string | null;
  source?: string | null;
  index?: number | null;
};

type Attribution = { time: string | null; source: string | null; index: number | null };
export type ChatCitation = Attribution & { text: string; raw: string };
export type CitationHeader = Attribution & { inlineText: string };

export type CitationSegment =
  { kind: 'text'; text: string } | { kind: 'citation'; citation: ChatCitation };

export type CitationLookupItem = {
  kind: string;
  ts: string;
  text?: string;
  result?: string | null;
  tool?: string;
  from?: string | null;
};

export type CitationTarget = { index: number; inPage: boolean };
const KYIV_TIME_FORMAT = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Europe/Kyiv',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
});

const BLANK_LINE = /^[ \t]*$/;
const CITATION_HEADER_LINE = /^\[([^[\]\r\n]+)\](?:[ \t]+(.*)|$)$/;
const TRAILING_INDEX = /^(?:(.*?)[ \t]+)?#(\d+)$/;
const LEADING_TIME = /^([01]\d|2[0-3]):([0-5]\d)(?:$|[ \t]*·[ \t]*(.+)$)/;
const OPEN_FENCE = /^[ ]{0,3}(`{3,}|~{3,})(.*)$/;
const CLOSE_FENCE = /^[ ]{0,3}(`{3,}|~{3,})[ \t]*$/;

/** Format an ISO timestamp as `HH:MM` in Europe/Kyiv (`00:00`..`23:59`), or null when invalid. */
export function formatQuoteTime(ts: string | null | undefined): string | null {
  const ms = typeof ts === 'string' ? Date.parse(ts) : NaN;
  return Number.isNaN(ms) ? null : KYIV_TIME_FORMAT.format(ms);
}

const linesOf = (text: string) => text.split(/\r\n?|\n/);
function trimLines(lines: string[], leading = true, trailing = true) {
  let start = 0,
    end = lines.length;
  if (leading) while (start < end && BLANK_LINE.test(lines[start])) start++;
  if (trailing) while (start < end && BLANK_LINE.test(lines[end - 1])) end--;
  return lines.slice(start, end);
}

export function formatQuote({ text, ts, source, index }: QuoteInput): string {
  if (!text.trim()) return '';
  const name = typeof source === 'string' ? source.replace(/[[\]#·\s]+/g, ' ').trim() : '';
  const author = [formatQuoteTime(ts), name].filter(Boolean).join(' · ');
  const number = index != null && Number.isInteger(index) && index >= 0 ? '#' + index : '';
  const header = [author, number].filter(Boolean).join(' ');
  const body = trimLines(linesOf(text));
  if (header) body.unshift('[' + header + ']');
  return body.map((line) => (line ? '> ' + line : '>')).join('\n');
}

function clampOffset(offset: number, length: number): number {
  if (!Number.isFinite(offset)) return length;
  return Math.max(0, Math.min(length, Math.trunc(offset)));
}

export function insertQuoteAt(draft: string, selStart: number, selEnd: number, quote: string) {
  const a = clampOffset(selStart, draft.length);
  const b = clampOffset(selEnd, draft.length);
  const hi = Math.max(a, b);
  if (quote === '') return { text: draft, caret: hi };

  const before = draft.slice(0, Math.min(a, b));
  const after = draft.slice(hi);

  const prefix = before ? before.replace(/\n{0,2}$/, '\n\n') : '';
  const inserted = prefix + quote + '\n\n';
  return { text: inserted + after.replace(/^\n{0,2}/, ''), caret: inserted.length };
}

export function parseCitationHeader(line: string): CitationHeader | null {
  const match = CITATION_HEADER_LINE.exec(line);
  if (!match) return null;
  const inner = match[1].trim();
  const suffix = TRAILING_INDEX.exec(inner);
  const index = suffix ? Number.parseInt(suffix[2], 10) : null;
  if (index !== null && !Number.isSafeInteger(index)) return null;
  const rest = suffix ? (suffix[1] ?? '').trim() : inner;
  const clock = LEADING_TIME.exec(rest);
  if (!clock && index === null) return null;
  return {
    time: clock ? clock[1] + ':' + clock[2] : null,
    source: (clock ? clock[3]?.trim() : rest) || null,
    index,
    inlineText: match[2] ?? '',
  };
}

function citationBlock(lines: string[]): ChatCitation | null {
  const [first, ...body] = lines.map((line) => line.replace(/^> ?/, ''));
  const header = parseCitationHeader(first);
  if (!header) return null;
  const { inlineText, ...attribution } = header;
  if (inlineText) body.unshift(inlineText);
  const text = body.join('\n');
  return text.trim() ? { ...attribution, text, raw: lines.join('\n') } : null;
}

/** Trim only beside citations, preserving the original message if none match. */
export function parseCitations(text: string): CitationSegment[] {
  if (!text) return [];
  const lines = linesOf(text);
  const segments: CitationSegment[] = [];
  let start = 0;
  let fence = '';
  function flush(end: number) {
    const plain = trimLines(lines.slice(start, end), start > 0, end < lines.length);
    if (plain.length) segments.push({ kind: 'text', text: plain.join('\n') });
  }
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fence) {
      if (CLOSE_FENCE.exec(line)?.[1].startsWith(fence)) fence = '';
      continue;
    }
    const open = OPEN_FENCE.exec(line);
    if (open && (open[1][0] === '~' || !open[2].includes('`'))) fence = open[1];
    if (!line.startsWith('>')) continue;
    const first = i;
    while (lines[i + 1]?.startsWith('>')) i++;
    const citation = citationBlock(lines.slice(first, i + 1));
    if (!citation) continue;
    flush(first);
    segments.push({ kind: 'citation', citation });
    start = i + 1;
  }
  if (!start) return [{ kind: 'text', text }];
  flush(lines.length);
  return segments;
}

/** Resolve a citation to an absolute chat item index and whether that item is in the loaded page. */
export function resolveCitationTarget(
  { index, time, text }: Pick<ChatCitation, 'index' | 'time' | 'text'>,
  items: readonly CitationLookupItem[],
  from: number,
  totalEnd: number,
  citingIndex: number | null,
): CitationTarget | null {
  if (index !== null) {
    if (!Number.isInteger(index) || index < 0 || index >= totalEnd) return null;
    return { index, inPage: index >= from && index < from + items.length };
  }
  if (!time) return null;
  const normalize = (value: string) => value.replace(/\s+/g, ' ').toLowerCase();
  const needle = normalize(text).trim();
  let fallback: CitationTarget | null = null;
  for (let i = items.length - 1; i >= 0; i--) {
    const index = from + i;
    if (citingIndex !== null && index >= citingIndex) continue;
    const item = items[i];
    if (item.kind === 'turn' || item.kind === 'compaction' || formatQuoteTime(item.ts) !== time)
      continue;
    const target = { index, inPage: true };
    fallback ??= target;
    if (!needle || normalize(item.text ?? item.result ?? '').includes(needle)) return target;
  }
  return fallback;
}
