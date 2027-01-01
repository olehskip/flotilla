// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import {
  RELOAD_KEY,
  RELOAD_WINDOW_MS,
  isMissingChunk,
  reloadOnce,
  shouldReload,
} from './chunkReload';

const now = 1_000_000;

afterEach(() => {
  sessionStorage.clear();
});

it('D7 checks the reload timestamp key and one-minute window', () => {
  expect(RELOAD_KEY).toBe('flotilla.chunk-reload-at');
  expect(RELOAD_WINDOW_MS).toBe(60_000);
});

it.each([
  [null, 1000, true],
  [1000, 30_000, false],
  [1000, 61_000, true],
  [1000, 60_999, false],
  [5000, 1000, true],
  [1000, 1000, false],
  [NaN, 1000, true],
  [Infinity, 1000, true],
  [-Infinity, 1000, true],
] as const)('D7 shouldReload(%s, %s) returns %s', (last, current, expected) => {
  expect(shouldReload(last, current)).toBe(expected);
});

it.each([
  [
    'Failed to fetch dynamically imported module: http://localhost:8005/assets/AgentsTab-Dq9guHsI.js',
    true,
  ],
  ['Importing a module script failed.', true],
  ['error loading dynamically imported module', true],
  ['Network error', false],
  [null, false],
  ['Cannot read properties of undefined', false],
] as const)('D7 classifies missing chunk %s as %s', (message, expected) => {
  expect(isMissingChunk(message === null ? null : new Error(message))).toBe(expected);
});

it('D7 reloads once and stores the timestamp', () => {
  const reload = vi.fn();
  expect(reloadOnce({ sessionStorage, location: { reload } }, now)).toBe(true);
  expect(reload).toHaveBeenCalledTimes(1);
  expect(sessionStorage.getItem(RELOAD_KEY)).toBe(String(now));
});

it.each(['throws', 'writethrows', 'readthrows', 'getter', 'skewed'])(
  'D7 suppresses reload on storage failure (%s)',
  (mode) => {
    const reload = vi.fn();
    const win = {
      location: { reload },
      get sessionStorage() {
        if (mode === 'getter') throw new Error('SecurityError: no storage');
        return sessionStorage;
      },
    };
    if (mode === 'throws' || mode === 'readthrows')
      vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
        throw new Error('SecurityError: storage is disabled');
      });
    if (mode === 'throws' || mode === 'writethrows')
      vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
        throw new Error('QuotaExceededError: storage is full');
      });
    if (mode === 'throws')
      vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => {
        throw new Error('SecurityError: storage is disabled');
      });
    if (mode === 'skewed') {
      const write = sessionStorage.setItem.bind(sessionStorage);
      vi.spyOn(Storage.prototype, 'setItem').mockImplementation((key, value) =>
        write(key, String(Number(value) + 1)),
      );
    }
    expect(reloadOnce(win, now)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  },
);

it('D7 suppresses a second call after 30 seconds', () => {
  const reload = vi.fn();
  const win = { sessionStorage, location: { reload } };
  expect(reloadOnce(win, now)).toBe(true);
  expect(reloadOnce(win, now + 30_000)).toBe(false);
  expect(reload).toHaveBeenCalledTimes(1);
});
