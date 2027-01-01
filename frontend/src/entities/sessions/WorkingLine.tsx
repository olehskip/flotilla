import { QuestionCircleOutlined } from '@ant-design/icons';
import { Badge, Flex, Spin } from 'antd';
import { useNow } from '#board-ui';
import { activityParts, runActivityParts, runsActivityParts } from './activity';
import { showActivity } from './chatDisplay';
import { useChatVisibility } from './chatVisibility';
import { BackgroundButton } from './BackgroundButton';
import { useBoard } from './board';
import { ActivityLine, RunSpin } from './cells';
import { can, isLiveRun, type SessionRow } from './model';

function WorkingButton({
  parts,
  onOpen,
  warning = false,
}: {
  parts: { words: string; time: string | null };
  onOpen?: () => void;
  /** A stalled or paused tracked run, in the warning colour (tracked-runs F11). */
  warning?: boolean;
}) {
  const line = <ActivityLine {...parts} secondary={!warning} warning={warning} />;
  if (!onOpen) return line;
  return (
    <button
      type="button"
      className="flotilla-link-button pk-truncate"
      title="What it is doing: tasks and subagents"
      onClick={onOpen}
    >
      {line}
    </button>
  );
}

/**
 * The line over the composer while the session is busy, waits for the user, or has live tracked
 * runs (spec V2, tracked-runs D3): what it does in words and the time ticking; Interrupt is in the
 * composer's button row (spec MB). Agents without an activity show `working…`. "To background"
 * moves the newest movable call (background-tool D7). The running tracked runs share one line
 * (`backfill 38% · ETA 13:30 · import 1200 docs`); a stalled or paused one gets its own line in the
 * warning colour (tracked-runs F11).
 */
export function WorkingLine({
  session,
  onOpen,
}: {
  session: SessionRow;
  /** Opens the full Doing panel (a grid pane, spec W9.4). */
  onOpen?: () => void;
}) {
  const now = useNow(1000);
  const { refresh } = useBoard();
  const { status, activity } = session;
  const visibility = useChatVisibility(session.name);
  const liveRuns = (session.runs ?? []).filter(isLiveRun);
  const runningRuns = liveRuns.filter((run) => run.state === 'running');
  const heldRuns = liveRuns.filter((run) => run.state !== 'running');
  const waiting = status === 'waiting' || activity?.phase === 'waiting_input';
  const hasActivity = status === 'busy' || waiting;
  if (!hasActivity && liveRuns.length === 0) return null;
  const retrying = activity?.phase === 'retrying';
  const parts =
    activity && activity.phase !== 'idle' && showActivity(activity, visibility)
      ? activityParts(activity, now)
      : {
          words: waiting ? 'waiting for you (a question or permission)' : 'working…',
          time: null,
        };
  return (
    <Flex vertical gap={4} style={{ minWidth: 0 }}>
      {hasActivity && (
        <Flex gap={8} align="center" style={{ minWidth: 0 }}>
          {retrying ? (
            <Badge status="warning" aria-label="retrying" />
          ) : waiting ? (
            <span className="pk-text-secondary">
              <QuestionCircleOutlined />
            </span>
          ) : (
            <Spin size="small" />
          )}
          <WorkingButton parts={parts} onOpen={onOpen} warning={retrying} />
          <BackgroundButton
            name={session.name}
            movable={session.movable_tools}
            capable={can(session, 'background_tool')}
            refresh={refresh}
          />
        </Flex>
      )}
      {runningRuns.length > 0 && (
        <Flex gap={8} align="center" style={{ minWidth: 0 }}>
          <RunSpin />
          <WorkingButton parts={runsActivityParts(runningRuns, now)} onOpen={onOpen} />
        </Flex>
      )}
      {heldRuns.map((run) => (
        <Flex key={run.id} gap={8} align="center" style={{ minWidth: 0 }}>
          <Badge status="warning" aria-label={run.state} />
          <WorkingButton parts={runActivityParts(run, now)} onOpen={onOpen} warning />
        </Flex>
      ))}
    </Flex>
  );
}
