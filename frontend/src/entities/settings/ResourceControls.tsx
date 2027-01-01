import { Button, Checkbox, Flex, InputNumber, Radio, Typography } from 'antd';
import { useId, useState } from 'react';
import type { ResourceMode, ResourceSettings } from './model';

type ThresholdKey = Extract<keyof ResourceSettings, `resource_${'warn' | 'critical'}_${string}`>;
type Field = [key: ThresholdKey, label: string, unit: string, fallback: number];
const groups: Record<string, Field[]> = {
  Warning: [
    ['resource_warn_mem_pct', 'Available memory below', '%', 15],
    ['resource_warn_swap_gib', '5-minute swap growth above', 'GiB', 8],
    ['resource_warn_load', '1-minute load above', '× cores', 1.5],
    ['resource_warn_rss_pct', 'Session memory above', '% of host RAM', 25],
    ['resource_warn_cpu_pct', 'Session CPU above', '% of all cores', 50],
  ],
  Critical: [
    ['resource_critical_mem_pct', 'Available memory below', '%', 5],
    ['resource_critical_swap_gib', '5-minute swap growth above', 'GiB', 32],
    ['resource_critical_load', '1-minute load above', '× cores', 4],
  ],
};
const MODE_HELP: Record<ResourceMode, string> = {
  off: 'All resource pressure alerts and automatic job stops are turned off.',
  alert: 'Alert on enabled Warning and Critical thresholds. Never stop jobs automatically.',
  auto_stop:
    'Alert on enabled thresholds, and stop the single biggest stoppable memory job on critical available memory.',
};
type Props = {
  current: ResourceSettings | null;
  disabled: boolean;
  saving: boolean;
  error: string | null;
  onChange: () => void;
  save: (changes: Partial<ResourceSettings>) => Promise<boolean>;
};
type Draft = Partial<ResourceSettings> & { enabled?: Partial<Record<ThresholdKey, boolean>> };
const oomLabel = 'Alert on kernel and Docker OOM kills';
const numberProps = { size: 'small', min: 0.01, step: 0.01, precision: 2 } as const;

export function ResourceControls({ current, disabled, saving, error, onChange, save }: Props) {
  const id = useId();
  const [draft, setDraft] = useState<Draft>({});
  function edit(change: Draft) {
    onChange();
    setDraft((prev) => ({ ...prev, ...change, enabled: { ...prev.enabled, ...change.enabled } }));
  }
  const savedMode = current?.resource_mode ?? 'alert';
  const savedOom = current?.resource_oom_kill ?? true;
  const { resource_mode: mode = savedMode, resource_oom_kill: oom = savedOom } = draft;
  const locked = !current || disabled;
  const off = mode === 'off';
  const changes: Partial<ResourceSettings> = {};
  if (mode !== savedMode) changes.resource_mode = mode;
  if (oom !== savedOom) changes.resource_oom_kill = oom;
  const isEnabled = (key: ThresholdKey) => draft.enabled?.[key] ?? current?.[key] != null;
  let valid = true;

  function toggle(label: string, checked: boolean, set: (value: boolean) => void, id?: string) {
    const props = { id, 'aria-label': label, checked, disabled: locked || off };
    return (
      <Checkbox {...props} onChange={(e) => set(e.target.checked)}>
        {id && label}
      </Checkbox>
    );
  }
  function threshold(title: string, [key, label, unit, fallback]: Field) {
    const saved = current?.[key] ?? null;
    const enabled = isEnabled(key);
    const { [key]: value = saved ?? fallback } = draft;
    const max = key.endsWith('_pct') ? 100 : undefined;
    const next = enabled ? value : null;
    if (enabled && (!value || !Number.isFinite(value) || value < 0 || (max && value > max))) {
      if (!off) valid = false;
    } else if (next !== saved) changes[key] = next;

    const style = { opacity: enabled ? 1 : 0.55 };
    const inputId = id + '-' + key;
    const name = title + ' threshold: ' + label;
    return (
      <Flex key={key} align="center" gap={8} wrap>
        {toggle('Enable ' + name, enabled, (checked) => edit({ enabled: { [key]: checked } }))}
        <label htmlFor={inputId} style={style}>
          {label}
        </label>
        <InputNumber<number>
          {...numberProps}
          id={inputId}
          aria-label={name + ' (' + unit + ')'}
          max={max}
          value={value}
          disabled={locked || off || !enabled}
          onChange={(amount) => edit({ [key]: amount })}
        />
        <span style={style}>{unit}</span>
      </Flex>
    );
  }
  const thresholds = Object.entries(groups).map(([title, fields]) => (
    <Flex key={title} vertical gap={6}>
      <Typography.Text strong>{title}</Typography.Text>
      {fields.map((field) => threshold(title, field))}
    </Flex>
  ));
  const setOom = (resource_oom_kill: boolean) => edit({ resource_oom_kill });
  const cannotSave = locked || !valid || !Object.keys(changes).length;
  const submit = async () => {
    if (await save(changes)) setDraft({});
  };
  return (
    <Flex vertical gap={12}>
      <Flex vertical gap={4}>
        <Radio.Group
          aria-label="Resource alerts mode"
          value={mode}
          disabled={locked}
          onChange={(e) => edit({ resource_mode: e.target.value })}
        >
          <Flex gap={12} wrap>
            <Radio value="off">Off</Radio>
            <Radio value="alert">Alert only</Radio>
            <Radio value="auto_stop">Alert &amp; stop biggest job</Radio>
          </Flex>
        </Radio.Group>
        <Typography.Text type="secondary">{MODE_HELP[mode]}</Typography.Text>
        {mode === 'auto_stop' && !isEnabled('resource_critical_mem_pct') && (
          <Typography.Text type="warning">
            Enable Critical available memory below for automatic stopping to trigger.
          </Typography.Text>
        )}
      </Flex>
      <Flex vertical gap={12} style={{ opacity: off ? 0.55 : 1 }}>
        {thresholds}
        <Flex vertical gap={6}>
          <Typography.Text strong>OOM kills</Typography.Text>
          <Flex align="center" gap={8} wrap>
            {toggle(oomLabel, oom, setOom, id + '-resource_oom_kill')}
          </Flex>
        </Flex>
      </Flex>
      <Flex>
        <Button size="small" loading={saving} disabled={cannotSave} onClick={submit}>
          Save resource alerts
        </Button>
      </Flex>
      {error && <Typography.Text type="danger">{error}</Typography.Text>}
    </Flex>
  );
}
