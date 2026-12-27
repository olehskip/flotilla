/** Pure @mention query detection, candidate ranking, and insertion (no React/antd/kit imports). */

export type MentionMatch = {
  start: number;
  end: number;
  query: string;
};

export type MentionKind = 'subagent' | 'child' | 'session';

export type MentionCandidate = {
  kind: MentionKind;
  token: string;
  label: string;
  detail: string;
  status: string;
  active: boolean;
};

export type MentionSessionInput = {
  name: string;
  running: boolean;
  status: string;
  summary: string;
  parent?: string | null;
  title?: string | null;
};

export type MentionSubagentInput = {
  id: string;
  kind?: 'delegate';
  type: string | null;
  description: string;
  state: string;
  status?: string;
};

const QUERY_CHAR = /^[A-Za-z0-9_.:-]$/;
const DISALLOWED_BEFORE_AT = /^[A-Za-z0-9_.:@-]$/;
const WORD_CHAR_START = /^[\p{L}\p{N}_]/u;

const KIND_RANK: Record<MentionKind, number> = {
  subagent: 0,
  child: 1,
  session: 2,
};

/** Find an active `@query` mention token ending at `caret`, or null if none applies. */
export function findMentionQuery(text: string, caret: number): MentionMatch | null {
  const pos = Number.isFinite(caret) ? Math.max(0, Math.min(text.length, Math.trunc(caret))) : 0;
  if (pos === 0) return null;

  let i = pos;
  while (i > 0 && QUERY_CHAR.test(text[i - 1])) i -= 1;
  if (i === 0 || text[i - 1] !== '@') return null;

  const start = i - 1;
  if (start > 0 && DISALLOWED_BEFORE_AT.test(text[start - 1])) return null;
  return { start, end: pos, query: text.slice(i, pos) };
}

function firstSummaryLine(summary: string): string {
  for (const line of summary.split(/\r\n?|\n/)) {
    const trimmed = line.trim();
    if (trimmed) return trimmed;
  }
  return '';
}

/** Build deduplicated `@mention` candidates for a session from board sessions and its subagents. */
export function buildMentionCandidates(
  currentSession: string,
  sessions: readonly MentionSessionInput[],
  subagents: readonly MentionSubagentInput[],
): MentionCandidate[] {
  const currentRow = sessions.find((session) => session.name === currentSession);
  const currentParent = currentRow?.parent ?? null;
  const seen = new Set<string>();
  const candidates: MentionCandidate[] = [];

  for (const sub of subagents) {
    if (!sub.id || sub.id === currentSession || seen.has(sub.id)) continue;
    seen.add(sub.id);
    const active = sub.state === 'running' || sub.status === 'running';
    const status = sub.status ?? sub.state;
    const label = sub.description.trim() || sub.type || sub.id;
    const detail = [sub.type, sub.id].filter(Boolean).join(' · ');
    candidates.push({
      kind: 'subagent',
      token: sub.id,
      label,
      detail,
      status,
      active,
    });
  }

  const orderedSessions = [
    ...sessions.filter(
      (session) =>
        session.name !== currentSession &&
        (session.parent === currentSession ||
          (currentParent !== null && session.name === currentParent)),
    ),
    ...sessions.filter(
      (session) =>
        session.name !== currentSession &&
        session.parent !== currentSession &&
        (currentParent === null || session.name !== currentParent),
    ),
  ];

  for (const session of orderedSessions) {
    if (!session.name || seen.has(session.name)) continue;
    seen.add(session.name);
    const isFamily =
      session.parent === currentSession ||
      (currentParent !== null && session.name === currentParent);
    candidates.push({
      kind: isFamily ? 'child' : 'session',
      token: session.name,
      label: session.title?.trim() || session.name,
      detail: firstSummaryLine(session.summary),
      status: session.running ? session.status : 'stopped',
      active: session.running,
    });
  }

  return candidates;
}

/** Filter and deterministically rank `@mention` candidates for a query string. */
export function filterMentionCandidates(
  candidates: readonly MentionCandidate[],
  query: string,
): MentionCandidate[] {
  const q = query.trim().toLowerCase();
  const ranked: { candidate: MentionCandidate; tier: number; lowerToken: string }[] = [];

  for (const candidate of candidates) {
    const lowerToken = candidate.token.toLowerCase();
    let tier = 0;
    if (q !== '') {
      const lowerLabel = candidate.label.toLowerCase();
      if (lowerToken.startsWith(q) || lowerLabel.startsWith(q)) {
        tier = 0;
      } else if (lowerToken.includes(q) || lowerLabel.includes(q)) {
        tier = 1;
      } else if (candidate.detail.toLowerCase().includes(q)) {
        tier = 2;
      } else {
        continue;
      }
    }
    ranked.push({ candidate, tier, lowerToken });
  }

  ranked.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    const activeDiff = (a.candidate.active ? 0 : 1) - (b.candidate.active ? 0 : 1);
    if (activeDiff !== 0) return activeDiff;
    const kindDiff = KIND_RANK[a.candidate.kind] - KIND_RANK[b.candidate.kind];
    if (kindDiff !== 0) return kindDiff;
    if (a.lowerToken !== b.lowerToken) return a.lowerToken < b.lowerToken ? -1 : 1;
    if (a.candidate.token !== b.candidate.token) {
      return a.candidate.token < b.candidate.token ? -1 : 1;
    }
    return 0;
  });

  return ranked.map((entry) => entry.candidate);
}

/** Replace the matched `@query` span with `@token` and return the updated text and caret offset. */
export function applyMention(
  text: string,
  match: MentionMatch,
  candidate: Pick<MentionCandidate, 'token'>,
): { text: string; caret: number } {
  const before = text.slice(0, match.start);
  const after = text.slice(match.end);
  const inserted = `@${candidate.token}`;

  if (after === '') {
    return { text: `${before}${inserted} `, caret: before.length + inserted.length + 1 };
  }
  if (after[0] === ' ' || after[0] === '\t') {
    return { text: `${before}${inserted}${after}`, caret: before.length + inserted.length + 1 };
  }
  if (after[0] === '\n' || after[0] === '\r') {
    return { text: `${before}${inserted}${after}`, caret: before.length + inserted.length };
  }
  if (WORD_CHAR_START.test(after)) {
    return { text: `${before}${inserted} ${after}`, caret: before.length + inserted.length + 1 };
  }
  return { text: `${before}${inserted}${after}`, caret: before.length + inserted.length };
}
