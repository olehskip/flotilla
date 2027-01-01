import { useLayoutEffect, useMemo, useRef } from 'react';
import { replaceEqualDeep } from '@tanstack/react-query';

/**
 * `next` with every part equal to the same part of `previous` replaced by that part: a poll that
 * brings nothing new gives back `previous` itself, and one that changes one session keeps the
 * objects of the others, so memoized views of them skip their render. For parsed JSON.
 */
export function keepEqual<T>(previous: T | null, next: T): T {
  return replaceEqualDeep(previous, next);
}

/** Keep equal JSON projections stable across renders, including derived arrays and filters. */
export function useSharedValue<T>(value: T) {
  const previous = useRef(value);
  const shared = useMemo(() => keepEqual(previous.current, value), [value]);
  useLayoutEffect(() => {
    previous.current = shared;
  }, [shared]);
  return shared;
}
