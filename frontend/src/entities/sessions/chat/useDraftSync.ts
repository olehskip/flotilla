import { useMemo, useEffect, useRef, useState } from 'react';
import * as Model from '../model';

export const DRAFT_PAUSE_MS = 1000;
/** Keep local edits until acknowledged and serialize pending saves before sending. */
export function useDraftSync(
  session: Pick<Model.SessionRow, 'id' | 'name' | 'draft'>,
  updateDraftLocal: (name: string, text: string) => void,
) {
  const sessionKey = session.id ?? session.name;
  const remoteDraft = session.draft ?? '';
  const [text, setText] = useState(remoteDraft);
  const [error, setError] = useState<string | null>(null);
  const state = useRef({
    key: sessionKey,
    name: session.name,
    remote: remoteDraft,
    text,
    synced: text,
    touched: false,
    focused: false,
    mounted: true,
    timer: undefined as number | undefined,
    saving: null as Promise<void> | null,
  }).current;
  state.remote = remoteDraft;
  const { replace, cancel, flush, onEdit, sync } = useMemo(() => {
    function replace(value: string, touched = false) {
      state.text = value;
      state.touched = touched;
      if (!touched) state.synced = value;
      setText(value);
      setError(null);
    }
    function cancel() {
      window.clearTimeout(state.timer);
      state.timer = undefined;
    }
    // Serialize all writes. Cleanup captures the old session and text, normal saves read the latest.
    function flush(leaving = false) {
      cancel();
      const { key, name, text } = state;
      if (leaving && text === state.synced) return;
      const save = async () => {
        if (!leaving && key !== state.key) return;
        const value = leaving ? text : state.text;
        const target = leaving ? name : state.name;
        if (!leaving && value === state.synced) {
          state.touched = false;
          return;
        }
        try {
          const saved = await Model.saveSessionDraft(target, value);
          updateDraftLocal(target, saved.draft);
          if (leaving || key !== state.key) return;
          state.synced = saved.draft;
          if (state.text === value) state.touched = false;
          if (state.mounted) setError(null);
        } catch (error) {
          if (!leaving && state.mounted && key === state.key)
            setError(error instanceof Error ? error.message : String(error));
        }
      };
      const next = (state.saving ?? Promise.resolve()).then(save).finally(() => {
        if (state.saving === next) state.saving = null;
      });
      state.saving = next;
    }
    function onEdit(value: string) {
      replace(value, true);
      cancel();
      state.timer = window.setTimeout(() => flush(), DRAFT_PAUSE_MS);
    }
    function sync() {
      const { focused, text, remote, synced, touched, timer } = state;
      if (touched || text === remote) return;
      if (focused ? text === '' : timer === undefined && text === synced) replace(remote);
    }
    return { replace, cancel, flush, onEdit, sync };
  }, [state, updateDraftLocal]);
  useEffect(() => {
    state.mounted = true;
    if (state.key !== sessionKey) {
      state.key = sessionKey;
      state.focused = false;
      replace(state.remote);
    }
    return () => {
      state.mounted = false;
      if (state.timer !== undefined) flush(true);
    };
  }, [sessionKey, state, replace, flush]);
  useEffect(() => {
    state.name = session.name;
  }, [state, session.name]);
  useEffect(sync, [sessionKey, remoteDraft, sync]);
  return {
    text,
    error,
    onEdit,
    onFocus() {
      state.focused = true;
    },
    onBlur() {
      state.focused = false;
      if (state.timer !== undefined) flush();
      else sync();
    },
    prepareSubmit() {
      cancel();
      replace('', true);
    },
    async awaitInFlight() {
      while (state.saving) await state.saving;
    },
    markSent() {
      updateDraftLocal(state.name, '');
      state.synced = '';
      if (!state.text && state.timer === undefined) state.touched = false;
      if (state.mounted) setError(null);
    },
    restoreOnFailure(sent: string) {
      if (sent && !state.text) onEdit(sent);
    },
  };
}
