import {
  ResourceTable,
  column,
  tableStatus,
  type ResourceTableProps,
} from '../../ui/ResourceTable';
import { PolledPage } from '../../ui/PolledPage';
import { Card, Flex, Segmented, Tag } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import * as UI from '#board-ui';
import { useMemo } from 'react';
import { useStatsPoll } from './useStatsPoll';
import { useSessionDirectory } from '../sessions/board';
import { Cost, McpStatusTag, formatDurationMs } from '../sessions/cells';
import { formatCost, formatCount, formatDuration, formatTokens } from '../sessions/format';
import { DRIVERS, tokenTotal, type McpCall } from '../sessions/model';
import { Link, sessionPath } from '../../app/router';
import { DailyBars } from './DailyBars';
import { TokensOverTime } from './TokensOverTime';
import {
  STATS_DAYS,
  fetchStats,
  type DriverStats,
  type ModelStats,
  type SessionStats,
  type Stats,
  type ToolStats,
} from './model';
import { usePageActive, useTabQueryUrl } from '../../app/tabs';

const DRIVER_FILTERS = ['all', ...DRIVERS, 'screen'] as const;
type DriverFilter = (typeof DRIVER_FILTERS)[number];
type McpToolStats = NonNullable<Stats['mcp_tools']>[number];

const missing = <UI.EmptyValue />;
const mono = (value: string) => <span className="pk-mono">{value}</span>;
type Timed = DriverStats | SessionStats;
type Usage = Timed | ModelStats;
const cost = column<Usage>('cost', 'Cost', (r) => <Cost usd={r.cost_usd} />, 'right');
const busy = column<Timed>('busy', 'Busy time', (r) => formatDuration(r.busy_s), 'right');
function renderTokens({ tokens }: Usage) {
  const total = tokenTotal(tokens);
  return <span title={`${formatCount(total)} tokens`}>{formatTokens(total)}</span>;
}
const tokens = column('tokens', 'Tokens', renderTokens, 'right');
const mcpRowKey = (row: McpToolStats) => `${row.server}:${row.tool}:${row.source}`;
const mcpRecentRowKey = (row: McpCall, index?: number) =>
  `${row.server}:${row.tool}:${row.ts ?? ''}:${row.session ?? ''}:${index ?? 0}`;
