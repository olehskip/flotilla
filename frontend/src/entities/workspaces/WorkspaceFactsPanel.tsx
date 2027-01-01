import { editorControls, itemActions } from '../notes/editor';
import { StarFilled } from '@ant-design/icons';
import { Card, Empty, Flex, Input, Tag } from 'antd';
import { formatTimestamp, useAction, useConfirmAction } from '#board-ui';
import { useState } from 'react';
import { Link, sessionPath } from '../../app/router';
import { collapseTitle, type CollapseControl } from '../../ui/CollapseArrow';
import { MarkdownText } from '../../ui/MarkdownText';
import { reviewArtifactPath } from '../sessions/reviewArtifactPath';
import type { Workspace, WorkspaceFact, WorkspaceStarredFile } from './model';
import * as actions from './operations';

type Refresh = () => Promise<unknown>;
type AddProps = { workspaceId: string; refresh: Refresh; compact?: boolean };
type EditProps = { fact: WorkspaceFact; refresh: Refresh; onDone: () => void };

export function sharedStarredFilePath(file: WorkspaceStarredFile): string | null {
  const {
    sessions: [first],
    kind,
    value,
  } = file;
  return first ? reviewArtifactPath(sessionPath(first, 'specs'), kind, value) : null;
}

export { FactForm as AddWorkspaceFactForm };

function FactForm(props: AddProps | EditProps) {
  const act = useAction();
  const editing = 'fact' in props;
  const fact = editing ? props.fact : undefined;
  const label = fact && actions.factLabel(fact);
  const compact = !editing && (props.compact ?? false);
  const key = editing ? actions.factKey(props.fact.id) : actions.addFactKey(props.workspaceId);
  const [text, setText] = useState(fact?.text ?? '');
  const [source, setSource] = useState(fact?.source ?? '');
  const { field, onKeyDown, submit, render } = editorControls(
    act,
    key,
    text,
    save,
    editing ? props.onDone : undefined,
  );

  async function save() {
    const input = { text: text.trim() };
    if (submit.disabled || submit.loading) return;
    const value = source.trim();
    const added = value ? { ...input, source: value } : input;
    const outcome = editing
      ? await actions.editFact(act, props.fact, { ...input, source: value || null }, props.refresh)
      : await actions.addFact(act, props.workspaceId, added, props.refresh);
    if (outcome.status !== 'ok') return;
    if (editing) props.onDone();
    else {
      setText('');
      setSource('');
    }
  }

  const fields = (
    <>
      <Input.TextArea
        {...field(text, setText)}
        aria-label={editing ? `Text of fact ${label}` : 'New workspace fact'}
        placeholder={editing ? undefined : 'Add a shared fact…'}
        autoFocus={editing}
        autoSize={editing ? { minRows: 2, maxRows: 10 } : { minRows: 1, maxRows: compact ? 4 : 6 }}
        style={editing ? undefined : { flex: '1 1 220px' }}
        onKeyDown={onKeyDown}
      />
      <Input
        {...field(source, setSource)}
        aria-label={editing ? `Source of fact ${label}` : 'Fact source (optional)'}
        placeholder={editing ? 'Source (optional, e.g. path:line or URL)' : 'Source (optional)'}
        style={editing ? undefined : { flex: '0 1 220px' }}
        onPressEnter={save}
      />
    </>
  );
  return (
    <Flex vertical gap={6}>
      {render(fields, 'Add fact', { primary: true, wrap: compact })}
    </Flex>
  );
}

const timestamp = (value: string) => formatTimestamp(value) ?? value;

function FactRow({ fact, refresh }: { fact: WorkspaceFact; refresh: Refresh }) {
  const confirm = useConfirmAction();
  const [editing, setEditing] = useState(false);
  const label = actions.factLabel(fact);
  const created = timestamp(fact.ts);
  const times =
    `Added ${created}` + (fact.updated_ts ? ` · Updated ${timestamp(fact.updated_ts)}` : '');
  const remove = () => void actions.removeFact(confirm, fact, refresh);
  const loading = confirm.pending(actions.deleteFactKey(fact.id));
  const editor = <FactForm fact={fact} refresh={refresh} onDone={() => setEditing(false)} />;
  const details = (
    <>
      <MarkdownText text={fact.text} />
      <Flex gap={8} wrap align="center" style={{ marginTop: 4 }}>
        {fact.source && <Tag className="pk-mono">{fact.source}</Tag>}
        <span className="pk-text-secondary">by {fact.by}</span>
        <span className="pk-text-secondary" title={times}>
          {created}
        </span>
      </Flex>
    </>
  );
  return (
    <div className="flotilla-note" data-fact={fact.id}>
      <div className="flotilla-note-text">{editing ? editor : details}</div>
      {!editing && (
        <Flex gap={2} align="center">
          {itemActions('fact', label, () => setEditing(true), remove, loading)}
        </Flex>
      )}
    </div>
  );
}

const empty = (description: string) => (
  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={description} />
);

function starredItem(file: WorkspaceStarredFile) {
  const href = sharedStarredFilePath(file);
  const { kind, value, sessions } = file;
  const path = href ? (
    <Link to={href} className="pk-mono">
      {value}
    </Link>
  ) : (
    <span className="pk-mono">{value}</span>
  );
  const layout = { gap: 8, align: 'center', justify: 'space-between', wrap: true } as const;
  return (
    <Flex key={`${kind}:${value}`} role="listitem" {...layout}>
      <Flex gap={6} align="center" wrap>
        <StarFilled aria-hidden />
        {path}
      </Flex>
      <Flex gap={4} wrap>
        {sessions.map((name) => (
          <Tag key={name}>{name}</Tag>
        ))}
      </Flex>
    </Flex>
  );
}

export function SharedStarredFilesList({ starredFiles }: { starredFiles: WorkspaceStarredFile[] }) {
  if (!starredFiles.length) return empty('No starred files in this workspace yet');
  return (
    <Flex vertical gap={6} role="list" aria-label="Shared starred files">
      {starredFiles.map(starredItem)}
    </Flex>
  );
}

const title = (name: string, count: number) => (
  <Flex gap={8} align="baseline">
    <span>{name}</span>
    <span className="pk-text-secondary">{count}</span>
  </Flex>
);

type PanelProps = { workspace: Workspace; refresh: Refresh; collapse?: CollapseControl };

export function WorkspaceFactsPanel({ workspace, refresh, collapse }: PanelProps) {
  const facts = workspace.facts ?? [];
  const files = workspace.starred_files ?? [];
  const collapsed = collapse?.collapsed ?? false;
  const heading = 'Shared Facts';
  const list = facts.length ? (
    <div role="list" aria-label="Shared facts">
      {facts.map((fact) => (
        <div role="listitem" key={fact.id}>
          <FactRow fact={fact} refresh={refresh} />
        </div>
      ))}
    </div>
  ) : (
    empty('No shared facts yet: add a verified fact for sibling sessions.')
  );
  return (
    <Flex vertical gap={16}>
      <Card
        size="small"
        title={collapseTitle(title(heading, facts.length), collapse, heading)}
        styles={collapsed ? { body: { display: 'none' } } : undefined}
      >
        {!collapsed && (
          <Flex vertical gap={12}>
            {list}
            <FactForm workspaceId={workspace.id} refresh={refresh} />
          </Flex>
        )}
      </Card>
      <Card size="small" title={title('Shared Starred Files', files.length)}>
        <SharedStarredFilesList starredFiles={files} />
      </Card>
    </Flex>
  );
}
