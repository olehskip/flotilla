import { PolledPage, usePolledResource } from '../../ui/PolledPage';
import { Flex } from 'antd';
import { TableSection } from '#board-ui';
import { usePageActive } from '../../app/tabs';
import { WatchList } from './WatchList';
import { fetchWatches } from './model';

const WATCH_POLL_MS = 3000;

/** List serve-managed watches across sessions. */
export function WatchesPage() {
  const page = usePolledResource(fetchWatches, WATCH_POLL_MS, usePageActive());
  const { resource: watches, polling } = page;
  return (
    <>
      <PolledPage {...page} title="Watches" group="resources" statusOnly />
      <TableSection>
        <Flex vertical gap={12} style={{ padding: 12 }}>
          {!!watches.data?.length && (
            <WatchList watches={watches.data} showSession refresh={polling.refresh} />
          )}
          {watches.data?.length === 0 && <span className="pk-text-secondary">No watches</span>}
        </Flex>
      </TableSection>
    </>
  );
}
