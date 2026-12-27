import { column, ResourceTable, tableStatus } from '../../ui/ResourceTable';
import { PolledPage, usePolledResource } from '../../ui/PolledPage';
import { SyncOutlined } from '@ant-design/icons';
import { Alert, Button, Descriptions, Flex, Tag, type TableColumnsType } from 'antd';
import * as ui from '#board-ui';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { useBoard } from '../sessions/board';
import { formatElapsed } from '../sessions/format';
import { boardRows } from '../sessions/model';
import { fetchHarness, type HarnessInfo, type ReloadResult } from './model';
import { RELOAD_STALE_KEY, reloadAllStale, useLastReloadResults } from './operations';
import { usePageActive } from '../../app/tabs';

const intervalMs = 10_000;
type Version = HarnessInfo['versions'][number] & { current: boolean };
const mono = (value: string) => <span className="pk-mono">{value}</span>;
const versionColumns: TableColumnsType<Version> = [
  column('ts', 'Logged', (row) => ui.orEmpty(ui.formatTimestamp(row.ts)), 'left'),
  column('sha1', 'SHA-1', (row) => (
    <Flex gap={8} align="center">
      {mono(row.sha1)}
      {row.current && <Tag color="success">current</Tag>}
    </Flex>
  )),
];
const resultColumns: TableColumnsType<ReloadResult> = [
  { key: 'name', title: 'Session', fixed: 'left', dataIndex: 'name' },
  column('ok', 'Result', (row) =>
    row.ok ? <Tag color="success">reloaded</Tag> : <Tag color="error">failed</Tag>,
  ),
  { key: 'message', title: 'Message', dataIndex: 'message' },
];

function details({ path, changed, sha1 }: HarnessInfo, now: number) {
  if (path === null) {
    const description = (
      <>
        Set {mono('FLOTILLA_HARNESS')} to track a shared instructions file or directory and detect
        stale sessions.
      </>
    );
    return (
      <Alert type="info" showIcon title="No harness file configured" description={description} />
    );
  }
  const ts = changed ? Date.parse(changed) : null;
  const lastChange =
    ts === null ? (
      <ui.EmptyValue>the file does not exist</ui.EmptyValue>
    ) : (
      `${ui.formatTimestamp(ts)} (${formatElapsed((now - ts) / 1000)} ago)`
    );
  const file = <span className="pk-mono pk-break">{path}</span>;
  const items = [
    { key: 'path', label: 'File', children: file },
    { key: 'changed', label: 'Last change', children: lastChange },
    { key: 'sha1', label: 'SHA-1', children: sha1 ? mono(sha1) : <ui.EmptyValue /> },
  ];
  return <Descriptions bordered size="small" column={1} items={items} />;
}

export function HarnessPage() {
  const page = usePolledResource(fetchHarness, intervalMs, usePageActive());
  const { resource, polling } = page;
  const confirm = ui.useConfirmAction();

  const now = ui.useNow(30_000);
  const { board, refresh: refreshBoard } = useBoard();
  const results = useLastReloadResults();
  const { data } = resource;
  const sessions = board.data ? boardRows(board.data) : [];
  const eligible = sessions
    .filter((row) => row.running && row.status === 'idle' && row.harness.state === 'stale')
    .map((row) => row.name);
  const versions = (data?.versions ?? []).map((row) => ({
    ...row,
    current: !!data?.sha1 && row.sha1 === data.sha1,
  }));
  const refresh = () => {
    polling.refresh();
    return Promise.all([polling.settled(), refreshBoard()]);
  };
  const status = tableStatus(resource);
  const pending = confirm.pending(RELOAD_STALE_KEY);

  const reload = () => void reloadAllStale(confirm, eligible, refresh);
  const reloadProps = { disabled: !eligible.length && !pending, loading: pending, onClick: reload };
  const reloadButton = (
    <HoverTooltip title={eligible.length ? null : 'No idle, running session is stale'}>
      <Button icon={<SyncOutlined />} {...reloadProps}>
        Reload all stale
      </Button>
    </HoverTooltip>
  );
  const counts = data?.sessions;
  return (
    <>
      <PolledPage {...page} title="Harness" beforeRefresh={reloadButton} />
      <ui.StatGroup label="Sessions per harness state" loading={status.loading}>
        <ui.StatCard label="Current" value={counts?.current} />
        <ui.StatCard
          label="Stale"
          value={counts?.stale}
          caption="including reloaded ones waiting for their next prompt"
          tone={counts?.stale ? 'warning' : 'neutral'}
        />
        <ui.StatCard label="Unknown" value={counts?.unknown} />
      </ui.StatGroup>
      {data && details(data, now)}
      {results && (
        <ResourceTable
          title="Last reload of stale sessions"
          noun="session"
          emptyMessage="No session needed a reload."
          rows={results}
          rowKey="name"
          columns={resultColumns}
        />
      )}
      <ResourceTable
        title="Versions"
        noun="version"
        emptyMessage="No version logged yet."
        rows={versions}
        rowKey={(row) => `${row.ts}|${row.sha1}`}
        columns={versionColumns}
        {...status}
      />
    </>
  );
}
