import { getJSON } from '../../api/http';
import { keepEqual } from '../../api/keepEqual';
import type { GitActivity } from './gitActivity';

export type AskQuestion = {
  question: string;
  header?: string;
  options: { label: string; description?: string; optionId?: string; kind?: string | null }[];
  multiSelect?: boolean;
  allowOther?: boolean;
  isSecret?: boolean;
};

export type ChatImage = { k: number; media_type: string; bytes: number };

// Tool calls have no id until linked to a board request.
type OptionalText<K extends string> = Partial<Record<K, string | null>>;
type Routing = OptionalText<
  'routed_to' | 'routed_message_id' | 'escalated_ts' | 'escalated_reason'
>;
export type UserQuestion = Routing &
  Record<'id' | 'answered_ts' | 'dismissed_ts', string | null> & {
    question: string;
    options: string[] | null;
    multi: boolean;
    answer: string | string[] | null;
    answered_via?: 'user' | 'manager' | null;
    answered_by?: string | null;
  };

export type UserQuestionUpdate = { index: number; user_question: UserQuestion };

export type SecretRequestState = 'pending' | 'provided' | 'declined' | 'revoked';

type SecretLifecycle = Record<
  'provided_ts' | 'declined_ts' | 'decline_reason' | 'revoked_ts',
  string | null
>;
type SecretMetadata = SecretLifecycle & {
  session_id?: string | null;
  name: string;
  label: string;
  description: string | null;
  env_var: string;
  target_file: string | null;
  state: SecretRequestState;
  file_path: string | null;
  target_file_written: boolean;
};
export type SecretRequest = SecretMetadata & { id: string; session: string | null; ts: string };
export type ChatSecretRequest = SecretMetadata &
  OptionalText<'session' | 'ts'> & { id: string | null };

export type SecretRequestUpdate = { index: number; secret_request: SecretRequest };

export type ToolDiffLine = {
  kind: 'context' | 'add' | 'remove';
  text: string;
  old_line?: number | null;
  new_line?: number | null;
};

export type ToolDiffHunk = { lines: ToolDiffLine[] };

export type ToolDiff = {
  path: string | null;
  hunks: ToolDiffHunk[];
  added: number;
  removed: number;
  truncated: boolean;
};

type TextItem<K extends string> = { kind: K; ts: string; text: string };
type Direction = { direction?: 'in'; from?: string | null } | { direction: 'out'; to: string };
export type ChatPeerItem = TextItem<'message'> &
  Direction &
  OptionalText<'msg_kind' | 'id' | 're' | 're_text'>;
type AlertFields = Partial<Record<'id' | 'occurrence' | 'state' | 'level' | 'status', string>>;
export type ChatAlertItem = TextItem<'alert'> & AlertFields & { alert?: string | null };

export type ChatTimelineRow = {
  key: string;
  before: number;
  item: ChatAlertItem | Extract<ChatPeerItem, { direction: 'out' }>;
};

export type ChatItem =
  | (TextItem<'user'> & { images?: ChatImage[] })
  | TextItem<'assistant'>
  | TextItem<'thinking'>
  | {
      kind: 'tool';
      ts: string;
      tool: string;
      input: string;
      command?: string | null;
      summary?: string | null;
      result: string | null;
      result_ts: string | null;
      error: boolean;
      id: string;
      git_activity?: GitActivity[];
      questions?: AskQuestion[];
      user_question?: UserQuestion;
      secret_request?: ChatSecretRequest;
      dead?: boolean;
      images?: ChatImage[];
      diff?: ToolDiff | null;
      mcp?: { server: string; tool: string } | null;
    }
  | ChatPeerItem
  | ChatAlertItem
  | (TextItem<'notice'> & { from_driver?: string; driver?: string })
  | {
      kind: 'compaction';
      ts: string;
      trigger: 'auto' | 'manual' | null;
      auto: boolean;
      pre_tokens: number | null;
      post_tokens: number | null;
      duration_ms: number | null;
      summary: string | null;
    }
  | TurnItem;

