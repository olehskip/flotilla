import { useAction, useNow, useResource } from '#board-ui';
import * as Ant from 'antd';
import { useEffect, useId, useState, type ReactNode } from 'react';
import { formatElapsed } from './format';
import * as api from './model';
import { modalLock, SNAPSHOT_TIMEOUT_MS } from './operations';

const { Text } = Ant.Typography;
export const switchAgentKey = (name: string) => `switch-agent:${name}`;

const switchPhase = {
  stopping: 'Stopping the current agent',
  handoff: 'Preparing the handoff',
  starting: 'Starting the new agent',
  resuming: 'Resuming the previous agent',
};

function Packet({ name }: { name: string }) {
  const { data: packet, error, load } = useResource<api.HandoffStatePacket>();
  useEffect(() => {
    void load(async (signal) => {
      try {
        return await api.fetchHandoffPacket(name, signal);
      } catch (err) {
        throw new Error(
          err instanceof Error ? err.message : 'Could not load verified state packet',
        );
      }
    });
  }, [name, load]);
  if (!packet && error !== null) return error ? <Text type="secondary">{error}</Text> : null;
  if (!packet)
    return (
      <Ant.Flex gap={8} align="center">
        <Ant.Spin size="small" />
        <Text type="secondary">Loading verified state packet…</Text>
      </Ant.Flex>
    );
  const { git, cards, tasks, starred_files, workspaces } = packet;
  const facts = workspaces.reduce((sum, ws) => sum + ws.facts.length, 0);
  const style = { whiteSpace: 'pre-wrap', margin: 0, maxHeight: 240, overflow: 'auto' } as const;
  const preview = (
    <pre className="pk-mono" style={style}>
      {packet.formatted || 'Empty state packet.'}
    </pre>
  );
  const item = { key: 'preview', label: 'Preview verified state packet', children: preview };
  return (
    <Ant.Flex vertical gap={6}>
      <Ant.Flex gap={6} wrap>
        {git ? (
          <Ant.Tag className="pk-mono">
            {git.branch}
            {git.is_worktree ? ' (worktree)' : ''} · {git.status.length + git.status_truncated}{' '}
            dirty
          </Ant.Tag>
        ) : (
          <Ant.Tag>No git repo</Ant.Tag>
        )}
        <Ant.Tag>{cards.length} open cards</Ant.Tag>
        <Ant.Tag>{tasks.length} open tasks</Ant.Tag>
        <Ant.Tag>{starred_files.length} starred files</Ant.Tag>
        <Ant.Tag>{facts} workspace facts</Ant.Tag>
      </Ant.Flex>
      <Ant.Collapse size="small" items={[item]} />
    </Ant.Flex>
  );
}

type Timing = { progress: api.SessionRow['switch_progress']; submittedAt: number };
function Progress({ progress, submittedAt }: Timing) {
  const elapsed = (useNow() - (progress ? Date.parse(progress.started) : submittedAt)) / 1000;
  return (
    <div>
      <Text role="status">{progress ? switchPhase[progress.phase] : 'Requesting switch'}</Text>
      {' · '}
      <span>{formatElapsed(elapsed)}</span>
      {progress?.reason && (
        <div>
          <Text type="warning">{progress.reason}</Text>
        </div>
      )}
    </div>
  );
}

const defaults = { model: '', prompt: '', include: true, interrupt: false };
type Choice<D = api.AnyDriver> = { driver?: D; model: string; effort?: api.Effort };
type ChildForm = {
  key: string;
  open: boolean;
  invalid: boolean;
  input: api.NewChildAgentInput;
  draft: Choice<api.Driver> & { driver: api.Driver; fork_from?: string };
  change: (patch: Partial<Choice<api.Driver>>) => void;
  onCreated?: (created: api.CreatedChildAgent) => void;
  before: ReactNode;
  after: (submit: () => void) => ReactNode;
};

