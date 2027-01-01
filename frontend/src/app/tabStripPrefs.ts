import { panelPrefs } from './panelPrefs';

export const SHOW_TAB_STRIP_KEY = 'flotilla.show-tab-strip';

/** Decode the device-local tab strip visibility flag, defaulting to shown (`true`). */
export function parseShowTabStrip(value: string | null): boolean {
  return !['false', '0'].includes(value?.trim().toLowerCase() ?? '');
}

const visibility = panelPrefs(SHOW_TAB_STRIP_KEY, parseShowTabStrip, true);

/** Return whether the session tab strip is shown on this device. */
export const getShowTabStrip = visibility.get;

/** Subscribe to the device-local session tab strip visibility setting. */
export const useShowTabStrip = visibility.usePrefs;

/** Persist whether the session tab strip is shown on this device, keeping in memory on failure. */
export function setShowTabStrip(show: boolean): void {
  visibility.change(() => show);
}
