// @vitest-environment jsdom
import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ChatSyncTime, PhoneChatStatus } from './PhoneChatStatus';

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function openStatus() {
  const refresh = vi.fn();
  const view = (time: number | null, error: string | null = null, conversation = 'one') => (
    <ChatSyncTime.Provider value={time}>
      <PhoneChatStatus key={conversation} error={error} refresh={refresh} />
    </ChatSyncTime.Provider>
  );
  const { rerender } = render(view(null));
  return {
    refresh,
    update: (...args: Parameters<typeof view>) => rerender(view(...args)),
  };
}

function advance(ms: number) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

it('keeps quiet conversations live on sync timestamps alone and detects a stalled read', () => {
  const { update, refresh } = openStatus();
  expect(screen.getByRole('status').textContent).toBe('Checking');
  update(Date.now());
  advance(8000);
  update(Date.now());
  advance(8000);
  expect(screen.getByRole('status').textContent).toBe('Live');
  expect(screen.queryByRole('button')).toBeNull();
  advance(2000);
  expect(screen.getByRole('status').textContent).toBe('Reconnecting');
  expect(screen.getByText('Synced 10 s ago')).toBeTruthy();
  expect(refresh).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Retry chat refresh' }));
  expect(refresh).toHaveBeenCalledTimes(1);
  update(Date.now());
  expect(screen.getByRole('status').textContent).toBe('Live');
});

it('distinguishes a server error from browser offline and refreshes on return', () => {
  const { update, refresh } = openStatus();
  update(null, '503');
  expect(screen.getByRole('status').textContent).toBe('Reconnecting');
  expect(screen.queryByText(/Synced/)).toBeNull();
  const online = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false);
  fireEvent(window, new Event('offline'));
  expect(screen.getByRole('status').textContent).toBe('Offline');
  online.mockReturnValue(true);
  fireEvent(window, new Event('online'));
  expect(refresh).toHaveBeenCalledTimes(1);
  update(Date.now());
  expect(screen.getByRole('status').textContent).toBe('Live');
});

it('starts a new grace period after backgrounding or changing conversations', () => {
  const { update, refresh } = openStatus();
  update(Date.now());
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  fireEvent(document, new Event('visibilitychange'));
  advance(60000);
  fireEvent(window, new Event('online'));
  expect(refresh).not.toHaveBeenCalled();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  expect(screen.getByRole('status').textContent).toBe('Checking');
  advance(10000);
  expect(screen.getByRole('status').textContent).toBe('Reconnecting');
  update(null, null, 'two');
  expect(screen.getByRole('status').textContent).toBe('Checking');
});
