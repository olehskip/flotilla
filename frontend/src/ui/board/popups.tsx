import { ReloadOutlined } from '@ant-design/icons';
import { LiveStatus } from './status';
import { HoverTooltip } from '../HoverTooltip';
import { Button, Flex, Modal, Tabs } from 'antd';
import * as React from 'react';
import { useState, useRef, useEffect, useLayoutEffect, type ReactNode } from 'react';
import { TableScrollProvider } from './tables';
type Reason = 'open' | 'reopen' | 'promote' | 'return' | 'tab' | 'header';
type Activation = { seq: number; reason: Reason };
type Target = { kind: string; id: string; tab?: string };
type Entry = { key: string; ref: Target; tab: string; activation: Activation };
type Content = { children: ReactNode };
type Popup<Tab extends string> = {
  tab: Tab;
  activation: Activation;
  interactive: boolean;
  layer: number;
  label: string;
  selectTab(tab: Tab): void;
  close(): void;
};
export type EntityPopupProps<Id, Tab extends string> = { id: Id; popup: Popup<Tab> };
type Kind<Id, Tab extends string> = {
  kind: string;
  identity(id: Id): readonly string[];
  label(id: Id): string;
  tabs: readonly Tab[];
  component: React.ComponentType<EntityPopupProps<Id, Tab>>;
};
export function defineEntityKind<Id extends string, Tab extends string>(kind: Kind<Id, Tab>) {
  const ref = (id: Id, options?: { tab?: Tab }) => ({ kind: kind.kind, id, ...options });
  return { ...kind, ref };
}

export function createEntityRegistry<Tab extends string>(kinds: Kind<string, Tab>[]) {
  const registry = new Map(kinds.map((kind) => [kind.kind, kind]));
  return (name: string) => {
    const kind = registry.get(name);
    if (!kind) throw new Error(`Unknown entity kind ${name}`);
    return kind as unknown as Kind<string, string>;
  };
}
type Controller = {
  registry: ReturnType<typeof createEntityRegistry>;
  entries: Entry[];
  open(target: Target, options?: { invoker?: HTMLElement }): void;
  close(key: string | string[], options?: { reason: 'program' }): void;
  select(key: string, tab: string): void;
};
const Popups = React.createContext<Controller | null>(null);

export function useEntityPopups() {
  const controller = React.useContext(Popups);
  if (!controller) throw new Error('EntityPopupProvider is missing');
  return controller;
}

export function usePopupsOpen() {
  return useEntityPopups().entries.length > 0;
}
function activate(entry: Entry, reason: Reason, tab = entry.tab): Entry {
  return { ...entry, tab, activation: { seq: entry.activation.seq + 1, reason } };
}
type ProviderProps = Content & Pick<Controller, 'registry'>;
export function EntityPopupProvider({ registry, children }: ProviderProps) {
  const [entries, setEntries] = useState<Entry[]>([]);
  const invoker = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!entries.length) {
      invoker.current?.focus();
      invoker.current = null;
    }
  }, [entries]);
  const open: Controller['open'] = (ref, options) => {
    const kind = registry(ref.kind);
    const key = JSON.stringify([ref.kind, ...kind.identity(ref.id)]);
    if (!entries.length)
      invoker.current ??=
        options?.invoker ??
        (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    setEntries((stack) => {
      const previous = stack.find((entry) => entry.key === key);
      const tab =
        ref.tab && kind.tabs.includes(ref.tab) ? ref.tab : (previous?.tab ?? kind.tabs[0]);
      const next: Entry = previous
        ? activate(previous, ref.tab || previous === stack.at(-1) ? 'reopen' : 'promote', tab)
        : { key, ref, tab, activation: { seq: 1, reason: 'open' } };
      return [...stack.filter((entry) => entry.key !== key), next];
    });
  };
  const close: Controller['close'] = (key, options) => {
    const keys = new Set(Array.isArray(key) ? key : [key]);
    if (!keys.size) return;
    setEntries((stack) => {
      const top = stack.at(-1);
      if (!top || (options?.reason !== 'program' && !keys.has(top.key))) return stack;
      const next = stack.filter((entry) => !keys.has(entry.key));
      const revealed = next.at(-1);
      if (revealed && revealed !== top) next[next.length - 1] = activate(revealed, 'return');
      return next;
    });
  };
  const select: Controller['select'] = (key, tab) => {
    setEntries((stack) => {
      const top = stack.at(-1);
      if (top?.key !== key) return stack;
      return [...stack.slice(0, -1), activate(top, top.tab === tab ? 'header' : 'tab', tab)];
    });
  };
  return <Popups value={{ registry, entries, open, close, select }}>{children}</Popups>;
}

