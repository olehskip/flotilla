import { useSharedValue } from '../../api/keepEqual';
import { details, replyDetails } from './details';
import { memo, useMemo, type ReactNode } from 'react';
import { Flex, Table, Tag } from 'antd';
import type { ColumnsType, TablePaginationConfig } from 'antd/es/table';
import {
  EmptyValue,
  TableEmpty,
  TableSection,
  formatTimestamp,
  orEmpty,
  useTableProps,
  type Resource,
  type TableQuery,
} from '#board-ui';
import { collapseTitle, type CollapseControl } from '../../ui/CollapseArrow';
import { useStableCallback } from '../../ui/useStableCallback';
import { MessageActions } from './actions';
import { MessageFilterBar, matchesMessage, type MessageFilters } from './filters';
import { pending, replyHint, replyStateLabel, type MessageRow, type MessageState } from './model';

const EMPTY_MESSAGES: MessageRow[] = [];
const PAGE_THRESHOLD = 50;
const TABLE_PAGINATION: TablePaginationConfig = {
  defaultPageSize: 50,
  showSizeChanger: true,
  pageSizeOptions: ['50', '100', '200'],
  hideOnSinglePage: true,
  responsive: true,
};

type Props = {
  messages: Resource<MessageRow[]>;
  title: string;
  renderEnd: (end: string) => ReactNode;
  headingLevel?: 2 | 3;
  card?: boolean;
  extra?: ReactNode;
  status?: ReactNode;
  footer?: ReactNode;
  filters?: TableQuery<MessageFilters>;
  overdue?: number;
  collapse?: CollapseControl;
  onRefresh?: () => Promise<unknown>;
};

const STATE_COLORS: Record<MessageState, string> = {
  open: 'processing',
  overdue: 'error',
  answered: 'success',
  closed: 'default',
};

function StateCell({ row }: { row: MessageRow }) {
  if (row.via !== 'flotilla') return <EmptyValue />;
  const open = pending(row);
  return (
    <Flex vertical gap={2} align="start">
      <Tag color={STATE_COLORS[row.state]}>{replyStateLabel(row)}</Tag>
      {open && <span className="pk-text-secondary">{replyHint(row)}</span>}
    </Flex>
  );
}

function DeliveryCell({ row }: { row: MessageRow }) {
  if (row.via !== 'flotilla') return <EmptyValue />;
  return (
    <Flex gap={4} wrap>
      <Tag>{row.delivery === 'inline' ? 'typed' : row.delivery}</Tag>
      {(row.delivery === 'peer' || row.delivery === 'channel') &&
        (row.delivered_ts ? (
          <Tag color="success" title={formatTimestamp(row.delivered_ts) ?? undefined}>
            delivered
          </Tag>
        ) : (
          <Tag color="warning">not yet</Tag>
        ))}
    </Flex>
  );
}

function messageDetails(row: MessageRow, renderEnd: Props['renderEnd']) {
  return details(
    {
      Text: <div className="flotilla-message-text pk-break">{row.text}</div>,
      ...(row.via === 'claude' && { Summary: orEmpty(row.summary), Seen: row.seen.join(', ') }),
      ...(row.via === 'flotilla' && {
        Id: <span className="pk-mono">{row.id}</span>,
        'Reply to': orEmpty(row.re),
      }),
      ...replyDetails(row, renderEnd),
    },
    false,
  );
}

type BodyProps = Pick<Props, 'renderEnd' | 'onRefresh'> &
  React.ComponentProps<typeof TableEmpty> & { rows: MessageRow[] };
