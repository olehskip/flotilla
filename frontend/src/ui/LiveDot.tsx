import { LiveStatus, liveStatusOf, useNow, type Resource } from '#board-ui';
import { Tooltip } from 'antd';
import type { JSX } from 'react';

/**
 * Compact polling status dot with a hover/focus tooltip when healthy or idle, falling back to the
 * full `<LiveStatus>` pill on warning or error so stalls and update failures stay immediately
 * visible.
 */
export function LiveDot(props: {
  resource: Resource<unknown>;
  intervalMs: number;
  what: string;
  className?: string;
}): JSX.Element {
  const { what, className } = props;
  const status = { ...props, mode: 'polling' as const };
  const view = liveStatusOf(status, useNow(1000));
  if (view.tone === 'warning' || view.tone === 'error') return <LiveStatus {...status} />;
  const ok = view.tone === 'success';
  const lines = [view.label, ...view.tooltipLines.filter((line) => line !== view.label)];
  const title = (
    <div>
      {lines.map((line, index) => (
        <div key={index}>{line}</div>
      ))}
    </div>
  );
  const classes = [
    'flotilla-live-dot',
    ok ? 'flotilla-live-dot--ok' : 'flotilla-live-dot--idle',
    className,
  ]
    .filter(Boolean)
    .join(' ');
  return (
    <Tooltip title={title} trigger={['hover', 'focus']}>
      <span className={classes} role="status" tabIndex={0} aria-label={`${what}: ${view.label}`} />
    </Tooltip>
  );
}
