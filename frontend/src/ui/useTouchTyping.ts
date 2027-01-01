import { useMediaQuery } from './useMediaQuery';

/** A touch screen is the main pointer: a phone or tablet, whose on-screen Enter should start a new line. */
const COARSE = '(pointer: coarse)';

/** Whether typing happens on a touch keyboard; there Enter starts a new line and only Send sends. */
export function useTouchTyping(): boolean {
  return useMediaQuery(COARSE);
}
