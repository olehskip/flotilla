import { useMemo, useEffect, useRef, useState } from 'react';
import { useTouchTyping } from '../../../ui/useTouchTyping';
import * as Model from '../model';

export const DRAFT_PAUSE_MS = 1000;
/** Keep local edits until acknowledged and serialize pending saves before sending. */
export function useDraftSync(
  session: Pick<Model.SessionRow, 'id' | 'name' | 'draft' | 'draft_version'>,
  updateDraftLocal: (name: string, text: string, version: string) => void,
) {
  const sessionKey = session.id ?? session.name;
  const touch = useTouchTyping();
  const remoteDraft = session.draft ?? '';
  const remoteVersion = session.draft_version ?? '';
  const [text, setText] = useState(remoteDraft);
  const [error, setError] = useState<string | null>(null);
  const state = useRef({
    key: sessionKey,
    name: session.name,
    remote: remoteDraft,
    remoteVersion,
    version: remoteVersion,
    submission: 0,
    afterSubmit: false,
    text,
    synced: text,
    touched: false,
    focused: false,
    mounted: true,
    timer: undefined as number | undefined,
    saving: null as Promise<void> | null,
  }).current;
  state.remote = remoteDraft;
  state.remoteVersion = remoteVersion;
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
    function flush(leaving = false, force = false) {
      cancel();
      const { key, name, text, submission } = state;
      if (leaving && !state.saving && text === state.synced) return;
      const save = async () => {
        if (!leaving && (key !== state.key || submission !== state.submission)) return;
        const value = leaving ? text : state.text;
        const target = leaving ? name : state.name;
        if (!leaving && !force && value === state.synced) {
          state.touched = false;
          return;
        }
        try {
          const version = globalThis.crypto.getRandomValues(new Uint32Array(2)).join('-');
          const saved = await Model.saveSessionDraft(target, value, version);
          updateDraftLocal(target, saved.draft, version);
          if (leaving || key !== state.key) return;
          state.synced = saved.draft;
          state.version = version;
          if (submission !== state.submission) return;
          if (state.text === value) state.touched = false;
          if (state.mounted) setError(null);
        } catch (error) {
          if (!leaving && state.mounted && key === state.key && submission === state.submission)
            setError(error instanceof Error ? error.message : String(error));
        }
      };
      const next = (state.saving ?? Promise.resolve()).then(save).finally(() => {
        if (state.saving === next) state.saving = null;
      });
      state.saving = next;
    }
    function onEdit(value: string) {
      const starting = touch && !state.text.trim() && !state.synced.trim() && value.trim();
      replace(value, true);
      if (state.afterSubmit && value.trim()) {
        state.afterSubmit = false;
        return flush(false, true);
      }
      if (starting && !state.saving) return flush();
      // Save during continuous typing so an active draft keeps its delivery hold.
      if (state.timer === undefined) state.timer = window.setTimeout(() => flush(), DRAFT_PAUSE_MS);
    }
    function sync() {
      const { focused, text, remote, synced, touched, timer } = state;
      if (touched) return;
      if (text === remote || (focused ? text === '' : timer === undefined && text === synced)) {
        state.version = state.remoteVersion;
        if (text !== remote) replace(remote);
      }
    }
    return { replace, cancel, flush, onEdit, sync };
  }, [state, updateDraftLocal, touch]);
  useEffect(() => {
    state.mounted = true;
    if (state.key !== sessionKey) {
      state.key = sessionKey;
      state.focused = false;
      state.afterSubmit = false;
      state.version = state.remoteVersion;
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
  useEffect(sync, [sessionKey, remoteDraft, remoteVersion, sync]);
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
      const submission = ++state.submission;
      state.afterSubmit = true;
      replace('', true);
      const untouched = () =>
        state.key === sessionKey &&
        state.submission === submission &&
        state.afterSubmit &&
        !state.text;
      return {
        version: Promise.resolve(state.saving).then(() => state.version),
        markSent() {
          if (!untouched()) return;
          updateDraftLocal(state.name, '', '');
          state.synced = '';
          state.version = '';
          if (state.timer === undefined) state.touched = false;
          if (state.mounted) setError(null);
        },
        restoreOnFailure(sent: string) {
          if (!untouched()) return;
          state.afterSubmit = false;
          if (sent === state.synced) replace(sent);
          else onEdit(sent);
        },
      };
    },
  };
}
