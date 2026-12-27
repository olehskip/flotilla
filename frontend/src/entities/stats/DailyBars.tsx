import { theme } from 'antd';
import { memo } from 'react';
import { ColumnChart } from './ColumnChart';

type Props = {
  title: string;
  days: string[];
  values: number[];
  yLabel: string;
  format: (value: number) => string;
};

export const DailyBars = memo(function DailyBars({ days, values, ...props }: Props) {
  const color = theme.useToken().token.colorPrimary;
  const every = Math.ceil(days.length / 10);
  const columns = days.map((day, i) => {
    const value = values[i];
    const formatted = props.format(value);
    return {
      key: day,
      text: `${day}: ${formatted}`,
      label: (days.length - 1 - i) % every === 0 ? day.slice(5) : null,
      when: day,
      segments: [{ key: day, value, color }],
      rows: () => [{ label: props.yLabel, value: formatted, color }],
    };
  });
  return <ColumnChart {...props} columns={columns} xLabel="Day (UTC)" />;
});
