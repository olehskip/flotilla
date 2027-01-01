import { Flex, Radio, Select, Switch, Typography } from 'antd';
import { Fragment, type ReactNode, useId } from 'react';
import { withUnits } from './SettingsControls';

const { Text } = Typography;
type Choice<T> = {
  options: { value: string | number; label: string }[];
  value: T | undefined;
  onChange: (value: T) => void;
};
type Control<T> =
  | { kind: 'select'; props: Choice<T> }
  | { kind: 'switch'; props: { checked: boolean; onChange: (on: boolean) => void } }
  | { kind: 'radio'; props: Choice<string> }
  | { kind: 'custom'; content: ReactNode };
type NumericKey = Parameters<typeof withUnits>[0] | 'compact_context_tokens';
type Row<T> = {
  'aria-label': string;
  disabled: boolean;
  loading?: boolean;
  error: string | null;
  control: Control<T>;
  session?: boolean;
  inputs?: [NumericKey, ReactNode][];
  afterInputs?: ReactNode;
  extra?: ReactNode;
  help?: ReactNode;
};

/** Keep board commits and session drafts outside the shared schema control. */
export function SettingFieldRow<T extends string | number>(row: Row<T>) {
  const { control, session, inputs, extra, help, error, loading } = row;
  const radioName = useId();
  const label = row['aria-label'];
  const common = { 'aria-label': label, disabled: row.disabled };
  function render() {
    switch (control.kind) {
      case 'custom':
        return control.content;
      case 'radio': {
        const { onChange, ...props } = control.props;
        return (
          <Radio.Group
            {...common}
            {...props}
            name={radioName}
            onChange={({ target }) => onChange(target.value)}
          />
        );
      }
      case 'select':
        return (
          <Select<T> {...common} {...control.props} loading={loading} style={{ width: 120 }} />
        );
      case 'switch': {
        const props = { ...common, ...control.props, loading };
        return <Switch {...props} checkedChildren="On" unCheckedChildren="Off" />;
      }
    }
  }
  const main = render();
  if (session && !main) return null;
  const inline = !session && (control.kind === 'switch' || !!inputs?.length);
  return (
    <Flex vertical gap={session ? 6 : 4}>
      {session && <Text strong>{label}</Text>}
      {!inline && main}
      {(inline || !!inputs?.length) && (
        <Flex align="center" gap={8} wrap>
          {inline && main}
          {inputs?.map(([key, input]) => (
            <Fragment key={key}>
              {key === 'compact_context_tokens' ? input : withUnits(key, input, session)}
            </Fragment>
          ))}
        </Flex>
      )}
      {row.afterInputs}
      {session && extra}
      {error && <Text type="danger">{error}</Text>}
      {!session && extra}
      {help && <Text type="secondary">{help}</Text>}
    </Flex>
  );
}
