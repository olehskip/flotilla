declare global {
  interface Window {
    /** Reads started by `index.html` before the page's code loaded. */
    flotillaPrefetch?: Record<string, Promise<unknown> | undefined>;
  }
}

/**
 * The answer `index.html` already started for this path, once (spec L5); null when there is
 * none or it was taken, or when it failed, so the caller reads the API itself.
 */
export async function takePrefetch<T>(path: string): Promise<T | null> {
  const started = window.flotillaPrefetch?.[path];
  if (!started) return null;
  delete window.flotillaPrefetch![path];
  return (await started) as T | null;
}
