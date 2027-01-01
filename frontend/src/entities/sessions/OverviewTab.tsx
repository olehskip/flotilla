import { useSessionResource } from './useSessionResource';
import { VSCodeLink } from '../../app/VSCodeLink';
import { StartedByLink } from './SessionLink';
import { Button, Card, Descriptions, Flex, Table, Tag, Tooltip, Typography } from 'antd';
import { useState, type ReactNode } from 'react';
import type { ColumnsType } from 'antd/es/table';
import * as ui from '#board-ui';
import { EmptyValue, orEmpty, formatTimestamp } from '#board-ui';
import { Link, sessionPath, workspacePath } from '../../app/router';
import { useNarrow } from '../../ui/useNarrow';
import { MarkdownText } from '../../ui/MarkdownText';
import { SpeaksWith } from '../graph/SpeaksWith';
import type { Workspace } from '../workspaces/model';
import { AddWorkspaceFactForm, SharedStarredFilesList } from '../workspaces/WorkspaceFactsPanel';
import { useBoard } from './board';
import * as cells from './cells';
import { sessionCells, useResourceTable } from './sessionCells';
import { formatBytes } from './ChatImages';
import { formatCount, formatDuration } from './format';
import { HandoffDialog } from './HandoffDialog';
import * as model from './model';
import type { SessionRow, Snapshot } from './model';
import { restore, restoreKey } from './operations';

export const SNAPSHOTS_POLL_MS = 10_000;

type Props = { session: SessionRow; refresh: () => Promise<unknown> };

export function OverviewTab({ session, refresh }: Props) {
  const { workspaces } = useBoard();
  const memberWorkspaces = (workspaces.data ?? []).filter(
    (workspace) =>
      session.workspaces.includes(workspace.id) || workspace.sessions.includes(session.name),
  );
  return (
    <Flex vertical gap={16}>
      <OverviewFields session={session} />
      {memberWorkspaces.length > 0 && (
        <Flex vertical gap={12}>
          <Typography.Title level={5} style={{ margin: 0 }}>
            Workspace shared facts
          </Typography.Title>
          {memberWorkspaces.map((workspace) => (
            <WorkspaceCard key={workspace.id} {...{ workspace, refresh }} />
          ))}
        </Flex>
      )}
      <SpeaksWith name={session.name} refresh={refresh} />
      {model.can(session, 'snapshots') && <SnapshotsTable session={session} refresh={refresh} />}
    </Flex>
  );
}

type CardProps = { workspace: Workspace; refresh: Props['refresh'] };
function WorkspaceCard({ workspace, refresh }: CardProps) {
  const { id, name } = workspace;
  const facts = workspace.facts ?? [];
  const files = workspace.starred_files ?? [];
  const to = workspacePath(id, 'facts');
  const title = (
    <Flex gap={8} align="baseline">
      <Link to={to}>{name}</Link>
      <span className="pk-text-secondary">
        {facts.length} {facts.length === 1 ? 'fact' : 'facts'}
      </span>
    </Flex>
  );
  return (
    <Card size="small" title={title} extra={<Link to={to}>Facts tab</Link>}>
      <Flex vertical gap={12}>
        {facts.length === 0 ? (
          <Typography.Text type="secondary">No shared facts yet.</Typography.Text>
        ) : (
          <Flex vertical gap={8} role="list" aria-label={`Shared facts of ${name}`}>
            {facts.map((fact) => (
              <div key={fact.id} role="listitem">
                <MarkdownText text={fact.text} />
                <Flex gap={8} wrap align="center">
                  {fact.source && <Tag className="pk-mono">{fact.source}</Tag>}
                  <span className="pk-text-secondary">by {fact.by}</span>
                  <span className="pk-text-secondary">{formatTimestamp(fact.ts) ?? fact.ts}</span>
                </Flex>
              </div>
            ))}
          </Flex>
        )}
        <AddWorkspaceFactForm workspaceId={id} refresh={refresh} compact />
        {files.length > 0 && (
          <Flex vertical gap={6}>
            <Typography.Text strong>Shared starred files</Typography.Text>
            <SharedStarredFilesList starredFiles={files} />
          </Flex>
        )}
      </Flex>
    </Card>
  );
}

