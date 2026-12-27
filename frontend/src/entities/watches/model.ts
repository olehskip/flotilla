import { ApiError } from '../../api/http';
import { client, json } from '../../api/client';

export type Watch = {
  id: string;
  session: string;
  kind: string;
  state: 'active' | 'matched' | 'expired' | 'failed' | 'canceled';
  deadline: string;
  fires: number;
  max_fires: number;
};

/** Read the watches visible to the board. */
export async function fetchWatches(signal: AbortSignal): Promise<Watch[]> {
  try {
    return await json<Watch[]>(client.GET('/api/watches', { signal }));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return [];
    throw error;
  }
}

/** Cancel a watch from the board. */
export function cancelWatch(id: string, signal: AbortSignal): Promise<Watch> {
  return json(
    client.DELETE('/api/watches/{watch_id}', { params: { path: { watch_id: id } }, signal }),
  );
}
