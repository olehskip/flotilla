import { ReloadOutlined } from '@ant-design/icons';
import { Button, Flex, Table } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import * as ui from '#board-ui';
import type { ReactNode } from 'react';
import { TokensOverTime } from '../stats/TokensOverTime';
import { Cost } from './cells';
import { Compactions } from './Compactions';
import { formatCost, formatCount, formatDuration, formatTokens } from './format';
import * as model from './model';
type ToolRow = { tool: string; calls: number; seconds: number };
type ModelRow = model.Tokens & { model: string; cost_usd: number | null };
const durations = [
  ['busy', 'Busy'],
  ['model', 'Model'],
  ['tools', 'Tools'],
  ['wall', 'Wall'],
] as const;
const tokenLabels: Record<keyof model.Tokens, string> = {
  input: 'Input',
  output: 'Output',
  cache_write_5m: 'Cache write 5m',
  cache_write_1h: 'Cache write 1h',
  cache_read: 'Cache read',
};

function metric<T>(key: string, title: string, display: (row: T) => ReactNode) {
  return { key, title, align: 'right' as const, render: (_: unknown, row: T) => display(row) };
}
const tool = { key: 'tool', title: 'Tool', dataIndex: 'tool', fixed: 'left' } as const;
const time = metric<{ seconds: number }>('seconds', 'Time', (row) => formatDuration(row.seconds));
const toolColumns: ColumnsType<ToolRow> = [
  tool,
  metric('calls', 'Calls', (row) => formatCount(row.calls)),
  time,
  metric('average', 'Average', (row) => formatDuration(row.calls ? row.seconds / row.calls : 0)),
];
const slowestColumns: ColumnsType<model.ToolCall & { key: string }> = [
  tool,
  time,
  { key: 'at', title: 'Called at', render: (_, row) => ui.orEmpty(ui.formatTimestamp(row.at)) },
];
function mono<K extends string>(key: K, title: string) {
  return {
    key,
    title,
    fixed: 'left' as const,
    render: (_: unknown, row: Record<K, string>) => <span className="pk-mono">{row[key]}</span>,
  };
}
const modelColumns: ColumnsType<ModelRow> = [
  mono('model', 'Model'),
  ...Object.entries(tokenLabels).map(([key, title]) =>
    metric<ModelRow>(key, title, (row) => formatCount(row[key as keyof model.Tokens])),
  ),
  metric('cost', 'Cost', (row) => (
    <Cost usd={row.cost_usd} flatRate={row.model.startsWith('gemini-')} />
  )),
];
const subagentColumns: ColumnsType<model.SubagentUsage> = [
  mono('id', 'Subagent'),
  {
    key: 'description',
    title: 'Task',
    render: (_, { description }) => (
      <div className="pk-truncate" style={{ maxWidth: 320 }} title={description}>
        {description}
      </div>
    ),
  },
  ...durations.map(([key, label]) =>
    metric<model.SubagentUsage>(key, label, (row) => formatDuration(row[`${key}_s`])),
  ),
  metric('tokens', 'Tokens', (row) => formatCount(model.tokenTotal(row.tokens))),
  metric('cost', 'Cost', (row) => <Cost usd={row.cost_usd} />),
];

type Props = {
  name: string;
  usage: ui.Resource<model.SessionUsage>;
  onReload: () => void;
  active: boolean;
};
export function UsageTab({ name, usage, onReload, active }: Props) {
  const { data } = usage;
  const total = data?.total;
  const loading = usage.loading && !data;
  const error = !!usage.error && !data;
  const tools = Object.entries(total?.tools ?? {})
    .map(([tool, stats]) => ({ tool, ...stats }))
    .sort((a, b) => b.seconds - a.seconds);
  const slowest = (total?.slowest ?? []).map((call, index) => ({ ...call, key: String(index) }));
  const byModel = total?.by_model ?? {};
  const models = Object.entries(byModel).map(([model, tokens]) => ({ model, ...tokens }));
  const props = { ...ui.useTableProps(), pagination: false as const, loading };
  function table<T extends object>(
    title: string,
    noun: string,
    rowKey: keyof T & string,
    columns: ColumnsType<T>,
    dataSource: T[],
  ) {
    const count = loading || error ? undefined : { shown: dataSource.length, noun };
    const locale = { emptyText: <ui.TableEmpty {...{ noun, loading, error }} /> };
    return (
      <ui.TableSection {...{ title, count }} headingLevel={3} card={false}>
        <Table<T> {...props} {...{ rowKey, columns, dataSource, locale }} />
      </ui.TableSection>
    );
  }
  const label = `Usage of ${name}`;
  const reload = { icon: <ReloadOutlined />, loading: usage.loading, onClick: onReload };
  const actions = (
    <>
      <ui.LiveStatus mode="snapshot" resource={usage} what={label} />
      <Button {...reload} aria-label="Reload usage">
        Reload
      </Button>
    </>
  );
  return (
    <Flex vertical gap={16}>
      <ui.PageHeading actions={actions}>
        <h3>Session and subagents</h3>
      </ui.PageHeading>
      <ui.ResourceStatus resource={usage} onRetry={onReload} what="usage" />
      <ui.StatGroup label={label} size="small" loading={loading}>
        {durations.map(([key, label]) => (
          <ui.StatCard key={key} label={label} value={total && formatDuration(total[`${key}_s`])} />
        ))}
        <ui.StatCard
          label="Tokens"
          value={total && formatTokens(model.tokenTotal(total.tokens))}
          caption={total && `${formatCount(total.tokens.output)} output`}
        />
        <ui.StatCard
          label="Cost"
          value={total && total.cost_usd !== null ? formatCost(total.cost_usd) : undefined}
          caption={total?.cost_usd === null ? 'a model has no price' : undefined}
        />
      </ui.StatGroup>
      <TokensOverTime session={name} enabled={active} />
      <Compactions name={name} />
      {table('Tools', 'tools', 'tool', toolColumns, tools)}
      {table('Slowest calls', 'calls', 'key', slowestColumns, slowest)}
      {table('Tokens by model', 'models', 'model', modelColumns, models)}
      {table('Subagents', 'subagents', 'id', subagentColumns, data?.subagents ?? [])}
    </Flex>
  );
}
