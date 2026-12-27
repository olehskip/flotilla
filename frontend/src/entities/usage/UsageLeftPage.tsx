import { column } from '../../ui/ResourceTable';
import { PolledPage } from '../../ui/PolledPage';
import * as Ant from 'antd';
import * as Board from '#board-ui';
import { useState } from 'react';
import { Link, sessionPath } from '../../app/router';
import { useBoard } from '../sessions/board';
import { formatElapsed } from '../sessions/format';
import { can } from '../sessions/model';
import { USAGE_LEFT_POLL_MS, useUsageLeft } from './provider';
import * as usageModel from './model';
import { UtilizationChart } from './UtilizationChart';

const { Flex, Card, Empty, Typography, Alert, Segmented, Progress, Tag } = Ant;
const { EmptyValue, formatTimestamp, orEmpty, useNow } = Board;
const { limitName, toMs, compareLimitTypes } = usageModel;
const ranges = [
  { value: 'day', label: '24 hours', days: 1 },
  { value: 'week', label: '7 days', days: 7 },
];
const statuses = {
  allowed: { color: 'success', label: 'allowed', bar: 'colorPrimary' },
  allowed_warning: { color: 'warning', label: 'warning', bar: 'colorWarning' },
  rejected: { color: 'error', label: 'rejected', bar: 'colorError' },
} as const;

function Countdown({ at }: { at: number | null }) {
  const now = useNow(1000);
  if (at === null) return <EmptyValue>reset time unknown</EmptyValue>;
  const when = formatTimestamp(at)?.slice(0, 16);
  if (at <= now) return <span className="pk-text-secondary">reset at {when}; no newer report</span>;
  return (
    <span className="flotilla-chart-ticks">
      resets in {formatElapsed((at - now) / 1000)}{' '}
      <span className="pk-text-secondary">(at {when})</span>
    </span>
  );
}

function sessionName(name: string | null) {
  return name ? <Link to={sessionPath(name)}>{name}</Link> : <EmptyValue>unknown</EmptyValue>;
}

function LimitBar({ limit, now }: { limit: usageModel.RateLimit; now: number }) {
  const { token } = Ant.theme.useToken();
  const { status, utilization, source_session, updated, checked, type, resets_at } =
    usageModel.effectiveLimit(limit, now);
  const changedAt = updated === null ? null : Date.parse(updated);
  const checkedAt = checked === null ? null : Date.parse(checked);
  const ago = (time: number) => formatElapsed((now - time) / 1000) + ' ago';
  const tag = status && statuses[status];
  const percent = Math.round((utilization ?? 0) * 100);
  const format = () => (utilization === null ? 'n/a' : `${percent}%`);
  const progress = { percent, format, strokeColor: token[tag?.bar ?? 'colorPrimary'] };
  const name = limitName(type);
  return (
    <Flex vertical gap={2}>
      <Flex gap={8} align="center" wrap>
        <strong style={{ minWidth: 140 }}>{name}</strong>
        <div style={{ flex: '1 1 200px', minWidth: 160, maxWidth: 520 }}>
          <Progress aria-label={`${name} used`} {...progress} status="normal" />
        </div>
        {status && <Tag color={tag?.color}>{tag?.label}</Tag>}
      </Flex>
      <Flex gap={12} wrap className="pk-text-secondary">
        <Countdown at={toMs(resets_at)} />
        {changedAt !== null && (
          <span>
            changed {ago(changedAt)}
            {source_session && <> by {sessionName(source_session)}</>}
          </span>
        )}
        {checkedAt !== null && (changedAt === null || checkedAt > changedAt) && (
          <span>checked {ago(checkedAt)}</span>
        )}
      </Flex>
    </Flex>
  );
}

const timestamp = (at: string | number) => orEmpty(formatTimestamp(at));
function LastRejection({ rejection }: { rejection?: usageModel.Rejection | null }) {
  if (!rejection)
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No rejection logged" />;
  const { type, ts, resets_at, session } = rejection;
  const items = [
    { key: 'type', label: 'Limit', children: limitName(type) },
    { key: 'ts', label: 'When', children: timestamp(ts) },
    { key: 'resets', label: 'Resets', children: <Countdown at={toMs(resets_at)} /> },
    { key: 'session', label: 'Session', children: sessionName(session) },
  ];
  return <Ant.Descriptions size="small" column={{ xs: 1, md: 2 }} items={items} />;
}

