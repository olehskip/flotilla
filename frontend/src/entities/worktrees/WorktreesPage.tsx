import { useResourceTable } from '../sessions/sessionCells';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import * as UI from '#board-ui';
import { Alert, Button, Card, Checkbox, Flex, Select, Table, Tag, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useState, type ReactNode } from 'react';
import { ApiError, deleteJSON, getJSON, postJSON } from '../../api/http';
import { Link, sessionPath } from '../../app/router';
import { usePageActive } from '../../app/tabs';
import { useBoard } from '../sessions/board';
import * as inventory from './model';
import type { Worktree, WorktreeFilter, WorktreeInventory, PruneResult } from './model';

const POLL_MS = 30_000;

const TRIAGE_META: readonly { key: inventory.TriageCategory; label: string; color: string }[] = [
  { key: 'safe_to_prune', label: 'Safe to prune', color: 'green' },
  { key: 'dirty', label: 'Dirty', color: 'warning' },
  { key: 'unmerged', label: 'Unmerged', color: 'orange' },
  { key: 'orphan', label: 'Orphan', color: 'default' },
];

const { Text } = Typography;
const controls = { gap: 8, align: 'center', wrap: true } as const;
const removalKey = (row: Worktree) => `remove-worktree:${row.id}`;

function conflictsCell({ conflicts }: Worktree) {
  if (!conflicts) return 'Unavailable';
  if (!conflicts.length) return 'None detected';
  return (
    <Flex vertical gap={6}>
      {conflicts.map(({ branch, path, owner, files }) => {
        const key = JSON.stringify([branch, path, owner ?? null]);
        return (
          <Flex key={key} vertical gap={2} title={path}>
            <Flex gap={4} align="center" wrap>
              <Text strong>Possible conflict with {branch ?? path}</Text>
              {owner && <Tag>{owner}</Tag>}
            </Flex>
            {!!files?.length && (
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {files.map((file) => (
                  <li key={file}>
                    <Text className="pk-mono">{file}</Text>
                  </li>
                ))}
              </ul>
            )}
          </Flex>
        );
      })}
    </Flex>
  );
}

function column(key: string, title: string, cell: (row: Worktree) => ReactNode) {
  return { key, title, render: (_: unknown, row: Worktree) => cell(row) };
}

