import { useSyncExternalStore } from 'react';
import type { MarkdownBlock } from '../../ui/MarkdownRenderer';

export type ReviewAnchor = MarkdownBlock & {
  hash: string;
  excerpt: string;
  quote?: string;
  kind?: 'file';
};

export type ReviewDraft = { id: string; revision: string; text: string; anchor: ReviewAnchor };

type SessionDrafts = Record<string, ReviewDraft[]>;
const EMPTY: SessionDrafts = {};
const NO_DRAFTS: ReviewDraft[] = [];
const cache = new Map<string, { raw: string; data: SessionDrafts }>();
const listeners = new Set<() => void>();

const keyOf = (sessionId: string) => `flotilla.review-drafts:${sessionId}`;

function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('storage', listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('storage', listener);
  };
}

/** Read the persisted snapshot without changing its identity on unchanged reads. */
function read(sessionId: string): SessionDrafts {
  if (!sessionId || typeof window === 'undefined') return EMPTY;
  try {
    const raw = window.localStorage.getItem(keyOf(sessionId));
    if (raw === null) {
      cache.delete(sessionId);
      return EMPTY;
    }
    const cached = cache.get(sessionId);
    if (cached?.raw === raw) return cached.data;
    const data = JSON.parse(raw) as SessionDrafts;
    cache.set(sessionId, { raw, data });
    return data;
  } catch {
    return EMPTY;
  }
}

export function useReviewDrafts(sessionId = ''): SessionDrafts {
  const snapshot = () => read(sessionId);
  return useSyncExternalStore(subscribe, snapshot, () => EMPTY);
}

/** Read canonical and legacy drafts as a single file, preferring canonical copies. */
export function reviewDraftsAt(snapshot: SessionDrafts, path: string, legacyPath?: string) {
  const at = (key: string) => (Object.hasOwn(snapshot, key) ? snapshot[key] : NO_DRAFTS);
  const current = at(path);
  const legacy = legacyPath ? at(legacyPath) : NO_DRAFTS;
  if (!legacy?.length) return current;
  if (!current.length) return legacy;
  const ids = new Set(current.map(({ id }) => id));
  return [...current, ...legacy.filter(({ id }) => !ids.has(id))];
}

export function updateReviewDrafts(
  sessionId: string,
  path: string,
  update: (drafts: ReviewDraft[]) => ReviewDraft[],
  legacyPath?: string,
) {
  const snapshot = { ...read(sessionId) };
  const drafts = update(reviewDraftsAt(snapshot, path, legacyPath));
  if (legacyPath) delete snapshot[legacyPath];
  if (drafts.length) snapshot[path] = drafts;
  else delete snapshot[path];
  const key = keyOf(sessionId);
  if (Object.keys(snapshot).length) window.localStorage.setItem(key, JSON.stringify(snapshot));
  else window.localStorage.removeItem(key);
  listeners.forEach((listener) => listener());
}

export function newReviewId(): string {
  return globalThis.crypto.getRandomValues(new Uint32Array(2)).join('-');
}

export function fileReviewAnchor(hash: string): ReviewAnchor {
  return { kind: 'file', index: -1, source: '', heading: 'File comment', hash, excerpt: '' };
}

export function reviewAnchor(block: MarkdownBlock, hash: string, quote?: string): ReviewAnchor {
  const line = Array.from(block.source.trim().replace(/\s+/g, ' '));
  const excerpt = line.slice(0, 160).join('') + (line.length > 160 ? '…' : '');
  return { ...block, hash, excerpt, quote };
}

function literalMarkdown(value: string): string {
  return value.replace(/[\\`*_{}[\]<>#!|~]/g, '\\$&');
}

/** Keep every selected line in the quote and escape punctuation that starts Markdown blocks. */
function selectedQuote(text: string): string {
  function escapeLine(line: string) {
    return literalMarkdown(line)
      .replace(/&/g, '\\&')
      .replace(/^(\s*)([-+=])/, '$1\\$2')
      .replace(/^(\s*\d{1,9})([.)])(?=\s|$)/, '$1\\$2');
  }
  return '> ' + text.split('\n').map(escapeLine).join('\n> ');
}

/** Choose a delimiter longer than any run of backticks in a path or code selection. */
function codeLiteral(value: string, separator: string) {
  const length = (value.match(/`+/g) ?? []).reduce((max, run) => Math.max(max, run.length), 2);
  const fence = '`'.repeat(length + 1);
  return fence + separator + value + separator + fence;
}

export function reviewMessage(path: string, drafts: ReviewDraft[]): string {
  const title = path.startsWith('/') ? codeLiteral(path, ' ') : literalMarkdown(path);
  const parts = [`Review comments for ${title}`];
  for (const { anchor, text } of drafts) {
    const { kind, heading, excerpt, quote } = anchor;
    if (kind === 'file') parts.push('### File comment');
    else {
      parts.push('### ' + literalMarkdown(heading || 'Document'));
      if (quote === undefined) parts.push('> ' + literalMarkdown(excerpt));
      else parts.push(path.endsWith('.md') ? selectedQuote(quote) : codeLiteral(quote, '\n'));
    }
    parts.push(text);
  }
  return parts.join('\n\n');
}

/** Match whole lines, including overlapping occurrences of a repeated span. */
function textPosition(source: string, hash: string, anchor: ReviewAnchor) {
  if (anchor.hash === hash) return anchor.index;
  // A terminal LF already closes the last numbered line.
  const file = '\n' + source + (source.endsWith('\n') ? '' : '\n');
  const lines = '\n' + anchor.source + '\n';
  const offset = file.indexOf(lines);
  if (offset < 0 || file.indexOf(lines, offset + 1) >= 0) return null;
  return source.slice(0, offset).split('\n').length - 1;
}

function markdownPosition(blocks: MarkdownBlock[], hash: string, anchor: ReviewAnchor) {
  const original = blocks[anchor.index];
  const matches = (block: MarkdownBlock) =>
    block.heading === anchor.heading && block.source === anchor.source;
  if (anchor.hash === hash && original && matches(original)) return original.index;
  const candidates = blocks.filter(matches);
  return candidates.length === 1 ? candidates[0].index : null;
}

/** Resolve original positions only in the same version; require a unique match in later versions. */
export function placeReviewDrafts(
  drafts: ReviewDraft[],
  hash: string,
  blocks: MarkdownBlock[],
  source?: string,
) {
  const file: ReviewDraft[] = [];
  const placement = new Map<number, ReviewDraft[]>();
  const unplaced: ReviewDraft[] = [];
  function bucket(anchor: ReviewAnchor) {
    if (anchor.kind === 'file') return file;
    const index =
      source === undefined
        ? markdownPosition(blocks, hash, anchor)
        : textPosition(source, hash, anchor);
    if (index === null) return unplaced;
    const group = placement.get(index) ?? [];
    placement.set(index, group);
    return group;
  }
  for (const draft of drafts) bucket(draft.anchor).push(draft);
  return { file, placement, unplaced };
}
