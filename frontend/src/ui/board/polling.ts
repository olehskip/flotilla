import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

export type Polling = {
  refresh(reasonOrEvent?: unknown): void;
  settled(): Promise<void>;
  running: boolean;
};

type Options = {
  intervalMs: number;
  enabled?: boolean;
  timeoutMs?: number;
  scope?: string | number | null;
};

type Read = {
  controller: AbortController;
  done: Promise<void>;
  activating: boolean;
};

/** Own one replaceable read per scope, even when a transport ignores cancellation. */
export function usePolling(
  run: (signal: AbortSignal) => Promise<unknown> | void,
  { intervalMs, enabled = true, timeoutMs, scope }: Options,
): Polling {
  const [running, setRunning] = useState(false);
  const current = useRef<Read | null>(null);
  const latest = useRef<{ run: typeof run; timeoutMs?: number } | null>(null);
  useLayoutEffect(() => {
    latest.current = { run, timeoutMs };
  });
  useLayoutEffect(
    () => () => {
      latest.current = null;
      current.current?.controller.abort();
      current.current = null;
    },
    [scope],
  );

  const start = useCallback((trigger: 'activate' | 'interval' | 'refresh', reason?: unknown) => {
    if (!latest.current) return;
    const pending = current.current;
    if (pending) {
      const replace = trigger === 'refresh' && reason !== 'promote' && reason !== 'return';
      if (!replace || pending.activating) return;
      pending.controller.abort();
    }
    const { run, timeoutMs } = latest.current;
    const controller = new AbortController();
    const read = { controller, done: Promise.resolve(), activating: trigger === 'activate' };
    current.current = read;
    setRunning(true);
    // An activation callback may also ask for this read in the same task.
    if (read.activating)
      setTimeout(() => {
        read.activating = false;
      }, 0);
    const timer =
      timeoutMs === undefined
        ? undefined
        : setTimeout(
            () => controller.abort(new DOMException('Read timed out', 'TimeoutError')),
            timeoutMs,
          );
    // Polls can combine several resources. Release the poll even if one ignores its signal.
    read.done = new Promise<unknown>((resolve, reject) => {
      controller.signal.addEventListener('abort', resolve, { once: true });
      Promise.resolve(run(controller.signal)).then(resolve, reject);
    }).then(release, release);
    function release() {
      clearTimeout(timer);
      if (current.current === read) {
        current.current = null;
        setRunning(false);
      }
    }
  }, []);

  const refresh = useCallback((reason?: unknown) => start('refresh', reason), [start]);
  const settled = useCallback(async () => {
    await Promise.resolve();
    while (current.current) await current.current.done;
  }, []);

  useEffect(() => {
    if (!current.current) setRunning(false);
    if (!enabled) return;
    let disposed = false;
    const activate = () => {
      if (!disposed && !document.hidden) start('activate');
    };
    // Defer the initial read past StrictMode's setup/cleanup probe.
    queueMicrotask(activate);
    document.addEventListener('visibilitychange', activate);
    const interval = setInterval(() => {
      if (!document.hidden) start('interval');
    }, intervalMs);
    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', activate);
      clearInterval(interval);
    };
  }, [enabled, intervalMs, scope, start]);

  return { running, refresh, settled };
}
