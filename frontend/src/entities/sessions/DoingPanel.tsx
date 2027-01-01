import { useSessionResource, useRefresh } from './useSessionResource';
import * as Icons from '@ant-design/icons';
import { Badge, Button, Card, Collapse, Empty, Flex, Tag, Typography } from 'antd';
import { ResourceStatus, formatTimestamp, useNow } from '#board-ui';
import { useId, useLayoutEffect, useRef, useState, type ComponentRef, type ReactNode } from 'react';
import { LiveDot } from '../../ui/LiveDot';
import { useNarrow } from '../../ui/useNarrow';
import { useRunLog } from '../runs/RunLog';
import { WatchList } from '../watches/WatchList';
import { ProcessRow, useWithStopped } from '../processes/ProcessRow';
import { activityText, joinActivity, runProgressAge, runsActivityParts } from './activity';
import { showActivity } from './chatDisplay';
import { useChatVisibility, type ChatVisibility } from './chatVisibility';
import { BackgroundButton } from './BackgroundButton';
import * as Cells from './cells';
import * as Prefs from './doingPrefs';
import { formatElapsed } from './format';
import * as Model from './model';

export const DOING_POLL_MS = 3000;

const taskIcons = {
  completed: <Icons.CheckSquareOutlined aria-label="done" />,
  in_progress: <Icons.LoadingOutlined aria-label="in progress" />,
  skipped: <Icons.MinusSquareOutlined aria-label="skipped" />,
  failed: <Icons.CloseSquareOutlined aria-label="failed" />,
  pending: <Icons.BorderOutlined aria-label="pending" />,
};

function taskLine({ id, status, activeForm, subject }: Model.AgentTask) {
  const active = status === 'in_progress';
  const deleted = status === 'completed' || status === 'skipped';
  return (
    <Flex key={id} gap={8} align="baseline" className={active ? 'flotilla-task-active' : undefined}>
      {taskIcons[status] ?? taskIcons.pending}
      {active ? (
        <strong>{activeForm || subject}</strong>
      ) : deleted || status === 'failed' ? (
        <Typography.Text type={deleted ? 'secondary' : 'danger'} delete={deleted}>
          {subject}
        </Typography.Text>
      ) : (
        <span>{subject}</span>
      )}
    </Flex>
  );
}

type SectionProps = {
  section: Prefs.DoingSection;
  title: string;
  count?: number;
  summary?: string;
  warning?: string;
  children: ReactNode;
};

function Section({ section, title, count, summary, warning, children }: SectionProps) {
  const bodyId = useId();
  const collapsed = Prefs.useDoingPrefs().collapsed[section];
  const showCount = count !== undefined && (count > 0 || collapsed);
  const label = showCount ? `${title} (${count})` : title;
  const Arrow = collapsed ? Icons.RightOutlined : Icons.DownOutlined;
  return (
    <Flex vertical gap={2}>
      <Flex align="center" gap={4} wrap>
        <Button
          type="text"
          size="small"
          icon={<Arrow aria-hidden />}
          aria-expanded={!collapsed}
          aria-controls={bodyId}
          onClick={() => Prefs.setDoingSectionCollapsed(section, !collapsed)}
        >
          {collapsed && summary ? summary : label}
        </Button>
        {collapsed && warning && <Tag color="warning">{warning}</Tag>}
      </Flex>
      <div id={bodyId} hidden={collapsed}>
        {!collapsed && children}
      </div>
    </Flex>
  );
}

function muted(text: ReactNode, title?: string) {
  return (
    <span className="pk-text-secondary" title={title}>
      {text}
    </span>
  );
}

function automation(label: string, value: ReactNode) {
  if (!value) return null;
  return (
    <Flex vertical gap={2}>
      {muted(label)}
      {value}
    </Flex>
  );
}

function runIndicator(runs: Model.TrackedRun[]) {
  if (runs.some((run) => run.state === 'running')) return <Cells.RunSpin />;
  const state = runs.some((run) => run.state === 'stalled') ? 'stalled' : 'paused';
  return <Badge status="warning" aria-label={state} />;
}

