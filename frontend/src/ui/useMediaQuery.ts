import { useCallback, useMemo, useSyncExternalStore } from 'react';

/** Update when the viewport starts or stops matching a media query; SSR-safe. */
export function useMediaQuery(query: string): boolean {
  const media = useMemo(
    () =>
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia(query)
        : null,
    [query],
  );
  const subscribe = useCallback(
    (listener: () => void) => {
      if (!media) return () => {};
      media.addEventListener('change', listener);
      return () => media.removeEventListener('change', listener);
    },
    [media],
  );
  return useSyncExternalStore(
    subscribe,
    () => media?.matches ?? false,
    () => false,
  );
}
