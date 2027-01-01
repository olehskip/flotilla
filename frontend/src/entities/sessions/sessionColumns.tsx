import { VSCodeLink } from '../../app/VSCodeLink';
import type { ColumnType, ColumnsType, SortOrder } from 'antd/es/table/interface';
import { Badge, Flex, Tag, Tooltip } from 'antd';
import { EmptyValue, formatTimestamp, type TableQuery } from '#board-ui';
import type { Key, ReactNode } from 'react';
import { Link } from '../../app/router';
import * as cells from './cells';
import { sessionCells, stopRowClick, sessionRowPath } from './sessionCells';
import { notesCount } from '../notes/model';
import type { Pair } from '../graph/model';
import { SpeaksWithEditor } from '../graph/SpeaksWith';
import { summaryLine } from './summary';
import { FlagsEditor, flagsSortKey, isFlag } from './flags';
import { formatDuration } from './format';
import {
  ATTENTION_REASONS,
  EFFORTS,
  isLiveRun,
  missingHandoffText,
  showsHandoffWarning,
  tokenTotal,
  type SessionRow as Row,
} from './model';
import { SessionActions } from './SessionActions';
import { DriverTag } from './driver';

const action = (control: ReactNode) => <span {...stopRowClick}>{control}</span>;

export const NEEDS_ATTENTION = 'any';
export const attentionOptions = [
  { value: NEEDS_ATTENTION, label: 'Needs attention' },
  ...ATTENTION_REASONS.map((reason) => ({ value: reason, label: reason })),
];

const STATUSES = ['waiting', 'busy', 'idle', 'shell', 'unknown'] as const;
const HARNESS_STATES = ['current', 'stale', 'pending', 'unknown'] as const;

const FILTER_VALUE = {
  state: cells.sessionState,
  status: (row: Row) => row.status,
  harness: (row: Row) => row.harness.state,
  model: (row: Row) => row.model,
  effort: (row: Row) => row.effort,
};
type ColumnFilter = keyof typeof FILTER_VALUE;
const filterKeys = Object.keys(FILTER_VALUE) as ColumnFilter[];

const rank = (order: readonly string[], value: string) => {
  const index = order.indexOf(value);
  return index === -1 ? order.length : index;
};

const WORKING = 3;

function activityRank({ activity, background_tasks, runs, status }: Row): number | null {
  const phase = activity?.phase;
  if (phase === 'waiting_input') return 2;
  if (phase && ['model', 'preparing', 'typing', 'tool', 'subagents', 'retrying'].includes(phase))
    return WORKING;
  // A busy session reads idle while its next block streams: still working, or rows would jump.
  if (activity && status === 'busy') return WORKING;
  if (runs?.some(isLiveRun) || (activity && background_tasks?.length)) return 1;
  return activity ? 0 : null;
}

/** What orders equally active sessions; working ones have none, so they don't jump on each call. */
function activeSince(row: Row): number | null {
  const since = row.activity?.since;
  return !since || activityRank(row) === WORKING ? null : Date.parse(since);
}

/** The value each sortable column sorts by; null sorts last in both directions (spec T2, F3). */
const SORT_VALUE = {
  name: (row: Row) => row.name,
  flags: (row: Row) => flagsSortKey(row.flags),
  state: (row: Row) => rank(cells.SESSION_STATES, cells.sessionState(row)),
  status: (row: Row) => rank(STATUSES, row.status),
  model: (row: Row) => row.model,
  effort: (row: Row) => (row.effort === null ? null : rank(EFFORTS, row.effort)),
  harness: (row: Row) => (row.harness.behind === null ? null : -row.harness.behind),
  busy: (row: Row) => row.usage.busy_s,
  tokens: (row: Row) => tokenTotal(row.usage.tokens),
  cost: (row: Row) => row.usage.cost_usd,
  context: (row: Row) => row.context?.pct ?? null,
  notes: (row: Row) => row.notes.filter((note) => !note.done).length,
  activity: activityRank,
  created: (row: Row) => Date.parse(row.started),
  dir: (row: Row) => row.dir,
} satisfies Record<string, (row: Row) => SortValue>;

