import { updateAge, useNow } from '#board-ui';
import { Button, Flex } from 'antd';
import { createContext, useContext, useEffect, useState } from 'react';

export const ChatSyncTime = createContext<number | null>(null);

/** Measure a stall only while the current conversation is actively polling. */
export function PhoneChatStatus({ error, refresh }: { error: string | null; refresh: () => void }) {
  const synced = useContext(ChatSyncTime);
  const now = useNow();
  const [started, setStarted] = useState(Date.now);
  const [hidden, setHidden] = useState(() => document.hidden);
  const [offline, setOffline] = useState(() => navigator.onLine === false);
  useEffect(() => {
    const disconnected = () => setOffline(true);
    const resume = () => {
      setHidden(document.hidden);
      setOffline(navigator.onLine === false);
      setStarted(Date.now());
    };
    const connected = () => {
      resume();
      if (!document.hidden) refresh();
    };
    window.addEventListener('offline', disconnected);
    window.addEventListener('online', connected);
    document.addEventListener('visibilitychange', resume);
    return () => {
      window.removeEventListener('offline', disconnected);
      window.removeEventListener('online', connected);
      document.removeEventListener('visibilitychange', resume);
    };
  }, [refresh]);

  if (hidden) return null;
  const stalled = now - Math.max(started, synced ?? 0) >= 10_000;
  const failed = offline || !!error || stalled;
  const live = synced !== null && synced >= started;
  const label = offline ? 'Offline' : failed ? 'Reconnecting' : live ? 'Live' : 'Checking';
  return (
    <Flex className="flotilla-chat-sync" align="center" justify="center" gap={6} wrap>
      <span role="status">{label}</span>
      {failed && synced !== null && (
        <span className="pk-text-secondary">Synced {updateAge(synced, now)}</span>
      )}
      {failed && (
        <Button size="small" aria-label="Retry chat refresh" onClick={refresh}>
          Retry
        </Button>
      )}
    </Flex>
  );
}
