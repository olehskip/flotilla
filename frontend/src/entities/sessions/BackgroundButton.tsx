import { Button, Flex, Typography } from 'antd';
import { classifyActionError, useAction } from '#board-ui';
import { useEffect } from 'react';
import { ApiError } from '../../api/http';
import { backgroundTool, type MovableTool } from './model';

export const NOTHING_TO_MOVE = 'Nothing to move: the call ended or cannot run in the background.';

/** The agent answered that it could not move the call: shown inline, not as a failure. */
class NothingToMove extends Error {}

export const backgroundKey = (name: string) => `background:${name}`;

// The call each session's last move named; its note goes once that call is no longer movable.
const tried = new Map<string, string>();

/**
 * "To background" for the newest running Bash or Agent call of the main agent the runner can
 * move (background-tool D7), only with the driver's `background_tool` capability. A call the
 * agent could not move, or an error, shows inline.
 */
export function BackgroundButton({
  name,
  movable,
  capable,
  refresh,
}: {
  name: string;
  movable: MovableTool[] | undefined;
  capable: boolean;
  refresh?: () => unknown;
}) {
  const act = useAction();
  const key = backgroundKey(name);
  const newest = capable ? (movable?.at(-1) ?? null) : null;
  const error = act.error(key);
  const pending = act.pending(key);
  const ids = capable ? (movable ?? []).map((call) => call.tool_use_id).join(' ') : '';
  // The note of a move ("Nothing to move", an error) is about one call: it goes when that call is
  // no longer listed (it ended or was moved), so it never lingers or comes back on a later turn.
  useEffect(() => {
    const call = tried.get(name);
    if (call === undefined || pending || ids.split(' ').includes(call)) return;
    tried.delete(name);
    act.clearError(key);
  }, [act, key, name, ids, pending, error]);
  if (!capable) return null;

  const move = (call: MovableTool) => {
    tried.set(name, call.tool_use_id);
    void act.run(
      key,
      async (signal) => {
        const reply = await backgroundTool(name, call.tool_use_id, signal);
        if (!reply.backgrounded) throw new NothingToMove(NOTHING_TO_MOVE);
        return reply;
      },
      {
        name: `Move ${call.tool} to the background in`,
        target: name,
        timeoutMs: 20_000,
        success: `${name}: ${call.tool} moved to the background`,
        inlineError: true,
        // The agent's own error is a 502: it was not moved.
        classify: (failure) =>
          failure instanceof NothingToMove ||
          (failure instanceof ApiError && failure.status === 502)
            ? 'failed'
            : classifyActionError(failure),
        refresh,
      },
    );
  };

  if (!newest && !error) return null;
  return (
    <Flex gap={8} align="center" style={{ minWidth: 0, flexShrink: 0, maxWidth: '100%' }}>
      {newest && (
        <Button
          size="small"
          aria-label="Move to background"
          title={`Move the running ${newest.tool} call to the background; the turn goes on`}
          loading={act.pending(key)}
          onClick={() => move(newest)}
        >
          To background
        </Button>
      )}
      {error && (
        <Typography.Text
          type={error === NOTHING_TO_MOVE ? 'secondary' : 'danger'}
          className="pk-truncate"
          title={error}
        >
          {error}
        </Typography.Text>
      )}
    </Flex>
  );
}
