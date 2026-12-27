import {
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  pointerWithin,
  TouchSensor,
  useSensor,
  useSensors,
  type CollisionDetection,
  type DragEndEvent,
} from '@dnd-kit/core';
import { arrayMove, sortableKeyboardCoordinates } from '@dnd-kit/sortable';
import { useEffect, useRef, useState } from 'react';

export function useOverviewReorder(
  enabled: boolean,
  save: (order: string[]) => Promise<unknown>,
  ids: string[],
) {
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 300, tolerance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const listRef = useRef<HTMLDivElement>(null);
  const started = useRef<string[] | null>(null);
  const [previewOrder, setPreviewOrder] = useState<string[] | null>(null);

  useEffect(() => {
    const cancel = () => {
      started.current = null;
    };
    const checkTouches = (event: TouchEvent) => {
      if (event.touches.length > 1) cancel();
    };
    window.addEventListener('blur', cancel);
    window.addEventListener('touchstart', checkTouches, { passive: true });
    return () => {
      window.removeEventListener('blur', cancel);
      window.removeEventListener('touchstart', checkTouches);
    };
  }, []);

  const collisionDetection: CollisionDetection = (args) => {
    const point = args.pointerCoordinates;
    if (!point) return closestCenter(args);
    const bounds = listRef.current?.getBoundingClientRect();
    if (
      !bounds ||
      point.x < bounds.left ||
      point.x > bounds.right ||
      point.y < bounds.top ||
      point.y > bounds.bottom
    )
      return [];
    const hits = pointerWithin(args);
    return hits.length ? hits : closestCenter(args);
  };

  function moveCard(id: string, offset: number) {
    const from = ids.indexOf(id);
    const target = from + offset;
    if (
      !enabled ||
      previewOrder ||
      started.current ||
      !offset ||
      from < 0 ||
      target < 0 ||
      target >= ids.length
    )
      return;
    const order = arrayMove(ids, from, target);
    setPreviewOrder(order);
    void save(order).finally(() => setPreviewOrder(null));
  }

  function onDragEnd({ active, over }: DragEndEvent) {
    const initial = started.current;
    started.current = null;
    if (!over || initial?.length !== ids.length || !initial.every((id, i) => id === ids[i])) return;
    moveCard(String(active.id), ids.indexOf(String(over.id)) - ids.indexOf(String(active.id)));
  }

  return {
    listRef,
    previewOrder,
    moveCard,
    context: {
      sensors,
      collisionDetection,
      onDragStart: () => {
        started.current = ids;
      },
      onDragCancel: () => {
        started.current = null;
      },
      onDragEnd,
    },
  };
}
