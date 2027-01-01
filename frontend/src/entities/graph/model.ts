import { client, json, read } from '../../api/client';
import { MESSAGES_MAX, fetchMessages, sessionOf, type MessageRow } from '../messages/model';
import { sessionStatusInfo, type Session, type SessionStatusColor } from '../sessions/model';
export type GraphNode = { id: string; flotilla: boolean; running: boolean | null };
type Traffic = { count: number; open?: number; overdue?: number };
export type GraphEdge = Traffic & { from: string; to: string; last: string; allowed?: boolean };
export type GraphWindow = '1h' | 'today' | '7d' | 'all';
export type NodeState = 'busy' | 'waiting' | 'idle' | 'stopped' | 'outside';
export type Graph = { nodes: GraphNode[]; edges: GraphEdge[]; graph: [string, string][] };
export type Pair = [string, string, { manages: boolean }?];
export const EVERYONE = '*';
export const partyLabel = (party: string) => (party === EVERYONE ? 'everyone' : party);
export const pairLabel = ([one, other]: Pair) => `${partyLabel(one)} ↔ ${partyLabel(other)}`;

export function pairsBehind(pairs: Pair[], one: string, other: string): Pair[] {
  const covers = (party: string, name: string) => party === name || party === EVERYONE;
  const direct: Pair[] = [];
  const through: Pair[] = [];
  for (const pair of pairs) {
    const [a, b] = pair;
    if (isDirect(pair, one, other)) direct.push(pair);
    else if ((covers(a, one) && covers(b, other)) || (covers(b, one) && covers(a, other)))
      through.push(pair);
  }
  return direct.concat(through);
}
export const isDirect = ([start, end]: Pair, one: string, other: string) =>
  (start === one && end === other) || (start === other && end === one);

const edgesPath = '/api/graph/edges';
export const addPair = ([a, b]: Pair, signal: AbortSignal) =>
  json<{ pair: Pair; added: boolean }>(client.POST(edgesPath, { body: { a, b }, signal }));
export const setPairManages = ([a, b]: Pair, manages: boolean, signal: AbortSignal) =>
  json<{ pair: Pair; manages: boolean }>(
    client.PATCH(edgesPath, { body: { a, b, manages }, signal }),
  );
export const removePair = ([a, b]: Pair, signal: AbortSignal) =>
  json<{ pair: Pair; removed: true }>(
    client.DELETE(edgesPath, { params: { query: { a, b } }, signal }),
  );
export const fetchGraphEdges = read<{ edges: Pair[] }>(edgesPath);
type GraphQuery = { agents: boolean; since?: string };
export function fetchGraph({ agents, since }: GraphQuery, signal: AbortSignal) {
  const query = { agents: agents ? 1 : 0, since: since || undefined };
  return json<Graph>(client.GET('/api/graph', { params: { query }, signal }));
}
export type EditableGraph = Graph & { pairs: Pair[] };
export type Peer = { peer: string; behind: Pair[] };

type Reachability = [Pair[], string, readonly string[], ReadonlySet<string>?];
export function speaksTo(...[pairs, name, sessions, isolated]: Reachability): string[] {
  if (isolated?.has(name)) return [];
  const targets = new Set<string>();
  for (const [a, b] of pairs) {
    if (a === name || a === EVERYONE) targets.add(b);
    if (b === name || b === EVERYONE) targets.add(a);
  }
  const all = targets.has(EVERYONE);
  return [...new Set(sessions)]
    .filter(
      (id) => id !== name && id !== EVERYONE && !isolated?.has(id) && (all || targets.has(id)),
    )
    .sort();
}
export function speaksRows(...args: Reachability): Peer[] {
  const [pairs, name, , isolated] = args;
  const rows = speaksTo(...args).map((peer) => ({ peer, behind: pairsBehind(pairs, name, peer) }));
  const everyone = pairs.find((pair) => isDirect(pair, name, EVERYONE));
  if (everyone && !isolated?.has(name)) rows.push({ peer: EVERYONE, behind: [everyone] });
  return rows;
}
export async function fetchEditableGraph(agents: boolean, signal: AbortSignal, since?: string) {
  const [graph, file] = await Promise.all([
    fetchGraph({ agents, since }, signal),
    fetchGraphEdges(signal),
  ]);
  return { ...graph, pairs: file.edges };
}
export const edgeKey = (edge: Pick<GraphEdge, 'from' | 'to'>) => `${edge.from}→${edge.to}`;

export function windowSince(window: GraphWindow, now: Date = new Date()): string | undefined {
  if (window === 'all') return undefined;
  if (window === '1h') return new Date(now.getTime() - 3600_000).toISOString();
  if (window === '7d') return new Date(now.getTime() - 7 * 86_400_000).toISOString();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate()).toISOString();
}

