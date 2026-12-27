import { memo, useMemo } from 'react';
import { CloseOutlined } from '@ant-design/icons';
import { Button, Checkbox, Flex, Tag, Tooltip, Typography } from 'antd';
import { useAction, useConfirmAction, useNow } from '#board-ui';
import { createSnapshot } from '../../ui/createSnapshot';
import { formatElapsed } from '../sessions/format';
import * as jobs from './model';
import type { ProcessItem } from './model';

// The Processes page and Doing panels share outcomes, even after a job leaves the sample.
const outcomes = createSnapshot({
  stops: new Map<string, { item: ProcessItem; text: string }>(),
  stopErrors: new Map<string, string>(),
  pingErrors: new Map<string, string>(),
  pinged: new Map<string, number>(),
});
const useRowState = outcomes.useValue;
function update(patch: Partial<typeof outcomes.value>) {
  outcomes.set({ ...outcomes.value, ...patch });
}
function without<T>(values: Map<string, T>, key: string) {
  const next = new Map(values);
  next.delete(key);
  return next;
}

function resultText({ outcome, pids }: jobs.StopReply) {
  if (outcome === 'stopped') return 'stopped (docker stop)';
  const what = pids.length > 1 ? ` (${pids.length} processes)` : '';
  return outcome === 'killed'
    ? `killed${what}: SIGTERM was not enough, SIGKILL sent`
    : `stopped${what} by SIGTERM`;
}

export function recordStopResults(items: ProcessItem[], results: jobs.StopManyResult[]) {
  const stops = new Map(outcomes.value.stops);
  const stopErrors = new Map(outcomes.value.stopErrors);
  const failed = new Set<string>();
  items.forEach((item, index) => {
    const result = results[index];
    if (result?.reply) {
      stops.set(item.key, { item, text: resultText(result.reply) });
      stopErrors.delete(item.key);
    } else {
      failed.add(item.key);
      stopErrors.set(item.key, result?.error ?? 'no result');
    }
  });
  update({ stops, stopErrors });
  return failed;
}

export function recordPings(results: jobs.PingResult[]) {
  const pinged = new Map(outcomes.value.pinged);
  const pingErrors = new Map(outcomes.value.pingErrors);
  const refused = new Set<string>();
  const now = Date.now();
  for (const { key, error } of results) {
    if (error === null) {
      pinged.set(key, now);
      pingErrors.delete(key);
    } else {
      refused.add(key);
      pingErrors.set(key, error);
    }
  }
  update({ pinged, pingErrors });
  return refused;
}

const keepAll = () => true;
export function useWithStopped(
  items: ProcessItem[],
  keep: (item: ProcessItem) => boolean = keepAll,
) {
  const { stops } = useRowState();
  return useMemo(() => {
    const listed = new Set(items.map((item) => item.key));
    const gone = new Set<string>();
    const rows = [...items];
    for (const [key, { item }] of stops) {
      if (listed.has(key) || !keep(item)) continue;
      gone.add(key);
      rows.push({ ...item, cpu_pct: null, mem_bytes: 0 });
    }
    return { items: rows, gone };
  }, [items, stops, keep]);
}

type RowProps = {
  item: ProcessItem;
  gone?: boolean;
  refresh?: () => Promise<unknown>;
  checked?: boolean;
  onCheck?: (checked: boolean) => void;
};

const pingKey = (item: ProcessItem) => `ping-process:${item.key}`;
const target = (item: ProcessItem) =>
  item.kind === 'container' ? `container ${jobs.itemLabel(item)}` : `pid ${item.pid}`;

function PingButton({ item, refresh }: RowProps) {
  const now = useNow(1000);
  const local = useRowState().pinged.get(item.key) ?? 0;
  const pinged = Math.max(item.pinged_ts ? Date.parse(item.pinged_ts) : 0, local) || null;
  return (
    <PingAction
      item={item}
      refresh={refresh}
      pinged={pinged}
      disabled={pinged !== null && now < pinged + item.ping_seconds * 1000}
    />
  );
}
const PingAction = memo(function PingAction({
  item,
  refresh,
  pinged,
  disabled,
}: RowProps & { pinged: number | null; disabled: boolean }) {
  const action = useAction();
  const key = pingKey(item);
  const ping = async () => {
    update({ pingErrors: without(outcomes.value.pingErrors, item.key) });
    const outcome = await action.run(key, (signal) => jobs.pingProcesses([item.key], signal), {
      name: 'Ping',
      target: target(item),
      success: null,
      inlineError: true,
      timeoutMs: 30_000,
      refresh,
    });
    if (outcome.status === 'ok') recordPings(outcome.value.results);
  };
  return (
    <Button
      size="small"
      loading={action.pending(key)}
      disabled={disabled}
      aria-label={`Ping ${jobs.itemLabel(item)}`}
      onClick={ping}
    >
      {pinged !== null ? `Pinged ${jobs.formatClock(pinged)}` : 'Ping'}
    </Button>
  );
});

