import { ReloadOutlined } from '@ant-design/icons';
import { Button, Card, Empty, Flex, Input, Segmented, Select, Typography } from 'antd';
import { FilterField, LiveStatus, ResourceStatus } from '#board-ui';
import { memo, useMemo, useState } from 'react';
import { useStatsPoll } from './useStatsPoll';
import { MAX_HOURS, fetchHourly, type HourStats } from './model';
import { TokensChart, type Bucket, type BucketSize } from './TokensChart';

const HOUR_MS = 3_600_000;

type Range = 'today' | 'week' | 'month' | 'custom';

const RANGES: { value: Range; label: string }[] = [
  { value: 'today', label: 'Today' },
  { value: 'week', label: '7 days' },
  { value: 'month', label: '30 days' },
  { value: 'custom', label: 'Custom' },
];

function parseDay(value: string): Date {
  const [year, month, day] = value.split('-').map(Number);
  return new Date(year, month - 1, day);
}

function windowOf(
  range: Range,
  custom: { from: string; to: string },
): { from: Date; to: Date; size: BucketSize } | { error: string } {
  if (range !== 'custom') {
    const to = new Date(Math.ceil(Date.now() / HOUR_MS) * HOUR_MS);
    const from = new Date();
    from.setHours(0, 0, 0, 0);
    from.setDate(from.getDate() - { today: 0, week: 6, month: 29 }[range]);
    return { from, to, size: range === 'month' ? 'day' : 'hour' };
  }
  if (!custom.from || !custom.to) return { error: 'Pick the first and the last day.' };
  const from = parseDay(custom.from);
  const to = parseDay(custom.to);
  to.setDate(to.getDate() + 1);
  const hours = (to.getTime() - from.getTime()) / HOUR_MS;
  if (hours <= 0) return { error: 'The last day is before the first.' };
  if (hours > MAX_HOURS) return { error: 'Pick at most 62 days.' };
  return { from, to, size: hours > 24 * 7 ? 'day' : 'hour' };
}

/** The API's UTC hours as bars: as they are, or summed per local day. */
function toBuckets(hours: HourStats[], size: BucketSize): Bucket[] {
  const buckets = new Map<number, Bucket>();
  for (const { hour, ...stats } of hours) {
    const start = new Date(hour);
    if (size === 'day') start.setHours(0, 0, 0, 0);
    const key = start.getTime();
    const bucket = buckets.get(key);
    if (!bucket) {
      buckets.set(key, { start, ...stats });
      continue;
    }
    for (const field of ['input', 'output', 'cache_read', 'cache_write', 'prompts'] as const)
      bucket[field] += stats[field];
    if (stats.cost_usd !== null) bucket.cost_usd = (bucket.cost_usd ?? 0) + stats.cost_usd;
  }
  return [...buckets.values()];
}

type Props = { session?: string; sessions?: string[]; driver?: string | null; enabled: boolean };
export const TokensOverTime = memo(function TokensOverTime(props: Props) {
  const { session: fixedSession, sessions, driver, enabled } = props;
  const [range, setRange] = useState<Range>('today');
  const [custom, setCustom] = useState({ from: '', to: '' });
  const [picked, setPicked] = useState<string | null>(null);
  const effectivePicked = picked && sessions && !sessions.includes(picked) ? null : picked;
  const session = fixedSession ?? effectivePicked;
  const span = windowOf(range, custom);
  const scope = `${range}|${custom.from}|${custom.to}|${session ?? ''}|${driver ?? ''}`;
  const {
    resource: hourly,
    polling,
    intervalMs,
  } = useStatsPoll(enabled, scope, () => {
    const current = windowOf(range, custom);
    if ('error' in current) return;
    return (signal) => fetchHourly({ ...current, session, driver }, signal);
  });
  const size = 'error' in span ? 'hour' : span.size;
  const buckets = useMemo(() => toBuckets(hourly.data ?? [], size), [hourly.data, size]);
  const what = session ? `Tokens over time of ${session}` : 'Tokens over time';

  const live = { resource: hourly, intervalMs };
  return (
    <Card
      size="small"
      title="Tokens over time"
      extra={
        <Flex gap={8} align="center">
          <LiveStatus mode="polling" {...live} what={what} />
          <Button
            icon={<ReloadOutlined />}
            aria-label="Reload tokens over time"
            loading={polling.running}
            onClick={polling.refresh}
          />
        </Flex>
      }
    >
      <Flex vertical gap={12}>
        <Flex gap={12} wrap align="center">
          <Segmented<Range> aria-label="Range" options={RANGES} value={range} onChange={setRange} />

          {range === 'custom' &&
            (['from', 'to'] as const).map((field) => (
              <FilterField key={field} label={field === 'from' ? 'From' : 'To'}>
                {(id) => (
                  <Input
                    id={id}
                    type="date"
                    value={custom[field]}
                    onChange={(event) => setCustom({ ...custom, [field]: event.target.value })}
                    style={{ width: 160 }}
                  />
                )}
              </FilterField>
            ))}
          {sessions && (
            <FilterField label="Session">
              {(id) => (
                <Select
                  id={id}
                  allowClear
                  showSearch
                  placeholder="All sessions"
                  value={effectivePicked}
                  options={sessions.map((name) => ({ value: name, label: name }))}
                  onChange={(value) => setPicked(value ?? null)}
                  style={{ minWidth: 180 }}
                />
              )}
            </FilterField>
          )}
        </Flex>
        {'error' in span && <Typography.Text type="secondary">{span.error}</Typography.Text>}
        <ResourceStatus {...live} onRetry={polling.refresh} what="tokens over time" />
        {!('error' in span) &&
          (hourly.data ? (
            <TokensChart title={what} buckets={buckets} size={size} />
          ) : (
            !hourly.error && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Loading" />
          ))}
      </Flex>
    </Card>
  );
});
