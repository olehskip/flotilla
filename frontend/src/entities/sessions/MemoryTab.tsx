import * as icons from '@ant-design/icons';
import { AutoComplete, Button, Card, Empty, Flex, Form, Input, Tag } from 'antd';
import type { ButtonProps } from 'antd';
import * as ui from '#board-ui';
import { createElement, useCallback, useEffect, useState, type ReactNode } from 'react';
import { MarkdownText } from '../../ui/MarkdownText';
import { fetchMemory, type Memory, type MemoryFields, type MemoryFile } from './model';
import * as ops from './operations';

type Project = { name: string; refresh: () => Promise<unknown> };
type EditorProps = Project & { source?: MemoryFile | string; done: () => void };
const types = ['user', 'feedback', 'project', 'reference'].map((value) => ({ value }));
const fieldsOf = (file?: MemoryFile): MemoryFields => ({
  name: file?.name ?? '',
  description: file?.description ?? '',
  type: file?.type ?? '',
  text: file?.text ?? '',
});

/** A string source edits MEMORY.md, a file edits its changed fields, and no source creates a file. */
function MemoryEditor({ name, refresh, source, done }: EditorProps) {
  const act = ui.useAction();
  const index = typeof source === 'string';
  const original = index ? undefined : source;
  const before = fieldsOf(original);
  const [fields, setFields] = useState(index ? { ...before, text: source } : before);
  const [file, setFile] = useState(original?.file ?? '');
  const key = index
    ? ops.memoryIndexKey(name)
    : original
      ? ops.memoryKey(name, file)
      : ops.newMemoryKey(name);
  const pending = act.pending(key);
  const badName =
    source === undefined && (!/^[A-Za-z0-9_.-]+\.md$/.test(file) || file === 'MEMORY.md');
  async function save() {
    if (pending || badName) return;
    let result;
    if (index) result = await ops.saveIndex(act, name, fields.text, refresh);
    else if (!original) result = await ops.createMemory(act, name, file, fields, refresh);
    else {
      const changed: Partial<MemoryFields> = {};
      for (const key of Object.keys(fields) as (keyof MemoryFields)[]) {
        if (fields[key] !== before[key]) changed[key] = fields[key];
      }
      if (!Object.keys(changed).length) return done();
      result = await ops.saveMemory(act, name, file, changed, refresh);
    }
    if (result.status === 'ok') done();
  }
  function update(field: keyof MemoryFields | 'file', value: string) {
    if (field === 'file') setFile(value.trim());
    else setFields({ ...fields, [field]: value });
    act.clearError(key);
  }
  const input = (field: keyof MemoryFields | 'file', label: string) => ({
    'aria-label': label,
    value: field === 'file' ? file : fields[field],
    readOnly: pending,
    onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
      update(field, event.target.value),
  });
  const label = index ? 'Save index' : original ? 'Save memory' : 'Add memory';
  const { onKeyDown, actions } = ops.editorActions(act, key, label, save, done, {
    disabled: badName,
  });
  const body = input('text', index ? `MEMORY.md of ${name}` : 'Text');
  const text = (
    <Input.TextArea {...body} autoFocus={index} autoSize={{ minRows: 4, maxRows: 20 }} />
  );
  if (index) return createElement(Flex, { vertical: true, gap: 8, onKeyDown }, text, actions);
  const invalid = file && badName;
  const fileInput = { ...input('file', 'File'), autoFocus: true, style: { maxWidth: 360 } };
  const onChange = (type: string) => update('type', type);
  const typeInput = { value: fields.type, disabled: pending, onChange };
  return (
    <Form layout="vertical" component="div" onKeyDown={onKeyDown}>
      {!original && (
        <Form.Item
          label="File"
          help={invalid ? 'Letters, digits, _ . - and the .md ending' : undefined}
          validateStatus={invalid ? 'error' : undefined}
        >
          <Input {...fileInput} placeholder="build_checks.md" />
        </Form.Item>
      )}
      <Flex gap={12} wrap>
        <Form.Item label="Name" style={{ flex: '1 1 200px' }}>
          <Input {...input('name', 'Name')} autoFocus={!!original} />
        </Form.Item>
        <Form.Item label="Type" style={{ flex: '0 1 180px' }}>
          <AutoComplete aria-label="Type" options={types} {...typeInput} />
        </Form.Item>
      </Flex>
      <Form.Item label="Description">
        <Input {...input('description', 'Description')} />
      </Form.Item>
      <Form.Item label="Text (Markdown)">{text}</Form.Item>
      {actions}
    </Form>
  );
}

