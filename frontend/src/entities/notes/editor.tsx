import { DeleteOutlined, EditOutlined, PlusOutlined } from '@ant-design/icons';
import { Button, Flex, Typography } from 'antd';
import type { useAction } from '#board-ui';
import { ToolButton } from '../../ui/HoverTooltip';

/** Enter submits a single item. Keep Shift+Enter and IME composition in the field. */
export function editorControls(
  act: ReturnType<typeof useAction>,
  key: string,
  text: string,
  save: () => Promise<void>,
  finish?: () => void,
) {
  const loading = act.pending(key);
  const error = act.error(key);
  const submit = { disabled: !text.trim(), loading, onClick: save };
  const cancel = () => {
    act.clearError(key);
    finish?.();
  };
  function field(value: string, set: (value: string) => void) {
    return {
      value,
      readOnly: loading,
      onChange({ target }: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) {
        set(target.value);
        act.clearError(key);
      },
    };
  }
  function onKeyDown(event: React.KeyboardEvent) {
    if (event.key === 'Escape' && finish) return cancel();
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return;
    event.preventDefault();
    void save();
  }
  const feedback = error && <Typography.Text type="danger">{error}</Typography.Text>;
  const buttons = finish && (
    <Flex gap={8} justify="flex-end">
      <Button size="small" disabled={loading} onClick={cancel}>
        Cancel
      </Button>
      <Button size="small" type="primary" {...submit}>
        Save
      </Button>
    </Flex>
  );
  function render(fields: React.ReactNode, label: string, { primary = false, wrap = false } = {}) {
    if (finish)
      return (
        <>
          {fields}
          {feedback}
          {buttons}
        </>
      );
    const add = { icon: <PlusOutlined />, 'aria-label': label, ...submit };
    return (
      <>
        <Flex gap={8} align="flex-end" wrap={wrap}>
          {fields}
          {primary ? (
            <Button type="primary" {...add}>
              {label}
            </Button>
          ) : (
            <Button {...add} />
          )}
        </Flex>
        {feedback}
      </>
    );
  }
  return { field, onKeyDown, submit, render };
}

export function itemActions(
  noun: 'note' | 'fact',
  label: string,
  edit: () => void,
  remove: () => void,
  loading: boolean,
) {
  const actions = [
    { title: `Edit ${noun}`, icon: <EditOutlined />, onClick: edit },
    { title: `Delete ${noun}`, icon: <DeleteOutlined />, danger: true, loading, onClick: remove },
  ];
  return actions.map(({ title, ...button }) => (
    <ToolButton key={title} label={title} aria-label={`${title} ${label}`} {...button} />
  ));
}
