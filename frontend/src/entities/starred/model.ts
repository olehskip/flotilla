import { client, json, read } from '../../api/client';
import type {
  AttentionReason,
  AutoReloadStatus,
  BackgroundTask,
  Capabilities,
  FlotillaCode,
  RunningSubagent,
  TrackedRun,
} from '../sessions/model';

export type StarredStatus = 'working' | 'idle' | 'waiting' | 'error' | 'sleeping' | 'stopped';

export type StarredActivity = {
  id: string;
  text: string;
  started_ts: string;
  duration_s?: number | null;
};

export type StarredQuestion = {
  id: string;
  question: string;
  options: string[] | null;
  multi: boolean;
};

export type StarredPeerMessage = {
  id: string;
  ts: string;
  direction: 'in' | 'out';
  peer: string;
  kind: string;
  text: string;
  open?: boolean;
  overdue?: boolean;
};

export type StarredError = {
  text: string;
  ts: string;
  resets_at?: string | null;
};

export type StarredFeedItem = {
  id: string;
  ts: string;
  session: string;
  kind: 'message' | 'run' | 'question' | 'error';
  text: string;
  target?: string | null;
};

export type StarredChildAgent = {
  name: string;
  title: string | null;
  driver: string | null;
  model: string | null;
  status: StarredStatus | string;
  needs_user: boolean;
  isolated: boolean;
  cost_today_usd: number | null;
};

export type StarredCardData = {
  id: string;
  name: string;
  hidden: boolean;
  driver: string | null;
  model: string | null;
  status: StarredStatus;
  status_since: string | null;
  needs_user: boolean;
  attention: AttentionReason[];
  flotilla_code?: FlotillaCode;
  auto_reload_status?: AutoReloadStatus | null;
  error: StarredError | null;
  activities: StarredActivity[];
  last_reply: string | null;
  last_reply_ts: string | null;
  runs: TrackedRun[];
  tasks_done: number;
  tasks_total: number;
  active_task: string | null;
  subagents: RunningSubagent[];
  background_tasks: BackgroundTask[];
  open_questions: StarredQuestion[];
  overdue_count: number;
  overdue_reason?: string | null;
  peer_open_in: number;
  peer_open_out: number;
  peer_messages: StarredPeerMessage[];
  context: { used: number; window: number | null; pct: number | null } | null;
  cost_today_usd: number | null;
  capabilities?: Capabilities;
  children?: StarredChildAgent[];
  seq: number;
};

export type StarredSummary = {
  working: number;
  waiting: number;
  runs: number;
  cost_today_usd: number;
};

export const STARRED_SECTION_LABELS = {
  model: 'Model name',
  last_reply: 'Last reply',
  activity: 'Activity ticker',
  runs: 'Runs',
  tasks: 'Tasks and subagents',
  pending: 'Pending and needs you',
  peer_traffic: 'Peer traffic',
  health: 'Health',
  live_feed: 'Live feed',
  summary: 'Summary strip',
} as const;

export type StarredSection = keyof typeof STARRED_SECTION_LABELS;
export type StarredSettings = Record<StarredSection, boolean>;

export const STARRED_SECTIONS = Object.keys(STARRED_SECTION_LABELS) as StarredSection[];

export type StarredResponse = {
  summary: StarredSummary;
  cards: StarredCardData[];
  feed: StarredFeedItem[];
  order?: string[];
  settings: StarredSettings;
};

export const STARRED_POLL_MS = 2000;

/** Fetch combined Overview (summary, cards, and live feed). */
export const fetchStarred = read<StarredResponse>('/api/starred');

/** Save the Overview order for all viewers. */
export const saveStarredOrder = (order: string[], signal: AbortSignal) =>
  json<{ order: string[] }>(client.PUT('/api/starred/order', { body: { order }, signal }));

/** Hide a session from Overview, or restore it, for all viewers. */
export const saveStarredHidden = (session: string, hidden: boolean, signal: AbortSignal) =>
  json<{ session: string; hidden: boolean }>(
    client.PUT('/api/starred/hidden', { body: { session, hidden }, signal }),
  );

/** Save one or more visibility settings and return the complete preferences. */
export const saveStarredSettings = (body: Partial<StarredSettings>, signal: AbortSignal) =>
  json<StarredSettings>(client.PATCH('/api/starred/settings', { body, signal }));
