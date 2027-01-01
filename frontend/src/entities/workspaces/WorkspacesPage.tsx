import { useResourceTable } from '../sessions/sessionCells';
import { pageStatus } from '../messages/pageStatus';
import * as icons from '@ant-design/icons';
import { Button, Dropdown, Space, Table } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import * as ui from '#board-ui';
import { useState } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { Link, workspacePath } from '../../app/router';
import { notesCount } from '../notes/model';
import { BOARD_POLL_MS, useBoard } from '../sessions/board';
import { TextDialog } from '../sessions/SessionActions';
import type { Workspace } from './model';
import * as actions from './operations';

type ActionProps = {
  workspace: Workspace;
  refresh: () => Promise<unknown>;
  onDeleted?: () => void;
  menu?: { onRefresh: () => void };
};

export function WorkspaceActions({ workspace, refresh, onDeleted, menu }: ActionProps) {
  const { name, id } = workspace;
  const act = ui.useAction();
  const confirm = ui.useConfirmAction();
  const [renaming, setRenaming] = useState(false);
  const renameKey = actions.renameWorkspaceKey(id);
  async function remove() {
    const outcome = await actions.remove(confirm, workspace, refresh);
    if (outcome.status === 'ok') onDeleted?.();
  }
  const item = (label: string, icon: React.ReactNode, onClick: () => void) => ({
    key: label.toLowerCase(),
    label,
    icon,
    onClick,
  });
  const items = [
    item('Rename', <icons.EditOutlined />, () => setRenaming(true)),
    { ...item('Delete', <icons.DeleteOutlined />, remove), danger: true },
  ];
  const renamingPending = act.pending(renameKey);
  const deleting = confirm.pending(actions.deleteWorkspaceKey(id));
  const refreshItem = item('Refresh', <icons.ReloadOutlined />, () => menu?.onRefresh());
  const controls = menu ? (
    <Dropdown trigger={['click']} menu={{ items: [refreshItem, ...items] }}>
      <Button
        size="small"
        type="text"
        icon={<icons.MoreOutlined />}
        aria-label={`Actions of workspace ${name}`}
        loading={renamingPending || deleting}
      />
    </Dropdown>
  ) : (
    <Space size={4}>
      {items.map(({ key, label, ...props }) => {
        const loading = key === 'rename' ? renamingPending : deleting;
        return (
          <HoverTooltip key={key} title={`${label} ${name}`}>
            <Button {...props} aria-label={`${label} workspace ${name}`} loading={loading} />
          </HoverTooltip>
        );
      })}
    </Space>
  );
  return (
    <>
      {controls}
      <TextDialog
        open={renaming}
        onClose={() => setRenaming(false)}
        title={`Rename workspace ${name}`}
        effect="Its sessions and notes stay with it."
        label="New name"
        initial={name}
        okText="Rename workspace"
        actionKey={renameKey}
        submit={(value) => actions.rename(act, workspace, value.trim(), refresh)}
      />
    </>
  );
}

export function WorkspacesPage() {
  const { workspaces, polling, refresh } = useBoard();
  const act = ui.useAction();
  const [adding, setAdding] = useState(false);
  const { data } = workspaces;
  const rows = data ?? [];
  const status = { resource: workspaces, intervalMs: BOARD_POLL_MS };
  const name = (_: unknown, row: Workspace) => <Link to={workspacePath(row.id)}>{row.name}</Link>;
  const tools = (_: unknown, row: Workspace) => (
    <WorkspaceActions workspace={row} refresh={refresh} />
  );
  const notes = (_: unknown, row: Workspace) => (
    <span title="open/total">{notesCount(row.notes)}</span>
  );
  const columns: ColumnsType<Workspace> = [
    { key: 'name', title: 'Name', fixed: 'left', render: name },
    { key: 'sessions', title: 'Sessions', align: 'right', render: (_, row) => row.sessions.length },
    { key: 'notes', title: 'Open notes', align: 'right', render: notes },
    { key: 'facts', title: 'Facts', align: 'right', render: (_, row) => row.facts?.length ?? 0 },
    { key: 'actions', title: 'Actions', fixed: 'right', render: tools },
  ];
  const extra = (
    <Button type="primary" icon={<icons.PlusOutlined />} onClick={() => setAdding(true)}>
      New workspace
    </Button>
  );
  const table = useResourceTable(
    workspaces,
    'workspaces',
    'No workspaces yet: add one with New workspace, then put sessions in it.',
  );
  const { heading, status: feedback } = pageStatus('Workspaces', status, polling, 'sessions');
  return (
    <>
      {heading}
      <ui.TableSection
        title="Workspaces"
        count={data && { shown: rows.length, noun: ['workspace', 'workspaces'] }}
        extra={extra}
        status={feedback}
      >
        <Table {...table} rowKey="id" columns={columns} dataSource={rows} />
      </ui.TableSection>
      <TextDialog
        open={adding}
        onClose={() => setAdding(false)}
        title="New workspace"
        effect="A workspace groups sessions for you; a session can be in several. It changes nothing in the sessions."
        label="Name"
        okText="Add workspace"
        actionKey={actions.NEW_WORKSPACE_KEY}
        submit={(name) => actions.create(act, name.trim(), refresh)}
      />
    </>
  );
}
