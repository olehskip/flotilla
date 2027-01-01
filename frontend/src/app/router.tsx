import { PAGE_VIEWS } from './navGroups';
import { SESSION_TABS } from './tabRoutes';
import { Typography } from 'antd';
import type { MouseEvent, ReactNode } from 'react';
import { openUrl, replaceActive, sessionsListUrl } from './tabs';

export function navigate(
  to: string,
  { replace = false, background = false }: { replace?: boolean; background?: boolean } = {},
) {
  if (replace) replaceActive(to);
  else openUrl(to, { background });
}
export { sessionsListUrl as sessionsListPath };

export { SESSION_TABS };
export type SessionTab = (typeof SESSION_TABS)[number];

function withTab(path: string, tab: SessionTab, agent?: string) {
  const suffix = tab === 'agents' && agent ? '/' + encodeURIComponent(agent) : '';
  return tab === 'chat' ? path : path + '/' + tab + suffix;
}
export function sessionPath(name: string, tab: SessionTab = 'chat', agent?: string) {
  return withTab('/sessions/' + encodeURIComponent(name), tab, agent);
}
export function childSessionPath(
  parent: string,
  child: string,
  tab: SessionTab = 'chat',
  subagent?: string,
) {
  return withTab(sessionPath(parent) + '/agents/' + encodeURIComponent(child), tab, subagent);
}

export function resolvedSessionPath(
  name: string,
  sessions?: Record<string, { parent?: string | null }> | null,
  tab: SessionTab = 'chat',
  agent?: string,
): string {
  const parent = sessions?.[name]?.parent;
  return parent ? childSessionPath(parent, name, tab, agent) : sessionPath(name, tab, agent);
}

export const WORKSPACE_TABS = ['chats', 'sessions', 'notes', 'facts', 'messages'] as const;
export type WorkspaceTab = (typeof WORKSPACE_TABS)[number];
export function workspacePath(id: string, tab: WorkspaceTab = 'chats'): string {
  const path = `/workspaces/${encodeURIComponent(id)}`;
  return tab === 'chats' ? path : `${path}/${tab}`;
}

export function gridPath(names: string[]): string {
  return `/grid?s=${names.map(encodeURIComponent).join(',')}`;
}

export const wantsBackground = (event: MouseEvent<Element>) =>
  event.button === 1 || event.ctrlKey || event.metaKey;

type Click<T extends Element = HTMLElement> = MouseEvent<T>;
const middle =
  <T extends Element>(handle: (event: Click<T>) => void) =>
  (event: Click<T>) => {
    if (event.button === 1) handle(event);
  };

export function segmentedBackgroundHandlers(
  pathAt: (index: number) => string | undefined,
  onPlainClick?: (index: number) => void,
) {
  const indexOf = ({ target, currentTarget }: Click) => {
    const item = target instanceof Element && target.closest('label');
    return item ? [...currentTarget.querySelectorAll('label')].indexOf(item) : -1;
  };
  const background = (event: Click, down = false) => {
    if (!wantsBackground(event)) return;
    const index = indexOf(event);
    if (index < 0) return;
    const path = pathAt(index);
    if (!path) return;
    event.preventDefault();
    if (down) return;
    event.stopPropagation();
    navigate(path, { background: true });
  };
  return {
    onMouseDown: (event: Click) => background(event, true),
    onClickCapture: (event: Click) => background(event),
    onAuxClick: middle(background),
    onClick: onPlainClick
      ? (event: Click) => {
          if (wantsBackground(event) || event.button !== 0) return;
          if (event.target instanceof HTMLInputElement && event.detail > 0) return;
          const index = indexOf(event);
          if (index >= 0) onPlainClick(index);
        }
      : undefined,
  };
}

const FIELD = 'input, textarea, select, [contenteditable="true"]';
const CONTROL =
  'a, button, input, textarea, select, label, [role="button"], [role="checkbox"], [role="combobox"], [contenteditable="true"]';

