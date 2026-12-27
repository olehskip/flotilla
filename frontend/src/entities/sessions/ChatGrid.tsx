import { FullscreenExitOutlined, FullscreenOutlined } from '@ant-design/icons';
import { Button, Empty, Flex, Segmented } from 'antd';
import { useTableQuery } from '#board-ui';
import * as React from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { SESSION_TABS } from '../../app/router';
import { usePageActive, useTabQueryUrl } from '../../app/tabs';
import * as ui from '../../app/uiState';
import { useNarrow } from '../../ui/useNarrow';
import { SessionView } from './SessionView';
import { ThinkingControl } from './ThinkingBlock';

type Pane = ui.SharedPaneState;
const EMPTY_PANES: Record<string, Pane> = {};
const subscribe = (listener: () => void) => ui.subscribeUiStateKey('panes', listener);
const getPanes = () => ui.getSharedValue('panes') ?? EMPTY_PANES;
const GAP = 12;
const COLUMNS = [0, 1, 2, 3, 4];

function normalizePane(pane?: Pane): Pane {
  const valid = SESSION_TABS.find((tab) => tab === pane?.tab);
  return {
    tab: valid && valid !== 'specs' ? valid : 'chat',
    strips: { doing: !!pane?.strips?.doing, notes: !!pane?.strips?.notes },
    collapsed: !!pane?.collapsed,
  };
}

function readViewport() {
  const { innerWidth: width, innerHeight, visualViewport } = window;
  return { width, height: Math.min(innerHeight, visualViewport?.height || innerHeight) };
}

function useViewport() {
  const [size, setSize] = React.useState(readViewport);
  React.useEffect(() => {
    const onResize = () => setSize(readViewport());
    const sources = [window, window.visualViewport];
    sources.forEach((source) => source?.addEventListener('resize', onResize));
    return () => sources.forEach((source) => source?.removeEventListener('resize', onResize));
  }, []);
  return size;
}

function autoColumns(width: number, panes: number) {
  return Math.min(width < 1000 ? 1 : width <= 1600 ? 2 : 3, Math.max(1, panes));
}

export function useGridColumns() {
  return useTableQuery({
    defaults: { cols: 0 },
    url: useTabQueryUrl(),
    validate: { cols: (value) => COLUMNS.includes(value) },
  });
}

type Controls = { columns: ReturnType<typeof useGridColumns>; panes: number };
export function GridControls({ columns, panes }: Controls) {
  const auto = autoColumns(useViewport().width, panes);
  const narrow = useNarrow();
  const label = (n: number) => (n ? String(n) : `Auto (${auto})`);
  const options = COLUMNS.map((value) => ({ value, label: label(value) }));
  const onChange = (cols: number) => columns.set({ cols });
  const picker = { options, value: columns.value.cols, onChange };
  return (
    <Flex gap={GAP} align="center" wrap>
      {!narrow && <Segmented<number> aria-label="Columns" size="small" {...picker} />}
      <ThinkingControl />
    </Flex>
  );
}