type RunProps = { run: Model.TrackedRun; open: (run: Model.TrackedRun) => void };
function TrackedRunLine({ run, open }: RunProps) {
  const now = useNow(1000);
  const { progress, state } = run;
  const eta = Model.formatRunEta(run);
  const rate = Model.runRate(run);
  return (
    <Flex vertical gap={4}>
      <Flex gap={6} align="center" wrap>
        {Model.isLiveRun(run) && runIndicator([run])}
        <Button type="link" size="small" style={{ padding: 0 }} onClick={() => open(run)}>
          {run.name}
        </Button>
        <Cells.RunStateTag state={state} />
        {run.from_before_restart && (
          <Tag style={{ margin: 0 }} title="Values carried over from before the last serve restart">
            before restart
          </Tag>
        )}
      </Flex>
      {state === 'paused' && muted(Model.formatRunPause(run))}
      {progress && <Cells.RunProgressBar run={run} />}
      {(rate || eta) && (
        <Flex gap={8} wrap className="pk-text-secondary">
          {rate && <span>{rate}</span>}
          {eta && <span>ETA {eta}</span>}
        </Flex>
      )}
      {progress?.note && muted(progress.note)}
      {muted(runProgressAge(run, now), formatTimestamp(run.last_progress_ts) ?? undefined)}
    </Flex>
  );
}

type PanelProps = {
  name: string;
  enabled: boolean;
  canBackground?: boolean;
  compact?: boolean;
  onSheet?: () => void;
  sheet?: boolean;
  onAgent?: (id: string) => void;
  open?: boolean;
  onOpen?: (open: boolean) => void;
};

type BodyProps = Pick<PanelProps, 'name' | 'onAgent' | 'canBackground'> & {
  doing: Model.Doing;
  refresh: () => Promise<unknown>;
};

const BG_CMD_PREVIEW_LINES = 2;
const BG_CMD_PREVIEW_CHARS = 160;

function truncateCodePoints(text: string, maxChars: number): string {
  const points = Array.from(text);
  return points.length > maxChars ? `${points.slice(0, maxChars).join('')}...` : text;
}

function previewBackgroundCommand(command: string): {
  full: string;
  preview: string;
  truncated: boolean;
} {
  const full = command.replace(/\r\n?/g, '\n');
  const lines = full.split('\n');
  if (lines.length > BG_CMD_PREVIEW_LINES) {
    const head = lines.slice(0, BG_CMD_PREVIEW_LINES).join('\n');
    const headPoints = Array.from(head);
    return {
      full,
      preview:
        headPoints.length > BG_CMD_PREVIEW_CHARS
          ? `${headPoints.slice(0, BG_CMD_PREVIEW_CHARS).join('')}...`
          : `${head}\n...`,
      truncated: true,
    };
  }
  const preview = truncateCodePoints(full, BG_CMD_PREVIEW_CHARS);
  return { full, preview, truncated: preview !== full };
}

function BackgroundCommand({ command }: { command: string }) {
  const [expanded, setExpanded] = useState(false);
  const { full, preview, truncated } = previewBackgroundCommand(command);
  return (
    <Flex vertical gap={2} align="flex-start" style={{ width: '100%' }}>
      <pre className="flotilla-doing-cmd">{expanded ? full : preview}</pre>
      {truncated && (
        <Button
          type="link"
          size="small"
          style={{ padding: 0, height: 'auto' }}
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? 'Show less' : 'Show more'}
        </Button>
      )}
    </Flex>
  );
}

