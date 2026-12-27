import { AppstoreOutlined, CheckSquareOutlined, SyncOutlined } from '@ant-design/icons';
import { Button, Checkbox, Drawer, Flex, Input, Select, Table, type TableProps } from 'antd';
import type { SelectProps } from 'antd';
import * as ui from '#board-ui';
import { keepEqual } from '../../api/keepEqual';
import { useStableCallback } from '../../ui/useStableCallback';
import { memo, useMemo, useRef, useLayoutEffect, useState, type ReactNode } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import * as router from '../../app/router';
import { useTabQueryUrl } from '../../app/tabs';
import { RELOAD_PICKED_KEY, reloadPicked } from '../harness/operations';
import { collapseTitle, type CollapseControl } from '../../ui/CollapseArrow';
import { useNarrow } from '../../ui/useNarrow';
import { BOARD_POLL_MS, useBoard } from './board';
import { sessionCells, stopRowClick, sessionRowPath } from './sessionCells';
import { DriverTag } from './driver';
import { SessionActions } from './SessionActions';
import { SessionCards } from './SessionCards';
import { FlagTag, usedFlags } from './flags';
import type { SessionRow } from './model';
import * as sessions from './sessionColumns';
import { saveSort, useSavedSort } from './sortChoice';

const openPath = (path: string) =>
  router.openOnClick((background) => router.navigate(path, { background }));
const rowLink = (path: string) => ({ className: 'flotilla-row-link', ...openPath(path) });
const count = (n: number) => (n ? ` (${n})` : '');

export function useSessionsQuery() {
  return ui.useTableQuery({
    defaults: sessions.TABLE_DEFAULTS,
    url: useTabQueryUrl(),
    ignore: ['sort'],
    validate: sessions.TABLE_VALIDATE,
  });
}

const ChildRow = memo(function ChildRow({
  parent,
  child,
  refresh,
}: {
  parent: string;
  child: SessionRow;
  refresh: () => Promise<unknown>;
}) {
  const { name, title } = child;
  const to = router.childSessionPath(parent, name);
  const cells = sessionCells(child, refresh);
  return (
    <Flex key={name} gap={10} align="center" wrap {...rowLink(to)}>
      <Flex gap={6} align="center" {...stopRowClick}>
        <router.Link to={to}>{title || name}</router.Link>
        {title && <span className="pk-text-secondary pk-mono">{name}</span>}
      </Flex>
      <DriverTag session={child} />
      {cells.isolated}
      {cells.state}
      {cells.status}
      {cells.incident}
      {cells.activity}
      {cells.context}
      {cells.attention}
      {cells.cost}
      <span {...stopRowClick}>
        <SessionActions session={child} refresh={refresh} />
      </span>
    </Flex>
  );
});

type Props = {
  title: string;
  rows: SessionRow[];
  query: ui.TableQuery<sessions.TableValues>;
  extra?: ReactNode;
  workspaceFilter: boolean;
  extraColumns?: TableProps<SessionRow>['columns'];
  openInGrid?: boolean;
  collapse?: CollapseControl;
  empty: string;
};

// Both boardRows and the URL query adapter return fresh JSON on parent renders.
function useSharedValue<T>(value: T) {
  const previous = useRef(value);
  const shared = useMemo(() => keepEqual(previous.current, value), [value]);
  useLayoutEffect(() => {
    previous.current = shared;
  }, [shared]);
  return shared;
}

const Cards = memo(SessionCards);
const DesktopTable = memo(function DesktopTable({
  rows,
  columns,
  expandable,
  chosen,
  onChosen,
  names,
  set,
  loading,
  error,
  empty,
  filtered,
  onClear,
}: {
  rows: SessionRow[];
  columns: TableProps<SessionRow>['columns'];
  expandable: TableProps<SessionRow>['expandable'];
  chosen: string[];
  onChosen?: (names: string[]) => void;
  names: Set<string>;
  set: Props['query']['set'];
  loading: boolean;
  error: boolean;
  empty: string;
  filtered: boolean;
  onClear: () => void;
}) {
  const emptyText = (
    <ui.TableEmpty noun="sessions" {...{ empty, loading, error, filtered, onClear }} />
  );
  return (
    <Table<SessionRow>
      {...ui.useTableProps()}
      pagination={false}
      loading={loading}
      locale={{ emptyText }}
      rowKey="name"
      dataSource={rows}
      {...{ columns, expandable }}
      onChange={(_, filters, sorter, change) => {
        const patch = sessions.tableChange(filters, sorter, change.action);
        if (patch.sort) saveSort(patch.sort);
        set(patch);
      }}
      rowSelection={
        onChosen
          ? {
              selectedRowKeys: chosen,
              onChange: (keys) => onChosen(keys.map(String)),
              fixed: true,
              onCell: () => stopRowClick,
            }
          : undefined
      }
      onRow={(row) => rowLink(sessionRowPath(row, names))}
    />
  );
});

