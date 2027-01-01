import { useSessionResource } from '../sessions/useSessionResource';
import { useRef, useState } from 'react';
import {
  MESSAGES_LIMIT,
  MESSAGES_MAX,
  fetchMessagesAfter,
  mergeMessages,
  type MessageRow,
} from './model';

export const MESSAGES_POLL_MS = 3000;

/**
 * Poll the overdue messages (of one session, of a workspace's sessions, or all), however old
 * (spec D20). `after` cannot name a message that left this list, only give another cursor: an
 * unchanged cursor keeps the loaded list, another one reads the whole list again.
 */
export function useOverdueMessages({
  session,
  workspace,
  enabled,
}: {
  session?: string;
  workspace?: string;
  enabled: boolean;
}) {
  const last = useRef<{ items: MessageRow[]; cursor: string } | null>(null);
  const { resource: overdue, polling } = useSessionResource<MessageRow[]>(
    async (signal) => {
      const read = (after: string) =>
        fetchMessagesAfter(
          { session, workspace, state: 'overdue', limit: MESSAGES_MAX, after },
          signal,
        );
      const known = last.current;
      const page = await read(known?.cursor ?? '');
      if (known && page.cursor === known.cursor) return known.items;
      last.current = known ? await read('') : page;
      return last.current.items;
    },
    { intervalMs: MESSAGES_POLL_MS, timeoutMs: 10_000, enabled },
  );
  return { overdue, polling };
}

/**
 * Poll the messages a table shows (of one session, of a workspace's sessions, or all), and how
 * many are overdue. They are the newest: Load more raises the limit up to the API's max, and
 * `all` reads the max at once, for a search over the loaded messages. The first read takes
 * the newest; each later one only what is new or changed since its cursor, merged in (spec L4).
 * With `onlyOverdue` they are the overdue ones, and the newest are not polled.
 */
export function useMessages({
  session,
  workspace,
  enabled,
  all = false,
  onlyOverdue = false,
}: {
  session?: string;
  workspace?: string;
  enabled: boolean;
  all?: boolean;
  onlyOverdue?: boolean;
}) {
  const [chosen, setLimit] = useState(MESSAGES_LIMIT);
  const limit = all ? MESSAGES_MAX : chosen;
  const cursor = useRef<{ limit: number; value: string } | null>(null);
  const { resource: messages, polling: newest } = useSessionResource<MessageRow[]>(
    async (signal, loaded) => {
      // A new limit starts over from the newest.
      const from = cursor.current?.limit === limit ? cursor.current.value : '';
      const page = await fetchMessagesAfter({ session, workspace, limit, after: from }, signal);
      cursor.current = { limit, value: page.cursor };
      return from && loaded ? mergeMessages(loaded, page.items, limit) : page.items;
    },
    {
      intervalMs: MESSAGES_POLL_MS,
      timeoutMs: 10_000,
      enabled: enabled && !onlyOverdue,
      scope: limit,
    },
  );
  const { overdue, polling } = useOverdueMessages({ session, workspace, enabled });
  const refresh = () => {
    polling.refresh();
    if (!onlyOverdue) newest.refresh();
  };
  const reread = () => {
    refresh();
    return Promise.all([polling.settled(), newest.settled()]);
  };
  return {
    messages: onlyOverdue ? overdue : messages,
    overdue: overdue.data?.length,
    running: onlyOverdue ? polling.running : newest.running,
    refresh,
    reread,
    hasMore:
      !onlyOverdue && !!messages.data && messages.data.length >= limit && limit < MESSAGES_MAX,
    loadMore: () => setLimit((current) => Math.min(current + MESSAGES_LIMIT, MESSAGES_MAX)),
  };
}
