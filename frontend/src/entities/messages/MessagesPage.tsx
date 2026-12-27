import { MessagesTab } from './MessagesTab';
import { useCallback, useMemo } from 'react';
import { useBoard } from '../sessions/board';
import { SessionLink } from '../sessions/SessionLink';
import { usePageActive } from '../../app/tabs';

/** All messages sessions sent each other, newest first. */
export function MessagesPage() {
  const pageActive = usePageActive();
  // Only to tell flotilla sessions (linked to their page) from outside names.
  const { board } = useBoard();
  const sessionKey = useMemo(
    () => Object.keys(board.data?.sessions ?? {}).join('\n'),
    [board.data?.sessions],
  );
  const sessions = useMemo(() => new Set(sessionKey ? sessionKey.split('\n') : []), [sessionKey]);
  const renderEnd = useCallback(
    (end: string) => <SessionLink end={end} sessions={sessions} />,
    [sessions],
  );

  return (
    <MessagesTab
      page
      title="Messages between sessions"
      enabled={pageActive}
      renderEnd={renderEnd}
    />
  );
}
