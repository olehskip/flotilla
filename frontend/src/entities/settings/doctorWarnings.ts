import type { StartupWarning, StartupWarningSeverity } from './model';

export const DOCTOR_DISMISS_STORAGE_KEY = 'flotilla.doctor-warnings-dismissed';

function defaultStorage(): Storage | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.sessionStorage ?? null;
  } catch {
    return null;
  }
}

/** Build a stable, order- and duplicate-invariant fingerprint for a warning set. */
export function warningsFingerprint(
  warnings: readonly Pick<StartupWarning, 'id' | 'severity'>[],
): string {
  const keys = warnings.map(({ severity, id }) => `${severity}:${id}`);
  return [...new Set(keys)].sort().join(',');
}

/** Return true when this exact warning fingerprint has been dismissed in session storage. */
export function isWarningsDismissed(
  warnings: readonly Pick<StartupWarning, 'id' | 'severity'>[],
  storage: Pick<Storage, 'getItem'> | null = defaultStorage(),
): boolean {
  const fingerprint = warningsFingerprint(warnings);
  if (fingerprint === '') return false;
  try {
    return storage?.getItem(DOCTOR_DISMISS_STORAGE_KEY) === fingerprint;
  } catch {
    return false;
  }
}

/** Persist dismissal for the current warning fingerprint and return that fingerprint. */
export function dismissWarnings(
  warnings: readonly Pick<StartupWarning, 'id' | 'severity'>[],
  storage: Pick<Storage, 'setItem' | 'removeItem'> | null = defaultStorage(),
): string {
  const fingerprint = warningsFingerprint(warnings);
  try {
    if (fingerprint) storage?.setItem(DOCTOR_DISMISS_STORAGE_KEY, fingerprint);
    else storage?.removeItem(DOCTOR_DISMISS_STORAGE_KEY);
  } catch {
    // Blocked storage: caller keeps in-memory dismissal for this page load.
  }
  return fingerprint;
}

/** Summarize active startup warnings for the compact board banner. */
export function doctorBannerSummary(
  warnings: readonly StartupWarning[],
): { severity: StartupWarningSeverity; count: number; headline: string; moreCount: number } | null {
  if (warnings.length === 0) return null;
  const top = warnings.find((warning) => warning.severity === 'error') ?? warnings[0];
  const moreCount = warnings.length - 1;
  return {
    severity: top.severity,
    count: warnings.length,
    headline: moreCount ? `${top.title} (+${moreCount} more)` : top.title,
    moreCount,
  };
}
