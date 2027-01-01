import { ResourceStatus, useAction, usePolling, useResource } from '#board-ui';
import { Button, Card, Flex, InputNumber, Select, Typography } from 'antd';
import { useState } from 'react';
import { driverName } from '../sessions/model';
import { NativeAutoCompactControl } from './NativeAutoCompactControl';
import { fetchNativeAgentSettings, saveNativeAutoCompact, saveNativeRetention } from './model';
import * as native from './nativeAgentSettings';

const { Text, Title } = Typography;
const presets = [
  { value: 30, label: '30 days' },
  { value: 365, label: '1 year (365 days)' },
  { value: 3650, label: '10 years (3650 days)' },
  { value: 'custom', label: 'Custom' },
] as const;
type Editor = {
  driver: string;
  update: (change: Partial<native.DriverNativeSettings>) => void;
  refresh: () => Promise<void>;
};
type Write = (signal: AbortSignal) => Promise<Partial<native.DriverNativeSettings>>;

function useEditor<T>({ driver, update, refresh }: Editor, kind: string, label: string) {
  const [draft, setDraft] = useState<T>();
  const act = useAction();
  const key = `native-${kind}:${driver}`;
  const pending = act.pending(key);
  const target = driverName(driver);
  const name = `Save ${label} for`;
  function edit(next: T | null) {
    if (next) setDraft(next);
    act.clearError(key);
  }
  function controls(write: Write | null, fallback?: string | null) {
    const error = act.error(key) ?? fallback;
    const save = () => {
      if (!write || pending) return;
      const commit = async (signal: AbortSignal) => {
        update(await write(signal));
        setDraft(undefined);
      };
      void act.run(key, commit, { name, target, inlineError: true, success: null, refresh });
    };
    const action = { disabled: !write || pending, loading: pending, onClick: save };
    const label = name + ' ' + target;
    const button = (
      <Button aria-label={label} {...action}>
        Save
      </Button>
    );
    const alert = error && (
      <Text type="danger" role="alert">
        {error}
      </Text>
    );
    return { save, button, alert };
  }
  return { draft, edit, pending, controls };
}

type Retention = { choice: number | 'custom'; days: number | null };
function RetentionControl(props: Editor & { saved: native.EditableRetention }) {
  const { driver, saved } = props;
  const editor = useEditor<Retention>(props, 'retention', 'chat retention');
  const { draft, edit, pending, controls } = editor;
  const choice = draft?.choice ?? presets.find((p) => p.value === saved.days)?.value ?? 'custom';
  const days = draft ? draft.days : saved.days;
  const valid = days !== null && Number.isSafeInteger(days) && days > 0;
  const changed = days !== saved.days || (!saved.configured && !!draft);
  const { save, button, alert } = controls(
    valid && changed
      ? async (signal) => ({ retention: await saveNativeRetention(driver, days, signal) })
      : null,
    saved.error,
  );
  return (
    <Flex vertical gap={6}>
      <Text strong>Chat retention</Text>
      <Flex gap={8} wrap align="center">
        <Select<Retention['choice']>
          aria-label="Chat retention"
          value={choice}
          options={[...presets]}
          style={{ width: 178, maxWidth: '100%' }}
          disabled={pending}
          onChange={(choice) => edit({ choice, days: choice === 'custom' ? days : choice })}
        />
        {choice === 'custom' && (
          <InputNumber<number>
            aria-label="Custom chat retention days"
            suffix="days"
            style={{ width: 145, maxWidth: '100%' }}
            value={days}
            disabled={pending}
            status={days !== null && !valid ? 'error' : undefined}
            onChange={(days) => edit({ choice: 'custom', days })}
            onPressEnter={save}
          />
        )}
        {button}
      </Flex>
      {days !== null && !valid && <Text type="danger">Enter a positive whole number of days.</Text>}
      {alert}
    </Flex>
  );
}

type CompactDraft = native.NativeAutoCompactDraft;
function CompactControl(
  props: Editor & { saved: native.NativeAutoCompact; options: native.NativeAutoCompactOptions },
) {
  const { driver, saved, options } = props;
  const editor = useEditor<CompactDraft>(props, 'auto-compact', 'built-in auto-compaction');
  const { draft, edit, pending, controls } = editor;
  const value = draft ?? saved;
  const changed =
    native.validNativeAutoCompact(value, options) && !native.sameNativeAutoCompact(value, saved);
  const write: Write | null = changed
    ? async (signal) => ({
        auto_compact: (await saveNativeAutoCompact(driver, value, signal)).auto_compact,
      })
    : null;
  const { save, button, alert } = controls(write);
  const control = { options, value, pending, onChange: edit, onEnter: save };
  const customDefault = saved.mode === 'custom' ? saved.value : null;
  return (
    <Flex vertical gap={6} align="start">
      <Text strong>Built-in auto-compaction</Text>
      <NativeAutoCompactControl {...control} customDefault={customDefault} />
      {button}
      {alert}
    </Flex>
  );
}

type Props = { active: boolean; intervalMs: number };
export function NativeAgentSettingsSection({ active, intervalMs }: Props) {
  const settings = useResource<native.NativeAgentSettings>();
  const polling = usePolling(
    (signal) => settings.load((own) => fetchNativeAgentSettings(AbortSignal.any([own, signal]))),
    { intervalMs, timeoutMs: 10_000, enabled: active },
  );
  function refresh() {
    polling.refresh();
    return polling.settled();
  }
  function card([driver, data]: [string, native.DriverNativeSettings]) {
    const update: Editor['update'] = (change) =>
      settings.update((previous) => {
        if (!previous) return previous;
        const { drivers } = previous;
        return { drivers: { ...drivers, [driver]: { ...drivers[driver], ...change } } };
      });
    const editor = { driver, update, refresh };
    const { retention, auto_compact, auto_compact_options: options } = data;
    const title = driverName(driver);
    return (
      <section aria-label={title} key={driver}>
        <Card title={title} size="small">
          <Flex vertical gap={16}>
            {retention.mode === 'days' ? (
              <RetentionControl {...editor} saved={retention} />
            ) : (
              <Flex vertical gap={6}>
                <Text strong>Chat retention</Text>
                <Text type="secondary">Manual cleanup only</Text>
              </Flex>
            )}
            {options && <CompactControl {...editor} saved={auto_compact} options={options} />}
          </Flex>
        </Card>
      </section>
    );
  }
  const id = 'native-agent-settings';
  const status = { resource: settings, intervalMs, onRetry: polling.refresh };
  return (
    <section aria-labelledby={id}>
      <Flex vertical gap={12}>
        <Title id={id} level={2} style={{ margin: 0 }}>
          Native agent settings
        </Title>
        <Text type="secondary">
          Compaction changes apply on the next Reload. Flotilla’s Safe compact uses its own
          settings.
        </Text>
        <ResourceStatus {...status} what="native agent settings" />
        {settings.data === null && !settings.error && (
          <Text role="status">Loading native agent settings…</Text>
        )}
        {Object.entries(settings.data?.drivers ?? {}).map(card)}
      </Flex>
    </section>
  );
}
