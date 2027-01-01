import { read, post } from '../../api/client';
import type { TrackedRun } from '../sessions/model';

export const PROCESSES_POLL_MS = 5000;
export type ProcessOwner = 'flotilla' | 'self' | 'other' | 'nomad' | 'flotilla serve';
export type Forgotten = 'stopped' | 'off_board' | 'idle';

export type ProcessItem = {
  /** <pid>:<start> or c:<id12>, prefixed with <host>/ for remote jobs. */
  key: string;
  host: string | null;
  kind: 'process' | 'container';
  pid: number | null;
  start: number | null;
  pids: number[];
  container: string | null;
  name: string | null;
  image: string | null;
  command: string;
  uid: number | null;
  owner: ProcessOwner;
  session: string | null;
  session_id: string | null;
  age_seconds: number;
  cpu_pct: number | null;
  mem_bytes: number;
  heavy: boolean;
  forgotten: Forgotten | null;
  summary: string | null;
  run: Pick<TrackedRun, 'id' | 'name' | 'state' | 'progress'> | null;
  no_summary: boolean | null;
  stoppable: boolean;
  pingable: boolean;
  pinged_ts: string | null;
  ping_seconds: number;
};

export type HostLoad = {
  cpus: number;
  cpu_pct: number | null;
  mem_total: number;
  mem_used: number;
  mem_free: number;
};

type Sample = { sampled_ts: string | null; docker_error: string | null };
export type RemoteHost = Sample & { [K in keyof HostLoad]: HostLoad[K] | null } & {
  host: string;
  error: string | null;
  error_since: string | null;
  this_host: boolean;
};

export type Processes = Sample & {
  interval_seconds: number;
  host: HostLoad | null;
  items: ProcessItem[];
  forgotten: number | null;
  remote?: RemoteHost[];
};

export type StopReply = {
  id: string;
  outcome: 'terminated' | 'killed' | 'stopped';
  pids: number[];
};
export type StopTarget =
  | { pid: number | null; start: number | null; host?: string }
  | { container: string | null; host?: string };
export type StopManyResult = {
  target: StopTarget;
  status: number;
  reply: StopReply | null;
  error: string | null;
};
export type PingResult = { key: string; id: string | null; error: string | null };

export function stopTarget({ host, kind, container, pid, start }: ProcessItem): StopTarget {
  const target = kind === 'container' ? { container } : { pid, start };
  return host ? { ...target, host } : target;
}

export const fetchProcesses = read<Processes>('/api/processes');
export const stopProcess = post<ProcessItem, StopReply>('/api/processes/stop', stopTarget);
type Batch<T> = { results: T[] };
export const stopMany = post<ProcessItem[], Batch<StopManyResult>>(
  '/api/processes/stop-many',
  (items) => ({
    targets: items.map(stopTarget),
  }),
);
export const pingProcesses = post<string[], Batch<PingResult>>('/api/processes/ping', 'keys');

const clock = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit' });
export const formatClock = (ms: number) => clock.format(new Date(ms));
export const shortHost = (host: string) => host.split('.')[0] ?? host;
export const onHost = ({ host }: ProcessItem) => (host ? ` on ${shortHost(host)}` : '');
export const selectable = (item: ProcessItem) => item.stoppable || item.pingable;
export const itemLabel = (item: ProcessItem) =>
  item.kind === 'container' ? (item.name ?? item.container ?? '') : item.command;

const rounded = (n: number) => (n < 10 ? Math.round(n * 10) / 10 : Math.round(n));
export const formatCpu = (pct: number | null): string => (pct === null ? '—' : `${rounded(pct)}%`);
export function formatBytes(bytes: number): string {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = Math.max(0, bytes);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit++;
  }
  return `${unit ? rounded(value) : Math.round(value)} ${units[unit]}`;
}

const reasons = { stopped: 'session stopped', off_board: 'off the board', idle: 'idle 3 h+' };
export const forgottenText = (reason: Forgotten): string => `forgotten: ${reasons[reason]}`;

export type ProcessGroup = Pick<ProcessItem, 'key' | 'mem_bytes'> & {
  session: string;
  items: ProcessItem[];
  cpu_pct: number;
};

function byLoad(a: ProcessItem | ProcessGroup, b: ProcessItem | ProcessGroup) {
  return (b.cpu_pct ?? 0) - (a.cpu_pct ?? 0) || b.mem_bytes - a.mem_bytes;
}

export function compareItems(a: ProcessItem, b: ProcessItem): number {
  return byLoad(a, b) || (a.pid ?? 0) - (b.pid ?? 0) || a.key.localeCompare(b.key);
}

export function groupItems(items: ProcessItem[]): ProcessGroup[] {
  const groups = new Map<string, ProcessGroup>();
  for (const item of items) {
    const session = item.session ?? item.session_id;
    if (!session) continue;
    const key = `s:${item.session_id ?? item.session}`;
    const group = groups.get(key) ?? { key, session, items: [], cpu_pct: 0, mem_bytes: 0 };
    group.items.push(item);
    group.cpu_pct += item.cpu_pct ?? 0;
    group.mem_bytes += item.mem_bytes;
    groups.set(key, group);
  }
  for (const group of groups.values()) group.items.sort(compareItems);
  return [...groups.values()].sort((a, b) => byLoad(a, b) || a.session.localeCompare(b.session));
}

export const itemId = ({ kind, container, pid }: ProcessItem) =>
  kind === 'container' ? `container ${container}` : `pid ${pid}`;
export const loadText = ({ cpu_pct, mem_bytes }: Pick<ProcessItem, 'cpu_pct' | 'mem_bytes'>) =>
  `CPU ${formatCpu(cpu_pct)} · ${formatBytes(mem_bytes)}`;
