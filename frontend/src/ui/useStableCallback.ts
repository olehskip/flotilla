import { useCallback, useLayoutEffect, useRef } from 'react';

/**
 * `fn` as one function for the component's whole life that always calls the latest `fn`, so a
 * memoized child given it skips the parent's renders.
 */
export function useStableCallback<A extends unknown[], R>(
  fn: (...args: A) => R,
): (...args: A) => R {
  const latest = useRef(fn);
  useLayoutEffect(() => {
    latest.current = fn;
  });
  return useCallback((...args: A) => latest.current(...args), []);
}
