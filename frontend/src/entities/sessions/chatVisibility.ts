import { useMemo, useState, useSyncExternalStore } from 'react';
import {
  getSharedValue,
  subscribeUiStateKey,
  updateSharedValue,
  type ChatVisibility,
  type SharedUiState,
} from '../../app/uiState';
import { useThinkingMode } from './thinking';

export type { ChatVisibility };
type Overrides = Partial<ChatVisibility>;

const subscribe = (listener: () => void) => subscribeUiStateKey('chat_visibility', listener);
const read = () => getSharedValue('chat_visibility');

export function useChatVisibility(name?: string): ChatVisibility {
  const state = useSyncExternalStore(subscribe, read, read);
  const local = name ? state?.sessions?.[name] : undefined;
  const mode = useThinkingMode();
  const thinking = local?.thinking ?? mode;
  const delegates = local?.delegates ?? state?.delegates ?? true;
  const tools = local?.tools ?? state?.tools ?? true;
  return useMemo(() => ({ thinking, delegates, tools }), [thinking, delegates, tools]);
}

export function setActivityVisibility(key: 'delegates' | 'tools', show: boolean) {
  updateSharedValue('chat_visibility', (state) => ({ ...state, [key]: show }));
}

/** Reapply only edited fields if another browser changes the same shared key. */
export function useVisibilityDraft(name: string) {
  const state = useSyncExternalStore(subscribe, read, read);
  const saved = state?.sessions?.[name];
  const [changes, setChanges] = useState<Overrides>({});
  const keys = (Object.keys(changes) as (keyof Overrides)[]).filter(
    (key) => changes[key] !== saved?.[key],
  );

  function save() {
    updateSharedValue('chat_visibility', (current) => {
      const sessions = { ...current?.sessions };
      const next = { ...sessions[name] };
      for (const key of keys) {
        if (changes[key] === undefined) delete next[key];
        else Object.assign(next, { [key]: changes[key] });
      }
      if (Object.keys(next).length) sessions[name] = next;
      else delete sessions[name];
      const result: SharedUiState['chat_visibility'] = { ...current, sessions };
      if (!Object.keys(sessions).length) delete result.sessions;
      return result;
    });
  }

  return {
    value: { ...saved, ...changes },
    edit: (patch: Overrides) => setChanges((prev) => ({ ...prev, ...patch })),
    dirty: keys.length > 0,
    save,
  };
}
