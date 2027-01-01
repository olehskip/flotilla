import { usePolling } from '#board-ui';
import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from 'react';
import { fetchVersion } from './api';
import { noticeText, outdated, VERSION_POLL_MS, type Baked, type Changes } from './model';

/** This page's own version, baked in by the build; both null in `npm run dev`. */
const BAKED: Baked = __FLOTILLA_VERSION__;

/** What the deploy notice shows: one live version (`key`), its line and the commits it counts. */
export type DeployNoticeState = { key: string; text: string; changes: Changes | null };

type DeployNoticeValue = { notice: DeployNoticeState | null; dismiss: () => void };

const DeployContext = createContext<DeployNoticeValue>({ notice: null, dismiss: () => {} });

/**
 * The one poll of `/api/version` (deploy notice): every 30 s, and once when the browser tab shows
 * again, whatever board tab is open. It keeps serve's commit from its first answer as the baseline
 * and, for each new live version (`key`), reads the commits between the versions once. A failed
 * check changes nothing. A dismissed key stays hidden until the key changes; nothing persists.
 */
export function DeployProvider({ children }: { children: ReactNode }) {
  const firstServe = useRef<string | null | undefined>(undefined);
  const resolved = useRef(new Map<string, DeployNoticeState>());
  const [notice, setNotice] = useState<DeployNoticeState | null>(null);
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(new Set());

  const check = useCallback(async (signal: AbortSignal) => {
    const live = await fetchVersion(signal).catch(() => null);
    if (!live) return;
    if (firstServe.current === undefined) firstServe.current = live.serve_commit;
    const found = outdated(BAKED, firstServe.current, live);
    if (!found) return setNotice(null);
    const known = resolved.current.get(found.key);
    if (known) return setNotice(known);
    let changes: Changes | null = null;
    let failed = false;
    if (found.since !== null && found.until !== null) {
      try {
        changes = (await fetchVersion(signal, { since: found.since, until: found.until })).changes;
      } catch {
        if (signal.aborted) return;
        // Show the notice without the list now, and ask for the list again on the next check.
        failed = true;
      }
    }
    const next = { key: found.key, text: noticeText(changes), changes };
    if (!failed) resolved.current.set(found.key, next);
    setNotice(next);
  }, []);

  usePolling(check, { intervalMs: VERSION_POLL_MS, timeoutMs: 10_000 });

  const key = notice?.key;
  const dismiss = useCallback(() => {
    if (key !== undefined) setDismissed((keys) => new Set(keys).add(key));
  }, [key]);
  const shown = notice && !dismissed.has(notice.key) ? notice : null;
  return (
    <DeployContext.Provider value={{ notice: shown, dismiss }}>{children}</DeployContext.Provider>
  );
}

/** The deploy notice to show, or null; outside `DeployProvider` always null. */
export function useDeployNotice(): DeployNoticeValue {
  return useContext(DeployContext);
}
