import { Button, Flex, Progress, Spin, Tag, Tooltip, Typography, theme } from 'antd';
import { EmptyValue, formatTimestamp, useAction, useNow } from '#board-ui';
import { memo, type ReactElement, type ReactNode } from 'react';
import { activityParts, joinActivity, runsActivityParts } from './activity';
import { formatCost, formatCount, formatDuration, formatElapsed, formatTokens } from './format';
import { ChatTime } from './ChatTime';
import * as model from './model';

export const SESSION_STATES = ['running', 'sleeping', 'stopped'] as const;
export type SessionState = (typeof SESSION_STATES)[number];

export function sessionState(session: model.Session): SessionState {
  if (session.running) return 'running';
  return session.hibernated ? 'sleeping' : 'stopped';
}

const compact = { margin: 0 };
const row = { gap: 4, align: 'center', wrap: true } as const;
const stack = { vertical: true, gap: 2 };
const secondary = 'pk-text-secondary pk-break';
function pill(label: string, color?: string, key?: string) {
  return (
    <Tag key={key} color={color} style={compact}>
      {label}
    </Tag>
  );
}
function details(...lines: (string | false | null | undefined)[]) {
  return <Flex {...stack}>{lines.map((line, i) => line && <span key={i}>{line}</span>)}</Flex>;
}
function badge(className: string, label: string, title: ReactNode, color?: string) {
  return (
    <Tooltip title={title}>
      <Tag {...{ className, color }} style={compact}>
        {label}
      </Tag>
    </Tooltip>
  );
}
const WEEKLY_SCOPED_LABELS: Record<string, string> = {
  seven_day_opus: 'Opus',
  seven_day_sonnet: 'Sonnet',
  agy_gemini_weekly: 'Gemini',
  agy_3p_weekly: 'Claude & GPT',
  agy_gemini_argon_wtu_weekly: 'Gemini Argon',
};

export function formatWeeklyShare(pct: number): string {
  if (pct <= 0) return '7d 0%';
  if (pct < 0.5) return '7d <1%';
  return `7d ${Math.round(pct)}%`;
}

type ShareProps = { share: model.WeeklyShare | null | undefined };
export function WeeklyShareBadge({ share }: ShareProps): ReactElement | null {
  if (!share) return null;
  const { window, pct, account_pct, session_cost_usd, account_cost_usd, since, resets_at } = share;
  const scoped = WEEKLY_SCOPED_LABELS[window];
  const limit = scoped ? `${scoped} weekly limit` : 'weekly limit';
  const date = (value: string) => formatTimestamp(value) ?? value;
  const tooltip = details(
    `Estimated ${+pct.toFixed(1)}% of ${limit} (${+account_pct.toFixed(1)}% account total)`,
    `Session ${formatCost(session_cost_usd)} of ${formatCost(account_cost_usd)} account cost`,
    `Since ${date(since)}${resets_at ? ' · resets ' + date(resets_at) : ''}`,
  );
  return badge('flotilla-weekly-share', formatWeeklyShare(pct), tooltip);
}

export function tokenCount(count: number, rate?: number | null) {
  const cache = rate == null ? '' : `\nCache hit ${Math.round(rate * 100)}%`;
  return <span title={`${formatCount(count)} tokens${cache}`}>{formatTokens(count)}</span>;
}

export function StateTag({ session }: { session: model.Session }) {
  const state = sessionState(session);
  const color = { running: 'success', sleeping: 'cyan', stopped: 'default' }[state];
  return <Tag color={color}>{state}</Tag>;
}

export function RunSpin() {
  return <Spin size="small" className="flotilla-run-spin" />;
}

export function RunStateTag({ state }: { state: string }) {
  const colors: Record<model.RunState, string> = {
    running: 'processing',
    paused: 'default',
    stalled: 'warning',
    ended: 'success',
    failed: 'error',
  };
  return pill(state, colors[state as model.RunState] ?? 'default');
}

