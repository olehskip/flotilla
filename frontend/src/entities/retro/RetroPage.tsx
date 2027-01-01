import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Empty, Flex, Select, Spin, Tag } from 'antd';
import * as UI from '#board-ui';
import { client, json, post, read } from '../../api/client';
import { usePageActive } from '../../app/tabs';
import { MarkdownText } from '../../ui/MarkdownText';
import { PolledPage, usePolledResource } from '../../ui/PolledPage';
import { formatCost, formatTokens } from '../sessions/format';

type Report = {
  id: string;
  created_at: string;
  hours: number;
  scheduled: boolean;
  synthesized: boolean;
  summary: {
    sessions: number;
    tool_calls: number;
    failed_tools: number;
    cost_usd: number;
    tokens?: number;
    unpriced_tokens?: number;
    uncached_tokens?: number;
    cache_busts?: number;
    cold_wakes?: number;
    oom_kills?: number;
  };
};
type Detail = Report & { markdown: string; findings?: { severity?: string; headline?: string }[] };
const severityColors = { high: 'error', medium: 'warning', low: 'default' };
const history = read<{ reports: Report[] }>('/api/retro');
const runRetro = post<Record<string, never>, Detail>('/api/retro/run');

/** Load the immutable report once per selection. */
function ReportBody({ id }: { id: string }) {
  const resource = UI.useResource<Detail>();
  const { load } = resource;
  const fetchReport = useCallback(
    () =>
      load((signal) =>
        json<Detail>(
          client.GET('/api/retro/{report_id}', { params: { path: { report_id: id } }, signal }),
        ),
      ),
    [id, load],
  );
  useEffect(() => {
    void fetchReport();
  }, [fetchReport]);
  if (resource.data) {
    const { markdown, findings } = resource.data;
    return (
      <>
        {findings?.some((finding) => finding.severity) && (
          <Flex wrap gap={4} aria-label="Findings by severity">
            {Object.entries(severityColors).map(([severity, color]) => {
              const count = findings.filter((finding) => finding.severity === severity).length;
              return count ? (
                <Tag color={color} key={severity}>
                  {count} {severity}
                </Tag>
              ) : null;
            })}
            <strong className="pk-break">{findings[0].headline}</strong>
          </Flex>
        )}
        <MarkdownText text={markdown} />
      </>
    );
  }
  return resource.error ? (
    <UI.ResourceStatus resource={resource} what="retro report" onRetry={fetchReport} />
  ) : (
    <Spin />
  );
}

/** Follow the latest report unless the reader has selected an older one. */
export function RetroPage() {
  const page = usePolledResource(history, 60_000, usePageActive());
  const { resource, polling } = page;
  const reports = resource.data?.reports;
  const [selected, setSelected] = useState<string>();
  const report = reports?.find(({ id }) => id === selected) ?? reports?.[0];
  const summary = report?.summary;
  const hasCoverage = summary?.unpriced_tokens != null;
  const noPrice = hasCoverage && summary.tokens === summary.unpriced_tokens;
  const action = UI.useAction();
  const error = action.error('retro');
  const pending = action.pending('retro');
  const run = () =>
    action.run(
      'retro',
      async (signal) => {
        const latest = await runRetro({}, signal);
        resource.update((previous) => ({
          reports: [latest, ...(previous?.reports ?? []).filter(({ id }) => id !== latest.id)],
        }));
        setSelected(undefined);
      },
      { name: 'Run retro', inlineError: true, refresh: polling.refresh },
    );
  return (
    <PolledPage
      {...page}
      title="Retro"
      group="other"
      beforeRefresh={
        <Button type="primary" loading={pending} onClick={run}>
          Run retro now
        </Button>
      }
    >
      <Flex vertical gap={12} style={{ minWidth: 0 }}>
        {error && <Alert showIcon type="error" title="Could not run retro" description={error} />}
        {reports?.length === 0 && !pending && <Empty description="No retro reports yet" />}
        {report && (
          <>
            <Select
              aria-label="Report history"
              value={report.id}
              onChange={(id) => setSelected(id === reports?.[0].id ? undefined : id)}
              options={reports?.map((row) => ({
                value: row.id,
                label: [
                  UI.formatTimestamp(row.created_at),
                  row.hours + ' h',
                  row.scheduled ? 'Scheduled' : 'Manual',
                  row.synthesized ? 'Synthesized' : 'Metrics only',
                ].join(' · '),
              }))}
            />
            <UI.StatGroup label="Retro summary">
              <UI.StatCard label="Sessions" value={report.summary.sessions} />
              <UI.StatCard label="Tool calls" value={report.summary.tool_calls} />
              <UI.StatCard label="Failed tools" value={report.summary.failed_tools} />
              <UI.StatCard
                label={hasCoverage ? 'Known cost' : 'Cost'}
                value={noPrice ? 'n/a' : formatCost(report.summary.cost_usd)}
              />
              {!!summary?.unpriced_tokens && (
                <UI.StatCard
                  label="Unpriced tokens"
                  value={formatTokens(summary.unpriced_tokens)}
                />
              )}
              {report.summary.uncached_tokens != null && (
                <>
                  <UI.StatCard
                    label="Uncached tokens"
                    value={formatTokens(report.summary.uncached_tokens)}
                  />
                  <UI.StatCard label="Cache busts" value={report.summary.cache_busts} />
                  <UI.StatCard label="Cold wakes" value={report.summary.cold_wakes} />
                  <UI.StatCard label="OOM kills" value={report.summary.oom_kills} />
                </>
              )}
            </UI.StatGroup>
            <ReportBody key={report.id} id={report.id} />
          </>
        )}
      </Flex>
    </PolledPage>
  );
}
