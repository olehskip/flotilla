import { Button, Empty, Flex, Typography, theme } from 'antd';
import {
  memo,
  useMemo,
  useRef,
  useState,
  useLayoutEffect,
  type KeyboardEvent,
  type MouseEvent,
} from 'react';
import { openOnClick } from '../../app/router';
import { ZoomPanViewport } from '../../ui/ZoomPanViewport';
import {
  EVERYONE,
  edgeCountLabel,
  edgeKey,
  edgeVisualKind,
  edgeWidth,
  filterGraphData,
  isEdgeRecent,
  layoutGraphNodes,
  nodeNeighborhood,
  type NodeDisplay,
  owedMessagesByNode,
  pairKey,
  pairLabel,
  searchMatches,
  type Graph,
  type GraphEdge,
  type GraphNode,
  type Pair,
} from './model';
import { connection, nodeLabel } from './graphGeometry';
import { Badge, LinkPath, lineStyle, nodeStyle } from './graphSymbols';
import { usePairDrag } from './usePairDrag';
export { GraphLegend } from './graphSymbols';

const everyone: Pair = [EVERYONE, EVERYONE];
const allLabel = `${pairLabel(everyone)} active — every session can message every other`;

/** Give SVG controls consistent keyboard and pointer activation. */
function button(label: string, activate?: (background: boolean) => void) {
  if (!activate) return {};
  return {
    role: 'button',
    tabIndex: 0,
    'aria-label': label,
    className: 'flotilla-graph-clickable',
    onClick: (e: MouseEvent) => {
      e.stopPropagation();
      activate(false);
    },
    onKeyDown: (e: KeyboardEvent) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      e.stopPropagation();
      activate(e.ctrlKey || e.metaKey);
    },
  };
}
/** Format full hover tooltip text for a message traffic edge. */
function edgeTooltip(edge: GraphEdge, recent: boolean): string {
  const parts = [`${edge.from} → ${edge.to}: ${edge.count} message${edge.count === 1 ? '' : 's'}`];
  const open = edge.open ?? 0;
  const overdue = edge.overdue ?? 0;
  if (open > 0) parts.push(`${open} open`);
  if (overdue > 0) parts.push(`${overdue} overdue`);
  if (recent) parts.push('active < 5m');
  if (edge.allowed === false) parts.push('outside graph.json');
  return parts.join(', ');
}

/** Format full hover tooltip text for a graph node using its Sessions status word and owed counts. */
function nodeTooltip(
  node: GraphNode,
  displayLabel: string,
  owed?: { open: number; overdue: number },
  starPair?: Pair,
): string {
  const parts = [displayLabel];
  if (owed && owed.open > 0) {
    const overdue = owed.overdue > 0 ? ` (${owed.overdue} overdue)` : '';
    parts.push(`${owed.open} open${overdue}`);
  }
  if (starPair) parts.push('↔ everyone');
  return `${node.id} (${parts.join(', ')})`;
}

