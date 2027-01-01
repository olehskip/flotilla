import { Alert, Button, Tag, Tooltip } from 'antd';
import { formatElapsed } from '../../entities/sessions/format';
import { formatTimestamp, useNow } from './display';
import type { Resource } from './resource';

type Observation = {
  resource: Pick<Resource<unknown>, 'data' | 'error' | 'updatedAt' | 'loading'>;
  what: string;
  intervalMs?: number;
  staleAfterMs?: number;
};

type StatusProps = Observation & {
  className?: string;
  paused?: boolean;
} & ({ mode: 'polling'; intervalMs: number } | { mode: 'snapshot' });

/** A failed observation with no known arrival time cannot be treated as recent. */
function stale({ resource, intervalMs, staleAfterMs }: Observation, now: number) {
  return (
    resource.updatedAt === null ||
    intervalMs === undefined ||
    now - resource.updatedAt > (staleAfterMs ?? 2 * intervalMs)
  );
}

/** Format the age of the last successful observation. */
export function updateAge(updatedAt: number | null, now: number) {
  if (updatedAt === null) return null;
  return now - updatedAt < 1000 ? 'just now' : formatElapsed((now - updatedAt) / 1000) + ' ago';
}

/** Describe the same observation for the full pill and compact live dot. */
export function liveStatusOf(props: StatusProps, now = Date.now()) {
  const { resource, what, paused } = props;
  const { data, updatedAt, error } = resource;
  const tooltipLines = [what];
  const age = updateAge(updatedAt, now);
  if (age) tooltipLines.push('Last updated ' + age);
  if (error) tooltipLines.push(error);

  const status = (tone: string, label: string) => ({ tone, label, tooltipLines });
  if (paused) return status('default', 'Paused');
  if (data === null) return error ? status('error', 'Not loaded') : status('default', 'Loading…');
  if (props.mode === 'snapshot')
    return status(error ? 'warning' : 'default', age ? 'Updated ' + age : 'Loaded');
  if (error)
    return stale(props, now) ? status('error', 'Not updating') : status('warning', 'Update failed');
  return status('success', `Every ${props.intervalMs / 1000} s`);
}

/** Show refresh cadence or snapshot age, with details on hover and keyboard focus. */
export function LiveStatus(props: StatusProps) {
  const { tone, label, tooltipLines } = liveStatusOf(props, useNow(1000));
  return (
    <Tooltip
      trigger={['hover', 'focus']}
      title={tooltipLines.map((line, index) => (
        <div key={index}>{line}</div>
      ))}
    >
      <Tag
        className={props.className}
        color={tone}
        role="status"
        tabIndex={0}
        aria-label={`${props.what}: ${label}`}
      >
        {label}
      </Tag>
    </Tooltip>
  );
}

/** Keep recent polling failures in the pill until the last observation goes stale. */
export function ResourceStatus(props: Observation & { onRetry: () => unknown }) {
  const { resource, what, onRetry } = props;
  const now = useNow(1000);
  const loaded = resource.data !== null;
  if (!resource.error || (loaded && !stale(props, now))) return null;
  return (
    <Alert
      showIcon
      type={loaded ? 'warning' : 'error'}
      title={
        loaded && resource.updatedAt !== null
          ? `Last successful update ${formatTimestamp(resource.updatedAt)}`
          : `Could not ${loaded ? 'update' : 'load'} ${what}`
      }
      description={resource.error}
      action={
        <Button loading={resource.loading} onClick={() => onRetry()}>
          Retry
        </Button>
      }
    />
  );
}
