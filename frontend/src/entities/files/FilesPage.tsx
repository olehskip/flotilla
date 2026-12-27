import { keepEqual } from '../../api/keepEqual';
import { pageStatus } from '../messages/pageStatus';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { Button, Flex, Grid, Table, Tag, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import * as UI from '#board-ui';
import { memo, useMemo, useState, type ReactNode } from 'react';
import { getJSON, postJSON } from '../../api/http';
import { Link, sessionPath } from '../../app/router';
import { usePageActive } from '../../app/tabs';
import { formatBytes, formatClock } from '../processes/model';
import { useBoard } from '../sessions/board';

const intervalMs = 5000;
const statuses = { present: 'Present', gone: 'Gone', unavailable: 'Unavailable' };
const sources = {
  process: 'Process',
  tracked_run: 'Tracked run',
  detached_log: 'Detached job log',
};
type Evidence = {
  directory: string;
  mentioned_ts: string;
  job_started_ts: string;
  job_last_seen_ts: string;
  job_source: keyof typeof sources;
};
type ObservedFile = {
  key: string;
  path: string;
  session: string;
  size_bytes: number;
  written_ts: string;
  status: keyof typeof statuses;
  pinged_ts: string | null;
} & ({ confidence: 'confirmed'; evidence: null } | { confidence: 'likely'; evidence: Evidence });
type Files = {
  sampled_ts: string | null;
  scanning: boolean;
  ping_seconds: number;
  items: ObservedFile[];
  volumes: { path: string; total_bytes: number; free_bytes: number }[];
};

function filePath({ confidence, path, evidence }: ObservedFile) {
  return (
    <Flex vertical gap={4}>
      <Flex gap={6} align="start" wrap="wrap">
        {confidence === 'likely' && <Tag>Likely</Tag>}
        <span className="pk-mono pk-break">{path}</span>
      </Flex>
      {evidence && (
        <div className="pk-text-secondary pk-break">
          <div>
            Directory <span className="pk-mono">{evidence.directory}</span>, mentioned{' '}
            {UI.formatTimestamp(evidence.mentioned_ts)}
          </div>
          <div>
            {sources[evidence.job_source]} activity from{' '}
            {UI.formatTimestamp(evidence.job_started_ts)} to{' '}
            {UI.formatTimestamp(evidence.job_last_seen_ts)}
          </div>
        </div>
      )}
    </Flex>
  );
}

type PingProps = { file: ObservedFile; refresh: () => Promise<unknown>; seconds: number };
const PingFile = memo(function PingFile({ file, refresh, seconds }: PingProps) {
  const [localPing, setLocalPing] = useState(0);
  const pinged = Math.max(localPing, file.pinged_ts ? Date.parse(file.pinged_ts) : 0);
  const cooldown = UI.useNow(1000) < pinged + seconds * 1000;
  return <PingAction {...{ file, refresh, pinged, cooldown, setLocalPing }} />;
});
const PingAction = memo(function PingAction({
  file,
  refresh,
  pinged,
  cooldown,
  setLocalPing,
}: Pick<PingProps, 'file' | 'refresh'> & {
  pinged: number;
  cooldown: boolean;
  setLocalPing: (time: number) => void;
}) {
  const action = UI.useAction();
  const key = `ping-file:${file.key}`;
  const error = action.error(key);
  const alert = { type: 'danger', role: 'alert', className: 'pk-break' } as const;
  const hint = 'Ask the session whether it recognizes this file';
  const label = cooldown ? undefined : `Ping ${file.session} about ${file.path}`;
  const title = file.confidence === 'likely' ? hint : undefined;
  const button = { disabled: cooldown, loading: action.pending(key), onClick: ping };

  async function ping() {
    const outcome = await action.run(
      key,
      (signal) => postJSON<{ id: string }>('/api/files/ping', { key: file.key }, signal),
      { name: 'Ping', success: null, inlineError: true },
    );
    if (outcome.status === 'ok') {
      setLocalPing(Date.now());
      await refresh();
    }
  }

  return (
    <Flex vertical align="start" gap={4}>
      <Button size="small" aria-label={label} title={title} {...button}>
        {cooldown ? `Pinged ${formatClock(pinged)}` : 'Ping'}
      </Button>
      {error && <Typography.Text {...alert}>{error}</Typography.Text>}
    </Flex>
  );
});

type Render = (file: ObservedFile) => ReactNode;
const session: Render = ({ session }) => <Link to={sessionPath(session)}>{session}</Link>;
const status: Render = (file) => <Tag>{statuses[file.status]}</Tag>;

function fileColumns(wide: boolean, ping: Render): ColumnsType<ObservedFile> {
  const mobile: Render = (file) => (
    <Flex vertical gap={6}>
      {filePath(file)}
      <Flex gap={8} wrap="wrap" align="center">
        {session(file)}
        <span>{formatBytes(file.size_bytes)}</span>
        {status(file)}
      </Flex>
      <div className="pk-text-secondary">Last written {UI.formatTimestamp(file.written_ts)}</div>
      {ping(file)}
    </Flex>
  );
  const column = (title: string, render: Render, width?: number) => ({
    title,
    key: title.toLowerCase(),
    width,
    render: (_: unknown, file: ObservedFile) => render(file),
  });
  if (!wide) return [column('File', mobile)];
  return [
    column('Path', filePath),
    { title: 'Size', dataIndex: 'size_bytes', width: 84, align: 'right', render: formatBytes },
    column('Session', (file) => <span className="pk-break">{session(file)}</span>, 128),
    { title: 'Last written', dataIndex: 'written_ts', width: 160, render: UI.formatTimestamp },
    { title: 'Status', dataIndex: 'status', width: 116, render: (_, file) => status(file) },
    column('Action', ping, 124),
  ];
}

const FileTable = memo(function FileTable({
  items,
  wide,
  seconds,
  sdkNames,
  refresh,
  empty,
  loading,
  error,
}: {
  items?: ObservedFile[];
  wide: boolean;
  seconds: number;
  sdkNames: string;
  refresh: PingProps['refresh'];
  empty: string;
  loading: boolean;
  error: boolean;
}) {
  const columns = useMemo(() => {
    const sdk = new Set(sdkNames.split('\n'));
    const columns = fileColumns(wide, (file) =>
      file.status === 'present' && sdk.has(file.session) ? (
        <PingFile key={file.key} file={file} refresh={refresh} seconds={seconds} />
      ) : null,
    );
    for (const column of columns) {
      if (wide && column.key !== 'action') column.shouldCellUpdate = (next, prev) => next !== prev;
    }
    return columns;
  }, [wide, seconds, sdkNames, refresh]);
  const emptyText = <UI.TableEmpty noun="files" {...{ empty, loading, error }} />;
  return (
    <Table
      {...UI.useTableProps()}
      scroll={undefined}
      tableLayout="fixed"
      rowKey="key"
      columns={columns}
      dataSource={items}
      loading={loading}
      locale={{ emptyText }}
      pagination={{
        pageSize: 25,
        showSizeChanger: false,
        hideOnSinglePage: true,
        responsive: true,
      }}
    />
  );
});

export function FilesPage() {
  const active = usePageActive();
  const wide = Grid.useBreakpoint().md;
  const { board } = useBoard();
  const { resource, polling } = useSessionResource<Files>(
    async (signal, previous) => keepEqual(previous, await getJSON<Files>('/api/files', signal)),
    { intervalMs, timeoutMs: 10_000, enabled: active },
  );
  const { data } = resource;
  const { heading, status } = pageStatus('Files', { resource, intervalMs }, polling, 'resources');
  const refresh = useRefresh(polling);
  const sdkNames = useMemo(
    () =>
      Object.entries(board.data?.sessions ?? {})
        .filter(([, session]) => session.kind === 'sdk')
        .map(([name]) => name)
        .join('\n'),
    [board.data?.sessions],
  );
  const noun: [string, string] = ['file', 'files'];
  const count = data?.sampled_ts && !data.scanning ? { shown: data.items.length, noun } : undefined;
  const idle = data?.sampled_ts ? 'No large files found' : 'Waiting for the first sample';
  const empty = data?.scanning ? 'Scanning…' : idle;
  return (
    <>
      {heading}
      {status}
      {!!data?.volumes.length && (
        <UI.StatGroup label="Volume space">
          {data.volumes.map(({ path, free_bytes, total_bytes }) => (
            <UI.StatCard
              key={path}
              label={<span className="pk-mono pk-break">{path}</span>}
              value={`${formatBytes(free_bytes)} free`}
              caption={`of ${formatBytes(total_bytes)}`}
            />
          ))}
        </UI.StatGroup>
      )}
      <UI.TableSection count={count}>
        <FileTable
          items={data?.items}
          wide={!!wide}
          seconds={data?.ping_seconds ?? 0}
          {...{ sdkNames, refresh, empty }}
          loading={resource.loading && !data}
          error={!!resource.error && !data}
        />
      </UI.TableSection>
    </>
  );
}
