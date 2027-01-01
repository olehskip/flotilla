import { useQuery, skipToken, QueryClient, QueryClientContext } from '@tanstack/react-query';
import { usePolling } from './polling';
import { useContext, useId, useLayoutEffect, useMemo, useState } from 'react';

type Snapshot<T> = {
  data: T | null;
  error: string | null;
  updatedAt: number | null;
  interrupted: boolean;
};

export type Resource<T> = Snapshot<T> & {
  loading: boolean;
  load(loader: (signal: AbortSignal) => Promise<T>): Promise<boolean>;
  update(updater: (previous: T | null) => T | null): void;
  cancel(): void;
  reset(): void;
};

const empty = { data: null, error: null, updatedAt: null, interrupted: false };

/** Keep the last observation visible until its replacement arrives. */
export function useResource<T>(identity: string | null = null): Resource<T> {
  // Standalone panels have no app provider.
  const provided = useContext(QueryClientContext);
  const [client] = useState(() => provided ?? new QueryClient());
  const id = useId();
  const owner = useMemo(() => {
    const queryKey = ['resource', id, identity];
    const options = {
      queryKey,
      gcTime: 0,
      structuralSharing: false,
      staleTime: 0,
      retry: false,
      networkMode: 'always',
    } as const;
    const previous = () => client.getQueryData<Snapshot<T>>(queryKey) ?? empty;
    const cancelRead = () => void client.cancelQueries({ queryKey, exact: true });
    let mounted = true;

    const actions: Omit<Resource<T>, keyof Snapshot<T> | 'loading'> = {
      async load(loader) {
        if (!mounted) return false;
        cancelRead();
        let ok = false;
        await client.prefetchQuery({
          ...options,
          queryFn: async ({ signal }): Promise<Snapshot<T>> => {
            try {
              const data = await loader(signal);
              ok = true;
              return { ...empty, data, updatedAt: Date.now() };
            } catch (error) {
              const interrupted = error instanceof Error && error.name === 'AbortError';
              const message = error instanceof Error ? error.message : String(error);
              const last = previous();
              return { ...last, interrupted, error: interrupted ? last.error : message };
            }
          },
        });
        return ok;
      },
      update(updater) {
        cancelRead();
        const last = previous();
        client.setQueryData(queryKey, { ...last, data: updater(last.data) });
      },
      cancel() {
        if (!client.isFetching({ queryKey, exact: true })) return;
        cancelRead();
        client.setQueryData(queryKey, { ...previous(), interrupted: true });
      },
      reset() {
        cancelRead();
        client.setQueryData(queryKey, empty);
      },
    };
    function mount() {
      mounted = true;
      return () => {
        mounted = false;
        cancelRead();
      };
    }
    return { options, actions, mount };
  }, [client, id, identity]);
  const { data = empty, isFetching } = useQuery<Snapshot<T>>(
    { ...owner.options, queryFn: skipToken, initialData: empty },
    client,
  );
  useLayoutEffect(() => owner.mount(), [owner]);
  return useMemo(
    () => ({ ...data, loading: isFetching, ...owner.actions }),
    [data, isFetching, owner],
  );
}

/** Cancel a read on either resource replacement or poll cancellation. */
export function usePolledResource<T>(
  read: (signal: AbortSignal, previous: T | null) => Promise<T>,
  options: Parameters<typeof usePolling>[1] & { identity?: string | null },
) {
  const resource = useResource<T>(options.identity);
  const polling = usePolling(
    (signal) => resource.load((own) => read(AbortSignal.any([own, signal]), resource.data)),
    options,
  );
  return { resource, polling, intervalMs: options.intervalMs };
}
