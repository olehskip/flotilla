import { client, json, read } from '../../api/client';
import { MESSAGES_MAX, fetchMessages, type MessageRow } from '../messages/model';

export const CARD_STATES = ['open', 'assigned', 'doing', 'blocked', 'done'] as const;
export type CardState = (typeof CARD_STATES)[number];

/** One item of `GET /api/cards` (spec B2). */
export type TaskCard = {
  id: string;
  title: string;
  spec: string | null;
  by: string;
  state: CardState;
  owner: string | null;
  messages: string[];
};

/** Every card in id order (spec B2). */
export const fetchCards = read<TaskCard[]>('/api/cards');

/** Add a card as the user (spec B1); an empty spec is left out. */
export function addCard(title: string, spec: string, signal: AbortSignal): Promise<{ id: string }> {
  return json(client.POST('/api/cards', { body: spec ? { title, spec } : { title }, signal }));
}

/** The flotilla messages of a card, newest first. */
export async function fetchCardThread(card: TaskCard, signal: AbortSignal): Promise<MessageRow[]> {
  const ids = new Set(card.messages);
  const items = await fetchMessages({ limit: MESSAGES_MAX }, signal);
  return items.filter((item) => item.via === 'flotilla' && ids.has(item.id));
}