function Rejections({ points }: { points: usageModel.UsagePoint[] }) {
  const tableProps = Board.useTableProps();
  const rows = points
    .filter((point) => point.status === 'rejected')
    .sort((a, b) => b.ts.localeCompare(a.ts))
    .map((point, index) => ({ ...point, key: `${point.ts}-${point.type}-${index}` }));
  const resets = (at: number | null) =>
    at === null ? <EmptyValue>unknown</EmptyValue> : timestamp(at);
  const columns: Ant.TableColumnsType<(typeof rows)[number]> = [
    column('ts', 'When', (row) => timestamp(row.ts), 'left'),
    column('type', 'Limit', (row) => limitName(row.type)),
    column('resets', 'Resets at', (row) => resets(toMs(row.resets_at))),
    column('session', 'Session', (row) => sessionName(row.session)),
  ];
  const count = { shown: rows.length, noun: 'rejections' };
  const locale = { emptyText: 'No rejection in the last 7 days' };
  const table = { ...tableProps, columns, locale, dataSource: rows };
  return (
    <Board.TableSection title="Rejections in the last 7 days" count={count}>
      <Ant.Table {...table} rowKey="key" pagination={false} />
    </Board.TableSection>
  );
}

function provider(type: string) {
  if (type.startsWith('agy_')) return 'Antigravity';
  return type.startsWith('codex_') ? 'Codex' : 'Claude';
}

export function UsageLeftPage() {
  const { usage, polling } = useUsageLeft();

  const { board } = useBoard();
  const now = useNow(30_000);
  const [range, setRange] = useState('week');
  const { days, label } = ranges.find((option) => option.value === range)!;
  const { data } = usage;
  const sessions = Object.entries(board.data?.sessions ?? {}).filter(
    ([, session]) => session.running,
  );
  const silent = sessions
    .filter(([, session]) => !can(session, 'usage_left'))
    .map(([name, session]) => `${name} [${session.driver ?? 'screen'}]`);
  const reporting = !board.data || silent.length < sessions.length;
  const note = silent.length
    ? ` Running without limit reporting (${silent.join(', ')}): its driver does not report plan rate limits.`
    : '';
  const limits = usageModel.visibleUsageLimits(data?.limits ?? [], now);
  const sorted = [...limits].sort((a, b) => compareLimitTypes(a.type, b.type));
  const groups = ['Claude', 'Codex', 'Antigravity']
    .map((name) => ({
      name,
      items: sorted.filter((limit) => provider(limit.type) === name),
    }))
    .filter((group) => group.items.length);
  const resource = { resource: usage, intervalMs: USAGE_LEFT_POLL_MS };
  const capability = <span className="pk-mono">usage_left</span>;
  const selector = (
    <Segmented aria-label="Range" size="small" options={ranges} value={range} onChange={setRange} />
  );
  const chart = {
    limits,
    from: now - days * 86_400_000,
    to: now,
    title: `Limits used over the last ${label}`,
  };
  return (
    <>
      <PolledPage
        {...resource}
        polling={polling}
        title="Usage"
        what="usage left"
        description={
          <p className="pk-text-secondary">
            The plan&apos;s limits, as running sessions with {capability} report them.
            {reporting && note}
          </p>
        }
      />
      {!reporting && (
        <Alert
          type="info"
          showIcon
          title="No session that reports the limits is running"
          description={
            <>
              Limits come from running sessions whose driver has {capability}, so there is nothing
              current to show.{note} Below are the rejections read from transcripts.
            </>
          }
        />
      )}
      {reporting && (
        <Card size="small" title="Limits" loading={!data && usage.loading}>
          {groups.length ? (
            <Flex vertical gap={20}>
              {groups.map(({ name, items }) => (
                <Flex key={name} vertical gap={12}>
                  <Typography.Text strong>{name}</Typography.Text>
                  {items.map((limit) => (
                    <LimitBar key={limit.type} limit={limit} now={now} />
                  ))}
                </Flex>
              ))}
            </Flex>
          ) : (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="No limit reported yet: they come from running sessions with usage_left."
            />
          )}
        </Card>
      )}
      {reporting && (
        <Card size="small" title="Used over time" extra={selector}>
          {data && <UtilizationChart {...chart} points={data.history} />}
        </Card>
      )}
      <Card size="small" title="Last rejection">
        <LastRejection rejection={data?.last_rejection} />
      </Card>
      {!reporting && data && <Rejections points={data.history} />}
    </>
  );
}
