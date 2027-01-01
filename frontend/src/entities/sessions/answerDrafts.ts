import { subscriptions } from '../../ui/board/subscriptions';
import { useSyncExternalStore } from 'react';

/** The choices made for one question: the picked labels (or the Other mark) and the Other text. */
export type Draft = { picked: string[]; other: string };

/**
 * The answers picked but not yet sent, per question form (`${name}:${id}`), kept outside the
 * form so they outlive it: a remount, a switch to another tab and back, or a reload of the page
 * (sessionStorage, so a phone browser that drops the page in the background brings them back).
 */
const STORAGE_KEY = 'flotilla.answer-drafts';

function readStored(): Record<string, Draft[]> {
  try {
    const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? '{}') as unknown;
    return saved && typeof saved === 'object' ? (saved as Record<string, Draft[]>) : {};
  } catch {
    // Storage off or unreadable: start empty.
    return {};
  }
}

let drafts = readStored();
const { subscribe, notify } = subscriptions();

function write(next: Record<string, Draft[]>) {
  drafts = next;
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(drafts));
  } catch {
    // Storage off: the drafts last until the page reloads.
  }
  notify();
}

export const draftKey = (name: string, id: string) => `${name}:${id}`;

/** The drafts of one form, or undefined before anything is picked in it. */
export function useAnswerDrafts(key: string): Draft[] | undefined {
  return useSyncExternalStore(subscribe, () => drafts[key]);
}

/**
 * Keep question `index`'s draft in one form; `shown` are the form's drafts as it shows them, for
 * the questions nothing was kept for yet.
 */
export function setAnswerDraft(key: string, index: number, draft: Draft, shown: Draft[]) {
  const current = drafts[key] ?? [];
  write({
    ...drafts,
    [key]: shown.map((item, at) => (at === index ? draft : (current[at] ?? item))),
  });
}

/** Forget the drafts of one form, after its answers were sent. */
export function clearAnswerDrafts(key: string) {
  if (!(key in drafts)) return;
  const { [key]: _gone, ...rest } = drafts;
  write(rest);
}
