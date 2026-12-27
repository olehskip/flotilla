import { Badge, Segmented } from 'antd';
import { memo, useMemo, useEffect, useRef, type ReactNode } from 'react';
import { useBoard } from '../entities/sessions/board';
import { NAV_GROUPS, type NavGroupId } from './navGroups';
import { navigate, segmentedBackgroundHandlers } from './router';
import { usePageActive } from './tabs';
import { VIEW_ICONS } from './viewIcons';

const ARROW_KEYS = new Set(['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown']);

let arrowPending = false;
let focusSwitchAfterMove = false;

/** Render a nav or switch label with the forgotten-jobs badge when `showBadge` is true and count > 0. */
export function viewLabelWithBadge(
  label: string,
  forgotten: number,
  showBadge: boolean,
): ReactNode {
  if (!showBadge || forgotten <= 0) return label;
  return (
    <span>
      {label} <Badge count={forgotten} size="small" title={`${forgotten} forgotten jobs`} />
    </span>
  );
}

/**
 * Segmented switch across a nav group's sub-views, placed above the page heading's title.
 * Supports Ctrl/Cmd/middle-click background tabs and restores keyboard focus after arrow moves.
 */
export function GroupSwitch({ group, current }: { group: NavGroupId; current: string }) {
  const forgotten = useBoard().board.data?.forgotten_jobs ?? 0;
  return (
    <GroupControl
      group={group}
      current={current}
      forgotten={group === 'resources' ? forgotten : 0}
    />
  );
}

const GroupControl = memo(function GroupControl({
  group,
  current,
  forgotten,
}: {
  group: NavGroupId;
  current: string;
  forgotten: number;
}) {
  const active = usePageActive();
  const wrapRef = useRef<HTMLDivElement>(null);
  const spec = NAV_GROUPS[group];

  const options = useMemo(
    () =>
      spec.views.map((entry) => ({
        value: entry.view,
        icon: VIEW_ICONS[entry.view],
        label: viewLabelWithBadge(entry.label, forgotten, entry.view === 'processes'),
      })),
    [spec, forgotten],
  );

  useEffect(() => {
    if (!active || !focusSwitchAfterMove) return;
    focusSwitchAfterMove = false;
    const radio = wrapRef.current?.querySelector<HTMLInputElement>('input[type="radio"]:checked');
    if (!radio) return;
    radio.focus();
    // rc-segmented turns on its focus ring only after a Tab keyup on the focused input.
    radio.dispatchEvent(new KeyboardEvent('keyup', { key: 'Tab', bubbles: true }));
  }, [active, current]);

  const handleChange = (view: string) => {
    if (arrowPending) {
      focusSwitchAfterMove = true;
      arrowPending = false;
    }
    navigate(`/${view}`);
  };

  return (
    <div
      ref={wrapRef}
      className="flotilla-group-switch"
      onPointerDown={() => {
        arrowPending = false;
      }}
      onKeyDownCapture={(event) => {
        if (!ARROW_KEYS.has(event.key)) return;
        arrowPending = true;
        // Stop ArrowUp/ArrowDown from scrolling the window before the destination switch focuses.
        event.preventDefault();
      }}
      {...segmentedBackgroundHandlers((index) => {
        const target = spec.views[index];
        return target ? `/${target.view}` : undefined;
      })}
    >
      <Segmented<string>
        aria-label={`${spec.label} pages`}
        options={options}
        value={current}
        onChange={handleChange}
      />
    </div>
  );
});
