import { useNow } from '#board-ui';
import { useEffect, useRef, useState } from 'react';
import { formatElapsed } from '../sessions/format';
import type { StarredActivity, StarredStatus } from './model';

const MAX_VISIBLE = 3;
const TRANSITION_MS = 360;
const ticker = 'flotilla-starred-ticker';

function elapsed(start: string, end: number) {
  const ms = Date.parse(start);
  return Number.isFinite(ms) ? formatElapsed(Math.max(0, (end - ms) / 1000)) : '0 s';
}

/** Keep retiring rows mounted for one slide when the new window overlaps the old one. */
function useTrack(latest: StarredActivity[], active: boolean) {
  const signature = latest
    .map((item) => `${item.id}\u0001${item.text}\u0001${item.duration_s ?? ''}`)
    .join('\u0000');
  const previous = useRef(latest);
  const [track, setTrack] = useState({ items: latest, shift: 0 });
  const latestRef = useRef(latest);
  useEffect(() => {
    latestRef.current = latest;
  });
  useEffect(() => {
    const next = latestRef.current;
    const prev = previous.current;
    previous.current = next;
    const overlap = active && next.length ? prev.findIndex((item) => item.id === next[0].id) : 0;
    const settle = () => setTrack({ items: next, shift: 0 });
    let slide = 0;
    let timer = 0;
    const frame = requestAnimationFrame(() => {
      if (overlap <= 0) return settle();
      const items = [...prev.slice(0, overlap), ...next];
      setTrack({ items, shift: 0 });
      slide = requestAnimationFrame(() => setTrack({ items, shift: overlap }));
      timer = window.setTimeout(settle, TRANSITION_MS + 20);
    });
    return () => {
      cancelAnimationFrame(frame);
      if (overlap > 0) {
        cancelAnimationFrame(slide);
        window.clearTimeout(timer);
      }
    };
  }, [signature, active]);
  return track;
}

type Props = {
  activities: StarredActivity[];
  status: StarredStatus;
  statusSince: string | null;
  compact?: boolean;
  singleLine?: boolean;
};

export function ActivityTicker(props: Props) {
  const { activities, status, statusSince, compact, singleLine } = props;
  const now = useNow(1000);
  const active = status === 'working' || status === 'waiting';
  const latest = activities.slice(-MAX_VISIBLE);
  const { items, shift } = useTrack(latest, active);
  const end = Date.parse(statusSince ?? '');
  const frozen = Number.isFinite(end);
  const idle = status === 'idle' || status === 'stopped';
  const footer =
    idle && frozen
      ? `${status} ${formatElapsed(Math.max(0, (now - end) / 1000))}`
      : idle
        ? status
        : null;
  const modifier = (name: string) => ' ' + ticker + '--' + name;
  let classes = ticker;
  if (compact || singleLine) classes += modifier('compact');
  if (singleLine) classes += modifier('single');
  if (!active) classes += modifier('frozen');

  function duration(item: StarredActivity, age: number) {
    if (active && !age) return elapsed(item.started_ts, now);
    if (singleLine && footer) return footer;
    if (item.duration_s != null) return formatElapsed(Math.max(0, item.duration_s));
    return !active && frozen ? elapsed(item.started_ts, end) : null;
  }

  function row(item?: StarredActivity, age = 0) {
    const tone = active ? (['newest', 'mid'][age] ?? 'old') : 'frozen';
    const placeholder = status === 'waiting' ? 'waiting for you' : 'starting…';
    const text = item ? item.text : active ? placeholder : (footer ?? 'error');
    const time = item && duration(item, age);
    return (
      <div
        key={singleLine ? undefined : item?.id}
        className={`${ticker}-row ${ticker}-row--${tone}`}
        title={time ? `${text} · ${time}` : text}
      >
        <span className="pk-truncate flotilla-starred-ticker-text">{text}</span>
        {time && <span className="flotilla-starred-ticker-time">{time}</span>}
      </div>
    );
  }

  if (singleLine) return <div className={classes}>{row(latest.at(-1))}</div>;
  const height = compact ? 22 : 24;
  const paddingTop =
    !shift && items.length < MAX_VISIBLE ? (MAX_VISIBLE - items.length) * height : undefined;
  const transform = shift ? `translateY(-${shift * height}px)` : 'translateY(0)';
  const idleText = status === 'idle' ? 'no recent activity' : 'starting…';
  const empty = status === 'stopped' ? 'session stopped' : idleText;
  return (
    <div className={classes}>
      <div className="flotilla-starred-ticker-viewport">
        <div className="flotilla-starred-ticker-mask" aria-hidden="true" />
        {!items.length ? (
          <div className="flotilla-starred-ticker-empty pk-text-secondary">{empty}</div>
        ) : (
          <div
            className={`${ticker}-track${shift ? ' ' + ticker + '-track--animating' : ''}`}
            style={{ paddingTop, transform }}
          >
            {items.map((item, index) => row(item, items.length - 1 - index))}
          </div>
        )}
      </div>
      {footer && <div className="flotilla-starred-ticker-status pk-text-secondary">{footer}</div>}
    </div>
  );
}
