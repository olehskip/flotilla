import { useNarrow } from '../../../ui/useNarrow';
import { elementOf, watchSelection } from '../selection';
import { ArrowDownOutlined } from '@ant-design/icons';
import * as Ant from 'antd';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import * as Chat from '../ChatItems';
import * as Quotes from '../quotes';
import { usePress, watchPointers } from './usePress';
import { useFollowBottom, distanceFromEnd, BOTTOM_EPS_PX } from './useFollowBottom';

function turnsFrom(blocks: Chat.ChatBlock[], from: number): number {
  let count = 0;
  for (let index = blocks.length - 1; index >= 0; index--) {
    const block = blocks[index];
    if ('userQuestion' in block || 'secretRequest' in block || Number.isNaN(Number(block.key))) {
      continue;
    }
    if (Number(block.key) < from) break;
    if ('item' in block && block.item.kind === 'turn') count++;
  }
  return count;
}
const PHONE_BATCH = 60;
const INITIAL_BLOCKS = 16;

// Keep absolute block keys while reading history. Requests must stay mounted for
// inline answers, and search pages and citation jumps need their target before layout.
function useChatHistory(
  blocks: Chat.ChatBlock[],
  away: boolean,
  hit: number | undefined,
  follow: ReturnType<typeof useFollowBottom>,
) {
  const narrow = useNarrow();
  const [first, setFirst] = useState<string | null>(null);
  const anchor = useRef<{ element: Element; top: number } | null>(null);
  const start = useMemo(() => {
    if (!narrow || away || !blocks.length) return 0;
    const previous = first === null ? -1 : blocks.findIndex((block) => block.key === first);
    // A late timeline entry can precede the anchor even when the whole chat fits.
    const tail = Math.max(0, blocks.length - PHONE_BATCH);
    let at =
      follow.following && (previous < 0 || blocks.length - previous > PHONE_BATCH * 2)
        ? tail
        : Math.min(tail, Math.max(0, previous));
    if (hit !== undefined) at = Math.min(at, Math.max(0, hit - 5));
    return at;
  }, [narrow, away, blocks, first, follow.following, hit]);
  const key = narrow && !away ? (blocks[start]?.key ?? null) : null;
  if (key !== first) setFirst(key);
  // Mount the live end first. React can interrupt the older Markdown and tool rows
  // for input or another tab switch. Never defer the destination of a jump.
  const ready = React.useDeferredValue(blocks.length > 0, false);
  const defer = !ready && !away && hit === undefined && blocks.length > INITIAL_BLOCKS;
  const offset = defer ? blocks.length - INITIAL_BLOCKS : start;
  const visible = useMemo(() => {
    if (!offset) return blocks;
    const recent = blocks.slice(offset);
    const linked = new Set(
      recent.flatMap((block) => ('item' in block && block.answer?.asked ? [block.answer.id] : [])),
    );
    // Keep actionable cards and question-link destinations without mounting the intervening history.
    const requests = blocks.slice(0, offset).filter((block) => {
      if ('question' in block) return block.question.result === null && !block.question.dead;
      if ('secretRequest' in block) return block.secretRequest.secret_request.state === 'pending';
      if (!('userQuestion' in block)) return false;
      const question = block.userQuestion.user_question;
      return linked.has(question.id) || (question.answer === null && !question.dismissed_ts);
    });
    return requests.concat(recent);
  }, [blocks, offset]);
  const { scroller: scrollRef, syncBottom } = follow;
  React.useLayoutEffect(() => {
    const saved = anchor.current;
    anchor.current = null;
    const scroller = scrollRef.current;
    if (!scroller || away || hit !== undefined) return;
    if (saved && saved.element.isConnected)
      scroller.scrollTop += saved.element.getBoundingClientRect().top - saved.top;
    if (!defer) return syncBottom();
    // A scroll can interrupt the deferred render before the older rows are prepended.
    const savePosition = () => {
      const rows = scroller.querySelectorAll('[data-chat-block]');
      const element = rows[rows.length - 1];
      if (element) anchor.current = { element, top: element.getBoundingClientRect().top };
    };
    scroller.addEventListener('scroll', savePosition);
    return () => scroller.removeEventListener('scroll', savePosition);
  }, [start, defer, away, hit, scrollRef, syncBottom]);
  function expand(event: React.MouseEvent<HTMLButtonElement>) {
    const retained = visible.length - (blocks.length - start);
    const element =
      event.currentTarget.parentElement?.querySelectorAll('[data-chat-block]')[retained];
    if (element) anchor.current = { element, top: element.getBoundingClientRect().top };
    follow.unfollow();
    setFirst(blocks[Math.max(0, start - PHONE_BATCH)].key);
  }
  return { visible, start: defer ? 0 : start, expand };
}

