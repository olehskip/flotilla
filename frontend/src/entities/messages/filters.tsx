import { memo } from 'react';
import { Checkbox, Input } from 'antd';
import { FilterBar, FilterField, formatTimestamp, useTableQuery, type TableQuery } from '#board-ui';
import { useTabQueryUrl } from '../../app/tabs';
import { formatCount } from '../sessions/format';
import { isOverdue, type MessageRow } from './model';

const DAY = /^\d{4}-\d{2}-\d{2}$/;

// `overdue` is '1' when on: a boolean key would be `overdue=true` in the URL, not `overdue=1`.
const MESSAGE_FILTERS = { q: '', from: '', to: '', overdue: '' };

export type MessageFilters = typeof MESSAGE_FILTERS;

/**
 * The Messages search, date range and Overdue toggle, kept in the URL query (spec J4), or with `inUrl` false in
 * the view only (a grid pane, whose page shows several sessions).
 */
export function useMessageQuery(inUrl = true) {
  const url = useTabQueryUrl();
  return useTableQuery({
    defaults: MESSAGE_FILTERS,
    url: inUrl ? url : undefined,
    validate: {
      from: (value) => DAY.test(value),
      to: (value) => DAY.test(value),
      overdue: (value) => value === '1',
    },
  });
}

/**
 * Whether a message matches the search (text, summary, from, to and kind, case-insensitive) and
 * falls in the day range, by the Kyiv day the Time column shows; with Overdue on, only an
 * overdue one.
 */
export function matchesMessage(row: MessageRow, filters: MessageFilters): boolean {
  if (filters.overdue && !isOverdue(row)) return false;
  if (filters.from || filters.to) {
    const day = (formatTimestamp(row.sent) ?? '').slice(0, 10);
    if (filters.from && day < filters.from) return false;
    if (filters.to && day > filters.to) return false;
  }
  const needle = filters.q.trim().toLowerCase();
  if (!needle) return true;
  const summary = row.via === 'claude' ? (row.summary ?? '') : '';
  return [row.text, summary, row.from, row.to, row.kind ?? ''].some((field) =>
    field.toLowerCase().includes(needle),
  );
}

export const MessageFilterBar = memo(function MessageFilterBar({
  query,
  overdue,
}: {
  query: Pick<TableQuery<MessageFilters>, 'value' | 'set' | 'reset' | 'valueFiltered'>;
  /** How many messages of the table's scope are overdue; undefined until they are read. */
  overdue?: number;
}) {
  const { value, set, reset, valueFiltered } = query;
  return (
    <FilterBar filtered={valueFiltered} onClear={reset}>
      <Input.Search
        aria-label="Search messages"
        placeholder="Text, from, to or kind"
        allowClear
        value={value.q}
        onChange={(event) => set({ q: event.target.value })}
        style={{ width: 260 }}
      />
      <FilterField label="From day">
        {(id) => (
          <Input
            id={id}
            type="date"
            value={value.from}
            onChange={(event) => set({ from: event.target.value })}
            style={{ width: 160 }}
          />
        )}
      </FilterField>
      <FilterField label="To day">
        {(id) => (
          <Input
            id={id}
            type="date"
            value={value.to}
            onChange={(event) => set({ to: event.target.value })}
            style={{ width: 160 }}
          />
        )}
      </FilterField>
      <Checkbox
        checked={value.overdue === '1'}
        onChange={(event) => set({ overdue: event.target.checked ? '1' : '' })}
      >
        {overdue === undefined ? 'Overdue' : `Overdue (${formatCount(overdue)})`}
      </Checkbox>
    </FilterBar>
  );
});