type SortKey = keyof typeof SORT_VALUE;

const SORT_PARAM = new RegExp(`^-?(${Object.keys(SORT_VALUE).join('|')})$`);

export const DEFAULT_SORT = '-activity';

export function resolveSort(url: string | null, saved: string | null): string {
  return [url, saved].find((sort) => sort !== null && SORT_PARAM.test(sort)) ?? DEFAULT_SORT;
}

export type ChildGroupSummary = { total: number; busy: number; attention: number };

export const TABLE_DEFAULTS = {
  q: '',
  attention: null as string | null,
  show: [] as string[],
  hide: [] as string[],
  stale: false,
  children: false,
  workspace: [] as string[],
  state: [] as string[],
  status: [] as string[],
  harness: [] as string[],
  model: [] as string[],
  effort: [] as string[],
  sort: null as string | null,
};

export type TableValues = typeof TABLE_DEFAULTS;

const among = (values: readonly string[]) => (value: string) => values.includes(value);

export const TABLE_VALIDATE = {
  attention: among([NEEDS_ATTENTION, ...ATTENTION_REASONS]),
  show: isFlag,
  hide: isFlag,
  state: among(cells.SESSION_STATES),
  status: among(STATUSES),
  harness: among(HARNESS_STATES),
  workspace: (value: string) => /^w\d+$/.test(value),
  sort: (value: string) => SORT_PARAM.test(value),
};

const overlaps = (items: string[], selected: string[]) => items.some(among(selected));

