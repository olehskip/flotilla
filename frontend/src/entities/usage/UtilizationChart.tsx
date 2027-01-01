import { memo } from 'react';
import {
  LineChart,
  Line,
  DefaultZIndexes,
  useXAxisScale,
  useYAxisScale,
  ZIndexLayer,
  ResponsiveContainer,
  Tooltip,
} from 'recharts';
import { Flex, theme } from 'antd';
import {
  ChartAxes,
  lineSwatch,
  useChartLegend,
  ChartTip,
  ChartGuides,
} from '../../ui/useChartHover';
import { compareLimitTypes, limitName, toMs, type RateLimit, type UsagePoint } from './model';

const hour = 3_600_000,
  day = 24 * hour;
const weekday = new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric' });
const clock = { hour: '2-digit', minute: '2-digit' } as const;
const time = new Intl.DateTimeFormat(undefined, clock);
const full = new Intl.DateTimeFormat(undefined, { month: '2-digit', day: '2-digit', ...clock });
const pct = (value: number) => `${Math.round(value * 100)}%`;
type Props = { title: string; points: UsagePoint[]; limits: RateLimit[]; from: number; to: number };

/** Hold each report to the next report or reset. Keep resets without a preceding report tappable. */
type Report = UsagePoint & { at: number };
function windowSeries(type: string, color: string, history: Report[], resets: number[]) {
  const points = history.flatMap(({ at, utilization }) => {
    if (utilization === null) return [];
    return [{ at, value: Math.min(1, utilization) }];
  });
  const rejected = history.filter((point) => point.status === 'rejected');
  const row = (at: number) => {
    const last = points.findLast((point) => point.at <= at);
    const rejection = rejected.find((point) => point.at === at);
    const reset = resets.find((t) => t >= at);
    const parts = [
      last && !resets.some((t) => t > last.at && t <= at) && pct(last.value),
      rejection && `rejected${rejection.session ? ` (${rejection.session})` : ''}`,
      reset !== undefined && `resets ${full.format(reset)}`,
    ].filter(Boolean);
    return parts.length ? [{ label: limitName(type), value: parts.join(', '), color }] : [];
  };
  return { type, color, points, resets, rejected, row };
}

/** Batch the marks into paths while keeping every timestamp in the chart's tooltip data. */
function WindowMarks({ series }: { series: ReturnType<typeof windowSeries>[] }) {
  const x = useXAxisScale();
  const y = useYAxisScale();
  const { token } = theme.useToken();
  if (!x || !y) return null;
  const top = y(1);
  const bottom = y(0);
  return (
    <g pointerEvents="none">
      {series.map(({ type, color, resets }) => (
        <path
          key={type}
          d={resets.map((at) => `M${x(at)} ${top}V${bottom}`).join('')}
          stroke={color}
          strokeOpacity={0.6}
          strokeDasharray="4 3"
        />
      ))}
      <ZIndexLayer zIndex={DefaultZIndexes.scatter}>
        {series.map(({ type, color, points }) => (
          <path
            key={type}
            d={points.map(({ at, value }) => `M${x(at)} ${y(value)}h0`).join('')}
            stroke={color}
            strokeWidth={5}
            strokeLinecap="round"
          />
        ))}
        {series.flatMap(({ type, rejected }) =>
          rejected.map(({ at, utilization }, i) => (
            <circle
              key={`${type}-${i}`}
              cx={x(at)}
              cy={y(utilization ?? 1)}
              r={5}
              fill={token.colorError}
              stroke={token.colorBgContainer}
              strokeWidth={1.5}
            />
          )),
        )}
      </ZIndexLayer>
    </g>
  );
}

