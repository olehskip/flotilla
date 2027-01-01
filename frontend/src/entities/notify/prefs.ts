import { useSyncExternalStore } from 'react';
import { panelFields, panelPrefs } from '../../app/panelPrefs';
import { readStored, writeStored } from '../../app/storage';
import { subscriptions } from '../../ui/board/subscriptions';
import { NARROW } from '../../ui/useNarrow';
import { defaultAlerts } from './alertRegistry';
import type { BadgeMode } from './needsMe';

const badge = panelPrefs<{ mode: BadgeMode }>('flotilla.needs-me-badge', (value) => {
  const { mode } = panelFields(value);
  return { mode: mode === 'urgent' || mode === 'none' ? mode : 'all' };
});
export const useBadgePrefs = badge.usePrefs;
export const setBadgeMode = badge.setter('mode');

export const USAGE_THRESHOLDS = [25, 10, 5, 1, 0];
const KEY = 'flotilla.notify';
const defaults = {
  on: true,
  messages: true,
  mutedUntil: 0,
  kinds: null as string[] | null,
  workspace: null as string | null,
  alerts: defaultAlerts,
  thresholds: USAGE_THRESHOLDS,
  longToolMinutes: 10,
};
export type NotifyPrefs = typeof defaults;

const saved = panelFields(readStored(KEY) ?? null) as Partial<NotifyPrefs> & {
  messagesChosen?: boolean;
};
// Older saves wrote messages:true even when the user hadn't chosen a value.
let chosen = saved.messages === false || (saved.messagesChosen === true && saved.messages === true);
let prefs = {
  ...defaults,
  ...saved,
  alerts: { ...defaultAlerts, ...(typeof saved.alerts === 'object' && saved.alerts) },
};
const { subscribe, notify } = subscriptions();
const media = () => globalThis.window?.matchMedia?.(NARROW);
function listen(listener: () => void) {
  const unsubscribe = subscribe(listener);
  const query = media();
  query?.addEventListener('change', listener);
  return () => {
    unsubscribe();
    query?.removeEventListener('change', listener);
  };
}
function get() {
  const messages = chosen ? prefs.messages : !media()?.matches;
  if (prefs.messages !== messages) prefs = { ...prefs, messages };
  return prefs;
}

export function setPrefs(patch: Partial<NotifyPrefs>) {
  chosen ||= typeof patch.messages === 'boolean';
  prefs = { ...prefs, ...patch };
  writeStored(
    KEY,
    JSON.stringify({
      ...prefs,
      messages: chosen ? prefs.messages : undefined,
      messagesChosen: chosen || undefined,
    }),
  );
  notify();
}

export function useNotifyPrefs(): NotifyPrefs {
  return useSyncExternalStore(listen, get, get);
}

export const toastsLive = (value: NotifyPrefs, now: number) => value.on && value.mutedUntil <= now;
