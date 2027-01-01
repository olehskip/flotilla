import * as Ant from 'antd';
import * as Board from '#board-ui';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useStableCallback } from '../../ui/useStableCallback';
import * as Chat from './ChatItems';
import { useChatVisibility } from './chatVisibility';
import { visibleBlocks } from './chatDisplay';
import { CHAT_MAX, type ChatItem, type ChatPage } from './chat';
import { LiveBubble as LiveStream } from './LiveBubble';
import * as Model from './model';
import * as Quotes from './quotes';
import { QuestionContext, type QuestionTarget } from './QuestionForm';
import { useRefresh } from './useSessionResource';
import type { SessionChat } from './useSessionChat';
import { ChatImagesProvider } from './ChatImages';
import { ChatFinder } from './chat/ChatFinder';
import { ChatFrame } from './chat/ChatFrame';
import { PhoneChatStatus } from './chat/PhoneChatStatus';
import { useNarrow } from '../../ui/useNarrow';
import { ChatComposer, composerBlocker, type ComposerHandle } from './chat/ChatComposer';
import { PendingList, CHAT_POLL_MS, type OptimisticSend } from './chat/PendingList';
import { useChatQuestions } from './chat/useChatQuestions';
import { SEEN_DEBOUNCE_MS, latestCompletedAssistantTs, shouldReportSeen } from './chatSeen';
import { useBoard } from './board';
import { useNotify } from '../notify/NotifyProvider';

export { ChatFinder, ChatFrame, CHAT_POLL_MS, type ComposerHandle };
export { DRAFT_PAUSE_MS } from './chat/useDraftSync';
const LiveBubble = memo(LiveStream);
export const CITATION_HIT_MS = 2500;

/** Find the nearest preceding transcript key even when cards have moved out of order. */
export function hitOf(blocks: Chat.ChatBlock[], index: number | null) {
  if (index === null) return null;
  let position = -1;
  blocks.forEach((block, at) => {
    const key = Number(block.key);
    if (key <= index && (position === -1 || key > Number(blocks[position].key))) position = at;
  });
  if (position === -1) return null;
  const target = blocks[position];
  const inner = index - Number(target.key);
  const length = 'tools' in target ? target.tools.length : 1;
  return inner >= 0 && inner < length ? { position, inner } : null;
}
/** Agent citations only jump within their loaded page. Session chats can also load older pages. */
export function useChatNavigation(
  session: Model.SessionRow,
  page: ChatPage | null,
  sessions: ReadonlySet<string>,
  canQuote: boolean,
  state?: SessionChat,
) {
  const { name } = session;
  const { away, goTo: onGo } = state ?? {};
  const items = page?.items ?? EMPTY_ITEMS;
  const from = page?.from ?? 0;
  const mainChat = !!state;
  const visibility = useChatVisibility(mainChat ? name : undefined);
  // Compactions may belong to an earlier driver after a switch.
  const raw = state
    ? Chat.toBlocks(items, from, true, page?.timeline, page?.timeline_hidden)
    : Chat.toBlocks(items, from, Model.can(session, 'compaction'));
  const live = state ? state.chat.data : page;
  const end = (live?.from ?? 0) + (live?.items.length ?? 0);
  const totalEnd = Math.max(end, from + items.length);
  const [localJump, setLocalJump] = useState<{ index: number; seq: number } | null>(null);
  const [awayHitCleared, setAwayHitCleared] = useState(false);
  const localJumpSeq = useRef(0);
  useEffect(() => {
    if (!localJump) return;
    const timer = window.setTimeout(() => setLocalJump(null), CITATION_HIT_MS);
    return () => window.clearTimeout(timer);
  }, [localJump]);
  useEffect(() => {
    setLocalJump(null);
    setAwayHitCleared(false);
  }, [name, away]);

  const target = away && page && !awayHitCleared ? away : null;
  const index = localJump?.index ?? (target ? ('around' in target ? target.around : from) : null);
  const reveal = !localJump && target && 'since' in target ? null : index;
  const blocks = useMemo(
    () => (mainChat ? visibleBlocks(raw, visibility, reveal) : raw),
    [raw, visibility, reveal, mainChat],
  );
  const hit = hitOf(blocks, index);
  const hitKey = !hit
    ? null
    : localJump
      ? `local|${index}|${localJump.seq}`
      : `${blocks[hit.position].key}|${from}`;
  const pageRef = useRef({ items, from, totalEnd });
  pageRef.current = { items, from, totalEnd };
  const composerHandle = useRef<ComposerHandle | null>(null);

  const chatActions = useMemo<Chat.ChatActions>(() => {
    const resolve = (citation: Quotes.ChatCitation, index: number | null) => {
      const { items, from, totalEnd } = pageRef.current;
      const target = Quotes.resolveCitationTarget(citation, items, from, totalEnd, index);
      return onGo || target?.inPage ? target : null;
    };
    return {
      thinking: visibility.thinking,
      onQuote: canQuote ? (input) => composerHandle.current?.insertQuote(input) : undefined,
      canJumpCitation: (citation, index) => resolve(citation, index) !== null,
      onCiteJump(citation, index) {
        const target = resolve(citation, index);
        if (!target) return;
        if (target.inPage) {
          setAwayHitCleared(true);
          setLocalJump({ index: target.index, seq: ++localJumpSeq.current });
        } else {
          setLocalJump(null);
          onGo?.({ around: target.index });
        }
      },
    };
  }, [canQuote, onGo, visibility.thinking]);
  const images = { name, items, from, conversation: page?.session_id ?? null };
  const frame = { blocks, sessions, end, hitKey, onQuote: chatActions.onQuote };
  function renderFrame(
    questions: QuestionTarget,
    slots: Pick<React.ComponentProps<typeof ChatFrame>, 'before' | 'after' | 'onFollowingChange'>,
  ) {
    const target = hit && index !== null ? { ...hit, index } : null;
    return (
      <QuestionContext.Provider value={questions}>
        <Chat.ChatActionsContext.Provider value={chatActions}>
          <ChatFrame
            key={mainChat ? session.session_id : undefined}
            {...frame}
            hit={target}
            away={!!away}
            onLatest={state?.latest}
            {...slots}
          />
        </Chat.ChatActionsContext.Provider>
      </QuestionContext.Provider>
    );
  }
  return { composerHandle, images, blocks, renderFrame };
}