function SnapshotsTable({ session, refresh }: Props) {
  const { name } = session;
  const confirm = ui.useConfirmAction();
  const [handoff, setHandoff] = useState<string | null>(null);
  const { resource: snapshots, polling } = useSessionResource(
    (signal) => model.fetchSnapshots(name, signal),
    { intervalMs: SNAPSHOTS_POLL_MS, timeoutMs: 10_000, scope: session.driver },
  );
  const title = `Snapshots of ${name}`;
  const live = { resource: snapshots, intervalMs: SNAPSHOTS_POLL_MS, what: title };
  const rows = snapshots.data ?? [];
  const empty = 'No snapshots yet: Safe compact saves one.';
  const tableProps = useResourceTable(snapshots, 'snapshots', empty);
  const afterRestore = () => Promise.all([refresh(), polling.refresh()]);
  function column(
    key: string,
    title: string,
    render: (row: Snapshot) => ReactNode,
    align?: 'right',
  ): ColumnsType<Snapshot>[number] {
    return { key, title, align, render: (_, row) => render(row) };
  }
  const percent = (pct: number | null) => (pct === null ? <EmptyValue /> : `${Math.round(pct)}%`);
  const columns: ColumnsType<Snapshot> = [
    { key: 'version', title: 'Version', dataIndex: 'version', fixed: 'left' },
    column('ts', 'Time', (row) => model.snapshotTime(row.ts)),
    column('model', 'Model', (row) => orEmpty(row.model)),
    column('context', 'Context', (row) => percent(row.context_pct), 'right'),
    column('cost', 'Cost', (row) => <cells.Cost usd={row.cost_usd} />, 'right'),
    column('bytes', 'Size', (row) => formatBytes(row.bytes), 'right'),
    { key: 'reason', title: 'Reason', dataIndex: 'reason' },
    column('commit', 'flotilla commit', ({ flotilla_commit: commit }) =>
      commit ? (
        <span className="pk-mono" title={commit}>
          {commit.slice(0, 7)}
        </span>
      ) : (
        <EmptyValue />
      ),
    ),
    column('restore', 'Restore', (row) => {
      if (row.driver && row.driver !== session.driver)
        return <span className="pk-text-secondary">Requires {model.driverName(row.driver)}</span>;
      return (
        <Button
          size="small"
          aria-label={`Restore ${name} to ${row.version}`}
          loading={confirm.pending(restoreKey(name, row.version))}
          onClick={() => void restore(confirm, session, row, afterRestore)}
        >
          Restore
        </Button>
      );
    }),
    column('handoff', 'Handoff', (row) =>
      row.handoff ? (
        <Button
          size="small"
          aria-label={`Handoff of ${name} ${row.version}`}
          onClick={() => setHandoff(row.version)}
        >
          Handoff
        </Button>
      ) : row.handoff_reason ? (
        <Tooltip title={row.handoff_reason}>
          <Tag color="warning">No handoff</Tag>
        </Tooltip>
      ) : null,
    ),
  ];
  return (
    <ui.TableSection
      title={title}
      headingLevel={3}
      card={false}
      count={snapshots.data ? { shown: rows.length, noun: 'snapshots' } : undefined}
      extra={<ui.LiveStatus mode="polling" {...live} />}
    >
      <Table rowKey="version" {...tableProps} columns={columns} dataSource={rows} />
      {handoff !== null && (
        <HandoffDialog name={name} version={handoff} onClose={() => setHandoff(null)} />
      )}
    </ui.TableSection>
  );
}

