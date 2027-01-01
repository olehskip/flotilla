import { PeekButton } from '../../app/Peek';
import { Link, resolvedSessionPath } from '../../app/router';
import { sessionOf } from '../messages/model';
import { useOptionalBoard, useSessionDirectory } from './board';
import type { StartedBy } from './model';

/** A message end or node name: a link to the session's page for flotilla sessions, else plain text. */
export function SessionLink({
  end,
  sessions,
  onNavigate,
  peek,
}: {
  end: string;
  sessions: ReadonlySet<string>;
  onNavigate?: () => void;
  peek?: boolean;
}) {
  const directory = useSessionDirectory();
  const name = sessionOf(end);
  if (!sessions.has(name)) return <span className="pk-mono">{end}</span>;
  return (
    <>
      <Link to={resolvedSessionPath(name, directory)} onNavigate={onNavigate}>
        {end}
      </Link>
      {peek && <PeekButton name={name} />}
    </>
  );
}

/** Link provenance only when the original manager's stable board identity still exists. */
export function StartedByLink({ source, prefix = true }: { source: StartedBy; prefix?: boolean }) {
  const board = useOptionalBoard();
  const current = Object.entries(board?.board.data?.sessions ?? {}).find(
    ([, session]) => session.id === source.session_id,
  )?.[0];
  return (
    <>
      {prefix && 'Started by '}
      {current ? <SessionLink end={current} sessions={new Set([current])} /> : source.session_name}
    </>
  );
}
