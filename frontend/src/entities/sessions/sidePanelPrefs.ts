import { panelFields, panelPrefs } from '../../app/panelPrefs';

export const SIDE_PANEL_PREFS_KEY = 'flotilla.side-panel';
export type SidePanelTab = 'doing' | 'git' | 'notes';
export type SidePanelPrefs = { open: boolean; tab: SidePanelTab };

/** Decode right-panel preferences, falling back independently per field on missing or invalid data. */
export function parseSidePanelPrefs(value: string | null): SidePanelPrefs {
  const { open, tab } = panelFields(value);
  return {
    open: typeof open === 'boolean' ? open : true,
    tab: tab === 'doing' || tab === 'git' || tab === 'notes' ? tab : 'doing',
  };
}

const prefs = panelPrefs(SIDE_PANEL_PREFS_KEY, parseSidePanelPrefs, true);
export const getSidePanelPrefs = prefs.get;
export const useSidePanelPrefs = prefs.usePrefs;

/** Show or hide the right-side Doing/Git/Notes panel on this device. */
export const setSidePanelOpen = prefs.setter('open');

/** Select the active tab inside the right-side panel on this device. */
export const setSidePanelTab = prefs.setter('tab');
