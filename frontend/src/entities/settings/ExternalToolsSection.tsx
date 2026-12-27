import { EmptyValue } from '#board-ui';
import { Alert, Button, Flex, Table, type TableProps, Tag, Typography } from 'antd';
import { useEffect } from 'react';
import type { StartupWarning, ToolCategory, ToolStatus } from './model';
import { refreshDoctorTools, useDoctorTools } from './toolsStore';

const CATEGORY_LABELS: Record<ToolCategory, string> = {
  required: 'Required',
  driver: 'Driver',
  optional: 'Optional',
};

const COLUMNS: TableProps<ToolStatus>['columns'] = [
  {
    title: 'Tool',
    dataIndex: 'name',
    key: 'name',
    render: (name: string) => <code>{name}</code>,
  },
  {
    title: 'Category',
    dataIndex: 'category',
    key: 'category',
    render: (category: ToolCategory) => <Tag>{CATEGORY_LABELS[category]}</Tag>,
  },
  {
    title: 'Status',
    dataIndex: 'available',
    key: 'available',
    render: (available: boolean, row: ToolStatus) => (
      <Tag color={available ? 'success' : row.category === 'required' ? 'error' : 'default'}>
        {available ? 'Installed' : 'Missing'}
      </Tag>
    ),
  },
  {
    title: 'Version',
    dataIndex: 'version',
    key: 'version',
    render: (version: string | null) => version ?? <EmptyValue />,
  },
  {
    title: 'Path / Install hint',
    key: 'details',
    render: (_: unknown, row: ToolStatus) =>
      row.available ? (
        row.path ? (
          <code>{row.path}</code>
        ) : (
          <EmptyValue />
        )
      ) : (
        <Typography.Text type="secondary">{row.install_hint}</Typography.Text>
      ),
  },
];

function StartupWarningsSummary({ warnings }: { warnings: readonly StartupWarning[] }) {
  if (warnings.length === 0) return null;
  return (
    <div className="flotilla-doctor-summary" aria-label="Startup doctor warnings">
      <Typography.Text strong>Startup doctor warnings ({warnings.length})</Typography.Text>
      {warnings.map((warning) => (
        <div key={warning.id} className="flotilla-doctor-summary-item">
          <Flex align="center" gap={8} wrap>
            <Tag color={warning.severity === 'error' ? 'error' : 'warning'}>{warning.severity}</Tag>
            <Typography.Text strong>{warning.title}</Typography.Text>
          </Flex>
          <Typography.Text>{warning.detail}</Typography.Text>
          <Typography.Text type="secondary">{warning.fix_hint}</Typography.Text>
        </div>
      ))}
    </div>
  );
}

/** Display startup doctor warnings, host tool availability, paths, versions, and install hints. */
export function ExternalToolsSection({ active }: { active: boolean }) {
  const tools = useDoctorTools();

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    void refreshDoctorTools(false, controller.signal);
    return () => {
      controller.abort();
    };
  }, [active]);

  const forceRefresh = () => {
    void refreshDoctorTools(true);
  };

  const warnings = tools.data?.startup_warnings ?? [];

  return (
    <section aria-labelledby="external-tools">
      <Flex vertical gap={12}>
        <Flex justify="space-between" align="center" gap={8} wrap>
          <Typography.Title id="external-tools" level={3} style={{ margin: 0 }}>
            External tools &amp; dependencies
          </Typography.Title>
          <Button
            aria-label="Re-check (Refresh external tools)"
            title="Refresh external tools"
            onClick={forceRefresh}
            loading={tools.loading}
          >
            Re-check
          </Button>
        </Flex>
        <Typography.Text type="secondary">
          Host binaries resolved on <code>PATH</code> (excluding Flotilla shims). Cached for 60 s;
          use Re-check (Refresh) to re-probe immediately.
        </Typography.Text>
        {tools.error && (
          <Alert
            type="error"
            showIcon
            title="Could not load external tools"
            description={tools.error}
            action={
              <Button size="small" onClick={() => void refreshDoctorTools(false)}>
                Retry
              </Button>
            }
          />
        )}
        <StartupWarningsSummary warnings={warnings} />
        {tools.data === null && !tools.error && (
          <Typography.Text role="status">Checking external tools…</Typography.Text>
        )}
        {tools.data !== null && (
          <Table<ToolStatus>
            size="small"
            pagination={false}
            rowKey="name"
            columns={COLUMNS}
            dataSource={tools.data.tools}
            scroll={{ x: 'max-content' }}
          />
        )}
      </Flex>
    </section>
  );
}
