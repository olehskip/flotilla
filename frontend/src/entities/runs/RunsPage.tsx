import { ResourceTable, column, tableStatus } from '../../ui/ResourceTable';
import { PolledPage } from '../../ui/PolledPage';
import { Button, Descriptions, Drawer, Flex, Input, Select, Tag, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import * as UI from '#board-ui';
import { keepEqual } from '../../api/keepEqual';
import { useStableCallback } from '../../ui/useStableCallback';
import { useSessionResource } from '../sessions/useSessionResource';
import { useMemo, useState, type ReactNode } from 'react';
import { Link, sessionPath } from '../../app/router';
import { usePageActive, useTabQueryUrl } from '../../app/tabs';
import { useRunLog } from './RunLog';
import { RunProgressBar, RunStateTag } from '../sessions/cells';
import { formatElapsed } from '../sessions/format';
import * as runsApi from '../sessions/model';
import type { TrackedRun } from '../sessions/model';

export const RUNS_POLL_MS = 3000;

export const RUNS_TABLE_DEFAULTS = { q: '', state: [] as string[] };
export type RunsTableValues = typeof RUNS_TABLE_DEFAULTS;
export const RUNS_TABLE_VALIDATE = {
  state: (value: string) => runsApi.RUN_STATES.some((state) => state === value),
};
const STATE_OPTIONS = runsApi.RUN_STATES.map((value) => ({ value, label: value }));
const summaryOf = (run: TrackedRun) => run.summary ?? run.progress?.summary;
const reasonOf = (run: TrackedRun) => run.pause_reason ?? run.progress?.pause_reason;

function filterRuns(rows: TrackedRun[], { q, state }: RunsTableValues) {
  const needle = q.trim().toLowerCase();
  return rows.filter((run) => {
    if (state.length && !state.includes(run.state)) return false;
    return (
      !needle ||
      [
        run.session,
        run.name,
        run.log,
        run.outcome,
        run.progress?.note,
        reasonOf(run),
        runsApi.formatRunFinalSummary(summaryOf(run)),
      ].some((field) => field?.toLowerCase().includes(needle))
    );
  });
}

function sessionLink({ session }: TrackedRun) {
  return session ? <Link to={sessionPath(session)}>{session}</Link> : <UI.EmptyValue />;
}

function note(text: string, maxWidth: number) {
  return (
    <span className="pk-text-secondary pk-truncate" style={{ maxWidth }} title={text}>
      {text}
    </span>
  );
}

function stateTag(run: TrackedRun, details = false) {
  const tag = <RunStateTag state={run.state} />;
  const reason = run.state === 'paused' && reasonOf(run) && runsApi.formatRunPause(run);
  if (details)
    return (
      <Flex gap={6} align="center" wrap>
        {tag}
        {reason && <span className="pk-text-secondary">{reason}</span>}
        {run.from_before_restart && <Tag style={{ margin: 0 }}>before restart</Tag>}
      </Flex>
    );
  return run.state === 'paused' ? (
    <Flex vertical gap={2}>
      {tag}
      {reason && note(reason, 180)}
    </Flex>
  ) : (
    tag
  );
}

function outcomeLine(text: string | null, secondary = false) {
  const className = secondary ? 'pk-truncate pk-text-secondary' : 'pk-truncate';
  return (
    text && (
      <div className={className} title={text}>
        {text}
      </div>
    )
  );
}

function outcomeCell(run: TrackedRun) {
  const summary = runsApi.formatRunFinalSummary(summaryOf(run));
  if (!run.outcome && !summary) return <UI.EmptyValue />;
  return (
    <Flex vertical gap={2} style={{ maxWidth: 240 }}>
      {outcomeLine(run.outcome)}
      {outcomeLine(summary, true)}
    </Flex>
  );
}

function RunDetails({ run }: { run: TrackedRun }) {
  const now = UI.useNow(5000);
  const summary = summaryOf(run);
  const lines = runsApi.runLastLinesText(run.last_lines);
  const progress = UI.formatTimestamp(run.last_progress_ts);
  const ms = Date.parse(run.last_progress_ts ?? '');
  const last =
    progress && Number.isFinite(ms)
      ? `${progress} (${formatElapsed((now - ms) / 1000)} ago)`
      : progress;
  const timestamp = (value: string | null) => UI.orEmpty(UI.formatTimestamp(value));
  const item = (key: string, label: string, children: ReactNode) => ({ key, label, children });
  const items = [
    item('session', 'Session', sessionLink(run)),
    item('state', 'State', stateTag(run, true)),
    item('log', 'Log', <span className="pk-mono pk-break">{run.log}</span>),
    item(
      'pid',
      'PID',
      run.pid !== null ? <span className="pk-mono">{run.pid}</span> : <UI.EmptyValue />,
    ),
    item('stall', 'Stall limit', formatElapsed(run.stall_minutes * 60)),
    item('progress', 'Progress', run.progress ? runsApi.formatRunSummary(run) : <UI.EmptyValue />),
    item('eta', 'ETA', UI.orEmpty(runsApi.formatRunEta(run))),
    item('note', 'Note', UI.orEmpty(run.progress?.note)),
    item('started', 'Started', timestamp(run.started_ts)),
    item('last_progress', 'Last progress', UI.orEmpty(last)),
    item('last_line', 'Last line', timestamp(run.last_line_ts)),
    item('ended', 'Ended', timestamp(run.ended_ts)),
    item('outcome', 'Outcome', UI.orEmpty(run.outcome)),
    item(
      'summary',
      'Summary',
      summary && Object.keys(summary).length ? <UI.JsonView value={summary} /> : <UI.EmptyValue />,
    ),
  ];
  return (
    <Flex vertical gap={16}>
      <Descriptions size="small" column={1} bordered items={items} />
      <Flex vertical gap={4}>
        <Typography.Text strong>Last lines</Typography.Text>
        {lines ? (
          <pre className="flotilla-chat-code">{lines}</pre>
        ) : (
          <UI.EmptyValue>none captured</UI.EmptyValue>
        )}
      </Flex>
    </Flex>
  );
}

export function RunsTable({
  runs,
  query,
}: {
  runs: UI.Resource<TrackedRun[]>;
  query: UI.TableQuery<RunsTableValues>;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const all = useMemo(
    () =>
      [...(runs.data ?? [])].sort(
        (a, b) =>
          Number(runsApi.isLiveRun(b)) - Number(runsApi.isLiveRun(a)) ||
          Date.parse(b.started_ts) - Date.parse(a.started_ts),
      ),
    [runs.data],
  );
  const { open, drawer } = useRunLog(all);
  const selected = useMemo(
    () => (selectedId ? all.find((row) => row.id === selectedId) : undefined),
    [all, selectedId],
  );
  const { q, state } = query.query;
  const input = query.value.q;
  const selectedStates = query.value.state.join(',');
  const displayedStates = useMemo(
    () => (selectedStates ? selectedStates.split(',') : []),
    [selectedStates],
  );
  const stateKey = state.join(',');
  const states = useMemo(() => (stateKey ? stateKey.split(',') : []), [stateKey]);
  const rows = useMemo(() => filterRuns(all, { q, state: states }), [all, q, states]);
  const reset = useStableCallback(query.reset);
  const set = useStableCallback(query.set);
  const columns = useMemo<ColumnsType<TrackedRun>>(() => {
    const columns: ColumnsType<TrackedRun> = [
      column('session', 'Session', sessionLink, 'left'),
      column('name', 'Run', (run) => (
        <Flex gap={6} align="center" wrap>
          <Button type="link" size="small" style={{ padding: 0 }} onClick={() => open(run)}>
            {run.name}
          </Button>
          {run.from_before_restart && (
            <Tag
              style={{ margin: 0 }}
              title="Values carried over from before the last serve restart"
            >
              before restart
            </Tag>
          )}
        </Flex>
      )),
      column('state', 'State', stateTag),
      column('progress', 'Progress', (run) =>
        run.progress ? (
          <Flex vertical gap={2} style={{ minWidth: 140 }}>
            <RunProgressBar run={run} />
            {run.progress.note && note(run.progress.note, 220)}
          </Flex>
        ) : (
          <UI.EmptyValue />
        ),
      ),
      column('rate', 'Rate', (run) => UI.orEmpty(runsApi.runRate(run))),
      column('eta', 'ETA', (run) => UI.orEmpty(runsApi.formatRunEta(run))),
      column('last_line_ts', 'Last line', (run) =>
        UI.orEmpty(UI.formatTimestamp(run.last_line_ts)),
      ),
      column('outcome', 'Outcome', outcomeCell),
      column('details', 'Log', (run) => (
        <Button size="small" onClick={() => setSelectedId(run.id)}>
          Details
        </Button>
      )),
    ];
    for (const column of columns) column.shouldCellUpdate = (next, prev) => next !== prev;
    return columns;
  }, [open]);
  const toolbar = useMemo(
    () => (
      <UI.FilterBar filtered={query.valueFiltered} onClear={reset}>
        <Input.Search
          aria-label="Search runs"
          placeholder="Session, run, log, outcome, summary"
          allowClear
          value={input}
          onChange={(event) => set({ q: event.target.value })}
          style={{ width: 240 }}
        />
        <UI.FilterField label="State">
          {(id) => (
            <Select<string[]>
              id={id}
              mode="multiple"
              allowClear
              placeholder="All states"
              options={STATE_OPTIONS}
              value={displayedStates}
              onChange={(state) => set({ state })}
              style={{ minWidth: 180 }}
            />
          )}
        </UI.FilterField>
      </UI.FilterBar>
    ),
    [input, displayedStates, set, reset, query.valueFiltered],
  );
  return (
    <>
      <ResourceTable
        title="Tracked runs"
        noun="run"
        rows={rows}
        total={query.isFiltered ? all.length : undefined}
        {...tableStatus(runs)}
        onClear={reset}
        emptyMessage="No tracked runs yet: agents register long jobs with track_run."
        rowKey="id"
        columns={columns}
        toolbar={toolbar}
      />
      {drawer}
      <Drawer
        title={selected ? `${selected.name} (${selected.id})` : ''}
        open={!!selected}
        onClose={() => setSelectedId(null)}
        size="large"
        destroyOnHidden
      >
        {selected && <RunDetails run={selected} />}
      </Drawer>
    </>
  );
}

/** Tracked detached runs across all sessions, polled every 3 s (tracked-runs D4). */
export function RunsPage() {
  const page = useSessionResource<TrackedRun[]>(
    async (signal, previous) => keepEqual(previous, await runsApi.fetchRuns(signal)),
    { intervalMs: RUNS_POLL_MS, timeoutMs: 10000, enabled: usePageActive() },
  );
  const runs = page.resource;
  const counts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const run of runs.data ?? []) counts.set(run.state, (counts.get(run.state) ?? 0) + 1);
    return counts;
  }, [runs.data]);
  const query = UI.useTableQuery({
    defaults: RUNS_TABLE_DEFAULTS,
    url: useTabQueryUrl(),
    validate: RUNS_TABLE_VALIDATE,
  });
  return (
    <>
      <PolledPage {...page} title="Runs" group="resources" />
      <UI.StatGroup label="Runs summary" loading={tableStatus(runs).loading}>
        {runsApi.RUN_STATES.map((state) => {
          const value = runs.data ? (counts.get(state) ?? 0) : undefined;
          const tone = state === 'stalled' ? 'warning' : state === 'failed' ? 'danger' : undefined;
          return (
            <UI.StatCard
              key={state}
              label={state[0].toUpperCase() + state.slice(1)}
              value={value}
              tone={tone && !value ? 'neutral' : tone}
              onClick={() => query.set({ state: [state] })}
            />
          );
        })}
      </UI.StatGroup>
      <RunsTable runs={runs} query={query} />
    </>
  );
}
