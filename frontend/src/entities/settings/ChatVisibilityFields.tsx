import { Flex, Typography } from 'antd';
import {
  setActivityVisibility,
  useChatVisibility,
  type useVisibilityDraft,
} from '../sessions/chatVisibility';
import { THINKING_MODES, setThinkingMode } from '../sessions/thinking';
import { SettingFieldRow } from './SettingFieldRow';

type Props = {
  draft?: ReturnType<typeof useVisibilityDraft>;
  thinking?: boolean;
  disabled?: boolean;
};

const activity = { delegates: 'Delegates', tools: 'Tools' } as const;

export function ChatVisibilityFields({ draft, thinking = true, disabled = false }: Props) {
  const global = useChatVisibility();
  const values = draft ? draft.value : global;

  function field(
    label: string,
    value: string | undefined,
    options: readonly string[],
    onChange: (choice: string) => void,
  ) {
    const choices = draft ? ['inherit', ...options] : options;
    return (
      <SettingFieldRow
        key={label}
        session
        aria-label={label}
        disabled={disabled}
        error={null}
        control={{
          kind: 'radio',
          props: {
            value: value ?? 'inherit',
            options: choices.map((value) => ({
              value,
              label: value[0].toUpperCase() + value.slice(1),
            })),
            onChange,
          },
        }}
      />
    );
  }

  return (
    <Flex vertical gap={8}>
      {thinking &&
        field('Thinking', values.thinking, THINKING_MODES, (choice) => {
          const mode = THINKING_MODES.find((mode) => mode === choice);
          if (draft) draft.edit({ thinking: mode });
          else if (mode) setThinkingMode(mode);
        })}
      {(Object.keys(activity) as (keyof typeof activity)[]).map((key) => {
        const value = values[key];
        return field(
          activity[key],
          value === undefined ? undefined : value ? 'show' : 'hide',
          ['show', 'hide'],
          (choice) => {
            if (draft) draft.edit({ [key]: choice === 'inherit' ? undefined : choice === 'show' });
            else setActivityVisibility(key, choice === 'show');
          },
        );
      })}
      <Typography.Text type="secondary">
        {draft && 'Inherit follows the global setting. '}
        Hiding activity keeps messages, errors and requests visible. Agents can still use their
        allowed tools and delegates.
      </Typography.Text>
    </Flex>
  );
}
