import { useSyncExternalStore } from 'react';
import { getSharedValue, setSharedValue, subscribeUiStateKey } from '../../app/uiState';

/** Remember the chosen sort for every sessions table across devices (spec A3). */
export function saveSort(sort: string) {
  setSharedValue('sessions_sort', sort);
}

/** Subscribe to the shared sessions table sort. */
const subscribe = (listener: () => void) => subscribeUiStateKey('sessions_sort', listener);
/** Read the shared sessions table sort, or null for the default order. */
const getSort = () => getSharedValue('sessions_sort') ?? null;

/** The saved sort as stored; `resolveSort` checks it. */
export function useSavedSort(): string | null {
  return useSyncExternalStore(subscribe, getSort);
}