export function SwitchAgentDialog(props: {
  session: api.SessionRow;
  child?: ChildForm;
  fromDriver?: string;
  driverModels: api.Board['driver_models'];
  driverCapabilities?: api.Board['driver_capabilities'];
  sessions: api.Board['sessions'] | undefined;
  refresh: () => Promise<unknown>;
  onClose: () => void;
}) {
  const { session, sessions, child, refresh, onClose } = props;
  const { driverCapabilities: capabilities, driverModels, fromDriver } = props;
  const act = useAction();
  const prefix = useId();
  const { name, running, reloading } = session;
  const key = child?.key ?? switchAgentKey(name);
  const clear = () => act.clearError(key);
  const pending = act.pending(key);
  const error = act.error(key);
  const [selection, setSelection] = useState<Choice & typeof defaults>(defaults);
  const { prompt, interrupt, include } = selection;
  const [hint, setHint] = useState('');
  const [submittedAt, setSubmittedAt] = useState(0);
  const choice = child?.draft ?? selection;
  const { driver, model, effort } = choice;
  const busy = session.status === 'busy';
  const source = fromDriver ?? session.driver;
  const limited = !!capabilities && Object.keys(capabilities).length > 0;
  const drivers: readonly api.AnyDriver[] = child
    ? ['antigravity', 'claude', 'codex']
    : api.ALL_DRIVERS.filter((d) => d !== source && (!limited || Object.hasOwn(capabilities, d)));
  const catalog = driver ? driverModels?.[driver] : undefined;
  const supports = (cap: 'set_effort' | 'set_model') =>
    driver !== undefined &&
    (capabilities?.[driver]?.[cap] ??
      Object.values(sessions ?? {}).some((row) => row.driver === driver && api.can(row, cap)));
  const hasModel = !!child || supports('set_model');
  const hasEffort = supports('set_effort');
  const stopped = !running || !!reloading;
  const allowed = child
    ? !child.invalid && !pending
    : driver && driver !== source && !stopped && (!busy || interrupt);
  const close = () => {
    clear();
    onClose();
  };
  const common = { target: name, refresh, inlineError: true };

  async function submit(quick?: api.AnyDriver) {
    if (quick ? pending || stopped : !allowed) return;
    const level = hasEffort && effort ? { effort } : {};
    const modelName = quick || !hasModel ? '' : model.trim();
    if (child) {
      const input = { ...child.input, model: modelName || null, ...level };
      const result = await act.run(key, (signal) => api.createChildAgent(name, input, signal), {
        ...common,
        name: 'Create agent in',
        timeoutMs: input.worktree ? 90000 : 30000,
        success: (created) => `Started agent ${created.title || created.name}`,
      });
      if (result.status === 'ok') {
        onClose();
        child.onCreated?.(result.value);
      }
      return;
    }
    const target = quick ?? driver;
    if (!target) return;
    if (quick && busy && !interrupt) {
      change({ driver: quick, model: '', effort: undefined });
      setHint(
        `${name} is busy. Check "Interrupt the current turn" below to hand off to ${api.driverName(quick)}.`,
      );
      return;
    }
    if (quick) setSelection({ ...selection, driver: quick });
    setHint('');
    setSubmittedAt(Date.now());
    const input = {
      driver: target,
      from_driver: source,
      ...((quick || !include) && { include_state_packet: include }),
      ...(modelName && { model: modelName }),
      ...(!quick && level),
      ...(!quick && prompt.trim() && { prompt }),
      ...(busy && interrupt && { interrupt: true }),
    };
    const result = await act.run(key, (signal) => api.switchAgent(name, input, signal), {
      ...common,
      name: 'Switch agent for',
      timeoutMs: SNAPSHOT_TIMEOUT_MS,
      success: `${name} switched to ${api.driverName(target)}`,
    });
    if (result.status === 'ok') close();
  }

  function change(patch: Partial<typeof selection>) {
    if (child) return child.change(patch as Partial<Choice<api.Driver>>);
    if (patch.driver || patch.interrupt) setHint('');
    setSelection((prev) => ({ ...prev, ...patch }));
    clear();
  }
  const id = (field: string) => `${prefix}-${field}`;
  const item = (field: string, label: string, flex: string) => ({
    label,
    htmlFor: id(field),
    style: child ? { flex, marginBottom: 0 } : undefined,
    required: field === 'driver' && !child ? true : undefined,
  });
  const options: { value: string; label?: string }[] | undefined =
    api.driverModelOptions(catalog) ??
    (child ? api.MODEL_SUGGESTIONS[child.draft.driver] : undefined);
  const control = <K extends keyof Choice>(field: K) => ({
    id: id(field),
    value: choice[field],
    disabled: pending || (field === 'driver' && child?.draft.fork_from !== undefined),
  });
  const pickers = (
    <>
      <Ant.Form.Item {...item('driver', child ? 'Driver' : 'Target agent', '1 1 150px')}>
        <Ant.Select
          {...control('driver')}
          options={drivers.map((value) => ({ value, label: api.driverName(value) }))}
          onChange={(driver) => change({ driver, model: '', effort: undefined })}
        />
      </Ant.Form.Item>
      {hasModel && (
        <Ant.Form.Item {...item('model', 'Model', '2 1 220px')}>
          <Ant.AutoComplete
            {...control('model')}
            options={options}
            {...(child && { allowClear: true, popupMatchSelectWidth: false })}
            placeholder={catalog?.default ? `${catalog.default} (default)` : 'Driver default'}
            showSearch={{
              filterOption: (input, option) =>
                String(option?.label ?? option?.value ?? '')
                  .toLowerCase()
                  .includes(input.toLowerCase()),
            }}
            onChange={(value: string) => change({ model: child ? (value ?? '') : value })}
          />
        </Ant.Form.Item>
      )}
      {hasEffort && (
        <Ant.Form.Item {...item('effort', 'Effort', '1 1 120px')}>
          <Ant.Select
            {...control('effort')}
            allowClear
            placeholder="Driver default"
            options={api.EFFORTS.map((value) => ({ value, label: value }))}
            onChange={(effort) => change({ effort })}
          />
        </Ant.Form.Item>
      )}
    </>
  );
  const toggle = (field: 'interrupt' | 'include', label: string) => (
    <Ant.Checkbox
      checked={selection[field]}
      disabled={pending}
      onChange={(e) => change({ [field]: e.target.checked })}
    >
      {label}
    </Ant.Checkbox>
  );
  const alert = error && (
    <Text type="danger" role="alert">
      {error}
    </Text>
  );
  return (
    <Ant.Modal
      open={child?.open ?? true}
      destroyOnHidden={!!child}
      title={child ? `New agent in ${name}` : `Handoff / Switch agent for ${name}`}
      onCancel={close}
      onOk={() => void submit()}
      okText={child ? 'Start agent' : busy ? 'Interrupt and switch' : 'Switch agent'}
      okButtonProps={{ disabled: !allowed }}
      confirmLoading={pending}
      {...modalLock(pending)}
    >
      {child ? (
        <Ant.Form layout="vertical" requiredMark={false}>
          <Ant.Flex vertical gap={8}>
            {child.before}
            <Ant.Flex gap={12} wrap>
              {pickers}
            </Ant.Flex>
            {child.after(submit)}
            {alert}
          </Ant.Flex>
        </Ant.Form>
      ) : (
        <Ant.Flex vertical gap={10}>
          {drivers.length > 0 && (
            <Ant.Flex vertical gap={6}>
              <Text strong>Quick 1-click handoff</Text>
              <Ant.Flex gap={8} wrap>
                {drivers.map((target) => (
                  <Ant.Button
                    key={target}
                    type="primary"
                    disabled={pending || stopped}
                    onClick={() => void submit(target)}
                  >
                    {`Handoff to ${api.driverName(target)}`}
                  </Ant.Button>
                ))}
              </Ant.Flex>
              {hint && <Text type="warning">{hint}</Text>}
            </Ant.Flex>
          )}
          <Ant.Flex vertical gap={6}>
            {toggle('include', 'Include verified state packet')}
            <Packet name={name} />
          </Ant.Flex>
          <p style={{ margin: 0 }}>
            The new agent starts a fresh conversation with a handoff. Earlier chat stays visible,
            and the session keeps its name, folder, summary, graph connections, messages, open
            questions, notes, workspaces, queued sends, tracked runs and delegates.
          </p>
          <p style={{ margin: 0 }}>
            Agent-specific memory, including Claude memory files and auto-memory, stays with the
            original agent.
          </p>
          <Ant.Form layout="vertical" component="div" disabled={pending}>
            {pickers}
            <Ant.Form.Item label="First message (optional)" htmlFor={id('prompt')}>
              <Ant.Input.TextArea
                id={id('prompt')}
                value={prompt}
                autoSize={{ minRows: 2, maxRows: 8 }}
                onChange={(e) => change({ prompt: e.target.value })}
              />
            </Ant.Form.Item>
            {busy && toggle('interrupt', 'Interrupt the current turn')}
          </Ant.Form>
          {pending && (
            <Progress progress={sessions?.[name]?.switch_progress} submittedAt={submittedAt} />
          )}
          {alert}
        </Ant.Flex>
      )}
    </Ant.Modal>
  );
}
