import { memo } from 'react';
import { useStableCallback } from '../../ui/useStableCallback';
import { CloseOutlined, SendOutlined } from '@ant-design/icons';
import { Button, Flex } from 'antd';
import { useAction } from '#board-ui';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { useNotify } from '../notify/NotifyProvider';
import { useBoard } from '../sessions/board';
import type { Session } from '../sessions/model';
import { closeMessage, deliverMessage, type FlotillaMessage } from './model';

const deliverKey = (id: string) => `deliver:${id}`;
const closeKey = (id: string) => `close:${id}`;

/** Why Deliver again cannot run on the receiver right now, or null when allowed. */
export function deliverBlocker(
  to: string,
  sessions: Record<string, Session> | undefined,
): string | null {
  if (!sessions) return null;
  const session = sessions[to];
  if (!session) return `${to} was removed from the board`;
  if (!session.running && !session.reloading && !session.hibernated && !session.waking) {
    return `${to} is not running`;
  }
  if (session.kind === 'screen') {
    return `${to} is a legacy inactive session`;
  }
  return null;
}

/** Routine user actions (Deliver again, Close) on an open or overdue flotilla message. */
export function MessageActions({
  row,
  size,
  onRefresh,
}: {
  row: FlotillaMessage;
  size?: 'small' | 'middle';
  onRefresh?: () => Promise<unknown>;
}) {
  const { board, refresh: refreshBoard } = useBoard();
  const { refreshMessages } = useNotify();
  const blocker = deliverBlocker(row.to, board.data?.sessions);
  const reread = useStableCallback(() =>
    Promise.all([refreshBoard(), refreshMessages(), onRefresh?.()]),
  );
  if (row.state !== 'open' && row.state !== 'overdue') return null;
  return <ActionButtons {...{ row, size, blocker, reread }} />;
}

const ActionButtons = memo(function ActionButtons({
  row,
  size,
  blocker,
  reread,
}: {
  row: FlotillaMessage;
  size?: 'small' | 'middle';
  blocker: string | null;
  reread: () => Promise<unknown>;
}) {
  const act = useAction();

  const dKey = deliverKey(row.id);
  const cKey = closeKey(row.id);
  const deliverLoading = act.pending(dKey);
  const closeLoading = act.pending(cKey);

  const deliverBtn = (
    <Button
      size={size}
      icon={<SendOutlined />}
      disabled={!!blocker && !deliverLoading}
      loading={deliverLoading}
      onClick={() =>
        void act.run(dKey, (signal) => deliverMessage(row.id, signal), {
          name: 'Deliver again',
          target: `${row.id} to ${row.to}`,
          timeoutMs: 15_000,
          success: (reply) =>
            reply.delivery === 'queued'
              ? `Queued ${row.id} for ${row.to}`
              : `Delivered ${row.id} to ${row.to}`,
          refresh: reread,
        })
      }
    >
      Deliver again
    </Button>
  );

  return (
    <Flex gap={6} wrap align="center">
      {blocker ? <HoverTooltip title={blocker}>{deliverBtn}</HoverTooltip> : deliverBtn}
      <Button
        size={size}
        icon={<CloseOutlined />}
        loading={closeLoading}
        onClick={() =>
          void act.run(cKey, (signal) => closeMessage(row.id, signal), {
            name: 'Close message',
            target: `${row.id} (${row.from} → ${row.to})`,
            timeoutMs: 15_000,
            success: `Closed ${row.id}`,
            refresh: reread,
          })
        }
      >
        Close
      </Button>
    </Flex>
  );
});
