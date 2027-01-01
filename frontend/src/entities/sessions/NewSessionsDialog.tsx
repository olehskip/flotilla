import { modalLock } from './operations';
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons';
import * as UI from 'antd';
import { useAction } from '#board-ui';
import { useState, type ChangeEvent, type ReactElement } from 'react';
import { sessionPath } from '../../app/router';
import { openTabs } from '../../app/tabs';
import { useNarrow } from '../../ui/useNarrow';
import type { Workspace } from '../workspaces/model';
import { IMPORT_SESSION_KEY, ImportSessionPanel } from './ImportSessionPanel';
import * as api from './model';
import type { Board, NewSession, NewSessionResult } from './model';
import { defaultEffortPlaceholder } from './modelEffort';

const key = 'new-sessions';
type Driver = NewSession['driver'];
type Draft = Omit<Required<NewSession>, 'dir' | 'effort'> & {
  id: number;
  dir: string | null;
  effort: api.Effort | null;
};
const defaultModels: Partial<Record<Driver, string>> = { claude: 'opus' };
const defaultModel = (driver: Driver) => defaultModels[driver] ?? '';
const options = <T extends string>(values: readonly T[]) =>
  values.map((value) => ({ value, label: value }));
const defaultDirs: Partial<Record<Driver, string>> = {
  opencode: import.meta.env.VITE_FLOTILLA_OPENCODE_TRIAL_DIR,
};
const folder = ({ dir, driver }: Draft) => dir ?? defaultDirs[driver] ?? '';
const rowName = (draft: Draft) => draft.name.trim();
let nextDraftId = 1;
const emptyDraft = (): Draft => ({
  id: nextDraftId++,
  name: '',
  driver: 'claude',
  role: 'worker',
  model: defaultModel('claude'),
  effort: null,
  dir: null,
  repo: '',
  base: '',
  task: '',
  summary: '',
  speaks_to: [],
});

function toRequest(draft: Draft, capabilities?: api.Capabilities): NewSession {
  const { driver, role, speaks_to, effort, task, summary } = draft;
  const row: NewSession = { name: rowName(draft), driver, role, speaks_to };
  if (capabilities?.set_model && draft.model.trim()) row.model = draft.model.trim();
  if (effort && capabilities?.set_effort) row.effort = effort;
  const dir = folder(draft).trim();
  if (dir) row.dir = dir;
  if (draft.repo.trim()) {
    row.repo = draft.repo.trim();
    if (draft.base.trim()) row.base = draft.base.trim();
  }
  if (task.trim()) row.task = task;
  if (summary.trim()) row.summary = summary;
  return row;
}

