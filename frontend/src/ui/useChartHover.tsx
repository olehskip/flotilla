import {
  CartesianGrid,
  XAxis,
  YAxis,
  ReferenceLine,
  useActiveTooltipLabel,
  useIsTooltipActive,
} from 'recharts';
import { Checkbox, Flex, theme } from 'antd';
import { useState, type ReactNode, type ComponentProps } from 'react';

export type ChartRow = { label: string; value: string; color?: string; off?: boolean };

export function ChartTip({ x, rows }: { x: string; rows: ChartRow[] }) {
  return (
    <div
      style={{ position: 'relative', maxWidth: '90vw' }}
      className="flotilla-chart-tip"
      aria-hidden
    >
      <div className="flotilla-chart-tip-title">{x}</div>
      {rows.map(({ label, value, color, off }) => {
        const className = off ? 'flotilla-chart-tip-row-off' : undefined;
        return (
          <Flex key={label} gap={6} align="center" className={className}>
            {color && (
              <svg width={10} height={10} aria-hidden>
                <rect width={10} height={10} rx={2} fill={color} />
              </svg>
            )}
            <span className="pk-text-secondary">{label}</span>
            <span className="flotilla-chart-ticks">{value}</span>
          </Flex>
        );
      })}
    </div>
  );
}

export function ChartGuides({
  values,
}: {
  values: (label: string | number) => { y: number; yAxisId?: string }[];
}) {
  const { token } = theme.useToken();
  const label = useActiveTooltipLabel();
  const active = useIsTooltipActive();
  if (!active || label == null) return null;
  return values(label).map((guide, i) => (
    <ReferenceLine key={i} {...guide} stroke={token.colorTextSecondary} strokeDasharray="4 3" />
  ));
}

export function ChartAxes(props: {
  xLabel: string;
  yLabel: string;
  x: ComponentProps<typeof XAxis>;
  y: ComponentProps<typeof YAxis>;
  prompts?: (value: number) => string;
}) {
  const { xLabel, yLabel, x, y, prompts } = props;
  const { token } = theme.useToken();
  const tick = {
    fontSize: token.fontSizeSM,
    fill: token.colorTextSecondary,
    className: 'flotilla-chart-ticks',
  };
  const axis = { tick, tickLine: false, axisLine: false };
  const vertical = { ...tick, textAnchor: 'middle' as const };
  return (
    <>
      <CartesianGrid vertical={false} stroke={token.colorBorderSecondary} />
      <XAxis
        {...axis}
        minTickGap={24}
        axisLine={{ stroke: token.colorBorder }}
        label={{ ...tick, value: xLabel, position: 'insideBottom' }}
        {...x}
      />
      <YAxis
        {...axis}
        label={{ ...vertical, value: yLabel, position: 'insideLeft', angle: -90 }}
        {...y}
      />
      {prompts && (
        <YAxis
          {...axis}
          yAxisId="prompts"
          orientation="right"
          allowDecimals={false}
          tickFormatter={prompts}
          label={{ ...vertical, value: 'Prompts', angle: 90, position: 'insideRight' }}
        />
      )}
    </>
  );
}

/** Keep hidden series hidden across range changes, even when absent from the current range. */
export function useChartLegend() {
  const [hidden, setHidden] = useState<string[]>([]);
  function toggle(key: string, checked: boolean) {
    setHidden((current) => (checked ? current.filter((k) => k !== key) : [...current, key]));
  }
  function legend(
    label: string,
    items: { key: string; label: string; color: string; lineWidth?: number }[],
    extra?: ReactNode,
  ) {
    return (
      <Flex gap={12} wrap align="center" role="group" aria-label={label}>
        {items.map(({ key, color, label, lineWidth }) => (
          <Checkbox
            key={key}
            checked={!hidden.includes(key)}
            onChange={({ target }) => toggle(key, target.checked)}
          >
            <Flex gap={4} align="center">
              {lineWidth ? (
                lineSwatch(color, lineWidth)
              ) : (
                <svg width={12} height={12} aria-hidden>
                  <rect width={12} height={12} rx={2} fill={color} />
                </svg>
              )}
              {label}
            </Flex>
          </Checkbox>
        ))}
        {extra}
      </Flex>
    );
  }
  return { hidden, legend };
}
export function lineSwatch(stroke: string, width = 14, dashed = false) {
  const line = { stroke, strokeDasharray: dashed ? '3 2' : undefined };
  return (
    <svg width={width} height={12} aria-hidden>
      <path d={`M0 6H${width}`} strokeWidth={2} {...line} />
    </svg>
  );
}
