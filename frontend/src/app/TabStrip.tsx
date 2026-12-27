import { CheckOutlined, DownOutlined, PlusOutlined, PushpinFilled } from '@ant-design/icons';
import { Badge, Button, Dropdown, Flex } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { HoverTooltip } from '../ui/HoverTooltip';
import type { Board } from '../entities/sessions/model';
import type { Workspace } from '../entities/workspaces/model';
import { useBoard } from '../entities/sessions/board';
import { useNarrow } from '../ui/useNarrow';
import * as tabStore from './tabs';
import { useOpenQuickSwitcher } from './QuickSwitcher';
import { artifactTabId } from './tabRoutes';
import { VIEW_ICONS } from './viewIcons';

/** A tab's title and dots: the session or workspace name, or the grid's sessions. */
export function tabInfo(url: string, board: Board | null, workspaces: Workspace[] | null) {
  const [, view, raw] = tabStore.pathOf(url).split('/');
  const id = raw && decodeURIComponent(raw);
  const params = new URLSearchParams(tabStore.searchOf(url));
  const idle = { busy: false, sleeping: false, attention: false, icon: null };
  if (view === 'sessions' && id) {
    const artifact = artifactTabId(url);
    if (artifact) {
      const file = params.get('abs') ?? params.get('path') ?? artifact;
      return { title: `${file.split('/').pop()} · ${id}`, ...idle };
    }
    const session = board?.sessions[id];
    const children = Object.values(board?.sessions ?? {}).filter((item) => item.parent === id);
    return {
      title: session?.parent ? session.title || id : id,
      sleeping: !!session?.hibernated && !session.running && !session.waking,
      busy: session?.status === 'busy' || children.some((item) => item.status === 'busy'),
      unread: session?.chat_unread_count,
      attention: !!session?.attention.length || children.some((item) => item.attention.length > 0),
      icon: null,
    };
  }
  if (view === 'workspaces' && id) {
    const name = workspaces?.find((item) => item.id === id)?.name ?? id;
    return { title: name, ...idle };
  }
  const names = (params.get('s') ?? '').split(',').filter(Boolean);
  return { title: `Grid: ${names.join(', ')}`, ...idle, icon: VIEW_ICONS.grid };
}

/** Alt+1..9 show a tab, Alt+W closes the active one, Alt+Shift+T reopens the last closed (B4). */
function useTabKeys(tabs: tabStore.Tab[], active: string | null) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!event.altKey || event.ctrlKey || event.metaKey) return;
      const digit = /^Digit([1-9])$/.exec(event.code);
      if (digit && !event.shiftKey) {
        const target = tabs[Number(digit[1]) - 1];
        if (target) tabStore.activate(target.id);
      } else if (event.code === 'KeyW' && !event.shiftKey && active) tabStore.closeTab(active);
      else if (event.code === 'KeyT' && event.shiftKey) tabStore.reopenClosed();
      else return;
      event.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [tabs, active]);
}

function dot(status: string, title = status) {
  return <span className={`flotilla-tab-dot flotilla-tab-${status}`} title={title} />;
}

