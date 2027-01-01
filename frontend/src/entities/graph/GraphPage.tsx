import { pageStatus } from '../messages/pageStatus';
import { snapshotReload } from '../../ui/board/popups';
import * as UI from '#board-ui';
import * as Ant from 'antd';
import type { Workspace } from '../workspaces/model';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { keepEqual, useSharedValue } from '../../api/keepEqual';
import { useStableCallback } from '../../ui/useStableCallback';
import { MessagesTable } from '../messages/MessagesTable';
import type { MessageRow } from '../messages/model';
import { navigate, sessionPath } from '../../app/router';
import { SessionLink } from '../sessions/SessionLink';
import { useBoard } from '../sessions/board';
import { usePageActive } from '../../app/tabs';
import * as prefs from './graphPrefs';
import { GraphLegend, GraphView } from './GraphView';
import * as graph from './model';
import { AddPairRow, ManagePair, confirmAddPair, confirmRemovePair, removePairKey } from './pairs';

const intervalMs = 3000;
const windows = ['1h', { label: 'Today', value: 'today' }, '7d', { label: 'All', value: 'all' }];
const onNode = (node: graph.GraphNode, background: boolean) =>
  navigate(sessionPath(node.id), { background });

function useEdgeClock(edges: graph.GraphEdge[] | undefined, active: boolean) {
  const [now, setNow] = useState<number>();
  const recent = useCallback(
    (at: number) => edges?.some(({ last }) => at - Date.parse(last) <= 360_000),
    [edges],
  );
  const ticking = active && recent(now ?? Date.now());
  useEffect(() => {
    if (!ticking) return setNow(undefined);
    const tick = () => {
      const at = Date.now();
      setNow(recent(at) ? at : undefined);
    };
    tick();
    const id = window.setInterval(tick, 10_000);
    return () => window.clearInterval(id);
  }, [ticking, recent]);
  return ticking ? now : undefined;
}

function toggle(label: string, checked: boolean, onChange: (value: boolean) => void) {
  return (
    <Ant.Space size={4}>
      <Ant.Switch aria-label={label} checked={checked} onChange={onChange} />
      <span>{label}</span>
    </Ant.Space>
  );
}

const GraphFilters = memo(function GraphFilters({
  workspaces,
  workspace,
  window,
  search,
  hideStopped,
}: Omit<prefs.GraphPrefs, 'workspace'> & { workspaces: Workspace[] | null; workspace?: string }) {
  return (
    <Ant.Flex gap={12} wrap align="center">
      <Ant.Segmented
        aria-label="Traffic window"
        options={windows}
        value={window}
        onChange={(value) => prefs.setGraphWindow(value as graph.GraphWindow)}
      />
      {toggle('Hide stopped', hideStopped, prefs.setGraphHideStopped)}
      <Ant.Select
        allowClear
        aria-label="Workspace filter"
        placeholder="All workspaces"
        value={workspace}
        options={workspaces?.map(({ name, id }) => ({ label: name, value: id })) ?? []}
        onChange={(value) => prefs.setGraphWorkspace(value ?? null)}
        style={{ minWidth: 180 }}
      />
      <Ant.Input
        allowClear
        aria-label="Search nodes"
        placeholder="Filter nodes"
        value={search}
        onChange={(event) => prefs.setGraphSearch(event.target.value)}
        style={{ width: 200, maxWidth: '100%' }}
      />
    </Ant.Flex>
  );
});

