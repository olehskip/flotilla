import { DownOutlined, RightOutlined } from '@ant-design/icons';
import { useState } from 'react';
import { Button, Flex, Tag, Typography } from 'antd';
import { formatTimestamp, useAction } from '#board-ui';
import { Link, sessionPath } from '../../app/router';
import { cancelWatch, type Watch } from './model';

const STATE_COLORS: Partial<Record<Watch['state'], string>> = {
  active: 'processing',
  matched: 'success',
  expired: 'warning',
  failed: 'error',
};

/** Show one watch and offer cancellation while it is active. */
function WatchRow({
  watch,
  showSession = false,
  refresh,
}: {
  watch: Watch;
  showSession?: boolean;
  refresh: () => unknown;
}) {
  const action = useAction();
  const key = `cancel-watch:${watch.id}`;
  return (
    <Flex align="center" justify="space-between" gap={8} wrap>
      <Flex gap={8} align="baseline" wrap>
        {showSession && <Link to={sessionPath(watch.session)}>{watch.session}</Link>}
        <Typography.Text strong>{watch.kind}</Typography.Text>
        <span className="pk-mono pk-text-secondary">{watch.id}</span>
        <Tag color={STATE_COLORS[watch.state]} style={{ margin: 0 }}>
          {watch.state}
        </Tag>
        <span className="pk-text-secondary">
          {watch.fires}/{watch.max_fires} fires
        </span>
        <span className="pk-text-secondary">Deadline {formatTimestamp(watch.deadline)}</span>
      </Flex>
      {watch.state === 'active' && (
        <Button
          size="small"
          aria-label={`Cancel watch ${watch.id}`}
          loading={action.pending(key)}
          onClick={() =>
            void action.run(key, (signal) => cancelWatch(watch.id, signal), {
              name: 'Cancel watch',
              target: watch.id,
              refresh,
            })
          }
        >
          Cancel
        </Button>
      )}
    </Flex>
  );
}

/** Keep active watches visible and disclose recent results on demand. */
export function WatchList({
  watches,
  showSession,
  refresh,
}: {
  watches: Watch[];
  showSession?: boolean;
  refresh: () => unknown;
}) {
  const [expanded, setExpanded] = useState(false);
  const finished = watches.filter((watch) => watch.state !== 'active');
  const Arrow = expanded ? DownOutlined : RightOutlined;
  const row = (watch: Watch) => (
    <WatchRow key={watch.id} watch={watch} showSession={showSession} refresh={refresh} />
  );
  return (
    <Flex vertical gap={8}>
      {watches.filter((watch) => watch.state === 'active').map(row)}
      {finished.length > 0 && (
        <Button
          type="text"
          size="small"
          style={{ alignSelf: 'flex-start' }}
          icon={<Arrow aria-hidden />}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          Finished ({finished.length})
        </Button>
      )}
      {expanded && finished.map(row)}
    </Flex>
  );
}
