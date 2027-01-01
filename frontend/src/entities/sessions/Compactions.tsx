import { useResourceTable } from './sessionCells';
import { ReloadOutlined } from '@ant-design/icons';
import { Button, Table, Tag } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  LiveStatus,
  ResourceStatus,
  TableSection,
  formatTimestamp,
  orEmpty,
  useResource,
} from '#board-ui';
import { useEffect } from 'react';
import { formatCount, formatDuration } from './format';
import { fetchCompactions, type Compaction } from './model';

const columns: ColumnsType<Compaction> = [
  { key: 'ts', title: 'When', fixed: 'left', render: (_, row) => orEmpty(formatTimestamp(row.ts)) },
  {
    key: 'trigger',
    title: 'Trigger',
    render: (_, row) => (
      <Tag>{(row.auto ?? row.trigger === 'auto') ? 'Auto-compacted' : 'Compacted'}</Tag>
    ),
  },
  ...(['pre_tokens', 'post_tokens'] as const).map((key) => ({
    key,
    title: key === 'pre_tokens' ? 'Tokens before' : 'Tokens after',
    align: 'right' as const,
    render: (_: unknown, row: Compaction) =>
      row[key] == null ? orEmpty(null) : formatCount(row[key]),
  })),
  {
    key: 'duration',
    title: 'Took',
    align: 'right',
    render: (_, row) =>
      row.duration_ms == null ? orEmpty(null) : formatDuration(row.duration_ms / 1000),
  },
];

/** The session's compactions, oldest first, on its Usage tab (spec Z3); a snapshot with Reload. */
export function Compactions({ name }: { name: string }) {
  const compactions = useResource<Compaction[]>();
  const tableProps = useResourceTable(
    compactions,
    'compactions',
    'The conversation was never compacted.',
  );
  const load = () => compactions.load((signal) => fetchCompactions(name, signal));
  useEffect(() => {
    void compactions.load((signal) => fetchCompactions(name, signal));
    // A snapshot: read once when the tab shows, then by Reload.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name]);
  const rows = compactions.data ?? [];
  return (
    <TableSection
      title="Compactions"
      headingLevel={3}
      count={compactions.data && { shown: rows.length, noun: ['compaction', 'compactions'] }}
      extra={
        <>
          <LiveStatus mode="snapshot" resource={compactions} what={`Compactions of ${name}`} />
          <Button
            icon={<ReloadOutlined />}
            aria-label="Reload compactions"
            loading={compactions.loading}
            onClick={() => void load()}
          >
            Reload
          </Button>
        </>
      }
      status={<ResourceStatus resource={compactions} onRetry={load} what="compactions" />}
    >
      <Table<Compaction> {...tableProps} rowKey="ts" columns={columns} dataSource={rows} />
    </TableSection>
  );
}