function useStop(item: ProcessItem, refresh: RowProps['refresh']) {
  const confirm = useConfirmAction();
  const key = `stop-process:${item.key}`;
  const stop = async () => {
    confirm.clearError(key);
    update({ stopErrors: without(outcomes.value.stopErrors, item.key) });
    const docker = item.kind === 'container';
    const okText = docker ? 'docker stop' : 'Stop';
    const host = jobs.onHost(item);
    const effect = docker
      ? 'The container gets 10 s to end, then docker kills it.'
      : 'It gets SIGTERM, then SIGKILL after 10 s.';
    const outcome = await confirm.run({
      key,
      title: (
        <>
          {okText} <Typography.Text code>{jobs.itemLabel(item)}</Typography.Text>
          {docker ? host : ` (pid ${item.pid}${host})`}?
        </>
      ),
      effect: <p>{effect}</p>,
      okText,
      name: 'Stop',
      target: target(item) + host,
      danger: true,
      background: true,
      action: (signal) => jobs.stopProcess(item, signal),
      timeoutMs: 30_000,
      success: null,
      refresh,
    });
    if (outcome.status === 'ok') {
      const result = { item, text: resultText(outcome.value) };
      update({ stops: new Map(outcomes.value.stops).set(item.key, result) });
    }
  };
  return { stop, loading: confirm.pending(key), error: confirm.error(key) };
}

const tag = (text: string, color = 'warning') => (
  <Tag color={color} style={{ margin: 0 }}>
    {text}
  </Tag>
);

export function ProcessRow(props: RowProps) {
  return <MemoProcessRow {...props} />;
}
const MemoProcessRow = memo(function MemoProcessRow({
  item,
  gone = false,
  refresh,
  checked,
  onCheck,
}: RowProps) {
  const action = useAction();
  const { stops, stopErrors, pingErrors } = useRowState();
  const { stop, loading, error } = useStop(item, refresh);
  const stopped = stops.get(item.key);
  const stopError = error ?? stopErrors.get(item.key);
  const pingError = pingErrors.get(item.key) ?? action.error(pingKey(item));
  const label = jobs.itemLabel(item);
  const pingable = item.pingable && !gone;
  const docker = item.kind === 'container';
  const id = jobs.itemId(item);
  const age = formatElapsed(item.age_seconds);
  const meta = `${id} · ${age} · ${jobs.loadText(item)}`;
  const command = { className: 'pk-truncate', title: item.command };
  const stopButton = { loading, 'aria-label': `Stop ${label}`, onClick: stop };
  const dismiss = {
    icon: <CloseOutlined />,
    'aria-label': 'Dismiss',
    onClick: () => update({ stops: without(outcomes.value.stops, item.key) }),
  };
  const body = (
    <Flex vertical gap={2} className={gone ? 'pk-text-secondary' : undefined} flex={1}>
      <Flex gap={8} align="center" wrap>
        {docker ? (
          <span {...command} style={{ minWidth: 0 }}>
            <strong>{item.name}</strong> <span className="pk-text-secondary">{item.image}</span>
          </span>
        ) : (
          <Typography.Text code {...command} style={{ minWidth: 0, maxWidth: '100%' }}>
            {item.command}
          </Typography.Text>
        )}
        {item.host && (
          <Tooltip title={item.host}>{tag(jobs.shortHost(item.host), 'processing')}</Tooltip>
        )}
        {item.forgotten && tag(jobs.forgottenText(item.forgotten))}
        {item.no_summary && !gone && tag('no summary')}
      </Flex>
      {gone ? <span>{id}</span> : <span className="pk-text-secondary">{meta}</span>}
      {item.summary && <span>{item.summary}</span>}
      {(item.stoppable || pingable || stopped || stopError || pingError) && (
        <Flex gap={8} align="center" wrap>
          {item.stoppable && !gone && (
            <Button size="small" danger {...stopButton}>
              Stop
            </Button>
          )}
          {pingable && <PingButton item={item} refresh={refresh} />}
          {stopped && (
            <>
              <Typography.Text type="success">{stopped.text}</Typography.Text>
              <Button type="text" size="small" {...dismiss} />
            </>
          )}
          {stopError && !stopped && <Typography.Text type="danger">{stopError}</Typography.Text>}
          {pingError && !gone && <Typography.Text type="danger">{pingError}</Typography.Text>}
        </Flex>
      )}
    </Flex>
  );
  if (!onCheck || gone || !jobs.selectable(item)) return body;
  return (
    <Flex gap={8} align="flex-start">
      <Checkbox
        checked={checked}
        aria-label={`Select ${label}`}
        onChange={(event) => onCheck(event.target.checked)}
      />
      {body}
    </Flex>
  );
});
