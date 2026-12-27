import { usePolling, useResource } from '#board-ui';
import { useRef } from 'react';
import { keepEqual } from '../../api/keepEqual';

const intervalMs = 60_000;

/** Recompute the range on each read and skip incomplete custom ranges. */
export function useStatsPoll<T>(
  enabled: boolean,
  scope: string,
  prepare: () => ((signal: AbortSignal) => Promise<T>) | undefined,
) {
  const resource = useResource<T>();
  const last = useRef<T | null>(null);
  const polling = usePolling(
    (signal) => {
      const read = prepare();
      if (!read) return;
      return resource.load(async (own) => {
        const next = await read(AbortSignal.any([own, signal]));
        last.current = keepEqual(last.current, next);
        return last.current;
      });
    },
    { enabled, scope, intervalMs, timeoutMs: 30_000 },
  );
  return { resource, polling, intervalMs };
}
