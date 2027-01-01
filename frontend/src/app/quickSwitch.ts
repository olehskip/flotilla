export type Range = [start: number, end: number]; // end exclusive, UTF-16 code units
export type SwitchSession = {
  name: string;
  summary: string;
  title?: string | null;
  parent?: string | null;
};
export type SwitchResult = {
  name: string;
  nameRanges: Range[];
  line: string;
  lineRanges: Range[];
  title?: string;
  titleRanges?: Range[];
  parent?: string;
};

export const MAX_RECENT = 30;

export function queryWords(query: string): string[] {
  return [...new Set(query.toLowerCase().split(/\s+/).filter(Boolean))];
}

/** Map lower-case UTF-16 units back to whole code points, even when case expands. */
function wordRanges(text: string, words: string[]): Range[] {
  if (!words.length) return [];
  let lower = '';
  const offsets: Range[] = [];
  let offset = 0;
  for (const char of text) {
    lower += char.toLowerCase();
    while (offsets.length < lower.length) offsets.push([offset, offset + char.length]);
    offset += char.length;
  }
  const merged: Range[] = [];
  for (let at = 0; at < lower.length; at++) {
    for (const word of words) {
      if (!lower.startsWith(word, at)) continue;
      const start = offsets[at][0],
        end = offsets[at + word.length - 1][1];
      const last = merged.at(-1);
      if (last && start <= last[1]) last[1] = Math.max(last[1], end);
      else merged.push([start, end]);
    }
  }
  return merged;
}

/** Session prefixes count only when every word hits name/title. Action prefixes always count. */
function score(words: string[], primary: string[], secondary: string[], action = false) {
  const missing = words.filter((word) => !primary.some((text) => text.includes(word)));
  if (missing.some((word) => !secondary.some((text) => text.includes(word)))) return null;
  if (!action && missing.length) return 2;
  if (!words.length || primary.some((text) => text.startsWith(words[0]))) return 0;
  return missing.length < words.length ? 1 : 2;
}

function compare(a: string, b: string) {
  return a < b ? -1 : a > b ? 1 : 0;
}

export function switchResults(
  sessions: SwitchSession[],
  query: string,
  recent: string[],
  current: string | null,
): SwitchResult[] {
  const words = queryWords(query);
  // First occurrence wins. Current session comes last within its tier.
  const recency = new Map([...new Set(recent)].map((name, index) => [name, index]));
  const rank = (name: string) =>
    name === current ? recent.length + 1 : (recency.get(name) ?? recent.length);
  return sessions
    .flatMap((session) => {
      const name = session.name.toLowerCase();
      const title = session.title?.toLowerCase() ?? '';
      const tier = score(words, [name, title], [session.summary.toLowerCase()]);
      if (tier === null) return [];
      const order = rank(session.name);
      const lower = order < recent.length ? '' : title || name;
      return [{ session, tier, order, lower }];
    })
    .sort(
      (a, b) =>
        a.tier - b.tier ||
        a.order - b.order ||
        compare(a.lower, b.lower) ||
        compare(a.session.name, b.session.name),
    )
    .map(({ session: { name, title, parent, summary } }) => {
      const lines = summary.split('\n');
      const hit = lines.find((line) => {
        const lower = line.toLowerCase();
        return words.some((word) => lower.includes(word));
      });
      const line = hit ?? lines.find((line) => line.trim()) ?? '';
      const nameRanges = wordRanges(name, words);
      const result: SwitchResult = { name, nameRanges, line, lineRanges: wordRanges(line, words) };
      if (title) {
        result.title = title;
        result.titleRanges = wordRanges(title, words);
      }
      if (parent) result.parent = parent;
      return result;
    });
}

export function recordRecent(list: string[], name: string): string[] {
  return [name, ...list.filter((item) => item !== name)].slice(0, MAX_RECENT);
}

export function renameRecent(list: string[], oldName: string, newName: string): string[] {
  if (!list.includes(oldName)) return list;
  return [...new Set(list.map((item) => (item === oldName ? newName : item)))];
}

type Shortcut = Pick<KeyboardEvent, 'code'> &
  Partial<Pick<KeyboardEvent, 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey' | 'isComposing'>>;
function matchesKey(event: Shortcut, code: string, shift = false) {
  const { ctrlKey, metaKey, altKey, shiftKey, isComposing } = event;
  return (
    event.code === code && !!(ctrlKey || metaKey) && !altKey && !!shiftKey === shift && !isComposing
  );
}
export const isSwitcherKey = (event: Shortcut & { key: string }) =>
  matchesKey(event, 'KeyK') || matchesKey(event, 'KeyP', true);
export const isChatFindKey = (event: Shortcut) => matchesKey(event, 'KeyF');

export type PaletteAction = {
  id: string;
  label: string;
  keywords?: string[];
  shortcut?: string;
  disabled?: boolean;
};

export type ActionMatch = Pick<PaletteAction, 'id' | 'label' | 'shortcut'> & {
  labelRanges: Range[];
};

/** The session at a tab address, including a child session on its parent's Agents tab. */
export function activeSessionOfUrl(
  url: string,
  sessions: Record<string, { parent?: string | null }>,
): string | null {
  const [, view, name, tab, child] = url.split(/[?#]/, 1)[0].split('/');
  if (!url.startsWith('/') || view !== 'sessions' || !name) return null;
  try {
    const parentName = decodeURIComponent(name);
    if (tab === 'agents' && child) {
      const childName = decodeURIComponent(child);
      if (sessions[childName]?.parent === parentName) return childName;
    }
    return Object.hasOwn(sessions, parentName) ? parentName : null;
  } catch {
    return null;
  }
}

export const isCommandQuery = (query: string) => query.trimStart().startsWith('>');

export function matchActions(actions: PaletteAction[], query: string): ActionMatch[] {
  const words = queryWords(query.trimStart().replace(/^>/, ''));
  const phrase = words.join(' ');
  return actions
    .flatMap(({ id, label, keywords = [], shortcut, disabled }) => {
      if (disabled) return [];
      const terms = keywords.map((word) => word.toLowerCase());
      const lower = label.toLowerCase();
      const tier = lower === phrase ? -1 : score(words, [lower], terms, true);
      if (tier === null) return [];
      const match: ActionMatch = { id, label, labelRanges: wordRanges(label, words) };
      if (shortcut) match.shortcut = shortcut;
      return [{ tier, match }];
    })
    .sort((a, b) => a.tier - b.tier)
    .map(({ match }) => match);
}