export const GraphView = memo(function GraphView(props: {
  graph: Graph;
  pairs?: Pair[];
  sessions: Record<string, NodeDisplay & { running: boolean }>;
  hideStopped?: boolean;
  workspaceSessions?: readonly string[] | null;
  search?: string;
  selected: string | null;
  selectedPair?: string | null;
  nowMs?: number;
  onNode: (node: GraphNode, background: boolean) => void;
  onEdge?: (edge: GraphEdge) => void;
  onPair?: (pair: Pair) => void;
  onAddPairDrop?: (from: string, to: string) => void;
  onDragCancel?: (reason: string) => void;
}) {
  const { graph, pairs, sessions, hideStopped, workspaceSessions, onNode, onPair, onEdge } = props;
  const { token: t } = theme.useToken();
  const container = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [hover, setHover] = useState<string | null>(null);
  const [touch, setTouch] = useState<string | null>(null);
  const touching = useRef(false);
  useLayoutEffect(() => {
    const el = container.current!;
    const measure = () => {
      if (el.clientWidth) setWidth(el.clientWidth);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const { nodes, edges, directPairs, starSessions, hasAllPair } = useMemo(
    () =>
      filterGraphData({
        ...graph,
        pairs,
        sessions,
        hideStopped,
        workspaceSessions,
        fallbackGraphPairs: graph.graph,
      }),
    [graph, pairs, sessions, hideStopped, workspaceSessions],
  );
  const { positions, normals, nodeR, viewW, viewH } = useMemo(
    () => layoutGraphNodes(nodes.length, width),
    [nodes.length, width],
  );
  const points = useMemo(
    () => new Map(nodes.map(({ id }, i) => [id, positions[i]])),
    [nodes, positions],
  );
  const targets = useMemo(
    () => new Map(nodes.filter((n) => n.flotilla).map(({ id }) => [id, points.get(id)!])),
    [nodes, points],
  );
  const owedByNode = useMemo(() => owedMessagesByNode(edges), [edges]);
  const maxCount = useMemo(() => Math.max(1, ...edges.map((e) => e.count)), [edges]);
  const focus = [hover, touch].find((id) => id && points.has(id));
  const matches = useMemo(() => searchMatches(nodes, props.search ?? ''), [nodes, props.search]);
  const visible = useMemo(
    () => (focus ? nodeNeighborhood(focus, nodes, edges, directPairs, starSessions) : matches),
    [focus, nodes, edges, directPairs, starSessions, matches],
  );
  const highlighted = focus ? new Set([focus]) : matches;
  const chosen = ([a, b]: Pair) =>
    props.selectedPair === pairKey([a, b]) || props.selectedPair === pairKey([b, a]);
  const pairButton = (pair: Pair, label: string) => button(label, onPair && (() => onPair(pair)));
  const { drag, preview, start, suppress, reset, ...pointer } = usePairDrag(
    targets,
    nodeR,
    pairs,
    props.onAddPairDrop,
    props.onDragCancel,
    () => setTouch(null),
  );
  const origin = drag && points.get(drag.from);
  const end = drag && ((drag.target && points.get(drag.target)) || drag.to);
  const now = props.nowMs ?? Date.now();
  const max = viewW < 520 ? 11 : 28;
  const textStyle = { stroke: t.colorBgContainer, strokeWidth: 4, paintOrder: 'stroke' };
  const arrows = ['normal', 'selected', 'overdue', 'open', 'disallowed'] as const;

  function renderLink(link: Pair | GraphEdge) {
    const pair = Array.isArray(link);
    const [from, to] = pair ? link : [link.from, link.to];
    const { d, x, y } = connection(points.get(from)!, points.get(to)!, nodeR, !pair);
    const key = pair ? pairKey(link) : edgeKey(link);
    const selected = pair ? chosen(link) : props.selected === key;
    const primary = selected ? t.colorPrimary : undefined;
    const dim = highlighted && !highlighted.has(from) && !highlighted.has(to);
    const kind = pair ? 'allowed' : edgeVisualKind(link);
    const recent = !pair && isEdgeRecent(link, now);
    const label = pair ? pairLabel(link) : edgeTooltip(link, recent);
    const handlers = pair
      ? pairButton(link, `${label} pair; select to remove`)
      : button(label, onEdge && (() => onEdge(link)));
    const base = pair ? (selected ? 3 : 2) : edgeWidth(link.count, maxCount);
    const width = kind === 'overdue' ? Math.max(base + 1.5, 3.5) : base;
    return (
      <g key={key} fill="none" opacity={dim ? 0.22 : 1} {...handlers}>
        <LinkPath d={d} kind={kind} width={width} primary={primary} recent={recent} />
        {!pair && (
          <text
            x={x}
            y={y}
            textAnchor="middle"
            fontSize={Math.max(12, t.fontSizeSM)}
            fontWeight={primary ? 600 : 500}
            fill={primary ?? (kind === 'normal' ? t.colorText : lineStyle(kind, t).stroke)}
            {...textStyle}
          >
            {edgeCountLabel(link)}
          </text>
        )}
        <title>{pair ? `${label} (allowed; click to remove)` : label}</title>
      </g>
    );
  }

  function nodeButton(node: GraphNode, tip: string) {
    const open = (background: boolean) => onNode(node, background);
    const handlers = openOnClick<SVGGElement>((background) => {
      if (suppress.current) return;
      if (touching.current && !background && touch !== node.id) setTouch(node.id);
      else open(background);
    });
    return node.flotilla
      ? { ...button(tip, open), ...handlers, ...pointer }
      : {
          'aria-label': tip,
          className: 'graph-node',
          onClick: () => {
            if (touching.current) setTouch(touch === node.id ? null : node.id);
          },
        };
  }

  return (
    <div ref={container}>
      {!nodes.length ? (
        <Empty
          description={
            graph.nodes.length
              ? 'No matching sessions for current filters'
              : 'No sessions or messages yet'
          }
        />
      ) : (
        width > 0 && (
          <ZoomPanViewport
            centerOnInit
            excluded={['flotilla-graph-clickable', 'graph-node']}
            toolbar={(controls) => (
              <Flex wrap align="center">
                {hasAllPair &&
                  (onPair ? (
                    <Button
                      size="small"
                      type={chosen(everyone) ? 'primary' : 'default'}
                      onClick={() => onPair(everyone)}
                    >
                      {allLabel} (click to select)
                    </Button>
                  ) : (
                    <Typography.Text type="secondary">{allLabel}</Typography.Text>
                  ))}
                {controls}
              </Flex>
            )}
          >
            <svg
              className={drag ? 'flotilla-graph flotilla-graph-dragging' : 'flotilla-graph'}
              style={{ width: viewW, height: viewH }}
              viewBox={`0 0 ${viewW} ${viewH}`}
              role="img"
              aria-label="Session communication graph"
              dominantBaseline="central"
              onPointerDownCapture={(e) => {
                touching.current = e.pointerType === 'touch';
                if (!e.isPrimary) reset();
              }}
              onClick={() => setTouch(null)}
            >
              <defs>
                {arrows.map((kind) => (
                  <marker
                    key={kind}
                    id={`flotilla-arrow-${kind}`}
                    viewBox="0 0 10 10"
                    refX="9"
                    refY="5"
                    markerWidth="10"
                    markerHeight="10"
                    markerUnits="userSpaceOnUse"
                    orient="auto"
                  >
                    <path
                      d="M0 1L10 5L0 9Z"
                      fill={kind === 'selected' ? t.colorPrimary : lineStyle(kind, t).stroke}
                    />
                  </marker>
                ))}
              </defs>
              {directPairs.map(renderLink)}
              {edges.map(renderLink)}
              {origin && end && (
                <line
                  ref={preview}
                  x1={origin.x}
                  y1={origin.y}
                  x2={end.x}
                  y2={end.y}
                  stroke={t.colorPrimary}
                  strokeWidth={2.5}
                  strokeDasharray="6 4"
                  pointerEvents="none"
                />
              )}
              {nodes.map((node, i) => {
                const { id } = node;
                const { x, y } = positions[i];
                const display = sessions[id];
                const star = starSessions[id];
                const owed = owedByNode[id];
                const tip = nodeTooltip(node, display.label, owed, star);
                const { label, chip } = nodeLabel(normals[i], i, nodeR, !!star);
                const target = drag?.target === id;
                const dim = visible && !visible.has(id) && drag?.from !== id && !target;
                const offset = nodeR * 0.78;
                return (
                  <g
                    key={id}
                    transform={`translate(${x} ${y})`}
                    opacity={dim ? 0.22 : 1}
                    onPointerEnter={(e) => {
                      if (e.pointerType !== 'touch') setHover(id);
                    }}
                    onPointerLeave={(e) => {
                      if (e.pointerType !== 'touch') setHover(null);
                    }}
                    onClick={(e) => e.stopPropagation()}
                  >
                    <g fill="none" strokeWidth={2} pointerEvents="none">
                      {(target || touch === id) && (
                        <circle r={nodeR + 6} stroke={t.colorPrimary} strokeWidth={2.5} />
                      )}
                      {star && (
                        <circle
                          r={nodeR + 4}
                          stroke={chosen(star) ? t.colorPrimary : t.colorPrimaryBorder}
                          strokeDasharray="4 2"
                        />
                      )}
                    </g>
                    <g
                      {...nodeButton(node, tip)}
                      onPointerDown={(e) => {
                        if (node.flotilla) start(id, e);
                      }}
                    >
                      <circle r={18} fill="transparent" />
                      <circle r={nodeR} {...nodeStyle(display.color, t)} strokeWidth={2} />
                      <title>{tip}</title>
                    </g>
                    {star && (
                      <g transform={chip} {...pairButton(star, `${id} ↔ everyone (select pair)`)}>
                        <Badge text="↔*" selected={chosen(star)} />
                        <title>{id} ↔ everyone (click to select pair)</title>
                      </g>
                    )}
                    <g pointerEvents="none">
                      {owed?.open > 0 && (
                        <g transform={`translate(${offset} ${-offset})`}>
                          <Badge
                            text={owed.open > 99 ? '99+' : String(owed.open)}
                            overdue={owed.overdue > 0}
                          />
                        </g>
                      )}
                      <text
                        {...label}
                        {...textStyle}
                        fontSize={Math.max(viewW < 520 ? 12 : 13, t.fontSizeSM)}
                        fill={t.colorText}
                      >
                        {id.length > max ? `${id.slice(0, max - 1)}…` : id}
                        <title>{tip}</title>
                      </text>
                    </g>
                  </g>
                );
              })}
            </svg>
          </ZoomPanViewport>
        )
      )}
    </div>
  );
});
