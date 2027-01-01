// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useMediaQuery } from '../ui/useMediaQuery';
import { getDoingPrefs, setDoingSideHidden } from '../entities/sessions/doingPrefs';
import {
  getSidePanelPrefs,
  parseSidePanelPrefs,
  setSidePanelOpen,
  setSidePanelTab,
  SIDE_PANEL_PREFS_KEY,
  useSidePanelPrefs,
} from '../entities/sessions/sidePanelPrefs';
import {
  parseShowTabStrip,
  setShowTabStrip,
  SHOW_TAB_STRIP_KEY,
  useShowTabStrip,
} from './tabStripPrefs';

function storageEvent(key: string | null, newValue: string | null) {
  if (key === null) localStorage.clear();
  else localStorage.setItem(key, newValue!);
  act(() => {
    window.dispatchEvent(new StorageEvent('storage', { key, newValue, storageArea: localStorage }));
  });
}
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  storageEvent(null, null);
});
it('D1 defaults malformed side panel preferences per field', () => {
  expect(SIDE_PANEL_PREFS_KEY).toBe('flotilla.side-panel');
  for (const raw of [null, '', '{bad', 'null', '[]'])
    expect(parseSidePanelPrefs(raw)).toEqual({ open: true, tab: 'doing' });
  for (const tab of ['doing', 'git', 'notes'])
    for (const open of [true, false])
      expect(parseSidePanelPrefs(JSON.stringify({ open, tab }))).toEqual({ open, tab });
  expect(parseSidePanelPrefs('{"open":"yes","tab":"git"}')).toEqual({ open: true, tab: 'git' });
  expect(parseSidePanelPrefs('{"open":false,"tab":"bad"}')).toEqual({ open: false, tab: 'doing' });
});
it('D1 persists and syncs the side panel independently of Doing', async () => {
  const { result, unmount } = renderHook(useSidePanelPrefs);
  const defaults = { open: true, tab: 'doing' };
  const git = { open: false, tab: 'git' };
  expect(result.current).toEqual(defaults);
  act(() => setSidePanelOpen(false));
  expect(result.current).toEqual({ ...defaults, open: false });
  act(() => setSidePanelTab('git'));
  expect(result.current).toEqual(git);
  expect(Object.keys(localStorage)).toEqual([SIDE_PANEL_PREFS_KEY]);
  expect(getDoingPrefs().sideHidden).toBe(false);
  act(() => setDoingSideHidden(true));
  expect(getSidePanelPrefs()).toEqual(git);
  expect(JSON.parse(localStorage.getItem('flotilla.doing')!).sideHidden).toBe(true);
  expect(JSON.parse(localStorage.getItem(SIDE_PANEL_PREFS_KEY)!)).toEqual(git);
  storageEvent('flotilla.doing', '{"sideHidden":false}');
  expect(result.current).toEqual(git);
  storageEvent(SIDE_PANEL_PREFS_KEY, '{"open":true,"tab":"notes"}');
  expect(result.current).toEqual({ open: true, tab: 'notes' });
  storageEvent(null, null);
  expect(result.current).toEqual(defaults);
  unmount();
  localStorage.setItem(SIDE_PANEL_PREFS_KEY, JSON.stringify(git));
  vi.resetModules();
  expect((await import('../entities/sessions/sidePanelPrefs')).getSidePanelPrefs()).toEqual(git);
});
it('D16 hides the tab strip only for false and 0, including cross-tab changes and reloads', async () => {
  expect(SHOW_TAB_STRIP_KEY).toBe('flotilla.show-tab-strip');
  expect([null, '', 'true', '1', '{bad', 'false', '0'].map(parseShowTabStrip)).toEqual([
    true,
    true,
    true,
    true,
    true,
    false,
    false,
  ]);
  const { result, unmount } = renderHook(useShowTabStrip);
  expect(result.current).toBe(true);
  for (const show of [false, true]) {
    act(() => setShowTabStrip(show));
    expect(result.current).toBe(show);
    expect(localStorage.getItem(SHOW_TAB_STRIP_KEY)).toBe(String(show));
  }
  expect(Object.keys(localStorage)).toEqual([SHOW_TAB_STRIP_KEY]);
  storageEvent(SHOW_TAB_STRIP_KEY, 'false');
  expect(result.current).toBe(false);
  storageEvent(null, null);
  expect(result.current).toBe(true);
  unmount();
  localStorage.setItem(SHOW_TAB_STRIP_KEY, 'false');
  vi.resetModules();
  expect((await import('./tabStripPrefs')).getShowTabStrip()).toBe(false);
});
it('D1/D16 keeps both preferences in memory when writes are denied', () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
    throw new Error('denied');
  });
  const { result } = renderHook(useShowTabStrip);
  act(() => {
    setSidePanelOpen(false);
    setSidePanelTab('notes');
    setShowTabStrip(false);
  });
  expect(getSidePanelPrefs()).toEqual({ open: false, tab: 'notes' });
  expect(result.current).toBe(false);
});
it('D2 responds to media changes and removes the listener on unmount', () => {
  const query = '(min-width: 1280px)';
  const media = Object.assign(new EventTarget(), { matches: true });
  const add = vi.spyOn(media, 'addEventListener'),
    remove = vi.spyOn(media, 'removeEventListener');
  vi.stubGlobal('matchMedia', () => media);
  const { result, unmount } = renderHook(() => useMediaQuery(query));
  expect(result.current).toBe(true);
  expect(add).toHaveBeenCalledTimes(1);
  act(() => {
    media.matches = false;
    media.dispatchEvent(Object.assign(new Event('change'), { matches: false }));
  });
  expect(result.current).toBe(false);
  unmount();
  expect(remove.mock.calls).toEqual(add.mock.calls);
});
it('D2 returns false without matchMedia', () => {
  vi.stubGlobal('matchMedia', undefined);
  expect(renderHook(() => useMediaQuery('screen')).result.current).toBe(false);
});
