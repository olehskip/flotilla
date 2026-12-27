import { client, json } from '../../api/client';
import type { McpCall, Tokens } from '../sessions/model';

/** `GET /api/stats` (spec D2). */
type UsageStats = {
  busy_s: number;
  cost_usd: number | null;
  tokens: Tokens;
};
export type DayStats = UsageStats & { day: string; messages: number };
export type DriverStats = UsageStats & { driver: string; sessions: number };
export type SessionStats = UsageStats & { name: string; driver?: string | null };
export type ToolStats = { tool: string; calls: number; seconds: number };
export type ModelStats = { model: string; tokens: Tokens; cost_usd: number | null };

export type Stats = {
  days: DayStats[];
  drivers?: DriverStats[];
  sessions: SessionStats[];
  tools: ToolStats[];
  models: ModelStats[];
  activity?: { name: string; count: number }[];
  mcp_tools?: { server: string; tool: string; source: string; calls: number }[];
  mcp_recent?: McpCall[];
};

export const STATS_DAYS = [7, 14, 30, 90] as const;

/** Usage by day over the last `days` days, and all-time usage by driver, session, tool and model. */
export function fetchStats(
  days: number,
  signal: AbortSignal,
  driver?: string | null,
): Promise<Stats> {
  return json(
    client.GET('/api/stats', { params: { query: { days, driver: driver || undefined } }, signal }),
  );
}

/** One UTC hour of `GET /api/stats/hourly` (spec H1). */
export type HourStats = {
  hour: string;
  input: number;
  output: number;
  cache_read: number;
  cache_write: number;
  cost_usd: number | null;
  prompts: number;
};

/** The longest range the hourly stats accept (spec H1). */
export const MAX_HOURS = 24 * 62;

/** Tokens, cost and prompts per UTC hour from `from` to `to`, of one session or all (spec H1). */
export async function fetchHourly(
  range: { from: Date; to: Date; session?: string | null; driver?: string | null },
  signal: AbortSignal,
): Promise<HourStats[]> {
  const query = {
    from: range.from.toISOString(),
    to: range.to.toISOString(),
    session: range.session || undefined,
    driver: range.session ? undefined : range.driver || undefined,
  };
  const reply = await json<{ hours: HourStats[] }>(
    client.GET('/api/stats/hourly', { params: { query }, signal }),
  );
  return reply.hours;
}
