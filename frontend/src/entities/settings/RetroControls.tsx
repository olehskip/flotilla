import { Flex, Input, Select, Spin, Switch, Typography } from 'antd';
import { DRIVERS, driverName } from '../sessions/model';
import type { Settings } from './model';

type Props = {
  current: Settings | null;
  disabled: boolean;
  saving: boolean;
  error: string | null;
  save: (changes: Partial<Settings>) => void;
};

/** Keep manual report options available even with the schedule off. */
export function RetroControls({ current, disabled, saving, error, save }: Props) {
  function toggle(key: 'retro_enabled' | 'retro_synthesis' | 'retro_telegram', label: string) {
    return (
      <Flex align="center" gap={8}>
        <Switch
          aria-label={label}
          disabled={disabled}
          checked={current?.[key] ?? false}
          onChange={(on) => save({ [key]: on })}
          checkedChildren="On"
          unCheckedChildren="Off"
        />
        {label}
      </Flex>
    );
  }
  return (
    <Flex vertical gap={8}>
      <Flex align="center" gap={8} wrap>
        {toggle('retro_enabled', 'Run daily at')}
        <Input
          type="time"
          aria-label="Retro time"
          disabled={disabled}
          style={{ width: 135 }}
          key={current?.retro_time}
          defaultValue={current?.retro_time}
          onBlur={({ target }) => {
            if (!target.value) target.value = current?.retro_time ?? '';
            if (target.value !== current?.retro_time) save({ retro_time: target.value });
          }}
        />
        server local time
      </Flex>
      <Flex align="center" gap={8} wrap>
        Include the last
        <Input
          type="number"
          aria-label="Retro hours"
          min={1}
          max={168}
          step={1}
          disabled={disabled}
          style={{ width: 85 }}
          key={current?.retro_hours}
          defaultValue={current?.retro_hours}
          onBlur={({ target }) => {
            if (!target.value || !target.validity.valid)
              target.value = String(current?.retro_hours);
            if (target.valueAsNumber !== current?.retro_hours)
              save({ retro_hours: target.valueAsNumber });
          }}
        />
        hours (1 to 168)
      </Flex>
      {toggle('retro_synthesis', 'Use a model to prioritize findings')}
      <Flex gap={8} wrap>
        <Select<Settings['retro_driver']>
          aria-label="Retro driver"
          disabled={disabled}
          value={current?.retro_driver}
          style={{ width: 170 }}
          options={[
            { value: '', label: 'Board default' },
            ...DRIVERS.map((value) => ({ value, label: driverName(value) })),
          ]}
          onChange={(retro_driver) => save({ retro_driver })}
        />
        <Input
          aria-label="Retro model"
          maxLength={200}
          disabled={disabled}
          style={{ width: 180 }}
          placeholder="Default model"
          key={current?.retro_model}
          defaultValue={current?.retro_model}
          onBlur={({ target }) => {
            const retro_model = target.value.trim();
            if (retro_model !== current?.retro_model) save({ retro_model });
          }}
        />
      </Flex>
      {toggle('retro_telegram', 'Send a summary to Telegram')}
      {saving && <Spin size="small" />}
      {error && <Typography.Text type="danger">{error}</Typography.Text>}
    </Flex>
  );
}