const mcpColumns: ColumnsType<McpToolStats> = [
  { title: 'Server', dataIndex: 'server' },
  { title: 'Tool', dataIndex: 'tool' },
  { title: 'Source', dataIndex: 'source' },
  { title: 'Calls', dataIndex: 'calls', align: 'right' },
];
const toolColumns: ColumnsType<ToolStats> = [
  { key: 'tool', title: 'Tool', dataIndex: 'tool', fixed: 'left' },
  column('calls', 'Calls', (row) => formatCount(row.calls), 'right'),
  column('seconds', 'Time', (row) => formatDuration(row.seconds), 'right'),
];
const modelColumns: ColumnsType<ModelStats> = [
  column('model', 'Model', (row) => mono(row.model), 'left'),
  tokens,
  cost,
];
const driverColumns: ColumnsType<DriverStats> = [
  column('driver', 'Driver', (row) => <Tag>{row.driver}</Tag>, 'left'),
  column('sessions', 'Sessions', (row) => formatCount(row.sessions), 'right'),
  cost,
  busy,
  tokens,
];
const formatBusy = (n: number) => String(+n.toFixed(2));
export function StatsPage() {
  const pageActive = usePageActive();
  const query = UI.useTableQuery({
    defaults: { days: 14, driver: 'all' as DriverFilter },
    url: useTabQueryUrl(),
    validate: {
      days: (value) => (STATS_DAYS as readonly number[]).includes(value),
      driver: (value) => DRIVER_FILTERS.includes(value as DriverFilter),
    },
  });
  const { days, driver } = query.query;
  const driverParam = driver === 'all' ? null : driver;
  const page = useStatsPoll(
    pageActive,
    `${days}|${driver}`,
    () => (signal) => fetchStats(days, signal, driverParam),
  );
  const stats = page.resource;
  const sessions = useSessionDirectory();
  const names = Object.keys(sessions).sort();
  const all = names.join('\n');
  const filtered = names
    .filter((name) => !driverParam || (sessions[name].driver || 'screen') === driverParam)
    .join('\n');
  const filteredSessions = useMemo(() => (filtered ? filtered.split('\n') : []), [filtered]);
  const data = stats.data;
  const status = tableStatus(stats);
  function table<T extends object>(
    title: string,
    noun: string,
    rows: T[] | undefined,
    rowKey: ResourceTableProps<T>['rowKey'],
    columns: ColumnsType<T>,
  ) {
    return (
      <ResourceTable<T> pageSize={20} {...status} {...{ title, noun, rows, rowKey, columns }} />
    );
  }
  const charts = useMemo(() => {
    const daily = data?.days ?? [];
    const days = daily.map((d) => d.day);
    const max = Math.max(0, ...daily.map((d) => d.busy_s));
    const [unit, divisor]: [string, number] =
      max < 120 ? ['s', 1] : max < 7200 ? ['min', 60] : ['h', 3600];
    const label = `Busy time (${unit})`;

    const costs = daily.map((d) => d.cost_usd ?? 0);
    const busyTime = daily.map((d) => d.busy_s / divisor);
    const chart = (
      card: string,
      title: string,
      yLabel: string,
      values: number[],
      format: typeof formatCost,
    ) => ({ card, title, yLabel, values, format, days });
    return [
      chart('Cost per day', 'Cost per day in USD', 'Cost (USD)', costs, formatCost),
      chart('Busy time per day', `${label} per day`, label, busyTime, formatBusy),
    ];
  }, [data?.days]);
  const { recent, bySession } = useMemo(() => {
    const known = new Set(all ? all.split('\n') : []);
    const link = (name: string) =>
      known.has(name) ? <Link to={sessionPath(name)}>{name}</Link> : name;
    const recent: ColumnsType<McpCall> = [
      column(
        'server',
        'Server',
        (row) => (
          <Tag color="geekblue" style={{ margin: 0 }}>
            {row.server}
          </Tag>
        ),
        'left',
      ),
      column('tool', 'Tool', (row) => mono(row.tool)),
      column('source', 'Source', (row) => row.source ?? missing),
      column('session', 'Session', (row) => (row.session ? link(row.session) : missing)),
      column('duration', 'Duration', (r) => formatDurationMs(r.duration_ms) ?? missing, 'right'),
      column('status', 'Status', (row) => <McpStatusTag status={row.status} />),
      column('time', 'Time', (row) => {
        const formatted = UI.formatTimestamp(row.ts);
        return formatted ? <span title={row.ts ?? undefined}>{formatted}</span> : missing;
      }),
    ];
    const bySession: ColumnsType<SessionStats> = [
      column('name', 'Session', (row) => link(row.name), 'left'),
      column('driver', 'Driver', (row) => (row.driver ? <Tag>{row.driver}</Tag> : missing)),
      cost,
      busy,
      tokens,
    ];
    return { recent, bySession };
  }, [all]);

  return (
    <>
      <PolledPage {...page} title="Stats" group="other">
        <UI.FilterBar filtered={query.valueFiltered} onClear={query.reset}>
          <UI.FilterField label="Period">
            <Segmented<number>
              aria-label="Days"
              options={STATS_DAYS.map((value) => ({ value, label: `${value} days` }))}
              value={query.value.days}
              onChange={(value) => query.set({ days: value })}
            />
          </UI.FilterField>
          <UI.FilterField label="Driver">
            <Segmented<DriverFilter>
              aria-label="Driver"
              options={DRIVER_FILTERS.map((value) => ({
                value,
                label: value === 'all' ? 'All drivers' : value,
              }))}
              value={query.value.driver}
              onChange={(value) => query.set({ driver: value })}
            />
          </UI.FilterField>
        </UI.FilterBar>
      </PolledPage>
      <TokensOverTime sessions={filteredSessions} driver={driverParam} enabled={pageActive} />
      <Flex gap={16} wrap>
        {charts.map(({ card, ...chart }) => (
          <Card key={card} size="small" title={card} style={{ flex: '1 1 420px' }} loading={!data}>
            {data && <DailyBars {...chart} />}
          </Card>
        ))}
      </Flex>
      {data?.activity && (
        <Card title="Board activity" size="small">
          <Flex wrap gap={16}>
            {data.activity.map(({ name, count }) => (
              <span key={name}>
                {name} · {formatCount(count)}
              </span>
            ))}
          </Flex>
        </Card>
      )}
      {table('MCP usage, all time', 'MCP tool', data?.mcp_tools, mcpRowKey, mcpColumns)}
      {!!data?.mcp_recent?.length &&
        table('Recent MCP calls', 'MCP call', data.mcp_recent, mcpRecentRowKey, recent)}
      {table('Drivers, all time', 'driver', data?.drivers, 'driver', driverColumns)}
      {table('Sessions, all time', 'session', data?.sessions, 'name', bySession)}
      {table('Tools, all time', 'tool', data?.tools, 'tool', toolColumns)}
      {table('Models, all time', 'model', data?.models, 'model', modelColumns)}
    </>
  );
}
