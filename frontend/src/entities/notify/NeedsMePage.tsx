import { ReloadOutlined } from '@ant-design/icons';
import { Button, Empty, Flex, Switch, Tag } from 'antd';
import { formatTimestamp, PageHeading, ResourceStatus, useAction } from '#board-ui';
import type React from 'react';
import { useCallback, useMemo, useState, useSyncExternalStore } from 'react';
import { keepEqual } from '../../api/keepEqual';
import { Link, sessionPath } from '../../app/router';
import { usePageActive, useTabQueryUrl } from '../../app/tabs';
import { useRunLog } from '../runs/RunLog';
import { useBoard } from '../sessions/board';
import { RunProgressBar, RunStateTag } from '../sessions/cells';
import * as runsApi from '../sessions/model';
import type { TrackedRun } from '../sessions/model';
import { useSessionResource } from '../sessions/useSessionResource';
import * as model from './model';
import {
  NEEDS_ME_FILTER_LABELS,
  NEEDS_ME_FILTERS,
  parseNeedsMeFilter,
  selectNeedsMe,
  type NeedsMeFilter,
  type NeedsMeSectionId,
} from './needsMe';
import { AlertView } from './NotifyDrawer';
import { useNotify } from './NotifyProvider';
import { telegramActions } from './telegramOps';

const RUNS_POLL_MS = 3000;

const EMPTY_ACTIVE: Record<NeedsMeFilter, string> = {
  all: 'Nothing needs you right now.',
  questions: 'No open questions or approvals.',
  agent_alerts: 'No unread agent alerts.',
  runs: 'No active tracked runs.',
  alerts: 'No unread alerts.',
};

const EMPTY_ALL: Record<NeedsMeFilter, string> = {
  all: 'No items to show.',
  questions: 'No questions or approvals.',
  agent_alerts: 'No agent alerts.',
  runs: 'No tracked runs.',
  alerts: 'No alerts.',
};

function EmptyScope({
  filter,
  showHandled,
  handledCount,
  onShowHandled,
}: {
  filter: NeedsMeFilter;
  showHandled: boolean;
  handledCount: number;
  onShowHandled: () => void;
}) {
  const description = showHandled ? EMPTY_ALL[filter] : EMPTY_ACTIVE[filter];
  return (
    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={description}>
      {!showHandled && handledCount > 0 && (
        <Button onClick={onShowHandled}>Show handled items</Button>
      )}
    </Empty>
  );
}

function TelegramRequestCard({
  request,
  act,
  onRefresh,
}: {
  request: model.TelegramRequest;
  act: ReturnType<typeof useAction>;
  onRefresh: () => Promise<unknown>;
}) {
  return (
    <div className="flotilla-needs-me-card">
      <Flex vertical gap={8}>
        <Flex gap={8} align="center" wrap>
          <Tag color="blue">TELEGRAM</Tag>
          <strong>{model.telegramName(request)}</strong>
          <span>wants to control the Telegram forum bot</span>
          {request.ts && <span className="pk-text-secondary">{formatTimestamp(request.ts)}</span>}
        </Flex>
        {telegramActions(act, request, onRefresh)}
      </Flex>
    </div>
  );
}

function TrackedRunCard({
  run,
  onOpenLog,
}: {
  run: TrackedRun;
  onOpenLog: (run: TrackedRun) => void;
}) {
  const live = runsApi.isLiveRun(run);
  const rate = live ? runsApi.runRate(run) : null;
  const eta = live ? runsApi.formatRunEta(run) : null;
  const pauseText = run.state === 'paused' ? runsApi.formatRunPause(run) : null;
  const note = run.progress?.note?.trim() || null;
  const finalSummary = runsApi.formatRunFinalSummary(run.summary ?? run.progress?.summary);
  return (
    <div
      className={
        live ? 'flotilla-needs-me-card' : 'flotilla-needs-me-card flotilla-needs-me-card--handled'
      }
    >
      <Flex vertical gap={8}>
        <Flex gap={8} align="center" justify="space-between" wrap>
          <Flex gap={8} align="center" wrap>
            <RunStateTag state={run.state} />
            <Button
              type="link"
              size="small"
              className="flotilla-needs-me-run-name"
              onClick={() => onOpenLog(run)}
            >
              {run.name}
            </Button>
            {run.oom_killed && <Tag color="error">OOM-killed</Tag>}
            {run.from_before_restart && (
              <Tag title="Values carried over from before the last serve restart">
                before restart
              </Tag>
            )}
            {run.session && <Link to={sessionPath(run.session)}>{run.session}</Link>}
            {run.started_ts && (
              <span className="pk-text-secondary">{formatTimestamp(run.started_ts)}</span>
            )}
          </Flex>
          <Button size="small" onClick={() => onOpenLog(run)}>
            View log
          </Button>
        </Flex>
        {run.progress && <RunProgressBar run={run} />}
        {(rate || eta || pauseText) && (
          <Flex gap={12} align="center" wrap className="pk-text-secondary">
            {rate && <span>{rate}</span>}
            {eta && <span>ETA {eta}</span>}
            {pauseText && <span>{pauseText}</span>}
          </Flex>
        )}
        {note && <div className="pk-text-secondary pk-break">{note}</div>}
        {(run.outcome || finalSummary) && (
          <Flex vertical gap={2}>
            {run.outcome && <div className="pk-break">{run.outcome}</div>}
            {finalSummary && <div className="pk-text-secondary pk-break">{finalSummary}</div>}
          </Flex>
        )}
      </Flex>
    </div>
  );
}

