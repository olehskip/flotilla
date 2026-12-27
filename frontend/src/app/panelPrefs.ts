import { useSyncExternalStore } from 'react';
import { readStored, writeStored } from './storage';
import { subscriptions } from '../ui/board/subscriptions';

/** Decode saved panel fields independently, treating malformed JSON as missing. */
export function panelFields(value: string | null): Record<string, unknown> {
  try {
    const parsed: unknown = JSON.parse(value ?? 'null');
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed))
      return parsed as Record<string, unknown>;
  } catch {
    // Malformed JSON falls back to defaults.
  }
  return {};
}

/** Share a device-local snapshot across panels and tabs, retaining unsaved edits in memory. */
export function panelPrefs<T>(
  key: string,
  parse: (value: string | null) => T,
  allowMissingArea = false,
) {
  const { subscribe, notify } = subscriptions();
  function read() {
    const saved = readStored(key);
    return saved === undefined ? undefined : parse(saved);
  }
  let current = read() ?? parse(null);
  let unsaved = false;
  const get = () => current;
  function publish(next: T) {
    if (next === current) return;
    current = next;
    notify();
  }
  function change(edit: (prefs: T) => T) {
    const base = unsaved ? current : (read() ?? current);
    const next = edit(base);
    if (next !== base) unsaved = !writeStored(key, JSON.stringify(next));
    publish(next);
  }
  function setter<K extends keyof T>(field: K) {
    return (value: T[K]) =>
      change((prefs) => (prefs[field] === value ? prefs : { ...prefs, [field]: value }));
  }
  globalThis.addEventListener?.('storage', (event) => {
    if (unsaved || (event.key !== key && event.key !== null)) return;
    if ((allowMissingArea && !event.storageArea) || event.storageArea === localStorage)
      publish(read() ?? current);
  });
  return {
    get,
    setter,
    change,
    notify,
    subscribe,
    usePrefs: () => useSyncExternalStore(subscribe, get, get),
  };
}
