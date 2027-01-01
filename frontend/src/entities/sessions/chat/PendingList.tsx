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

function promptKey(text: string, images = 0) {
  const prompt = Attachments.splitImageLines(promptText(text));
  return JSON.stringify([promptText(prompt.text), images + prompt.paths.length]);
}
type PendingProps = {
  name: string;
  sessions: ReadonlySet<string>;
  refreshQueue: () => Promise<unknown>;
  onCancelled?: () => void;
};
export type OptimisticSend = {
  id: string;
  text: string;
  images: number;
  after: number | null;
  known: Set<string>;
  started: number;
  sendId?: string;
};
type PendingPage = {
  queue: Model.QueueItem[];
  items: ChatItem[];
  since?: string | null;
  from?: number;
  sending?: OptimisticSend[];
  onSettled?: (ids: Set<string>, after: Map<string, number>) => void;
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
  const now = Board.useNow(CHAT_POLL_MS);
  return { cutoff, expiry: Math.max(now, latest) - 10 * 60_000, localExpiry: now - 10 * 60_000 };
}

function reconcileSends(
  users: { index: number; ts: number; key: string }[],
  queue: Model.QueueItem[],
  sending: OptimisticSend[],
  { cutoff, expiry, localExpiry }: ReturnType<typeof useSendWindow>,
) {
  const local = new Map<string, OptimisticSend>();
  for (const entry of sending) {
    if (entry.sendId) local.set(entry.sendId, entry);
  }
  // The queue may arrive before the POST response identifies its row.
  for (const entry of sending) {
    if (entry.sendId) continue;
    const row = queue.find(
      (item) =>
        !entry.known.has(item.id) &&
        !local.has(item.id) &&
        promptKey(item.text) === promptKey(entry.text, entry.images),
    );
    if (row) local.set(row.id, entry);
  }

  const taken = new Set<number>();
  const settled = new Set<string>();
  const after = new Map<string, number>();
  const matched = new Map<string, number>();
  const queued: Model.QueueItem[] = [];
  const optimistic: OptimisticSend[] = [];
  const handled = new Set<OptimisticSend>();
  function pending(row: Model.QueueItem | undefined, entry?: OptimisticSend) {
    if (row?.state === 'cancelled' || row?.state === 'failed') {
      if (entry) settled.add(entry.id);
      return row.state === 'failed';
    }
    const expired = entry && entry.started < localExpiry;
    if (expired) settled.add(entry.id);
    if (!row && expired) return false;
    const key = entry ? promptKey(entry.text, entry.images) : promptKey(row!.text);
    if (row?.state === 'sent' && row.waiting_behind) {
      const start = matched.get(key);
      if (entry && start !== undefined && (entry.after === null || start > entry.after))
        after.set(entry.id, start);
      return true;
    }
    if (
      row?.state === 'sent' &&
      (!entry || expired) &&
      millis(row.sent_ts) < Math.max(cutoff, expiry)
    )
      return false;
    if (entry && entry.after === null && !row) return true;
    const minTs = row ? millis(row.ts) : -Infinity;
    const user = users.find(
      (item) =>
        !taken.has(item.index) &&
        item.key === key &&
        (entry && entry.after !== null ? item.index >= entry.after : true) &&
        item.ts >= minTs,
    );
    if (!user) {
      // A drained send must not reuse a transcript item already claimed by its predecessor.
      const start = matched.get(key);
      if (entry && start !== undefined && (entry.after === null || start > entry.after))
        after.set(entry.id, start);
      return true;
    }
    taken.add(user.index);
    matched.set(key, user.index + 1);
    if (entry) settled.add(entry.id);
    return false;
  }
  for (const row of queue) {
    const entry = local.get(row.id);
    if (entry) handled.add(entry);
    if (pending(row, entry)) queued.push(row);
  }
  for (const entry of sending) {
    if (handled.has(entry)) continue;
    if (pending(undefined, entry)) optimistic.push(entry);
  }
  return { queued, optimistic, settled, after, local };
}

function SettledSends({
  settled,
  after,
  onSettled,
}: {
  settled: Set<string>;
  after: Map<string, number>;
  onSettled: NonNullable<PendingPage['onSettled']>;
}) {
  React.useEffect(() => onSettled(settled, after), [settled, after, onSettled]);
  return null;
}

export const PendingList = React.memo(function PendingList(page: PendingProps & PendingPage) {
  const {
    name,
    sessions,
    refreshQueue,
    sending = [],
    items,
    queue,
    from = 0,
    since,
    onSettled,
  } = page;
  const sendWindow = useSendWindow(items, queue, from, since);
  const users = React.useMemo(
    () =>
      items.flatMap((item, index) =>
        item.kind === 'user'
          ? [
              {
                index: from + index,
                ts: millis(item.ts),
                key: promptKey(item.text, item.images?.length),
              },
            ]
          : [],
      ),
    [items, from],
  );
  const { queued, optimistic, settled, after, local } = reconcileSends(
    users,
    queue,
    sending,
    sendWindow,
  );
  return [
    (settled.size > 0 || after.size > 0) && onSettled && (
      <SettledSends key="settled" {...{ settled, after, onSettled }} />
    ),
    ...queued.map((entry) => (
      <PendingBubble
        key={entry.id}
        {...{ name, sessions, refreshQueue, entry }}
        onCancelled={() => {
          const send = local.get(entry.id);
          if (send) onSettled?.(new Set([send.id]), new Map());
        }}
      />
    )),
    ...optimistic.map((entry) => (
      <Ant.Flex key={entry.id} vertical align="flex-end" gap={2}>
        <div className="flotilla-chat-user flotilla-chat-pending">
          {Chat.promptBody(
            Attachments.splitImageLines(entry.text),
            sessions,
            undefined,
            entry.images,
          )}
        </div>
        <Ant.Flex gap={8} align="center" wrap justify="flex-end">
          <Ant.Tag color="processing">{entry.sendId ? 'queued' : 'sending'}</Ant.Tag>
        </Ant.Flex>
      </Ant.Flex>
    )),
  ];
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
      cancel = (
        <CancelSend
          name={name}
          id={entry.id}
          refreshQueue={refreshQueue}
          onCancelled={props.onCancelled}
        />
      );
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
  const cancel = async () => {
    const result = await cancelItem(act, name, id, refreshQueue);
    if (result.status === 'ok') props.onCancelled?.();
  };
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