/** Top-level Needs me page showing inline interactive alerts, agent alerts, tracked runs, and alerts. */
export function NeedsMePage(): React.ReactElement {
  const { alerts, telegram, refreshAlerts, refreshTelegram } = useNotify();
  const { board, refresh: refreshBoard } = useBoard();
  const act = useAction();
  const active = usePageActive();
  const runsPage = useSessionResource<TrackedRun[]>(
    async (signal, previous) => keepEqual(previous, await runsApi.fetchRuns(signal)),
    { intervalMs: RUNS_POLL_MS, timeoutMs: 10_000, enabled: active },
  );
  const runsResource = runsPage.resource;
  const runs = useMemo(() => runsResource.data ?? [], [runsResource.data]);
  const { open: openRunLog, drawer: runLogDrawer } = useRunLog(runs);

  const queryUrl = useTabQueryUrl();
  const readSearch = useCallback(() => queryUrl.read().toString(), [queryUrl]);
  const search = useSyncExternalStore(queryUrl.subscribe, readSearch, readSearch);
  const params = useMemo(() => new URLSearchParams(search), [search]);
  const filter = parseNeedsMeFilter(params.get('filter'));
  const showHandled = params.get('handled') === '1';

  const updateQuery = useCallback(
    (next: { filter?: NeedsMeFilter; showHandled?: boolean }) => {
      const updated = new URLSearchParams(queryUrl.read());
      const nextFilter = next.filter ?? parseNeedsMeFilter(updated.get('filter'));
      const nextHandled = next.showHandled ?? updated.get('handled') === '1';
      if (nextFilter === 'all') updated.delete('filter');
      else updated.set('filter', nextFilter);
      if (nextHandled) updated.set('handled', '1');
      else updated.delete('handled');
      queryUrl.write(updated);
    },
    [queryUrl],
  );

  const pendingTelegram = useMemo(() => telegram.data?.pending ?? [], [telegram.data?.pending]);
  const selection = useMemo(
    () => selectNeedsMe(alerts, pendingTelegram, runs, { filter, showHandled }),
    [alerts, pendingTelegram, runs, filter, showHandled],
  );

  const sessionsMap = useMemo(() => board.data?.sessions ?? {}, [board.data?.sessions]);
  const sessionNames = useMemo(() => new Set(Object.keys(sessionsMap)), [sessionsMap]);

  const [refreshing, setRefreshing] = useState(false);
  const handleRefresh = () => {
    setRefreshing(true);
    void Promise.allSettled([
      refreshAlerts(),
      refreshTelegram(),
      runsPage.polling.refresh(),
      refreshBoard(),
    ]).finally(() => setRefreshing(false));
  };

  const allSeen = alerts.every((alert) => alert.seen);
  const markReadAction = (alert: model.UserAlert) => {
    if (alert.seen) return undefined;
    const key = `alert-seen:${alert.id}`;
    return (
      <Button
        size="small"
        loading={act.pending(key)}
        onClick={() =>
          void act.run(key, (signal) => model.markAlertSeen(alert.id, signal), {
            name: 'Mark alert read',
            success: null,
            refresh: refreshAlerts,
          })
        }
      >
        Mark read
      </Button>
    );
  };

  const renderAlertCard = (alert: model.UserAlert) => {
    const session = alert.session ? (sessionsMap[alert.session] ?? null) : null;
    const handled = !model.alertNeedsMe(alert);
    return (
      <div
        key={alert.id}
        className={
          handled
            ? 'flotilla-needs-me-card flotilla-needs-me-card--handled'
            : 'flotilla-needs-me-card'
        }
      >
        <AlertView
          alert={alert}
          session={session}
          sessions={sessionNames}
          action={markReadAction(alert)}
          inlineCard
        />
      </div>
    );
  };

  const sectionsToRender: NeedsMeSectionId[] =
    filter === 'all'
      ? NEEDS_ME_FILTERS.filter(
          (id): id is NeedsMeSectionId =>
            id !== 'all' &&
            (selection.visibleSections.includes(id) ||
              (id === 'runs' && Boolean(runsResource.error))),
        )
      : selection.visibleSections;

  const actions = (
    <Flex gap={12} align="center" wrap className="flotilla-needs-me-actions">
      <Button
        disabled={allSeen}
        loading={act.pending('alert-seen-all')}
        onClick={() =>
          void act.run('alert-seen-all', model.markAllAlertsSeen, {
            name: 'Mark all alerts read',
            success: null,
            refresh: refreshAlerts,
          })
        }
      >
        Mark all read
      </Button>
      <Flex gap={6} align="center">
        <Switch
          size="small"
          aria-label="Show handled"
          checked={showHandled}
          onChange={(checked) => updateQuery({ showHandled: checked })}
        />
        <span>Show handled</span>
      </Flex>
      <Button
        icon={<ReloadOutlined />}
        loading={refreshing || runsPage.polling.running}
        onClick={handleRefresh}
      >
        Refresh
      </Button>
    </Flex>
  );

  const renderSection = (sectionId: NeedsMeSectionId) => {
    const count = selection.counts[sectionId];
    const heading = NEEDS_ME_FILTER_LABELS[sectionId];
    const onShowHandled = () => updateQuery({ showHandled: true });

    let content: React.ReactNode;
    if (sectionId === 'questions') {
      const empty = selection.pendingTelegram.length === 0 && selection.questions.length === 0;
      content = empty ? (
        <EmptyScope
          filter="questions"
          showHandled={showHandled}
          handledCount={selection.handledCounts.questions}
          onShowHandled={onShowHandled}
        />
      ) : (
        <div className="flotilla-needs-me-list">
          {selection.pendingTelegram.map((request) => (
            <TelegramRequestCard
              key={request.request_id}
              request={request}
              act={act}
              onRefresh={refreshTelegram}
            />
          ))}
          {selection.questions.map(renderAlertCard)}
        </div>
      );
    } else if (sectionId === 'agent_alerts') {
      content =
        selection.agentAlerts.length === 0 ? (
          <EmptyScope
            filter="agent_alerts"
            showHandled={showHandled}
            handledCount={selection.handledCounts.agent_alerts}
            onShowHandled={onShowHandled}
          />
        ) : (
          <div className="flotilla-needs-me-list">{selection.agentAlerts.map(renderAlertCard)}</div>
        );
    } else if (sectionId === 'runs') {
      content = (
        <div className="flotilla-needs-me-list">
          <ResourceStatus
            resource={runsResource}
            what="tracked runs"
            onRetry={runsPage.polling.refresh}
          />
          {selection.runs.length === 0 && !runsResource.error ? (
            <EmptyScope
              filter="runs"
              showHandled={showHandled}
              handledCount={selection.handledCounts.runs}
              onShowHandled={onShowHandled}
            />
          ) : (
            selection.runs.map((run) => (
              <TrackedRunCard key={run.id} run={run} onOpenLog={openRunLog} />
            ))
          )}
        </div>
      );
    } else {
      content =
        selection.alerts.length === 0 ? (
          <EmptyScope
            filter="alerts"
            showHandled={showHandled}
            handledCount={selection.handledCounts.alerts}
            onShowHandled={onShowHandled}
          />
        ) : (
          <div className="flotilla-needs-me-list">{selection.alerts.map(renderAlertCard)}</div>
        );
    }

    return (
      <section key={sectionId} aria-label={heading} className="flotilla-needs-me-section">
        <h2 className="flotilla-needs-me-section-title">
          {count > 0 ? `${heading} (${count})` : heading}
        </h2>
        {content}
      </section>
    );
  };

  return (
    <div className="flotilla-needs-me">
      <PageHeading actions={actions}>
        <h1>Needs me</h1>
      </PageHeading>
      <div role="toolbar" aria-label="Filter items" className="flotilla-needs-me-filters">
        {NEEDS_ME_FILTERS.map((key) => {
          const count = selection.counts[key];
          const selected = filter === key;
          const label = NEEDS_ME_FILTER_LABELS[key];
          return (
            <button
              key={key}
              type="button"
              className={
                selected
                  ? 'flotilla-needs-me-pill flotilla-needs-me-pill--active'
                  : 'flotilla-needs-me-pill'
              }
              aria-pressed={selected}
              onClick={() => updateQuery({ filter: key })}
            >
              {count > 0 ? `${label} (${count})` : label}
            </button>
          );
        })}
      </div>
      {sectionsToRender.length === 0 ? (
        <EmptyScope
          filter="all"
          showHandled={showHandled}
          handledCount={selection.handledCounts.all}
          onShowHandled={() => updateQuery({ showHandled: true })}
        />
      ) : (
        sectionsToRender.map(renderSection)
      )}
      {runLogDrawer}
    </div>
  );
}