export function GraphPage() {
  const resource = UI.useResource<graph.EditableGraph>();
  const { data, reset } = resource;
  const messages = UI.useResource<MessageRow[]>();
  const confirm = UI.useConfirmAction();
  const pageActive = usePageActive();
  const enabled = !UI.usePopupsOpen() && pageActive;
  const { window, workspace, search, hideStopped } = prefs.useGraphPrefs();
  const { board, workspaces, refresh } = useBoard();
  const display = useSharedValue(
    useMemo(
      () =>
        Object.fromEntries(
          (data?.nodes ?? []).map((node) => {
            const session = board.data?.sessions[node.id];
            return [
              node.id,
              {
                ...graph.nodeStatusDisplay(node, session),
                running: session?.running ?? !!node.running,
              },
            ];
          }),
        ),
      [data?.nodes, board.data?.sessions],
    ),
  );
  const active = workspaces.data?.find((ws) => ws.id === workspace);
  const [agents, setAgents] = useState(false);
  const [selection, select] = useState<graph.Pair | graph.GraphEdge | null>(null);
  const [note, onDragCancel] = useState<string | null>(null);
  const previous = useRef<graph.EditableGraph | null>(null);
  useEffect(() => {
    previous.current = null;
    reset();
  }, [reset, agents]);
  const load = (poll?: AbortSignal) =>
    resource.load(async (own) => {
      const signal = poll ? AbortSignal.any([own, poll]) : own;
      const next = await graph.fetchEditableGraph(agents, signal, graph.windowSince(window));
      previous.current = keepEqual(previous.current, next);
      return previous.current;
    });
  const scope = `${Number(agents)}:${window}`;
  const polling = UI.usePolling(load, { intervalMs, timeoutMs: 10_000, enabled, scope });
  const reload = useStableCallback(() => Promise.all([load(), refresh()]));
  const nowMs = useEdgeClock(data?.edges, enabled);
  const sessions = useMemo(
    () => new Set(data?.nodes.filter((n) => n.flotilla).map((n) => n.id)),
    [data?.nodes],
  );
  const names = useMemo(() => [...sessions].sort(), [sessions]);
  const renderEnd = useCallback(
    (end: string) => <SessionLink end={end} sessions={sessions} />,
    [sessions],
  );
  const edge = Array.isArray(selection) ? null : selection;
  const allowed = Array.isArray(selection) ? selection : null;
  const pair =
    allowed && data?.pairs.some((p) => graph.isDirect(p, allowed[0], allowed[1])) ? allowed : null;
  const loadMessages = useStableCallback((item: graph.GraphEdge) =>
    messages.load((signal) => graph.fetchPairMessages(item, sessions, signal)),
  );
  const reloadMessages = () => (edge ? loadMessages(edge) : Promise.resolve());
  const onEdge = useStableCallback((item: graph.GraphEdge) => {
    select(item);
    messages.reset();
    void loadMessages(item);
  });
  const onAddPairDrop = useStableCallback((from: string, to: string) => {
    onDragCancel(null);
    void confirmAddPair(confirm, [from, to], reload);
  });
  const include = toggle('Include subagents', agents, (value) => {
    setAgents(value);
    select(null);
  });
  const { heading, status } = pageStatus(
    'Graph',
    { resource, intervalMs },
    polling,
    'other',
    include,
    'Who speaks to whom',
  );
  const messageActions = snapshotReload(
    messages,
    'Messages of the pair',
    reloadMessages,
    'Reload messages of the pair',
  );
  const controls = { onNode, onEdge, onPair: select, onAddPairDrop, onDragCancel };
  const filters = { hideStopped, search, workspaceSessions: active?.sessions ?? null };
  return (
    <>
      {heading}
      <Ant.Flex vertical gap={16}>
        {status}
        <GraphFilters
          workspaces={workspaces.data}
          workspace={active?.id}
          window={window}
          search={search}
          hideStopped={hideStopped}
        />
        {data && (
          <Ant.Flex gap={8} wrap align="center">
            <span>Add pair</span>
            <AddPairRow sessions={names} refresh={reload} />
          </Ant.Flex>
        )}
        {note && (
          <Ant.Alert
            type="info"
            showIcon
            closable
            onClose={() => onDragCancel(null)}
            title={note}
          />
        )}
        <Ant.Card size="small" loading={resource.loading && !data} title={<GraphLegend />}>
          {data && (
            <GraphView
              graph={data}
              pairs={data.pairs}
              sessions={display}
              {...filters}
              selected={edge && graph.edgeKey(edge)}
              selectedPair={pair && graph.pairKey(pair)}
              nowMs={nowMs}
              {...controls}
            />
          )}
        </Ant.Card>
        {pair && data ? (
          <PairCard pair={pair} pairs={data.pairs} refresh={reload} />
        ) : edge ? (
          <MessagesTable
            title={`Messages between ${edge.from} and ${edge.to}`}
            messages={messages}
            renderEnd={renderEnd}
            onRefresh={reloadMessages}
            extra={messageActions}
            status={
              <UI.ResourceStatus resource={messages} onRetry={reloadMessages} what="messages" />
            }
          />
        ) : (
          <Ant.Empty
            image={Ant.Empty.PRESENTED_IMAGE_SIMPLE}
            description="Click an arrow to inspect messages, a pair line or * badge to edit a pair, or drag between nodes to add one."
          />
        )}
      </Ant.Flex>
    </>
  );
}

type PairProps = { pair: graph.Pair; pairs: graph.Pair[]; refresh: () => Promise<unknown> };
function PairCard({ pair, pairs, refresh }: PairProps) {
  const confirm = UI.useConfirmAction();
  const [one, other] = pair;
  const behind = graph.pairsBehind(pairs, one, other);
  const direct = behind.find((p) => graph.isDirect(p, one, other));
  const label = graph.pairLabel(pair);
  const remove = () => void confirmRemovePair(confirm, pair, refresh);
  const loading = confirm.pending(removePairKey(pair));
  return (
    <Ant.Card size="small" title={label}>
      <Ant.Flex gap={8} wrap align="center">
        {direct && <ManagePair pair={direct} refresh={refresh} />}
        {direct && (
          <Ant.Button danger loading={loading} onClick={remove}>
            Remove pair {label}
          </Ant.Button>
        )}
        {behind
          .filter((p) => !graph.isDirect(p, one, other))
          .map((p) => (
            <Ant.Tag key={graph.pairKey(p)}>through {graph.pairLabel(p)}</Ant.Tag>
          ))}
      </Ant.Flex>
    </Ant.Card>
  );
}
