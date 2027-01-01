import { PolledPage } from '../../ui/PolledPage';
import { BellOutlined, StopOutlined } from '@ant-design/icons';
import { Alert, Button, Card, Checkbox, Empty, Flex, Pagination, Tag, Typography } from 'antd';
import * as ui from '#board-ui';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { keepEqual } from '../../api/keepEqual';
import { memo, useCallback, useMemo, useState } from 'react';
import { Link, sessionPath } from '../../app/router';
import { usePageActive } from '../../app/tabs';
import { useBoard } from '../sessions/board';
import { formatElapsed } from '../sessions/format';
import * as jobs from './model';
import type { ProcessItem, RemoteHost } from './model';
import { ProcessRow, recordPings, recordStopResults, useWithStopped } from './ProcessRow';

const pingKey = 'ping-selected-processes';
const stopKey = 'stop-selected-processes';
const intervalMs = jobs.PROCESSES_POLL_MS;
const ago = (now: number, time: number) => `${formatElapsed((now - time) / 1000)} ago`;
const memory = (host: RemoteHost | jobs.HostLoad) =>
  `of ${jobs.formatBytes(host.mem_total ?? 0)}, ${jobs.formatBytes(host.mem_free ?? 0)} free`;

function remoteLine(entry: RemoteHost, now: number) {
  const { host, error, error_since, sampled_ts } = entry;
  const name = jobs.shortHost(host);
  if (!entry.this_host && error) {
    const since = error_since ? jobs.formatClock(Date.parse(error_since)) : '?';
    return (
      <Typography.Text key={host} type="warning" title={host}>
        {name}: unreachable since {since} ({error})
      </Typography.Text>
    );
  }
  const cpu = `CPU ${jobs.formatCpu(entry.cpu_pct)} of ${entry.cpus ?? '?'} cores`;
  const ram = `RAM ${jobs.formatBytes(entry.mem_used ?? 0)} ${memory(entry)}`;
  const time = sampled_ts ? ` · sampled ${ago(now, Date.parse(sampled_ts))}` : '';
  return (
    <span key={host} title={host}>
      {name}: {entry.this_host ? 'this host' : `${cpu} · ${ram}${time}`}
    </span>
  );
}

function confirmLine(item: ProcessItem) {
  const id = jobs.itemId(item);
  return <li key={item.key}>{`${jobs.itemLabel(item)} (${id}${jobs.onHost(item)})`}</li>;
}

function StopList({ items }: { items: ProcessItem[] }) {
  return (
    <>
      {jobs.groupItems(items).map(({ key, session, items }) => (
        <div key={key}>
          <strong>{session}</strong>
          <ul style={{ margin: 0 }}>{items.map(confirmLine)}</ul>
        </div>
      ))}
      <p>Processes get SIGTERM, then SIGKILL after 10 s; containers get docker stop.</p>
    </>
  );
}

function summary(total: number, failed: number, done: string, error: string) {
  return `${total - failed} ${done}` + (failed ? `, ${failed} ${error}` : '');
}
const keyOf = (item: ProcessItem) => item.key;

const emptyItems: ProcessItem[] = [];
const pageSize = 25;
type Check = (keys: string[], value: boolean) => void;
const SelectableJob = memo(function SelectableJob({
  item,
  check,
  ...props
}: {
  item: ProcessItem;
  check: Check;
  checked: boolean;
  gone: boolean;
  refresh: () => Promise<unknown>;
}) {
  const onCheck = useCallback((value: boolean) => check([item.key], value), [check, item.key]);
  return <ProcessRow item={item} onCheck={onCheck} {...props} />;
});