function DoingBody({ name, doing, canBackground = false, refresh, onAgent }: BodyProps) {
  const now = useNow(5000);
  const { tasks, activity, subagents, watches, mcp_activity: mcp } = doing;
  const reload = doing.auto_reload_status;
  const hibernate = doing.auto_hibernate_status;
  const cache = doing.cold_cache_status;
  const bg = doing.background_tasks ?? [];
  const runs = doing.runs ?? [];
  const jobs = doing.jobs ?? [];
  const log = useRunLog(runs);
  const live = runs.filter(Model.isLiveRun);
  const active = !!activity && activity.phase !== 'idle';
  const { items, gone } = useWithStopped(jobs, (item) => item.session === name);
  const forgotten = jobs.filter((item) => item.forgotten).length;
  const done = tasks.filter((task) => task.status === 'completed').length;
  const taskTitle = `Tasks ${done}/${tasks.length}`;
  const calls = Object.values(mcp?.counts ?? {}).reduce((sum, count) => sum + count, 0);
  const none = muted('none running');
  const warning =
    reload?.state === 'blocked'
      ? 'reload blocked'
      : reload?.pending_changes.length
        ? 'reload pending'
        : cache && cache.held_count > 0
          ? `${cache.held_count} held`
          : undefined;
  const ago = (ts: string) => `${formatElapsed((now - Date.parse(ts)) / 1000)} ago`;
  function agentLink(id: string, label: string) {
    if (!onAgent) return label;
    return (
      <Button
        type="link"
        size="small"
        style={{ padding: 0, height: 'auto', whiteSpace: 'normal', textAlign: 'left' }}
        title="Open the agent's chat"
        onClick={() => onAgent(id)}
      >
        {label}
      </Button>
    );
  }

  function backgroundLine({ id, kind, command, waits_for, started_at }: Model.BackgroundTask) {
    const agent = kind === 'subagent' && id.startsWith('subagent:') && id.slice('subagent:'.length);
    return (
      <Flex key={id} vertical gap={2}>
        <Flex gap={6} align="center" wrap>
          <Tag style={{ margin: 0 }}>{kind}</Tag>
          {muted(`started ${Model.snapshotTime(started_at)} (${ago(started_at)})`, started_at)}
        </Flex>
        {waits_for && (
          <span>
            {kind === 'monitor' && muted('waits for ')}
            {waits_for}
          </span>
        )}
        {command &&
          command !== waits_for &&
          (agent && onAgent ? (
            <span>{agentLink(agent, command)}</span>
          ) : (
            <BackgroundCommand command={command} />
          ))}
      </Flex>
    );
  }

  return (
    <Flex vertical gap={6}>
      {log.drawer}
      <Section section="now" title="Now" summary={`Now (${Number(active)})`}>
        <Flex gap={8} align="center">
          {!active && live.length > 0 && runIndicator(live)}
          <Cells.ActivityCell activity={activity} backgroundTasks={bg} runs={runs} />
          <BackgroundButton
            name={name}
            movable={doing.movable_tools}
            capable={canBackground}
            refresh={refresh}
          />
        </Flex>
      </Section>
      <Section section="runs" title="Tracked runs" count={runs.length}>
        {runs.length
          ? runs.map((run) => <TrackedRunLine key={run.id} run={run} open={log.open} />)
          : none}
      </Section>
      {!!watches?.length && (
        <Section section="watches" title={`Watches (${watches.length})`}>
          <WatchList watches={watches} refresh={refresh} />
        </Section>
      )}
      <Section
        section="jobs"
        title={`Jobs (${jobs.length})`}
        warning={forgotten ? `${forgotten} forgotten job${forgotten === 1 ? '' : 's'}` : undefined}
      >
        {items.length ? (
          <Flex vertical gap={8}>
            {items.map((item) => (
              <ProcessRow key={item.key} item={item} gone={gone.has(item.key)} refresh={refresh} />
            ))}
          </Flex>
        ) : (
          muted('No jobs')
        )}
      </Section>
      <Section section="tasks" title={tasks.length ? taskTitle : 'Tasks'} summary={taskTitle}>
        {tasks.length ? tasks.map(taskLine) : muted('no task list')}
      </Section>
      <Section section="subagents" title="Subagents" summary={`Subagents (${subagents.length})`}>
        {subagents.length
          ? subagents.map(({ id, description, since, last_activity }) => (
              <Flex key={id} vertical gap={2}>
                <span>
                  {agentLink(id, description)}
                  {since && <> {muted(`since ${ago(since)}`)}</>}
                </span>
                {last_activity && <Cells.ActivityCell activity={last_activity} />}
              </Flex>
            ))
          : none}
      </Section>
      <Section section="background" title="Background" count={bg.length}>
        {bg.length ? bg.map(backgroundLine) : none}
      </Section>
      {(reload || hibernate || cache) && (
        <Section section="automation" title="Automation" warning={warning}>
          <Flex vertical gap={6}>
            {automation('Auto-reload', reload && <Cells.AutoReloadStatusSummary status={reload} />)}
            {automation(
              'Auto-hibernate',
              hibernate && <Cells.AutoHibernateStatusSummary status={hibernate} />,
            )}
            {automation(
              'Cold-Cache Guard',
              cache && (
                <Cells.ColdCacheStatusSummary status={cache} name={name} refresh={refresh} />
              ),
            )}
          </Flex>
        </Section>
      )}
      {mcp && (
        <Section section="mcp" title="MCP" count={calls > 0 ? calls : mcp.attached.length}>
          <Cells.McpActivitySummary activity={mcp} maxRecent={5} />
        </Section>
      )}
    </Flex>
  );
}

