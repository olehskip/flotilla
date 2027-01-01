import type { Board, TrackedRun } from '../sessions/model';
import { alertColor, alertNeedsMe, alertNeedsMeCategory } from './alertRegistry';
import type { TelegramRequest, UserAlert } from './model';

export const NEEDS_ME_FILTERS = ['all', 'questions', 'agent_alerts', 'runs', 'alerts'] as const;
export type NeedsMeFilter = (typeof NEEDS_ME_FILTERS)[number];
export type NeedsMeSectionId = Exclude<NeedsMeFilter, 'all'>;

export const NEEDS_ME_FILTER_LABELS: Record<NeedsMeFilter, string> = {
  all: 'All',
  questions: 'Questions & Approvals',
  agent_alerts: 'Agent alerts',
  runs: 'Tracked runs',
  alerts: 'Alerts',
};

const SECTION_ORDER: readonly NeedsMeSectionId[] = ['questions', 'agent_alerts', 'runs', 'alerts'];

const RUN_STATE_PRIORITY: Record<TrackedRun['state'], number> = {
  stalled: 0,
  running: 1,
  paused: 2,
  failed: 3,
  ended: 4,
};

function runPriority(state: TrackedRun['state']): number {
  return Object.hasOwn(RUN_STATE_PRIORITY, state) ? RUN_STATE_PRIORITY[state] : 5;
}

function activeAlert(alert: UserAlert, sessions: Board['sessions']) {
  return alertNeedsMe(alert, alert.session ? sessions[alert.session] : null);
}

function parseTs(ts: string | null | undefined): number {
  if (!ts) return 0;
  const ms = Date.parse(ts);
  return Number.isFinite(ms) ? ms : 0;
}

function compareAlerts(a: UserAlert, b: UserAlert, sessions: Board['sessions']): number {
  return (
    Number(activeAlert(b, sessions)) - Number(activeAlert(a, sessions)) ||
    parseTs(b.ts) - parseTs(a.ts) ||
    a.id.localeCompare(b.id)
  );
}

function compareTelegram(a: TelegramRequest, b: TelegramRequest): number {
  return parseTs(b.ts) - parseTs(a.ts) || a.request_id.localeCompare(b.request_id);
}

function compareRuns(a: TrackedRun, b: TrackedRun): number {
  return (
    runPriority(a.state) - runPriority(b.state) ||
    parseTs(b.started_ts) - parseTs(a.started_ts) ||
    a.id.localeCompare(b.id)
  );
}

/** Parse a URL filter value, falling back to `'all'` for empty or unknown strings. */
export function parseNeedsMeFilter(raw: string | null | undefined): NeedsMeFilter {
  if (raw && (NEEDS_ME_FILTERS as readonly string[]).includes(raw)) {
    return raw as NeedsMeFilter;
  }
  return 'all';
}

export type BadgeMode = 'all' | 'urgent' | 'none';

/** Count active requests and the alerts included in the navigation badge. */
export function countNeedsMe(
  alerts: readonly UserAlert[],
  pendingTelegram: readonly TelegramRequest[],
  sessions: Board['sessions'] = {},
  mode: BadgeMode = 'all',
): number {
  const counted = alerts.filter((alert) => {
    if (!activeAlert(alert, sessions)) return false;
    if (mode === 'all' || alertNeedsMeCategory(alert) === 'questions') return true;
    return mode === 'urgent' && alertColor(alert) === 'error';
  });
  return counted.length + pendingTelegram.length;
}

/** Count actionable question cards, including those already marked read. */
export function countPendingQuestions(
  alerts: readonly UserAlert[],
  sessions: Board['sessions'] = {},
) {
  return alerts.filter(
    (a) => a.kind === 'question' && a.data.kind !== 'permission' && activeAlert(a, sessions),
  ).length;
}

export type NeedsMeSelection = {
  questions: UserAlert[];
  pendingTelegram: TelegramRequest[];
  agentAlerts: UserAlert[];
  runs: TrackedRun[];
  failures: Map<string, UserAlert[]>;
  alerts: UserAlert[];
  counts: Record<NeedsMeFilter, number>;
  handledCounts: Record<NeedsMeFilter, number>;
  visibleSections: NeedsMeSectionId[];
};

/** Bucket, filter, sort, and count items for the Needs me view. */
export function selectNeedsMe(
  alerts: readonly UserAlert[],
  pendingTelegram: readonly TelegramRequest[],
  runs: readonly TrackedRun[],
  opts: { filter: NeedsMeFilter; showHandled: boolean },
  sessions: Board['sessions'] = {},
): NeedsMeSelection {
  const { filter, showHandled } = opts;
  const questions: UserAlert[] = [];
  const agentAlerts: UserAlert[] = [];
  const otherAlerts: UserAlert[] = [];
  const handledCounts: Record<NeedsMeFilter, number> = {
    all: 0,
    questions: 0,
    agent_alerts: 0,
    runs: 0,
    alerts: 0,
  };

  const failedRuns = new Map(
    runs.filter((run) => run.state === 'failed').map((run) => [run.id, run]),
  );
  const failures = new Map<string, UserAlert[]>();
  for (const alert of alerts) {
    const run =
      alert.kind === 'run' && alert.data.state === 'failed' && alert.data.run_id
        ? failedRuns.get(alert.data.run_id)
        : undefined;
    if (run && parseTs(alert.ts) >= parseTs(run.started_ts)) {
      if (alertNeedsMe(alert)) failures.set(run.id, [...(failures.get(run.id) ?? []), alert]);
      continue;
    }
    const category = alertNeedsMeCategory(alert);
    const active = activeAlert(alert, sessions);
    if (!active) {
      handledCounts[category] += 1;
      if (!showHandled) continue;
    }
    if (category === 'questions') questions.push(alert);
    else if (category === 'agent_alerts') agentAlerts.push(alert);
    else otherAlerts.push(alert);
  }

  const selectedRuns: TrackedRun[] = [];
  for (const run of runs) {
    if (run.state !== 'stalled' && !failures.has(run.id)) {
      handledCounts.runs += 1;
      if (!showHandled) continue;
    }
    selectedRuns.push(run);
  }

  handledCounts.all =
    handledCounts.questions +
    handledCounts.agent_alerts +
    handledCounts.runs +
    handledCounts.alerts;

  for (const group of [questions, agentAlerts, otherAlerts]) {
    group.sort((a, b) => compareAlerts(a, b, sessions));
  }
  const sortedTelegram = [...pendingTelegram].sort(compareTelegram);
  selectedRuns.sort(compareRuns);

  const counts: Record<NeedsMeFilter, number> = {
    all: 0,
    questions: questions.length + sortedTelegram.length,
    agent_alerts: agentAlerts.length,
    runs: selectedRuns.length,
    alerts: otherAlerts.length,
  };
  counts.all = counts.questions + counts.agent_alerts + counts.runs + counts.alerts;

  const visibleSections: NeedsMeSectionId[] =
    filter !== 'all' ? [filter] : SECTION_ORDER.filter((id) => counts[id] > 0);

  return {
    questions,
    pendingTelegram: sortedTelegram,
    agentAlerts,
    runs: selectedRuns,
    failures,
    alerts: otherAlerts,
    counts,
    handledCounts,
    visibleSections,
  };
}