export function filterRows(rows: Row[], query: TableValues): Row[] {
  const needle = query.q.trim().toLowerCase();
  const { attention, show, hide, workspace, stale } = query;
  return rows.filter((row) => {
    const { name, title, summary, claude_name, dir, branch } = row;
    if (needle) {
      const plain = summary.replace(/\*\*|`/g, '');
      const fields = [name, title, summary, plain, claude_name, dir, branch];
      if (!fields.some((field) => field?.toLowerCase().includes(needle))) return false;
    }
    if (attention === NEEDS_ATTENTION && !row.attention.length) return false;
    if (attention !== null && attention !== NEEDS_ATTENTION && !among(row.attention)(attention))
      return false;
    if ((show.length && !overlaps(row.flags, show)) || overlaps(row.flags, hide)) return false;
    if (stale && row.harness.state !== 'stale') return false;
    if (workspace.length && !overlaps(row.workspaces, workspace)) return false;
    return filterKeys.every((key) => {
      const value = FILTER_VALUE[key](row);
      return !query[key].length || (value !== null && query[key].includes(value));
    });
  });
}

type SortValue = string | number | null;
function compareValues(left: SortValue, right: SortValue, descending: boolean) {
  if (left === null || right === null) return left === right ? 0 : left === null ? 1 : -1;
  const order = left < right ? -1 : left > right ? 1 : 0;
  return descending ? -order : order;
}

/**
 * The rows in the order of `sort`; rows without a value stay last, ties keep the name order.
 * Equally active rows go by when that began (spec A1).
 */
export function sortRows(rows: Row[], sort: string): Row[] {
  const descending = sort.startsWith('-');
  const key = sort.replace(/^-/, '') as SortKey;
  const value = SORT_VALUE[key];
  return [...rows].sort(
    (a, b) =>
      compareValues(value(a), value(b), descending) ||
      (key === 'activity' ? compareValues(activeSince(a), activeSince(b), descending) : 0) ||
      a.name.localeCompare(b.name),
  );
}

export function tableChange(
  filters: Record<string, (string | number | boolean | bigint)[] | null>,
  sorter: { columnKey?: Key; order?: SortOrder } | { columnKey?: Key }[],
  action: string,
): Partial<TableValues> {
  if (action === 'sort' && !Array.isArray(sorter)) {
    const column = String(sorter.columnKey);
    return {
      sort: sorter.order ? `${sorter.order === 'descend' ? '-' : ''}${column}` : null,
    };
  }
  if (action !== 'filter') return {};
  return Object.fromEntries(filterKeys.map((key) => [key, (filters[key] ?? []).map(String)]));
}

// A child match keeps its parent visible and expands it, even if the parent didn't match.
export function groupSessionRows(scope: Row[], query: TableValues, sort: string) {
  const childrenByParent = new Map<string, Row[]>();
  const childSummaries = new Map<string, ChildGroupSummary>();
  const names = new Set(scope.map((row) => row.name));
  const matches = new Set(filterRows(scope, query));
  const expanded = new Set<string>();
  const active =
    query.q.trim() ||
    query.attention !== null ||
    query.stale ||
    ([...filterKeys, 'show', 'hide', 'workspace'] as const).some((key) => query[key].length);
  const topLevelScope = query.children
    ? scope
    : scope.filter((row) => {
        const parent = row.parent;
        if (parent == null || !names.has(parent)) return true;
        const siblings = childrenByParent.get(parent) ?? [];
        siblings.push(row);
        childrenByParent.set(parent, siblings);
        if (active && matches.has(row)) expanded.add(parent);
        return false;
      });
  for (const [parent, children] of childrenByParent) {
    childSummaries.set(parent, {
      total: children.length,
      busy: children.filter((row) => row.status === 'busy').length,
      attention: children.filter((row) => row.attention.length).length,
    });
    const selected = expanded.has(parent) ? children.filter((row) => matches.has(row)) : children;
    childrenByParent.set(parent, sortRows(selected, sort));
  }
  const visible = topLevelScope.filter((row) => matches.has(row) || expanded.has(row.name));
  return {
    topLevelScope,
    rows: sortRows(visible, sort),
    childrenByParent,
    childSummaries,
    autoExpandedKeys: [...expanded],
  };
}

function ChildSummaryTag({ summary }: { summary: ChildGroupSummary }) {
  const parts = [`${summary.total} ${summary.total === 1 ? 'agent' : 'agents'}`];
  if (summary.busy > 0) parts.push(`${summary.busy} busy`);
  if (summary.attention > 0) parts.push(`${summary.attention} attention`);
  const color = summary.attention > 0 ? 'warning' : summary.busy > 0 ? 'processing' : 'default';
  return <Tag color={color}>{parts.join(' · ')}</Tag>;
}

type ColumnProps = {
  allRows: Row[];
  allSessions: string[];
  graphEdges: Pair[] | undefined;
  query: TableQuery<TableValues>;
  sort: string;
  allFlags: string[];
  refresh: () => Promise<unknown>;
  childSummaries?: Map<string, ChildGroupSummary>;
};
export function sessionColumns(props: ColumnProps): ColumnsType<Row> {
  const { allRows, allSessions, query, sort, refresh, childSummaries } = props;
  const editors = { sessions: allSessions, pairs: props.graphEdges, refresh };
  function column(key: string, title: string, render: (row: Row) => ReactNode): ColumnType<Row> {
    const col: ColumnType<Row> = { key, title, render: (_, row) => render(row) };
    if (key === 'name') col.fixed = 'left';
    if (key === 'actions') col.fixed = 'right';
    if (['notes', 'busy', 'tokens', 'cost'].includes(key)) col.align = 'right';
    if (Object.hasOwn(SORT_VALUE, key)) {
      col.sorter = true;
      col.sortDirections =
        key === 'activity' || key === 'created'
          ? ['descend', 'ascend', 'descend']
          : ['ascend', 'descend', 'ascend'];
      col.sortOrder = sort === key ? 'ascend' : sort === `-${key}` ? 'descend' : null;
    }
    if (Object.hasOwn(FILTER_VALUE, key)) {
      const filter = key as ColumnFilter;
      const selected = query.value[filter];
      const present = new Set(allRows.map(FILTER_VALUE[filter]).filter((v) => v !== null));
      const values = [...present, ...selected.filter((v) => !present.has(v))].sort();
      col.filters = values.map((value) => ({ text: value, value }));
      col.filteredValue = selected.length ? selected : null;
    }
    return col;
  }
  const names = new Set(allSessions);
  const shared = new Map<Row, ReturnType<typeof sessionCells>>();
  function forRow(row: Row) {
    if (!shared.has(row)) shared.set(row, sessionCells(row, refresh));
    return shared.get(row)!;
  }
  return [
    column('name', 'Name', (row) => {
      const summary = childSummaries?.get(row.name);
      const to = sessionRowPath(row, names);
      return (
        <Flex gap={4} align="center" wrap={false} {...stopRowClick}>
          <Link to={to}>{row.title || row.name}</Link>
          {!!row.chat_unread_count && (
            <Badge count={row.chat_unread_count} size="small" title="Unread replies" />
          )}
          {row.title && <span className="pk-text-secondary pk-mono">{row.name}</span>}
          {row.parent && <Tag>in {row.parent}</Tag>}
          {forRow(row).isolated}
          <DriverTag session={row} />
          {summary && <ChildSummaryTag summary={summary} />}
        </Flex>
      );
    }),
    column('activity', 'Activity', (row) => forRow(row).activity),
    column('created', 'Created', (row) => {
      const created = formatTimestamp(row.started);
      return <span title={created ?? undefined}>{created?.slice(0, 16)}</span>;
    }),
    column('dir', 'Folder', (row) => (
      <Flex align="center" gap={4}>
        <div className="pk-mono pk-truncate" style={{ maxWidth: 240 }} title={row.dir}>
          {row.dir}
        </div>
        <VSCodeLink path={row.dir} />
      </Flex>
    )),
    column('summary', 'Summary', (row) =>
      row.summary.trim() ? (
        <div className="pk-truncate" style={{ maxWidth: 280 }} title={row.summary}>
          {summaryLine(row.summary)}
        </div>
      ) : (
        <EmptyValue />
      ),
    ),
    column('flags', 'Flags', ({ name, flags }) =>
      action(<FlagsEditor {...{ name, flags, refresh }} allFlags={props.allFlags} />),
    ),
    column('speaks_to', 'Speaks with', ({ name }) =>
      action(<SpeaksWithEditor name={name} {...editors} />),
    ),
    column('state', 'State', (row) => forRow(row).state),
    column('status', 'Status', (row) => (
      <>
        {forRow(row).status}
        {forRow(row).incident}
        {showsHandoffWarning(row) && (
          <Tooltip title={missingHandoffText(row.compact_reason)}>
            <Tag color="warning">Compact handoff unavailable</Tag>
          </Tooltip>
        )}
      </>
    )),
    column('context', 'Context', (row) => forRow(row).context),
    column('attention', 'Attention', (row) => forRow(row).attention),
    column('model', 'Model', (row) => row.model ?? <EmptyValue>unknown</EmptyValue>),
    column('effort', 'Effort', (row) => row.effort ?? <EmptyValue>unknown</EmptyValue>),
    column('harness', 'Harness', (row) => <cells.HarnessTag harness={row.harness} />),
    column('notes', 'Notes', (row) => <span title="open/total">{notesCount(row.notes)}</span>),
    { key: 'role', title: 'Role', dataIndex: 'role' },
    column('busy', 'Busy time', (row) => formatDuration(row.usage.busy_s)),
    column('tokens', 'Tokens', ({ usage }) =>
      cells.tokenCount(tokenTotal(usage.tokens), usage.cache_hit_rate),
    ),
    column('cost', 'Cost', (row) => forRow(row).cost),
    column('actions', 'Actions', (row) =>
      action(<SessionActions session={row} refresh={refresh} />),
    ),
  ];
}