type FrameProps = React.ComponentProps<typeof ChatFrame>;
type ListProps = Pick<FrameProps, 'blocks' | 'sessions'> & Partial<NonNullable<FrameProps['hit']>>;
const ChatBlockList = React.memo(function ChatBlockList({
  blocks,
  sessions,
  position,
  inner,
}: ListProps) {
  let shownDay: string | null = null;
  let lastKey = -Infinity;
  return blocks.map((block, index) => {
    const hit = position === index;
    if ('item' in block && block.hidden) {
      return hit ? (
        <div key={block.key} className="flotilla-chat-hit" data-chat-index={block.key}>
          <span className="pk-text-secondary">Alert shown at its board timestamp.</span>
        </div>
      ) : null;
    }
    // An ask_user or request_secret card moved below later text keeps its earlier time: it
    // neither starts a day nor sets the day the next block is compared with.
    const moved =
      ('userQuestion' in block || 'secretRequest' in block) && Number(block.key) < lastKey;
    let newDay = false;
    if (!moved) {
      const day = Chat.blockDay(block);
      newDay = day !== shownDay;
      shownDay = day;
      if (!Number.isNaN(Number(block.key))) lastKey = Math.max(lastKey, Number(block.key));
    }
    return (
      <React.Fragment key={block.key}>
        {newDay && (
          <Ant.Divider plain>
            <span className="pk-text-secondary">{shownDay}</span>
          </Ant.Divider>
        )}
        <div data-chat-block={block.key} className={hit ? 'flotilla-chat-hit' : undefined}>
          <Chat.ChatBlockView block={block} sessions={sessions} hit={hit ? inner : undefined} />
        </div>
      </React.Fragment>
    );
  });
});
type SelectionQuote = Quotes.QuoteInput & { top: number; left: number; dock?: 'top' | 'bottom' };

