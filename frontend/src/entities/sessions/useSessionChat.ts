import { useSessionResource } from './useSessionResource';
import { useResource } from '#board-ui';
import { useCallback, useState } from 'react';
import { keepEqual } from '../../api/keepEqual';
import { loadChat, loadChatAt, type ChatPage } from './chat';
import { fetchQueue, type QueueItem } from './model';

/** Where the chat view is when it is away from the newest items (spec J3). */
export type ChatAway = { around: number } | { since: string };

/**
 * A session's conversation and send queue, polled every `intervalMs` while `enabled`, and the
 * page of a search match or jump (`away`), during which the live poll pauses. Used by the
 * session page and by each grid pane.
 */
export function useSessionChat(
  name: string,
  {
    enabled,
    intervalMs,
    driver,
    conversation,
  }: { enabled: boolean; intervalMs: number; driver?: string; conversation?: string | null },
) {
  const [away, setAway] = useState<ChatAway | null>(null);
  const awayChat = useResource<ChatPage>(conversation);
  const [previousConversation, setConversation] = useState(conversation);
  if (previousConversation !== conversation) {
    setConversation(conversation);
    setAway(null);
  }
  const options = { intervalMs, timeoutMs: 30_000, enabled, scope: driver ?? null };
  const { resource: chat, polling } = useSessionResource<ChatPage>(
    (signal, previous) => loadChat(name, previous, signal),
    {
      ...options,
      enabled: enabled && !away,
      identity: conversation,
      scope: JSON.stringify([driver, conversation]),
    },
  );
  // An unchanged queue keeps its array, so the pending list skips the poll.
  const { resource: queue, polling: queuePolling } = useSessionResource<QueueItem[]>(
    async (signal, previous) => {
      const next = keepEqual(previous, await fetchQueue(name, signal));
      if (
        !signal.aborted &&
        previous &&
        next !== previous &&
        previous.some((item) => {
          if (item.state === 'failed' || item.state === 'cancelled') return false;
          const row = next.find((entry) => entry.id === item.id);
          return (
            !row ||
            (row.state === 'sent' &&
              (item.state !== 'sent' || (item.waiting_behind && !row.waiting_behind)))
          );
        })
      )
        polling.hint();
      return next;
    },
    options,
  );
  const { hint: hintChat } = polling;
  const { hint: hintQueue } = queuePolling;
  const refreshAfterSend = useCallback(async () => {
    hintChat();
    hintQueue();
  }, [hintChat, hintQueue]);
  const { load: loadAway } = awayChat;
  const goTo = useCallback(
    (at: ChatAway) => {
      setAway(at);
      void loadAway((signal) => loadChatAt(name, at, signal));
    },
    [name, loadAway],
  );
  const latest = useCallback(() => setAway(null), []);
  return { chat, polling, queue, queuePolling, refreshAfterSend, away, awayChat, goTo, latest };
}

export type SessionChat = ReturnType<typeof useSessionChat>;
