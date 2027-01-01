// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react';
import { LiveStatus, type Resource } from '#board-ui';
import { it, expect, vi } from 'vitest';
import { LiveDot } from './LiveDot';

const now = 1700000000000;
function props(fields: Partial<Resource<unknown>>) {
  vi.spyOn(Date, 'now').mockReturnValue(now);
  return {
    what: 'Chat',
    intervalMs: 3000,
    resource: {
      data: null,
      updatedAt: null,
      loading: false,
      error: null,
      interrupted: false,
      load: vi.fn(),
      update: vi.fn(),
      cancel: vi.fn(),
      reset: vi.fn(),
      ...fields,
    },
  };
}
it.each([
  [{ data: {}, updatedAt: now }, 'ok', 'Every 3 s'],
  [{ loading: true }, 'idle', 'Loading…'],
  [{}, 'idle', 'Loading…'],
] as const)('D14 renders %j as a compact %s polling dot', async (fields, tone, label) => {
  render(<LiveDot {...props(fields)} />);
  const dot = screen.getByRole('status', { name: 'Chat: ' + label });
  expect(dot.classList.contains('flotilla-live-dot--' + tone)).toBe(true);
  fireEvent.mouseEnter(dot);
  const tooltip = await screen.findByRole('tooltip');
  expect(tooltip.textContent).toContain('Chat');
  if (tone === 'ok') expect(tooltip.textContent).toContain('Last updated just now');
});
it.each([
  [now, 'Update failed', 'warning'],
  [now - 300000, 'Not updating', 'error'],
] as const)(
  'D14 falls back to full status for a failure after %i',
  async (updatedAt, label, tone) => {
    const input = props({ data: {}, updatedAt, error: 'offline' });
    const { container, rerender } = render(<LiveDot {...input} />);
    const status = container.textContent;
    expect(status).toContain(label);
    fireEvent.mouseEnter(screen.getByRole('status'));
    expect((await screen.findByRole('tooltip')).textContent).toContain('offline');
    expect(container.innerHTML).toContain(tone);
    rerender(<LiveStatus {...input} mode="polling" />);
    expect(container.textContent).toBe(status);
  },
);