export function ChatTab(props: {
  session: Model.SessionRow;
  state: SessionChat;
  sessions: ReadonlySet<string>;
  refreshBoard: () => Promise<unknown>;
  active?: boolean;
  finder?: boolean;
  finderOpen?: boolean;
  finderFocusKey?: number;
  onFinderClose?: () => void;
  live?: boolean;
  onWorking?: () => void;
}) {
  const { session, state, sessions, refreshBoard, active = true, live = false } = props;
  const { name } = session;
  const { chat, polling, queue, queuePolling, away, awayChat, goTo: onGo } = state;
  const narrow = useNarrow();
  // Stable, so the memoized composer and pending list skip the polls' renders.
  const refreshChat = useRefresh(polling, refreshBoard);
  const refreshQueue = useRefresh(queuePolling);
  const loaded = away ? awayChat : chat;
  const page = loaded.data;
  const canQuote = composerBlocker(session) === null;
  const navigation = useChatNavigation(session, page, sessions, canQuote, state);
  const { composerHandle: handleRef, images, blocks, renderFrame } = navigation;
  const { items, from } = images;
  const liveItems = chat.data?.items ?? EMPTY_ITEMS;
  const setFollowing = useChatSeen(session, state, liveItems, active, refreshBoard);
  const requests = useChatQuestions(session, liveItems, refreshChat, refreshQueue);
  const [sending, setSending] = useState<OptimisticSend[]>([]);
  const conversationId = chat.data?.session_id;
  const lastConversationRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    lastConversationRef.current = undefined;
    setSending([]);
  }, [name]);
  useEffect(() => {
    if (!conversationId) return;
    const prev = lastConversationRef.current;
    lastConversationRef.current = conversationId;
    if (prev && prev !== conversationId) {
      setSending((list) =>
        list.some((item) => item.after !== 0)
          ? list.map((item) => (item.after === 0 ? item : { ...item, after: 0 }))
          : list,
      );
    }
  }, [conversationId]);
  const { updateBusy } = useBoard();
  const onSendStart = useStableCallback((entry: { id: string; text: string; images: number }) => {
    // Open tools and turn summaries may be replayed or replaced at the cursor.
    const after = chat.data
      ? chat.data.from + liveItems.findLastIndex((item) => item.kind === 'user') + 1
      : null;
    const known = new Set(queue.data?.map((row) => row.id));
    const started = Date.now();
    setSending((prev) => [...prev, { ...entry, after, known, started }]);
  });
  const onSendEnd = useCallback((id: string, sendId?: string) => {
    setSending((prev) =>
      prev.flatMap((item) => (item.id !== id ? [item] : sendId ? [{ ...item, sendId }] : [])),
    );
  }, []);
  const onSettled = useCallback((ids: Set<string>, after: Map<string, number>) => {
    setSending((prev) =>
      prev
        .filter((item) => !ids.has(item.id))
        .map((item) => {
          const start = after.get(item.id);
          return start === undefined ? item : { ...item, after: start };
        }),
    );
  }, []);
  const liveProps = { name, sessions, items: liveItems };
  const composer = {
    session,
    queue: queue.data,
    refreshChat,
    refreshAfterSend: state.refreshAfterSend,
    onSendStart,
    onSendEnd,
    handleRef,
  };
  const finder = {
    name,
    onGo,
    thinking: Model.can(session, 'thinking'),
    focusKey: props.finderFocusKey,
  };
  const pending = {
    queue: queue.data ?? EMPTY_QUEUE,
    since: chat.data?.since,
    refreshQueue,
    sending,
    onSettled,
  };
  return (
    <ChatImagesProvider {...images}>
      <div
        className="flotilla-chat flotilla-main-chat"
        onKeyDown={(event) => {
          if (event.key !== 'Escape' || event.nativeEvent.isComposing) return;
          const field = event.target;
          if (
            (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement) &&
            field.closest('[data-question-fields]')
          ) {
            field.blur();
          }
        }}
      >
        {props.finder !== false && (props.finderOpen !== false || away !== null) && (
          <ChatFinder {...finder} onClose={away === null ? props.onFinderClose : undefined} />
        )}
        {narrow ? (
          active &&
          !away && (
            <PhoneChatStatus
              key={session.session_id ?? name}
              error={chat.error}
              refresh={polling.refresh}
            />
          )
        ) : (
          <Board.ResourceStatus
            resource={chat}
            intervalMs={CHAT_POLL_MS}
            onRetry={polling.refresh}
            what="conversation"
          />
        )}
        {away && (
          <Board.ResourceStatus
            resource={awayChat}
            onRetry={() => onGo(away)}
            what="this part of the chat"
          />
        )}
        {renderFrame(requests.questions, {
          onFollowingChange: setFollowing,
          before: (
            <>
              {!away && items.length >= CHAT_MAX && (
                <span className="pk-text-secondary">Showing the newest {CHAT_MAX} items.</span>
              )}
              {away && page && (
                <span className="pk-text-secondary">
                  Items {from + 1} to {from + items.length}; live updates are paused.
                </span>
              )}
              {!page && loaded.loading && <Ant.Spin />}
              {page && blocks.length === 0 && (
                <Ant.Empty
                  description={
                    items.length
                      ? 'Chat visibility settings hide all items on this page.'
                      : 'No conversation yet, or the agent keeps no transcript flotilla can read.'
                  }
                />
              )}
            </>
          ),
          // The frame observes content height, including streaming text and late media.
          after: !away && (
            <>
              <LiveBubble
                {...liveProps}
                conversation={session.session_id}
                enabled={live}
                onRefresh={polling.hint}
                onBusy={updateBusy}
                onQuestionEvent={requests.onQuestionEvent}
              />
              {requests.cards()}
              <PendingList {...liveProps} {...pending} from={chat.data?.from} />
            </>
          ),
        })}
        <ChatComposer key={session.name} {...composer} onWorking={props.onWorking} />
      </div>
    </ChatImagesProvider>
  );
}