type Section = Omit<React.ComponentPropsWithoutRef<'section'>, 'children'>;
type PaneProps = Section & { children: (visible: boolean) => React.ReactNode };
function ChatPane({ children, ...props }: PaneProps) {
  const [visible, setVisible] = React.useState(false);
  const observe = React.useCallback((element: HTMLElement) => {
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return (
    <section ref={observe} {...props}>
      {children(visible)}
    </section>
  );
}

export function ChatGrid({ names, cols }: { names: string[]; cols: number }) {
  const active = usePageActive();
  const narrow = useNarrow();
  const prefs = React.useSyncExternalStore(subscribe, getPanes);
  const [maximised, setMaximised] = React.useState<string | null>(null);
  const [focused, setFocused] = React.useState<string | null>(null);
  const { width, height } = useViewport();
  const grid = React.useRef<HTMLDivElement>(null);
  const [bounds, setBounds] = React.useState({ top: 0, bottom: GAP });

  React.useLayoutEffect(() => {
    const el = grid.current;
    if (!el || !active) return;
    const main = el.closest('main');
    const measure = () => {
      if (!grid.current || !el.offsetParent) return;
      const bottom = main ? parseFloat(getComputedStyle(main).paddingBottom) || 0 : GAP;
      const top = Math.ceil(el.getBoundingClientRect().top + window.scrollY);
      setBounds((prev) => (prev.top === top && prev.bottom === bottom ? prev : { top, bottom }));
    };
    measure();
    const observer = new ResizeObserver(measure);
    if (el.parentElement) observer.observe(el.parentElement);
    if (main) observer.observe(main);
    return () => observer.disconnect();
  }, [active, width, height, names.length]);

  React.useEffect(() => {
    if (!maximised) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      const target = event.target as HTMLElement;
      if (!target.closest('input, textarea, [role="dialog"], [role="menu"]')) setMaximised(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [maximised]);

  const shown = maximised ? [maximised] : names;
  const columns = maximised ? 1 : cols || autoColumns(width, names.length);
  const rows = Math.max(1, Math.ceil(shown.length / columns));
  const room = height - bounds.top - bounds.bottom;
  const rowHeight = maximised ? room : Math.floor((room - GAP * (rows - 1)) / rows);
  const base = Math.max(rows === 1 ? 360 : 560, rowHeight);
  // A phone keyboard leaves less room below the 56px header.
  const fit = Math.max(160, height - 56 - bounds.bottom);
  const style = { gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` };

  function renderPane(name: string) {
    const isFocused = narrow && focused === name;
    const full = maximised === name;
    const toggle = () => setMaximised(full ? null : name);
    const focus = (on: boolean) =>
      setFocused((current) => (on ? name : current === name ? null : current));
    const pane = normalizePane(prefs[name]);
    function save(patch: Partial<Pane>) {
      const next = normalizePane({ ...pane, ...patch });
      ui.updateSharedValue('panes', (prev) => ({ ...prev, [name]: next }));
    }
    const collapsed = !full && !!pane.collapsed;
    const classes = ['flotilla-pane'];
    if (collapsed) classes.push('flotilla-pane-collapsed');
    if (isFocused) classes.push('flotilla-pane-focused');
    const Icon = full ? FullscreenExitOutlined : FullscreenOutlined;
    const label = full ? `Back to the grid from ${name}` : `Maximise ${name}`;
    const tools = (
      <HoverTooltip title={full ? 'Back to the grid (Esc)' : 'Maximise'}>
        <Button size="small" type="text" aria-label={label} icon={<Icon />} onClick={toggle} />
      </HoverTooltip>
    );
    const compact = { strips: pane.strips, onStrips: (strips: Pane['strips']) => save({ strips }) };
    const collapse = { collapsed, onToggle: () => save({ collapsed: !pane.collapsed }) };
    const mode = full ? {} : { compact, collapse };
    const view = { name, tab: pane.tab, headerTools: tools, chatPollMs: 3000, ...mode };
    return (
      <ChatPane
        key={name}
        className={classes.join(' ')}
        style={collapsed ? undefined : { height: isFocused ? Math.min(base, fit) : base }}
        aria-label={`Session ${name}`}
        onFocusCapture={() => focus(true)}
        onBlurCapture={({ currentTarget, relatedTarget }) => {
          if (!currentTarget.contains(relatedTarget)) focus(false);
        }}
      >
        {(visible) => (
          <SessionView
            {...view}
            onTab={(tab) => {
              if (tab !== 'specs') save({ tab });
            }}
            active={visible && active && !collapsed}
            inPane
          />
        )}
      </ChatPane>
    );
  }
  return (
    <Flex vertical gap={GAP}>
      {names.length === 0 && <Empty description="No sessions to show." />}
      <div ref={grid} className="flotilla-grid" style={style}>
        {shown.map(renderPane)}
      </div>
    </Flex>
  );
}
