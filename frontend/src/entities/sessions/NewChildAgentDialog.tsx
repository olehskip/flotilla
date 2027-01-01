import { childSessionPath, navigate } from '../../app/router';
import { useAction } from '#board-ui';
import { Checkbox, Flex, Form, Input, Select, Typography } from 'antd';
import { useEffect, useId, useState, type ChangeEvent } from 'react';
import { useBoard } from './board';
import * as api from './model';
import { SwitchAgentDialog } from './SwitchAgentDialog';

const emptyFields = { title: '', name: '', nameEdited: false, base: '', prompt: '', model: '' };
const flags = { worktree: false, isolated: false, notify_parent: false, inform_fork: false };
const initialDraft = (dir?: string | null) => ({
  ...emptyFields,
  ...flags,
  dir: dir ?? '',
  driver: 'antigravity' as api.Driver,
  effort: undefined as api.Effort | undefined,
  fork_from: undefined as string | undefined,
});

export function NewChildAgentDialog(props: {
  session: api.SessionRow;
  open: boolean;
  onClose: () => void;
  onCreatedChild?: (name: string) => void;
  refresh: () => Promise<unknown>;
}) {
  const { session, open, onClose, onCreatedChild, refresh } = props;
  const { data } = useBoard().board;
  const sessions = data?.sessions ?? {};
  const { name: parent } = session;
  const onCreated = ({ name }: api.CreatedChildAgent) =>
    onCreatedChild ? onCreatedChild(name) : navigate(childSessionPath(parent, name));
  const { clearError, pending } = useAction();
  const key = `new-child-agent:${parent}`;
  const disabled = pending(key);
  const prefix = useId();
  const [draft, setDraft] = useState(() => initialDraft(session.dir));
  const { name, title, worktree, isolated, notify_parent, fork_from, prompt, base, dir } = draft;
  const invalid = !!name.trim() && !api.SESSION_NAME_RE.test(name.trim());

  useEffect(() => {
    if (open) {
      setDraft(initialDraft(session.dir));
      clearError(key);
    }
    // A board poll may change the folder while the user is editing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, parent]);

  function change(patch: Partial<typeof draft>) {
    setDraft((previous) => ({ ...previous, ...patch }));
    clearError(key);
  }

  const sources = Object.entries(sessions).filter(
    ([, row]) => row.kind === 'sdk' && api.can(row, 'fork'),
  );
  const group = (label: string, rows: typeof sources) => ({
    label,
    options: rows.map(([value, row]) => ({
      value,
      label: row.title ? `${row.title} (${value})` : value,
    })),
  });
  const groups = [
    group('In this session', [
      ...sources.filter(([name]) => name === parent),
      ...sources.filter(([, row]) => row.parent === parent),
    ]),
    group(
      'Other sessions',
      sources.filter(([name, row]) => name !== parent && row.parent !== parent),
    ),
  ].filter((group) => group.options.length);

  function fork(value?: string) {
    const source = value === undefined ? undefined : sessions[value];
    change({
      fork_from: value,
      inform_fork: false,
      driver: (source?.driver as api.Driver | undefined) ?? 'antigravity',
      dir: source?.dir ?? session.dir ?? '',
      model: source?.model ?? '',
      effort: api.EFFORTS.find((e) => e === source?.effort),
    });
  }

  function field(field: 'title' | 'name' | 'dir' | 'base' | 'prompt', placeholder: string) {
    return {
      id: `${prefix}-${field}`,
      value: draft[field],
      disabled,
      placeholder,
      onChange({ target: { value } }: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) {
        if (field === 'title' && !draft.nameEdited)
          change({
            title: value,
            name: api.deriveChildName(parent, value, new Set(Object.keys(sessions))),
          });
        else if (field === 'name') change({ name: value, nameEdited: true });
        else change({ [field]: value });
      },
    };
  }
  function toggle(field: keyof typeof flags, label: string, other?: keyof typeof flags) {
    return (
      <Checkbox
        checked={draft[field]}
        disabled={disabled || !!(other && draft[other])}
        onChange={({ target: { checked } }) =>
          change({ [field]: checked, ...(checked && other && { [other]: false }) })
        }
      >
        {label}
      </Checkbox>
    );
  }
  const item = (field: string, label: string, flex?: string) => ({
    label,
    htmlFor: `${prefix}-${field}`,
    style: { marginBottom: 0, flex },
  });
  const half = '1 1 200px';
  const nameHelp = '1–48 lowercase letters, digits, - or _, starting with a letter or digit';
  const forkProps = {
    id: `${prefix}-fork-from`,
    value: fork_from,
    disabled,
    options: groups,
    onChange: fork,
  };
  const before = (
    <>
      <Typography.Text type="secondary">
        Starts an interactive child agent session under {parent}.
      </Typography.Text>
      <Flex gap={12} wrap>
        <Form.Item {...item('title', 'Title', half)}>
          <Input autoFocus {...field('title', 'e.g. Auth research')} />
        </Form.Item>
        <Form.Item
          {...item('name', 'Name', half)}
          validateStatus={invalid ? 'error' : undefined}
          help={invalid ? nameHelp : undefined}
        >
          <Input {...field('name', 'Auto-derived if blank')} />
        </Form.Item>
      </Flex>
      <Form.Item {...item('fork-from', 'Fork from')}>
        <Select {...forkProps} allowClear placeholder="Fresh agent" />
      </Form.Item>
      {fork_from && toggle('inform_fork', "Tell the agent it's a fork")}
    </>
  );
  const after = (submit: () => void) => (
    <>
      <Form.Item {...item('dir', 'Folder')}>
        <Input {...field('dir', session.dir || 'Session folder')} />
      </Form.Item>
      {toggle('worktree', 'Create isolated Git worktree')}
      {worktree && (
        <Form.Item {...item('base', 'Git base (optional)')}>
          <Input {...field('base', 'Branch, tag, or commit')} />
        </Form.Item>
      )}
      <Form.Item {...item('prompt', 'First message')}>
        <Input.TextArea
          {...field('prompt', 'Optional first prompt for this agent')}
          rows={3}
          onKeyDown={(event) => {
            if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
              event.preventDefault();
              submit();
            }
          }}
        />
      </Form.Item>
      {toggle('isolated', 'Isolate (not visible to other sessions)', 'notify_parent')}
      {toggle('notify_parent', `Tell ${parent} when it answers`, 'isolated')}
    </>
  );
  const input = {
    driver: draft.driver,
    title: title.trim() || null,
    name: name.trim() || null,
    dir: dir.trim() || null,
    isolated,
    notify_parent,
    prompt: prompt.trim() ? prompt : null,
    ...(worktree && { worktree, base: base.trim() || null }),
    ...(fork_from && { fork_from, inform_fork: draft.inform_fork }),
  };
  return (
    <SwitchAgentDialog
      {...{ session, sessions, refresh, onClose }}
      driverModels={data?.driver_models}
      driverCapabilities={data?.driver_capabilities}
      child={{ open, onCreated, before, after, input, draft, change, invalid, key }}
    />
  );
}