export function RunProgressBar(props: { run: model.TrackedRun }) {
  return props.run.progress ? (
    <MemoRunProgressBar run={props.run} progress={props.run.progress} />
  ) : null;
}
const MemoRunProgressBar = memo(RunProgressBarView);
function RunProgressBarView({
  run,
  progress,
}: {
  run: model.TrackedRun;
  progress: NonNullable<model.TrackedRun['progress']>;
}) {
  const { token } = theme.useToken();
  const pct = model.runProgressPercent(progress);
  const finished = model.isFinishedRun(run);
  const exited = run.state === 'ended' && !finished;
  const normal = run.state === 'running' ? 'active' : 'normal';
  const status = run.state === 'failed' ? 'exception' : finished ? 'success' : normal;
  const count = (
    <span className="flotilla-chart-ticks">
      {model.formatRunCount(progress)}
      {progress.unit ? ` ${progress.unit}` : ''}
    </span>
  );
  if (pct === null) return count;
  return (
    <Flex vertical gap={2}>
      {count}
      <Progress
        aria-label={`${run.name} progress`}
        percent={pct}
        size="small"
        status={status}
        strokeColor={exited ? token.colorTextQuaternary : undefined}
      />
    </Flex>
  );
}

type Background = { backgroundTasks?: model.BackgroundTask[]; runs?: model.TrackedRun[] };
type StatusProps = Background & {
  status: model.Session['status'];
  reloading?: boolean;
  waking?: boolean;
};
export function StatusTag(props: StatusProps) {
  return <MemoStatusTag {...props} />;
}
const MemoStatusTag = memo(StatusTagView);
function StatusTagView({ backgroundTasks, ...status }: StatusProps) {
  const input = { ...status, background_tasks: backgroundTasks };
  const { label, color, tips } = model.sessionStatusInfo(input);
  const tip = <span style={{ whiteSpace: 'pre-line' }}>{tips.join('\n')}</span>;
  return tagged(label, color, tips.length ? tip : undefined);
}

function tagged(label: string, color: string, title?: ReactNode, key?: string) {
  const tag = (
    <Tag key={key} color={color}>
      {label}
    </Tag>
  );
  return title === undefined ? (
    tag
  ) : (
    <Tooltip key={key} title={title}>
      {tag}
    </Tooltip>
  );
}
export function ProviderIncidentTag({ incident }: { incident: model.ProviderIncident }) {
  return incident.status === 'held'
    ? tagged('Provider hold', 'warning', incident.scope)
    : tagged('Provider recovery', 'processing', incident.scope);
}

export function HarnessTag({ harness }: { harness: model.Harness }) {
  if (harness.state === 'current') return <Tag color="success">current</Tag>;
  if (harness.state === 'stale') {
    const behind = harness.behind === null ? '' : `, ${harness.behind} behind`;
    return <Tag color="warning">{`stale${behind}`}</Tag>;
  }
  if (harness.state === 'pending')
    return tagged('pending', 'processing', 'Reloaded: the new harness loads with the next prompt');
  return <Tag>unknown</Tag>;
}

function countdown(seconds: number): string {
  const whole = Math.max(0, Math.ceil(seconds));
  if (whole === 0) return 'now';
  if (whole < 60) return `${whole}s`;
  const mins = Math.floor(whole / 60);
  if (mins < 60) {
    const rem = whole % 60;
    return rem === 0 || mins >= 10 ? `${mins}m` : `${mins}m ${rem}s`;
  }
  return hoursMinutes(mins);
}
function hoursMinutes(mins: number) {
  return `${Math.floor(mins / 60)}h${mins % 60 ? ' ' + (mins % 60) + 'm' : ''}`;
}

export function formatDurationMs(ms: number | null | undefined): string | null {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return null;
  if (ms < 1000) return `${Math.max(0, Math.round(ms))} ms`;
  return formatDuration(ms / 1000);
}

const RELOAD_REASON_LABELS: Record<string, string> = {
  code: 'code',
  role: 'role',
  codebase_memory: 'codebase memory',
  rtk: 'RTK',
};

export function formatReloadReasons(reasons: string[]): string {
  return reasons.map((reason) => RELOAD_REASON_LABELS[reason] ?? reason).join(', ');
}

export function McpStatusTag({ status }: { status: string }) {
  const colors: Record<string, string> = { ok: 'success', error: 'error', running: 'processing' };
  return pill(status, Object.hasOwn(colors, status) ? colors[status] : 'default');
}

