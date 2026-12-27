import { Flex, theme } from 'antd';
import { useChartLegend } from '../../ui/useChartHover';
import { memo } from 'react';
import { formatCost, formatCount, formatTokens } from '../sessions/format';
import { ColumnChart } from './ColumnChart';
import type { HourStats } from './model';

export type Bucket = Omit<HourStats, 'hour'> & { start: Date };
export type BucketSize = 'hour' | 'day';
const SERIES = [
  { key: 'input', label: 'Input', color: 'blue6' },
  { key: 'output', label: 'Output', color: 'volcano6' },
  { key: 'cache_write', label: 'Cache write', color: 'purple6' },
  { key: 'cache_read', label: 'Cache read', color: 'gold6' },
  { key: 'prompts', label: 'Prompts', color: 'colorText' },
] as const;
type Key = (typeof SERIES)[number]['key'];
const dateFormat = (options: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat(undefined, options).format;

const dateParts = { month: '2-digit', day: '2-digit' } as const;
const timeParts = { hour: '2-digit', minute: '2-digit' } as const;
const day = dateFormat(dateParts);
const hour = dateFormat(timeParts);
const weekday = dateFormat({ weekday: 'short', day: 'numeric' });
const full = dateFormat({ year: 'numeric', ...dateParts, ...timeParts });
function tokensText(count: number) {
  const rounded = formatTokens(count),
    exact = formatCount(count);
  return rounded === exact ? exact : `${rounded} (${exact})`;
}

type Props = { title: string; buckets: Bucket[]; size: BucketSize };
export const TokensChart = memo(function TokensChart({ title, buckets, size }: Props) {
  const { token } = theme.useToken();
  const { hidden, legend } = useChartLegend();
  const series = SERIES.map(({ key, label, color }) => ({
    key,
    label,
    color: token[color],
    off: hidden.includes(key),
    lineWidth: key === 'prompts' ? 12 : undefined,
  }));
  const bars = series.filter((s) => s.key !== 'prompts');
  const shown = bars.filter((s) => !s.off);
  const sum = (key: Key) => buckets.reduce((n, b) => n + b[key], 0);
  const totals = bars.map(({ label, key }) => `${label} ${formatTokens(sum(key))}`);
  totals.push(`${formatCount(sum('prompts'))} prompts`);
  const priced = buckets.flatMap((b) => (b.cost_usd === null ? [] : [b.cost_usd]));
  if (priced.length) totals.push(formatCost(priced.reduce((a, b) => a + b, 0)));
  const days = size === 'day';
  const labelAt = (start: Date) => {
    if (days) return day(start);
    if (buckets.length <= 48) return hour(start);
    return start.getHours() === 0 ? weekday(start) : null;
  };
  const columns = buckets.map((bucket) => {
    const { start, prompts, cost_usd } = bucket;
    const when = (days ? day : full)(start);
    const parts = bars.map(({ key, label }) => `${label} ${formatCount(bucket[key])}`);
    parts.push(`${prompts} prompts`);
    const cost = cost_usd === null ? null : formatCost(cost_usd);
    if (cost) parts.push(cost);
    return {
      key: String(start.getTime()),
      text: `${when}: ${parts.join(', ')}`,
      label: labelAt(start),
      when,
      prompts,
      segments: shown.map(({ key, color }) => ({ key, value: bucket[key], color })),
      rows: () => [
        ...series.map(({ key, ...item }) => ({ ...item, value: tokensText(bucket[key]) })),
        ...(cost ? [{ label: 'Cost', value: cost }] : []),
      ],
    };
  });
  return (
    <Flex vertical gap={8}>
      {legend('Series', series)}
      <span className="pk-text-secondary">{totals.join(' · ')}</span>
      <ColumnChart
        {...{ title, columns }}
        format={formatTokens}
        yLabel="Tokens"
        xLabel={days ? 'Day (local time)' : 'Hour (local time)'}
        promptsShown={!hidden.includes('prompts')}
      />
    </Flex>
  );
});
