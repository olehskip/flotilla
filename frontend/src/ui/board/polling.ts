import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

export type Polling = {
  refresh(reasonOrEvent?: unknown): void;
  hint(): void;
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

const MAX_BACKOFF_MS = 30_000;

/** Own one replaceable read per scope, with backoff on failed/timed-out polls. */
export function usePolling(
  run: (signal: AbortSignal) => Promise<unknown> | void,
  { intervalMs, enabled = true, timeoutMs, scope }: Options,
): Polling {
  const [running, setRunning] = useState(false);
  const current = useRef<Read | null>(null);
  const latest = useRef<{ run: typeof run; timeoutMs?: number; intervalMs: number } | null>(null);
  const failures = useRef(0);
  const lastFinish = useRef<number | null>(null);
  const hintRef = useRef<(() => void) | null>(null);
  const clearHintRef = useRef<(() => void) | null>(null);
  const hint = useCallback(() => hintRef.current?.(), []);
  const scheduleRef = useRef<(() => void) | null>(null);
  useLayoutEffect(() => {
    latest.current = { run, timeoutMs, intervalMs };
  });
  useLayoutEffect(
    () => () => {
      latest.current = null;
      failures.current = 0;
      lastFinish.current = null;
      current.current?.controller.abort();
      current.current = null;
    },
    [scope],
  );

  const start = useCallback((trigger: 'activate' | 'interval' | 'refresh', reason?: unknown) => {
    if (!latest.current) return;
    if (trigger === 'refresh' && reason !== 'promote' && reason !== 'return') failures.current = 0;
    const pending = current.current;
    if (pending) {
      const replace = trigger === 'refresh' && reason !== 'promote' && reason !== 'return';
      if (!replace || pending.activating) return;
      pending.controller.abort();
    }
    if (trigger === 'refresh' || trigger === 'activate') clearHintRef.current?.();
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
    let timedOut = false;
    const timer =
      timeoutMs === undefined
        ? undefined
        : setTimeout(() => {
            timedOut = true;
            controller.abort(new DOMException('Read timed out', 'TimeoutError'));
          }, timeoutMs);
    // Polls can combine several resources. Release the poll even if one ignores its signal.
    read.done = new Promise<unknown>((resolve, reject) => {
      controller.signal.addEventListener('abort', () => resolve(false), { once: true });
      Promise.resolve(run(controller.signal)).then(resolve, reject);
    }).then(
      (outcome) => release(timedOut || outcome === false),
      () => release(true),
    );
    function release(failed: boolean) {
      clearTimeout(timer);
      if (current.current === read) {
        current.current = null;
        lastFinish.current = Date.now();
        setRunning(false);
        if (failed && (!controller.signal.aborted || timedOut)) {
          failures.current = Math.min(failures.current + 1, 4);
        } else if (!failed) {
          failures.current = 0;
        }
        scheduleRef.current?.();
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
    let nextTimer: ReturnType<typeof setTimeout> | undefined;
    const clearNext = () => {
      if (nextTimer !== undefined) {
        clearTimeout(nextTimer);
        nextTimer = undefined;
      }
    };
    let hinted = false;
    const clearHint = () => {
      hinted = false;
      clearNext();
    };
    clearHintRef.current = clearHint;
    const schedule = (returning = false) => {
      clearNext();
      if (disposed || document.hidden || current.current) return;
      if (failures.current) hinted = false;
      const base = latest.current?.intervalMs ?? intervalMs;
      const delay =
        failures.current > 0
          ? Math.min(Math.max(base, MAX_BACKOFF_MS), base * 2 ** failures.current)
          : hinted
            ? 125
            : base;
      const elapsed = Date.now() - (lastFinish.current ?? 0);
      // Spread returning panels across a short window and honor outstanding failure backoff.
      const wait = returning
        ? Math.max(failures.current ? delay - elapsed : 0, Math.random() * Math.min(base, 500))
        : delay;
      nextTimer = setTimeout(() => {
        nextTimer = undefined;
        hinted = false;
        if (!disposed && !document.hidden) start('interval');
      }, wait);
    };
    // A burst advances one poll. A hint during a read schedules one follow-up.
    hintRef.current = () => {
      if (document.hidden || failures.current || hinted) return;
      hinted = true;
      schedule();
    };
    scheduleRef.current = schedule;
    const activate = () => {
      clearNext();
      if (!disposed && !document.hidden) start('activate');
    };
    // Defer the initial read past StrictMode's setup/cleanup probe.
    queueMicrotask(activate);
    const visibilityChanged = () => {
      if (lastFinish.current === null) activate();
      else schedule(true);
    };
    document.addEventListener('visibilitychange', visibilityChanged);
    return () => {
      disposed = true;
      hintRef.current = null;
      if (clearHintRef.current === clearHint) clearHintRef.current = null;
      clearNext();
      if (scheduleRef.current === schedule) scheduleRef.current = null;
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  }, [enabled, intervalMs, scope, start]);

  return { running, refresh, settled, hint };
}
