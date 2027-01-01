import { useRefresh } from '../sessions/useSessionResource';
import { CaretDownOutlined, CaretRightOutlined } from '@ant-design/icons';
import { Alert, Button, Pagination, Flex, Tag } from 'antd';
import { ResourceStatus } from '#board-ui';
import { useEffect, useMemo, useState } from 'react';
import { usePageActive } from '../../app/tabs';
import { useBoard } from '../sessions/board';
import { SessionLink } from '../sessions/SessionLink';
import { MessageActions } from './actions';
import { isOverdue } from './model';
import { MESSAGES_POLL_MS, useOverdueMessages } from './useMessages';

const firstLine = (text: string) => text.trim().split('\n')[0] ?? '';

type Props = { session?: string; active?: boolean };
const textButton = { type: 'text', size: 'small' } as const;
export function OverdueMessages({ session, active = true }: Props) {
  const { board, refresh } = useBoard();
  const pageActive = usePageActive();
  const sessions = board.data?.sessions ?? {};
  const hasOverdue = session
    ? !!sessions[session]?.attention.includes('overdue')
    : Object.values(sessions).some((item) => item.attention.includes('overdue'));
  const [opened, setOpened] = useState(false);
  const [dismissed, setDismissed] = useState<string | null>(null);
  const [snoozeUntil, setSnoozeUntil] = useState(0);
  useEffect(() => {
    if (!snoozeUntil) return;
    const timer = window.setTimeout(() => setSnoozeUntil(0), Math.max(0, snoozeUntil - Date.now()));
    return () => window.clearTimeout(timer);
  }, [snoozeUntil]);
  const { overdue, polling } = useOverdueMessages({
    session,
    enabled: hasOverdue && pageActive && active,
  });
  const reread = useRefresh(polling, refresh);
  const rows = useMemo(
    () =>
      (overdue.data ?? [])
        .filter(isOverdue)
        .filter((row) => session === undefined || row.to === session),
    [overdue.data, session],
  );
  const signature = useMemo(() => JSON.stringify(rows.map(({ key }) => key)), [rows]);
  const [page, setPage] = useState(1);
  const current = Math.min(page, Math.max(1, Math.ceil(rows.length / 25)));
  if (!hasOverdue || (overdue.data && dismissed === signature) || snoozeUntil) return null;
  if (overdue.data && rows.length === 0) return null;
  const previewStyle = { maxWidth: 'min(420px, 100%)' };
  const names = new Set(Object.keys(sessions));

  const title = !overdue.data
    ? 'Overdue messages'
    : rows.length === 1
      ? '1 overdue message'
      : `${rows.length} overdue messages`;
  const list = opened && (
    <div className="flotilla-overdue-list">
      <Flex vertical gap={8}>
        <ResourceStatus
          resource={overdue}
          intervalMs={MESSAGES_POLL_MS}
          onRetry={polling.refresh}
          what="overdue messages"
        />
        {rows.slice((current - 1) * 25, current * 25).map((row) => (
          <Flex key={row.key} gap={8} align="baseline" justify="space-between" wrap>
            <Flex gap={8} align="baseline" wrap style={{ minWidth: 0 }}>
              <span className="pk-mono">{row.id}</span>
              <span>
                <SessionLink end={row.from} sessions={names} /> →{' '}
                <SessionLink end={row.to} sessions={names} />
              </span>
              <span className="pk-truncate" style={previewStyle} title={row.text}>
                {firstLine(row.text)}
              </span>
              {row.stuck_reason && <Tag>{row.stuck_reason}</Tag>}
            </Flex>
            <MessageActions row={row} size="small" onRefresh={reread} />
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
    </div>
  );

  return (
    <Alert
      type="warning"
      title={
        // Not a description: its padding and large icon would push a phone's message box off screen.
        <Flex vertical gap={4}>
          <Flex gap={4} align="center" wrap>
            <Button
              {...textButton}
              className="flotilla-overdue-toggle"
              aria-expanded={opened}
              icon={opened ? <CaretDownOutlined /> : <CaretRightOutlined />}
              onClick={() => setOpened(!opened)}
            >
              {title}
            </Button>
            <Button {...textButton} onClick={() => setSnoozeUntil(Date.now() + 300_000)}>
              Snooze 5 min
            </Button>
            <Button
              {...textButton}
              disabled={!overdue.data}
              onClick={() => setDismissed(signature)}
            >
              Dismiss
            </Button>
          </Flex>
          {list}
        </Flex>
      }
    />
  );
}
