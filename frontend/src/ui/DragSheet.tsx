import { Drawer } from 'antd';
import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from 'react';

const HALF = 378; // antd's default bottom drawer height
const TAP = 8;
const STEP = 64;

type Drag = { startY: number; startHeight: number; height: number; anchor: number | null };
type SheetProps = { title: ReactNode; open: boolean; onClose: () => void; children: ReactNode };
type HandleEvent = PointerEvent<HTMLButtonElement>;

/** Keep the grabber inside the visual viewport, even while the keyboard is closing. */
function clampHeight(height: number, layout: number, handle: number) {
  const view = window.visualViewport;
  const max = Math.max(handle, layout - (view?.offsetTop ?? 0));
  const bottom = view ? view.offsetTop + view.height : layout;
  return Math.min(max, Math.max(height, handle, layout - bottom + handle));
}
/** Snap to the closest stop, moving at least one step after a long drag. */
function snap({ height, startHeight }: Drag, full: boolean, maximum: number) {
  const from = full ? 2 : 1;
  const moved = height - startHeight;
  const distances = [0, HALF, maximum].map((stop) => Math.abs(stop - height));
  const nearest = distances.indexOf(Math.min(...distances));
  return nearest === from && Math.abs(moved) > STEP ? from + Math.sign(moved) : nearest;
}

export function DragSheet({ title, open, onClose, children }: SheetProps) {
  const [full, setFull] = useState(false);
  const [height, setHeight] = useState<number | null>(null);
  const [dragging, setDragging] = useState(false);
  const [panned, setPanned] = useState(0);
  const drag = useRef<Drag | null>(null);
  const sheet = useRef<HTMLDivElement>(null);
  const dragged = useRef(false);

  useEffect(() => {
    const view = window.visualViewport;
    if (!open || !view) return;
    const update = () => {
      setPanned(Math.max(0, Math.round(view.offsetTop)));
      // Rebase at the next pointer position after a viewport change.
      if (drag.current) drag.current.anchor = null;
    };
    update();
    const controller = new AbortController();
    const options = { signal: controller.signal };
    for (const event of ['resize', 'scroll']) view.addEventListener(event, update, options);
    return () => controller.abort();
  }, [open]);

  const layoutHeight = () => sheet.current!.closest('.ant-drawer')!.clientHeight;
  const start = ({ button, currentTarget, pointerId, clientY }: HandleEvent) => {
    if (button !== 0) return;
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    currentTarget.setPointerCapture(pointerId);
    const height = sheet.current!.getBoundingClientRect().height;
    drag.current = { startY: clientY, startHeight: height, height, anchor: height + clientY };
    dragged.current = false;
    setHeight(height);
    setDragging(true);
  };
  const move = ({ clientY, currentTarget }: HandleEvent) => {
    const at = drag.current;
    if (!at) return;
    at.anchor ??= at.height + clientY;
    at.height = clampHeight(at.anchor - clientY, layoutHeight(), currentTarget.offsetHeight);
    if (Math.abs(clientY - at.startY) >= TAP) dragged.current = true;
    setHeight(at.height);
  };
  const end = () => {
    const at = drag.current;
    if (!at) return;
    drag.current = null;
    setDragging(false);
    if (dragged.current) {
      const stop = snap(at, full, layoutHeight() - panned);
      if (!stop) return onClose();
      setFull(stop >= 2);
    }
    setHeight(null);
  };
  const events = {
    onPointerDown: start,
    onPointerMove: move,
    onPointerUp: end,
    onPointerCancel: end,
  };
  function toggle() {
    if (dragged.current) dragged.current = false;
    else setFull(!full);
  }
  const label = full ? 'Half height' : 'Full screen';
  const handle = {
    type: 'button' as const,
    className: 'flotilla-sheet-handle',
    'aria-label': label,
  };
  return (
    <Drawer
      title={title}
      placement="bottom"
      size={height ?? (full ? `calc(100% - ${panned}px)` : HALF)}
      open={open}
      onClose={onClose}
      afterOpenChange={(opened) => {
        if (opened) return;
        setFull(false);
        setHeight(null);
      }}
      styles={{ wrapper: dragging ? { transition: 'none' } : undefined }}
      drawerRender={(panel) => (
        <div ref={sheet} className="flotilla-sheet">
          <button {...handle} {...events} onClick={toggle} />
          {panel}
        </div>
      )}
      destroyOnHidden
    >
      {children}
    </Drawer>
  );
}
