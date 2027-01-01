import { readStored, writeStored } from './storage';

export function viewLabel(view: string) {
  if (view === 'usage-left') return 'Usage';
  if (view === 'needs-me') return 'Needs me';
  return view[0].toUpperCase() + view.slice(1);
}

/** Sub-views are in switch order, with the default first. Remembering groups reopen the last selection on this device. */
function group<T extends string>(label: string, remember: boolean, ...views: T[]) {
  return { label, remember, views: views.map((view) => ({ view, label: viewLabel(view) })) };
}

/** Nav items whose pages hold sub-views and a switch between them. */
export const NAV_GROUPS = {
  sessions: group('Sessions', false, 'sessions', 'workspaces'),
  resources: group('Resources', true, 'runs', 'processes', 'files', 'watches'),
  other: group('Other', true, 'messages', 'graph', 'stats', 'retro'),
};
export type NavGroupId = keyof typeof NAV_GROUPS;
export type NavGroup = (typeof NAV_GROUPS)[NavGroupId];

/** The nav items in order; a group's item has the group's id. */
export const NAV_ITEMS = [
  'sessions',
  'overview',
  'needs-me',
  'resources',
  'worktrees',
  'harness',
  'usage-left',
  'settings',
  'other',
] as const;

const groups = Object.keys(NAV_GROUPS) as NavGroupId[];
const standalone = NAV_ITEMS.filter(
  (item): item is Exclude<typeof item, NavGroupId> => !(item in NAV_GROUPS),
);
const grouped = groups.flatMap((id) => NAV_GROUPS[id].views.map(({ view }) => view));
/** Cards and grids have addresses but no top-level navigation item. */
export const PAGE_VIEWS = [...standalone, ...grouped, 'cards', 'grid'] as const;

/** Storage key for a remembering nav group's last selected view. */
const storageKey = (group: NavGroupId) => `flotilla.nav.${group}`;

/** Which group a route's view belongs to, or null when it is not grouped. */
export function groupOf(view: string | null): NavGroupId | null {
  return groups.find((id) => NAV_GROUPS[id].views.some((entry) => entry.view === view)) ?? null;
}

/** Which top nav item stays selected for a route's view, or null when none does. */
export function navItemOf(view: string | null): string | null {
  return groupOf(view) ?? standalone.find((item) => item === view) ?? null;
}

/** The remembered sub-view of a group on this device, falling back to its first view. */
export function lastView(group: NavGroupId): string {
  const spec = NAV_GROUPS[group];
  const fallback = spec.views[0]!.view;
  if (!spec.remember) return fallback;
  const stored = readStored(storageKey(group));
  return stored && spec.views.some((entry) => entry.view === stored) ? stored : fallback;
}

/** The address a click on a nav item opens. */
export function navItemPath(item: string): string {
  if (item in NAV_GROUPS) return `/${lastView(item as NavGroupId)}`;
  return `/${item}`;
}

/** Record a view shown on screen; only a remembering group's views are stored. */
export function rememberView(view: string | null): void {
  const group = groupOf(view);
  if (!group || !view || !NAV_GROUPS[group].remember) return;
  writeStored(storageKey(group), view);
}