export function EntityPopupHost() {
  const { entries, registry, select, close } = useEntityPopups();
  return entries.map(({ key, ref, ...entry }, layer) => {
    const { component: Component, label } = registry(ref.kind);
    const popup: Popup<string> = {
      ...entry,
      layer,
      label: label(ref.id),
      interactive: layer === entries.length - 1,
      selectTab: (tab) => select(key, tab),
      close: () => close(key),
    };
    return <Component key={key} id={ref.id} popup={popup} />;
  });
}
/** Deliver each visible activation once, including entries first shown on return. */
export function useActivation<Tab extends string>(
  popup: Pick<Popup<Tab>, 'interactive' | 'tab' | 'activation'>,
  run: (tab: Tab, reason: Reason) => void,
) {
  const delivered = useRef<number>(undefined);
  useEffect(() => {
    const { interactive, tab, activation } = popup;
    if (!interactive || delivered.current === activation.seq) return;
    // Let StrictMode discard its first mount before a resource starts a read.
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      const reason = delivered.current === undefined ? 'open' : activation.reason;
      delivered.current = activation.seq;
      run(tab, reason);
    });
    return () => {
      active = false;
    };
  }, [popup, run]);
}

export function EntityLink({ to, children }: Content & { to: Target }) {
  const { open } = useEntityPopups();
  const onClick = ({ currentTarget }: React.MouseEvent<HTMLElement>) =>
    open(to, { invoker: currentTarget });
  return (
    <Button className="pk-entity-link" type="link" size="small" onClick={onClick}>
      {children}
    </Button>
  );
}
/** Keep the tab name stable when Ant Design adds a live position announcement on focus. */
function TabLabel({ children }: Content) {
  const id = React.useId();
  function labelTab(label: HTMLSpanElement | null) {
    label?.closest('[role="tab"]')?.setAttribute('aria-labelledby', id);
  }
  return React.createElement('span', { id, ref: labelTab }, children);
}
function Pane({ children }: Content) {
  const [container, setContainer] = useState<HTMLDivElement | null>(null);
  return (
    <div ref={setContainer} className="pk-entity-popup__pane" data-entity-popup-scroll="">
      <TableScrollProvider container={container}>
        <div className="pk-entity-popup__pane-content">{children}</div>
      </TableScrollProvider>
    </div>
  );
}
function overlayOpen() {
  return Array.from(
    document.querySelectorAll<HTMLElement>(
      '.ant-tooltip,.ant-popover,.ant-select-dropdown,.ant-dropdown,.ant-picker-dropdown,.ant-drawer-open,.ant-modal-root:not(.pk-entity-popup) .ant-modal',
    ),
  ).some((node) => node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden');
}
export function snapshotReload(
  resource: React.ComponentProps<typeof LiveStatus>['resource'],
  what: string,
  onClick: () => void,
  label: string,
  iconOnly = false,
) {
  const props = {
    icon: <ReloadOutlined />,
    loading: resource.loading,
    onClick,
    'aria-label': label,
  };
  const button = iconOnly ? <Button type="text" {...props} /> : <Button {...props}>Reload</Button>;
  return (
    <>
      <LiveStatus mode="snapshot" resource={resource} what={what} />
      {iconOnly ? <HoverTooltip title={label}>{button}</HoverTooltip> : button}
    </>
  );
}

type PopupProps<Tab extends string> = {
  popup: Popup<Tab>;
  title: string;
  status?: ReactNode;
  tabBarExtra?: ReactNode;
  tabs: { key: Tab; label: ReactNode; children: ReactNode }[];
};
export function EntityPopup<Tab extends string>(props: PopupProps<Tab>) {
  const { popup, title, status, tabBarExtra, tabs } = props;
  const content = useRef<HTMLDivElement>(null);
  const lastFocus = useRef<HTMLElement>(null);
  const { interactive, activation, close } = popup;
  useEffect(() => {
    if (!interactive) return;
    function escape(event: KeyboardEvent) {
      if (event.key === 'Escape' && !event.defaultPrevented && !overlayOpen()) close();
    }
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [interactive, close]);
  useLayoutEffect(() => {
    if (!interactive) return;
    const frame = requestAnimationFrame(() => {
      const previous = lastFocus.current;
      if (activation.reason === 'return' && previous?.isConnected) previous.focus();
      else
        content.current?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [interactive, activation]);
  const extra = React.createElement(Flex, { align: 'center', gap: 8 }, tabBarExtra);
  const items = tabs.map((item) => ({
    ...item,
    label: <TabLabel>{item.label}</TabLabel>,
    children: <Pane>{item.children}</Pane>,
  }));
  function rememberFocus(event: React.FocusEvent<HTMLDivElement>) {
    lastFocus.current = event.target;
  }
  return (
    <Modal
      open={interactive}
      centered
      width="var(--popup-width, 94vw)"
      zIndex={1000 + popup.layer * 100}
      keyboard={false}
      focusable={{ focusTriggerAfterClose: false }}
      rootClassName="pk-entity-popup"
      aria-label={title}
      closable={{ 'aria-label': `Close ${popup.label}` }}
      footer={null}
      onCancel={interactive ? close : undefined}
    >
      <div ref={content} className="pk-entity-popup__content" onFocus={rememberFocus}>
        <div className="pk-entity-popup__header">
          <h2 className="pk-entity-popup__title pk-truncate">{title}</h2>
          {status}
        </div>
        <Tabs
          activeKey={popup.tab}
          onTabClick={(key) => popup.selectTab(key as Tab)}
          tabBarExtraContent={extra}
          items={items}
        />
      </div>
    </Modal>
  );
}