function waitLabel(seconds: number | null) {
  return seconds == null ? 'waiting' : seconds === 0 ? 'ready' : `in ${countdown(seconds)}`;
}
function summary(tag: ReactNode, text?: string, action?: ReactNode) {
  return (
    <Flex {...row} gap={6}>
      {tag}
      {text && <span className={secondary}>{text}</span>}
      {action}
    </Flex>
  );
}
function automatic({
  state,
  next_in_seconds,
  reasons,
}: model.AutoReloadStatus | model.AutoHibernateStatus) {
  const colors = {
    reloading: 'processing',
    waiting_idle: 'processing',
    blocked: 'warning',
    disabled: 'default',
    current: 'success',
    sleeping: 'cyan',
    stopped: 'default',
  };
  const label =
    state === 'waiting_idle' ? waitLabel(next_in_seconds) : state === 'disabled' ? 'off' : state;
  return summary(pill(label, colors[state]), reasons.join(' · '));
}
export function AutoReloadStatusSummary({ status }: { status: model.AutoReloadStatus }) {
  return (
    <Flex {...stack}>
      {automatic(status)}
      {!!status.change_details.length && (
        <Flex {...stack}>
          {status.change_details.map((detail) => (
            <span key={detail} className={secondary}>
              {detail}
            </span>
          ))}
        </Flex>
      )}
    </Flex>
  );
}
export function AutoHibernateStatusSummary({ status }: { status: model.AutoHibernateStatus }) {
  return automatic(status);
}

type McpProps = { activity: model.McpActivity; maxRecent?: number };
export function McpActivitySummary({ activity, maxRecent = 5 }: McpProps) {
  const { attached, counts } = activity;
  const extra = Object.keys(counts)
    .filter((s) => !attached.includes(s))
    .sort();
  const servers = [...attached, ...extra];
  const recent = activity.recent.slice(0, maxRecent);
  if (!servers.length && !recent.length) return <span className="pk-text-secondary">none</span>;
  return (
    <Flex vertical gap={6}>
      {!!servers.length && (
        <Flex gap={4} wrap>
          {servers.map((server) => {
            const count = counts[server];
            const label = count > 0 ? `${server} · ${formatCount(count)}` : server;
            return pill(label, attached.includes(server) ? 'geekblue' : undefined, server);
          })}
        </Flex>
      )}
      {!!recent.length && (
        <Flex vertical gap={4}>
          {recent.map(({ server, tool, ts, duration_ms, status }, i) => {
            const duration = formatDurationMs(duration_ms);
            return (
              <Flex {...row} key={`${server}:${tool}:${ts ?? ''}:${i}`}>
                {pill(server, 'geekblue')}
                {pill(tool)}
                <McpStatusTag status={status} />
                {duration && (
                  <span
                    className="pk-text-secondary flotilla-tool-duration"
                    style={{ minWidth: 'auto' }}
                  >
                    {duration}
                  </span>
                )}
                {ts && <ChatTime ts={ts} />}
              </Flex>
            );
          })}
        </Flex>
      )}
    </Flex>
  );
}

type ReloadProps = { code?: model.FlotillaCode; reloadStatus?: model.AutoReloadStatus | null };
function reloadTip(status: ReloadProps['reloadStatus']) {
  if (!status) return 'Reload to pick up the current flotilla code.';
  const { state, reasons, next_in_seconds } = status;
  const why = reasons.join(', ');
  if (state === 'reloading') return 'Auto-reload: Reloading now';
  if (state === 'blocked') return `Auto-reload blocked: ${why}`;
  if (state === 'disabled') return `${reasons.length ? why : 'Auto-reload off'} — Reload to apply.`;
  if (state === 'waiting_idle') {
    const when = next_in_seconds === 0 ? ': Ready to reload' : ' ' + waitLabel(next_in_seconds);
    return `Auto-reload${when}${reasons.length ? ' (' + reasons.join(' · ') + ')' : ''}`;
  }
}
export function FlotillaCodeTag({ code, reloadStatus: status }: ReloadProps) {
  const stale = code?.state === 'stale';
  if (!stale && !status?.pending_changes?.length) return null;
  const label = stale ? 'stale flotilla' : 'reload pending';
  const seconds = status?.state === 'waiting_idle' ? status.next_in_seconds : null;
  const tip = reloadTip(status);
  const runner =
    code?.runner_commit ?? 'not reported (an older runner, or one that could not read its commit)';
  const title = (
    <Flex vertical gap={4}>
      {stale && (
        <>
          <span>
            Runner commit <span className="pk-mono pk-break">{runner}</span>
          </span>
          <span>
            Serve commit <span className="pk-mono pk-break">{code.serve_commit}</span>
          </span>
        </>
      )}
      {status?.change_details.map((detail) => (
        <span key={detail}>{detail}</span>
      ))}
      {tip && <span>{tip}</span>}
    </Flex>
  );
  return (
    <Tooltip trigger={['hover', 'focus']} title={title}>
      <Tag color="warning" tabIndex={0}>
        {label}
        {seconds != null ? ' · ' + countdown(seconds) : ''}
      </Tag>
    </Tooltip>
  );
}

