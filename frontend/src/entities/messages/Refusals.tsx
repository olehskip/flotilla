import { useMemo, useState } from 'react';
import { keepEqual } from '../../api/keepEqual';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { CheckOutlined } from '@ant-design/icons';
import { Alert, Button, Pagination, Flex } from 'antd';
import { ResourceStatus, formatTimestamp, useAction } from '#board-ui';
import { useBoard } from '../sessions/board';
import { SessionLink } from '../sessions/SessionLink';
import { MESSAGES_MAX, fetchMessages, markSeen, unseenRefusals } from './model';
import { MESSAGES_POLL_MS } from './useMessages';
import { usePageActive } from '../../app/tabs';

const seenKey = (id: string) => `seen:${id}`;

/**
 * The refusals the user has not seen yet, at the top of the Sessions tab, each with Seen (spec
 * M7). The messages are read only while a session's attention says `refused`.
 */
export function UnseenRefusals() {
  const { board, refresh } = useBoard();
  const pageActive = usePageActive();
  const act = useAction();
  const sessions = board.data?.sessions ?? {};
  const refusing = Object.values(sessions).some((session) => session.attention.includes('refused'));
  const { resource: messages, polling } = useSessionResource<
    Awaited<ReturnType<typeof fetchMessages>>
  >(
    async (signal, previous) =>
      keepEqual(previous, await fetchMessages({ state: 'refused', limit: MESSAGES_MAX }, signal)),
    { intervalMs: MESSAGES_POLL_MS, timeoutMs: 10_000, enabled: refusing && pageActive },
  );
  const reread = useRefresh(polling, refresh);
  const rows = useMemo(() => unseenRefusals(messages.data ?? []), [messages.data]);
  const [page, setPage] = useState(1);
  const current = Math.min(page, Math.max(1, Math.ceil(rows.length / 25)));
  if (!refusing || (messages.data && !messages.error && rows.length === 0)) return null;
  const names = new Set(Object.keys(sessions));

  return (
    <Alert
      type="warning"
      showIcon
      title={
        !messages.data || rows.length === 0
          ? 'Refused requests'
          : rows.length === 1
            ? '1 request was refused'
            : `${rows.length} requests were refused`
      }
      description={
        <Flex vertical gap={8}>
          <ResourceStatus
            resource={messages}
            intervalMs={MESSAGES_POLL_MS}
            onRetry={polling.refresh}
            what="refusals"
          />
          {rows.slice((current - 1) * 25, current * 25).map((row) => (
            <Flex key={row.key} gap={8} align="baseline" wrap>
              <span className="pk-text-secondary">{formatTimestamp(row.sent)}</span>
              <span>
                <SessionLink end={row.from} sessions={names} /> refused a request from{' '}
                <SessionLink end={row.to} sessions={names} />: {row.text}
              </span>
              <Button
                size="small"
                icon={<CheckOutlined />}
                loading={act.pending(seenKey(row.id))}
                onClick={() =>
                  void act.run(seenKey(row.id), (signal) => markSeen(row.id, signal), {
                    name: 'Mark seen',
                    target: `the refusal by ${row.from}`,
                    timeoutMs: 15_000,
                    success: null,
                    refresh: reread,
                  })
                }
              >
                Seen
              </Button>
            </Flex>
          ))}
          {rows.length > 25 && (
            <Pagination
              current={current}
              pageSize={25}
              total={rows.length}
              showSizeChanger={false}
              responsive
              onChange={setPage}
            />
          )}
        </Flex>
      }
    />
  );
}
