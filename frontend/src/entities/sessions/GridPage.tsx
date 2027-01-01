import { ReloadOutlined } from '@ant-design/icons';
import { Button, Flex } from 'antd';
import { LiveStatus } from '#board-ui';
import { Link } from '../../app/router';
import { useTab } from '../../app/tabs';
import { BOARD_POLL_MS, useBoard } from './board';
import { ChatGrid, GridControls, useGridColumns } from './ChatGrid';
import { backTarget } from './SessionPage';

/** The chats of the sessions in `?s=a,b,c` side by side, without a workspace (spec W6). */
export function GridPage() {
  const { board, workspaces, polling } = useBoard();
  const tab = useTab();
  const columns = useGridColumns();
  const names = (new URLSearchParams(tab.url.split('?')[1] ?? '').get('s') ?? '')
    .split(',')
    .map((name) => name.trim())
    .filter(Boolean);
  const back = backTarget(workspaces.data ?? [], tab.from);
  return (
    <>
      <div className="flotilla-page-head">
        <Link to={back.to}>← {back.label}</Link>
        <h1 className="flotilla-page-head-name pk-truncate">
          Chats of {names.length === 1 ? '1 session' : `${names.length} sessions`}
        </h1>
        <Flex gap={8} align="center" className="flotilla-pane-tools">
          <GridControls columns={columns} panes={names.length} />
          <LiveStatus mode="polling" resource={board} intervalMs={BOARD_POLL_MS} what="Sessions" />
          <Button
            size="small"
            icon={<ReloadOutlined />}
            aria-label="Refresh sessions"
            loading={polling.running}
            onClick={polling.refresh}
          />
        </Flex>
      </div>
      <ChatGrid names={names} cols={columns.query.cols} />
    </>
  );
}
