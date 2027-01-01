import { client, json, itemAction } from '../../api/client';

export type MessageState = 'open' | 'answered' | 'overdue' | 'closed';

type MessageBase = { sent: string; from: string; to: string; text: string };

type ObservedMessage = MessageBase & {
  via: 'claude';
  kind: 'session' | 'agent';
  summary: string | null;
  seen: ('out' | 'in')[];
  allowed: boolean;
};

export type FlotillaMessage = MessageBase & {
  via: 'flotilla';
  id: string;
  kind: string;
  card: string | null;
  re: string | null;
  state: MessageState;
  reply_required?: boolean;
  delivery: 'peer' | 'channel' | 'inline' | 'file';
  delivered_ts?: string | null;
  stuck_reason?: string | null;
  closed_ts?: string | null;
  redelivered_ts?: string | null;
  user_seen?: boolean;
};

type UserMessage = MessageBase & { via: 'user'; kind: null };

export type Message = ObservedMessage | FlotillaMessage | UserMessage;

export type MessageRow = Message & { key: string };

export function replyStateLabel(message: FlotillaMessage): string {
  return message.reply_required === false ? 'No reply required' : message.state;
}

type Pending = Extract<MessageRow, { via: 'flotilla' }> & { state: 'open' | 'overdue' };
export function pending(row: MessageRow): row is Pending {
  return row.via === 'flotilla' && (row.state === 'open' || row.state === 'overdue');
}

export function replyHint(row: MessageRow) {
  return pending(row) ? `owes: ${row.to}${row.stuck_reason ? ` · ${row.stuck_reason}` : ''}` : null;
}

export function isOverdue(row: MessageRow): row is FlotillaMessage & { key: string } {
  return row.via === 'flotilla' && row.state === 'overdue';
}

export const MESSAGES_LIMIT = 200;
export const MESSAGES_MAX = 1000;

function withKeys(items: Message[]): MessageRow[] {
  const seen = new Map<string, number>();
  return items.map((item) => {
    if (item.via === 'flotilla') return { ...item, key: item.id };
    const base = `${item.sent}|${item.from}|${item.to}|${item.text}`;
    const repeat = seen.get(base) ?? 0;
    seen.set(base, repeat + 1);
    return { ...item, key: `${base}|${repeat}` };
  });
}

type Filters = { session?: string; state?: 'overdue' | 'refused'; limit: number };
type CursorQuery = Filters & { workspace?: string; state?: 'overdue'; after: string };

type MessageQuery = Filters & Partial<Pick<CursorQuery, 'after' | 'workspace'>>;
function messages<T>(filters: MessageQuery, signal: AbortSignal) {
  const { limit, session, state, after, workspace } = filters;
  const query = {
    limit,
    after,
    session: session || undefined,
    workspace: workspace || undefined,
    state,
  };
  return json<T>(client.GET('/api/messages', { params: { query }, signal }));
}

export async function fetchMessages({ limit, session, state }: Filters, signal: AbortSignal) {
  return withKeys(await messages<Message[]>({ limit, session, state }, signal));
}

export async function fetchMessagesAfter(filters: CursorQuery, signal: AbortSignal) {
  const { items, cursor } = await messages<{ items: Message[]; cursor: string }>(filters, signal);
  return { items: withKeys(items), cursor };
}

export function mergeMessages(
  loaded: MessageRow[],
  changed: MessageRow[],
  limit: number,
): MessageRow[] {
  if (changed.length === 0) return loaded.length <= limit ? loaded : loaded.slice(0, limit);
  const byKey = new Map(loaded.map((row) => [row.key, row]));
  for (const row of changed) byKey.set(row.key, row);
  return [...byKey.values()]
    .sort((a, b) => Date.parse(b.sent) - Date.parse(a.sent))
    .slice(0, limit);
}

export function sessionOf(end: string): string {
  return end.split('/')[0];
}

export const markSeen = itemAction('/api/messages/{message_id}/seen');
export const closeMessage = itemAction<{ id: string; state: 'closed'; closed_ts: string }>(
  '/api/messages/{message_id}/close',
);
export const deliverMessage = itemAction<{ id: string; delivery: 'peer' | 'queued' }>(
  '/api/messages/{message_id}/deliver',
);

export function unseenRefusals(rows: MessageRow[]) {
  return rows.filter(
    (row): row is Extract<MessageRow, { via: 'flotilla' }> =>
      row.via === 'flotilla' && row.kind === 'refuse' && !row.user_seen,
  );
}