const MessagesTableBody = memo(function MessagesTableBody(props: BodyProps) {
  const { rows, renderEnd, onRefresh, ...empty } = props;
  const tableProps = useTableProps();
  const expandable = useMemo(
    () => ({
      expandedRowRender: (row: MessageRow) => (
        <Flex vertical gap={8}>
          {messageDetails(row, renderEnd)}
          {pending(row) && <MessageActions row={row} onRefresh={onRefresh} />}
        </Flex>
      ),
    }),
    [renderEnd, onRefresh],
  );
  const columns = useMemo<ColumnsType<MessageRow>>(() => {
    const column = (key: string, title: string, cell: (row: MessageRow) => ReactNode) => ({
      key,
      title,
      render: (_: unknown, row: MessageRow) => cell(row),
      // Endpoint links and actions depend on parent props as well as the message.
      shouldCellUpdate: ['from', 'to', 'actions'].includes(key)
        ? undefined
        : (next: MessageRow, prev: MessageRow) => next !== prev,
    });
    const mono = (text: string) => <span className="pk-mono">{text}</span>;
    const outside = <Tag color="error">outside graph</Tag>;
    const missing = <EmptyValue />;
    return [
      { ...column('sent', 'Time', (row) => orEmpty(formatTimestamp(row.sent))), fixed: 'left' },
      column('from', 'From', (row) => renderEnd(row.from)),
      column('to', 'To', (row) => renderEnd(row.to)),
      column('via', 'Via', (row) => row.via),
      column('delivery', 'Delivery', (row) => <DeliveryCell row={row} />),
      column('kind', 'Kind', (row) => (row.kind ? <Tag>{row.kind}</Tag> : <EmptyValue />)),
      column('state', 'State', (row) => <StateCell row={row} />),
      column('allowed', 'Allowed', (row) =>
        row.via === 'claude' ? (row.allowed ? 'yes' : outside) : missing,
      ),
      column('card', 'Card', (row) =>
        row.via === 'flotilla' && row.card ? mono(row.card) : missing,
      ),
      column('text', 'Text', (row) => (
        <div className="pk-truncate" style={{ maxWidth: 420 }} title={row.text}>
          {row.via === 'claude' && row.summary ? row.summary : row.text}
        </div>
      )),
      column('actions', 'Actions', (row) =>
        pending(row) ? <MessageActions row={row} size="small" onRefresh={onRefresh} /> : missing,
      ),
    ];
  }, [renderEnd, onRefresh]);
  return (
    <Table<MessageRow>
      {...tableProps}
      rowKey="key"
      columns={columns}
      dataSource={rows}
      loading={empty.loading}
      pagination={rows.length > PAGE_THRESHOLD ? TABLE_PAGINATION : false}
      expandable={expandable}
      locale={{ emptyText: <TableEmpty {...empty} /> }}
    />
  );
});

export function MessagesTable(props: Props) {
  const { messages, title, renderEnd, filters, overdue, collapse, onRefresh, ...section } = props;
  const collapsed = collapse?.collapsed ?? false;
  const loaded = messages.data ?? EMPTY_MESSAGES;
  const hasFilters = filters !== undefined;
  const { q = '', from = '', to = '', overdue: state = '' } = filters?.query ?? {};
  const rows = useMemo(
    () =>
      hasFilters
        ? loaded.filter((row) => matchesMessage(row, { q, from, to, overdue: state }))
        : loaded,
    [hasFilters, loaded, q, from, to, state],
  );
  const onlyOverdue = !!state;
  const firstLoad = messages.loading && !messages.data;
  const hasError = !!messages.error && !messages.data;
  // With none overdue the filters hid nothing: it says there are no overdue messages.
  const filtered = Boolean(filters?.isFiltered && !(onlyOverdue && overdue === 0));
  const stableRefresh = useStableCallback(() => onRefresh?.() ?? Promise.resolve());
  const value = useSharedValue(filters?.value);
  const set = useStableCallback((patch: Parameters<TableQuery<MessageFilters>['set']>[0]) =>
    filters?.set(patch),
  );
  const stableReset = useStableCallback(() => filters?.reset());
  const valueFiltered = !!filters?.valueFiltered;
  const query = useMemo(
    () => value && { value, set, reset: stableReset, valueFiltered },
    [value, set, stableReset, valueFiltered],
  );
  return (
    <TableSection
      className={collapsed ? 'flotilla-section-collapsed' : undefined}
      title={collapseTitle(title, collapse, title)}
      {...section}
      count={
        messages.data && {
          shown: rows.length,
          total: filters?.isFiltered ? loaded.length : undefined,
          noun: ['message', 'messages'],
        }
      }
      toolbar={
        collapsed ? undefined : query && <MessageFilterBar query={query} overdue={overdue} />
      }
      {...(collapsed && { extra: undefined, status: undefined, footer: undefined })}
    >
      {!collapsed && (
        <MessagesTableBody
          rows={rows}
          renderEnd={renderEnd}
          onRefresh={onRefresh && stableRefresh}
          loading={firstLoad}
          error={hasError}
          noun={onlyOverdue ? 'overdue messages' : 'messages'}
          filtered={filtered}
          onClear={filters && stableReset}
        />
      )}
    </TableSection>
  );
}