type Props = {
  open: boolean;
  onClose: () => void;
  sessions: string[];
  workspaces?: Workspace[];
  refreshBoard: () => Promise<unknown>;
  driverModels?: Board['driver_models'];
  defaultEfforts?: Board['default_efforts'];
  driverCapabilities: NonNullable<Board['driver_capabilities']>;
};
export function NewSessionsDialog(props: Props) {
  const { open, onClose, sessions, workspaces, refreshBoard } = props;
  const act = useAction();
  const [mode, setMode] = useState<'new' | 'import'>('new');
  const narrow = useNarrow();
  const [drafts, setDrafts] = useState<Draft[]>(() => [emptyDraft()]);
  const [results, setResults] = useState<NewSessionResult[]>([]);
  const pending = act.pending(key);
  const busy = pending || act.pending(IMPORT_SESSION_KEY);
  const error = act.error(key);
  const count = drafts.length;
  const knownNames = (rows: Draft[]) => new Set([...sessions, ...rows.map(rowName)]);
  const names = [...knownNames(drafts)].sort();
  const capabilities = props.driverCapabilities;
  const drivers = api.DRIVERS.filter((driver) => capabilities[driver]).map((value) => ({
    value,
    label: api.driverName(value),
  }));

  function update(id: number, patch?: Partial<Draft>) {
    if (patch) act.clearError(key);
    setDrafts((current) => {
      const rows = patch
        ? current.map((row) => (row.id === id ? { ...row, ...patch } : row))
        : current.filter((row) => row.id !== id);
      if (patch && patch.name === undefined) return rows;
      const known = knownNames(rows);
      return rows.map((row) => ({
        ...row,
        speaks_to: row.speaks_to.filter((name) => known.has(name)),
      }));
    });
  }

  async function start(signal: AbortSignal) {
    const reply = await api.createSessions(
      drafts.map((draft) => toRequest(draft, capabilities[draft.driver])),
      signal,
    );
    const started = new Set(reply.filter((row) => row.ok).map((row) => row.name));
    setResults(reply);
    setDrafts((current) => current.filter((row) => !started.has(rowName(row))));
    if (reply.length && reply.every((row) => row.ok)) onClose();
    if (started.size) openTabs([...started].map((name) => sessionPath(name)));
    return reply;
  }
  const submit = () =>
    void act.run(key, start, {
      name: 'Start',
      target: count === 1 ? rowName(drafts[0]) : `${count} sessions`,
      timeoutMs: 120_000,
      success: null,
      refresh: refreshBoard,
      inlineError: true,
    });
  function reset(visible: boolean) {
    if (visible) return;
    setMode('new');
    setDrafts([emptyDraft()]);
    setResults([]);
    act.clearError(key);
    act.clearError(IMPORT_SESSION_KEY);
  }

  function renderRow(draft: Draft, index: number) {
    const { driver, model, effort } = draft;
    const reported = props.driverModels?.[driver];
    const name = rowName(draft);
    const peers = names.filter((peer) => peer && peer !== name);
    const edit = (patch: Partial<Draft>) => update(draft.id, patch);
    const changeDriver = (driver: Driver) =>
      edit({
        driver,
        model: defaultModel(driver),
        effort: capabilities[driver]?.set_effort ? effort : null,
      });
    const id = (field: string) => `new-session-${draft.id}-${field}`;

    const item = (
      label: string,
      width: number | null,
      control: ReactElement<{ id: string }>,
      tooltip?: string,
    ) => {
      const htmlFor = control.props.id;
      const style = width ? { width } : { flex: '1 1 100%' };
      const required = htmlFor === id('name') || undefined;
      return (
        <UI.Form.Item {...{ label, htmlFor, style, required, tooltip }}>{control}</UI.Form.Item>
      );
    };
    function input(
      field: 'name' | 'dir' | 'repo' | 'base' | 'summary' | 'task',
      placeholder?: string,
    ) {
      const onChange = ({ target }: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
        edit({ [field]: target.value });
      const binding = {
        id: id(field),
        placeholder,
        value: draft[field] ?? folder(draft),
        onChange,
      };
      if (field !== 'task' && field !== 'summary') return <UI.Input {...binding} />;
      const maxLength = field === 'summary' ? api.SUMMARY_CHARS : undefined;
      return (
        <UI.Input.TextArea
          {...binding}
          autoSize={{ minRows: 2, maxRows: 8 }}
          maxLength={maxLength}
        />
      );
    }
    const repoInput = input('repo', 'Local folder, group/project, or git@ / https:// URL');
    const repoHint =
      'Optional: local folder, GitLab path (e.g. group/project), or git@ / https:// URL. Creates a worktree on branch flotilla/<name>.';
    function select<K extends 'role' | 'speaks_to' | 'model'>(field: K) {
      return {
        id: id(field === 'speaks_to' ? 'speaks' : field),
        value: draft[field],
        onChange: (value: Draft[K]) => edit({ [field]: value }),
      };
    }
    const driverSelect = (
      <UI.Select id={id('driver')} value={driver} options={drivers} onChange={changeDriver} />
    );
    const roleSelect = <UI.Select {...select('role')} options={options(api.ROLES)} />;
    const modelInput = capabilities[driver]?.set_model && (
      <UI.AutoComplete
        {...select('model')}
        placeholder={defaultModel(driver) || 'default'}
        options={api.driverModelOptions(reported) ?? api.MODEL_SUGGESTIONS[driver]}
        popupMatchSelectWidth={narrow}
      />
    );
    const effortSelect = capabilities[driver]?.set_effort && (
      <UI.Select<api.Effort>
        id={id('effort')}
        allowClear
        placeholder={defaultEffortPlaceholder(driver, model, reported, props.defaultEfforts)}
        value={effort ?? undefined}
        options={options(api.EFFORTS)}
        onChange={(effort) => edit({ effort: effort ?? null })}
      />
    );
    const peerSelect = (
      <UI.Select
        {...select('speaks_to')}
        mode="multiple"
        allowClear
        placeholder="nobody"
        options={options(peers)}
      />
    );
    const remove = (
      <UI.Button
        type="text"
        aria-label={`Remove row ${index + 1}`}
        icon={<DeleteOutlined />}
        disabled={pending}
        onClick={() => update(draft.id)}
      />
    );
    return (
      <UI.Card key={draft.id} size="small" title={name || `Row ${index + 1}`} extra={remove}>
        <UI.Form layout="vertical" component="div" disabled={pending}>
          <UI.Flex gap={12} wrap>
            {item('Name', 160, input('name'))}
            {item('Driver', 140, driverSelect, 'The agent system the session runs on')}
            {item('Role', 130, roleSelect)}
            {modelInput && item('Model', 240, modelInput)}
            {effortSelect && item('Effort', 150, effortSelect)}
            {item('Folder', 240, input('dir', `sessions/${name || '<name>'}`))}
            {item('Git repo for a worktree', 320, repoInput, repoHint)}
            {draft.repo.trim() &&
              item('Git base (optional)', 200, input('base', 'Branch, tag, or commit'))}
            {item('Speaks to', 280, peerSelect)}
            {item('Summary', null, input('summary'))}
            {item('Task', null, input('task', 'none: the agent waits for a prompt'))}
          </UI.Flex>
        </UI.Form>
      </UI.Card>
    );
  }
  return (
    <UI.Modal
      title="New sessions"
      open={open}
      onCancel={onClose}
      footer={mode === 'import' ? null : undefined}
      onOk={submit}
      okText={count <= 1 ? 'Start session' : `Start ${count} sessions`}
      okButtonProps={{ disabled: !count || !drafts.every(rowName) }}
      confirmLoading={pending}
      {...modalLock(busy)}
      cancelText="Close"
      afterOpenChange={reset}
      width={1100}
    >
      <UI.Flex vertical gap={12}>
        <div>
          <UI.Segmented
            value={mode}
            disabled={busy}
            options={[
              { label: 'New sessions', value: 'new' },
              { label: 'Import existing', value: 'import' },
            ]}
            onChange={(value) => setMode(value as 'new' | 'import')}
          />
        </div>
        {mode === 'import' ? (
          <ImportSessionPanel {...{ open, workspaces, refreshBoard, onClose }} />
        ) : (
          <>
            <p>
              Each row starts a session on its runner with the speaking contract, in order. OpenCode
              uses its configured permissions. The other agents run with permissions skipped and use
              the account&apos;s model credits. A row with a git repo first creates the worktree and
              the branch <span className="pk-mono">flotilla/&lt;name&gt;</span> in that repo. The
              graph.json edges of every row are added before the first session starts.
            </p>
            {results.map((result) => (
              <UI.Alert
                key={result.name}
                type={result.ok ? 'success' : 'error'}
                showIcon
                title={result.name}
                description={result.ok ? result.message : result.detail}
              />
            ))}
            {error && <UI.Typography.Text type="danger">{error}</UI.Typography.Text>}
            {drafts.map(renderRow)}
            <div>
              <UI.Button
                icon={<PlusOutlined />}
                disabled={pending}
                onClick={() => setDrafts((current) => [...current, emptyDraft()])}
              >
                Add row
              </UI.Button>
            </div>
          </>
        )}
      </UI.Flex>
    </UI.Modal>
  );
}