export type ToolItem = Extract<ChatItem, { kind: 'tool' }>;

type ToolCall = Pick<ToolItem, 'tool' | 'input' | 'mcp' | 'command' | 'summary'>;
const validName = (value: unknown): value is string =>
  typeof value === 'string' && /^[A-Za-z0-9_. -]{1,100}$/.test(value);

function badge(server: string, tool: string) {
  if (server === 'plugin_codebase-memory_codebase-memory-mcp') server = 'codebase-memory-mcp';
  return { server, tool };
}

// A truncated JSON input can still contain two complete quoted names.
function mcpNames(input: string): [unknown, unknown] {
  try {
    const data = JSON.parse(input);
    return [data?.ServerName, data?.ToolName];
  } catch {
    const server = input.match(/"ServerName"\s*:\s*"((?:[^"\\]|\\.)*)"/)?.[1];
    const tool = input.match(/"ToolName"\s*:\s*"((?:[^"\\]|\\.)*)"/)?.[1];
    if (server && tool) {
      try {
        return [JSON.parse(`"${server}"`), JSON.parse(`"${tool}"`)];
      } catch {
        // Keep both raw names on a broken escape.
      }
    }
    return [server, tool];
  }
}

export function mcpBadgeInfo({ tool, input, mcp }: ToolCall) {
  if (mcp?.server && mcp.tool) return badge(mcp.server, mcp.tool);
  const raw = tool.replace(/^Run /, '');
  if (raw === 'call_mcp_tool') {
    const [server, name] = mcpNames(input);
    return validName(server) && validName(name) && server.trim() && name.trim()
      ? badge(server, name)
      : null;
  }
  const match =
    raw.match(/^mcp__(.*?)__(.*)$/s) ?? raw.match(/^mcp_(flotilla|codebase-memory-mcp)_(.*)$/s);
  return match && validName(match[1]) && validName(match[2]) ? badge(match[1], match[2]) : null;
}

const SHELL_TOOL_NAMES = new Set(['Bash', 'run_command', 'Run run_command']);
const KNOWN_NON_SHELL_TOOL = /^[A-Za-z0-9_.-]{1,32}$/;

function isRawShellTool(tool: Pick<ToolItem, 'tool' | 'input' | 'command' | 'mcp'>): boolean {
  if (mcpBadgeInfo(tool)) return false;
  if (SHELL_TOOL_NAMES.has(tool.tool)) return true;
  if (tool.command) {
    return tool.tool.trim() === tool.command.trim() || !KNOWN_NON_SHELL_TOOL.test(tool.tool);
  }
  return !KNOWN_NON_SHELL_TOOL.test(tool.tool) && /"CommandLine"\s*:/.test(tool.input);
}

export function toolBadgeLabel(tool: ToolCall): string {
  const mcp = mcpBadgeInfo(tool);
  if (mcp) return mcp.tool;
  return isRawShellTool(tool) ? 'Bash' : tool.tool;
}

export function toolDisplayName(tool: ToolCall) {
  const mcp = mcpBadgeInfo(tool);
  if (mcp) return `${mcp.server}:${mcp.tool}`;
  return isRawShellTool(tool) ? 'Bash' : tool.tool;
}

const SUMMARY_FIELD: Record<string, string> = {
  Bash: 'command',
  Read: 'file_path',
  Edit: 'file_path',
  Write: 'file_path',
  Grep: 'pattern',
  Glob: 'pattern',
  Agent: 'description',
  Task: 'description',
};

function firstLine(text: string, max = 120): string {
  const line =
    text
      .split(/\r?\n/)
      .map((part) => part.trim())
      .find((part) => part.length > 0) ?? text.trim();
  return line.slice(0, max);
}

