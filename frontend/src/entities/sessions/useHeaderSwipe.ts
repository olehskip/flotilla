import { useEffect, useRef, type MouseEvent, type PointerEvent } from 'react';

const MIN_DISTANCE = 48;
const EDGE_DISTANCE = 24;
const TAP_SLOP = 8;
const VERTICAL_RATIO = 1.5;

/** Track one touch on the title row without catching gestures from the chat. */
export function useHeaderSwipe(enabled: boolean, onSwipe: (direction: 'up' | 'down') => void) {
  const start = useRef<{ id: number; x: number; y: number } | null>(null);
  const suppressClick = useRef(false);

  useEffect(() => {
    if (!enabled) return;
    const cancelMultiTouch = (event: globalThis.PointerEvent) => {
      if (event.pointerType === 'touch' && !event.isPrimary && start.current) {
        start.current = null;
        suppressClick.current = true;
      }
    };
    window.addEventListener('pointerdown', cancelMultiTouch, true);
    return () => {
      start.current = null;
      suppressClick.current = false;
      window.removeEventListener('pointerdown', cancelMultiTouch, true);
    };
  }, [enabled]);

  if (!enabled) return undefined;
  return {
    onPointerDown(event: PointerEvent<HTMLDivElement>) {
      if (!event.isPrimary) return;
      suppressClick.current = false;
      const target = event.target as Element;
      const control = target.closest('a, button, input, select, textarea, [role="button"]');
      const title = control?.hasAttribute('data-phone-title');
      if ((control && !title) || (event.pointerType !== 'touch' && !title)) return;
      start.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
    },
    onPointerCancel(event: PointerEvent<HTMLDivElement>) {
      if (start.current?.id === event.pointerId) start.current = null;
    },
    onPointerUp(event: PointerEvent<HTMLDivElement>) {
      const touch = start.current;
      if (touch?.id !== event.pointerId) return;
      start.current = null;
      const dx = event.clientX - touch.x;
      const dy = event.clientY - touch.y;
      suppressClick.current = Math.max(Math.abs(dx), Math.abs(dy)) >= TAP_SLOP;
      if (event.pointerType !== 'touch') return;
      // The title sits near the screen edge once the board header is hidden.
      const distance = dy < 0 && touch.y < MIN_DISTANCE ? EDGE_DISTANCE : MIN_DISTANCE;
      if (Math.abs(dy) < distance || Math.abs(dy) < VERTICAL_RATIO * Math.abs(dx)) return;
      onSwipe(dy < 0 ? 'up' : 'down');
    },
    onClickCapture(event: MouseEvent<HTMLDivElement>) {
      if (event.detail === 0 || !suppressClick.current) return;
      suppressClick.current = false;
      event.preventDefault();
      event.stopPropagation();
    },
  };
}
