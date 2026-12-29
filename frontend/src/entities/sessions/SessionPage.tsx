import {
  Link,
  childSessionPath,
  navigate,
  sessionPath,
  sessionsListPath,
  type SessionTab,
} from '../../app/router';
import { usePageActive, useTab } from '../../app/tabs';
import type { Workspace } from '../workspaces/model';
import { useNarrow } from '../../ui/useNarrow';
import { useBoard } from './board';
import { CHAT_POLL_MS } from './ChatTab';
import { SessionView } from './SessionView';

const PAGE_LABELS: Record<string, string> = {
  sessions: 'Sessions',
  'needs-me': 'Needs me',
  workspaces: 'Workspaces',
  messages: 'Messages',
  graph: 'Graph',
  cards: 'Cards',
  stats: 'Stats',
  harness: 'Harness',
  'usage-left': 'Usage',
  settings: 'Settings',
};

/**
 * Where the back link leads: the page the session was opened from, with its query, named after
 * it (a workspace by its name, another session by its name); else the sessions list with its
 * remembered query.
 */
export function backTarget(
  workspaces: Workspace[],
  from: string | null,
): { to: string; label: string } {
  if (from === null) return { to: sessionsListPath(), label: 'Sessions' };
  const [page, id] = from.split('?')[0].split('/').slice(1).map(decodeURIComponent);
  if (page === 'workspaces' && id) {
    const workspace = workspaces.find((item) => item.id === id);
    return { to: from, label: workspace?.name ?? 'Workspace' };
  }
  if (page === 'sessions' && id) return { to: from, label: id };
  return { to: from, label: PAGE_LABELS[page] ?? 'Back' };
}

type SessionRoute = {
  name: string;
  tab: SessionTab;
  /** The subagent whose chat the Agents tab shows (round 4 D7). */
  agent?: string | null;
  /** Child agent session opened inside this parent session's tab. */
  child?: string | null;
  childTab?: SessionTab;
  childAgent?: string | null;
};

/** Step up the session's current view before returning to its origin page. */
export function sessionBackTarget(
  workspaces: Workspace[],
  from: string | null,
  { name, tab, agent, child, childTab = 'chat', childAgent }: SessionRoute,
): { to: string; label: string } {
  if (child) {
    if (childTab === 'agents' && childAgent)
      return { to: childSessionPath(name, child, 'agents'), label: 'Agents' };
    if (childTab !== 'chat') return { to: childSessionPath(name, child), label: 'Chat' };
    return { to: sessionPath(name), label: name };
  }
  if (tab === 'agents' && agent) return { to: sessionPath(name, 'agents'), label: 'Agents' };
  if (tab !== 'chat') return { to: sessionPath(name), label: 'Chat' };
  const sessionOrigin = from !== null && /^\/sessions\/[^/?#]/.test(from);
  return backTarget(workspaces, sessionOrigin ? null : from);
}

/** A session's full-size view with a back link for its current section. */
export function SessionPage({
  name,
  tab,
  agent,
  child = null,
  childTab = 'chat',
  childAgent = null,
  openSections,
}: SessionRoute & {
  agent: string | null;
  openSections: () => void;
}) {
  const { board, workspaces } = useBoard();
  const pageActive = usePageActive();
  const narrow = useNarrow();
  // Child Chat and native subagent chat share the shortened Agents URL.
  const childChat =
    child === null &&
    tab === 'agents' &&
    agent !== null &&
    board.data?.sessions[agent]?.parent === name;
  const route: SessionRoute = childChat
    ? { name, tab, agent: null, child: agent, childTab: 'chat', childAgent: null }
    : { name, tab, agent, child, childTab, childAgent };
  const back = sessionBackTarget(workspaces.data ?? [], useTab().from, route);
  const backLabel = `Back to ${back.label}`;
  return (
    <SessionView
      key={name}
      openSections={openSections}
      {...route}
      onTab={(key) => navigate(sessionPath(name, key))}
      onAgent={(id) => navigate(sessionPath(name, 'agents', id ?? undefined))}
      onChild={(parentName, childName, nextTab = 'chat', nextSubagent) =>
        navigate(
          childName
            ? childSessionPath(parentName, childName, nextTab, nextSubagent ?? undefined)
            : sessionPath(parentName, nextTab, nextSubagent ?? undefined),
        )
      }
      active={pageActive}
      chatPollMs={CHAT_POLL_MS}
      headerStart={
        <Link to={back.to} className="flotilla-back" aria-label={backLabel} title={backLabel}>
          {narrow ? '←' : `← ${back.label}`}
        </Link>
      }
    />
  );
}
