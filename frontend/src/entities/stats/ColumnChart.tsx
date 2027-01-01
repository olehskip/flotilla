import {
  Bar,
  ComposedChart,
  LabelList,
  Line,
  Rectangle,
  ResponsiveContainer,
  Tooltip,
} from 'recharts';
import { theme } from 'antd';
import { useMemo, useState } from 'react';
import { ChartAxes, ChartGuides, ChartTip, type ChartRow } from '../../ui/useChartHover';
import { formatCount } from '../sessions/format';

type Column = {
  key: string;
  text: string;
  label: string | null;
  when: string;
  segments: { key: string; value: number; color: string }[];
  rows: () => ChartRow[];
  prompts?: number;
};
type Props = {
  title: string;
  columns: Column[];
  format: (value: number) => string;
  yLabel: string;
  xLabel: string;
  promptsShown?: boolean;
};

export function ColumnChart({ title, columns, format, yLabel, xLabel, promptsShown }: Props) {
  const { token } = theme.useToken();
  const [focus, setFocus] = useState<number>();
  const daily = promptsShown === undefined;
  const { ticks, labels, totals, data, indices } = useMemo(() => {
    const labels = new Map(columns.flatMap((c) => (c.label ? [[c.key, c.label] as const] : [])));
    const indices = new Map(columns.map((c, i) => [c.key, i]));
    const totals = columns.map((c) => c.segments.reduce((sum, s) => sum + s.value, 0));
    const max = Math.max(0, ...totals);
    const peak = totals.indexOf(max);
    const data = columns.map((column, i) => ({
      ...column,
      peak: i === peak && max > 0 ? format(max) : '',
    }));
    return { ticks: [...labels.keys()], labels, totals, data, indices };
  }, [columns, format]);
  // Keep the focusable backgrounds even when every token series is hidden.
  const bars = columns[0]?.segments.length
    ? columns[0].segments
    : [{ key: 'empty', color: 'transparent' }];
  const tip = (i: number) => {
    const column = columns[i];
    if (!column) return null;
    const rows = column.rows();
    if (!daily) rows.unshift({ label: yLabel, value: format(totals[i]) });
    return <ChartTip x={column.when} rows={rows} />;
  };
  return (
    <div className="flotilla-chart-frame" role="group" aria-label={title}>
      <ResponsiveContainer width="100%" height={daily ? 244 : 276}>
        <ComposedChart data={data} margin={{ top: 20, right: 12, bottom: 4, left: 12 }}>
          <ChartAxes
            xLabel={xLabel}
            yLabel={yLabel}
            x={{
              dataKey: 'key',
              ticks,
              tickFormatter: (key) => labels.get(key) ?? '',
              height: 40,
            }}
            y={{ width: daily ? 76 : 58, tickFormatter: format }}
            prompts={promptsShown ? formatCount : undefined}
          />
          <ChartGuides
            values={(label) => {
              const i = focus ?? indices.get(String(label));
              if (i === undefined || !columns[i]) return [];
              return [
                { y: totals[i] },
                ...(promptsShown ? [{ y: columns[i].prompts ?? 0, yAxisId: 'prompts' }] : []),
              ];
            }}
          />
          <Tooltip
            cursor={{ stroke: token.colorTextSecondary, strokeDasharray: '4 3' }}
            isAnimationActive={false}
            active={focus === undefined ? undefined : true}
            defaultIndex={focus}
            content={({ active, activeIndex }) =>
              active ? tip(focus ?? Number(activeIndex)) : null
            }
          />
          {bars.map(({ key, color }, i) => (
            <Bar
              key={key}
              dataKey={columns[0]?.segments.length ? `segments[${i}].value` : () => 0}
              shape={<Rectangle />}
              stackId="tokens"
              fill={color}
              maxBarSize={daily ? 24 : undefined}
              radius={daily ? [4, 4, 0, 0] : 0}
              isAnimationActive={false}
              background={
                i === 0
                  ? (props) => (
                      <g
                        className="flotilla-chart-bar"
                        role="img"
                        aria-label={props.payload.text}
                        tabIndex={0}
                        onFocus={() => setFocus(props.index)}
                        onBlur={() => setFocus(undefined)}
                      >
                        <rect
                          x={props.x}
                          y={props.y}
                          width={props.width}
                          height={props.height}
                          fill="transparent"
                        />
                      </g>
                    )
                  : false
              }
            >
              {daily && (
                <LabelList
                  dataKey="peak"
                  position="top"
                  fill={token.colorText}
                  fontSize={token.fontSizeSM}
                />
              )}
            </Bar>
          ))}
          {promptsShown && (
            <Line
              yAxisId="prompts"
              dataKey="prompts"
              stroke={token.colorText}
              strokeWidth={1.5}
              dot={false}
              isAnimationActive={false}
            />
          )}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}
