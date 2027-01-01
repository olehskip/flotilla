import { panelPrefs } from '../../app/panelPrefs';
import type { GraphWindow } from './model';

const GRAPH_WINDOWS: readonly GraphWindow[] = ['1h', 'today', '7d', 'all'];

export type GraphPrefs = {
  window: GraphWindow;
  hideStopped: boolean;
  workspace: string | null;
  search: string;
};

export const GRAPH_PREFS_KEY = 'flotilla.graph';

/** Decode stored graph filter and window preferences, falling back cleanly on bad input. */
export function parseGraphPrefs(value: string | null): GraphPrefs {
  let stored: Partial<GraphPrefs> | null = null;
  try {
    stored = JSON.parse(value ?? 'null');
  } catch {
    // Invalid JSON uses the defaults.
  }
  const window = stored?.window && GRAPH_WINDOWS.includes(stored.window) ? stored.window : 'today';
  return {
    window,
    hideStopped: stored?.hideStopped === true,
    workspace: typeof stored?.workspace === 'string' && stored.workspace ? stored.workspace : null,
    search: typeof stored?.search === 'string' ? stored.search : '',
  };
}

const prefs = panelPrefs(GRAPH_PREFS_KEY, parseGraphPrefs);
export const useGraphPrefs = prefs.usePrefs;

/** Persist the selected traffic time window (`1h`, `today`, `7d`, or `all`). */
export const setGraphWindow = prefs.setter('window');

/** Persist whether stopped sessions are hidden on this device. */
export const setGraphHideStopped = prefs.setter('hideStopped');

/** Persist the selected workspace filter ID, or null for all workspaces. */
export const setGraphWorkspace = prefs.setter('workspace');

/** Persist the node search filter string on this device. */
export const setGraphSearch = prefs.setter('search');