function OverviewFields({ session: row }: { session: SessionRow }) {
  const narrow = useNarrow();
  const { AutoReloadStatusSummary: Reload, AutoHibernateStatusSummary: Hibernate } = cells;
  const { parent, started_by, repo, usage, harness, mcp_activity: mcp } = row;
  const { auto_reload_status: reload, auto_hibernate_status: hibernate } = row;
  const { isolated, state, status, activity, attention, cost } = sessionCells(row);
  const capabilities = model.CAPABILITIES.filter((flag) => model.can(row, flag))
    .map((flag) => flag.replace('_', ' '))
    .join(', ');
  const mono = (text?: string | null, empty?: string) =>
    text ? <span className="pk-mono">{text}</span> : <EmptyValue>{empty}</EmptyValue>;
  const folder = (path: string) => (
    <span className="pk-mono pk-break">
      {path}
      <VSCodeLink path={path} />
    </span>
  );
  const items: { key: string; label: string; children: ReactNode }[] = [];
  function field(key: string, label: string, children: ReactNode = <EmptyValue />) {
    items.push({ key, label, children });
  }
  if (started_by)
    field('started_by', 'Started by', <StartedByLink source={started_by} prefix={false} />);
  if (parent) {
    field('parent', 'Parent', <Link to={sessionPath(parent)}>{parent}</Link>);
    field('title', 'Title', orEmpty(row.title));
    field('isolated', 'Isolated', isolated || 'no');
    field('notify_parent', 'Tell parent on answer', row.notify_parent ? 'yes' : 'no');
  }
  field('driver', 'Driver', row.driver);
  field('capabilities', 'Can', capabilities || <EmptyValue>nothing reported</EmptyValue>);
  field('role', 'Role', row.role);
  field('claude_name', "Claude's name", mono(row.claude_name, 'none'));
  field('model', 'Model', orEmpty(row.model));
  field('effort', 'Effort', orEmpty(row.effort));
  field('attention', 'Attention', attention);
  field('activity', 'Activity', activity);
  field('dir', 'Folder', folder(row.dir));
  field('repo', 'Git repo', repo ? folder(repo) : <EmptyValue>no worktree</EmptyValue>);
  field('branch', 'Branch', mono(row.branch));
  field('started', 'Started', orEmpty(formatTimestamp(row.started)));
  field('state', 'State', state);
  field('status', 'Status', status);
  field('session_id', 'Session id', mono(row.session_id));
  field('harness', 'Harness', <cells.HarnessTag harness={harness} />);
  field('loaded', 'Harness loaded', orEmpty(formatTimestamp(harness.loaded)));
  field('since', 'Harness stale since', orEmpty(formatTimestamp(harness.since)));
  field('auto_reload', 'Auto-reload', reload ? <Reload status={reload} /> : undefined);
  field(
    'auto_hibernate',
    'Auto-hibernate',
    hibernate ? <Hibernate status={hibernate} /> : undefined,
  );
  field('mcp', 'MCP', mcp ? <cells.McpActivitySummary activity={mcp} maxRecent={5} /> : undefined);
  field('busy', 'Busy time', formatDuration(usage.busy_s));
  field('model_time', 'Model time', formatDuration(usage.model_s));
  field('tools', 'Tool time', formatDuration(usage.tools_s));
  field('wall', 'Wall time', formatDuration(usage.wall_s));
  field('tokens', 'Tokens', formatCount(model.tokenTotal(usage.tokens)));
  field('cost', 'Cost', cost);
  if (narrow) {
    // On a phone a plain list of labels over values, which wrap within the page (spec MB1).
    return (
      <div className="flotilla-fields">
        {items.map((item) => (
          <div key={item.key} className="flotilla-field">
            <span className="pk-text-secondary">{item.label}</span>
            <div className="flotilla-field-value">{item.children}</div>
          </div>
        ))}
      </div>
    );
  }
  return <Descriptions bordered size="small" column={{ xs: 1, md: 2 }} items={items} />;
}
