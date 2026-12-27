import * as Ant from 'antd';
import * as Board from '#board-ui';
import React from 'react';
import * as Chat from '../ChatItems';
import { type ChatItem } from '../chat';
import * as Model from '../model';
import { cancelItem, queueKey } from '../operations';
import * as Attachments from '../attachments';

export const CHAT_POLL_MS = 2000;
const promptText = (text: string) => text.replace(/\r\n?/g, '\n').trim();

function showsSent(item: ChatItem, entry: Model.QueueItem): boolean {
  if (item.kind !== 'user' || item.ts < entry.ts) return false;
  const prompt = Attachments.splitImageLines(promptText(entry.text));
  const text = promptText(prompt.text);
  if (promptText(item.text) !== text) return false;
  return prompt.paths.length ? Boolean(item.images?.length) : text !== '';
}
type PendingProps = {
  name: string;
  sessions: ReadonlySet<string>;
  refreshQueue: () => Promise<unknown>;
};
type PendingPage = {
  queue: Model.QueueItem[];
  items: ChatItem[];
  since?: string | null;
  from?: number;
};
type Send = Model.QueueItem | Model.SubagentSend;
const millis = (ts?: string | null) => {
  const value = ts ? Date.parse(ts) : NaN;
  return Number.isNaN(value) ? -Infinity : value;
};

// Bound the client clock by server timestamps and exclude sends before the loaded page.
export function useSendWindow(items: ChatItem[], queue: Send[], from = 0, since?: string | null) {
  const { cutoff, latest } = React.useMemo(() => {
    const start = millis(since);
    const first = millis(items.find((item) => item.ts)?.ts);
    const cutoff = from > 0 || start === -Infinity ? Math.max(start, first) : start;
    let now = start;
    for (const item of items) now = Math.max(now, millis(item.ts));
    for (const entry of queue) now = Math.max(now, millis(entry.ts), millis(entry.sent_ts));
    return { cutoff, latest: now };
  }, [items, queue, from, since]);
  const now = Math.max(Board.useNow(CHAT_POLL_MS), latest);
  return { cutoff, expiry: now - 10 * 60_000 };
}
function useQueuedSends({ items, queue, from, since }: PendingPage) {
  const { cutoff, expiry } = useSendWindow(items, queue, from, since);
  // Match identical sends one-to-one, including prompts still held by the driver.
  const taken = new Set<number>();
  return queue.filter((entry) => {
    const { state, sent_ts, waiting_behind } = entry;
    if (state === 'cancelled') return false;
    const sent = state === 'sent';
    const stamp = Date.parse(sent_ts ?? '');
    const stale = stamp < cutoff || (sent && stamp < expiry);
    if (stale || state === 'failed') return !sent || !!waiting_behind;
    const index = items.findIndex((item, i) => !taken.has(i) && showsSent(item, entry));
    if (index === -1) return true;
    taken.add(index);
    return sent && !!waiting_behind;
  });
}
export const PendingList = React.memo(function PendingList(page: PendingProps & PendingPage) {
  const { name, sessions, refreshQueue } = page;
  return useQueuedSends(page).map((entry) => (
    <PendingBubble key={entry.id} {...{ name, sessions, refreshQueue, entry }} />
  ));
});

const QUEUE_COLORS: Record<Send['state'], string> = {
  queued: 'default',
  typing: 'processing',
  forwarded: 'processing',
  sent: 'success',
  failed: 'error',
  cancelled: 'default',
};

type BubbleProps =
  (PendingProps & { entry: Model.QueueItem }) | { name: string; entry: Model.SubagentSend };

export function PendingBubble(props: BubbleProps) {
  const { entry, name } = props;
  let body, images, detail, cancel;
  if ('sessions' in props) {
    const { entry, sessions, refreshQueue } = props;
    const prompt = Attachments.splitImageLines(entry.text);
    body = Chat.promptBody(prompt, sessions);
    images = (
      <Attachments.SentImages
        paths={prompt.paths}
        source={(k) => Model.queuedImageUrl(name, entry.id, k)}
      />
    );
    if (entry.state === 'sent' && entry.waiting_behind)
      detail = <WaitingBehind ahead={entry.waiting_behind} />;
    if (entry.state === 'queued')
      cancel = <CancelSend name={name} id={entry.id} refreshQueue={refreshQueue} />;
  } else {
    body = <Chat.CitationBody text={entry.text} />;
    detail = (
      <Ant.Typography.Text type="secondary">
        {props.entry.via === 'hook' ? 'to the agent' : `through ${name}`}
      </Ant.Typography.Text>
    );
  }
  return (
    <Ant.Flex vertical align="flex-end" gap={2}>
      <div className="flotilla-chat-user flotilla-chat-pending">{body}</div>
      {images}
      <Ant.Flex gap={8} align="center" wrap justify="flex-end">
        {entry.reason && <Ant.Typography.Text type="secondary">{entry.reason}</Ant.Typography.Text>}
        {detail}
        <Ant.Tag color={QUEUE_COLORS[entry.state]}>{entry.state}</Ant.Tag>
        {cancel}
      </Ant.Flex>
    </Ant.Flex>
  );
}

function CancelSend(props: Omit<PendingProps, 'sessions'> & { id: string }) {
  const { name, id, refreshQueue } = props;
  const act = Board.useAction();
  const cancel = () => void cancelItem(act, name, id, refreshQueue);
  return (
    <Ant.Button size="small" loading={act.pending(queueKey(name, id))} onClick={cancel}>
      Cancel
    </Ant.Button>
  );
}

function WaitingBehind({ ahead }: { ahead: Model.QueuedInput[] }) {
  const peers = ahead.flatMap((input) => (input.kind === 'peer' && input.ref ? [input.ref] : []));
  const label = (
    <Ant.Typography.Text type="secondary">{Model.waitingBehindLabel(ahead)}</Ant.Typography.Text>
  );
  return peers.length ? (
    <Ant.Tooltip title={`Peer messages ahead: ${peers.join(', ')}`}>{label}</Ant.Tooltip>
  ) : (
    label
  );
}
