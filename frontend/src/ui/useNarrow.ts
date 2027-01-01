import { useMediaQuery } from './useMediaQuery';

/** Below this width the page takes its phone layout (spec MB). */
export const NARROW = '(max-width: 599px)';

/** Whether the window is phone-narrow, below 600 px (spec MB). */
export function useNarrow(): boolean {
  return useMediaQuery(NARROW);
}
