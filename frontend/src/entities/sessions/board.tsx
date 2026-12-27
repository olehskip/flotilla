import { usePolling, usePopupsOpen, useResource, type Polling, type Resource } from '#board-ui';
import { createContext, useCallback, useContext, useEffect, useRef, type ReactNode } from 'react';
import { keepEqual } from '../../api/keepEqual';
import { takePrefetch } from '../../api/prefetch';
import { renameSessionTabs } from '../../app/tabs';
import { setTitleAttention } from '../../app/title';
import {
  applyRemoteUiState,
  fetchUiState,
  snapshotUiStateEpochs,
  type UiStateResponse,
} from '../../app/uiState';
import { fetchGraphEdges, type Pair } from '../graph/model';
import { fetchWorkspaces, type Workspace } from '../workspaces/model';
import { fetchBoard, type Board } from './model';

export const BOARD_POLL_MS = 3000;

type BoardPoll = {
  board: Resource<Board>;
  /** Read with the board in each poll (spec W2). */
  workspaces: Resource<Workspace[]>;
  /** Raw `graph.json` pairs, polled once for the board so session headers and table rows share them. */
  graphEdges: Resource<{ edges: Pair[] }>;
  polling: Polling;
  /** Re-read the board through its poller, for an action's `refresh`. */
  refresh: () => Promise<void>;
  /** Move a renamed session in the local board, workspaces, graph pairs and open tabs before refresh settles. */
  renameLocal: (oldName: string, newName: string) => void;
  /** Update one session's draft locally while guarding against stale in-flight board polls (spec message-drafts D5). */
  updateDraftLocal: (name: string, text: string) => void;
};

const BoardContext = createContext<BoardPoll | null>(null);

/** Sessions with something for the user to do, as the page title's count (spec D3). */
function useAttentionTitle(board: Board | null) {
  const count = board
    ? Object.values(board.sessions).filter((session) => session.attention.length > 0).length
    : 0;
  useEffect(() => setTitleAttention(count), [count]);
}

/** The one poller of the current board, workspaces and graph pairs, shared by the shell's title and the pages. */
export function BoardProvider({ children }: { children: ReactNode }) {
  const board = useResource<Board>();
  const workspaces = useResource<Workspace[]>();
  const graphEdges = useResource<{ edges: Pair[] }>();
  const popupsOpen = usePopupsOpen();
  // Each poll keeps the objects that did not change, so views memoized on them skip the poll.
  const held = useRef({ board: board.data, workspaces: workspaces.data, edges: graphEdges.data });
  held.current = { board: board.data, workspaces: workspaces.data, edges: graphEdges.data };
  const draftEpochs = useRef<Record<string, number>>({});
  const latestDrafts = useRef<Record<string, string>>({});
  const polling = usePolling(
    (signal) =>
      Promise.all([
        board.load(async (own) => {
          const epochs = { ...draftEpochs.current };
          const next =
            (await takePrefetch<Board>('/api/board')) ??
            (await fetchBoard(AbortSignal.any([own, signal])));
          let sessions: Board['sessions'] | null = null;
          for (const [name, session] of Object.entries(next.sessions)) {
            if ((draftEpochs.current[name] ?? 0) !== (epochs[name] ?? 0)) {
              const preserved = latestDrafts.current[name];
              if (preserved !== undefined && preserved !== session.draft) {
                sessions ??= { ...next.sessions };
                sessions[name] = { ...session, draft: preserved };
              }
            }
          }
          return keepEqual(held.current.board, sessions ? { ...next, sessions } : next);
        }),
        workspaces.load(async (own) =>
          keepEqual(
            held.current.workspaces,
            (await takePrefetch<Workspace[]>('/api/workspaces')) ??
              (await fetchWorkspaces(AbortSignal.any([own, signal]))),
          ),
        ),
        graphEdges.load(async (own) =>
          keepEqual(held.current.edges, await fetchGraphEdges(AbortSignal.any([own, signal]))),
        ),
        (async () => {
          try {
            const epochs = snapshotUiStateEpochs();
            const prefetched = await takePrefetch<UiStateResponse>('/api/ui-state');
            const data = prefetched ?? (await fetchUiState(signal));
            applyRemoteUiState(data.state ?? {}, epochs, data.revs);
          } catch {
            // A failed ui-state poll leaves hydrated/state unchanged until the next tick.
          }
        })(),
      ]),
    { intervalMs: BOARD_POLL_MS, timeoutMs: 10_000, enabled: !popupsOpen },
  );
  useAttentionTitle(board.data);
  const { refresh: refreshPoll, settled } = polling;
  const refresh = useCallback(() => {
    refreshPoll();
    return settled();
  }, [refreshPoll, settled]);
  const { update: updateBoard } = board;
  const { update: updateWorkspaces } = workspaces;
  const { update: updateEdges } = graphEdges;
  const renameLocal = useCallback(
    (oldName: string, newName: string) => {
      if (oldName in latestDrafts.current) {
        draftEpochs.current[newName] = (draftEpochs.current[newName] ?? 0) + 1;
        latestDrafts.current[newName] = latestDrafts.current[oldName];
        delete latestDrafts.current[oldName];
      }
      updateBoard((previous) => {
        if (!previous || !(oldName in previous.sessions)) return previous;
        const sessions: Board['sessions'] = {};
        for (const [name, session] of Object.entries(previous.sessions)) {
          const updated = session.parent === oldName ? { ...session, parent: newName } : session;
          if (name === oldName) {
            sessions[newName] = updated;
          } else {
            sessions[name] = updated;
          }
        }
        return { ...previous, sessions };
      });
      updateWorkspaces((previous) =>
        previous
          ? previous.map((workspace) => ({
              ...workspace,
              sessions: workspace.sessions.map((name) => (name === oldName ? newName : name)),
            }))
          : previous,
      );
      updateEdges((previous) =>
        previous
          ? {
              edges: previous.edges.map(([a, b, ...rest]) => [
                a === oldName ? newName : a,
                b === oldName ? newName : b,
                ...rest,
              ]),
            }
          : previous,
      );
      renameSessionTabs(oldName, newName);
    },
    [updateBoard, updateWorkspaces, updateEdges],
  );
  const updateDraftLocal = useCallback(
    (name: string, text: string) => {
      draftEpochs.current[name] = (draftEpochs.current[name] ?? 0) + 1;
      latestDrafts.current[name] = text;
      updateBoard((previous) => {
        if (!previous || !(name in previous.sessions)) return previous;
        if (previous.sessions[name].draft === text) return previous;
        return {
          ...previous,
          sessions: {
            ...previous.sessions,
            [name]: { ...previous.sessions[name], draft: text },
          },
        };
      });
    },
    [updateBoard],
  );
  return (
    <BoardContext.Provider
      value={{ board, workspaces, graphEdges, polling, refresh, renameLocal, updateDraftLocal }}
    >
      {children}
    </BoardContext.Provider>
  );
}

/** The shared board poll; only inside `BoardProvider`. */
export function useBoard(): BoardPoll {
  const value = useContext(BoardContext);
  if (!value) throw new Error('useBoard needs a BoardProvider above it');
  return value;
}

/** Read the shared board poll when inside `BoardProvider`, or null in isolated renders. */
export function useOptionalBoard(): BoardPoll | null {
  return useContext(BoardContext);
}
