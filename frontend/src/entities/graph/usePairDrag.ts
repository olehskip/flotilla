import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent } from 'react';
import { hasDirectPair, type GraphLayoutPoint as Point, type Pair } from './model';

type Drag = { from: string; target?: string; to: Point };
type Press = { start: PointerEvent<SVGGElement>; from: string; active: boolean; timer?: number };

/** Capture the initiating node's pointer, leaving blank-canvas gestures to the viewport. */
export function usePairDrag(
  targets: Map<string, Point>,
  radius: number,
  pairs: Pair[] | undefined,
  drop: ((from: string, to: string) => void) | undefined,
  cancel: ((reason: string) => void) | undefined,
  clearFocus: () => void,
) {
  const press = useRef<Press | null>(null);
  const [drag, setDrag] = useState<Drag | null>(null);
  const suppress = useRef(false);
  const preview = useRef<SVGLineElement>(null);
  useEffect(() => () => window.clearTimeout(press.current?.timer), []);
  useLayoutEffect(() => {
    if (press.current && !targets.has(press.current.from)) reset();
  }, [targets]);

  useEffect(() => {
    if (!drag || press.current?.start.pointerType !== 'touch') return;
    const prevent = (e: TouchEvent) => e.preventDefault();
    window.addEventListener('touchmove', prevent, { passive: false });
    return () => window.removeEventListener('touchmove', prevent);
  }, [drag]);

  function reset() {
    window.clearTimeout(press.current?.timer);
    press.current = null;
    setDrag(null);
  }
  function locate(event: PointerEvent<SVGGElement>, svg: SVGSVGElement) {
    const to = new DOMPoint(event.clientX, event.clientY).matrixTransform(
      svg.getScreenCTM()!.inverse(),
    );
    let best = radius + 12;
    let target: string | undefined;
    for (const [id, p] of targets) {
      const distance = Math.hypot(to.x - p.x, to.y - p.y);
      if (distance <= best) {
        best = distance;
        target = id;
      }
    }
    return { to, target };
  }
  function start(from: string, event: PointerEvent<SVGGElement>) {
    if (
      !drop ||
      !event.isPrimary ||
      event.button ||
      event.ctrlKey ||
      event.metaKey ||
      event.altKey ||
      event.shiftKey
    )
      return;
    const svg = event.currentTarget.ownerSVGElement!;
    event.currentTarget.setPointerCapture(event.pointerId);
    const current: Press = { start: event, from, active: false };
    press.current = current;
    if (event.pointerType === 'touch') {
      current.timer = window.setTimeout(() => {
        current.active = true;
        clearFocus();
        setDrag({ from, to: locate(event, svg).to });
      }, 350);
    }
  }
  function move(event: PointerEvent<SVGGElement>) {
    const p = press.current;
    if (!p || p.start.pointerId !== event.pointerId) return;
    if (!p.active) {
      const dist = Math.hypot(event.clientX - p.start.clientX, event.clientY - p.start.clientY);
      if (event.pointerType === 'touch') {
        if (dist >= 8) reset();
        return;
      }
      if (dist < 6) return;
      p.active = true;
    }
    const { to, target } = locate(event, event.currentTarget.ownerSVGElement!);
    const next = target === p.from ? undefined : target;
    if (drag && drag.target === next && preview.current) {
      // Moving within the same target only changes the free end of the preview.
      if (!next) {
        preview.current.x2.baseVal.value = to.x;
        preview.current.y2.baseVal.value = to.y;
      }
      return;
    }
    setDrag({ from: p.from, to, target: next });
  }
  function finish(event: PointerEvent<SVGGElement>) {
    const p = press.current;
    if (!p || event.pointerId !== p.start.pointerId) return;
    reset();
    if (!p.active || event.type !== 'pointerup') return;
    suppress.current = true;
    window.setTimeout(() => {
      suppress.current = false;
    }, 0);
    const { from } = p;
    const { target } = locate(event, event.currentTarget.ownerSVGElement!);
    if (!target) cancel?.('Dropped outside a session — cancelled.');
    else if (target === from) cancel?.('Dropped on the same session — cancelled.');
    else if (hasDirectPair(pairs ?? [], from, target))
      cancel?.(`${from} ↔ ${target} is already allowed.`);
    else drop?.(from, target);
  }
  return {
    drag,
    preview,
    suppress,
    start,
    reset,
    onPointerMove: move,
    onPointerUp: finish,
    onLostPointerCapture: finish,
  };
}
