import { useSessionResource } from './useSessionResource';
import { LiveStatus, ResourceStatus } from '#board-ui';
import { Button, Empty, Flex, Input, Segmented, Spin, Typography } from 'antd';
import { lazy, Suspense, useMemo, useState } from 'react';
import { getJSON } from '../../api/http';
import { LiveDot } from '../../ui/LiveDot';
import { GitActivityCard } from './GitActivityCard';
import type { SessionGit } from './gitActivity';
import { GIT_PAGE_SIZE, filterGitActivity } from './gitFilter';

const CodeDiffViewer = lazy(() => import('./CodeDiffViewer'));
const intervalMs = 15_000;
const sections = [
  ['Commits', 'commits'],
  ['Pushes', 'pushes'],
  ['Merge requests', 'merge_requests'],
] as const;
type Props = { name: string; active: boolean; narrow?: boolean };
export function GitTab({ name, active, narrow = false }: Props) {
  const [view, setView] = useState('Activity');
  const [query, setQuery] = useState('');
  const url = `/api/sessions/${encodeURIComponent(name)}/git`;
  const {
    resource,
    polling: { refresh },
  } = useSessionResource((signal) => getJSON<SessionGit>(url, signal), {
    intervalMs,
    enabled: active,
    scope: name,
    timeoutMs: 12_000,
  });
  const { data } = resource;
  const filtered = useMemo(() => data && filterGitActivity(data, query), [data, query]);
  const status = { resource, intervalMs, what: 'Git activity' };
  const filter = {
    'aria-label': 'Filter Git activity',
    placeholder: 'Filter commits, pushes, MRs',
    style: { flex: 1, minWidth: 0 },
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => setQuery(event.target.value),
  };
  const scope = `${name}\0${query}`;
  type Limits = Partial<Record<keyof SessionGit, number>>;
  const [pages, setPages] = useState<{ scope: string; limits: Limits }>({ scope, limits: {} });
  if (pages.scope !== scope) setPages({ scope, limits: {} });
  function section([label, key]: (typeof sections)[number]) {
    const items = filtered![key];
    const shown = items.slice(0, pages.limits[key] ?? GIT_PAGE_SIZE);
    const remaining = items.length - shown.length;
    const next = Math.min(GIT_PAGE_SIZE, remaining);
    const more = remaining > next ? ` (${remaining} remaining)` : '';
    const showMore = () =>
      setPages(({ limits }) => ({
        scope,
        limits: { ...limits, [key]: (limits[key] ?? GIT_PAGE_SIZE) + GIT_PAGE_SIZE },
      }));
    const empty = `No ${query.trim() ? 'matching ' : ''}${label.toLowerCase()}`;
    const heading = items.length || narrow ? `${label} (${items.length})` : label;
    return (
      <section key={key} aria-label={label}>
        {narrow ? (
          <div className="flotilla-git-section-head">{heading}</div>
        ) : (
          <Typography.Title level={5}>{heading}</Typography.Title>
        )}
        {shown.length ? (
          <Flex vertical gap={narrow ? 6 : 8}>
            {shown.map((activity) => (
              <GitActivityCard key={activity.id} activity={activity} narrow={narrow} />
            ))}
            {remaining > 0 && (
              <Button size="small" onClick={showMore}>
                Show {next} more{more}
              </Button>
            )}
          </Flex>
        ) : narrow ? (
          <span className="pk-text-secondary">{empty}</span>
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={empty} />
        )}
      </section>
    );
  }
  return (
    <Flex
      vertical
      gap={narrow ? 8 : 12}
      className={narrow ? 'flotilla-git-narrow' : undefined}
      style={narrow ? undefined : { flex: '1 1 auto', minHeight: 0, overflowY: 'auto' }}
    >
      <Segmented
        size="small"
        options={['Activity', 'Diff Review']}
        value={view}
        onChange={setView}
        style={{ alignSelf: 'flex-start' }}
      />
      {view === 'Diff Review' ? (
        <Suspense fallback={<Spin />}>
          <CodeDiffViewer name={name} active={active} narrow={narrow} />
        </Suspense>
      ) : (
        <>
          <Flex align="center" gap={8}>
            <Input allowClear size="small" {...filter} value={query} />
            {narrow ? <LiveDot {...status} /> : <LiveStatus mode="polling" {...status} />}
          </Flex>
          <ResourceStatus {...status} onRetry={refresh} />
          {filtered ? sections.map(section) : resource.loading && <Spin />}
        </>
      )}
    </Flex>
  );
}
