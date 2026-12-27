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
  { enabled, intervalMs, driver }: { enabled: boolean; intervalMs: number; driver?: string },
) {
  const [away, setAway] = useState<ChatAway | null>(null);
  const awayChat = useResource<ChatPage>();
  const options = { intervalMs, timeoutMs: 10000, enabled, scope: driver ?? null };
  const { resource: chat, polling } = useSessionResource<ChatPage>(
    (signal, previous) => loadChat(name, previous, signal),
    { ...options, enabled: enabled && !away },
  );
  // An unchanged queue keeps its array, so the pending list skips the poll.
  const { resource: queue, polling: queuePolling } = useSessionResource<QueueItem[]>(
    async (signal, previous) => keepEqual(previous, await fetchQueue(name, signal)),
    options,
  );
  const { load: loadAway } = awayChat;
  const goTo = useCallback(
    (at: ChatAway) => {
      setAway(at);
      void loadAway((signal) => loadChatAt(name, at, signal));
    },
    [name, loadAway],
  );
  const latest = useCallback(() => setAway(null), []);
  return { chat, polling, queue, queuePolling, away, awayChat, goTo, latest };
}

export type SessionChat = ReturnType<typeof useSessionChat>;