export function ContinuePlanLine({ plan }: { plan: model.ContinuePlan | null }) {
  const line = model.continuePlanText(plan, new Date());
  return line ? <span className="pk-break">{line}</span> : null;
}

type ContinueAction = { name: string; refresh: () => Promise<unknown> };
type AllowProps = ContinueAction & { errorTs: string };
export function AllowAutoContinueButton({ name, errorTs, refresh }: AllowProps) {
  const act = useAction();
  const key = 'allow-auto-continue:' + name;
  const label = 'Allow automatic continue';
  const run = () =>
    void act.run(key, (signal) => model.allowAutoContinue(name, errorTs, signal), {
      name: label,
      target: name,
      timeoutMs: 15000,
      success: null,
      refresh,
    });
  return (
    <Button loading={act.pending(key)} onClick={stopAnd(run)}>
      {label}
    </Button>
  );
}
function stopAnd(run: () => void) {
  return (event: React.MouseEvent) => {
    event.stopPropagation();
    run();
  };
}
function ErrorTip({ text, plan }: { text: string; plan?: model.ContinuePlan | null }) {
  const line = model.continuePlanText(plan ?? null, new Date());
  return line ? (
    <>
      {text}
      <br />
      {line}
    </>
  ) : (
    <>{text}</>
  );
}
type AttentionProps = {
  attention: model.AttentionReason[];
  flotillaCode?: model.FlotillaCode;
  reloadStatus?: model.AutoReloadStatus | null;
  error?: { text: string; ts: string } | null;
  continuePlan?: model.ContinuePlan | null;
  continueAction?: ContinueAction;
};
export function AttentionTags(props: AttentionProps) {
  return <MemoAttentionTags {...props} />;
}
const MemoAttentionTags = memo(AttentionTagsView);
function AttentionTagsView(props: AttentionProps) {
  const { attention, error, flotillaCode, reloadStatus, continuePlan, continueAction } = props;
  const pending = !attention.includes('stale flotilla') && !!reloadStatus?.pending_changes?.length;
  if (!attention.length && !pending) return <EmptyValue>none</EmptyValue>;
  const codeTag = (key: string) => (
    <FlotillaCodeTag key={key} code={flotillaCode} reloadStatus={reloadStatus} />
  );
  function render(reason: model.AttentionReason) {
    if (reason === 'stale flotilla') return codeTag(reason);
    if (reason !== 'error') return tagged(reason, 'warning', undefined, reason);
    if (!error) return tagged(reason, 'error', undefined, reason);
    const title = <ErrorTip text={error.text} plan={continuePlan} />;
    const warning = tagged(reason, 'error', title, reason);
    if (!continueAction || continuePlan?.state !== 'off') return warning;
    return (
      <Flex key={reason} {...row}>
        {warning}
        <AllowAutoContinueButton errorTs={error.ts} {...continueAction} />
      </Flex>
    );
  }
  return (
    <Flex gap={4} wrap>
      {attention.map(render)}
      {pending && codeTag('reload-pending')}
    </Flex>
  );
}

type LineProps = { words: string; time: string | null; secondary?: boolean; warning?: boolean };
export function ActivityLine(props: LineProps) {
  return <MemoActivityLine {...props} />;
}
const MemoActivityLine = memo(ActivityLineView);
function ActivityLineView({ words, time, secondary, warning }: LineProps) {
  const type = warning ? 'warning' : secondary ? 'secondary' : undefined;
  return (
    <Flex align="baseline" style={{ minWidth: 0 }} title={joinActivity({ words, time })}>
      <span className="pk-truncate">
        <Typography.Text type={type}>{words}</Typography.Text>
      </span>
      {time && (
        <span style={{ flexShrink: 0, whiteSpace: 'nowrap' }}>
          <Typography.Text type={type}>&nbsp;· {time}</Typography.Text>
        </span>
      )}
    </Flex>
  );
}

