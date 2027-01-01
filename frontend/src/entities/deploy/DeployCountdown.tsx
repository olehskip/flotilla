import { usePolling } from '#board-ui';
import { useEffect, useState } from 'react';
import { getJSON } from '../../api/http';
import type { PageVersion } from './model';

type Announcement = { ts: string; boot: string; commit: string | null; text: string };
type DeployState = { notice: Announcement | null; boot: string; page: PageVersion | null };

/** Show a short countdown for an announced restart, then recover the open board. */
export function useDeployCountdown() {
  const [deploy, setDeploy] = useState<DeployState | null>(null);
  const [now, setNow] = useState(Date.now);
  usePolling(
    async (signal) => {
      const current = await getJSON<DeployState>('/api/deploy-notice', signal);
      setDeploy((previous) =>
        previous?.notice?.ts === current.notice?.ts &&
        previous?.boot === current.boot &&
        previous?.page?.build === current.page?.build
          ? previous
          : current,
      );
    },
    { intervalMs: 1000, timeoutMs: 900 },
  );
  const notice = deploy?.notice;
  const started = notice ? Date.parse(notice.ts) : null;
  useEffect(() => {
    if (started === null || Date.now() - started >= 60_000) return;
    const tick = () => setNow(Date.now());
    const clock = window.setInterval(tick, 250);
    const stop = window.setTimeout(
      () => window.clearInterval(clock),
      Math.max(0, started + 60_000 - Date.now()),
    );
    return () => {
      window.clearInterval(clock);
      window.clearTimeout(stop);
    };
  }, [started]);
  const age = started === null ? Infinity : Math.max(now, Date.now()) - started;
  const returned = !!notice && notice.boot !== deploy?.boot;
  const built = __FLOTILLA_VERSION__.build;
  const reload =
    returned && age < 60_000 && !!built && !!deploy?.page?.build && built !== deploy.page.build;
  useEffect(() => {
    if (!reload) return;
    const timer = window.setTimeout(() => window.location.reload(), 600);
    return () => window.clearTimeout(timer);
  }, [reload]);
  if (!notice || age >= (returned ? 60_000 : 15_000)) return null;
  const seconds = Math.max(0, Math.min(3, Math.ceil((3000 - age) / 1000)));
  const headline = returned
    ? 'flotilla is back'
    : seconds
      ? `flotilla restarts in ${seconds} s for a deploy`
      : 'flotilla is restarting';
  return { ...notice, headline };
}
