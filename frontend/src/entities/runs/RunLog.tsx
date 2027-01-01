import { usePolledResource } from '../../ui/PolledPage';
import { App, Button, Descriptions, Drawer, Flex, Input } from 'antd';
import { formatTimestamp, useConfirmAction, useNow } from '#board-ui';
import {
  memo,
  useMemo,
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { getJSON, postJSON } from '../../api/http';
import { usePageActive } from '../../app/tabs';
import { copyText } from '../../ui/copyText';
import { formatElapsed } from '../sessions/format';
import type { StopReply } from '../processes/model';
import { isLiveRun, type TrackedRun } from '../sessions/model';

type LogWindow = { text: string; truncated: boolean };

/** Keep the viewer open when a completed run leaves Doing's active list. */
export function useRunLog(runs: TrackedRun[]) {
  const [selected, open] = useState<TrackedRun | null>(null);
  const current = useMemo(
    () => selected && runs.find((run) => run.id === selected.id),
    [runs, selected],
  );
  const close = useCallback(() => open(null), []);
  return {
    open,
    drawer: selected && (
      <RunLog
        key={selected.id + (current ?? selected).started_ts}
        run={current ?? selected}
        listed={!!current}
        close={close}
      />
    ),
  };
}

function Elapsed({ start }: { start: number }) {
  return formatElapsed((useNow() - start) / 1000);
}

/** Follow a bounded snapshot until the reader scrolls away from the bottom. */
const RunLog = memo(function RunLog({
  run,
  listed,
  close,
}: {
  run: TrackedRun;
  listed: boolean;
  close: () => void;
}) {
  const [query, setQuery] = useState('');
  const [outcome, setOutcome] = useState<string | null>(null);
  const viewport = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  const confirm = useConfirmAction();
  const { message } = App.useApp();
  const live = listed && isLiveRun(run);
  const start = Date.parse(run.started_ts);
  const elapsed = (Date.parse(run.ended_ts ?? '') - start) / 1000;
  const path = '/api/runs/' + encodeURIComponent(run.id);
  const key = 'run-stop-' + run.id + '-' + run.started_ts;
  const { resource: log } = usePolledResource(
    (signal) => getJSON<LogWindow>(path + '/log', signal),
    2000,
    usePageActive(),
  );
  const needle = query.toLowerCase();
  const text = log.data?.text ?? '';
  const shown = useMemo(
    () =>
      needle
        ? text
            .split('\n')
            .filter((line) => line.toLowerCase().includes(needle))
            .join('\n')
        : text,
    [needle, text],
  );
  useLayoutEffect(() => {
    const node = viewport.current;
    if (node && follow.current) node.scrollTop = node.scrollHeight;
  }, [shown, log.error]);

  async function stop() {
    const { started_ts, pid, pid_start } = run;
    const result = await confirm.run({
      key,
      name: 'Stop',
      target: run.name,
      title: 'Stop ' + run.name + ' (PID ' + pid + ')?',
      effect:
        'The process tree gets SIGTERM, then survivors get SIGKILL after the Processes grace period (10 s by default).',
      danger: true,
      okText: 'Stop',
      background: true,
      timeoutMs: 30_000,
      action: (signal) =>
        postJSON<StopReply>(path + '/stop', { started_ts, pid, pid_start }, signal),
      success: null,
    });
    if (result.status === 'ok') setOutcome(result.value.outcome);
  }

  async function copy() {
    if (await copyText(run.log)) void message.success('Log path copied');
    else void message.error('Could not copy log path');
  }
  const logPath = (
    <Flex gap={4} wrap>
      <span className="pk-mono pk-break">{run.log}</span>
      <Button type="link" size="small" aria-label="Copy log path" onClick={copy}>
        Copy
      </Button>
    </Flex>
  );
  const item = (key: string, label: string, children: ReactNode, span?: 'filled') => ({
    key,
    label,
    children,
    span,
  });
  const items = [
    item('path', 'Log path', logPath, 'filled'),
    item('started', 'Started', formatTimestamp(run.started_ts)),
    item(
      'elapsed',
      'Elapsed',
      live && Number.isFinite(start) ? (
        <Elapsed start={start} />
      ) : Number.isFinite(elapsed) ? (
        formatElapsed(elapsed)
      ) : undefined,
    ),
    item('pid', 'PID', run.pid),
    item('stall', 'Stall timeout', formatElapsed(run.stall_minutes * 60)),
    item('note', 'Note', run.progress?.note, 'filled'),
  ].filter(({ children }) => children != null);
  const extra = live && run.pid != null && run.pid_start != null && (
    <Button danger loading={confirm.pending(key)} disabled={!!outcome} onClick={stop}>
      Stop
    </Button>
  );
  return (
    <Drawer open title={run.name + ' · Log'} size="large" onClose={close} extra={extra}>
      <Flex vertical gap={12}>
        <Descriptions size="small" column={{ xs: 1, sm: 2 }} items={items} />
        <Input
          aria-label="Search log"
          placeholder="Search log"
          allowClear
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        {outcome && <span role="status">{outcome}</span>}
        {log.error ? (
          <span role="alert">{log.error}</span>
        ) : !log.data ? (
          'Loading log…'
        ) : (
          <>
            {log.data.truncated && (
              <span className="pk-text-secondary">Log truncated to the last 64 KiB</span>
            )}
            <pre
              ref={viewport}
              style={{
                maxHeight: '65dvh',
                overflow: 'auto',
                whiteSpace: 'pre-wrap',
                overflowWrap: 'anywhere',
              }}
              onScroll={({ currentTarget: node }) => {
                follow.current = node.scrollHeight - node.clientHeight - node.scrollTop < 4;
              }}
            >
              {shown}
            </pre>
          </>
        )}
      </Flex>
    </Drawer>
  );
});