type ActivityProps = Background & { activity: model.Activity | null };
export function ActivityCell(props: ActivityProps) {
  return <MemoActivityCell {...props} />;
}
const MemoActivityCell = memo(ActivityCellView);
function ActivityCellView({ activity, backgroundTasks, runs }: ActivityProps) {
  const now = useNow(1000);
  const live = runs?.filter(model.isLiveRun) ?? [];
  if (!activity && !live.length) return <EmptyValue>unknown</EmptyValue>;
  const parts = activity
    ? activityParts(activity, now, backgroundTasks, live)
    : runsActivityParts(live, now);
  const muted = activity?.phase === 'idle' && !backgroundTasks?.length && !live.length;
  return (
    <div style={{ maxWidth: 320, minWidth: 0 }}>
      <ActivityLine {...parts} secondary={muted} warning={activity?.phase === 'retrying'} />
    </div>
  );
}
export function Cost({ usd, flatRate = false }: { usd: number | null; flatRate?: boolean }) {
  if (usd === null) return <EmptyValue>no price</EmptyValue>;
  if (!flatRate) return formatCost(usd);
  return (
    <Tooltip title="API list price; your plan is flat-rate">
      <span>{formatCost(usd)}</span>
    </Tooltip>
  );
}

type ContextProps = { context: model.Session['context']; inline?: boolean };
export function ContextBar(props: ContextProps) {
  return <MemoContextBar {...props} />;
}
const MemoContextBar = memo(ContextBarView);
function ContextBarView({ context, inline }: ContextProps) {
  const { token } = theme.useToken();
  if (!context) return <EmptyValue>unknown</EmptyValue>;
  const { used, pct, window } = context;
  const known = pct !== null && window !== null;
  const count = `${formatCount(used)} tokens`;
  const title = known ? `${count} of ${formatCount(window)}` : `${count}, window unknown`;
  if (inline || !known) {
    const value = known ? `${Math.round(pct)}% of ${formatTokens(window)}` : formatTokens(used);
    return <span title={title}>{inline ? `context ${value}` : value}</span>;
  }
  const { colorError, colorWarning, colorPrimary } = token;
  const color = pct >= 90 ? colorError : pct >= 70 ? colorWarning : colorPrimary;
  return (
    <Tooltip title={title}>
      <Progress
        aria-label="Context used"
        percent={pct}
        format={(pct) => `${Math.round(pct ?? 0)}%`}
        size={[72, 6]}
        strokeColor={color}
        status="normal"
        style={{ width: 120, margin: 0 }}
      />
    </Tooltip>
  );
}

export function formatCacheWarmth(warmth: model.CacheWarmth): string {
  if (warmth.state === 'cold') return 'cold';
  const mins = Math.floor(Math.max(0, warmth.remaining_seconds) / 60);
  return 'warm ' + (mins < 1 ? '<1m' : mins < 60 ? mins + 'm' : hoursMinutes(mins));
}

function guardInfo(s: model.ColdCacheStatus) {
  const { reason, held_count: n, idle_seconds: idle, context_used: used } = s;
  const reasonText = {
    not_sdk: 'Not a runner session',
    not_running: 'Session not running',
    disabled: 'Off',
    no_prompt_cache: 'Driver has no prompt cache',
    busy: 'Session active',
    idle_unknown: 'Idle duration unknown',
    context_unknown: 'Context unknown',
    warm:
      idle == null
        ? 'Cache still warm'
        : `Idle ${formatElapsed(idle)} / ${countdown(s.idle_threshold_seconds)}`,
    below_min_tokens:
      used == null
        ? 'Below minimum context'
        : `Context ${formatTokens(used)} / ${formatTokens(s.min_tokens)}`,
    cold_high_context:
      n > 0 ? `Holding ${n} low-urgency ${wakeups(n)}` : 'Holding low-urgency wakeups',
  }[reason];
  const info = (label: string, color = 'default') => ({ label, color, reasonText });
  if (s.holding) return info(n > 0 ? `holding (${n})` : 'holding', 'warning');
  if (!s.enabled) return info('off');
  if (reason === 'warm') return info('warm', 'success');
  if (reason === 'busy') return info('active', 'processing');
  if (reason === 'below_min_tokens') return info('below min');
  if (reason === 'idle_unknown' || reason === 'context_unknown') return info('waiting');
  return info('unavailable');
}
const wakeups = (n: number) => (n === 1 ? 'wakeup' : 'wakeups');
type GuardProps = { name: string; refresh?: () => void };
type WarmthProps = GuardProps & {
  warmth: model.CacheWarmth | null | undefined;
  coldCache?: model.ColdCacheStatus | null;
};
type SummaryProps = GuardProps & { status: model.ColdCacheStatus | null | undefined };

