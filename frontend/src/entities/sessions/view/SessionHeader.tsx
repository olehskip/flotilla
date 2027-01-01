import * as BoardUI from '#board-ui';
import * as Icons from '@ant-design/icons';
import { Button, Flex, Tag } from 'antd';
import * as React from 'react';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { isChatFindKey } from '../../../app/quickSwitch';
import { registerActiveSessionHandlers } from '../../../app/QuickSwitcher';
import { Link } from '../../../app/router';
import { VSCodeLink } from '../../../app/VSCodeLink';
import { CollapseArrow } from '../../../ui/CollapseArrow';
import { DragSheet } from '../../../ui/DragSheet';
import { LiveDot } from '../../../ui/LiveDot';
import { useStableCallback } from '../../../ui/useStableCallback';
import { PhoneQuestions } from '../../notify/PhoneQuestions';
import { BOARD_POLL_MS, useBoard } from '../board';
import { sessionCells, sessionRowPath } from '../sessionCells';
import { ChatFinder } from '../ChatTab';
import * as prefs from '../doingPrefs';
import { can } from '../model';
import { SessionActions, type SessionMenuSection } from '../SessionActions';
import { StartedByLink } from '../SessionLink';
import { summaryLine } from '../summary';
import { useHeaderSwipe } from '../useHeaderSwipe';
import { type SessionChat } from '../useSessionChat';
import { SessionContextLinks } from './SessionContextLinks';
import { useSessionDetails } from './SessionDetails';
import type { SessionLayout } from './SessionLayout';
import type { useSessionPanels } from './SessionPanels';
import { isolatedTag } from './SessionSwitcher';
import { tabTitle } from './SessionTabBar';
export function useSessionHeader(
  layout: SessionLayout,
  panels: ReturnType<typeof useSessionPanels>,
  menuSections?: SessionMenuSection[],
) {
  const { name, row, session, active, wide, compact, narrow, desktop, shown } = layout;
  const { level, collapsed, phonePage, headerTools, openSections, headerStart, collapse } = layout;
  const { onCreatedChild, onRenamed, toggleRightPanel, sideHidden, phoneDoingHidden } = layout;
  const { board, polling, refresh } = useBoard();
  const { openDoing, openNotes, toggleSide, setNotesStrip } = panels;
  const sessionElement = useRef<HTMLDivElement>(null);
  const hasSwitcher = !!layout.switcherBar;
  // Include the agent switcher above the row and any context links or provenance below it.
  const toastAnchor = React.useCallback(
    (row: HTMLDivElement | null) => {
      if (!row) return;
      const header = row.closest('header') ?? row;
      const page = row.closest('.flotilla-page');
      const boardHeader = page?.parentElement?.querySelector(':scope > .flotilla-head');
      if (!boardHeader) return;
      header.dataset.toastAnchor = '';
      const root = document.documentElement.style;
      const measure = () => {
        const offset =
          header.getBoundingClientRect().bottom - boardHeader.getBoundingClientRect().bottom;
        root.setProperty('--flotilla-session-header-offset', `${offset}px`);
      };
      measure();
      const observer = new ResizeObserver(measure);
      observer.observe(header);
      const session = header.closest('.flotilla-session')!;
      observer.observe(session);
      if (hasSwitcher) observer.observe(session.querySelector(':scope > .flotilla-collapse')!);
      return () => {
        observer.disconnect();
        delete header.dataset.toastAnchor;
        root.removeProperty('--flotilla-session-header-offset');
      };
    },
    [hasSwitcher],
  );

  const trailingActions = useRef<HTMLDivElement>(null);
  // Match the lower button to the controls after the header dot, even when those controls change.
  React.useLayoutEffect(() => {
    if (!wide || collapsed || shown !== 'chat') return;
    const session = sessionElement.current;
    const actions = trailingActions.current;
    if (!session || !actions) return;
    const width = '--flotilla-session-action-width';
    const measure = () =>
      session.style.setProperty(width, `${actions.getBoundingClientRect().width}px`);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(actions);
    return () => {
      observer.disconnect();
      session.style.removeProperty(width);
    };
  }, [wide, collapsed, shown]);
  const [searchOpen, setSearchOpen] = useState(false);
  const [finderOpen, setFinderOpen] = useState(false);
  const [finderFocus, setFinderFocus] = useState(0);
  const [openSettings, setOpenSettings] = useState(false);
  const showFinder = useStableCallback(() => {
    if (narrow) setSearchOpen(true);
    else {
      setFinderOpen(true);
      setFinderFocus((key) => key + 1);
    }
  });
  useEffect(() => {
    if (!active || compact) return;
    const searchChat = shown === 'chat' ? showFinder : undefined;
    const unregister = registerActiveSessionHandlers(name, {
      toggleRightPanel: wide && shown === 'chat' ? toggleRightPanel : undefined,
      openSettings: () => setOpenSettings(true),
      searchChat,
    });
    function onKeyDown(event: KeyboardEvent) {
      if (!searchChat || narrow || !isChatFindKey(event)) return;
      const modals = document.querySelectorAll('.ant-modal-wrap');
      if (Array.from(modals).some((modal) => modal.getClientRects().length > 0)) return;
      event.preventDefault();
      searchChat();
    }
    window.addEventListener('keydown', onKeyDown);
    return () => {
      unregister();
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [active, compact, name, narrow, shown, showFinder, toggleRightPanel, wide]);

  const titleRef = useRef<HTMLHeadingElement>(null);
  const swipe = useHeaderSwipe(phonePage && active, prefs.stepPhoneCollapseLevel);
  const sideLabel = sideHidden ? 'Show Doing and Notes' : 'Hide Doing and Notes';
  const togglePhoneDoing = () => {
    const next = !phoneDoingHidden;
    prefs.setDoingHidden(next);
    if (!next && sideHidden) prefs.setDoingSideHidden(false);
  };
  const { detailsDialog, details, openDetails, toggleDetails, detailsShown, modalDetails, badges } =
    useSessionDetails(layout, () => setOpenSettings(true));
  const { driver, model, readOnlyModel, controls, context, attention, codeTag } = badges;
  const menuExtra: NonNullable<React.ComponentProps<typeof SessionActions>['extra']> = [];
  const add = (key: string, label: string, onClick: () => void, icon?: ReactNode) =>
    menuExtra.push({ key, label, onClick, icon });
  if (phonePage)
    add('headers', level > 0 ? 'Show headers' : 'Hide headers', () =>
      prefs.setPhoneCollapseLevel(level > 0 ? 0 : 2),
    );
  if (!narrow) {
    add('flags', 'Flags…', openDetails, <Icons.TagsOutlined />);
    add('workspaces', 'Workspaces…', openDetails, <Icons.AppstoreOutlined />);
    add('speaks-with', 'Speaks with…', openDetails, <Icons.ShareAltOutlined />);
  }
  const detailsLabel = !modalDetails && detailsShown ? 'Hide details' : 'Details…';
  const doingLabel = narrow ? 'Doing…' : 'Doing: tasks and subagents…';
  add('details', detailsLabel, openDetails, <Icons.InfoCircleOutlined />);
  add('doing', doingLabel, openDoing, <Icons.UnorderedListOutlined />);
  const reloadIcon = <Icons.ReloadOutlined />;
  if (narrow && !compact) {
    add('doing-bar', phoneDoingHidden ? 'Show Doing bar' : 'Hide Doing bar', togglePhoneDoing);
    add('refresh', 'Refresh', polling.refresh, reloadIcon);
  }
  if (!narrow && !wide) add('doing-and-notes', sideLabel, toggleSide);
  if (narrow ? compact : !wide && sideHidden)
    add('notes-open', 'Notes…', openNotes, <Icons.FileTextOutlined aria-hidden />);
  if (compact && !narrow && !sideHidden) {
    const { notes } = compact.strips;
    const label = notes ? 'Hide notes' : 'Show notes';
    add('notes', label, () => setNotesStrip(!notes), <Icons.FileTextOutlined />);
  }

  const displayTitle = session.title || name;
  const pause = session.usage_pause;
  const cells = sessionCells(row);
  const actionProps = {
    activeHeader: active && !compact && !layout.inPane,
    session: row,
    refresh,
    onCreatedChild,
    onRenamed,
    openSettings,
    onOpenSettingsChange: setOpenSettings,
    extra: menuExtra,
    sections: menuSections,
  };
  const refreshProps = { icon: reloadIcon, loading: polling.running, onClick: polling.refresh };
  const sectionsProps = { icon: <Icons.MenuOutlined />, onClick: openSections };
  const detailsProps = { 'aria-pressed': detailsShown, onClick: toggleDetails };
  const headerRow = (away: boolean) => (
    <div
      ref={actionProps.activeHeader ? toastAnchor : undefined}
      className={compact ? 'flotilla-session-head flotilla-pane-head' : 'flotilla-session-head'}
      data-phone-swipe={swipe ? '' : undefined}
      {...swipe}
    >
      {collapse && <CollapseArrow collapse={collapse} label={displayTitle} />}
      {!compact && level !== 2 && headerStart}
      {compact ? (
        <strong className="flotilla-session-name">
          <Link to={sessionRowPath(row)}>{displayTitle}</Link>
        </strong>
      ) : (
        <h1
          className="flotilla-session-name"
          ref={titleRef}
          tabIndex={phonePage ? -1 : undefined}
          title={session.title ? `${session.title} (${name})` : undefined}
        >
          {level > 0 ? (
            <button
              type="button"
              className="flotilla-link-button"
              data-phone-title=""
              aria-label={`${displayTitle}, Show all headers`}
              title="Show all headers"
              onClick={() => {
                titleRef.current?.focus({ preventScroll: true });
                prefs.setPhoneCollapseLevel(0);
              }}
            >
              {displayTitle}
            </button>
          ) : (
            displayTitle
          )}
        </h1>
      )}
      <VSCodeLink path={session.dir} />
      {desktop && session.title && (
        <span className="pk-text-secondary pk-mono pk-truncate" title={name}>
          {name}
        </span>
      )}
      {level !== 2 && session.isolated && isolatedTag}
      {!narrow && driver}
      {!narrow && (compact || readOnlyModel) && model}
      {!session.reloading && (!narrow || !session.running) && cells.state}
      {cells.status}
      {session.draft_wait_held && <Tag color="gold">Waiting on you</Tag>}
      {pause && pause.driver === session.driver && (
        <Tag color="gold">paused for usage until {BoardUI.formatTimestamp(pause.until)}</Tag>
      )}
      {!narrow && codeTag}
      {narrow && shown !== 'chat' && <Tag>{tabTitle(shown)}</Tag>}
      {desktop && controls}
      {desktop && attention}
      {!narrow && context}
      {!narrow && (
        <span
          className="pk-text-secondary pk-truncate flotilla-session-line"
          title={session.summary}
        >
          {summaryLine(session.summary)}
        </span>
      )}
      <div className="flotilla-pane-tools flotilla-session-actions">
        {!compact && shown === 'chat' && (!narrow || level !== 2) && (
          <Button
            size="small"
            type={!narrow && (finderOpen || away) ? 'default' : 'text'}
            icon={<Icons.SearchOutlined />}
            aria-label={`Search the chat of ${name}`}
            aria-pressed={!narrow ? finderOpen || away : undefined}
            title={!narrow ? 'Search chat (Ctrl/Cmd+F)' : undefined}
            onClick={() => {
              if (!narrow && finderOpen && !away) setFinderOpen(false);
              else showFinder();
            }}
          />
        )}
        {desktop && (
          <LiveDot resource={board} intervalMs={BOARD_POLL_MS} what={`Session ${name}`} />
        )}
        <div ref={trailingActions} className="flotilla-session-actions">
          {desktop && (
            <>
              <Button size="small" aria-label="Refresh session" {...refreshProps} />
              <Button size="small" type={detailsShown ? 'default' : 'text'} {...detailsProps}>
                Details
              </Button>
            </>
          )}
          {level > 0 && <PhoneQuestions />}
          {level > 0 && (
            <Button size="small" type="text" aria-label="Sections" {...sectionsProps} />
          )}
          <SessionActions {...actionProps} menu />
          {headerTools}
        </div>
      </div>
    </div>
  );

  const header = (away: boolean) => {
    const head = headerRow(away);
    const showContext = !compact && !collapsed && level !== 2;
    if (!session.started_by && !showContext) return head;
    return (
      <Flex vertical gap={2} component="header">
        {head}
        {showContext && (
          <SessionContextLinks name={name} active={active} specsPath={layout.specsPath} />
        )}
        {session.started_by && (
          <span className="flotilla-session-provenance pk-text-secondary pk-break">
            <StartedByLink source={session.started_by} />
          </span>
        )}
      </Flex>
    );
  };
  const closeSearch = () => setSearchOpen(false);
  const sheet = { onDone: closeSearch };
  const thinking = can(session, 'thinking');
  const searchSheet = (onGo: SessionChat['goTo']) => (
    <DragSheet title={`Search ${name}`} open={searchOpen} onClose={closeSearch}>
      <ChatFinder name={name} onGo={onGo} thinking={thinking} sheet={sheet} />
    </DragSheet>
  );
  const onFinderClose = () => setFinderOpen(false);
  const finder = { finder: desktop, finderOpen, finderFocusKey: finderFocus, onFinderClose };
  const inlineDetails = desktop && detailsShown && details;
  return { header, sessionElement, finder, searchSheet, detailsDialog, inlineDetails };
}
