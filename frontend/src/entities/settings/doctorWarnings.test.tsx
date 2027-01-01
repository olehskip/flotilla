// @vitest-environment jsdom
import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import {
  dismissWarnings,
  doctorBannerSummary,
  DOCTOR_DISMISS_STORAGE_KEY,
  isWarningsDismissed,
  warningsFingerprint,
} from './doctorWarnings';
import { DoctorWarningBanner } from './DoctorWarningBanner';
import { getDoctorToolsSnapshot, refreshDoctorTools, resetDoctorToolsStore } from './toolsStore';

const warn = {
  id: 'missing_rtk',
  severity: 'warning',
  title: 'RTK missing',
  detail: 'd1',
  fix_hint: 'f1',
  tool: 'rtk',
} as const;
const error = {
  ...warn,
  id: 'missing_git',
  severity: 'error',
  title: 'Git missing',
  tool: 'git',
} as const;
const password = { ...warn, id: 'missing_passwd', title: 'No passwd', tool: null };
const fp = 'error:missing_git,warning:missing_rtk';
afterEach(() => {
  sessionStorage.clear();
  resetDoctorToolsStore();
  vi.unstubAllGlobals();
});
it('D5 uses distinct sorted severity and id pairs to dismiss only unchanged warnings', () => {
  expect(DOCTOR_DISMISS_STORAGE_KEY).toBe('flotilla.doctor-warnings-dismissed');
  sessionStorage.setItem(DOCTOR_DISMISS_STORAGE_KEY, '');
  expect(warningsFingerprint([])).toBe('');
  expect(isWarningsDismissed([])).toBe(false);
  expect(isWarningsDismissed([warn, error])).toBe(false);
  expect(dismissWarnings([warn, error])).toBe(fp);
  expect(sessionStorage.getItem(DOCTOR_DISMISS_STORAGE_KEY)).toBe(fp);
  expect(warningsFingerprint([error, warn, error])).toBe(fp);
  expect(isWarningsDismissed([error, warn])).toBe(true);
  expect(isWarningsDismissed([error, warn, password])).toBe(false);
  expect(isWarningsDismissed([{ ...warn, severity: 'error' }, error])).toBe(false);
  expect(dismissWarnings([])).toBe('');
  expect(sessionStorage.getItem(DOCTOR_DISMISS_STORAGE_KEY)).toBeNull();
});
it('D5 is invariant to permutation and duplication but detects additions, removals and severity changes', () => {
  const ids = [
    'missing_git',
    'no_driver_cli',
    'missing_codebase_memory',
    'missing_rtk',
    'harness_unreadable',
    'missing_passwd',
  ];
  for (let mask = 0; mask < 64; mask++) {
    const items = ids
      .filter((_, i) => mask & (1 << i))
      .map((id) => ({ id, severity: 'warning' as const }));
    const value = dismissWarnings(items);
    const shuffled = [...items, ...items.slice(0, 2)].reverse();
    expect(warningsFingerprint(shuffled)).toBe(value);
    expect(isWarningsDismissed(shuffled)).toBe(items.length > 0);
    const added = [...items, { ...warn, id: 'new' }];
    expect(warningsFingerprint(added)).not.toBe(value);
    expect(isWarningsDismissed(added)).toBe(false);
    if (items.length) {
      expect(warningsFingerprint(items.slice(1))).not.toBe(value);
      expect(warningsFingerprint([{ ...items[0], severity: 'error' }, ...items.slice(1)])).not.toBe(
        value,
      );
    }
  }
});
it('D5 tolerates missing or blocked storage', () => {
  const denied = () => {
    throw new Error('denied');
  };
  const storage = { getItem: denied, setItem: denied, removeItem: denied };
  for (const source of [null, undefined, storage])
    expect(isWarningsDismissed([warn], source)).toBe(false);
  expect(dismissWarnings([warn], storage)).toBe('warning:missing_rtk');
});
it('D5 leads with the first error and counts other warnings', () => {
  expect(doctorBannerSummary([])).toBeNull();
  for (const item of [warn, error])
    expect(doctorBannerSummary([item])).toEqual({
      severity: item.severity,
      count: 1,
      headline: item.title,
      moreCount: 0,
    });
  expect(doctorBannerSummary([warn, error, password])).toEqual({
    severity: 'error',
    count: 3,
    headline: 'Git missing (+2 more)',
    moreCount: 2,
  });
  expect(doctorBannerSummary([warn, password])).toEqual({
    severity: 'warning',
    count: 2,
    headline: 'RTK missing (+1 more)',
    moreCount: 1,
  });
});
it('D6 stores refreshed tools and resets to the empty snapshot', async () => {
  const empty = { data: null, loading: false, error: null, updatedAt: null };
  const data = { tools: [], startup_warnings: [warn] };
  const fetch = vi.fn(async () => Response.json(data));
  vi.stubGlobal('fetch', fetch);
  expect(getDoctorToolsSnapshot()).toEqual(empty);
  for (const refresh of [false, true]) {
    expect(await refreshDoctorTools(refresh)).toEqual(data);
    expect(fetch).toHaveBeenLastCalledWith(
      refresh ? '/api/tools?refresh=1' : '/api/tools',
      expect.anything(),
    );
    expect(getDoctorToolsSnapshot()).toEqual({ ...empty, data, updatedAt: expect.any(Number) });
  }
  expect(fetch).toHaveBeenCalledTimes(2);
  resetDoctorToolsStore();
  expect(getDoctorToolsSnapshot()).toEqual(empty);
});
it('D6 links to tools, rechecks, and redisplays only changed warnings after dismissal', async () => {
  const onRecheck = vi.fn();
  const fetch = vi.fn(async () => Response.json({ tools: [], startup_warnings: [] }));
  vi.stubGlobal('fetch', fetch);
  const { container, rerender } = render(<DoctorWarningBanner warnings={[]} />);
  expect(container.childElementCount).toBe(0);
  rerender(<DoctorWarningBanner warnings={[warn]} onRecheck={onRecheck} />);
  expect(screen.getByRole('status').textContent).toContain(warn.title);
  expect(screen.getByRole('link', { name: 'Inspect in Tools & Doctor' }).getAttribute('href')).toBe(
    '/settings#tools',
  );
  fireEvent.click(screen.getByRole('button', { name: 'Re-check' }));
  expect(onRecheck).toHaveBeenCalledOnce();
  rerender(<DoctorWarningBanner warnings={[warn, error]} />);
  expect(screen.getByRole('alert').textContent).toContain('Git missing (+1 more)');
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Re-check' }));
  });
  expect(fetch).toHaveBeenCalledWith('/api/tools?refresh=1', expect.anything());
  fireEvent.click(screen.getByRole('button', { name: 'Dismiss doctor warnings' }));
  expect(sessionStorage.getItem(DOCTOR_DISMISS_STORAGE_KEY)).toBe(fp);
  rerender(<DoctorWarningBanner warnings={[error, warn]} />);
  expect(container.childElementCount).toBe(0);
  rerender(<DoctorWarningBanner warnings={[error, warn, password]} />);
  expect(screen.getByRole('alert').textContent).toContain('Git missing (+2 more)');
});
