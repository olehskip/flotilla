import { usePolledResource } from '../../ui/PolledPage';
import { useNow, usePopupsOpen, type Polling, type Resource } from '#board-ui';
import { createContext, useContext, useEffect, type ReactNode } from 'react';
import { setTitleUsage } from '../../app/title';
import { fetchUsageLeft, usageLevel, type UsageLeft } from './model';

export const USAGE_LEFT_POLL_MS = 15_000;

type UsageLeftPoll = { usage: Resource<UsageLeft>; polling: Polling };

const UsageLeftContext = createContext<UsageLeftPoll | null>(null);

/**
 * The one poll of `/api/usage-left` (round 4 D15), every 15 s and paused under popups: the Usage
 * left page shows it, and the page title gets a mark while a limit warns or is rejected.
 */
export function UsageLeftProvider({ children }: { children: ReactNode }) {
  const { resource: usage, polling } = usePolledResource(
    fetchUsageLeft,
    USAGE_LEFT_POLL_MS,
    !usePopupsOpen(),
  );
  const now = useNow(60_000);
  const level = usage.data ? usageLevel(usage.data.limits, now) : null;
  useEffect(() => setTitleUsage(level), [level]);
  return (
    <UsageLeftContext.Provider value={{ usage, polling }}>{children}</UsageLeftContext.Provider>
  );
}

/** The shared usage-left poll; only inside `UsageLeftProvider`. */
export function useUsageLeft(): UsageLeftPoll {
  const value = useContext(UsageLeftContext);
  if (!value) throw new Error('useUsageLeft needs a UsageLeftProvider above it');
  return value;
}
