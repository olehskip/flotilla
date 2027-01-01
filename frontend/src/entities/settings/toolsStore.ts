import { useSyncExternalStore } from 'react';
import { fetchTools, type ToolsResponse } from './model';

export type DoctorToolsState = {
  data: ToolsResponse | null;
  loading: boolean;
  error: string | null;
  updatedAt: number | null;
};

const INITIAL_STATE: DoctorToolsState = {
  data: null,
  loading: false,
  error: null,
  updatedAt: null,
};

type InFlightRefresh = {
  controller: AbortController;
  promise: Promise<ToolsResponse | null>;
};

let state: DoctorToolsState = INITIAL_STATE;
let requestSeq = 0;
let inFlight: InFlightRefresh | null = null;
const listeners = new Set<() => void>();

function setState(next: DoctorToolsState): void {
  state = next;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function isAbortError(error: unknown): boolean {
  return (
    typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError'
  );
}

function awaitWithCallerSignal(
  promise: Promise<ToolsResponse | null>,
  signal?: AbortSignal,
): Promise<ToolsResponse | null> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.resolve(null);
  return new Promise<ToolsResponse | null>((resolve) => {
    const onAbort = () => resolve(null);
    signal.addEventListener('abort', onAbort, { once: true });
    void promise.then((value) => {
      signal.removeEventListener('abort', onAbort);
      resolve(signal.aborted ? null : value);
    });
  });
}

/** Read the latest shared `/api/tools` snapshot synchronously. */
export function getDoctorToolsSnapshot(): DoctorToolsState {
  return state;
}

/** Subscribe a React component to the shared `/api/tools` store without requiring a provider. */
export function useDoctorTools(): DoctorToolsState {
  return useSyncExternalStore(subscribe, getDoctorToolsSnapshot, getDoctorToolsSnapshot);
}

/** Fetch `/api/tools` (or `?refresh=1` when `force` is true) and update all subscribers. */
export function refreshDoctorTools(
  force = false,
  signal?: AbortSignal,
): Promise<ToolsResponse | null> {
  if (signal?.aborted) return Promise.resolve(null);
  if (!force && inFlight) return awaitWithCallerSignal(inFlight.promise, signal);
  inFlight?.controller.abort();
  inFlight = null;
  const seq = ++requestSeq;
  const controller = new AbortController();
  setState({ ...state, loading: true, error: null });
  const promise = (async (): Promise<ToolsResponse | null> => {
    try {
      const raw = await fetchTools(controller.signal, force);
      const normalized: ToolsResponse = {
        tools: Array.isArray(raw.tools) ? raw.tools : [],
        startup_warnings: Array.isArray(raw.startup_warnings) ? raw.startup_warnings : [],
      };
      if (seq === requestSeq) {
        inFlight = null;
        setState({
          data: normalized,
          loading: false,
          error: null,
          updatedAt: Date.now(),
        });
      }
      return normalized;
    } catch (error) {
      if (seq === requestSeq) {
        inFlight = null;
        if (controller.signal.aborted || isAbortError(error)) {
          setState({ ...state, loading: false });
          return null;
        }
        const message = error instanceof Error ? error.message : String(error);
        setState({ ...state, loading: false, error: message });
      }
      return null;
    }
  })();
  inFlight = { controller, promise };
  return awaitWithCallerSignal(promise, signal);
}

/** Clear cached `/api/tools` state (used by tests and clean resets). */
export function resetDoctorToolsStore(): void {
  requestSeq++;
  inFlight?.controller.abort();
  inFlight = null;
  setState(INITIAL_STATE);
}
