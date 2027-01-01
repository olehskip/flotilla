import { FolderOpenOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { formatTimestamp, useAction, useNow, useResource } from '#board-ui';
import { Alert, Card, Empty, Flex, Spin, Tag, Typography, theme } from 'antd';
import { Button, Form, Input, Radio, Select, Tooltip } from 'antd';
import { useCallback, useEffect, useId, useState, type ReactNode, type CSSProperties } from 'react';
import { sessionPath } from '../../app/router';
import { openTabs } from '../../app/tabs';
import { ToolButton } from '../../ui/HoverTooltip';
import { fetchWorkspaces, type Workspace } from '../workspaces/model';
import { SESSION_NAME_RE } from './childName';
import { DriverIcon } from './driver';
import * as native from './importSessions';
import { SUMMARY_CHARS, driverName } from './model';

export const IMPORT_SESSION_KEY = 'import-session';
const colors = { claude: 'orange', codex: 'blue', opencode: 'purple', antigravity: 'cyan' };
const conversationKey = (conv: native.ImportConversation) => `${conv.driver}:${conv.session_id}`;
const row = { justify: 'space-between', align: 'center' } as const;
const tagStyle = { margin: 0 };
const fieldStyle = { flex: '1 1 220px', marginBottom: 12 };
const smallText = { type: 'secondary', style: { fontSize: 12 } } as const;
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'} · `;
const errorAlert = (error: string | null) => error && <Alert type="error" showIcon title={error} />;

function discoveryCard(options: {
  title: string;
  flex: string;
  extra: ReactNode;
  filters?: ReactNode;
  error: string | null;
  warning?: ReactNode;
  loading: boolean;
  empty: string;
  items: ReactNode[];
}) {
  const { title, flex, extra, filters, error, warning, loading, empty, items } = options;
  const blank = <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={empty} />;
  const spinner = (
    <Flex justify="center" style={{ padding: 24 }}>
      <Spin />
    </Flex>
  );
  return (
    <Card size="small" title={title} style={{ flex, minWidth: 0 }} extra={extra}>
      <Flex vertical gap={8}>
        {filters}
        {errorAlert(error)}
        {warning}
        <Flex vertical gap={6} style={{ maxHeight: 260, overflowY: 'auto' }}>
          {loading ? spinner : items.length ? items : blank}
        </Flex>
      </Flex>
    </Card>
  );
}

type Draft = Pick<native.ImportSessionRequest, 'name' | 'workspace' | 'path'> & {
  query: string;
  driver?: native.ImportDriver;
  input: string;
  selectedKey?: string;
  summary: string;
};
const initial: Draft = { query: '', input: '', path: '', summary: '' };

export function ImportSessionPanel(props: {
  open: boolean;
  workspaces?: Workspace[];
  refreshBoard: () => Promise<unknown>;
  onClose: () => void;
}) {
  const { open, workspaces, refreshBoard, onClose } = props;
  const { token } = theme.useToken();
  const { run, pending, error, clearError } = useAction();
  const submitting = pending(IMPORT_SESSION_KEY);
  const now = useNow(30_000);
  const id = useId();
  const [draft, setDraft] = useState(initial);
  const patch = (change: Partial<Draft>) => setDraft((prev) => ({ ...prev, ...change }));
  const { query, driver, input, path, selectedKey, name, workspace, summary } = draft;
  const [search, setSearch] = useState('');
  const projects = useResource<native.ImportProjectsResponse>();
  const sessions = useResource<native.ImportSessionsResponse>();
  const { load: loadProjects, reset: resetProjects } = projects;
  const { data, load: loadSessions, reset: resetSessions } = sessions;
  const { data: fallback, load: loadWorkspaces } = useResource<Workspace[]>();
  const canonical = data?.path;
  const suggested = data?.suggested_name ?? '';

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(query.trim()), 200);
    return () => window.clearTimeout(timer);
  }, [query]);
  const rescan = useCallback(
    () => loadProjects((signal) => native.fetchImportProjects(signal, { driver, q: search })),
    [loadProjects, driver, search],
  );
  const reload = useCallback(
    () => loadSessions((signal) => native.fetchImportSessions(signal, { path, driver })),
    [loadSessions, path, driver],
  );
  useEffect(() => {
    if (open) void rescan();
  }, [open, rescan]);
  useEffect(() => {
    if (open && path) void reload();
  }, [open, path, reload]);
  useEffect(() => {
    if (open && workspaces === undefined) void loadWorkspaces(fetchWorkspaces);
  }, [open, workspaces, loadWorkspaces]);
  useEffect(() => {
    if (open) return;
    resetProjects();
    resetSessions();
    setDraft(initial);
    setSearch('');
    clearError(IMPORT_SESSION_KEY);
  }, [open, resetProjects, resetSessions, clearError]);
  useEffect(() => {
    if (canonical) setDraft((prev) => ({ ...prev, name: undefined }));
  }, [canonical]);

  function openPath(raw: string) {
    const next = raw.trim();
    if (!next) return;
    clearError(IMPORT_SESSION_KEY);
    patch({ input: next, path: next, selectedKey: undefined });
    if (next === path) void reload();
    else {
      resetSessions();
      patch({ name: undefined });
    }
  }
  const selected = data?.sessions.find(
    (c) => conversationKey(c) === selectedKey && c.already_imported_as === null,
  );
  const trimmedName = (name ?? suggested).trim();
  const invalid = !!trimmedName && !SESSION_NAME_RE.test(trimmedName);
  const canImport = !!selected && !!data?.exists && !submitting && !invalid;
  async function handleImport() {
    if (!canImport || !selected || !data) return;
    const { session_id, driver } = selected;
    const body: native.ImportSessionRequest = { path: data.path, driver, session_id };
    if (trimmedName) body.name = trimmedName;
    if (workspace) body.workspace = workspace;
    if (summary.trim()) body.summary = summary.trim();
    const submit = (signal: AbortSignal) => native.importSession(body, signal);
    const outcome = await run(IMPORT_SESSION_KEY, submit, {
      name: 'Import',
      target: trimmedName || session_id,
      timeoutMs: 120_000,
      success: null,
      refresh: refreshBoard,
      inlineError: true,
    });
    if (outcome.status === 'ok') {
      onClose();
      openTabs([sessionPath(outcome.value.name)]);
    }
  }

  function itemStyle(active: boolean, imported = false): CSSProperties {
    const background = imported ? token.colorFillQuaternary : token.colorBgContainer;
    return {
      display: 'flex',
      padding: '8px 10px',
      borderRadius: token.borderRadius,
      border: `1px solid ${active ? token.colorPrimary : token.colorBorderSecondary}`,
      background: active ? token.controlItemBgActive : background,
      cursor: submitting || imported ? 'not-allowed' : 'pointer',
    };
  }
  function time(ts: string, className?: string) {
    return (
      <Tooltip title={formatTimestamp(ts) ?? ts}>
        <span className={className}>{native.formatRelativeTime(ts, now)}</span>
      </Tooltip>
    );
  }
  function driverTag(driver: native.ImportDriver, label: ReactNode = driverName(driver)) {
    return (
      <Tag key={driver} color={colors[driver]} style={tagStyle}>
        {label}
      </Tag>
    );
  }

  function pathLabel(path: string, style: CSSProperties) {
    return (
      <span className="pk-mono pk-truncate" title={path} style={style}>
        {path}
      </span>
    );
  }
  function projectItem(project: native.ImportProject) {
    const { path: folder, drivers, exists, session_count, latest_ts } = project;
    const active = path === folder || canonical === folder;
    const choose = () => openPath(folder);
    const column = { flexDirection: 'column', gap: 4, width: '100%' } as const;
    const font = { textAlign: 'left', color: token.colorText, font: 'inherit' } as const;
    const style = { ...itemStyle(active), ...column, ...font };
    const missingStyle = { margin: 0, flexShrink: 0 };
    return (
      <button key={folder} type="button" disabled={submitting} onClick={choose} style={style}>
        <Flex {...row} gap={8}>
          {pathLabel(folder, { fontWeight: active ? 600 : 500 })}
          {!exists && (
            <Tag color="warning" style={missingStyle}>
              missing
            </Tag>
          )}
        </Flex>
        <Flex {...row} gap={8} wrap="wrap">
          <Flex gap={4} wrap="wrap" align="center">
            {drivers.map((d) => driverTag(d))}
          </Flex>
          <span className="pk-text-secondary">
            {count(session_count, 'session')}
            {time(latest_ts)}
          </span>
        </Flex>
      </button>
    );
  }

  function conversationItem(conv: native.ImportConversation) {
    const key = conversationKey(conv);
    const { driver, model, already_imported_as: alias, session_id } = conv;
    const imported = alias !== null;
    const checked = !!selected && selectedKey === key;
    const disabled = imported || submitting;
    const title = conv.title.trim();
    const label = title || 'Untitled conversation';
    const muted = title ? {} : { type: 'secondary' as const, italic: true };
    const select = () => {
      if (disabled) return;
      clearError(IMPORT_SESSION_KEY);
      patch({ selectedKey: key });
    };
    const radio = { role: 'radio', 'aria-checked': checked, 'aria-disabled': disabled };
    const tabIndex = disabled ? -1 : 0;
    function press(event: React.KeyboardEvent) {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      select();
    }
    const layout = { alignItems: 'flex-start', gap: 8, opacity: imported ? 0.72 : 1 };
    const style = { ...itemStyle(checked, imported), ...layout };
    const interaction = { tabIndex, onClick: select, onKeyDown: press };
    return (
      <div key={key} {...radio} {...interaction} style={style}>
        <Radio checked={checked} disabled={disabled} tabIndex={-1} style={{ marginTop: 2 }} />
        <Flex vertical gap={4} style={{ flex: 1, minWidth: 0 }}>
          <Flex {...row} gap={6} wrap="wrap">
            <Flex gap={6} align="center" wrap="wrap">
              {driverTag(
                driver,
                <Flex align="center" gap={4}>
                  <DriverIcon driver={driver} />
                  <span>{driverName(driver)}</span>
                </Flex>,
              )}
              {model && (
                <Tag className="pk-mono" style={tagStyle}>
                  {model}
                </Tag>
              )}
              {imported && <Tag style={tagStyle}>Already on board as {alias}</Tag>}
            </Flex>
            {time(conv.updated_ts, 'pk-text-secondary')}
          </Flex>
          <Typography.Text ellipsis={{ tooltip: label }} {...muted}>
            {label}
          </Typography.Text>
          <span className="pk-text-secondary">
            {count(conv.message_count, 'message')}
            <span className="pk-mono" title={session_id}>
              {session_id}
            </span>
          </span>
        </Flex>
      </div>
    );
  }

  const drivers = projects.data?.drivers ?? native.IMPORT_DRIVERS;
  function text(field: 'name' | 'query' | 'input' | 'summary', placeholder: string) {
    return {
      id: field === 'query' ? undefined : `${id}-${field === 'input' ? 'path' : field}`,
      value: draft[field] ?? suggested,
      placeholder,
      onChange: ({ target }: { target: { value: string } }) => {
        if (field === 'name') clearError(IMPORT_SESSION_KEY);
        patch({ [field]: target.value });
      },
    };
  }
  const controls = { disabled: submitting, allowClear: true };
  const filter = { ...controls, 'aria-label': 'Filter by driver', placeholder: 'All drivers' };
  const searchProps = text('query', 'Search projects...');
  const queryProps = { ...controls, ...searchProps, style: { flex: '1 1 180px' } };

  const choices = workspaces ?? fallback ?? [];
  const options = choices.map((ws) => ({ value: ws.id, label: ws.name }));
  const help = '1–48 lowercase letters, digits, - or _, starting with a letter or digit.';
  const validation = invalid ? { validateStatus: 'error' as const, help } : {};
  const nameProps = text('name', suggested || 'auto-suggested');
  const selectProps = { id: `${id}-workspace`, allowClear: true, placeholder: 'None' };
  const choose = (workspace: string) => patch({ workspace });
  const picker = <Select {...selectProps} value={workspace} options={options} onChange={choose} />;
  const autoSize = { minRows: 2, maxRows: 4 };
  const summaryStyle = { flex: '1 1 100%', marginBottom: 8 };
  const summaryProps = text('summary', "Optional summary of this session's work");
  const area = <Input.TextArea {...summaryProps} autoSize={autoSize} maxLength={SUMMARY_CHARS} />;
  const load = () => openPath(input);
  const loadProps = { disabled: submitting || !input.trim(), loading: sessions.loading };
  const pathProps = text(
    'input',
    'Enter or paste a folder path (e.g. ~/projects/app or /path/to/repo)',
  );
  type FieldProps = React.ComponentProps<typeof Form.Item>;
  type Control = React.ReactElement<{ id?: string }>;
  function field(label: string, control: Control, props: FieldProps = {}) {
    return (
      <Form.Item label={label} htmlFor={control.props.id} style={fieldStyle} {...props}>
        {control}
      </Form.Item>
    );
  }
  const driverOptions = drivers.map((value) => ({ value, label: driverName(value) }));
  const selectDriver = (driver: native.ImportDriver) => patch({ driver });
  const filterProps = { ...filter, value: driver, style: { width: 150 }, options: driverOptions };
  const filters = (
    <Flex gap={8} wrap="wrap">
      <Input {...queryProps} aria-label="Search projects" prefix={<SearchOutlined />} />
      <Select {...filterProps} onChange={selectDriver} />
    </Flex>
  );
  const refresh = { disabled: submitting || projects.loading, onClick: rescan };
  const projectItems = projects.data?.projects.map(projectItem) ?? [];
  const folders = discoveryCard({
    title: 'Discovered projects',
    flex: '1 1 360px',
    extra: <ToolButton label="Rescan local projects" icon={<ReloadOutlined />} {...refresh} />,
    filters,
    error: projects.error,
    loading: projects.loading && !projectItems.length,
    items: projectItems,
    empty:
      search || driver
        ? 'No discovered projects match the current filter.'
        : 'No local agent projects discovered yet.',
  });
  const conversations = discoveryCard({
    title: 'Conversations',
    flex: '1.35 1 440px',
    extra: canonical
      ? pathLabel(canonical, { maxWidth: 260, display: 'inline-block', verticalAlign: 'bottom' })
      : null,
    error: sessions.error,
    warning: data && !data.exists && (
      <Alert
        type="warning"
        showIcon
        title="Directory does not exist on disk"
        description="Restore this directory before importing any of its conversations."
      />
    ),
    loading: !!path && sessions.loading && !data,
    items: data?.sessions.map(conversationItem) ?? [],
    empty: !path
      ? 'Select a project on the left or enter a folder path above.'
      : `No resumable ${driver ? driverName(driver) + ' ' : ''}conversations found in this folder.`,
  });

  return (
    <Flex vertical gap={12}>
      <Typography.Text type="secondary">
        Discover native conversations from local agent storage without modifying native files, or
        enter a folder path directly to resume an existing conversation as a Flotilla session.
      </Typography.Text>
      <Flex gap={8} wrap="wrap" align="center">
        <Input
          {...controls}
          {...pathProps}
          aria-label="Project folder path"
          prefix={<FolderOpenOutlined />}
          style={{ flex: '1 1 320px' }}
          onPressEnter={load}
        />
        <Button {...loadProps} onClick={load}>
          Load conversations
        </Button>
      </Flex>
      <Flex gap={12} wrap="wrap" align="stretch">
        {folders}
        {conversations}
      </Flex>
      {selected ? (
        <Card size="small" title="Import settings">
          <Form layout="vertical" component="div" disabled={submitting}>
            <Flex gap={12} wrap="wrap">
              {field('Session name', <Input {...nameProps} />, validation)}
              {field('Workspace (optional)', picker)}
              {field('Summary (optional)', area, { style: summaryStyle })}
            </Flex>
          </Form>
          <Typography.Text {...smallText}>
            Close any standalone CLI currently using this conversation before resuming it in
            Flotilla.
          </Typography.Text>
        </Card>
      ) : (
        <Typography.Text {...smallText}>
          Select an available conversation above to configure its session name, workspace, and
          summary. Close any standalone CLI using that conversation before resuming it.
        </Typography.Text>
      )}
      {errorAlert(error(IMPORT_SESSION_KEY))}
      <Flex justify="end" gap={8} style={{ paddingTop: 4 }}>
        <Button disabled={submitting} onClick={onClose}>
          Close
        </Button>
        <Button type="primary" loading={submitting} disabled={!canImport} onClick={handleImport}>
          Import &amp; Resume
        </Button>
      </Flex>
    </Flex>
  );
}