export function ChatFrame(props: {
  blocks: Chat.ChatBlock[];
  end: number;
  sessions: ReadonlySet<string>;
  away?: boolean;
  hit?: { position: number; inner: number; index?: number } | null;
  hitKey?: string | null;
  onLatest?: () => void;
  onFollowingChange?: (following: boolean) => void;
  onQuote?: (input: Quotes.QuoteInput) => void;
  before?: React.ReactNode;
  after?: React.ReactNode | ((syncBottom: () => void) => React.ReactNode);
}) {
  const { blocks, end, sessions, away = false, hit = null, hitKey = null } = props;
  const { onQuote, onFollowingChange } = props;
  const follow = useFollowBottom(end, away);
  const timelineKeys = useMemo(
    () => blocks.filter((block) => Number.isNaN(Number(block.key))).map((block) => block.key),
    [blocks],
  );
  const [seenTimeline, setSeenTimeline] = useState(() => new Set(timelineKeys));
  useEffect(() => {
    if (follow.following)
      setSeenTimeline((previous) =>
        previous.size === timelineKeys.length && timelineKeys.every((key) => previous.has(key))
          ? previous
          : new Set(timelineKeys),
      );
  }, [follow.following, timelineKeys]);
  const { scroller: scrollRef, unfollow, resume, syncBottom } = follow;
  const frameRef = useRef<HTMLDivElement>(null);
  const [quote, setSelectionQuote] = useState<SelectionQuote | null>(null);
  const press = usePress(400);
  useEffect(() => {
    if (!quote) return press.set(false);
    const release = () => {
      if (press.held.current)
        press.later(() => {
          if (!window.getSelection()?.toString().trim()) setSelectionQuote(null);
        });
    };
    const stop = watchPointers(release, ({ target }) => {
      if (!(target instanceof Element && target.closest('.flotilla-quote-float'))) press.set(false);
    });
    return () => {
      stop();
      press.cancel();
    };
  }, [quote, press]);
  useEffect(() => {
    onFollowingChange?.(follow.following && quote === null);
  }, [follow.following, onFollowingChange, quote]);
  React.useLayoutEffect(() => {
    if (hitKey === null) return;
    const scroller = scrollRef.current;
    if (!scroller) return;
    const selector =
      hit?.index === undefined ? '.flotilla-chat-hit' : `[data-chat-index="${hit.index}"]`;
    const target = scroller.querySelector(selector) ?? scroller.querySelector('.flotilla-chat-hit');
    if (!target) return;
    const pause = !away && scroller.scrollHeight > scroller.clientHeight + BOTTOM_EPS_PX;
    if (pause) unfollow();
    target.scrollIntoView({ block: 'center' });
    if (pause && distanceFromEnd(scroller) <= BOTTOM_EPS_PX) resume();
  }, [hitKey, away, hit?.index, scrollRef, unfollow, resume]);
  useEffect(() => {
    if (!onQuote) {
      setSelectionQuote(null);
      return;
    }
    const scroller = scrollRef.current;
    if (!scroller) return;

    let selected = false;
    const clear = () => setSelectionQuote(null);
    const update = () => {
      if (press.held.current) return;
      const frame = frameRef.current;
      if (!frame) return clear();
      const selection = window.getSelection();
      if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
        // Caret changes in the composer also fire selectionchange on document.
        if (selected) {
          selected = false;
          syncBottom();
        }
        return clear();
      }
      if (!scroller.contains(selection.anchorNode)) return clear();
      selected = true;
      const text = selection.toString();
      if (!text.trim()) return clear();

      const range = selection.getRangeAt(0);
      const start = elementOf(range.startContainer);
      if (start?.closest('.flotilla-chat-meta')) return clear();
      const startItem = start?.closest<HTMLElement>('[data-chat-source]');
      if (!startItem || !scroller.contains(startItem)) return clear();

      // Chromium triple-click places endContainer at offset 0 of the following block.
      if (
        range.endOffset > 0 &&
        elementOf(range.endContainer)?.closest('[data-chat-source]') !== startItem
      )
        return clear();

      const rangeRect = range.getBoundingClientRect();
      if (rangeRect.width === 0 && rangeRect.height === 0) return clear();
      const scrollerRect = scroller.getBoundingClientRect();
      if (rangeRect.bottom < scrollerRect.top || rangeRect.top > scrollerRect.bottom) {
        return clear();
      }

      const frameRect = frame.getBoundingClientRect();
      const coarse = window.matchMedia?.('(pointer: coarse)').matches;
      const above = rangeRect.top - frameRect.top - 36;
      const top = Math.max(
        8,
        Math.min(frameRect.height - 36, above >= 8 ? above : rangeRect.bottom - frameRect.top + 8),
      );
      const center = rangeRect.left - frameRect.left + rangeRect.width / 2;
      const left = Math.max(48, Math.min(frameRect.width - 48, center));
      const low = (rangeRect.top + rangeRect.bottom) / 2 - frameRect.top >= frameRect.height * 0.65;
      const dock = coarse ? (low ? 'top' : 'bottom') : undefined;
      const { chatIndex: rawIndex, chatSource: source, chatTs: ts } = startItem.dataset;
      const index = rawIndex !== undefined && /^\d+$/.test(rawIndex) ? Number(rawIndex) : null;
      setSelectionQuote({ text, ts: ts ?? null, source: source ?? null, index, top, left, dock });
    };

    const controller = watchSelection(update, scroller);
    return () => controller.abort();
  }, [onQuote, scrollRef, syncBottom, press]);
  const unseen =
    Math.max(0, follow.unseen - turnsFrom(blocks, follow.seenEnd)) +
    timelineKeys.filter((key) => !seenTimeline.has(key)).length;
  const { position, inner } = hit ?? {};
  const history = useChatHistory(blocks, away, position, follow);
  const visiblePosition =
    position === undefined ? undefined : position - (blocks.length - history.visible.length);
  const latest = () => {
    resume();
    props.onLatest?.();
  };
  return (
    <div className="flotilla-chat-frame" ref={frameRef}>
      <div className="flotilla-chat-scroll" data-following={follow.following} ref={scrollRef}>
        <div className="flotilla-chat-column" ref={follow.content}>
          {props.before}
          {history.start > 0 && (
            <Ant.Button onClick={history.expand}>Show earlier messages</Ant.Button>
          )}
          <ChatBlockList
            blocks={history.visible}
            sessions={sessions}
            position={visiblePosition}
            inner={inner}
          />
          {typeof props.after === 'function' ? props.after(syncBottom) : props.after}
        </div>
      </div>
      {onQuote && quote && (
        <div
          className={
            quote.dock
              ? `flotilla-quote-float flotilla-quote-dock flotilla-quote-dock-${quote.dock}`
              : 'flotilla-quote-float'
          }
          style={quote.dock ? undefined : { top: quote.top, left: quote.left }}
          onPointerDown={() => press.set(true)}
          onTouchStart={() => press.set(true)}
        >
          <Ant.Button
            size="small"
            type="primary"
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => {
              press.set(false);
              const { text, ts, source, index } = quote;
              setSelectionQuote(null);
              window.getSelection()?.removeAllRanges();
              onQuote({ text, ts, source, index });
            }}
          >
            Quote
          </Ant.Button>
        </div>
      )}
      {(away || !follow.following) && (
        <div className="flotilla-chat-jump">
          <Ant.Button
            shape="round"
            type={away ? 'primary' : undefined}
            icon={<ArrowDownOutlined />}
            onClick={away ? latest : follow.jump}
          >
            {away ? 'Back to latest' : unseen ? `${unseen} new` : 'Newest'}
          </Ant.Button>
        </div>
      )}
    </div>
  );
}
