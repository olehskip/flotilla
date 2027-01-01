import { VSCodeLink } from '../../app/VSCodeLink';
import { Card, Flex, Tag, Typography } from 'antd';
import { formatTimestamp } from '#board-ui';
import type { GitActivity } from './gitActivity';

const labels = {
  commit: 'Commit',
  push: 'Push',
  merge_request: 'Merge request',
} as const;

const stateColors: Record<string, string> = {
  open: 'processing',
  opened: 'processing',
  merged: 'purple',
  success: 'success',
  failed: 'error',
  running: 'processing',
  pending: 'warning',
};

function statusLabel(status: string) {
  if (status === 'opened') return 'Open';
  return status.charAt(0).toUpperCase() + status.slice(1).replaceAll('_', ' ');
}

/** Show a compact Git operation in chat or its full details in the Git tab. */
export function GitActivityCard({
  activity,
  compact = false,
  narrow = false,
}: {
  activity: GitActivity & { pushed?: boolean; live_unavailable?: boolean };
  compact?: boolean;
  narrow?: boolean;
}) {
  const { repo, ts, pushed, live_unavailable } = activity;
  const mr = activity.kind === 'merge_request' ? activity : null;
  const commits =
    activity.kind === 'push' ? activity.commits : activity.kind === 'commit' ? [activity] : [];
  const subject = narrow ? 'flotilla-git-subject' : 'pk-break';
  const tag = (label: string, color?: string) => (
    <Tag color={color} style={narrow ? { margin: 0 } : undefined}>
      {label}
    </Tag>
  );
  const statusTag = (status?: string | null) =>
    status ? tag(statusLabel(status), stateColors[status]) : null;
  const content = (
    <>
      <Flex align="center" gap={narrow ? 4 : 6} wrap>
        {!narrow && <Typography.Text strong>{labels[activity.kind]}</Typography.Text>}
        {activity.kind === 'commit' &&
          pushed !== undefined &&
          (pushed ? tag('Pushed', 'success') : tag(narrow ? 'Local' : 'Local only'))}
        {statusTag(mr?.state)}
        {statusTag(mr?.pipeline_status)}
        {live_unavailable && tag(narrow ? 'Unavailable' : 'GitLab unavailable', 'warning')}
        <span className={narrow ? 'pk-text-secondary flotilla-git-time' : 'pk-text-secondary'}>
          {formatTimestamp(ts)}
        </span>
      </Flex>
      <div
        className={narrow ? 'pk-text-secondary flotilla-git-meta' : 'pk-text-secondary pk-break'}
      >
        {mr ? mr.project : repo}
        <VSCodeLink path={repo} />
        {activity.kind !== 'merge_request' && <> · {activity.branch}</>}
        {activity.kind === 'push' && (
          <>
            {narrow ? ' → ' : ' · '}
            {activity.remote}
          </>
        )}
      </div>
      {commits.map(({ hash, message }) => (
        <div key={hash} className={subject}>
          <span className="pk-mono" title={hash}>
            {compact || narrow ? hash.slice(0, 8) : hash}
          </span>{' '}
          {message}
        </div>
      ))}
      {mr && (
        <div className={subject}>
          <Typography.Link href={mr.url} target="_blank" rel="noopener noreferrer">
            !{mr.number}
          </Typography.Link>
          {mr.title && <> {mr.title}</>}
        </div>
      )}
    </>
  );
  return narrow ? (
    <div className="flotilla-git-row">{content}</div>
  ) : (
    <Card size="small">
      <Flex vertical gap={4}>
        {content}
      </Flex>
    </Card>
  );
}
