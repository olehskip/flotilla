import { keepEqual } from '../../api/keepEqual';
import { useStableCallback } from '../../ui/useStableCallback';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { DndContext } from '@dnd-kit/core';
import { SortableContext } from '@dnd-kit/sortable';
import * as Icons from '@ant-design/icons';
import * as Board from '#board-ui';
import * as Ant from 'antd';
import * as React from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { Link, resolvedSessionPath } from '../../app/router';
import { useOptionalBoard } from '../sessions/board';
import { usePageActive } from '../../app/tabs';
import * as ui from '../../app/uiState';
import { useNarrow } from '../../ui/useNarrow';
import { formatCost, formatElapsed } from '../sessions/format';
import { STATUS_META, StarredCard, type StarredDensity, type StarredLayout } from './StarredCard';
import { useOverviewReorder } from './useOverviewReorder';
import * as model from './model';
import type { StarredCardData as Card, StarredSettings, StarredFeedItem } from './model';

type Icon = typeof Icons.CheckOutlined;
function button(Icon: Icon, label: string, props: Ant.ButtonProps, text?: string) {
  return React.createElement(Ant.Button, { icon: <Icon />, 'aria-label': label, ...props }, text);
}

const ORDER_ACTION = 'starred-order';
const SETTINGS_ACTION = 'overview-settings';
const HIDDEN_ACTION = 'starred-hidden';
type Seen = Record<string, number>;
const EMPTY_SEEN: Seen = {};
function sharedStore<K extends keyof ui.SharedUiState>(key: K, fallback: ui.SharedUiState[K]) {
  return [
    (listener: () => void) => ui.subscribeUiStateKey(key, listener),
    () => ui.getSharedValue(key) ?? fallback,
  ] as const;
}
const layoutStore = sharedStore('starred_layout', 'cards');
const densityStore = sharedStore('starred_density', 'comfortable');
const seenStore = sharedStore('starred_seen', EMPTY_SEEN);
const priority = ['error', 'waiting', 'working', 'idle', 'sleeping', 'stopped'];
const feedColors = { message: 'processing', run: 'cyan', question: 'warning', error: 'error' };
const timeFormat = (options: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(undefined, { hourCycle: 'h23', ...options });
const feedClock = timeFormat({ hour: '2-digit', minute: '2-digit' });
const feedDateTime = timeFormat({ dateStyle: 'medium', timeStyle: 'medium' });

/** The element that shows a popup, also while the Overview is fullscreen. */
const popupContainer = () =>
  document.fullscreenElement instanceof HTMLElement ? document.fullscreenElement : document.body;

function cardNeedsUser(card: Card): boolean {
  return (
    card.needs_user ||
    card.error !== null ||
    card.open_questions.length > 0 ||
    card.overdue_count > 0 ||
    card.runs.some((run) => run.state === 'stalled')
  );
}

const needsFirst = (a: Card, b: Card) => Number(cardNeedsUser(b)) - Number(cardNeedsUser(a));
const byStatus = (a: Card, b: Card) =>
  needsFirst(a, b) || priority.indexOf(a.status) - priority.indexOf(b.status);

const sequences = (cards: Card[]) => Object.fromEntries(cards.map(({ name, seq }) => [name, seq]));
function updateSeen(updates: Seen, accept: (prior: number | undefined, next: number) => boolean) {
  ui.updateSharedValue('starred_seen', (base) => {
    const changes = Object.entries(updates).filter(([name, seq]) => accept(base?.[name], seq));
    return changes.length ? { ...base, ...Object.fromEntries(changes) } : base;
  });
}
function markSeen({ name, seq }: Card) {
  const newer = (prev = 0) => prev < seq;
  if (ui.isUiStateHydrated() && newer(ui.getSharedValue('starred_seen')?.[name]))
    updateSeen({ [name]: seq }, newer);
}
type FeedProps = { feed: StarredFeedItem[]; collapsed: boolean; toggle: () => void };
function LiveFeedPanel({ feed, collapsed, toggle }: FeedProps) {
  const now = Board.useNow(5000);
  const sessions = useOptionalBoard()?.board.data?.sessions;

  const label = collapsed ? 'Show live feed' : 'Collapse live feed';
  const Icon = collapsed ? Icons.MenuUnfoldOutlined : Icons.MenuFoldOutlined;
  const control = button(
    Icon,
    label,
    { size: 'small', type: collapsed ? undefined : 'text', onClick: toggle },
    collapsed ? `Feed (${feed.length})` : undefined,
  );
  const base = 'flotilla-starred-feed';
  if (collapsed)
    return (
      <aside className={`${base} ${base}--collapsed`} aria-label="Live feed">
        {control}
      </aside>
    );
  return (
    <aside className={base} aria-label="Live feed">
      <Ant.Flex align="center" justify="space-between" gap={8} className={`${base}-head`}>
        <Ant.Flex gap={8} align="center">
          <strong>Live feed</strong>
          <span className={num}>{feed.length}</span>
        </Ant.Flex>
        <HoverTooltip title={label}>{control}</HoverTooltip>
      </Ant.Flex>
      {feed.length === 0 ? (
        <Ant.Empty image={Ant.Empty.PRESENTED_IMAGE_SIMPLE} description="No recent events" />
      ) : (
        <div className="flotilla-starred-feed-list">
          {feed.map((item) => {
            const tsMs = Date.parse(item.ts);
            const time = Number.isFinite(tsMs) && (
              <span className={num} title={feedDateTime.format(tsMs)}>
                {formatElapsed(Math.max(0, (now - tsMs) / 1000))} ago · {feedClock.format(tsMs)}
              </span>
            );
            return (
              <div key={item.id} className="flotilla-starred-feed-item">
                <Ant.Flex gap={6} align="center" justify="space-between" wrap>
                  <Ant.Flex gap={6} align="center" style={{ minWidth: 0 }}>
                    <Ant.Tag color={feedColors[item.kind]} style={{ margin: 0 }}>
                      {item.kind}
                    </Ant.Tag>
                    <Link to={resolvedSessionPath(item.session, sessions)} className="pk-truncate">
                      <strong>{item.session}</strong>
                    </Link>
                    {item.target && (
                      <span className="pk-text-secondary pk-truncate">→ {item.target}</span>
                    )}
                  </Ant.Flex>
                  {time}
                </Ant.Flex>
                <div className="flotilla-starred-feed-text">{item.text}</div>
              </div>
            );
          })}
        </div>
      )}
    </aside>
  );
}

const num = 'pk-text-secondary flotilla-starred-num';
const popup = { trigger: 'click', getPopupContainer: popupContainer } as const;
function useOverviewSettings(
  settings: StarredSettings | undefined,
  onChange: (saved: StarredSettings) => void,
  refresh: () => Promise<unknown>,
) {
  const action = Board.useAction();
  const options = {
    name: 'Save',
    target: 'Overview settings',
    inlineError: true,
    timeoutMs: 10000,
    success: null,
    refresh,
  };
  function saveSection(section: model.StarredSection, shown: boolean) {
    action.clearError(SETTINGS_ACTION);
    async function save(signal: AbortSignal) {
      const saved = await model.saveStarredSettings({ [section]: shown }, signal);
      onChange(saved);
      return saved;
    }
    void action.run(SETTINGS_ACTION, save, options);
  }
  const error = action.error(SETTINGS_ACTION);
  return (
    <Ant.Popover
      {...popup}
      title="Show on Overview"
      content={
        <Ant.Flex vertical gap={4}>
          {model.STARRED_SECTIONS.map((section) => (
            <Ant.Checkbox
              key={section}
              checked={settings?.[section] ?? true}
              disabled={!settings || action.pending(SETTINGS_ACTION)}
              onChange={(event) => saveSection(section, event.target.checked)}
            >
              {model.STARRED_SECTION_LABELS[section]}
            </Ant.Checkbox>
          ))}
          {error && <Ant.Typography.Text type="danger">{error}</Ant.Typography.Text>}
        </Ant.Flex>
      }
    >
      {button(Icons.SettingOutlined, 'Overview settings', { disabled: !settings }, 'Settings')}
    </Ant.Popover>
  );
}

function hiddenSessions(
  cards: Card[],
  saving: Record<string, boolean>,
  onRestore: (card: Card) => void,
) {
  if (!cards.length) return {};
  const sorted = [...cards].sort(needsFirst);
  const busy = (card: Card) => card.id in saving;
  const restoreAll = () => cards.forEach(onRestore);
  const list = (
    <Ant.Flex vertical gap={8} className="flotilla-starred-hidden">
      <ul className="flotilla-starred-hidden-list" aria-label="Hidden sessions">
        {sorted.map((card) => (
          <li key={card.id} className="flotilla-starred-hidden-item">
            <Ant.Flex vertical gap={4} className="flotilla-starred-hidden-session">
              <strong className="pk-truncate" title={card.name}>
                {card.name}
              </strong>
              <Ant.Flex gap={4} wrap>
                <Ant.Tag color={STATUS_META[card.status].color}>
                  {STATUS_META[card.status].label}
                </Ant.Tag>
                {cardNeedsUser(card) && <Ant.Tag color="warning">needs you</Ant.Tag>}
              </Ant.Flex>
            </Ant.Flex>
            <Ant.Button
              aria-label={`Restore ${card.name}`}
              disabled={busy(card)}
              onClick={() => onRestore(card)}
            >
              Restore
            </Ant.Button>
          </li>
        ))}
      </ul>
      {cards.length > 1 && (
        <Ant.Button disabled={cards.some(busy)} onClick={restoreAll}>
          Restore all
        </Ant.Button>
      )}
    </Ant.Flex>
  );
  const needing = cards.filter(cardNeedsUser).length;
  const button = (
    <Ant.Popover {...popup} title="Hidden from Overview" content={list}>
      <Ant.Button
        icon={<Icons.EyeInvisibleOutlined />}
        className={needing ? 'flotilla-starred-hidden-button--attention' : undefined}
      >
        {needing
          ? `Hidden (${cards.length}) · ${needing} ${needing === 1 ? 'needs' : 'need'} you`
          : `Hidden (${cards.length})`}
      </Ant.Button>
    </Ant.Popover>
  );
  return { list, button };
}

export function StarredPage() {
  const active = usePageActive();
  const narrow = useNarrow();
  const action = Board.useAction();
  const { resource, polling } = useSessionResource<model.StarredResponse>(
    async (signal, previous) => keepEqual(previous, await model.fetchStarred(signal)),
    {
      intervalMs: model.STARRED_POLL_MS,
      enabled: active,
      timeoutMs: 10_000,
    },
  );
  const refresh = useRefresh(polling);

  const hydrated = ui.useUiStateHydrated();
  const layout = React.useSyncExternalStore(...layoutStore);
  const density = React.useSyncExternalStore(...densityStore);
  const seenSeq = React.useSyncExternalStore(...seenStore);
  const [fullscreen, setFullscreen] = React.useState(false);
  const [feedCollapsed, toggleFeed] = React.useReducer((value) => !value, false);
  const pageRef = React.useRef<HTMLDivElement>(null);
  const [savingHidden, setSavingHidden] = React.useState<Record<string, boolean>>({});
  const [toast, toastHolder] = Ant.message.useMessage({ getContainer: popupContainer });

  const data = resource.data;
  React.useEffect(() => {
    if (!hydrated || !data) return;
    const prev = ui.getSharedValue('starred_seen') ?? EMPTY_SEEN;
    const reset = (old: number | undefined, next: number) => old === undefined || next < old;
    const delta = data.cards.filter(({ name, seq }) => reset(prev[name], seq));
    if (delta.length) updateSeen(sequences(delta), reset);
  }, [data, hydrated]);

  function exitFullscreen() {
    setFullscreen(false);
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
  }
  React.useEffect(() => {
    const onFullscreenChange = () => {
      if (!document.fullscreenElement) setFullscreen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && fullscreen) exitFullscreen();
    };
    document.addEventListener('fullscreenchange', onFullscreenChange);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('fullscreenchange', onFullscreenChange);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [fullscreen]);

  function toggleFullscreen() {
    if (fullscreen) return exitFullscreen();
    setFullscreen(true);
    void pageRef.current?.requestFullscreen?.().catch(() => {});
  }

  const allCards = React.useMemo(() => {
    if (!data?.cards) return [];
    const sorted = data.order ? data.cards : [...data.cards].sort(byStatus);
    return sorted.map((card) =>
      card.id in savingHidden ? { ...card, hidden: savingHidden[card.id] } : card,
    );
  }, [data?.cards, data?.order, savingHidden]);
  const cards = React.useMemo(() => allCards.filter((card) => !card.hidden), [allCards]);
  const restore = (card: Card) => void setHidden(card, false);
  const hidden = hiddenSessions(
    allCards.filter((card) => card.hidden),
    savingHidden,
    restore,
  );
  const canReorder = cards.length > 1 && cards.every((card) => card.id);

  const setHidden = async ({ id, name }: Pick<Card, 'id' | 'name'>, hidden: boolean) => {
    const key = `${HIDDEN_ACTION}:${id}`;
    if (action.pending(key)) return;
    setSavingHidden((prev) => ({ ...prev, [id]: hidden }));
    if (!hidden) toast.destroy(HIDDEN_ACTION);
    const result = await action.run(key, (signal) => model.saveStarredHidden(id, hidden, signal), {
      name: hidden ? 'Hide' : 'Restore',
      target: name,
      success: null,
      timeoutMs: 15_000,
    });
    if (result.status === 'ok') {
      // Also drops a poll that began before the save and would bring the old state back.
      const patch = (card: Card) => (card.id === id ? { ...card, hidden } : card);
      resource.update((prev) => prev && { ...prev, cards: prev.cards.map(patch) });
    }
    setSavingHidden(({ [id]: _, ...rest }) => rest);
    // Not the action's `refresh`: that holds the key, and Undo would wait for the read.
    polling.refresh();
    if (!hidden || result.status !== 'ok') return;
    void toast.open({
      key: HIDDEN_ACTION,
      duration: 8,
      content: (
        <>
          {name} hidden from Overview
          <Ant.Button type="link" onClick={() => void setHidden({ id, name }, false)}>
            Undo
          </Ant.Button>
        </>
      ),
    });
  };

  /** Save an order of the visible cards, with each hidden session left in its place. */
  const saveOrder = (visibleOrder: string[]) => {
    const visible = visibleOrder.values();
    const order = allCards.map((card) => (card.hidden ? card.id : visible.next().value!));
    return action.run(ORDER_ACTION, (signal) => model.saveStarredOrder(order, signal), {
      name: 'Reorder Overview',
      success: null,
      timeoutMs: 15_000,
      refresh,
    });
  };
  const reorderEnabled = active && canReorder && !action.pending(ORDER_ACTION);
  const { listRef, previewOrder, moveCard, context } = useOverviewReorder(
    reorderEnabled,
    saveOrder,
    cards.map((card) => card.id),
  );
  const hideCard = useStableCallback((card: Card) => void setHidden(card, true));
  const move = useStableCallback(moveCard);
  const previewSlots = new Map(previewOrder?.map((id, index) => [id, index]));
  const rank = (card: Card) => previewSlots.get(card.id) ?? Infinity;
  const orderedCards = previewOrder ? [...cards].sort((a, b) => rank(a) - rank(b)) : cards;
  const sortableIds = React.useMemo(
    () => orderedCards.map((card) => card.id || card.name),
    [orderedCards],
  );
  const { feed = [], summary, settings } = data ?? {};
  const { summary: showSummary = true, live_feed: showFeed = true } = settings ?? {};
  const firstLoad = resource.loading && !data;
  const unread = ({ name, seq }: Card) => Math.max(0, seq - (seenSeq[name] ?? seq));
  const unreadTotal = cards.reduce((sum, card) => sum + unread(card), 0);
  function markAllSeen() {
    if (ui.isUiStateHydrated() && cards.length)
      updateSeen(sequences(cards), (old = -1, next) => old < next);
  }
  const settingsMenu = useOverviewSettings(
    settings,
    (saved) => resource.update((prev) => prev && { ...prev, settings: saved }),
    refresh,
  );
  const refreshProps = { loading: polling.running, onClick: polling.refresh };
  const FullscreenIcon = fullscreen ? Icons.FullscreenExitOutlined : Icons.FullscreenOutlined;
  const live = { resource, intervalMs: model.STARRED_POLL_MS };
  const cost = summary ? formatCost(summary.cost_today_usd) : undefined;
  const summaryLine = summary
    ? `${summary.working} working · ${summary.waiting} waiting for you · ${summary.runs} ${summary.runs === 1 ? 'run' : 'runs'} · ${cost} today`
    : null;

  function stat(label: string, value: number | string | undefined, chip: string, warning = false) {
    const key = label;
    const tone = warning ? 'warning' : 'neutral';
    return narrow
      ? React.createElement('span', { key, className: 'flotilla-chip' }, chip)
      : React.createElement(Board.StatCard, { key, label, value, tone });
  }
  const { working, waiting, runs } = summary ?? {};
  const stats = [
    stat('Working', working, `Working ${working ?? 0}`),
    stat('Waiting for you', waiting, `Waiting ${waiting ?? 0}`, (waiting ?? 0) > 0),
    stat('Live runs', runs, `Runs ${runs ?? 0}`),
    stat('Cost today', cost, `${cost ?? '$0'} today`),
  ];
  const effectiveLayout: StarredLayout = narrow ? 'cards' : layout;
  const grid = effectiveLayout === 'rows' ? 'flotilla-starred-rows' : 'flotilla-starred-grid';

  const compactCards = effectiveLayout === 'cards' && density === 'compact';

  return (
    <div
      ref={pageRef}
      className={`flotilla-starred-page${compactCards ? ' flotilla-starred-page--compact' : ''}${fullscreen ? ' flotilla-starred-fullscreen' : ''}`}
    >
      {toastHolder}
      <Board.PageHeading
        actions={
          <Ant.Flex gap={8} align="center" wrap>
            <Board.LiveStatus mode="polling" {...live} what="Sessions" />
            {!narrow && (
              <Ant.Segmented
                aria-label="Layout"
                value={layout}
                onChange={(val) => ui.setSharedValue('starred_layout', val as StarredLayout)}
                options={[
                  { value: 'cards', label: 'Cards', icon: <Icons.AppstoreOutlined /> },
                  { value: 'rows', label: 'Wide rows', icon: <Icons.BarsOutlined /> },
                ]}
              />
            )}
            <Ant.Segmented
              aria-label="Density"
              value={density}
              onChange={(val) => ui.setSharedValue('starred_density', val as StarredDensity)}
              options={[
                { value: 'comfortable', label: 'Comfortable' },
                { value: 'compact', label: 'Compact' },
              ]}
            />
            {hidden.button}
            {unreadTotal > 0 && (
              <Ant.Button icon={<Icons.CheckOutlined />} onClick={markAllSeen}>
                Mark all seen ({unreadTotal})
              </Ant.Button>
            )}
            {button(Icons.ReloadOutlined, 'Refresh Overview', refreshProps, 'Refresh')}
            {settingsMenu}
            <HoverTooltip title={fullscreen ? 'Exit fullscreen (Esc)' : 'Fullscreen monitor mode'}>
              {button(FullscreenIcon, fullscreen ? 'Exit fullscreen' : 'Fullscreen', {
                onClick: toggleFullscreen,
              })}
            </HoverTooltip>
          </Ant.Flex>
        }
      >
        <h1>Overview</h1>
        {showSummary && summaryLine && <div className={num}>{summaryLine}</div>}
      </Board.PageHeading>

      <Board.ResourceStatus {...live} onRetry={polling.refresh} what="Overview" />
      {showSummary &&
        (narrow ? (
          <div className="flotilla-scroll-x">
            <div className="flotilla-chips" role="group" aria-label="Sessions summary">
              {stats}
            </div>
          </div>
        ) : (
          <Board.StatGroup
            label="Sessions summary"
            loading={firstLoad}
            size={density === 'compact' ? 'small' : 'default'}
          >
            {stats}
          </Board.StatGroup>
        ))}

      {firstLoad ? (
        <Ant.Flex justify="center" style={{ padding: 32 }}>
          <Ant.Spin />
        </Ant.Flex>
      ) : allCards.length === 0 || !settings ? (
        <Ant.Empty description="No sessions on the board" />
      ) : cards.length === 0 ? (
        <Ant.Empty description="All sessions are hidden from Overview">{hidden.list}</Ant.Empty>
      ) : (
        <div
          className={`flotilla-starred-workspace${!showFeed ? ' flotilla-starred-workspace--feed-hidden' : feedCollapsed ? ' flotilla-starred-workspace--feed-collapsed' : ''}`}
        >
          <DndContext {...context}>
            <SortableContext items={sortableIds} disabled={!reorderEnabled || !!previewOrder}>
              <div ref={listRef} className={compactCards ? `${grid} ${grid}--compact` : grid}>
                {orderedCards.map((card) => (
                  <OverviewCard
                    key={card.id || card.name}
                    card={card}
                    layout={effectiveLayout}
                    density={density}
                    unread={unread(card)}
                    settings={settings}
                    onOpen={markSeen}
                    hide={card.id in savingHidden ? undefined : hideCard}
                    move={canReorder ? move : undefined}
                  />
                ))}
              </div>
            </SortableContext>
          </DndContext>
          {showFeed && <LiveFeedPanel feed={feed} collapsed={feedCollapsed} toggle={toggleFeed} />}
        </div>
      )}
    </div>
  );
}

const OverviewCard = React.memo(function OverviewCard({
  hide,
  move,
  ...props
}: Omit<React.ComponentProps<typeof StarredCard>, 'onHide' | 'onMove'> & {
  hide?: (card: Card) => void;
  move?: (id: string, offset: number) => void;
}) {
  return (
    <StarredCard
      {...props}
      onHide={hide && (() => hide(props.card))}
      onMove={move && ((offset) => move(props.card.id, offset))}
    />
  );
});
