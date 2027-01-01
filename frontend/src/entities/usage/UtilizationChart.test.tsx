// @vitest-environment jsdom
import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { UsagePoint } from './model';
import { UtilizationChart } from './UtilizationChart';

const to = Date.parse('2026-12-20T13:00:00Z');
const hour = 3_600_000;
const week = { title: 'Limits used over the last 7 days', from: to - 168 * hour, to };
const day = { title: 'Limits used over the last 24 hours', from: to - 24 * hour, to };

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(to);
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(350);
  vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(216);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function reading(time: number, utilization: number): UsagePoint {
  return {
    type: 'codex_seven_day',
    ts: new Date(time).toISOString(),
    utilization,
    resets_at: null,
    status: 'allowed',
    session: 'alpha',
  };
}

it('D1 renders dense Gemini reset history without a DOM node for every reset', () => {
  const points = Array.from({ length: 4354 }, (_, i) => {
    const time = week.from + i * 120_000;
    return {
      ...reading(time, i === 1 ? 0.95 : 0.4),
      type: 'agy_gemini_5h',
      resets_at: time + 5 * hour,
    };
  });
  const { container } = render(<UtilizationChart {...week} points={points} limits={[]} />);
  const chart = screen.getByLabelText(/Antigravity: Gemini \(5h\): last 40%, peak 95%/);
  const resetXs = new Set<number>();
  for (const path of chart.querySelectorAll('svg path[stroke-dasharray]')) {
    const geometry = path.getAttribute('d') ?? '';
    for (const move of geometry.matchAll(/M\s*([\d.]+)/g)) resetXs.add(Number(move[1]));
  }
  expect(resetXs.size).toBe(points.length);
  expect(container.querySelectorAll('*').length).toBeLessThan(points.length);
});

it('D3 recomputes last and peak for the selected range from the same history', () => {
  const points = [reading(to - 48 * hour, 0.95), reading(to - hour, 0.4)];
  const { rerender } = render(<UtilizationChart {...week} points={points} limits={[]} />);
  const weekly = week.title + '. Codex: Seven days: last 40%, peak 95%';
  screen.getByLabelText(weekly);
  rerender(<UtilizationChart {...day} points={points} limits={[]} />);
  screen.getByLabelText(day.title + '. Codex: Seven days: last 40%, peak 40%');
  rerender(<UtilizationChart {...week} points={points} limits={[]} />);
  screen.getByLabelText(weekly);
});

it('D6 replaces the empty chart label when history arrives', () => {
  const { rerender } = render(<UtilizationChart {...week} points={[]} limits={[]} />);
  const empty = week.title + '. No reports in this range.';
  screen.getByLabelText(empty);
  rerender(<UtilizationChart {...week} points={[reading(to - hour, 0.4)]} limits={[]} />);
  expect(screen.queryByLabelText(empty)).toBeNull();
  screen.getByLabelText(week.title + '. Codex: Seven days: last 40%, peak 40%');
});