export function TabStrip() {
  const { tabs, active } = tabStore.useTabs();
  const open = useOpenQuickSwitcher();
  const { board, workspaces } = useBoard();
  const [dragged, setDragged] = useState<string | null>(null);
  const size = useNarrow() ? 'large' : 'small';
  const button = { type: 'text', size, className: 'flotilla-tab-strip-btn' } as const;
  const strip = useRef<HTMLDivElement>(null);
  const drag = useRef<{ id: number; origin: number } | null>(null);
  useTabKeys(tabs, active);
  useEffect(() => {
    const tab = strip.current?.querySelector('.flotilla-tab-active');
    tab?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [active]);
  useEffect(() => {
    const element = strip.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey) return;
      const delta = Math.abs(event.deltaX) >= Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
      if (!delta || element.scrollWidth <= element.clientWidth) return;
      event.preventDefault();
      element.scrollLeft += delta;
    };
    element.addEventListener('wheel', onWheel, { passive: false });
    return () => element.removeEventListener('wheel', onWheel);
  }, []);

  function finish({ pointerId }: React.PointerEvent) {
    if (drag.current?.id === pointerId) drag.current = null;
  }
  const scroll: React.HTMLAttributes<HTMLDivElement> = {
    role: 'tablist',
    'aria-label': 'Open pages',
    className: 'flotilla-tab-scroll',
    onPointerDown({ currentTarget: el, button, pointerType, target, pointerId, clientX }) {
      if (button !== 0 || el.scrollWidth <= el.clientWidth) return;
      if (pointerType === 'mouse' && target !== el) return;
      drag.current = { id: pointerId, origin: el.scrollLeft + clientX };
    },
    onPointerMove({ currentTarget, pointerId, clientX }) {
      if (drag.current?.id === pointerId) currentTarget.scrollLeft = drag.current.origin - clientX;
    },
    onPointerUp: finish,
    onPointerCancel: finish,
    onDragOver({ currentTarget: el, clientX }) {
      if (!dragged || el.scrollWidth <= el.clientWidth) return;
      const { left, right } = el.getBoundingClientRect();
      if (clientX < left + 36) el.scrollLeft -= 12;
      else if (clientX > right - 36) el.scrollLeft += 12;
    },
  };

  const entries = tabs.map(({ id, url, pinned }, index) => {
    const { title, unread, busy, sleeping, attention, icon } = tabInfo(
      url,
      board.data,
      workspaces.data,
    );
    const selected = id === active;
    const status = (
      <>
        {busy && dot('busy')}
        {sleeping && dot('sleeping')}
        {attention && dot('attention', 'needs attention')}
        {icon}
      </>
    );
    const pin = () => tabStore.setPinned(id, !pinned);
    const close = () => tabStore.closeTab(id);
    const activate = () => tabStore.activate(id);
    const menu = {
      items: [
        { key: 'pin', label: pinned ? 'Unpin tab' : 'Pin tab', onClick: pin },
        { key: 'close', label: 'Close tab', disabled: pinned, onClick: close },
      ],
    };
    const tab: React.HTMLAttributes<HTMLDivElement> = {
      role: 'tab',
      tabIndex: 0,
      'aria-selected': selected,
      className: selected ? 'flotilla-tab-item flotilla-tab-active' : 'flotilla-tab-item',
      title: `${title} (right-click or double-click to ${pinned ? 'unpin' : 'pin'})`,
      draggable: true,
      onDragStart(event) {
        setDragged(id);
        event.dataTransfer.effectAllowed = 'move';
      },
      onDragOver: (event) => dragged && event.preventDefault(),
      onDrop(event) {
        event.preventDefault();
        if (dragged) tabStore.moveTab(dragged, index);
        setDragged(null);
      },
      onDragEnd: () => setDragged(null),
      onClick: activate,
      onDoubleClick: pin,
      onAuxClick: (event) => event.button === 1 && close(),
      onKeyDown(event) {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          activate();
        }
        if (event.key === 'Delete') close();
      },
    };
    const dismiss = {
      'aria-label': `Close ${title}`,
      onClick(event: React.MouseEvent) {
        event.stopPropagation();
        close();
      },
    };
    const item = (
      <Dropdown key={id} trigger={['contextMenu']} menu={menu}>
        <div {...tab}>
          {pinned && <PushpinFilled aria-label="pinned" className="flotilla-tab-pin" />}
          {status}
          <span className="pk-truncate flotilla-tab-title">{title}</span>
          {!!unread && <Badge count={unread} size="small" title="Unread replies" />}
          {!pinned && (
            <button type="button" className="flotilla-tab-close" {...dismiss}>
              ×
            </button>
          )}
        </div>
      </Dropdown>
    );
    const label = (
      <Flex gap={6} align="center">
        {status}
        <span className="pk-truncate" style={{ maxWidth: 260 }}>
          {title}
        </span>
      </Flex>
    );
    const option = {
      key: id,
      onClick: activate,
      icon: pinned ? <PushpinFilled aria-label="pinned" /> : undefined,
      label,
      extra: selected ? <CheckOutlined aria-label="current" /> : null,
    };
    return { item, option };
  });
  const menu = {
    items: entries.map((entry) => entry.option),
    style: { maxHeight: '60vh', overflowY: 'auto' as const },
  };
  return (
    <div className="flotilla-tab-strip">
      <div ref={strip} {...scroll}>
        {entries.map((entry) => entry.item)}
      </div>
      <HoverTooltip title="Open a session or workspace in a new tab">
        <Button
          {...button}
          icon={<PlusOutlined />}
          aria-label="New tab"
          onClick={() => open({ newTab: true })}
        />
      </HoverTooltip>
      <Dropdown trigger={['click']} menu={menu}>
        <Button
          {...button}
          className={`${button.className} flotilla-tab-all`}
          icon={<DownOutlined />}
          aria-label="All tabs"
          title="All open tabs"
        />
      </Dropdown>
    </div>
  );
}
