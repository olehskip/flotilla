import { useConfirmAction } from '#board-ui';
import { App, Empty, Flex, Input, Modal, Tag, Typography, type InputRef } from 'antd';
import React, { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { useOptionalNotify } from '../entities/notify/NotifyProvider';
import { useBoard } from '../entities/sessions/board';
import { StateTag, StatusTag } from '../entities/sessions/cells';
import { useOptionalOpenNewSessions } from '../entities/sessions/newSessions';
import { can, canShowAgents } from '../entities/sessions/capabilities';
import { safeClear } from '../entities/sessions/operations';
import { useSessionMenu } from '../entities/sessions/sessionMenu';
import { copyText } from '../ui/copyText';
import { NAV_ITEMS, PAGE_VIEWS, navItemPath, viewLabel } from './navGroups';
import { usePeek } from './Peek';
import { setThemeMode, useDarkTheme } from './theme';
import { useStableCallback } from '../ui/useStableCallback';
import { useNarrow } from '../ui/useNarrow';
import { useTouchTyping } from '../ui/useTouchTyping';
import { keepEqual } from '../api/keepEqual';
import * as quick from './quickSwitch';
import { navigate, openOnClick, resolvedSessionPath, workspacePath } from './router';
import { openUrl, useTabs } from './tabs';
import * as ui from './uiState';

const { Text } = Typography;
const SEARCH_LABEL = 'Search session names and summaries';
const pages = [...new Set([...NAV_ITEMS, ...PAGE_VIEWS])].filter((view) => view !== 'grid');
const EMPTY_RECENT: string[] = [];
const subscribeRecent = (listener: () => void) =>
  ui.subscribeUiStateKey('recent_sessions', listener);
const getRecent = () => ui.getSharedValue('recent_sessions') ?? EMPTY_RECENT;

const CLOSED = { open: false, newTab: false, opening: 0 };
type OpenOptions = { newTab?: boolean };
const QuickSwitcherContext = React.createContext<((options?: OpenOptions) => void) | null>(null);
const QuickSwitcherOpenContext = React.createContext(false);

export type ActiveSessionHandlers = {
  toggleRightPanel?: () => void;
  openSettings?: () => void;
  searchChat?: () => void;
};

const activeSessionHandlers = new Map<string, ActiveSessionHandlers>();

/** Register handlers for the visible session and remove only this registration on cleanup. */
export function registerActiveSessionHandlers(
  name: string,
  handlers: ActiveSessionHandlers,
): () => void {
  activeSessionHandlers.set(name, handlers);
  return () => {
    if (activeSessionHandlers.get(name) === handlers) activeSessionHandlers.delete(name);
  };
}

export function getActiveSessionHandlers(name: string): ActiveSessionHandlers | undefined {
  return activeSessionHandlers.get(name);
}

function highlight(text: string, ranges: quick.Range[] = []) {
  const parts: React.ReactNode[] = [];
  let at = 0;
  for (const [start, end] of ranges) {
    if (start > at) parts.push(text.slice(at, start));
    parts.push(React.createElement(Text, { key: start, mark: true }, text.slice(start, end)));
    at = end;
  }
  parts.push(text.slice(at));
  return <>{parts}</>;
}

function workspaceResults(workspaces: { id: string; name: string }[], query: string) {
  const words = quick.queryWords(query);
  return workspaces
    .flatMap(({ id, name }) => {
      const lower = name.toLowerCase();
      const hits = words.map((word) => {
        const start = lower.indexOf(word);
        return [start, start + word.length] as quick.Range;
      });
      if (hits.some(([start]) => start < 0)) return [];
      const ranges: quick.Range[] = [];
      for (const hit of hits.sort((a, b) => a[0] - b[0])) {
        const last = ranges.at(-1);
        if (last && hit[0] <= last[1]) last[1] = Math.max(last[1], hit[1]);
        else ranges.push(hit);
      }
      return [{ id, name, ranges }];
    })
    .sort((a, b) => a.name.localeCompare(b.name));
}

function command(id: string, label: string, keywords: string, run?: () => void, shortcut?: string) {
  return { id, label, keywords: keywords.split(' '), run, shortcut, disabled: !run };
}

function SwitcherBody({
  withWorkspaces,
  input,
  close,
}: {
  withWorkspaces: boolean;
  input: React.RefObject<InputRef | null>;
  close: (run?: () => void) => void;
}) {
  const current = useCurrentSession();
  const notifications = useOptionalNotify();
  const openNewSessions = useOptionalOpenNewSessions();
  const { board, workspaces, refresh } = useBoard();
  const confirm = useConfirmAction();
  const menu = useSessionMenu(current);
  const dark = useDarkTheme();
  const narrow = useNarrow();
  const touch = useTouchTyping();
  const peek = usePeek();
  const { message } = App.useApp();
  const recent = React.useSyncExternalStore(subscribeRecent, getRecent);
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const commandQuery = !withWorkspaces && quick.isCommandQuery(query);
  const activeRow = useRef<HTMLDivElement>(null);
  const listId = React.useId();
  const sessions = board.data?.sessions;
  const previous = useRef<quick.SwitchSession[]>([]);
  const searchable = useMemo(
    () =>
      keepEqual(
        previous.current,
        Object.entries(sessions ?? {}).map(([name, { title, summary, parent }]) => ({
          name,
          title,
          summary,
          parent,
        })),
      ),
    [sessions],
  );
  React.useLayoutEffect(() => {
    previous.current = searchable;
  }, [searchable]);
  const results = useMemo(
    () => (commandQuery ? [] : quick.switchResults(searchable, query, recent, current)),
    [searchable, query, recent, current, commandQuery],
  );
  const workspaceNames = useMemo(
    () => new Map((workspaces.data ?? []).map(({ id, name }) => [id, name])),
    [workspaces.data],
  );
  const workspaceRows = useMemo(
    () => (commandQuery ? [] : workspaceResults(workspaces.data ?? [], query)),
    [commandQuery, workspaces.data, query],
  );
  const { toggleRightPanel, openSettings, searchChat } =
    (current === null ? undefined : getActiveSessionHandlers(current)) ?? {};
  const session = current === null ? undefined : sessions?.[current];
  const alerts = notifications?.alerts;
  const waiting = useMemo(
    () =>
      alerts?.filter(
        (alert) =>
          alert.kind === 'question' &&
          !alert.resolved &&
          alert.session &&
          sessions?.[alert.session],
      ) ?? [],
    [alerts, sessions],
  );
  const currentQuestion = waiting.findIndex((alert) => alert.session === current);
  const question =
    waiting.find((alert, index) => index > currentQuestion && alert.session !== current) ??
    waiting[0];
  const questionSession = question?.session;
  const jump = questionSession
    ? () => {
        const tab = question.data.question_id ? 'questions' : 'chat';
        navigate(resolvedSessionPath(questionSession, sessions, tab));
      }
    : undefined;
  const sessionId = session?.session_id;
  const snapshot = menu('safe-clear');
  const copyId = sessionId
    ? async () => {
        if (await copyText(sessionId)) void message.success('Session ID copied');
        else void message.error('Could not copy session ID');
      }
    : undefined;
  const sessionActions =
    current && session
      ? [
          command(
            'toggle-right-panel',
            'Toggle right panel',
            'layout doing git notes',
            toggleRightPanel,
          ),
          command(
            'session-settings',
            'Open session settings',
            'preferences autopilot guardrails',
            openSettings,
          ),
          command('reload-session', 'Reload current session', 'restart', menu('reload')),
          command('interrupt', 'Interrupt', 'cancel turn', menu('interrupt')),
          command('stop', 'Stop', 'end runner', menu('stop')),
          command('resume', session.hibernated ? 'Wake' : 'Resume', 'start resume', menu('resume')),
          command(
            'compact',
            'Safe compact',
            'snapshot handoff',
            can(session, 'compact_clear') ? snapshot : undefined,
          ),
          command(
            'clear',
            'Safe clear',
            'snapshot',
            snapshot
              ? () => void safeClear(confirm, { ...session, name: current }, refresh, false)
              : undefined,
          ),
          command('switch', 'Switch driver / model', 'agent handoff', menu('switch-agent')),
          command('copy', 'Copy session ID', 'conversation clipboard', copyId),
          command('specs', 'Open Specs', 'artifacts review', () =>
            navigate(resolvedSessionPath(current, sessions, 'specs')),
          ),
          command('diffs', 'Open Diffs', 'git', () =>
            navigate(resolvedSessionPath(current, sessions, 'git')),
          ),
          command(
            'agents',
            'Open Agents',
            'delegates subagents',
            canShowAgents(session)
              ? () => navigate(resolvedSessionPath(current, sessions, 'agents'))
              : undefined,
          ),
          command('questions', 'Open Questions', 'answers', () =>
            navigate(resolvedSessionPath(current, sessions, 'questions')),
          ),
          command('search-chat', 'Search chat', 'find', searchChat, 'Ctrl/Cmd+F'),
        ]
      : [];
  const boardActions = [
    command('next-question', 'Jump to next waiting question', 'permission answer', jump),
    command('new-session', 'New session', 'create start', openNewSessions ?? undefined),
    command('theme', 'Toggle light/dark theme', 'appearance', () =>
      setThemeMode(dark ? 'light' : 'dark'),
    ),
    command('refresh', 'Refresh board', 'update', refresh),
  ];
  const actions = [
    ...boardActions.map((action) => ({ ...action, category: 'Board' })),
    ...sessionActions.map((action) => ({ ...action, category: 'Session' })),
    ...pages.map((view) => ({
      id: `page:${view}`,
      label: `Open ${viewLabel(view)}`,
      keywords: [view],
      url: navItemPath(view),
      category: 'Page',
    })),
    ...searchable.map(({ name }) => ({
      ...command(`peek:${name}`, `Peek session: ${name}`, 'preview', () => peek({ name })),
      category: 'Peek',
    })),
  ];
  const byId = new Map(actions.map((action) => [action.id, action]));
  const visit = useCallback(
    (url: string, background: boolean) => {
      close(() => {
        if (withWorkspaces && !background) openUrl(url, { fresh: true });
        else navigate(url, { background });
      });
    },
    [close, withWorkspaces],
  );
  const actionRows = !withWorkspaces && query.trim() ? quick.matchActions(actions, query) : [];
  const sessionChoices = useMemo(
    () =>
      results.map(({ name, nameRanges, title, titleRanges, line, lineRanges, parent }) => {
        const item = sessions![name];
        const names = item.workspaces.flatMap((id) => workspaceNames.get(id) ?? []);
        const highlightedName = highlight(name, nameRanges);
        return {
          key: name,
          title: title ? highlight(title, titleRanges) : highlightedName,
          details: (
            <>
              <Tag>Session</Tag>
              {title && (
                <Text type="secondary" className="pk-mono">
                  {highlightedName}
                </Text>
              )}
              {parent && <Text type="secondary">in {parent}</Text>}
              <StatusTag {...item} backgroundTasks={item.background_tasks} />
              {!item.running && <StateTag session={item} />}
              {names.length > 0 && <Text type="secondary">{names.join(', ')}</Text>}
            </>
          ),
          summary: line && highlight(line, lineRanges),
          select: (background: boolean) => visit(resolvedSessionPath(name, sessions), background),
        };
      }),
    [results, sessions, workspaceNames, visit],
  );
  const workspaceChoices = useMemo(
    () =>
      workspaceRows.map(({ id, name, ranges }) => ({
        summary: null,
        key: `workspace:${id}`,
        title: highlight(name, ranges),
        details: <Tag>Workspace</Tag>,
        select: (background: boolean) => visit(workspacePath(id), background),
      })),
    [workspaceRows, visit],
  );
  const choices = [
    ...sessionChoices,
    ...workspaceChoices,
    ...actionRows.map(({ id, label, labelRanges, shortcut }) => {
      const item = byId.get(id)!;
      return {
        summary: null,
        key: `action:${id}`,
        title: highlight(label, labelRanges),
        details: (
          <>
            <Tag>{item.category}</Tag>
            {shortcut && <Text type="secondary">{shortcut}</Text>}
          </>
        ),
        action: !('url' in item),
        select: (background: boolean) => {
          if ('url' in item) visit(item.url, background);
          else close(item.run);
        },
      };
    }),
  ];
  // A poll may shorten the list under the active row.
  const activeIndex = Math.min(active, choices.length - 1);
  const selectedChoice = choices[activeIndex];

  useEffect(() => input.current?.focus(), [input]);
  useEffect(() => {
    activeRow.current?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex]);

  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!choices.length) return;
      const step = event.key === 'ArrowDown' ? 1 : -1;
      setActive((activeIndex + step + choices.length) % choices.length);
    } else if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
      event.preventDefault();
      selectedChoice?.select(event.ctrlKey || event.metaKey);
    }
  };

  const empty = choices.length
    ? null
    : commandQuery
      ? 'No matching actions.'
      : !sessions
        ? 'Loading sessions…'
        : !Object.keys(sessions).length
          ? 'No sessions on the board.'
          : `No results for “${query.trim()}”.`;

  return (
    <Flex vertical gap={8}>
      <Input
        ref={input}
        autoFocus
        allowClear
        placeholder={
          withWorkspaces
            ? 'Session name, summary or workspace'
            : 'Search sessions, workspaces or pages, > for actions'
        }
        aria-label={SEARCH_LABEL}
        role="combobox"
        aria-expanded
        aria-controls={listId}
        aria-activedescendant={choices.length ? `${listId}-${activeIndex}` : undefined}
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
          setActive(0);
        }}
        onKeyDown={onKeyDown}
      />
      {!narrow && !touch && (
        <Text type="secondary">
          ↑ ↓ Select · Enter Open · Esc Close
          {selectedChoice &&
            !('action' in selectedChoice && selectedChoice.action) &&
            ' · Ctrl/Cmd+Enter Background tab'}
        </Text>
      )}
      {empty ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={empty} />
      ) : (
        <div
          id={listId}
          role="listbox"
          aria-label={withWorkspaces ? 'Sessions and workspaces' : 'Sessions and actions'}
          className="flotilla-switcher-list"
        >
          {choices.map((choice, index) => {
            const { select } = choice;
            const selected = index === activeIndex;
            return (
              <div
                key={choice.key}
                id={`${listId}-${index}`}
                ref={selected ? activeRow : undefined}
                role="option"
                aria-selected={selected}
                className={`flotilla-switcher-row${selected ? ' flotilla-switcher-active' : ''}`}
                onMouseMove={() => !selected && setActive(index)}
                {...('action' in choice && choice.action
                  ? { onClick: () => select(false) }
                  : openOnClick(select))}
              >
                <Flex align="center" gap={8} wrap>
                  <strong className="pk-truncate">{choice.title}</strong>
                  {choice.details}
                </Flex>
                {choice.summary && (
                  <div className="pk-truncate pk-text-secondary">{choice.summary}</div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </Flex>
  );
}

function useCurrentSession() {
  const { tabs, active } = useTabs();
  const url = useMemo(() => tabs.find((tab) => tab.id === active)?.url, [tabs, active]);
  const sessions = useBoard().board.data?.sessions;
  return useMemo(
    () => (url === undefined ? null : quick.activeSessionOfUrl(url, sessions ?? {})),
    [url, sessions],
  );
}

// Recent history follows navigation even when the palette is unmounted.
function RecentSessionTracker() {
  const hydrated = ui.useUiStateHydrated();
  const current = useCurrentSession();
  useEffect(() => {
    if (!hydrated || current === null) return;
    const prev = getRecent();
    const next = quick.recordRecent(prev, current);
    if (next.length !== prev.length || next.some((item, index) => item !== prev[index])) {
      ui.updateSharedValue('recent_sessions', (base) =>
        quick.recordRecent(base ?? EMPTY_RECENT, current),
      );
    }
  }, [current, hydrated]);

  return null;
}

function SwitcherDialog({
  open,
  newTab,
  opening,
  close,
  pendingAction,
  hidden,
}: typeof CLOSED & {
  close: (run?: () => void) => void;
  pendingAction: React.RefObject<(() => void) | null>;
  hidden: () => void;
}) {
  const input = useRef<InputRef>(null);
  const narrow = useNarrow();
  return (
    <Modal
      title={newTab ? 'Open in a new tab' : 'Command palette'}
      open={open}
      onCancel={() => close()}
      // Another dialog or popup open behind may take focus on open; the search box takes it back.
      afterOpenChange={(opened) => {
        if (opened) input.current?.focus();
        else {
          hidden();
          const run = pendingAction.current;
          pendingAction.current = null;
          run?.();
        }
      }}
      footer={null}
      destroyOnHidden
      width={narrow ? 'calc(100vw - 24px)' : 640}
      style={narrow ? { top: 12, maxWidth: 'none', margin: '0 12px' } : { top: 80 }}
    >
      {open && <SwitcherBody input={input} key={opening} withWorkspaces={newTab} close={close} />}
    </Modal>
  );
}

export function QuickSwitcherProvider({ children }: { children: React.ReactNode }) {
  const [mounted, setMounted] = useState(false);
  const [{ open, newTab, opening }, setDialog] = useState(CLOSED);
  const pendingAction = useRef<(() => void) | null>(null);
  const close = useCallback((run?: () => void) => {
    pendingAction.current = run ?? null;
    setDialog((previous) => ({ ...previous, open: false }));
  }, []);
  const show = useCallback((options?: OpenOptions) => {
    pendingAction.current = null;
    setMounted(true);
    setDialog(({ opening }) => ({ open: true, newTab: !!options?.newTab, opening: opening + 1 }));
  }, []);
  const onKey = useStableCallback((event: KeyboardEvent) => {
    const escape = open && event.key === 'Escape' && !event.isComposing;
    if (!escape && !quick.isSwitcherKey(event)) return;
    event.preventDefault();
    event.stopPropagation();
    if (open) close();
    else show();
  });
  useEffect(() => {
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [onKey]);

  return (
    <QuickSwitcherContext.Provider value={show}>
      <RecentSessionTracker />
      {mounted && (
        <SwitcherDialog
          {...{ open, newTab, opening, close, pendingAction }}
          hidden={() => setMounted(false)}
        />
      )}
      <QuickSwitcherOpenContext.Provider value={open}>{children}</QuickSwitcherOpenContext.Provider>
    </QuickSwitcherContext.Provider>
  );
}

export function useOpenQuickSwitcher(): (options?: OpenOptions) => void {
  const value = useContext(QuickSwitcherContext);
  if (!value) throw new Error('useOpenQuickSwitcher needs a QuickSwitcherProvider above it');
  return value;
}

/** Let an editor yield to any opening of the quick switcher. */
export function useQuickSwitcherOpen(): boolean {
  return useContext(QuickSwitcherOpenContext);
}