export function SessionsTable(props: Props) {
  const { title, query, extra, collapse, empty, openInGrid = false } = props;
  const { value, set, reset, isFiltered, valueFiltered } = query;
  const [checked, setChecked] = useState<string[]>([]);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [manualExpanded, setManualExpanded] = useState<string[]>([]);
  const [dismissedAuto, setDismissedAuto] = useState<string[]>([]);
  const narrow = useNarrow();
  const scope = useSharedValue(props.rows);
  const applied = useSharedValue(query.query);
  const stableSet = useStableCallback(query.set);
  const stableReset = useStableCallback(reset);
  const stableQuery = useMemo(
    () => ({
      value: applied,
      query: applied,
      set: stableSet,
      reset: stableReset,
      isFiltered,
      valueFiltered,
      activeCount: query.activeCount,
      resetKey: query.resetKey,
    }),
    [applied, stableSet, stableReset, isFiltered, valueFiltered, query.activeCount, query.resetKey],
  );
  const chosen = useMemo(() => {
    if (!checked.length) return checked;
    const available = new Set(scope.map((row) => row.name));
    return checked.filter((name) => available.has(name));
  }, [checked, scope]);
  const { board, workspaces, graphEdges, polling, refresh } = useBoard();
  const allFlags = useSharedValue(useMemo(() => usedFlags(scope), [scope]));
  const sessionNames = useSharedValue(
    useMemo(() => Object.keys(board.data?.sessions ?? {}), [board.data?.sessions]),
  );
  const allSessions = useMemo(() => [...sessionNames].sort(), [sessionNames]);
  const names = useMemo(() => new Set(allSessions), [allSessions]);
  const flagOptions = useMemo(
    () => allFlags.map((flag) => ({ value: flag, label: flag })),
    [allFlags],
  );
  const sort = sessions.resolveSort(applied.sort, useSavedSort());
  const { topLevelScope, rows, childrenByParent, childSummaries, autoExpandedKeys } = useMemo(
    () => sessions.groupSessionRows(scope, applied, sort),
    [scope, applied, sort],
  );
  const autoKey = autoExpandedKeys.join('\n');
  const [prevAutoKey, setPrevAutoKey] = useState(autoKey);
  if (prevAutoKey !== autoKey) {
    setPrevAutoKey(autoKey);
    setDismissedAuto([]);
  }
  const expandable = useMemo<TableProps<SessionRow>['expandable']>(() => {
    const dismissed = new Set(dismissedAuto);
    return applied.children
      ? undefined
      : {
          childrenColumnName: '__nested',
          expandedRowKeys: [
            ...new Set([
              ...manualExpanded.filter((name) => childrenByParent.has(name)),
              ...autoExpandedKeys.filter((name) => !dismissed.has(name)),
            ]),
          ],
          rowExpandable: ({ name }) => !!childrenByParent.get(name)?.length,
          onExpand: (expanded, { name }) => {
            const add = (prev: string[]) => (prev.includes(name) ? prev : [...prev, name]);
            const remove = (prev: string[]) => prev.filter((item) => item !== name);
            setManualExpanded(expanded ? add : remove);
            if (expanded || autoExpandedKeys.includes(name))
              setDismissedAuto(expanded ? remove : add);
          },
          expandedRowRender: ({ name }) => (
            <Flex vertical gap={6}>
              {childrenByParent.get(name)?.map((child) => (
                <ChildRow key={child.name} parent={name} child={child} refresh={refresh} />
              ))}
            </Flex>
          ),
        };
  }, [
    applied.children,
    dismissedAuto,
    manualExpanded,
    childrenByParent,
    autoExpandedKeys,
    refresh,
  ]);
  const idle = useMemo(
    () =>
      rows
        .filter(
          (row) => row.running && row.status === 'idle' && row.kind !== 'screen' && !row.reloading,
        )
        .map((row) => row.name),
    [rows],
  );
  const confirm = ui.useConfirmAction();
  const loading = confirm.pending(RELOAD_PICKED_KEY);
  const pickIdle = { disabled: !idle.length, onClick: () => setChecked(idle) };
  const reload = {
    disabled: !chosen.length && !loading,
    loading,
    onClick: () => void reloadPicked(confirm, chosen, refresh),
  };
  const grid = router.openOnClick((background) =>
    router.navigate(router.gridPath(chosen), { background }),
  );
  const columns = useMemo(() => {
    const columns = sessions.sessionColumns({
      allRows: scope,
      allSessions,
      graphEdges: graphEdges.data?.edges,
      query: stableQuery,
      sort,
      allFlags,
      refresh,
      childSummaries: applied.children ? undefined : childSummaries,
    });
    // These cells also read data outside their row. Workspace columns own their closures.
    for (const column of columns) {
      if (!['name', 'flags', 'speaks_to'].includes(String(column.key)))
        column.shouldCellUpdate = (next, prev) => next !== prev;
    }
    columns.splice(columns.length - 1, 0, ...(props.extraColumns ?? []));
    return columns;
  }, [
    scope,
    allSessions,
    graphEdges.data?.edges,
    stableQuery,
    sort,
    allFlags,
    refresh,
    applied.children,
    childSummaries,
    props.extraColumns,
  ]);
  const search = (
    <Input.Search
      aria-label="Search sessions"
      placeholder="Name, summary, folder"
      allowClear
      value={value.q}
      onChange={(event) => set({ q: event.target.value })}
      style={{ width: narrow ? '100%' : 240 }}
    />
  );
  function select<T>(label: string, props: SelectProps<T>) {
    return (
      <ui.FilterField label={label}>
        {(id) => <Select id={id} allowClear {...props} />}
      </ui.FilterField>
    );
  }
  function multi(key: 'show' | 'hide' | 'workspace', label: string, placeholder: string) {
    const flags: SelectProps<string[]> = {
      options: flagOptions,
      tagRender: ({ value, onClose }) => <FlagTag flag={String(value)} onClose={onClose} />,
    };
    return select<string[]>(label, {
      mode: 'multiple',
      placeholder,
      value: value[key],
      style: { minWidth: 180 },
      onChange: (values) => set({ [key]: values }),
      ...(key === 'workspace'
        ? {
            options: (workspaces.data ?? []).map(({ id, name }) => ({ value: id, label: name })),
            showSearch: { optionFilterProp: 'label' },
          }
        : flags),
    });
  }
  const toggle = (key: 'stale' | 'children', label: string) => (
    <Checkbox checked={value[key]} onChange={(event) => set({ [key]: event.target.checked })}>
      {label}
    </Checkbox>
  );
  const filters = (
    <>
      {select('Attention', {
        placeholder: 'All sessions',
        options: sessions.attentionOptions,
        value: value.attention,
        onChange: (attention) => set({ attention: attention ?? null }),
        style: { minWidth: 200 },
      })}
      {multi('show', 'Show only', 'Any flags')}
      {multi('hide', 'Hide', 'No flags')}
      {props.workspaceFilter && multi('workspace', 'Workspace', 'Any workspace')}
      {toggle('stale', 'Stale harness')}
      {toggle('children', 'Show child agents')}
    </>
  );
  const filterCount = query.activeCount - (applied.q.trim() ? 1 : 0);
  const collapsed = collapse?.collapsed ?? false;
  const status = { resource: board, intervalMs: BOARD_POLL_MS, onRetry: polling.refresh };
  const countProps = {
    shown: rows.length,
    total: isFiltered ? topLevelScope.length : undefined,
    noun: ['session', 'sessions'] as const,
  };

  return (
    <>
      <ui.TableSection
        className={collapsed ? 'flotilla-section-collapsed' : undefined}
        title={collapseTitle(title, collapse, title)}
        count={board.data && countProps}
        extra={
          collapsed ? undefined : openInGrid ? (
            <>
              <Button icon={<AppstoreOutlined />} disabled={!chosen.length} {...grid}>
                Open in grid{count(chosen.length)}
              </Button>
              <HoverTooltip title={idle.length ? null : 'No idle sessions'}>
                <Button icon={<CheckSquareOutlined />} {...pickIdle}>
                  Pick idle
                </Button>
              </HoverTooltip>
              <Button icon={<SyncOutlined />} {...reload}>
                Reload picked{count(chosen.length)}
              </Button>
              {extra}
            </>
          ) : (
            extra
          )
        }
        toolbar={
          collapsed ? undefined : narrow ? (
            <Flex gap={8} align="center">
              {search}
              <Button size="large" onClick={() => setFiltersOpen(true)}>
                Filters{count(filterCount)}
              </Button>
            </Flex>
          ) : (
            <ui.FilterBar filtered={valueFiltered} onClear={reset}>
              {search}
              {filters}
            </ui.FilterBar>
          )
        }
        status={!collapsed && <ui.ResourceStatus what="sessions" {...status} />}
      >
        {!collapsed &&
          (narrow ? (
            <Cards
              rows={rows}
              chosen={chosen}
              onChosen={openInGrid ? setChecked : undefined}
              childrenByParent={applied.children ? undefined : childrenByParent}
              allSessions={names}
              empty={isFiltered ? 'No sessions match these filters.' : empty}
            />
          ) : (
            <DesktopTable
              {...{ rows, columns, expandable, chosen, names, empty }}
              set={stableSet}
              onClear={stableReset}
              filtered={isFiltered}
              loading={board.loading && !board.data}
              error={!!board.error && !board.data}
              onChosen={openInGrid ? setChecked : undefined}
            />
          ))}
      </ui.TableSection>
      <Drawer
        title="Filters"
        placement="bottom"
        size="large"
        open={filtersOpen}
        onClose={() => setFiltersOpen(false)}
        extra={
          valueFiltered && (
            <Button type="link" onClick={reset}>
              Clear filters
            </Button>
          )
        }
      >
        <Flex vertical gap={12} className="flotilla-filters-sheet">
          {filters}
        </Flex>
      </Drawer>
    </>
  );
}
