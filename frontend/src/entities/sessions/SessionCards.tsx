import { CheckCircleFilled } from '@ant-design/icons';
import { Badge, Empty, Flex, Tag } from 'antd';
import { useNow } from '#board-ui';
import { runProgressAge } from './activity';
import { memo, useRef, type MouseEvent } from 'react';
import { childSessionPath, navigate, openOnClick } from '../../app/router';
import * as cells from './cells';
import { sessionCells, sessionRowPath } from './sessionCells';
import { DriverIcon } from './driver';
import { FlagTag } from './flags';
import { formatRunEta, formatRunPause, isLiveRun, type SessionRow, type TrackedRun } from './model';

type Props = {
  rows: SessionRow[];
  chosen: string[];
  onChosen?: (names: string[]) => void;
  childrenByParent?: Map<string, SessionRow[]>;
  allSessions?: ReadonlySet<string>;
  empty: string;
};

function tags(row: SessionRow, child = false) {
  const { isolated, state, status, incident } = sessionCells(row);
  return (
    <>
      {!child && isolated}
      {!row.reloading && state}
      {status}
      {incident}
      {child && isolated}
    </>
  );
}

function childCard(parent: string, child: SessionRow) {
  const target = childSessionPath(parent, child.name);
  const open = (event: MouseEvent, background = event.ctrlKey || event.metaKey) => {
    event.stopPropagation();
    navigate(target, { background });
  };
  const events: React.HTMLAttributes<HTMLDivElement> = {
    onPointerDown: (event) => event.stopPropagation(),
    onClick: open,
    onAuxClick: (event) => event.button === 1 && open(event, true),
    onKeyDown: (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      event.stopPropagation();
      navigate(target);
    },
  };
  return (
    <Flex key={child.name} role="button" tabIndex={0} gap={6} align="center" wrap {...events}>
      <DriverIcon driver={child.driver} />
      <span className="pk-truncate">{child.title || child.name}</span>
      {tags(child, true)}
    </Flex>
  );
}

export function SessionCards(props: Props) {
  const { rows, chosen, onChosen, childrenByParent, allSessions, empty } = props;
  if (!rows.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={empty} />;
  return (
    <div className="flotilla-cards" role="list" aria-label="Sessions">
      {rows.map((row) => (
        <SessionCard
          key={row.name}
          row={row}
          target={sessionRowPath(row, allSessions)}
          chosen={chosen}
          onChosen={onChosen}
          childrenRows={childrenByParent?.get(row.name)}
        />
      ))}
    </div>
  );
}

function RunAge({ run }: { run: TrackedRun }) {
  return <span className="pk-text-secondary">{runProgressAge(run, useNow(1000))}</span>;
}

// boardRows spreads each session. Compare only the fields displayed by the mobile card.
function sameTags(a: SessionRow, b: SessionRow) {
  return (
    a.name === b.name &&
    a.title === b.title &&
    a.isolated === b.isolated &&
    a.running === b.running &&
    a.hibernated === b.hibernated &&
    a.status === b.status &&
    a.waking === b.waking &&
    a.reloading === b.reloading &&
    a.provider_incident === b.provider_incident &&
    a.runs === b.runs &&
    a.background_tasks === b.background_tasks
  );
}

type CardProps = Pick<Props, 'chosen' | 'onChosen'> & {
  row: SessionRow;
  target: string;
  childrenRows?: SessionRow[];
};
const SessionCard = memo(
  function SessionCard({ row, target, chosen, onChosen, childrenRows: children }: CardProps) {
    const timer = useRef<number>(undefined);
    const pressed = useRef(false);

    const cancel = () => window.clearTimeout(timer.current);
    const events = { onPointerUp: cancel, onPointerLeave: cancel, onPointerCancel: cancel };
    const { name, flags, activity, background_tasks: backgroundTasks } = row;
    const { flotilla_code: code, auto_reload_status: reloadStatus } = row;
    const selected = chosen.includes(name);
    const onPointerDown = () => {
      pressed.current = false;
      if (onChosen)
        timer.current = window.setTimeout(() => {
          pressed.current = true;
          onChosen(selected ? chosen.filter((item) => item !== name) : [...chosen, name]);
        }, 500);
    };
    const click = openOnClick((background) => {
      if (!pressed.current) navigate(target, { background });
    });
    const runs = row.runs?.filter(isLiveRun);
    const stale = code?.state === 'stale' || !!reloadStatus?.pending_changes?.length;
    return (
      <div
        role="listitem"
        tabIndex={0}
        aria-selected={selected}
        className={selected ? 'flotilla-card flotilla-card-selected' : 'flotilla-card'}
        onPointerDown={onPointerDown}
        {...events}
        onContextMenu={(event) => onChosen && event.preventDefault()}
        {...click}
        onKeyDown={(event) => event.key === 'Enter' && navigate(target)}
      >
        <Flex gap={8} align="center" wrap>
          {selected && <CheckCircleFilled aria-label="selected" className="flotilla-card-check" />}
          <strong className="pk-truncate flotilla-card-name">{row.title || name}</strong>
          {!!row.chat_unread_count && (
            <Badge count={row.chat_unread_count} size="small" title="Unread replies" />
          )}
          {tags(row)}
        </Flex>
        {stale && (
          <div>
            <cells.FlotillaCodeTag {...{ code, reloadStatus }} />
          </div>
        )}
        {((activity && activity.phase !== 'idle') ||
          !runs?.length ||
          !!backgroundTasks?.length) && <cells.ActivityCell {...{ activity, backgroundTasks }} />}
        {runs?.map((run) => {
          const eta = formatRunEta(run);
          return (
            <Flex key={run.id} vertical gap={2}>
              <Flex gap={6} align="center" wrap>
                <strong>{run.name}</strong>
                {run.state !== 'running' && <cells.RunStateTag state={run.state} />}
                {run.from_before_restart && <Tag>before restart</Tag>}
                {eta && <span className="pk-text-secondary">ETA {eta}</span>}
              </Flex>
              {run.state === 'paused' && run.pause_reason && <span>{formatRunPause(run)}</span>}
              <cells.RunProgressBar run={run} />
              <RunAge run={run} />
            </Flex>
          );
        })}
        <Flex gap={12} align="center" justify="space-between" wrap>
          <cells.ContextBar context={row.context} />
          <cells.Cost usd={row.usage.cost_usd} />
        </Flex>
        {!!flags.length && (
          <Flex gap={4} wrap>
            {flags.map((flag) => (
              <FlagTag key={flag} flag={flag} />
            ))}
          </Flex>
        )}
        {!!children?.length && (
          <Flex vertical gap={4}>
            {children.map((child) => childCard(name, child))}
          </Flex>
        )}
      </div>
    );
  },
  (prev, next) => {
    const { row: a, childrenRows: left = [] } = prev;
    const { row: b, childrenRows: right = [] } = next;
    return (
      prev.target === next.target &&
      prev.onChosen === next.onChosen &&
      prev.chosen.length === next.chosen.length &&
      prev.chosen.every((name, i) => name === next.chosen[i]) &&
      sameTags(a, b) &&
      a.flags === b.flags &&
      a.activity === b.activity &&
      a.context === b.context &&
      a.usage.cost_usd === b.usage.cost_usd &&
      a.chat_unread_count === b.chat_unread_count &&
      a.flotilla_code === b.flotilla_code &&
      a.auto_reload_status === b.auto_reload_status &&
      left.length === right.length &&
      left.every((child, i) => child.driver === right[i].driver && sameTags(child, right[i]))
    );
  },
);