function summary(doing: Model.Doing, now: number, visibility: ChatVisibility) {
  const { activity } = doing;
  if (activity && !showActivity(activity, visibility)) return 'working…';
  const task = doing.tasks.find((item) => item.status === 'in_progress');
  if (task) return task.activeForm || task.subject;
  const bg = doing.background_tasks ?? [];
  const runs = (doing.runs ?? []).filter(Model.isLiveRun);
  if (!activity || activity.phase === 'idle') {
    if (runs.length) return joinActivity(runsActivityParts(runs, now));
    if (!activity) return 'unknown';
    if (bg.length)
      return `idle · waiting on ${bg.length} background ${bg.length === 1 ? 'task' : 'tasks'}`;
  }
  return activityText(activity, now, bg, runs);
}

function DoingLine({ doing, name }: { doing: Model.Doing | null; name: string }) {
  const now = useNow(1000);
  const visibility = useChatVisibility(name);
  const text = doing ? `Doing: ${summary(doing, now, visibility)}` : 'Doing';
  return (
    <div className="pk-truncate" title={text}>
      {text}
    </div>
  );
}

export function DoingPanel(props: PanelProps) {
  const { name, enabled, compact = false, open, onOpen, onSheet, sheet = false } = props;
  const { hidden } = Prefs.useDoingPrefs();
  const narrow = useNarrow();
  const bodyHidden = hidden && !sheet;
  const [inlineOpen, setInlineOpen] = useState(false);
  const bodyId = useId();
  const visibilityControl = useRef<ComponentRef<typeof Button>>(null);
  const restoreVisibilityFocus = useRef(false);
  useLayoutEffect(() => {
    if (restoreVisibilityFocus.current) {
      restoreVisibilityFocus.current = false;
      visibilityControl.current?.focus({ preventScroll: true });
    }
  }, [hidden]);
  const { resource: doing, polling } = useSessionResource(
    (signal) => Model.fetchDoing(name, signal),
    { intervalMs: DOING_POLL_MS, timeoutMs: 20_000, enabled: enabled && !bodyHidden },
  );
  const live = { resource: doing, intervalMs: DOING_POLL_MS };
  const tag = <LiveDot {...live} what={`What ${name} is doing`} />;
  const line = <DoingLine doing={doing.data} name={name} />;
  const refresh = useRefresh(polling);
  const content = (header?: ReactNode, id?: string) => (
    <Flex vertical gap={8} id={id}>
      {header}
      <ResourceStatus {...live} onRetry={polling.refresh} what="what the agent is doing" />
      {doing.data ? (
        <DoingBody {...props} doing={doing.data} refresh={refresh} />
      ) : (
        !doing.error && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Loading" />
      )}
    </Flex>
  );
  if (onSheet) {
    return (
      <button
        type="button"
        className="flotilla-link-button flotilla-doing-line"
        title="What it is doing: tasks and subagents"
        aria-haspopup="dialog"
        onClick={onSheet}
      >
        <Icons.UnorderedListOutlined aria-hidden />
        {hidden ? <span className="pk-truncate">Doing (hidden)</span> : line}
        <Icons.RightOutlined aria-hidden />
      </button>
    );
  }
  if (sheet && narrow) return content(<Flex justify="flex-end">{tag}</Flex>);
  const setCompactOpen = (next: boolean) => {
    setInlineOpen(next);
    onOpen?.(next);
  };
  const visibilityButton = (
    <Button
      type="text"
      size="small"
      title={hidden ? 'Show Doing on this device' : 'Hide Doing on this device'}
      aria-expanded={sheet ? undefined : !hidden}
      aria-controls={sheet ? undefined : bodyId}
      ref={visibilityControl}
      onClick={() => {
        restoreVisibilityFocus.current = compact;
        Prefs.setDoingHidden(!hidden);
        if (hidden && compact) setCompactOpen(true);
      }}
    >
      {hidden ? (sheet ? 'Show Doing' : 'Doing (hidden)') : 'Hide Doing'}
    </Button>
  );
  if (compact && !hidden) {
    const children = content(<div>{visibilityButton}</div>, bodyId);
    return (
      <Collapse
        styles={{ title: { minWidth: 0 } }}
        size="small"
        activeKey={(open ?? inlineOpen) ? ['doing'] : []}
        onChange={(keys) => setCompactOpen(keys.includes('doing'))}
        items={[{ key: 'doing', label: line, extra: tag, children }]}
      />
    );
  }
  return (
    <Card
      size="small"
      title={
        <Flex gap={8} align="center" justify="space-between">
          {!bodyHidden && <span>Doing</span>}
          {visibilityButton}
        </Flex>
      }
      extra={bodyHidden ? undefined : tag}
      styles={bodyHidden ? { body: { display: 'none' } } : undefined}
    >
      <div id={bodyId} hidden={bodyHidden}>
        {!bodyHidden && content()}
      </div>
    </Card>
  );
}
