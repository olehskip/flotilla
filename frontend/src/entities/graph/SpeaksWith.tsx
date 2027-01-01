import { useResourceTable } from '../sessions/sessionCells';
import { ShareAltOutlined } from '@ant-design/icons';
import * as UI from '#board-ui';
import { Badge, Button, Flex, Input, Modal, Table, Tag } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useCallback, useEffect, useLayoutEffect, useState } from 'react';
import { PeekButton } from '../../app/Peek';
import { useQuickSwitcherOpen } from '../../app/QuickSwitcher';
import { useOptionalBoard } from '../sessions/board';
import { sessionStatusInfo } from '../sessions/model';
import { SessionLink } from '../sessions/SessionLink';
import { EVERYONE, fetchEditableGraph, isDirect, pairKey, pairLabel, speaksRows } from './model';
import type { EditableGraph, Pair } from './model';
import { AddPairRow, ManagePair, confirmRemovePair, removePairKey } from './pairs';

export const SPEAKS_POLL_MS = 10_000;
type Refresh = () => Promise<unknown>;
type PeerSource = { name: string; sessions: string[]; pairs: Pair[] | undefined };
type EditorProps = PeerSource & { refresh: Refresh; compact?: boolean };
const everyone = 'everyone (*)';

function usePeers({ name, sessions, pairs, refresh }: EditorProps) {
  const confirm = UI.useConfirmAction();
  const board = useOptionalBoard()?.board.data?.sessions;
  const isolated = new Set(Object.keys(board ?? {}).filter((id) => board?.[id]?.isolated));
  const disabled = !!board?.[name]?.isolated;
  const known = new Set(sessions);
  const rows = speaksRows(pairs ?? [], name, sessions, isolated).map(({ peer, behind }) => {
    const direct = behind.find((pair) => isDirect(pair, name, peer));
    const pair: Pair = [name, peer];
    const link = (close?: () => void) =>
      peer === EVERYONE ? (
        everyone
      ) : (
        <SessionLink peek end={peer} sessions={known} onNavigate={close} />
      );
    const actions = (signal?: AbortSignal) =>
      direct ? (
        <Flex gap={4} wrap={!signal} align="center">
          <ManagePair pair={direct} refresh={refresh} />
          <Button
            size="small"
            danger
            aria-label={`Remove pair ${pairLabel(pair)}`}
            loading={confirm.pending(removePairKey(pair))}
            onClick={() => void confirmRemovePair(confirm, pair, refresh, signal)}
          >
            Remove
          </Button>
        </Flex>
      ) : (
        <UI.EmptyValue />
      );
    const tags = (via: string) =>
      behind.map((p) => (
        <Tag key={pairKey(p)}>
          {isDirect(p, name, peer) ? 'direct pair' : `${via} ${pairLabel(p)}`}
        </Tag>
      ));
    return { peer, direct, behind, session: board?.[peer], link, actions, tags };
  });
  const peers = rows.map((row) => row.peer).filter((peer) => peer !== EVERYONE);
  const empty = disabled
    ? `${name} is isolated and cannot message other sessions.`
    : `graph.json lets ${name} message nobody.`;
  const add = { sessions, fixed: name, refresh, disabled };
  return { rows, peers, empty, add, disabled };
}

export function SpeaksWith({ name, refresh }: { name: string; refresh?: Refresh }) {
  const graph = UI.useResource<EditableGraph>();
  const { data } = graph;
  const load = (poll?: AbortSignal) =>
    graph.load((own) => fetchEditableGraph(false, poll ? AbortSignal.any([own, poll]) : own));
  UI.usePolling(load, { intervalMs: SPEAKS_POLL_MS, timeoutMs: 10_000 });
  const sessions = data?.nodes.flatMap((n) => (n.flotilla ? [n.id] : [])).sort() ?? [];
  const reload = () => Promise.all([load(), refresh?.()]);
  const source = { name, sessions, pairs: data?.pairs, refresh: reload };
  const { rows, peers, empty, add, disabled } = usePeers(source);
  const table = useResourceTable(graph, 'sessions', empty);
  const columns: ColumnsType<(typeof rows)[number]> = [
    { key: 'peer', title: 'Session', render: (_, row) => row.link() },
    {
      key: 'behind',
      title: 'Allowed by',
      render: (_, row) => (
        <Flex gap={4} wrap>
          {row.tags('through')}
        </Flex>
      ),
    },
    { key: 'remove', title: 'Remove', render: (_, row) => row.actions() },
  ];
  const status = { resource: graph, intervalMs: SPEAKS_POLL_MS };
  const extra = (
    <>
      <UI.LiveStatus mode="polling" {...status} what={`Peers of ${name}`} />
      {disabled && <Tag color="purple">isolated</Tag>}
      {data && <AddPairRow {...add} />}
    </>
  );
  const count = data ? { shown: peers.length, noun: 'sessions' } : undefined;
  return (
    <UI.TableSection title="Speaks with" headingLevel={3} card={false} count={count} extra={extra}>
      <Table {...table} rowKey="peer" columns={columns} dataSource={rows} />
    </UI.TableSection>
  );
}

