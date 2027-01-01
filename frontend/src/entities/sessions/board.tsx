import { usePolling, usePopupsOpen, useResource, type Polling, type Resource } from '#board-ui';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  type ReactNode,
} from 'react';
import { keepEqual, useSharedValue } from '../../api/keepEqual';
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
  updateBusy: (name: string, busy: boolean) => void;
  /** Update one session's draft locally while guarding against stale in-flight board polls (spec message-drafts D5). */
  updateDraftLocal: (name: string, text: string, version: string) => void;
};

type SessionDirectory = Record<
  string,
  Pick<Board['sessions'][string], 'parent' | 'driver' | 'isolated' | 'role'>
>;
const DirectoryContext = createContext<SessionDirectory>({});

/** Subscribe links and session pickers only to routing, driver and pair eligibility changes. */
export function useSessionDirectory() {
  return useContext(DirectoryContext);
}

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
  const sessions = board.data?.sessions;
  const entries = useSharedValue(
    useMemo<SessionDirectory>(
      () =>
        Object.fromEntries(
          Object.entries(sessions ?? {}).map(([name, { parent, driver, isolated, role }]) => [
            name,
            { parent, driver, isolated, role },
          ]),
        ),
      [sessions],
    ),
  );
  const workspaces = useResource<Workspace[]>();
  const graphEdges = useResource<{ edges: Pair[] }>();
  const popupsOpen = usePopupsOpen();
  // Each poll keeps the objects that did not change, so views memoized on them skip the poll.
  const held = useRef({ board: board.data, workspaces: workspaces.data, edges: graphEdges.data });
  held.current = { board: board.data, workspaces: workspaces.data, edges: graphEdges.data };
  const draftEpochs = useRef<Record<string, number>>({});
  const latestDrafts = useRef<Record<string, { draft: string; draft_version: string }>>({});
  const polling = usePolling(
    async (signal) => {
      const [boardOk, workspacesOk, edgesOk] = await Promise.all([
        board.load(async (own) => {
          const epochs = { ...draftEpochs.current };
          const next =
            (await takePrefetch<Board>('/api/board')) ??
            (await fetchBoard(AbortSignal.any([own, signal])));
          let sessions: Board['sessions'] | null = null;
          for (const [name, session] of Object.entries(next.sessions)) {
            if ((draftEpochs.current[name] ?? 0) !== (epochs[name] ?? 0)) {
              const preserved = latestDrafts.current[name];
              if (preserved !== undefined) {
                sessions ??= { ...next.sessions };
                sessions[name] = { ...session, ...preserved };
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
      ]);
      return boardOk && workspacesOk && edgesOk;
    },
    { intervalMs: BOARD_POLL_MS, timeoutMs: 25_000, enabled: !popupsOpen },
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
  // Apply the stream transition after any older read, without cancelling the shared poll.
  const updateBusy = useCallback(
    async (name: string, busy: boolean) => {
      if (document.hidden) return;
      await settled();
      updateBoard((previous) => {
        const row = previous?.sessions[name];
        if (
          !previous ||
          !row?.running ||
          row.status !== (busy ? 'idle' : 'busy') ||
          (!busy && row.attention.includes('waiting'))
        )
          return previous;
        return {
          ...previous,
          sessions: { ...previous.sessions, [name]: { ...row, status: busy ? 'busy' : 'idle' } },
        };
      });
    },
    [settled, updateBoard],
  );
  const updateDraftLocal = useCallback(
    (name: string, text: string, version: string) => {
      draftEpochs.current[name] = (draftEpochs.current[name] ?? 0) + 1;
      const saved = { draft: text, draft_version: version };
      latestDrafts.current[name] = saved;
      updateBoard((previous) => {
        if (!previous || !(name in previous.sessions)) return previous;
        return {
          ...previous,
          sessions: {
            ...previous.sessions,
            [name]: { ...previous.sessions[name], ...saved },
          },
        };
      });
    },
    [updateBoard],
  );
  return (
    <BoardContext.Provider
      value={{
        board,
        workspaces,
        graphEdges,
        polling,
        refresh,
        renameLocal,
        updateDraftLocal,
        updateBusy,
      }}
    >
      <DirectoryContext.Provider value={entries}>{children}</DirectoryContext.Provider>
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