/** Return the arguments displayed for an MCP wrapper, or the original input. */
export function toolArguments(tool: ToolCall): string {
  if (/^\s*\{\s*\}\s*$/.test(tool.input)) return '';
  if (tool.tool.replace(/^Run /, '') === 'call_mcp_tool') {
    try {
      const parsed = JSON.parse(tool.input);
      if (parsed && typeof parsed === 'object') {
        if ('Arguments' in parsed) {
          const args = parsed.Arguments;
          const text = typeof args === 'string' ? args : JSON.stringify(args);
          return args == null || /^\s*\{\s*\}\s*$/.test(text) ? '' : text;
        }
        if ('ServerName' in parsed && 'ToolName' in parsed) return '';
      }
    } catch {
      const snippet = tool.input.match(/"Arguments"\s*:\s*(.*)$/)?.[1].trim();
      if (snippet !== undefined) return /^\{\}\}?$/.test(snippet) ? '' : snippet;
    }
  }
  return tool.input;
}

export function toolSummary(
  tool: Pick<ToolItem, 'tool' | 'input' | 'command' | 'summary' | 'mcp'>,
): string {
  const args = toolArguments(tool);
  if (args !== tool.input && tool.tool.replace(/^Run /, '') === 'call_mcp_tool')
    return args.slice(0, 120);
  if (tool.summary?.trim()) return firstLine(tool.summary);
  if (tool.command?.trim()) return firstLine(tool.command);
  const field = SUMMARY_FIELD[tool.tool] ?? (isRawShellTool(tool) ? 'CommandLine' : undefined);
  const match = field && tool.input.match(new RegExp(`"${field}"\\s*:\\s*"((?:[^"\\\\]|\\\\.)*)`));
  if (!match) return args.slice(0, 120);
  try {
    return firstLine(JSON.parse(`"${match[1]}"`) as string);
  } catch {
    // A string cut inside an escape: show it as it is.
    return firstLine(match[1]);
  }
}

export type TurnItem = {
  kind: 'turn';
  ts: string;
  calls: number | null;
  cost_usd: number | null;
  context: number;
  tokens: number;
  context_added: number;
  open: boolean;
  subagents?: number;
  subagents_cost_usd?: number | null;
};

export type TurnUpdate = { index: number; subagents: number; subagents_cost_usd: number | null };

// from is an absolute item index. The cursor replays open tools and turns.
export type ChatPage = {
  items: ChatItem[];
  from: number;
  cursor: string;
  session_id: string | null;
  since?: string | null;
  turn_updates?: TurnUpdate[];
  user_question_updates?: UserQuestionUpdate[];
  secret_request_updates?: SecretRequestUpdate[];
  timeline?: ChatTimelineRow[];
  timeline_hidden?: number[];
  timeline_from?: number;
};

const CHAT_FIRST = 200;
export const CHAT_MAX = 1000;

export function loadChat(name: string, previous: ChatPage | null, signal: AbortSignal) {
  return loadChatFrom(chatPath(name), previous, signal, true);
}

export async function loadChatFrom(
  path: string,
  previous: ChatPage | null,
  signal: AbortSignal,
  timelineEnabled = false,
): Promise<ChatPage> {
  const first = async () =>
    withUpdates(await getJSON<ChatPage>(`${path}?limit=${CHAT_FIRST}`, signal));
  if (!previous) return first();
  const params = new URLSearchParams({ after: previous.cursor, limit: String(CHAT_MAX) });
  if (timelineEnabled) params.set('timeline_from', String(previous.from));
  const page = await getJSON<ChatPage>(`${path}?${params}`, signal);
  if (page.session_id !== previous.session_id) return first();
  const kept = previous.items.slice(0, Math.max(0, page.from - previous.from));
  const from = kept.length ? previous.from : page.from;
  // An item sent again (an open tool call) keeps its object while it is unchanged, so the chat
  // re-renders only what changed.
  const fresh = page.items.map((item, index) => {
    const before = previous.items[from + kept.length + index - previous.from];
    return keepEqual(before, item);
  });
  const items = updatedItems([...kept, ...fresh], from, page);
  const next = items.slice(-CHAT_MAX);
  const since = page.since ?? previous.since;
  const start = from + items.length - next.length;
  const timeline = page.timeline?.filter((row) => row.before >= start);
  const hidden = page.timeline_hidden?.filter((index) => index >= start);
  const result = {
    from: start,
    cursor: page.cursor,
    session_id: page.session_id,
    ...(since !== undefined ? { since } : {}),
    timeline: keepEqual(previous.timeline, timeline),
    timeline_hidden: keepEqual(previous.timeline_hidden, hidden),
    timeline_from: page.timeline_from === undefined ? undefined : start,
  };
  const unchanged = Object.entries(result).every(
    ([key, value]) => previous[key as keyof ChatPage] === value,
  );
  const sameItems =
    next.length === previous.items.length && next.every((item, i) => item === previous.items[i]);
  return unchanged && sameItems
    ? previous
    : { ...result, items: sameItems ? previous.items : next };
}

