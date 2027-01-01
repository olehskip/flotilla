import { Flex, InputNumber, Radio, Typography } from 'antd';
import { useId } from 'react';
import { formatTokens } from '../sessions/format';
import {
  type NativeAutoCompact,
  type NativeAutoCompactDraft,
  type NativeAutoCompactMode,
  type NativeAutoCompactOptions,
  validNativeAutoCompact,
} from './nativeAgentSettings';

const modeLabel: Record<NativeAutoCompactMode, string> = {
  default: 'Default',
  custom: 'Custom',
  off: 'Off',
};

/** Format the effective native policy for the session's inheritance option. */
function describePolicy(policy: NativeAutoCompact, unit: NativeAutoCompactOptions['unit']) {
  if (policy.mode !== 'custom') return modeLabel[policy.mode];
  return unit === 'percent' ? `${policy.value}%` : `${formatTokens(policy.value)} tokens`;
}

/** Offer the modes and numeric units advertised by the driver. */
export function NativeAutoCompactControl({
  options,
  value,
  boardPolicy,
  customDefault,
  pending,
  onChange,
  onEnter,
}: {
  options: NativeAutoCompactOptions;
  value: NativeAutoCompactDraft | null;
  boardPolicy?: NativeAutoCompact;
  customDefault?: number | null;
  pending: boolean;
  onChange: (value: NativeAutoCompactDraft | null) => void;
  onEnter: () => void;
}) {
  const name = useId();
  const percent = options.unit === 'percent';
  const custom = value?.mode === 'custom' ? value.value : null;
  const invalid = custom !== null && value !== null && !validNativeAutoCompact(value, options);
  return (
    <Flex vertical gap={6}>
      <Radio.Group
        name={name}
        aria-label="Built-in auto-compaction"
        value={value?.mode ?? 'inherit'}
        disabled={pending}
        options={[
          ...(boardPolicy
            ? [
                {
                  value: 'inherit',
                  label: `Board default (${describePolicy(boardPolicy, options.unit)})`,
                },
              ]
            : []),
          ...options.modes.map((mode) => ({ value: mode, label: modeLabel[mode] })),
        ]}
        onChange={({ target }) => {
          const mode: NativeAutoCompactMode | 'inherit' = target.value;
          onChange(
            mode === 'inherit'
              ? null
              : mode === 'custom'
                ? { mode, value: customDefault ?? null }
                : { mode },
          );
        }}
      />
      {value?.mode === 'custom' && (
        <Flex gap={8} align="center" wrap>
          <InputNumber<number>
            aria-label={
              percent ? 'Built-in auto-compaction percent' : 'Built-in auto-compaction tokens'
            }
            suffix={percent ? '%' : 'tokens'}
            style={{ width: 180, maxWidth: '100%' }}
            step={options.integer ? 1 : 0.1}
            value={custom}
            disabled={pending}
            status={invalid ? 'error' : undefined}
            onChange={(amount) => onChange({ mode: 'custom', value: amount })}
            onPressEnter={onEnter}
          />
          {invalid && (
            <Typography.Text type="danger">
              {percent
                ? options.integer
                  ? `Enter a whole percentage from 1 to ${options.maximum}.`
                  : `Enter a percentage greater than 0 and up to ${options.maximum}.`
                : `Enter a whole token count from 1 to ${options.maximum.toLocaleString()}.`}
            </Typography.Text>
          )}
        </Flex>
      )}
    </Flex>
  );
}
