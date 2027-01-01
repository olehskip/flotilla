import { Table, type TableColumnsType as ColumnsType } from 'antd';
import * as UI from '#board-ui';
import { memo, type ReactNode, type ReactElement } from 'react';

const empty: never[] = [];
export function column<T>(
  key: string,
  title: string,
  cell: (row: T) => ReactNode,
  position?: 'left' | 'right',
) {
  return {
    key,
    title,
    render: (_: unknown, row: T) => cell(row),
    ...(position === 'left' ? { fixed: position } : { align: position }),
  };
}

export function tableStatus({ data, error, loading }: UI.Resource<unknown>) {
  return { loading: loading && !data, error: !!error && !data, hasData: !!data };
}

export type ResourceTableProps<T extends object> = {
  title: string;
  noun: string;
  rows?: T[];
  rowKey: (keyof T & string) | ((row: T, index?: number) => string);
  columns: ColumnsType<T>;
  loading?: boolean;
  emptyMessage?: string;
  toolbar?: ReactNode;
  total?: number;
  pageSize?: number;
  onClear?: () => void;
  error?: boolean;
  hasData?: boolean;
};
export const ResourceTable = memo(function ResourceTable<T extends object>(
  props: ResourceTableProps<T>,
) {
  const { title, noun, rows = empty, hasData = true, loading, error, rowKey, columns } = props;
  const tableProps = { ...UI.useTableProps(), rowKey, columns, loading, dataSource: rows };
  const pagination =
    props.pageSize && rows.length > props.pageSize
      ? { pageSize: props.pageSize, showSizeChanger: false, responsive: true }
      : false;
  const plural = noun + 's';
  const count = hasData
    ? { shown: rows.length, total: props.total, noun: [noun, plural] as [string, string] }
    : null;
  const emptyText = (
    <UI.TableEmpty
      noun={plural}
      error={error}
      loading={loading}
      empty={props.emptyMessage}
      filtered={props.total !== undefined}
      onClear={props.onClear}
    />
  );
  return (
    <UI.TableSection title={title} count={count} toolbar={props.toolbar}>
      <Table<T> {...tableProps} pagination={pagination} locale={{ emptyText }} />
    </UI.TableSection>
  );
}) as <T extends object>(props: ResourceTableProps<T>) => ReactElement;