const EMPTY_ITEMS: ChatItem[] = [];
const EMPTY_QUEUE: Model.QueueItem[] = [];

function newerTs(a: string | null, b: string | null): string | null {
  if (!a) return b;
  if (!b) return a;
  return Date.parse(a) >= Date.parse(b) ? a : b;
}

function reportLater(report: (signal: AbortSignal) => Promise<void>) {
  const controller = new AbortController();
  // Transient failures leave the last reported timestamp unchanged for the next poll.
  const timer = window.setTimeout(
    () => void report(controller.signal).catch(() => {}),
    SEEN_DEBOUNCE_MS,
  );
  return () => {
    window.clearTimeout(timer);
    controller.abort();
  };
}
const emptySeen = { ts: null, alertKey: null, rejectedKey: null } as Record<
  'ts' | 'alertKey' | 'rejectedKey',
  string | null
>;
function useChatSeen(
  session: Model.SessionRow,
  { chat, away }: SessionChat,
  liveItems: ChatItem[],
  active: boolean,
  refreshBoard: () => Promise<unknown>,
) {
  const { alerts, refreshAlerts } = useNotify();
  const { name } = session;
  const { board } = useBoard();
  const [documentVisible, setDocumentVisible] = useState(
    () => typeof document === 'undefined' || document.visibilityState === 'visible',
  );
  useEffect(() => {
    const onVisibility = () => setDocumentVisible(document.visibilityState === 'visible');
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, []);
  const [following, setFollowing] = useState(true);
  const [seenReport, setSeenReport] = useState(emptySeen);
  const sessionScopeKey = `${session.id ?? name}:${chat.data?.session_id ?? ''}`;
  useEffect(() => {
    setSeenReport(emptySeen);
  }, [sessionScopeKey]);
  const openAlertKey = useMemo(
    () =>
      alerts
        .flatMap((a) =>
          a.kind === 'new_message' && a.session === name && !a.resolved ? [a.id] : [],
        )
        .sort()
        .join(','),
    [alerts, name],
  );
  const hasOpenAlert = openAlertKey.length > 0;
  const effectiveEnabled = session.new_message_alert ?? board.data?.new_message_alert ?? false;
  const turnOpen = session.running && session.status !== 'idle';
  const newestAssistantTs = useMemo(
    () => latestCompletedAssistantTs(liveItems, turnOpen),
    [liveItems, turnOpen],
  );
  const lastRead = newerTs(session.chat_read_ts ?? null, session.chat_seen_ts ?? null);
  const reading = active && documentVisible && !away && following;
  const unreadTarget =
    reading &&
    (session.chat_unread_count ?? 0) > 0 &&
    newestAssistantTs &&
    newerTs(lastRead, newestAssistantTs) !== lastRead
      ? newestAssistantTs
      : null;
  useEffect(() => {
    if (unreadTarget)
      return reportLater(async (signal) => {
        await Model.markSessionRead(name, unreadTarget, signal);
        if (!signal.aborted) void refreshBoard();
      });
  }, [name, unreadTarget, refreshBoard]);
  const lastLiveItem = liveItems.at(-1);
  const seenSnapshotKey = `${newestAssistantTs ?? ''}|${turnOpen ? '1' : '0'}|${session.status}|${chat.data?.cursor ?? ''}|${liveItems.length}|${lastLiveItem?.kind === 'turn' && lastLiveItem.open ? '1' : '0'}|${openAlertKey}`;
  const reportTs = shouldReportSeen({
    active,
    documentVisible,
    away: away !== null,
    following,
    chatLoaded: chat.data !== null,
    effectiveEnabled,
    hasOpenAlert,
    openAlertKey,
    newestAssistantTs,
    serverSeenTs: session.chat_seen_ts ?? null,
    enabledSinceTs: session.new_message_alert_since ?? null,
    conversationSinceTs: chat.data?.since ?? null,
    lastReportedTs: seenReport.ts,
    lastAlertReportKey: seenReport.alertKey,
    snapshotKey: seenSnapshotKey,
    lastRejectedKey: seenReport.rejectedKey,
  })?.ts;
  useEffect(() => {
    if (reportTs === undefined) return;
    return reportLater(async (signal) => {
      const result = await Model.markSessionSeen(name, reportTs, signal);
      if (signal.aborted) return;
      const accepted = result.changed || result.resolved > 0;
      setSeenReport((prev) => ({
        ts: newerTs(prev.ts, result.chat_seen_ts),
        alertKey: hasOpenAlert && accepted ? `${openAlertKey}|${reportTs ?? ''}` : prev.alertKey,
        rejectedKey: accepted ? null : seenSnapshotKey,
      }));
      if (result.resolved > 0) void refreshAlerts();
    });
  }, [reportTs, seenSnapshotKey, name, hasOpenAlert, openAlertKey, refreshAlerts]);
  return setFollowing;
}