function action(label: ReactNode, icon: ReactNode, onClick: () => void, props: ButtonProps) {
  return createElement(Button, { icon, onClick, ...props }, label);
}

function MemoryCard({ file, ...project }: Project & { file: MemoryFile }) {
  const confirm = ui.useConfirmAction();
  const [editing, setEditing] = useState(false);
  const { name, refresh } = project;
  const { file: path, type, mtime, description, text } = file;
  const remove = () => void ops.deleteMemory(confirm, name, path, refresh);
  const extra = (
    <Flex gap={8} align="center">
      {type && <Tag>{type}</Tag>}
      <span className="pk-text-secondary">{ui.orEmpty(ui.formatTimestamp(mtime))}</span>
      {!editing && (
        <>
          {action('Edit', <icons.EditOutlined />, () => setEditing(true), {
            size: 'small',
            'aria-label': `Edit ${path}`,
          })}
          {action(null, <icons.DeleteOutlined />, remove, {
            'aria-label': `Delete ${path}`,
            size: 'small',
            danger: true,
            loading: confirm.pending(ops.deleteMemoryKey(name, path)),
          })}
        </>
      )}
    </Flex>
  );
  return (
    <Card size="small" title={file.name ?? path} extra={extra}>
      {editing ? (
        <MemoryEditor {...project} source={file} done={() => setEditing(false)} />
      ) : (
        <Flex vertical gap={8}>
          {description && <span className="pk-text-secondary">{description}</span>}
          <MarkdownText text={text} />
          <span className="pk-text-secondary pk-mono">{path}</span>
        </Flex>
      )}
    </Card>
  );
}

export function MemoryTab({ name }: { name: string }) {
  const memory = ui.useResource<Memory>();
  const { load, data } = memory;
  const confirm = ui.useConfirmAction();
  const [filter, setFilter] = useState('');
  const [adding, setAdding] = useState(false);
  const [editingIndex, setEditingIndex] = useState(false);
  const refresh = useCallback(() => load((signal) => fetchMemory(name, signal)), [load, name]);
  useEffect(() => void refresh(), [refresh]);
  const project = { name, refresh };
  const needle = filter.trim().toLowerCase();
  const matches = (value: string) => value.toLowerCase().includes(needle);
  const files = (data?.files ?? []).filter(
    (file) => !needle || matches(file.file) || Object.values(fieldsOf(file)).some(matches),
  );
  const undo = () => void ops.undoMemoryChange(confirm, name, refresh);
  const actions = (
    <>
      <ui.LiveStatus mode="snapshot" resource={memory} what={`Memory of ${name}`} />
      {action('New', <icons.PlusOutlined />, () => setAdding(true), { disabled: !data || adding })}
      {action('Edit index', <icons.EditOutlined />, () => setEditingIndex(true), {
        disabled: !data || editingIndex,
      })}
      {action('Undo', <icons.UndoOutlined />, undo, {
        disabled: !data,
        loading: confirm.pending(ops.undoMemoryKey(name)),
      })}
      {action('Reload', <icons.ReloadOutlined />, refresh, {
        'aria-label': 'Reload memory',
        loading: memory.loading,
      })}
    </>
  );
  const index = data?.index ?? '';
  return (
    <Flex vertical gap={16}>
      <ui.PageHeading actions={actions}>
        <h3>Memory</h3>
        {data && <span className="pk-text-secondary pk-mono pk-break">{data.dir}</span>}
      </ui.PageHeading>
      <ui.ResourceStatus resource={memory} onRetry={refresh} what="memory" />
      {adding && (
        <Card size="small" title="New memory">
          <MemoryEditor {...project} done={() => setAdding(false)} />
        </Card>
      )}
      {data && !index && !data.files.length && !editingIndex && !adding && (
        <Empty description="No memory for this project yet." />
      )}
      {(index || editingIndex) && (
        <Card size="small" title="MEMORY.md">
          {editingIndex ? (
            <MemoryEditor {...project} source={index} done={() => setEditingIndex(false)} />
          ) : (
            <MarkdownText text={index} />
          )}
        </Card>
      )}
      {!!data?.files.length && (
        <>
          <Input.Search
            aria-label="Filter memory files"
            placeholder="Filter by name, type, description or text"
            allowClear
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
            style={{ maxWidth: 420 }}
          />
          {!files.length && <Empty description="No memory file matches this filter." />}
        </>
      )}
      {files.map((file) => (
        <MemoryCard key={file.file} {...project} file={file} />
      ))}
    </Flex>
  );
}
