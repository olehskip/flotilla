import { toolDisplayName, toolSummary } from './chat';
import { formatElapsed } from './format';
import {
  formatRunCount,
  formatRunPause,
  isLiveRun,
  runEndClock,
  runProgressPercent,
  type Activity,
  type BackgroundTask,
  type TrackedRun,
} from './model';

/** The time since an instant as `12 s`, `3 min 05 s`, `2 h 07 min` or `1 d 6 h`, never below zero. */
function elapsed(since: string, now: number): string {
  return formatElapsed((now - Date.parse(since)) / 1000);
}

/** One-line label of one running background task. */
function backgroundTaskLabel(task: BackgroundTask): string {
  if (task.kind === 'monitor' && task.waits_for) return `monitor: ${task.waits_for}`;
  if (task.kind === 'cron' && task.waits_for) {
    return task.command && task.command !== task.waits_for
      ? `cron ${task.waits_for}: ${task.command}`
      : `cron ${task.waits_for}`;
  }
  if (task.kind === 'timer' && task.waits_for) {
    return task.command && task.command !== task.waits_for
      ? `timer ${task.waits_for}: ${task.command}`
      : `timer ${task.waits_for}`;
  }
  return `${task.kind}: ${task.command}`;
}

/** When a run last printed progress, labelled (tracked-runs F11): `last progress 12 s ago`, or `no progress yet`. */
export function runProgressAge(run: TrackedRun, now: number): string {
  return run.last_progress_ts
    ? `last progress ${elapsed(run.last_progress_ts, now)} ago`
    : 'no progress yet';
}

/**
 * A run in a few words (tracked-runs F11): `backfill 38%`, or `import 1200 docs` without a total,
 * then `ETA 13:30` (the end clock time) when `eta_seconds` is known, else `ETA <eta>` when given.
 * A paused or stalled run ends with `paused: <reason>` or `stalled`.
 */
export function runCompactText(run: TrackedRun): string {
  const progress = run.progress;
  const parts: string[] = [];
  if (!progress) {
    parts.push(run.name);
  } else {
    const pct = runProgressPercent(progress);
    const count =
      pct !== null
        ? `${pct}%`
        : `${formatRunCount(progress)}${progress.unit ? ` ${progress.unit}` : ''}`;
    parts.push(`${run.name} ${count}`);
    const end = runEndClock(run) ?? (progress.eta?.trim() || null);
    if (end) parts.push(`ETA ${end}`);
  }
  if (run.state === 'paused') parts.push(formatRunPause(run));
  if (run.state === 'stalled') parts.push('stalled');
  return parts.join(' · ');
}

/** One tracked run as `{words, time}` for `ActivityLine` and `WorkingLine` (tracked-runs D3, F11). */
export function runActivityParts(
  run: TrackedRun,
  now: number,
): { words: string; time: string | null } {
  return { words: runCompactText(run), time: runProgressAge(run, now) };
}

/**
 * Live tracked runs on one line (tracked-runs F11): `backfill 38% · ETA 13:30 · import 1200 docs`,
 * with the oldest last progress among them (`no progress yet` when none has printed one).
 */
export function runsActivityParts(
  runs: TrackedRun[],
  now: number,
): { words: string; time: string | null } {
  if (runs.length === 1) return runActivityParts(runs[0], now);
  const progressMs = (run: TrackedRun) =>
    run.last_progress_ts ? Date.parse(run.last_progress_ts) : Number.NaN;
  const oldest = runs
    .filter((run) => Number.isFinite(progressMs(run)))
    .reduce<TrackedRun | null>(
      (min, run) => (min === null || progressMs(run) < progressMs(min) ? run : min),
      null,
    );
  return {
    words: runs.map(runCompactText).join(' · '),
    time: oldest ? runProgressAge(oldest, now) : 'no progress yet',
  };
}

/**
 * The activity in words and the time its phase has lasted (spec V2): `thinking` and `12 s`,
 * `running Bash: npm test` and `34 s`; without a time `waiting for 2 agents: a, b`, `waiting for
 * you (a question or permission)`, or `waiting for you: permission for Bash` while a tool waits
 * to be allowed. When idle with active tracked runs or background tasks, shows those instead of plain idle.
 */
export function activityParts(
  activity: Activity,
  now: number,
  backgroundTasks?: BackgroundTask[],
  runs?: TrackedRun[],
): { words: string; time: string | null } {
  const time = activity.since ? elapsed(activity.since, now) : null;
  switch (activity.phase) {
    case 'model':
      return {
        words: activity.detail ? `thinking: ${activity.detail}` : 'thinking',
        time,
      };
    case 'preparing':
      return {
        words: `preparing ${activity.tool || 'tool'}`,
        time,
      };
    case 'typing':
      return { words: 'typing', time };
    case 'retrying':
      return {
        words: activity.detail ? `retrying: ${activity.detail}` : 'retrying',
        time,
      };
    case 'tool':
      return {
        words: [`running ${toolDisplayName(activity)}`, toolSummary(activity)]
          .filter(Boolean)
          .join(': '),
        time,
      };
    case 'background': {
      const { count, input } = activity;
      const wait = `Waiting for ${count} background task${count === 1 ? '' : 's'}`;
      return { words: input ? `${wait} · ${input}` : wait, time };
    }
    case 'subagents': {
      const count = activity.names.length;
      const words = `waiting for ${count} ${count === 1 ? 'agent' : 'agents'}: ${activity.names.join(', ')}`;
      return { words, time: null };
    }
    case 'waiting_input':
      return {
        words: activity.tool
          ? `waiting for you: permission for ${activity.tool}`
          : 'waiting for you (a question or permission)',
        time: null,
      };
    case 'idle': {
      const liveRuns = (runs ?? []).filter(isLiveRun);
      if (liveRuns.length > 0) return runsActivityParts(liveRuns, now);
      const tasks = backgroundTasks ?? [];
      if (tasks.length > 0) {
        const earliest = tasks.reduce(
          (min, task) => (task.started_at < min ? task.started_at : min),
          tasks[0].started_at,
        );
        const bgTime = earliest ? elapsed(earliest, now) : null;
        if (tasks.length === 1) {
          return { words: backgroundTaskLabel(tasks[0]), time: bgTime };
        }
        return { words: `waiting on ${tasks.length} background tasks`, time: bgTime };
      }
      return {
        words: activity.since ? `idle since ${elapsed(activity.since, now)} ago` : 'idle',
        time: null,
      };
    }
  }
}

/** The activity as one line: `thinking · 12 s`, `running Bash: npm test · 34 s` (spec V2). */
export const joinActivity = ({ words, time }: { words: string; time: string | null }) =>
  time ? `${words} · ${time}` : words;

/** The activity as one line of text, as `activityParts` and `joinActivity` give it. */
export function activityText(
  activity: Activity,
  now: number,
  backgroundTasks?: BackgroundTask[],
  runs?: TrackedRun[],
): string {
  return joinActivity(activityParts(activity, now, backgroundTasks, runs));
}
