import enUS from 'antd/locale/en_US';
import { CheckOutlined, CopyOutlined } from '@ant-design/icons';
import { App, Button, ConfigProvider, Skeleton, type ThemeConfig } from 'antd';
import * as React from 'react';
import { useState, type ReactNode } from 'react';
import { HoverTooltip } from '../HoverTooltip';
import { StickyOffset } from './tables';
type Content = { children: ReactNode };
type PanelProps = Content & { brandColor: string; theme: ThemeConfig; stickyOffset?: number };
export function PanelRoot({ brandColor, theme, stickyOffset = 0, children }: PanelProps) {
  return (
    <ConfigProvider
      locale={enUS}
      theme={{
        ...theme,
        token: {
          colorPrimary: brandColor,
          colorInfo: brandColor,
          colorLink: brandColor,
          colorLinkHover: '#1d39c4',
          colorBgLayout: '#f5f7fa',
          colorBorderSecondary: '#e6ebf1',
          colorTextSecondary: '#5b6577',
          colorTextTertiary: '#5b6577',
          colorTextDescription: '#5b6577',
          colorTextPlaceholder: '#606b7e',
          colorWarningText: '#a15c00',
          fontFamily:
            "'Inter Variable', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, 'Noto Sans', sans-serif",
          fontFamilyCode:
            "'JetBrains Mono Variable', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
          ...theme.token,
        },
        components: {
          ...theme.components,
          Table: { headerBg: '#f8f9fc', rowHoverBg: '#f7f8ff', ...theme.components?.Table },
        },
      }}
    >
      <StickyOffset value={stickyOffset}>{children}</StickyOffset>
    </ConfigProvider>
  );
}

export function PageHeading({ actions, children }: Content & { actions: ReactNode }) {
  return (
    <div className="pk-page-heading">
      <div className="pk-page-heading__main">{children}</div>
      <div className="pk-page-heading__actions">{actions}</div>
    </div>
  );
}

export function EmptyValue({ children = '—' }: { children?: ReactNode }) {
  return <span className="pk-text-secondary">{children}</span>;
}

export function orEmpty(text: string | null | undefined) {
  return text && text !== '—' ? text : <EmptyValue />;
}
const LoadingStats = React.createContext(false);
type GroupProps = Content & { label: string; loading?: boolean; size?: 'small' | 'default' };
export function StatGroup({ label, loading = false, size = 'default', children }: GroupProps) {
  const className = `pk-stat-group pk-stat-group--${size}`;
  return (
    <div role="group" aria-label={label} aria-busy={loading} className={className}>
      <LoadingStats value={loading}>{children}</LoadingStats>
    </div>
  );
}
type StatProps = {
  label: ReactNode;
  value: string | number | null | undefined;
  caption?: ReactNode;
  tone?: 'neutral' | 'warning' | 'danger';
  onClick?: () => void;
};
export function StatCard({ label, value, caption, tone = 'neutral', onClick }: StatProps) {
  const loading = React.useContext(LoadingStats);
  const Card = onClick ? 'button' : 'div';
  const className = `pk-stat-card pk-stat-card--${tone}`;
  return (
    <Card type={onClick ? 'button' : undefined} className={className} onClick={onClick}>
      <span className="pk-stat-card__label">{label}</span>
      <span className="pk-stat-card__value">
        {loading ? <Skeleton.Input active size="small" /> : (value ?? <EmptyValue />)}
      </span>
      {!loading && caption && <span className="pk-text-secondary">{caption}</span>}
    </Card>
  );
}
const kyiv = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Europe/Kyiv',
  dateStyle: 'short',
  timeStyle: 'medium',
});

export function formatTimestamp(value: number | Date | string | null | undefined) {
  if (value == null) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : kyiv.format(date);
}
function startClock(interval: number) {
  const listeners = new Set<() => void>();
  const timer = window.setInterval(() => {
    clock.now = Date.now();
    listeners.forEach((notify) => notify());
  }, interval);
  const clock = { now: Date.now(), listeners, timer };
  clocks.set(interval, clock);
  return clock;
}
const clocks = new Map<number, ReturnType<typeof startClock>>();
/** Share one timer per cadence, starting only when a consumer commits. */
export function useNow(intervalMs = 1000) {
  const [initial] = useState(Date.now);
  const subscribe = React.useCallback(
    (listener: () => void) => {
      const { listeners, timer } = clocks.get(intervalMs) ?? startClock(intervalMs);
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
        if (listeners.size) return;
        window.clearInterval(timer);
        clocks.delete(intervalMs);
      };
    },
    [intervalMs],
  );
  const now = () => clocks.get(intervalMs)?.now ?? initial;
  return React.useSyncExternalStore(subscribe, now, () => initial);
}

export function JsonView({ value }: { value: unknown }) {
  const maxChars = 20_000;
  const text = JSON.stringify(value, null, 2) ?? '';
  const [expanded, setExpanded] = useState(false);
  const truncated = !expanded && text.length > maxChars;
  const [copied, setCopied] = useState(false);
  const timer = React.useRef<number>(undefined);
  const { message } = App.useApp();
  React.useEffect(() => () => window.clearTimeout(timer.current), []);
  async function copyJson() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 1500);
    } catch {
      void message.error('Could not copy JSON');
    }
  }
  const icon = copied ? <CheckOutlined /> : <CopyOutlined />;
  const copyProps = { className: 'pk-json-view__copy', 'aria-label': 'Copy JSON' };
  const showAll = { type: 'link' as const, onClick: () => setExpanded(true) };
  return (
    <div className="pk-json-view">
      <pre>{truncated ? text.slice(0, maxChars) : text}</pre>
      {truncated && <Button {...showAll}>Show all</Button>}
      <HoverTooltip title="Copy JSON">
        <Button type="text" size="small" icon={icon} onClick={copyJson} {...copyProps} />
      </HoverTooltip>
    </div>
  );
}
