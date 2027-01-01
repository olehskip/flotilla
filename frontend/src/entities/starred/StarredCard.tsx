import { useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import * as Icons from '@ant-design/icons';
import { useNow } from '#board-ui';
import { Flex, Tag, Tooltip } from 'antd';
import { createElement, type ReactNode, type KeyboardEvent } from 'react';
import { ToolButton } from '../../ui/HoverTooltip';
import * as router from '../../app/router';
import { ContextBar, Cost, FlotillaCodeTag, RunProgressBar, RunStateTag } from '../sessions/cells';
import { DriverIcon } from '../sessions/driver';
import { formatElapsed } from '../sessions/format';
import * as runs from '../sessions/model';
import { ActivityTicker } from './ActivityTicker';
import type { StarredCardData, StarredSettings, StarredStatus } from './model';

export type StarredLayout = 'cards' | 'rows';
export type StarredDensity = 'comfortable' | 'compact';

export const STATUS_META: Record<StarredStatus, { color: string; label: string }> = {
  working: { color: 'processing', label: 'working' },
  waiting: { color: 'warning', label: 'waiting for you' },
  error: { color: 'error', label: 'error' },
  idle: { color: 'default', label: 'idle' },
  sleeping: { color: 'cyan', label: 'sleeping' },
  stopped: { color: 'default', label: 'stopped' },
};

/** A reply line without its markdown: a leading list mark or heading, bold and code marks. */
function plainLine(line: string): string {
  return (
    line
      .replace(/^\s*(?:(?:[-*]|\d+\.)\s+)?#*\s*/, '')
      // Paired bold marks only: __init__.py and 2**10 stay as written.
      .replace(/(?<![\w*])(\*\*|__)(?=\S)(.+?)(?<=\S)\1(?![\w*]|\.\w)/g, '$2')
      .replace(/`/g, '')
      .replace(/\s+/g, ' ')
      .trim()
  );
}

/** The end of a reply on one line: its lines joined by " · ", without markdown marks, at most maxChars. */
export function tailText(text: string, maxChars: number): string {
  const normalized = text.split(/\r?\n/).map(plainLine).filter(Boolean).join(' · ');
  if (normalized.length <= maxChars) return normalized;
  // "… " counts toward maxChars; the cut never starts on a line separator.
  const slice = normalized.slice(normalized.length - (maxChars - 2));
  const firstSpace = slice.indexOf(' ');
  const clean = firstSpace > 0 && firstSpace < 24 ? slice.slice(firstSpace + 1) : slice;
  return `… ${clean.replace(/^[\s·]+/, '')}`;
}

function elapsedSince(iso: string | null, now: number): string | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return null;
  return formatElapsed(Math.max(0, (now - ms) / 1000));
}

function callouts(card: StarredCardData, compact: boolean) {
  const { error, overdue_count: count, overdue_reason, needs_user } = card;
  const items: { key: string; text: string; danger: boolean; detail?: string }[] = [];
  function add(key: string, text: string, danger = false, detail?: string) {
    items.push({ key, text, danger, detail });
  }
  if (error) {
    const text = error.text.trim();
    const reset = error.resets_at && !/reset/i.test(text) ? `, resets ${error.resets_at}` : '';
    add('error', `error: ${text}${reset}`, true);
  }
  for (const { id, question, options } of card.open_questions)
    add(`q-${id}`, `waiting for you: ${question}`, false, options?.join(' · ') || undefined);
  if (count > 0) {
    const reason = overdue_reason ? ` (${overdue_reason})` : '';
    add('overdue', `overdue: ${count} ${count === 1 ? 'message' : 'messages'}${reason}`);
  }
  for (const run of card.runs)
    if (run.state === 'stalled') add(`stalled-${run.id}`, `stalled run: ${run.name}`);
  for (const { name, title, status, needs_user } of card.children ?? [])
    if (needs_user)
      add(
        `child-${name}`,
        `agent ${title || name} needs attention (${status})`,
        status === 'error',
      );
  if (!items.length && needs_user) {
    const reasons = card.attention.filter((reason) => reason !== 'stale flotilla');
    if (reasons.length)
      add('attention', `needs attention: ${reasons.join(', ')}`, reasons.includes('error'));
  }
  if (!items.length) return null;
  const base = 'flotilla-starred-callout';
  function render({ key, text, detail, danger }: (typeof items)[number]) {
    const Icon = danger ? Icons.ExclamationCircleOutlined : Icons.QuestionCircleOutlined;
    const tone = danger ? 'error' : 'warning';
    return (
      <div
        key={key}
        className={`${base}${compact ? ' ' + base + '--compact' : ''} ${base}--${tone}`}
        title={compact ? items.map((item) => item.text).join('\n') : undefined}
      >
        <Flex gap={6} align={compact ? 'center' : 'flex-start'}>
          <Icon className={`${base}-icon`} />
          {compact ? (
            <span className={`pk-truncate ${base}-body`}>{text}</span>
          ) : (
            <div className={`${base}-body`}>
              <div>{text}</div>
              {detail && <div className="pk-text-secondary">{detail}</div>}
            </div>
          )}
        </Flex>
      </div>
    );
  }
  return compact ? (
    render(items[0])
  ) : (
    <div className="flotilla-starred-callouts">{items.map(render)}</div>
  );
}

const spread = { align: 'center', justify: 'space-between' } as const;
const between = { ...spread, wrap: true };
const metricClass = 'pk-text-secondary flotilla-starred-num';
function badge(color: string, text: string) {
  return createElement(Tag, { color, style: { margin: 0 } }, text);
}
function compactRun({ name, id, progress, state }: runs.TrackedRun) {
  const pct = runs.runProgressPercent(progress);
  const metric =
    pct !== null
      ? `${pct}%`
      : progress
        ? [runs.formatRunCount(progress), progress.unit].filter(Boolean).join(' ')
        : 'starting';
  const text = `${name} · ${metric}`;
  return (
    <Flex key={id} {...spread} gap={6} className="flotilla-starred-run-compact" title={text}>
      <span className="pk-truncate flotilla-starred-num">{text}</span>
      {(state === 'paused' || state === 'stalled') && <RunStateTag state={state} />}
    </Flex>
  );
}

function progress(card: StarredCardData, settings: StarredSettings, compact: boolean) {
  const tracked = settings.runs ? card.runs : [];
  const hasTasks = settings.tasks && card.tasks_total > 0;
  const agents = settings.tasks ? card.subagents : [];
  const background = settings.tasks ? card.background_tasks : [];
  const commands = background.map((task) => task.waits_for || task.command).filter(Boolean);
  if (!tracked.length && !hasTasks && !agents.length && !background.length) return null;

  return (
    <div className="flotilla-starred-progress">
      {tracked.map((run) => {
        const eta = runs.formatRunEta(run);
        const rate = runs.runRate(run);
        return (
          <div key={run.id} className="flotilla-starred-run">
            <Flex gap={6} {...between}>
              <Flex gap={6} align="center" style={{ minWidth: 0 }}>
                <strong className="pk-truncate">{run.name}</strong>
                <RunStateTag state={run.state} />
              </Flex>
              {(eta || rate) && (
                <span className={metricClass}>
                  {[rate, eta ? `ETA ${eta}` : null].filter(Boolean).join(' · ')}
                </span>
              )}
            </Flex>
            {run.state === 'paused' && (
              <div className="pk-text-secondary">{runs.formatRunPause(run)}</div>
            )}
            {run.progress ? (
              <RunProgressBar run={run} />
            ) : (
              <span className="pk-text-secondary">no progress yet</span>
            )}
          </div>
        );
      })}
      {hasTasks && (
        <Flex gap={6} align="baseline" wrap>
          <span className={metricClass}>
            Tasks {card.tasks_done}/{card.tasks_total}
          </span>
          {card.active_task && (
            <span className="pk-truncate flotilla-task-active" title={card.active_task}>
              {card.active_task}
            </span>
          )}
        </Flex>
      )}
      {agents.length > 0 && (
        <div className="flotilla-starred-subagents">
          <span className="pk-text-secondary">
            {agents.length} {agents.length === 1 ? 'subagent' : 'subagents'}:{' '}
          </span>
          {compact ? (
            <span className="pk-truncate">
              {agents.map((agent) => agent.description).join(', ')}
            </span>
          ) : (
            agents.map(({ id, description }) => (
              <div key={id} className="pk-truncate" title={description}>
                · {description}
              </div>
            ))
          )}
        </div>
      )}
      {background.length > 0 && (
        <div className="pk-text-secondary pk-truncate">
          {background.length} background: {commands.join(', ')}
        </div>
      )}
    </div>
  );
}

function peers(card: StarredCardData, compact: boolean) {
  const shownMessages = card.peer_messages.slice(compact ? -2 : -3);
  const hasCounts = card.peer_open_in > 0 || card.peer_open_out > 0 || card.overdue_count > 0;
  if (!hasCounts && shownMessages.length === 0) return null;

  return (
    <div className="flotilla-starred-peers">
      {hasCounts && (
        <Flex gap={8} align="center" wrap>
          <span className={metricClass}>
            Open peers: {card.peer_open_in} in · {card.peer_open_out} out
          </span>
          {card.overdue_count > 0 && badge('warning', `${card.overdue_count} overdue`)}
        </Flex>
      )}
      {shownMessages.map((msg) => {
        const arrow = msg.direction === 'out' ? '→' : '←';
        const line = `${arrow} ${msg.peer} · ${msg.kind} · ${msg.text}`;
        return (
          <div
            key={msg.id}
            className={`pk-truncate flotilla-starred-peer-msg${msg.direction === 'in' && msg.overdue ? ' flotilla-starred-peer-msg--overdue' : ''}`}
            title={line}
          >
            <span className="flotilla-starred-peer-dir">{arrow}</span> {msg.peer} ·{' '}
            <span className="pk-text-secondary">{msg.kind}</span> · {msg.text}
          </div>
        );
      })}
    </div>
  );
}

function childrenStrip(card: StarredCardData, compact: boolean, onOpen: CardProps['onOpen']) {
  const children = card.children ?? [];
  if (children.length === 0) return null;
  return (
    <Flex gap={4} wrap align="center">
      {children.map((child) => {
        const { status, needs_user } = child;
        const color =
          status === 'sleeping' || status === 'error' || !needs_user
            ? (STATUS_META[status as StarredStatus]?.color ?? 'default')
            : 'warning';
        const label = child.title || child.name;
        function open(event: React.SyntheticEvent, background = false) {
          event.stopPropagation();
          onOpen(card);
          router.navigate(router.childSessionPath(card.name, child.name), { background });
        }
        return (
          <Tag
            key={child.name}
            color={color}
            style={{ margin: 0, cursor: 'pointer' }}
            title={`${label} (${child.name}) · ${child.status}${child.isolated ? ' · isolated' : ''}`}
            role="button"
            tabIndex={0}
            onMouseDown={(event) => {
              if (router.wantsBackground(event)) event.preventDefault();
            }}
            onClick={(event) => open(event, router.wantsBackground(event))}
            onAuxClick={(event) => {
              if (event.button === 1) open(event, true);
            }}
            onKeyDown={(event) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                open(event);
              }
            }}
          >
            <Flex gap={4} align="center">
              <DriverIcon driver={child.driver} />
              <span className="pk-truncate" style={{ maxWidth: compact ? 120 : 180 }}>
                {label}
              </span>
              {!compact && child.isolated && <span>· isolated</span>}
            </Flex>
          </Tag>
        );
      })}
    </Flex>
  );
}

function health({ context, cost_today_usd: cost }: StarredCardData) {
  return (
    <Flex gap={12} {...between} className="flotilla-starred-health">
      <ContextBar context={context} />
      <span className="flotilla-starred-num">
        <Cost usd={cost} />
      </span>
    </Flex>
  );
}

type CardProps = {
  card: StarredCardData;
  layout: StarredLayout;
  density: StarredDensity;
  unread: number;
  settings: StarredSettings;
  onOpen: (card: StarredCardData) => void;
  /** Absent while the card's hiding or restore is being saved. */
  onHide?: () => void;
  onMove?: (offset: number) => void;
};
export function StarredCard(props: CardProps): React.JSX.Element {
  const { card, layout, density, unread, settings, onOpen, onHide, onMove } = props;
  const sortable = useSortable({ id: card.id || card.name, disabled: !onMove || undefined });
  const { listeners, transform, isDragging } = sortable;
  const reducedMotion =
    typeof window !== 'undefined' &&
    window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

  const compact = density === 'compact';
  const isCompactCard = layout === 'cards' && compact;

  const alerts = callouts(card, isCompactCard);
  const hasError =
    card.error !== null || card.status === 'error' || card.attention.includes('error');
  const row = layout === 'rows';
  const base = 'flotilla-starred-card';
  const tone = hasError ? 'error' : card.needs_user || alerts ? 'attention' : '';
  const modifiers = [tone, row && 'row', compact && 'compact'].filter(Boolean);
  const className = [base, ...modifiers.map((mod) => `${base}--${mod}`)].join(' ');
  const replyText =
    settings.last_reply && !isCompactCard && card.last_reply
      ? tailText(card.last_reply, compact ? 160 : 240)
      : null;

  const titleStyle = { minWidth: 0, flex: isCompactCard ? '1 1 80px' : '1 1 auto' };
  const badgeStyle = { flexShrink: 0, maxWidth: '100%', marginInlineStart: 'auto' };
  const header = (
    <Flex {...between} gap={isCompactCard ? 6 : 8} className="flotilla-starred-card-head">
      <Flex gap={6} align="center" style={titleStyle}>
        {onMove && (
          <span
            ref={sortable.setActivatorNodeRef}
            {...sortable.attributes}
            aria-label={`Reorder ${card.name}`}
            onKeyDown={(event) => listeners?.onKeyDown(event)}
            className="flotilla-note-handle"
            title="Drag to reorder, or focus the card and press Alt+Up or Alt+Down"
          >
            <Icons.HolderOutlined aria-hidden />
          </span>
        )}
        <DriverIcon driver={card.driver} />
        <strong className="pk-truncate flotilla-starred-card-name" title={card.name}>
          {card.name}
        </strong>
        {settings.model && !isCompactCard && card.model && (
          <Tooltip title={card.model}>
            <span className="pk-text-secondary pk-truncate flotilla-starred-model">
              {card.model}
            </span>
          </Tooltip>
        )}
      </Flex>
      <Flex {...between} gap={isCompactCard ? 4 : 6} justify="flex-end" style={badgeStyle}>
        {unread > 0 && badge('processing', `${unread} new`)}
        <StatusAge status={card.status} since={card.status_since} />
        <ToolButton
          label="Hide from Overview"
          className="flotilla-starred-hide"
          icon={<Icons.EyeInvisibleOutlined />}
          aria-label={`Hide ${card.name} from Overview`}
          disabled={!onHide}
          onClick={(event) => {
            event.stopPropagation();
            onHide?.();
          }}
        />
      </Flex>
    </Flex>
  );
  const codeBadge = (card.flotilla_code?.state === 'stale' ||
    (card.auto_reload_status?.pending_changes?.length ?? 0) > 0) && (
    <div>
      <FlotillaCodeTag code={card.flotilla_code} reloadStatus={card.auto_reload_status} />
    </div>
  );

  const replyClass = 'flotilla-starred-reply-text';
  const replyBlock = replyText ? (
    <div className="flotilla-starred-reply" title={card.last_reply ?? undefined}>
      <Flex gap={6} align="baseline" justify="space-between">
        <span className="pk-text-secondary">Last reply</span>
        {card.last_reply_ts && <ReplyAge since={card.last_reply_ts} />}
      </Flex>
      <div className={compact ? `${replyClass} ${replyClass}--compact` : replyClass}>
        {replyText}
      </div>
    </div>
  ) : null;

  const activity = settings.activity && (
    <ActivityTicker
      activities={card.activities}
      status={card.status}
      statusSince={card.status_since}
      compact={compact}
      singleLine={isCompactCard}
    />
  );

  function open(background = false) {
    onOpen(card);
    router.navigate(router.sessionPath(card.name), { background });
  }
  const cardHandlers = {
    role: 'button' as const,
    tabIndex: 0,
    'data-overview-card': card.id,
    ref: sortable.setNodeRef,
    style: {
      transform: CSS.Transform.toString(transform),
      transition: reducedMotion ? undefined : sortable.transition,
    },
    'data-overview-dragging': isDragging ? '' : undefined,
    onPointerDown: (event: React.PointerEvent<HTMLDivElement>) => {
      if (
        event.pointerType === 'touch' ||
        event.ctrlKey ||
        event.metaKey ||
        event.altKey ||
        event.shiftKey ||
        (event.target as Element).closest('button')
      )
        return;
      listeners?.onPointerDown(event);
    },
    onTouchStart: (event: React.TouchEvent<HTMLDivElement>) => {
      if (!(event.target as Element).closest('button')) listeners?.onTouchStart(event);
    },
    'aria-keyshortcuts': onMove ? 'Alt+ArrowUp Alt+ArrowDown' : undefined,
    ...router.openOnClick<HTMLDivElement>(open),
    onKeyDown: (event: KeyboardEvent<HTMLDivElement>) => {
      if (onMove && event.altKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
        event.preventDefault();
        onMove(event.key === 'ArrowUp' ? -1 : 1);
      } else if (
        event.target === event.currentTarget &&
        (event.key === 'Enter' || event.key === ' ')
      ) {
        event.preventDefault();
        open();
      }
    },
  };

  const identity = [header, codeBadge, childrenStrip(card, compact, onOpen)] as const;
  const pending = settings.pending && alerts;
  const status = settings.health && !isCompactCard && health(card);
  const details = isCompactCard
    ? [
        settings.runs && card.runs.length > 0 && (
          <div className="flotilla-starred-runs-compact">{card.runs.map(compactRun)}</div>
        ),
      ]
    : [progress(card, settings, compact), settings.peer_traffic && peers(card, compact)];
  const placeholder = settings.last_reply && !pending && (
    <span className="pk-text-secondary">no reply yet</span>
  );
  const body = row
    ? [
        column('id', ...identity, status),
        settings.activity && column('ticker', activity),
        (settings.pending || settings.last_reply) &&
          column('reply', pending, replyBlock ?? placeholder),
        (settings.runs || settings.tasks || settings.peer_traffic) && column('meta', ...details),
      ]
    : [...identity, pending, activity, replyBlock, ...details, status];
  return createElement('div', { className, ...cardHandlers }, ...body);
}

function column(name: string, ...children: ReactNode[]) {
  return createElement('div', { className: `flotilla-starred-row-col-${name}` }, ...children);
}

function StatusAge({ status, since }: { status: StarredCardData['status']; since: string | null }) {
  const { color, label } = STATUS_META[status];
  const elapsed = elapsedSince(since, useNow(1000));
  return badge(color, [label, elapsed].filter(Boolean).join(' · '));
}

function ReplyAge({ since }: { since: string }) {
  const age = elapsedSince(since, useNow(1000));
  return age && <span className={metricClass}>{age} ago</span>;
}
