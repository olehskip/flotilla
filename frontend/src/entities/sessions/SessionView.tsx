import * as BoardUI from '#board-ui';
import { Spin, Button, Flex, Empty } from 'antd';
import * as React from 'react';
import { Suspense, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { childSessionPath, navigate, sessionPath, type SessionTab } from '../../app/router';
import { type CollapseControl } from '../../ui/CollapseArrow';
import { ErrorBoundary } from '../../ui/ErrorBoundary';
import { MarkdownFileLinkContext } from '../../ui/markdownFileLink';
import { useNarrow } from '../../ui/useNarrow';
import { useStableCallback } from '../../ui/useStableCallback';
import { BOARD_POLL_MS, useBoard } from './board';
import { ChatTab } from './ChatTab';
import { ChatSyncTime } from './chat/PhoneChatStatus';
import * as prefs from './doingPrefs';
import * as api from './model';
import { chatFileLink } from './reviewArtifactPath';
import { SessionLink } from './SessionLink';
import type { sessionBackTarget } from './SessionPage';
import { useSessionChat, type SessionChat } from './useSessionChat';
import { PhoneCollapse, useTypingCollapse } from './view/PhoneCollapse';
import { useSessionBanners } from './view/SessionBanners';
import { useSessionHeader } from './view/SessionHeader';
import { useSessionLayout } from './view/SessionLayout';
import { GitTab, lazyTab, useSessionPanels } from './view/SessionPanels';
import { statusTag, isolatedTag, SwitcherAttentionDot } from './view/SessionSwitcher';
import { DriverIcon } from './driver';
import { NewChildAgentDialog } from './NewChildAgentDialog';
import * as Icons from '@ant-design/icons';
import { useSessionTabs } from './view/SessionTabBar';

const AgentsTab = React.lazy(() =>
  import('./AgentsTab').then(({ AgentsTab }) => ({ default: AgentsTab })),
);
const MessagesTab = lazyTab('MessagesTab', () => import('../messages/MessagesTab'));
const MemoryTab = lazyTab('MemoryTab', () => import('./MemoryTab'));
const OverviewTab = lazyTab('OverviewTab', () => import('./OverviewTab'));
const UsageTab = lazyTab('UsageTab', () => import('./UsageTab'));
const ReviewArtifactsTab = lazyTab('ReviewArtifactsTab', () => import('./ReviewArtifactsTab'));
const QuestionsTab = lazyTab('QuestionsTab', () => import('./QuestionsTab'));
/** Which strips of a compact pane's Chat tab are open (spec W7). */
export type Strips = { doing: boolean; notes: boolean };

// Isolate chat and queue polling from the rest of the session's render.
function ChatHost(
  props: Parameters<typeof useSessionChat>[1] & {
    name: string;
    children: (chat: SessionChat) => ReactNode;
  },
) {
  const state = useSessionChat(props.name, props);
  return (
    <ChatSyncTime.Provider value={state.chat.updatedAt}>
      <ChatContent state={state} narrow={useNarrow()}>
        {props.children}
      </ChatContent>
    </ChatSyncTime.Provider>
  );
}
// Phone status reads the sync time directly so unchanged polls skip the transcript. Queue loading and
// polling flags are internal to the readers and never appear in the session.
const ChatContent = React.memo(
  function ChatContent({
    state,
    children,
  }: {
    state: SessionChat;
    narrow: boolean;
    children: (chat: SessionChat) => ReactNode;
  }) {
    return children(state);
  },
  (prev, next) => {
    const { state: a } = prev;
    const { state: b } = next;
    return (
      prev.children === next.children &&
      prev.narrow === next.narrow &&
      a.away === b.away &&
      a.awayChat === b.awayChat &&
      a.queue.data === b.queue.data &&
      a.chat.data === b.chat.data &&
      a.chat.error === b.chat.error &&
      (a.chat === b.chat || (next.narrow && !!b.chat.data && !b.chat.error))
    );
  },
);
type SessionRoute = Parameters<typeof sessionBackTarget>[2];
export function SessionView(
  props: SessionRoute & {
    onTab: (tab: SessionTab) => void;
    onAgent?: (id: string | null) => void;
    onChild?: (
      parent: string,
      child: string | null,
      tab?: SessionTab,
      subagent?: string | null,
    ) => void;
    active: boolean;
    chatPollMs: number;
    /** The compact layout of a grid pane, with its strips' state. */
    compact?: { strips: Strips; onStrips: (strips: Strips) => void };
    /** Collapse control for grid panes, folding the pane to its header line. */
    collapse?: CollapseControl;
    inPane?: boolean;
    /** Shown first in the full header, and by a missing session (the page's back link). */
    headerStart?: ReactNode;
    /** Shown last among the header's actions (a pane's Maximise). */
    headerTools?: ReactNode;
    /** Open the board menu from a full session page. */
    openSections?: () => void;
  },
) {
  const { name, tab, onTab, agent = null, onAgent, child = null, onChild, inPane = false } = props;
  const { childTab = 'chat', childAgent = null, collapse, headerStart, openSections } = props;
  const { board, polling, refresh } = useBoard();
  const [ownChild, setOwnChild] = useState<string | null>(null);
  const narrow = useNarrow();
  const phonePage = narrow && !!openSections;
  const collapseLevel = prefs.useShownPhoneCollapseLevel();
  const level = phonePage ? collapseLevel : 0;

  const sessionsMap = board.data?.sessions;
  const routeSession = sessionsMap?.[name];
  const groupParent = routeSession?.parent ?? name;
  const activeName = (inPane ? ownChild : child) ?? name;
  const activeSession = sessionsMap?.[activeName];
  const childRoute = !inPane && child !== null;
  const allRows = useMemo(() => (board.data ? api.boardRows(board.data) : []), [board.data]);
  function goToChild(target: string | null, next: SessionTab = 'chat', id: string | null = null) {
    if (onChild) return onChild(groupParent, target, next, id);
    navigate(
      target
        ? childSessionPath(groupParent, target, next, id ?? undefined)
        : sessionPath(groupParent),
    );
  }
  const openChild = useStableCallback((target: string | null) => {
    if (!inPane) return goToChild(target);
    setOwnChild(target);
    if (target !== null && tab === 'agents') onTab('chat');
  });
  const handleTab = useStableCallback((next: SessionTab) =>
    childRoute ? goToChild(activeName, next) : onTab(next),
  );
  const handleAgent = useStableCallback((id: string | null) =>
    childRoute ? goToChild(activeName, 'agents', id) : onAgent?.(id),
  );
  const handleRenamed = useStableCallback((newName: string) => {
    if (inPane && ownChild === activeName) setOwnChild(newName);
  });

  const parentRow = allRows.find((row) => row.name === groupParent);
  const [newAgentOpen, setNewAgentOpen] = useState(false);
  // boardRows already sorts names, so equal start times keep that order.
  const childRows = allRows
    .filter((row) => row.parent === groupParent)
    .sort((a, b) => a.started.localeCompare(b.started));
  const showSwitcher = !collapse?.collapsed && (childRows.length > 0 || !!routeSession?.parent);

  function switchButton(child?: api.SessionRow) {
    const current = child ?? parentRow;
    const label = child ? child.title || child.name : `Main (${groupParent})`;
    const selected = (child?.name ?? groupParent) === activeName;
    return (
      <Button
        key={child?.id ?? child?.name}
        size="small"
        type={selected ? 'primary' : 'default'}
        aria-current={selected ? 'page' : undefined}
        title={child?.title ? `${child.title} (${child.name})` : child?.name}
        onClick={() => openChild(child?.name ?? null)}
      >
        <Flex gap={6} align="center">
          {current && <DriverIcon driver={current.driver} />}
          <span>{label}</span>
          {current && statusTag(current)}
          {child?.isolated && isolatedTag}
          {current && <SwitcherAttentionDot attention={current.attention} />}
        </Flex>
      </Button>
    );
  }
  const createAgent = () => setNewAgentOpen(true);
  const switcherNode = showSwitcher ? (
    <PhoneCollapse collapsed={level === 2}>
      <div className="flotilla-scroll-x">
        <Flex gap={6} align="center" role="navigation" aria-label="Session agents">
          {switchButton()}
          {childRows.map(switchButton)}
          {parentRow && (
            <Button size="small" icon={<Icons.PlusOutlined />} onClick={createAgent}>
              New agent
            </Button>
          )}
        </Flex>
      </div>
    </PhoneCollapse>
  ) : null;
  const agentDialog = parentRow && (
    <NewChildAgentDialog
      session={parentRow}
      open={newAgentOpen}
      onClose={() => setNewAgentOpen(false)}
      refresh={refresh}
      onCreatedChild={openChild}
    />
  );

  if (!activeSession) {
    const status = { resource: board, intervalMs: BOARD_POLL_MS, onRetry: polling.refresh };
    return board.data ? (
      <div className="flotilla-session">
        {switcherNode}
        <Empty description={`no session ${activeName}`}>{headerStart}</Empty>
        {agentDialog}
      </div>
    ) : (
      <>
        {headerStart}
        <BoardUI.ResourceStatus {...status} what={`session ${activeName}`} />
        <Spin />
      </>
    );
  }
  const specsPath = childRoute
    ? childSessionPath(groupParent, activeName, 'specs')
    : sessionPath(activeName, 'specs');
  const view = { allRows, inPane, narrow, phonePage, level, specsPath };
  return (
    <>
      <SessionBody
        {...props}
        key={activeSession.id ?? activeName}
        name={activeName}
        session={activeSession}
        tab={childRoute ? childTab : tab}
        {...view}
        switcherBar={switcherNode}
        onCreatedChild={openChild}
        onRenamed={handleRenamed}
        onTab={handleTab}
        agent={inPane ? undefined : childRoute ? childAgent : agent}
        onAgent={!inPane ? handleAgent : undefined}
      />
      {agentDialog}
    </>
  );
}

/** Inner stateful view for one active agent (parent or child), keyed by `id ?? name`. */
function SessionBody(props: Parameters<typeof useSessionLayout>[0]) {
  const layout = useSessionLayout(props);
  const { name, session, specsPath, active, chatPollMs, compact, inPane } = layout;
  const { switcherBar, onCreatedChild, phonePage, collapsed, shown, row } = layout;
  const { board, refresh } = useBoard();
  const panels = useSessionPanels(layout);
  const { agent, openAgent: onAgent, notes, openDoing } = panels;
  const { menuSections, tabBar } = useSessionTabs(layout);
  const { header, sessionElement, finder, searchSheet, detailsDialog, inlineDetails } =
    useSessionHeader(layout, panels, menuSections);
  const banners = useSessionBanners(row, active);

  const usage = BoardUI.useResource<api.SessionUsage>();
  /** The view's parts that read the chat poll, which re-renders only them (`ChatHost`). */
  const poll = {
    name,
    enabled: !collapsed && shown === 'chat' && active,
    intervalMs: chatPollMs,
    driver: session.driver,
    conversation: session.session_id,
  };
  const typing = useTypingCollapse(phonePage && active);
  const usageScope = `${name}:${session.driver ?? ''}`;
  const loadedUsageScope = useRef<string | null>(null);
  const { load: loadUsageResource } = usage;
  const loadUsage = React.useCallback(() => {
    loadedUsageScope.current = usageScope;
    return loadUsageResource((signal) => api.fetchSessionUsage(name, signal));
  }, [usageScope, loadUsageResource, name]);
  useEffect(() => {
    if (shown === 'usage' && loadedUsageScope.current !== usageScope) void loadUsage();
  }, [shown, usageScope, loadUsage]);
  // Preserve the chat list's memoization across board polls.
  const key = layout.sessionNames.join('\n');
  const sessions = useMemo(() => new Set(key.split('\n')), [key]);
  const artifactRoots = board.data?.artifact_roots;
  const fileLink = React.useCallback(
    (href: string) =>
      chatFileLink(name, specsPath, href, { roots: artifactRoots, directory: session.dir }),
    [artifactRoots, session.dir, specsPath, name],
  );
  const commonChat = { session: row, sessions, active };
  const agentProps = { ...commonChat, agent, onAgent, onCreatedChild, chatPollMs };
  const chatProps = {
    ...commonChat,
    refreshBoard: refresh,
    ...finder,
    onWorking: compact ? openDoing : undefined,
    live: api.can(session, 'streaming') && session.running && active,
  };
  const tabProps = { name, active };
  const agents = shown === 'agents';
  const withFileLinks = (content: ReactNode) => (
    <MarkdownFileLinkContext.Provider value={fileLink}>{content}</MarkdownFileLinkContext.Provider>
  );
  const tabs = {
    agents: () => withFileLinks(<AgentsTab {...agentProps} />),
    notes: () => notes,
    memory: () => <MemoryTab name={name} />,
    specs: () => <ReviewArtifactsTab session={row} active={active} />,
    questions: () => <QuestionsTab key={name} {...tabProps} />,
    git: () => <GitTab key={name} {...tabProps} />,
    overview: () => <OverviewTab session={row} refresh={refresh} />,
    usage: () => <UsageTab {...tabProps} usage={usage} onReload={loadUsage} />,
    messages: () => (
      <MessagesTab
        session={name}
        title={`Messages of ${name}`}
        enabled={active}
        inUrl={!inPane}
        renderEnd={(end) => <SessionLink end={end} sessions={sessions} />}
      />
    ),
  };
  const tabContent = shown !== 'chat' && (
    <PaneContent key={agents ? 'agents' : 'tabs'} {...{ inPane, agents, agent }}>
      <ErrorBoundary what={agents ? 'Agents' : 'This tab'} resetKey={agents ? undefined : shown}>
        <Suspense fallback={<Spin />}>{tabs[shown]()}</Suspense>
      </ErrorBoundary>
    </PaneContent>
  );
  return (
    <ChatHost {...poll}>
      {(chatState) =>
        collapsed ? (
          <div className="flotilla-session">
            {header(false)}
            {panels.notesDrawer}
          </div>
        ) : (
          <div ref={sessionElement} className="flotilla-session" {...typing}>
            {switcherBar}
            {header(chatState.away !== null)}
            {inlineDetails}
            {banners}
            {tabBar(chatState.chat)}
            {shown === 'chat' && (
              <div className="flotilla-session-chat">
                <div className="flotilla-session-chat-main">
                  {panels.strips}
                  {panels.doingBar}
                  <ErrorBoundary what="The chat">
                    {withFileLinks(<ChatTab {...chatProps} state={chatState} />)}
                  </ErrorBoundary>
                </div>
                {panels.sidePanel}
              </div>
            )}
            {tabContent}
            {panels.doingDrawer}
            {panels.notesDrawer}
            {searchSheet(chatState.goTo)}
            {detailsDialog}
          </div>
        )
      }
    </ChatHost>
  );
}

// Keep the Agents list's poll alive while opening an agent.
type PaneProps = { inPane: boolean; agent: string | null; agents: boolean; children: ReactNode };
function PaneContent({ inPane, agent, agents, children }: PaneProps) {
  const [box, setBox] = useState<HTMLDivElement | null>(null);
  if (!inPane && !agents) return children;
  const inChat = agents && agent !== null;
  const scroll = inPane && !inChat;
  const className = inChat
    ? 'flotilla-session-chat-main'
    : scroll
      ? 'flotilla-session-scroll'
      : undefined;
  return (
    <div ref={setBox} className={className}>
      <BoardUI.TableScrollProvider container={scroll ? box : undefined}>
        {children}
      </BoardUI.TableScrollProvider>
    </div>
  );
}