export function SpeaksWithEditor(props: EditorProps) {
  const { name, pairs, compact = false } = props;
  const { rows, peers, empty, add, disabled } = usePeers(props);
  const switcherOpen = useQuickSwitcherOpen();
  const [editor, setEditor] = useState<AbortController>();
  const [query, setQuery] = useState('');
  const close = useCallback(() => {
    editor?.abort();
    setEditor(undefined);
  }, [editor]);
  useLayoutEffect(() => {
    if (switcherOpen && editor) close();
  }, [switcherOpen, editor, close]);
  useEffect(() => () => editor?.abort(), [editor]);
  const show = () => {
    setQuery('');
    setEditor(new AbortController());
  };
  const count = peers.length;
  const hasAll = rows.length > count;
  const title = disabled ? 'isolated' : count ? peers.join(', ') : 'nobody';
  const search = query.trim().toLowerCase();
  const filtered = (editor ? rows : [])
    .filter(({ peer, session }) => {
      const label = peer === EVERYONE ? everyone : peer.toLowerCase();
      return label.includes(search) || session?.summary?.toLowerCase().includes(search);
    })
    .sort((a, b) => Number(!!b.direct) - Number(!!a.direct));
  function renderPeer(row: (typeof rows)[number]) {
    const { peer, session, link, direct, actions, behind, tags } = row;
    const status = session?.running ? sessionStatusInfo({ status: session.status }) : null;
    const className = direct ? 'flotilla-speaks-direct' : 'flotilla-speaks-wildcards';
    return (
      <li key={peer} className="flotilla-speaks-peer">
        <Flex vertical gap={4} className="flotilla-speaks-peer-info">
          <Flex gap={4} align="center" wrap>
            {peer === EVERYONE ? everyone : <span className="pk-break">{link(close)}</span>}
            {session && <Tag color={status?.color}>{status?.label ?? 'stopped'}</Tag>}
          </Flex>
          {session?.summary && (
            <span className="pk-text-secondary pk-truncate">{session.summary}</span>
          )}
        </Flex>
        <Flex vertical align="end" gap={4} className={className}>
          {direct ? actions(editor?.signal) : tags('via')}
          {direct && behind.length > 1 && <Tag>also via *</Tag>}
        </Flex>
      </li>
    );
  }
  const heading = (
    <Flex gap={8} wrap align="center">
      <span className="pk-break">Speaks with · {name}</span>
      <span aria-hidden="true">
        <Badge count={count} showZero overflowCount={Number.MAX_SAFE_INTEGER} />
      </span>
      {disabled && (
        <Tag color="purple" aria-hidden="true">
          isolated
        </Tag>
      )}
    </Flex>
  );
  const suffix = disabled ? ' (isolated)' : pairs ? ` (${hasAll ? 'all' : count})` : '';
  const dialog = { title: heading, open: !!editor, onCancel: close, footer: null, width: 640 };
  const noPeers = rows.length ? 'No matching peers' : empty;
  const searchProps = { 'aria-label': 'Search peers', placeholder: 'Search peers', value: query };
  const control = (
    <>
      <Button
        size="small"
        type={compact && count ? 'default' : 'text'}
        icon={<ShareAltOutlined />}
        aria-label={`${compact ? 'Speaks' : 'Edit speaks'} with of ${name}`}
        aria-haspopup="dialog"
        title={compact ? `Speaks with: ${title}` : undefined}
        onClick={show}
      >
        {compact && `Speaks with${suffix}`}
      </Button>
      {!switcherOpen && (
        <Modal {...dialog} destroyOnHidden>
          {editor && (
            <Flex vertical gap={12}>
              <AddPairRow {...add} fullWidth />
              <Input allowClear {...searchProps} onChange={(e) => setQuery(e.target.value)} />
              {filtered.length ? (
                <ul className="flotilla-speaks-peers" aria-label={`${count} reachable sessions`}>
                  {filtered.map(renderPeer)}
                </ul>
              ) : (
                <span className="pk-text-secondary">{noPeers}</span>
              )}
            </Flex>
          )}
        </Modal>
      )}
    </>
  );
  if (compact) return control;
  function summary() {
    if (disabled) return <Tag color="purple">isolated</Tag>;
    if (!pairs) return <UI.EmptyValue />;
    if (!rows.length) return <UI.EmptyValue>nobody</UI.EmptyValue>;
    if (hasAll) return <Tag title={title}>{everyone}</Tag>;
    return (
      <>
        {peers.slice(0, 2).map((peer) => (
          <Tag key={peer}>
            {peer}
            <PeekButton name={peer} />
          </Tag>
        ))}
        {count > 2 && <Tag title={title}>+{count - 2}</Tag>}
      </>
    );
  }
  return (
    <Flex gap={4} wrap align="center">
      {summary()}
      {control}
    </Flex>
  );
}
