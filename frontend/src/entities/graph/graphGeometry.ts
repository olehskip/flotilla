import type { GraphLayoutPoint as Point } from './model';

/** Clip allowed lines and curved message arrows to the node boundaries. */
export function connection(from: Point, to: Point, radius: number, arrow: boolean) {
  if (arrow && from === to) {
    const { x, y } = from;
    const top = y - radius;
    return {
      d: `M${x - 6} ${top} C${x - 30} ${top - 40} ${x + 30} ${top - 40} ${x + 6} ${top - 1}`,
      x,
      y: top - 34,
    };
  }
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const length = Math.hypot(dx, dy) || 1;
  const ux = dx / length;
  const uy = dy / length;
  const start = radius + (arrow ? 2 : 0);
  const end = radius + (arrow ? 6 : 0);
  const x1 = from.x + ux * start;
  const y1 = from.y + uy * start;
  const x2 = to.x - ux * end;
  const y2 = to.y - uy * end;
  const bend = Math.max(18, Math.min(40, length * 0.16));
  const cx = (from.x + to.x) / 2 - uy * bend;
  const cy = (from.y + to.y) / 2 + ux * bend;
  return {
    d: `M${x1} ${y1} ${arrow ? `Q${cx} ${cy}` : 'L'} ${x2} ${y2}`,
    x: (x1 + 2 * cx + x2) / 4,
    y: (y1 + 2 * cy + y2) / 4,
  };
}

/** Stagger labels at the poles and reserve space for the everyone chip. */
export function nodeLabel(normal: Point, index: number, radius: number, star: boolean) {
  const { x, y } = normal;
  const pole = Math.abs(x) < 0.14;
  const offset = radius + 14 + (Math.abs(y) > 0.65 && index % 2 ? 20 : 0);
  return {
    label: {
      x: x * offset + (star && !pole ? Math.sign(x) * 36 : 0),
      y: y * offset,
      textAnchor: pole ? 'middle' : x > 0 ? 'start' : 'end',
    } as const,
    chip: `translate(${pole ? radius + 26 : x * (radius + 22)} ${pole ? 0 : y * offset})`,
  };
}