function useFlush({ name, refresh }: GuardProps, count: number, inline = false) {
  const act = useAction();
  if (count <= 0) return null;
  const key = 'flush-wakeups:' + name;
  const verb = inline ? 'Flushed' : 'Delivered';
  const run = () =>
    void act.run(key, (signal) => model.flushWakeups(name, signal), {
      name: (inline ? 'Flush' : 'Deliver') + ' held wakeups',
      target: name,
      timeoutMs: 15000,
      success: ({ flushed }) =>
        flushed > 0
          ? `${verb} ${flushed} held ${wakeups(flushed)} for ${name}`
          : `No held wakeups for ${name}`,
      refresh,
    });
  return (
    <Button size="small" loading={act.pending(key)} onClick={inline ? stopAnd(run) : run}>
      {inline ? `Flush held (${count})` : 'Deliver now'}
    </Button>
  );
}
function warmthTag(w: model.CacheWarmth, guard?: model.ColdCacheStatus | null) {
  const warm = w.state === 'warm';
  const state = warm ? `warm (${countdown(w.remaining_seconds)} left)` : 'cold';
  const ttl = countdown(w.ttl_seconds) + (w.ttl_source === '1h' ? ' (1h)' : '');
  const held = guard?.held_wakeups ?? [];
  const info = guard && guardInfo(guard);
  const title = details(
    `Prompt cache: ${state} · idle ${formatElapsed(w.idle_seconds)} · TTL ${ttl}`,
    guard?.context_used != null &&
      `Context: ${formatCount(guard.context_used)} tokens (guard min ${formatCount(guard.min_tokens)})`,
    info && `Cold-Cache Guard: ${info.label} (${info.reasonText})`,
    ...held
      .slice(0, 5)
      .map(({ kind, from, preview }) => `[${kind}] ${from ? from + ': ' : ''}${preview}`),
    held.length > 5 && `+${held.length - 5} more held`,
  );
  const color = warm ? 'success' : guard?.holding ? 'warning' : 'default';
  return badge('flotilla-cache-warmth', formatCacheWarmth(w), title, color);
}

export function CacheWarmthBadge(props: WarmthProps): ReactElement | null {
  const { warmth, coldCache } = props;
  const flush = useFlush(props, coldCache?.held_count ?? 0, true);
  if (!warmth) return flush;
  const tag = warmthTag(warmth, coldCache);
  return flush ? (
    <Flex gap={4} align="center">
      {tag}
      {flush}
    </Flex>
  ) : (
    tag
  );
}

export function ColdCacheStatusSummary(props: SummaryProps): ReactElement {
  const { status } = props;
  const flush = useFlush(props, status?.held_count ?? 0);
  if (!status) return summary(pill('unavailable'));
  const { label, color, reasonText } = guardInfo(status);
  const held = status.held_wakeups;
  return (
    <Flex vertical gap={4}>
      {summary(pill(label, color), reasonText, flush)}
      {!!held.length && (
        <Flex vertical gap={4}>
          {held.map(({ category, kind, id, from, preview, ts }, i) => (
            <Flex {...row} key={`${category}:${kind}:${id ?? ''}:${i}`}>
              {pill(kind)}
              {from && <span className="pk-text-secondary">from {from}</span>}
              <span className={secondary}>{preview}</span>
              {ts && <ChatTime ts={ts} />}
            </Flex>
          ))}
        </Flex>
      )}
    </Flex>
  );
}