export function splitPairs(pairs: Pair[]) {
  const direct = new Map<string, Pair>();
  const starSessions: Record<string, Pair> = {};
  let hasAllPair = false;
  for (const pair of pairs) {
    const [a, b] = pair;
    if (a === EVERYONE && b === EVERYONE) hasAllPair = true;
    else if (a === EVERYONE || b === EVERYONE) starSessions[a === EVERYONE ? b : a] ??= pair;
    else {
      const sorted: Pair = a <= b ? [a, b] : [b, a];
      const key = pairKey(sorted);
      if (!direct.has(key)) direct.set(key, sorted);
    }
  }
  return { direct: [...direct.values()], starSessions, hasAllPair };
}

export function edgeWidth(count: number, maxCount: number): number {
  if (count <= 0) return 1.5;
  if (maxCount <= 1) return 2;
  return 1.5 + 4 * (Math.log1p(Math.max(0, count - 1)) / Math.log1p(maxCount - 1));
}
export function isEdgeRecent({ last }: Pick<GraphEdge, 'last'>, now = Date.now(), ms = 300_000) {
  return now - Date.parse(last) < ms;
}
export type EdgeVisualKind = 'overdue' | 'open' | 'disallowed' | 'normal';
export function edgeVisualKind(edge: GraphEdge): EdgeVisualKind {
  if ((edge.overdue ?? 0) > 0) return 'overdue';
  if ((edge.open ?? 0) > 0) return 'open';
  return edge.allowed === false ? 'disallowed' : 'normal';
}
export function edgeCountLabel(edge: Traffic): string {
  const { overdue = 0, open = 0 } = edge;
  if (overdue > 0) return `${edge.count} · ${overdue} overdue`;
  if (open > 0) return `${edge.count} · ${open} open`;
  return String(edge.count);
}

export type NodeDisplay = {
  state: NodeState;
  label: string;
  color: SessionStatusColor | 'stopped' | 'outside';
};
export function nodeStatusDisplay(node: GraphNode, session?: Session): NodeDisplay {
  if (!node.flotilla) return { state: 'outside', label: 'outside flotilla', color: 'outside' };
  const running = session ? session.running : Boolean(node.running);
  if (!running) return { state: 'stopped', label: 'stopped', color: 'stopped' };
  if (!session) return { state: 'idle', label: 'idle', color: 'default' };
  const info = sessionStatusInfo(session);
  const state: NodeState =
    info.color === 'processing' ? 'busy' : info.color === 'warning' ? 'waiting' : 'idle';
  return { state, label: info.label, color: info.color };
}

export type GraphLayoutPoint = { x: number; y: number };
export type GraphLayout = {
  viewW: number;
  viewH: number;
  nodeR: number;
  positions: GraphLayoutPoint[];
  normals: GraphLayoutPoint[];
};
const MIN_PHONE_CENTER_GAP = 44;

// Interpolate equal arc lengths along a one-degree table.
function uniformEllipseAngles(rx: number, ry: number, count: number) {
  const step = Math.PI / 180;
  const arc = [0];
  for (let i = 1; i <= 360; i++) {
    const a = (i - 0.5) * step;
    arc.push(arc[i - 1] + Math.hypot(rx * Math.cos(a), ry * Math.sin(a)));
  }
  let i = 0;
  return Array.from({ length: count }, (_, index) => {
    const target = (index / count) * arc[360];
    while (arc[i + 1] <= target) i++;
    const fraction = (target - arc[i]) / (arc[i + 1] - arc[i]);
    return (i + fraction) * step - Math.PI / 2;
  });
}

export function layoutGraphNodes(count: number, boxWidth: number): GraphLayout {
  const viewW = Math.max(300, Math.round(boxWidth));
  const narrow = viewW < 520;
  const nodeR = narrow ? 14 : 16;
  const cx = viewW / 2;
  if (count <= 1) {
    const viewH = narrow ? 220 : 260;
    const positions = count ? [{ x: cx, y: viewH / 2 }] : [];
    return { viewW, viewH, nodeR, positions, normals: count ? [{ x: 0, y: 1 }] : [] };
  }
  if (narrow) {
    const r = Math.max(54, Math.min(68, cx - 102));
    const cap = Math.PI * r;
    const side = Math.max(120, (count * MIN_PHONE_CENTER_GAP) / 2 - cap);
    const viewH = Math.ceil(2 * r + side + 136);
    const normals: GraphLayoutPoint[] = [];
    const positions = Array.from({ length: count }, (_, i) => {
      // Mirror the right half on the left. Only the caps rotate the normal.
      const sign = i < count / 2 ? 1 : -1;
      const distance = ((Math.min(i, count - i) * 2) / count) * (cap + side);
      const straight = Math.max(0, Math.min(side, distance - cap / 2));
      const angle = (distance - straight) / r;
      const x = sign * Math.sin(angle);
      const y = -Math.cos(angle);
      normals.push({ x, y });
      return { x: cx + r * x, y: (viewH - side) / 2 + straight + r * y };
    });
    return { viewW, viewH, nodeR, positions, normals };
  }
  const ry = Math.max(160, Math.min(265, 115 + count * 7));
  const rx = Math.min(cx - 170, 600, Math.max(ry * 1.55, viewW * 0.3));
  const viewH = Math.ceil(ry * 2 + 124);
  const angles = uniformEllipseAngles(rx, ry, count);
  const normals = angles.map((a) => ({ x: Math.cos(a), y: Math.sin(a) }));
  const positions = normals.map(({ x, y }) => ({ x: cx + rx * x, y: viewH / 2 + ry * y }));
  return { viewW, viewH, nodeR, positions, normals };
}