// Updates can target items before the cursor. Preserve references for unchanged tools.
function updatedItems(items: ChatItem[], from: number, page: ChatPage) {
  if (page.turn_updates?.length) {
    items = [...items];
    for (const { index, subagents, subagents_cost_usd } of page.turn_updates) {
      const item = items[index - from];
      if (item?.kind !== 'turn') continue;
      if (item.subagents !== subagents || item.subagents_cost_usd !== subagents_cost_usd)
        items[index - from] = { ...item, subagents, subagents_cost_usd };
    }
  }
  const questions = applyUserQuestionUpdates(items, from, page.user_question_updates);
  return applySecretRequestUpdates(questions, from, page.secret_request_updates);
}

function withUpdates(page: ChatPage): ChatPage {
  const result = { ...page, items: updatedItems(page.items, page.from, page) };
  delete result.turn_updates;
  delete result.user_question_updates;
  delete result.secret_request_updates;
  return result;
}

export type ChatMatch = { index: number; ts: string; kind: ChatItem['kind']; snippet: string };

const chatPath = (name: string) => `/api/sessions/${encodeURIComponent(name)}/chat`;

export function chatImageUrl(
  name: string,
  subagent: string | null,
  conversation: string | null,
  index: number,
  k: number,
): string {
  const owner = subagent ? `/subagents/${encodeURIComponent(subagent)}` : '';
  const query = conversation ? `?c=${encodeURIComponent(conversation)}` : '';
  return `/api/sessions/${encodeURIComponent(name)}${owner}/chat/${index}/images/${k}${query}`;
}

export async function searchChat(name: string, text: string, signal: AbortSignal) {
  const url = `${chatPath(name)}?${new URLSearchParams({ q: text })}`;
  return (await getJSON<{ matches: ChatMatch[] }>(url, signal)).matches;
}

export function loadChatAt(
  name: string,
  at: { around: number } | { since: string },
  signal: AbortSignal,
): Promise<ChatPage> {
  const params = new URLSearchParams({ limit: String(CHAT_FIRST) });
  if ('around' in at) params.set('around', String(at.around));
  else params.set('since', at.since);
  return getJSON<ChatPage>(`${chatPath(name)}?${params}`, signal);
}

type ToolUpdate = { user_question: UserQuestionUpdate; secret_request: SecretRequestUpdate };
function toolUpdates<K extends keyof ToolUpdate>(key: K) {
  return (items: ChatItem[], from: number, updates?: ToolUpdate[K][]) => {
    let next = items;
    for (const update of updates ?? []) {
      const at = update.index - from;
      const item = next[at];
      const value = (update as Partial<ToolItem>)[key];
      if (item?.kind !== 'tool' || JSON.stringify(item[key]) === JSON.stringify(value)) continue;
      if (next === items) next = [...items];
      next[at] = { ...item, [key]: value };
    }
    return next;
  };
}

export const applyUserQuestionUpdates = toolUpdates('user_question');
export const applySecretRequestUpdates = toolUpdates('secret_request');
