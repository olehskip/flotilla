import { MinusCircleOutlined } from '@ant-design/icons';
import { Button, Empty, Flex, Segmented, Select, Spin } from 'antd';
import { LiveStatus, ResourceStatus, useAction } from '#board-ui';
import { useSyncExternalStore } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { Link, WORKSPACE_TABS, navigate, workspacePath, type WorkspaceTab } from '../../app/router';
import { usePageActive } from '../../app/tabs';
import { getSharedValue, subscribeUiStateKey, updateSharedValue } from '../../app/uiState';
import type { CollapseControl } from '../../ui/CollapseArrow';
import { sessionOf } from '../messages/model';
import { MessagesTab } from '../messages/MessagesTab';
import { notesCount } from '../notes/model';
import { NotesPanel } from '../notes/NotesPanel';
import { ChatGrid, GridControls, useGridColumns } from '../sessions/ChatGrid';
import { BOARD_POLL_MS, useBoard } from '../sessions/board';
import { boardRows, type SessionRow } from '../sessions/model';
import { SessionLink } from '../sessions/SessionLink';
import { SessionsTable, useSessionsQuery } from '../sessions/SessionsTable';
import type { Workspace } from './model';
import { setSessions, workspaceSessionsKey } from './operations';
import { WorkspaceFactsPanel } from './WorkspaceFactsPanel';
import { WorkspaceActions } from './WorkspacesPage';

type SessionProps = { workspace: Workspace; collapse: CollapseControl };

function WorkspaceSessions({ workspace, collapse }: SessionProps) {
  const { board, refresh } = useBoard();
  const act = useAction();
  const query = useSessionsQuery();
  const { id, name, sessions } = workspace;
  const pending = act.pending(workspaceSessionsKey(id));
  const update = (names: string[]) => void setSessions(act, workspace, names, refresh);
  const all = board.data ? boardRows(board.data) : [];
  const member = (row: SessionRow) => sessions.includes(row.name);
  const options = all
    .filter((row) => !member(row))
    .map(({ name }) => ({ value: name, label: name }));
  const picker = (
    <Select<string>
      aria-label={`Add a session to ${name}`}
      placeholder="Add a session"
      showSearch={{ optionFilterProp: 'label' }}
      value={null}
      options={options}
      onChange={(value) => update([...sessions, value])}
      loading={pending}
      disabled={pending}
      style={{ minWidth: 220 }}
    />
  );
  function remove(_: unknown, row: SessionRow) {
    const label = `Remove ${row.name} from ${name}`;
    const onClick = () => update(sessions.filter((s) => s !== row.name));
    const icon = <MinusCircleOutlined />;
    return (
      <span onClick={(event) => event.stopPropagation()}>
        <HoverTooltip title={label}>
          <Button aria-label={label} icon={icon} loading={pending} onClick={onClick} />
        </HoverTooltip>
      </span>
    );
  }
  return (
    <SessionsTable
      title={`Sessions in ${name}`}
      rows={all.filter(member)}
      query={query}
      workspaceFilter={false}
      extraColumns={[{ key: 'remove', title: 'Workspace', render: remove }]}
      extra={picker}
      collapse={collapse}
      empty="No sessions in this workspace yet: add some with the picker above."
    />
  );
}

const EMPTY_BLOCKS: Record<string, boolean> = {};
const subscribe = (listener: () => void) => subscribeUiStateKey('workspace_blocks', listener);
const getBlocks = () => getSharedValue('workspace_blocks') ?? EMPTY_BLOCKS;

export function WorkspacePage({ id, tab }: { id: string; tab: WorkspaceTab }) {
  const { board, workspaces, polling, refresh } = useBoard();
  const enabled = usePageActive();
  const columns = useGridColumns();
  const blocks = useSyncExternalStore(subscribe, getBlocks);
  const key = `${id}:${tab}`;
  const collapsed = !!blocks[key];
  const onToggle = () =>
    updateSharedValue('workspace_blocks', (prev) => ({ ...prev, [key]: !collapsed }));
  const collapse = { collapsed, onToggle };
  const panel = { refresh, collapse };
  const workspace = workspaces.data?.find((item) => item.id === id);
  const status = { resource: workspaces, intervalMs: BOARD_POLL_MS };
  if (!workspace)
    return workspaces.data ? (
      <Empty description={`no workspace ${id}`}>
        <Link to="/workspaces">Back to the workspaces</Link>
      </Empty>
    ) : (
      <>
        <ResourceStatus {...status} onRetry={polling.refresh} what="workspaces" />
        <Spin />
      </>
    );
  const { name, sessions, notes, facts } = workspace;
  const labels = {
    chats: 'Chats',
    sessions: `Sessions (${sessions.length})`,
    notes: `Notes (${notesCount(notes)})`,
    facts: `Facts (${facts?.length ?? 0})`,
    messages: 'Messages',
  };
  const messages = { workspace: id, title: `Messages of ${name}`, enabled, collapse, renderEnd };
  const names = new Set(Object.keys(board.data?.sessions ?? {}));
  function renderEnd(end: string) {
    const link = <SessionLink end={end} sessions={names} />;
    return sessions.includes(sessionOf(end)) ? <strong>{link}</strong> : link;
  }
  return (
    <>
      <div className="flotilla-page-head">
        <Link to="/workspaces">←</Link>
        <h1 className="flotilla-page-head-name pk-truncate">{name}</h1>
        <div className="flotilla-scroll-x">
          <Segmented<WorkspaceTab>
            aria-label={`Tabs of ${name}`}
            value={tab}
            onChange={(value) => navigate(workspacePath(id, value))}
            options={WORKSPACE_TABS.map((value) => ({ value, label: labels[value] }))}
          />
        </div>
        <Flex gap={8} align="center" className="flotilla-pane-tools">
          {tab === 'chats' && <GridControls columns={columns} panes={sessions.length} />}
          <LiveStatus mode="polling" {...status} what={`Workspace ${name}`} />
          <WorkspaceActions
            workspace={workspace}
            refresh={refresh}
            onDeleted={() => navigate('/workspaces', { replace: true })}
            menu={{ onRefresh: polling.refresh }}
          />
        </Flex>
      </div>
      {tab === 'chats' && <ChatGrid names={sessions} cols={columns.query.cols} />}
      {tab === 'sessions' && <WorkspaceSessions workspace={workspace} collapse={collapse} />}
      {tab === 'notes' && <NotesPanel owner={{ workspace: id }} notes={notes} {...panel} />}
      {tab === 'facts' && <WorkspaceFactsPanel workspace={workspace} {...panel} />}
      {tab === 'messages' && <MessagesTab card {...messages} />}
    </>
  );
}
