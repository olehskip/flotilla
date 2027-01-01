import {
  Suspense,
  createContext,
  lazy,
  useCallback,
  useContext,
  useState,
  type ReactNode,
} from 'react';
import { useBoard } from './board';
import { availableCapabilities, boardRows } from './model';

const ErrorBoundary = lazy(() =>
  import('../../ui/ErrorBoundary').then((module) => ({ default: module.ErrorBoundary })),
);

const NewSessionsDialog = lazy(() =>
  import('./NewSessionsDialog').then((module) => ({ default: module.NewSessionsDialog })),
);

const NewSessionsContext = createContext<(() => void) | null>(null);

/**
 * The New sessions dialog, outside the tabs: it shows the first session it started, and a hidden
 * tab would take the dialog and its errors along (spec T1).
 */
export function NewSessionsProvider({ children }: { children: ReactNode }) {
  const { board, workspaces, refresh } = useBoard();
  const [open, setOpen] = useState(false);
  // The dialog loads when first opened, then stays mounted for its closing animation (L3).
  const [opened, setOpened] = useState(false);
  const show = useCallback(() => {
    setOpened(true);
    setOpen(true);
  }, []);
  return (
    <NewSessionsContext.Provider value={show}>
      {/* Above the app, so a failure to load shows on screen; the dialog is a portal. */}
      <Suspense fallback={null}>
        {opened && (
          <ErrorBoundary what="New sessions" reload>
            <NewSessionsDialog
              open={open}
              onClose={() => setOpen(false)}
              sessions={board.data ? boardRows(board.data).map((row) => row.name) : []}
              workspaces={workspaces.data ?? undefined}
              driverModels={board.data?.driver_models}
              defaultEfforts={board.data?.default_efforts}
              driverCapabilities={availableCapabilities(
                board.data?.driver_capabilities,
                board.data?.sessions,
              )}
              refreshBoard={refresh}
            />
          </ErrorBoundary>
        )}
      </Suspense>
      {children}
    </NewSessionsContext.Provider>
  );
}

/** Opens the New sessions dialog; only inside `NewSessionsProvider`. */
export function useOpenNewSessions(): () => void {
  const value = useContext(NewSessionsContext);
  if (!value) throw new Error('useOpenNewSessions needs a NewSessionsProvider above it');
  return value;
}

/** Opens the New sessions dialog when inside `NewSessionsProvider`, or null in isolated renders. */
export function useOptionalOpenNewSessions(): (() => void) | null {
  return useContext(NewSessionsContext);
}
