import { useMemo, useEffect, useRef } from 'react';

// Touch releases can arrive before clicks. Hold the selection/menu through that delay.
export function usePress(delay: number) {
  const held = useRef(false);
  const timer = useRef<number>(undefined);
  const controls = useMemo(() => {
    const cancel = () => window.clearTimeout(timer.current);
    function set(value: boolean) {
      cancel();
      held.current = value;
    }
    function later(done?: () => void) {
      cancel();
      timer.current = window.setTimeout(() => {
        held.current = false;
        done?.();
      }, delay);
    }
    return { held, set, later, cancel };
  }, [delay]);
  useEffect(() => controls.cancel, [controls]);
  return controls;
}
export function watchPointers(
  release: (event: Event) => void,
  down: (event: PointerEvent) => void,
) {
  const controller = new AbortController();
  const options = { capture: true, signal: controller.signal };
  for (const event of ['pointerup', 'pointercancel', 'touchend', 'touchcancel'])
    window.addEventListener(event, release, options);
  window.addEventListener('pointerdown', down, options);
  return () => controller.abort();
}