export function ProcessesPage() {
  const page = useSessionResource<jobs.Processes>(
    async (signal, previous) => keepEqual(previous, await jobs.fetchProcesses(signal)),
    { intervalMs, timeoutMs: 10000, enabled: usePageActive() },
  );

  const now = ui.useNow(intervalMs);
  const { board } = useBoard();
  const { resource, polling } = page;
  const refresh = useRefresh(polling);
  const { data } = resource;
  const { host, sampled_ts, remote = [], forgotten, docker_error } = data ?? {};
  const sampled = sampled_ts ? Date.parse(sampled_ts) : null;
  const { items, gone } = useWithStopped(data?.items ?? emptyItems);
  const [requested, setPage] = useState(1);
  const { groups, total } = useMemo(() => {
    let total = 0;
    const groups = jobs.groupItems(items).map((group) => {
      const start = total;
      total += group.items.length;
      return { ...group, start };
    });
    return { groups, total };
  }, [items]);
  const currentPage = Math.min(requested, Math.max(1, Math.ceil(total / pageSize)));
  const offset = (currentPage - 1) * pageSize;
  const sessions = board.data?.sessions;
  const [checked, setChecked] = useState(() => new Set<string>());
  const check = useCallback((keys: string[], value: boolean) => {
    setChecked((current) => {
      if (value) return new Set([...current, ...keys]);
      const next = new Set(current);
      keys.forEach((key) => next.delete(key));
      return next;
    });
  }, []);
  const cards = useMemo(
    () =>
      groups.map(({ key, session, items, cpu_pct, mem_bytes, start }) => {
        if (start >= offset + pageSize || start + items.length <= offset) return null;
        // The card's totals and Select all still cover the whole session across pages.
        const visible = items.slice(Math.max(0, offset - start), offset + pageSize - start);
        const current = sessions?.[session];
        const forgotten = (reason: jobs.Forgotten) =>
          items.some((item) => item.forgotten === reason);
        const mark =
          forgotten('off_board') || (sessions && !current)
            ? 'off the board'
            : forgotten('stopped') || current?.running === false
              ? 'stopped'
              : null;
        const keys = items
          .filter((item) => jobs.selectable(item) && !gone.has(item.key))
          .map(keyOf);
        const count = keys.filter((key) => checked.has(key)).length;
        const title = (
          <Flex gap={8} align="center" wrap>
            {keys.length > 0 && (
              <Checkbox
                checked={count === keys.length}
                indeterminate={count > 0 && count < keys.length}
                aria-label={`Select all jobs of ${session}`}
                onChange={(event) => check(keys, event.target.checked)}
              />
            )}
            {current ? <Link to={sessionPath(session)}>{session}</Link> : <span>{session}</span>}
            {mark && (
              <Tag color="warning" style={{ margin: 0 }}>
                {mark}
              </Tag>
            )}
          </Flex>
        );
        const extra = (
          <span className="pk-text-secondary">{jobs.loadText({ cpu_pct, mem_bytes })}</span>
        );
        return (
          <Card key={key} size="small" title={title} extra={extra}>
            <Flex vertical gap={12}>
              {visible.map((item) => (
                <SelectableJob
                  key={item.key}
                  item={item}
                  gone={gone.has(item.key)}
                  refresh={refresh}
                  checked={checked.has(item.key)}
                  check={check}
                />
              ))}
            </Flex>
          </Card>
        );
      }),
    [groups, offset, sessions, gone, checked, refresh, check],
  );

  // Keep missing keys checked, but only act on jobs still present in the sample.
  const { toPing, toStop } = useMemo(() => {
    const chosen = (data?.items ?? []).filter((item) => checked.has(item.key));
    const toPing = chosen.filter((item) => item.pingable).map(keyOf);
    const toStop = chosen.filter((item) => item.stoppable);
    return { toPing, toStop };
  }, [data?.items, checked]);
  const action = ui.useAction();
  const confirm = ui.useConfirmAction();
  const common = { target: 'the selected jobs', refresh };
  const keepFailed = (keys: string[], failed: Set<string>) => {
    const done = keys.filter((key) => !failed.has(key));
    check(done, false);
  };
  const pingSelected = async () => {
    const outcome = await action.run(pingKey, (signal) => jobs.pingProcesses(toPing, signal), {
      ...common,
      name: 'Ping',
      timeoutMs: 30_000,
      success: ({ results }) => {
        const refused = results.filter((r) => r.error !== null).length;
        return summary(results.length, refused, 'pinged', 'refused');
      },
    });
    if (outcome.status === 'ok') keepFailed(toPing, recordPings(outcome.value.results));
  };

  const stopSelected = async () => {
    const outcome = await confirm.run({
      ...common,
      key: stopKey,
      title: `Stop ${toStop.length} ${toStop.length === 1 ? 'job' : 'jobs'}?`,
      effect: <StopList items={toStop} />,
      okText: 'Stop jobs',
      name: 'Stop',
      danger: true,
      background: true,
      timeoutMs: 60_000,
      action: async (signal) => {
        const { results } = await jobs.stopMany(toStop, signal);
        return { results, failed: recordStopResults(toStop, results) };
      },
      success: ({ results, failed }) => summary(results.length, failed.size, 'stopped', 'failed'),
    });
    if (outcome.status === 'ok') keepFailed(toStop.map(keyOf), outcome.value.failed);
  };

  function selectedButton(verb: 'Ping' | 'Stop') {
    const [count, loading, onClick] =
      verb === 'Stop'
        ? ([toStop.length, confirm.pending(stopKey), stopSelected] as const)
        : ([toPing.length, action.pending(pingKey), pingSelected] as const);
    const danger = verb === 'Stop';
    const icon = danger ? <StopOutlined /> : <BellOutlined />;
    const disabled = !count && !(danger && loading);
    return (
      <Button {...{ icon, loading, disabled, onClick }} danger={danger || undefined}>
        {verb} selected ({count})
      </Button>
    );
  }
  const actions = (
    <>
      {selectedButton('Ping')}
      {selectedButton('Stop')}
    </>
  );
  const cpu = host ? jobs.formatCpu(host.cpu_pct) : null;
  const ram = host ? jobs.formatBytes(host.mem_used) : null;
  const sampleAge = sampled ? ago(now, sampled) : null;
  const capacity = host ? `of ${host.cpus * 100}% (${host.cpus} cores)` : undefined;
  const timestamp = sampled_ts ? (ui.formatTimestamp(sampled_ts) ?? undefined) : undefined;
  const tone = forgotten ? 'warning' : 'neutral';
  const warning = `Containers are not listed: ${docker_error}`;
  const empty = !sampled_ts ? 'Waiting for the first sample' : 'No jobs and no heavy processes';
  return (
    <>
      <PolledPage {...page} title="Processes" group="resources" beforeStatus={actions} />
      <ui.StatGroup label="Host load" loading={resource.loading && !data}>
        <ui.StatCard label="CPU" value={cpu} caption={capacity} />
        <ui.StatCard label="RAM used" value={ram} caption={host ? memory(host) : undefined} />
        <ui.StatCard label="Forgotten jobs" value={forgotten ?? null} tone={tone} />
        <ui.StatCard label="Sampled" value={sampleAge} caption={timestamp} />
      </ui.StatGroup>
      {remote.length > 0 && (
        <Flex vertical gap={2} className="pk-text-secondary" style={{ marginBottom: 16 }}>
          {remote.map((entry) => remoteLine(entry, now))}
        </Flex>
      )}
      {docker_error && (
        <Alert type="warning" showIcon title={warning} style={{ marginBottom: 16 }} />
      )}
      {data && (!sampled_ts || !groups.length) ? (
        <Empty description={empty} />
      ) : (
        <Flex vertical gap={12}>
          {cards}
          {total > pageSize && (
            <Pagination
              current={currentPage}
              pageSize={pageSize}
              total={total}
              showSizeChanger={false}
              responsive
              onChange={setPage}
            />
          )}
        </Flex>
      )}
    </>
  );
}
