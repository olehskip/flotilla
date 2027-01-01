import { AppstoreAddOutlined } from '@ant-design/icons';
import { Button, Flex, Popover, Select, Typography } from 'antd';
import { EmptyValue, useAction } from '#board-ui';
import { useState } from 'react';
import { Link, workspacePath } from '../../app/router';
import type { Workspace } from './model';
import { sessionWorkspacesKey, setWorkspacesOf } from './operations';

/** The workspaces a session is in, as links, with a button that adds or removes it (spec W4). */
export function SessionWorkspaces({
  name,
  ids,
  workspaces,
  refresh,
}: {
  name: string;
  /** The session's workspace ids, from the board. */
  ids: string[];
  workspaces: Workspace[];
  refresh: () => Promise<unknown>;
}) {
  const act = useAction();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(ids);
  const key = sessionWorkspacesKey(name);
  const pending = act.pending(key);
  const mine = workspaces.filter((workspace) => ids.includes(workspace.id));

  const toggle = (next: boolean) => {
    if (next) setDraft(ids);
    else act.clearError(key);
    setOpen(next);
  };
  /** Each pick or removal saves at once; a refusal puts the saved list back. */
  const change = async (value: string[]) => {
    setDraft(value);
    const outcome = await setWorkspacesOf(act, name, value, workspaces, refresh);
    if (outcome.status !== 'ok') setDraft(ids);
  };

  return (
    <Flex gap={8} wrap align="center">
      <span className="pk-text-secondary">Workspaces</span>
      {mine.length ? (
        mine.map((workspace) => (
          <Link key={workspace.id} to={workspacePath(workspace.id)}>
            {workspace.name}
          </Link>
        ))
      ) : (
        <EmptyValue>none</EmptyValue>
      )}
      <Popover
        open={open}
        onOpenChange={toggle}
        trigger="click"
        title={`Workspaces of ${name}`}
        destroyOnHidden
        content={
          <Flex vertical gap={8} style={{ width: 280 }}>
            <Select<string[]>
              mode="multiple"
              aria-label={`Workspaces of ${name}`}
              autoFocus
              placeholder={workspaces.length ? 'Pick workspaces' : 'No workspaces yet'}
              value={draft}
              options={workspaces.map((workspace) => ({
                value: workspace.id,
                label: workspace.name,
              }))}
              showSearch={{ optionFilterProp: 'label' }}
              onChange={(value) => void change(value)}
              loading={pending}
              disabled={pending}
            />
            {act.error(key) ? (
              <Typography.Text type="danger">{act.error(key)}</Typography.Text>
            ) : (
              <span className="pk-text-secondary">Each change saves at once.</span>
            )}
          </Flex>
        }
      >
        <Button
          size="small"
          type="text"
          aria-label={`Change workspaces of ${name}`}
          icon={<AppstoreAddOutlined />}
          loading={pending}
        />
      </Popover>
    </Flex>
  );
}
