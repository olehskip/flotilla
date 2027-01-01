import { useSyncExternalStore } from 'react';
import { getSharedValue, setSharedValue, subscribeUiStateKey } from '../../app/uiState';

/** How the chat shows thinking blocks (spec V4): hidden, the first 3 lines, or whole. */
export const THINKING_MODES = ['off', 'short', 'full'] as const;
export type ThinkingMode = (typeof THINKING_MODES)[number];

/** Return the current shared thinking mode, defaulting to `'short'`. */
function readMode(): ThinkingMode {
  return getSharedValue('thinking') ?? 'short';
}

let subscriberCount = 0;

/** Set the mode for every chat on the page and keep it across devices (spec V4). */
export function setThinkingMode(mode: ThinkingMode) {
  setSharedValue('thinking', mode);
}

/** Alt+T cycles Off, Short and Full (spec V4); Alt+Shift+T stays the tab strip's. */
function onKey(event: KeyboardEvent) {
  if (!event.altKey || event.shiftKey || event.ctrlKey || event.metaKey) return;
  if (event.code !== 'KeyT') return;
  event.preventDefault();
  const current = readMode();
  setThinkingMode(THINKING_MODES[(THINKING_MODES.indexOf(current) + 1) % THINKING_MODES.length]);
}

/** One key listener for the page, however many chats show thinking. */
function subscribe(listener: () => void) {
  if (
    subscriberCount === 0 &&
    typeof window !== 'undefined' &&
    typeof window.addEventListener === 'function'
  ) {
    window.addEventListener('keydown', onKey);
  }
  subscriberCount += 1;
  const unsubscribe = subscribeUiStateKey('thinking', listener);
  return () => {
    unsubscribe();
    subscriberCount -= 1;
    if (
      subscriberCount === 0 &&
      typeof window !== 'undefined' &&
      typeof window.removeEventListener === 'function'
    ) {
      window.removeEventListener('keydown', onKey);
    }
  };
}

/** The shared thinking mode, synced across the session page, grid panes, and devices. */
export function useThinkingMode(): ThinkingMode {
  return useSyncExternalStore(subscribe, readMode, readMode);
}
