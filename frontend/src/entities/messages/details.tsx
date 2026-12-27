import { Descriptions, Tag } from 'antd';
import { EmptyValue, formatTimestamp, orEmpty } from '#board-ui';
import { pending, type MessageRow } from './model';

type Fields = Record<string, React.ReactNode>;
export function details(fields: Fields, bordered = true) {
  const items = Object.entries(fields)
    .filter(([, v]) => v !== undefined)
    .map(([label, children]) => ({ key: label, label, children: children ?? <EmptyValue /> }));
  return <Descriptions size="small" column={1} bordered={bordered} items={items} />;
}
export const kindColor = (row: MessageRow) =>
  row.kind === 'refuse'
    ? 'error'
    : row.via === 'flotilla' && row.state === 'overdue'
      ? 'warning'
      : 'processing';

export function messageTag(row: MessageRow, overdue = false) {
  return (
    <Tag color={overdue ? 'warning' : kindColor(row)}>
      {overdue ? 'OVERDUE' : (row.kind ?? row.via).toUpperCase()}
    </Tag>
  );
}

export function replyDetails(row: MessageRow, end: (value: string) => React.ReactNode) {
  if (row.via !== 'flotilla') return {};
  const open = pending(row);
  return {
    'Owes reply': open ? end(row.to) : undefined,
    'Why stuck': open ? orEmpty(row.stuck_reason) : undefined,
    Redelivered: row.redelivered_ts ? orEmpty(formatTimestamp(row.redelivered_ts)) : undefined,
    Closed: row.closed_ts ? orEmpty(formatTimestamp(row.closed_ts)) : undefined,
  };
}