export function owedMessagesByNode(edges: GraphEdge[]) {
  const counts: Record<string, { open: number; overdue: number }> = {};
  for (const { to, overdue = 0, open = 0 } of edges) {
    if (open <= 0 && overdue <= 0) continue;
    const entry = (counts[to] ??= { open: 0, overdue: 0 });
    entry.open += open;
    entry.overdue += overdue;
  }
  return counts;
}

export function filterGraphData(
  input: Pick<Graph, 'nodes' | 'edges'> & {
    pairs?: Pair[];
    fallbackGraphPairs?: Pair[];
    sessions?: Record<string, Pick<Session, 'running'>>;
    hideStopped?: boolean;
    workspaceSessions?: readonly string[] | null;
  },
) {
  const { sessions, hideStopped, workspaceSessions } = input;
  const workspaceSet = workspaceSessions ? new Set(workspaceSessions) : null;
  const candidates = input.nodes.filter(
    ({ id, flotilla, running }) =>
      (!workspaceSet || workspaceSet.has(id)) &&
      (!hideStopped || !flotilla || (sessions?.[id]?.running ?? running)),
  );
  const ids = new Set(candidates.map((node) => node.id));
  const edges = input.edges.filter(({ from, to }) => ids.has(from) && ids.has(to));
  const touched = new Set(edges.flatMap(({ from, to }) => [from, to]));
  const nodes = hideStopped
    ? candidates.filter((node) => node.flotilla || touched.has(node.id))
    : candidates;
  const visibleIds = new Set(nodes.map((node) => node.id));
  const pairs = input.pairs ?? input.fallbackGraphPairs ?? [];
  const { direct, starSessions, hasAllPair } = splitPairs(pairs);
  const directPairs = direct.filter(([a, b]) => visibleIds.has(a) && visibleIds.has(b));
  for (const id of Object.keys(starSessions)) if (!visibleIds.has(id)) delete starSessions[id];
  return { nodes, edges, directPairs, starSessions, hasAllPair };
}
export function searchMatches(nodes: GraphNode[], search: string): Set<string> | null {
  const query = search.trim().toLowerCase();
  if (!query) return null;
  return new Set(nodes.map(({ id }) => id).filter((id) => id.toLowerCase().includes(query)));
}

export function nodeNeighborhood(
  nodeId: string,
  nodes: GraphNode[],
  edges: GraphEdge[],
  directPairs: Pair[],
  starSessions: Record<string, Pair>,
): Set<string> {
  const focus = nodes.find((node) => node.id === nodeId);
  const peers = new Set<string>([nodeId]);
  const include = (a: string, b: string) => {
    if (a === nodeId) peers.add(b);
    if (b === nodeId) peers.add(a);
  };
  for (const { from, to } of edges) include(from, to);
  for (const [a, b] of directPairs) include(a, b);
  if (focus?.flotilla) {
    for (const node of nodes) {
      if (node.flotilla && nodeId in starSessions) peers.add(node.id);
    }
    for (const id of Object.keys(starSessions)) peers.add(id);
  }
  return peers;
}
export function hasDirectPair(pairs: Pair[], a: string, b: string): boolean {
  if (a === EVERYONE || b === EVERYONE || a === b) return false;
  return pairs.some((pair) => isDirect(pair, a, b));
}
export const pairKey = ([one, other]: Pair) => `${one}|${other}`;

export async function fetchPairMessages(
  pair: Pick<GraphEdge, 'from' | 'to'>,
  flotillaSessions: ReadonlySet<string>,
  signal: AbortSignal,
): Promise<MessageRow[]> {
  const session = [pair.from, pair.to].map(sessionOf).find((name) => flotillaSessions.has(name));
  const items = await fetchMessages({ session, limit: MESSAGES_MAX }, signal);
  return items.filter(({ from, to }) => isDirect([from, to], pair.from, pair.to));
}