export const UtilizationChart = memo(function UtilizationChart({
  title,
  points,
  limits,
  from,
  to,
}: Props) {
  const { token } = theme.useToken();
  const colors = [
    token.blue6,
    token.purple6,
    token.cyan7,
    token.magenta6,
    token.lime7,
    token.geekblue6,
    token.green6,
    token.pink6,
    token.volcano6,
    token.orange6,
  ];
  const { hidden, legend } = useChartLegend();
  const inRange = (at: number) => at >= from && at <= to;
  const history = points
    .map((point) => ({ ...point, at: Date.parse(point.ts) }))
    .filter(({ at }) => inRange(at))
    .sort((a, b) => a.at - b.at);
  const types = new Set([...limits, ...history].map((item) => item.type));
  const resetTimes = new Map<string, Set<number>>();
  for (const { type, resets_at } of [...points, ...limits]) {
    const at = toMs(resets_at);
    if (at === null || !inRange(at)) continue;
    if (!resetTimes.has(type)) resetTimes.set(type, new Set());
    resetTimes.get(type)!.add(Math.round(at / 60_000) * 60_000);
  }
  const series = [...types].sort(compareLimitTypes).map((type, i) => {
    const reports = history.filter((point) => point.type === type);
    const resets = [...(resetTimes.get(type) ?? [])].sort((a, b) => a - b);
    return windowSeries(type, colors[i % colors.length], reports, resets);
  });
  const shown = series.filter((item) => !hidden.includes(item.type));
  const reports = shown.flatMap((item) => item.points);
  const rejected = shown.flatMap((item) => item.rejected);
  // Insert a break after each reset so stepAfter holds the last report only until that reset.
  const resets = new Set(shown.flatMap((item) => item.resets));
  const end = Math.min(to, Date.now());
  const times = new Set(
    [...reports, ...rejected].map((point) => point.at).concat([...resets], end),
  );
  const values: (number | null)[] = shown.map(() => null);
  const samples = shown.map((item) => new Map(item.points.map((point) => [point.at, point.value])));
  const data = [...times]
    .sort((a, b) => a - b)
    .flatMap((at) => {
      const rows = [];
      if (resets.has(at)) {
        rows.push({ at, values: [...values] });
        shown.forEach((item, i) => {
          if (resetTimes.get(item.type)?.has(at)) values[i] = null;
        });
        rows.push({ at, values: [...values] });
      }
      samples.forEach((sample, i) => {
        const value = sample.get(at);
        if (value !== undefined) values[i] = value;
      });
      rows.push({ at, values: [...values] });
      return rows;
    });
  const summary = series
    .filter((item) => item.points.length)
    .map(({ type, points }) => {
      const peak = Math.max(...points.map((p) => p.value));
      return `${limitName(type)}: last ${pct(points.at(-1)!.value)}, peak ${pct(peak)}`;
    })
    .join('; ');
  const markers = { gap: 4, align: 'center', className: 'pk-text-secondary' } as const;
  const label = `${title}. ${summary || 'No reports in this range.'}`;

  return (
    <Flex vertical gap={8}>
      {legend(
        'Windows',
        series.map(({ type, color }) => ({
          key: type,
          label: limitName(type),
          color,
          lineWidth: 14,
        })),
        <>
          <Flex {...markers}>
            {lineSwatch(token.colorTextSecondary, 14, true)}
            reset
          </Flex>
          <Flex {...markers}>
            <svg width={10} height={10} aria-hidden>
              <circle cx={5} cy={5} r={4} fill={token.colorError} />
            </svg>
            rejected
          </Flex>
        </>,
      )}
      <div className="flotilla-chart-frame" role="img" aria-label={label}>
        <ResponsiveContainer width="100%" height={216}>
          <LineChart data={data} margin={{ top: 16, right: 16, left: 8, bottom: 4 }}>
            <ChartAxes
              xLabel="Local time"
              yLabel="Used"
              x={{
                type: 'number',
                dataKey: 'at',
                domain: [from, to],
                allowDataOverflow: true,
                scale: 'time',
                tickFormatter: (at) => (to - from > 2 * day ? weekday : time).format(at),
                height: 36,
              }}
              y={{ domain: [0, 1], ticks: [0, 0.25, 0.5, 0.75, 1], tickFormatter: pct, width: 48 }}
            />
            <ChartGuides
              values={(at) => {
                const marks = reports
                  .filter((point) => point.at === at)
                  .map(({ value }) => ({ y: value }));
                if (rejected.some((point) => point.at === at && point.utilization === null))
                  marks.push({ y: 1 });
                return marks;
              }}
            />
            <Tooltip
              isAnimationActive={false}
              filterNull={false}
              cursor={{ stroke: token.colorTextSecondary, strokeDasharray: '4 3' }}
              content={({ active, label }) =>
                active && typeof label === 'number' ? (
                  <ChartTip
                    x={full.format(label)}
                    rows={shown.flatMap((item) => item.row(label))}
                  />
                ) : null
              }
            />
            <WindowMarks series={shown} />
            {shown.map(({ type, color }, i) => (
              <Line
                key={type}
                type="stepAfter"
                dataKey={`values[${i}]`}
                stroke={color}
                strokeWidth={2}
                isAnimationActive={false}
                dot={false}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
    </Flex>
  );
});
