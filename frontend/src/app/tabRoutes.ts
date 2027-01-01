export const MAX_CLOSED = 10;
export const ACTIVE_TAB_KEY = 'flotilla.active-tab';

export function browserAddress() {
  const location = globalThis.window?.location;
  return location ? location.pathname + location.search + location.hash : '';
}

export const paneTabs = [
  'chat',
  'questions',
  'agents',
  'overview',
  'usage',
  'messages',
  'memory',
  'git',
  'notes',
] as const;
export const SESSION_TABS = [...paneTabs, 'specs'] as const;

/** The route path of a tab address. */
export const pathOf = (url: string): string => url.split(/[?#]/, 1)[0];

/** The query of a tab address, excluding the fragment. */
export function searchOf(url: string): string {
  const address = url.split('#', 1)[0];
  const queryStart = address.indexOf('?');
  return queryStart < 0 ? '' : address.slice(queryStart + 1);
}

/** Redirect the former Starred page address while retaining query and fragment. */
export const overviewUrl = (url: string): string =>
  url.replace(/^\/starred\/?(?=[?#]|$)/, '/overview');

export const ARTIFACT_TAB_PARAM = 'artifact-tab';

/** Identify a separately opened Specs tab by its original file locator. */
export function artifactTabId(url: string): string | null {
  if (!/^\/sessions\/[^/]+(?:\/agents\/[^/]+)?\/specs$/.test(pathOf(url))) return null;
  return new URLSearchParams(searchOf(url)).get(ARTIFACT_TAB_PARAM) || null;
}

/** Give a file its own board tab while keeping its normal viewer URL and query. */
export function artifactTabUrl(url: string): string {
  const params = new URLSearchParams(searchOf(url));
  const locator = params.get('abs') ?? params.get('path');
  if (!locator) return url;
  params.set(ARTIFACT_TAB_PARAM, locator);
  return `${pathOf(url)}?${params}`;
}

/**
 * What makes two addresses the same tab: the session or workspace whatever its inner tab, the
 * grid by its sessions, otherwise the page.
 */
export function routeKey(url: string): string {
  const [view = '', id] = pathOf(overviewUrl(url)).split('/').slice(1);
  if (!view) return 'sessions';
  const artifact = artifactTabId(url);
  if (artifact) return `${pathOf(url)}?${ARTIFACT_TAB_PARAM}=${encodeURIComponent(artifact)}`;
  if ((view === 'sessions' || view === 'workspaces') && id) return `${view}/${id}`;
  if (view === 'grid') return `grid?${new URLSearchParams(searchOf(url)).get('s') ?? ''}`;
  return view;
}

/**
 * Whether an address opens in a tab: a session page and every address under it, a workspace page
 * or a grid. Every other address is a page, shown without a tab.
 */
export function isTabRoute(url: string): boolean {
  const [view = '', id] = pathOf(overviewUrl(url)).split('/').slice(1);
  return ((view === 'sessions' || view === 'workspaces') && !!id) || view === 'grid';
}