export function WorktreesPage() {
  const active = usePageActive();
  const { board } = useBoard();
  const confirm = UI.useConfirmAction();
  const [inspectConflicts, setInspectConflicts] = useState(false);
  const [repo, setRepo] = useState<string | null>(null);
  const [staleTriage, setStaleTriage] = useState<WorktreeFilter['staleTriage']>('all');
  const [conflictsOnly, setConflictsOnly] = useState(false);
  const [pruneResult, setPruneResult] = useState<PruneResult | null>(null);
  const url = `/api/worktrees?conflicts=${inspectConflicts}`;
  const { resource, polling } = useSessionResource(
    (signal) => getJSON<WorktreeInventory>(url, signal),
    { intervalMs: POLL_MS, enabled: active, timeoutMs: 20_000, scope: String(inspectConflicts) },
  );
  const refresh = useRefresh(polling);
  const rows = resource.data?.worktrees ?? [];
  const counts = inventory.triageCounts(rows);
  const repos = Array.from(new Set(rows.map((row) => row.repo).filter(Boolean))).sort((a, b) =>
    a.localeCompare(b),
  );
  const filteredRows = inventory.filterWorktrees(rows, { repo, conflictsOnly, staleTriage });
  const table = useResourceTable(resource, 'worktrees', 'No worktrees');
  const sessions = Object.entries(board.data?.sessions ?? {});
  function ownerCell({ owner_session_id: id, owner, managed }: Worktree) {
    const name = id && sessions.find(([, session]) => session?.id === id)?.[0];
    const node = name ? <Link to={sessionPath(name)}>{name}</Link> : owner;
    if (managed) return node || 'Unknown';
    if (!node) return 'External';
    return (
      <Flex gap={4} align="center" wrap>
        {node}
        <Tag>External</Tag>
      </Flex>
    );
  }

  function inspect(enabled: boolean) {
    if (enabled)
      resource.update(
        (data) => data && { worktrees: data.worktrees.map((row) => ({ ...row, conflicts: null })) },
      );
    else setConflictsOnly(false);
    setInspectConflicts(enabled);
  }
  function filterConflicts(checked: boolean) {
    setConflictsOnly(checked);
    if (checked && !inspectConflicts) inspect(true);
  }

  const remove = async (row: Worktree) => {
    const common = { key: removalKey(row), name: 'Remove worktree', danger: true, refresh };
    const path = `/api/worktrees/${encodeURIComponent(row.id)}`;

    const result = await confirm.run<string | null>({
      ...common,
      title: 'Remove worktree?',
      effect: <>{row.path} will be removed. Its Git branch will be kept.</>,
      okText: 'Remove',
      action: async (signal) => {
        try {
          await deleteJSON<inventory.RemovedWorktree>(path, signal);
          return null;
        } catch (error) {
          if (
            error instanceof ApiError &&
            error.status === 409 &&
            (error.message.startsWith('worktree is dirty') ||
              error.message.startsWith('worktree is unmerged'))
          ) {
            return error.message;
          }
          throw error;
        }
      },
      success: (refusal) => (refusal === null ? 'Worktree removed' : null),
    });
    if (result.status !== 'ok' || result.value === null) return;
    await confirm.run({
      ...common,
      title: 'Force remove worktree?',
      effect: (
        <Flex vertical gap={8}>
          <div>{result.value}</div>
          <div>
            Force removing {row.path} discards uncommitted changes. Its Git branch will be kept.
          </div>
        </Flex>
      ),
      okText: 'Force remove',
      action: (signal) => deleteJSON<inventory.RemovedWorktree>(`${path}?force=true`, signal),
      success: 'Worktree removed',
    });
  };

  const prune = async () => {
    const result = await confirm.run({
      key: 'prune-worktrees',
      name: 'Prune worktrees',
      title: 'Prune stale worktrees?',
      effect: 'Flotilla will try to remove stale managed worktrees using the safe removal checks.',
      okText: 'Prune',
      danger: true,
      refresh,
      action: (signal) => postJSON<PruneResult>('/api/worktrees/prune', {}, signal),
    });
    if (result.status === 'ok') setPruneResult(result.value);
  };

  const columns: ColumnsType<Worktree> = [
    column('path', 'Worktree', ({ path, branch }) => (
      <Flex vertical>
        <Text className="pk-mono" style={{ overflowWrap: 'anywhere' }}>
          {path}
        </Text>
        <Text type="secondary">{branch ?? 'Detached HEAD'}</Text>
      </Flex>
    )),
    column('owner', 'Owner', ownerCell),
    column('status', 'Status', ({ primary, stale, active, dirty_count: dirty }) => (
      <Flex gap={4} wrap>
        {primary && <Tag>Primary</Tag>}
        {stale && <Tag color="warning">Stale</Tag>}
        {active && <Tag color="processing">Active</Tag>}
        {dirty !== null && dirty > 0 ? (
          <Tag color="warning">Dirty ({dirty})</Tag>
        ) : (
          <Tag>{dirty === null ? 'Changes unknown' : 'Clean'}</Tag>
        )}
      </Flex>
    )),
    column('base', 'Base', ({ base, ahead, behind, merged, merged_by }) => (
      <Flex vertical gap={4}>
        {base && <Text className="pk-mono">{base}</Text>}
        <span>Ahead {ahead ?? '—'}</span>
        <span>Behind {behind ?? '—'}</span>
        {merged && (
          <div>
            <Tag color="success">{merged_by === 'content' ? 'Merged (squash)' : 'Merged'}</Tag>
          </div>
        )}
      </Flex>
    )),
    column('triage', 'Triage', ({ triage }) => {
      const meta = TRIAGE_META.find((item) => item.key === triage);
      return meta ? <Tag color={meta.color}>{meta.label}</Tag> : '—';
    }),
  ];
  if (inspectConflicts) columns.push(column('conflicts', 'Merge conflicts', conflictsCell));
  columns.push(
    column('actions', 'Actions', (row) =>
      row.managed && !row.active ? (
        <Button danger loading={confirm.pending(removalKey(row))} onClick={() => void remove(row)}>
          Remove
        </Button>
      ) : null,
    ),
  );
  const check = (label: string, checked: boolean, set: (value: boolean) => void) => (
    <Checkbox checked={checked} onChange={(event) => set(event.target.checked)}>
      {label}
    </Checkbox>
  );
  const canPrune = rows.some((row) => row.managed && row.stale && !row.active);
  const pruneButton = {
    danger: true,
    loading: confirm.pending('prune-worktrees'),
    disabled: !canPrune,
  };
  const count = resource.data && {
    shown: filteredRows.length,
    total: rows.length,
    noun: ['worktree', 'worktrees'] as [string, string],
  };
  const statusProps = { resource, intervalMs: POLL_MS, onRetry: polling.refresh };
  const status = <UI.ResourceStatus {...statusProps} what="worktrees" />;
  return (
    <>
      <UI.PageHeading actions={null}>
        <h1>Worktrees</h1>
      </UI.PageHeading>
      <Card size="small" style={{ marginBottom: 12 }}>
        <Flex {...controls}>
          <Text strong>Stale worktree triage</Text>
          {TRIAGE_META.map(({ key, label, color }) => {
            const activeBucket = staleTriage === key;
            return (
              <Button
                key={key}
                size="small"
                type={activeBucket ? 'primary' : 'default'}
                aria-pressed={activeBucket}
                onClick={() => setStaleTriage((prev) => (prev === key ? 'all' : key))}
              >
                <Flex gap={6} align="center">
                  <span>{label}</span>
                  <Tag color={activeBucket ? undefined : color} style={{ marginInlineEnd: 0 }}>
                    {counts[key]}
                  </Tag>
                </Flex>
              </Button>
            );
          })}
          {staleTriage !== 'all' && (
            <Button size="small" type="link" onClick={() => setStaleTriage('all')}>
              Clear
            </Button>
          )}
        </Flex>
      </Card>
      <UI.TableSection
        count={count}
        extra={
          <Flex {...controls}>
            {check('Check merge conflicts', inspectConflicts, inspect)}
            <Button onClick={polling.refresh}>Refresh</Button>
            <Button {...pruneButton} onClick={prune}>
              Prune
            </Button>
          </Flex>
        }
        toolbar={
          <Flex {...controls}>
            <Select<string>
              aria-label="Filter by repository"
              allowClear
              placeholder="All repositories"
              style={{ minWidth: 220 }}
              value={repo ?? undefined}
              options={repos.map((repo) => ({ value: repo, label: repo }))}
              onChange={(value) => setRepo(value ?? null)}
            />
            <Select<WorktreeFilter['staleTriage']>
              aria-label="Stale triage filter"
              style={{ minWidth: 160 }}
              value={staleTriage}
              options={[
                { value: 'all', label: 'All worktrees' },
                { value: 'stale', label: 'All stale' },
                ...TRIAGE_META.map(({ key, label }) => ({ value: key, label })),
              ]}
              onChange={setStaleTriage}
            />
            {check('Conflicts only', conflictsOnly, filterConflicts)}
          </Flex>
        }
        status={status}
      >
        {pruneResult && (
          <Alert
            type={pruneResult.refused.length ? 'warning' : 'success'}
            title={`Pruned ${pruneResult.removed.length} worktree(s)`}
            description={
              pruneResult.refused.length > 0 && (
                <ul>
                  {pruneResult.refused.map(({ id, reason }) => (
                    <li key={id}>
                      {rows.find((row) => row.id === id)?.path ?? id} — {reason}
                    </li>
                  ))}
                </ul>
              )
            }
            closable={{ onClose: () => setPruneResult(null) }}
            showIcon
          />
        )}
        <Table {...table} rowKey="id" columns={columns} dataSource={filteredRows} />
      </UI.TableSection>
    </>
  );
}