function notOwnClick({ target, currentTarget }: Click<Element>) {
  // A disabled button still gets a middle click's auxclick in Chromium.
  if (currentTarget.matches(':disabled, [aria-disabled="true"]')) return true;
  if (!(target instanceof Node) || !currentTarget.contains(target)) return true;
  const control = target instanceof Element ? target.closest(CONTROL) : null;
  return !!control && control !== currentTarget && currentTarget.contains(control);
}

export function openOnClick<T extends Element = HTMLElement>(open: (background: boolean) => void) {
  const click = (event: MouseEvent<T>) => {
    const background = wantsBackground(event);
    if (background && notOwnClick(event)) return;
    if (background) event.preventDefault();
    open(background);
  };
  return {
    onMouseDown: (event: MouseEvent<T>) => {
      const field = event.target instanceof Element && event.target.closest(FIELD);
      if (event.button === 1 ? !field : wantsBackground(event) && !notOwnClick(event))
        event.preventDefault();
    },
    onClick: click,
    onAuxClick: middle(click),
  };
}

type LinkProps = {
  to: string;
  children: ReactNode;
  className?: string;
  backgroundTo?: string;
  onNavigate?: () => void;
  onAltClick?: () => void;
  'aria-label'?: string;
  title?: string;
};
export function Link({ to, backgroundTo, onNavigate, onAltClick, ...props }: LinkProps) {
  const onClick = (event: Click) => {
    if (
      onAltClick &&
      event.altKey &&
      !event.shiftKey &&
      !wantsBackground(event) &&
      event.button === 0
    ) {
      event.preventDefault();
      event.stopPropagation();
      onAltClick();
      return;
    }
    if (event.shiftKey || event.altKey || event.button > 1) return;
    const background = wantsBackground(event);
    event.preventDefault();
    if (!background) onNavigate?.();
    navigate(background ? (backgroundTo ?? to) : to, { background });
  };
  return (
    <Typography.Link
      href={to}
      onClick={onClick}
      onMouseDown={(event) => event.button === 1 && event.preventDefault()}
      onAuxClick={middle(onClick)}
      {...props}
    />
  );
}

export type View = (typeof PAGE_VIEWS)[number];
type Route =
  | { view: View | null }
  | ReturnType<typeof sessionDetail>
  | { view: 'workspaces'; workspace: string; tab: WorkspaceTab };

function validTab<T extends string>(tabs: readonly T[], tab: string): tab is T {
  return tabs.some((item) => item === tab);
}

function sessionDetail(
  session: string,
  tab: SessionTab,
  agent: string | null = null,
  child: string | null = null,
  childTab: SessionTab = 'chat',
  childAgent: string | null = null,
) {
  return { view: 'sessions' as const, session, tab, agent, child, childTab, childAgent };
}

const invalid = (): Route => ({ view: null });
const decode = decodeURIComponent;
// Only sessions and workspaces accept a detail path. Cards remains available by direct link.
const details: Partial<Record<View, (id: string, ...parts: string[]) => Route>> = {
  workspaces(id: string, tab = 'chats', ...rest: string[]): Route {
    return !rest.length && validTab(WORKSPACE_TABS, tab)
      ? { view: 'workspaces', workspace: decode(id), tab }
      : invalid();
  },
  sessions(id: string, tab = 'chat', ...rest: string[]): Route {
    const session = decode(id);
    if (!validTab(SESSION_TABS, tab)) return invalid();
    if (!rest.length) return sessionDetail(session, tab);
    // A single agent id is ambiguous until the board resolves parentage.
    const [child, childTab, agent] = rest;
    if (tab !== 'agents' || !child) return invalid();
    if (rest.length === 1) return sessionDetail(session, tab, decode(child));
    if (!validTab(SESSION_TABS, childTab)) return invalid();
    if (rest.length !== 2 && !(rest.length === 3 && childTab === 'agents' && agent))
      return invalid();
    return sessionDetail(session, tab, null, decode(child), childTab, agent ? decode(agent) : null);
  },
};

export function parseRoute(pathname: string): Route {
  const [, name, id, ...parts] = pathname.split('/');
  const view = PAGE_VIEWS.find((item) => item === name);
  if (!view) return invalid();
  return id ? (details[view]?.(id, ...parts) ?? invalid()) : { view };
}
