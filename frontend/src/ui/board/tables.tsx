import { Button, Empty } from 'antd';
import { createElement, createContext, useContext, useId, type ReactNode } from 'react';

export const StickyOffset = createContext(0);
const ScrollContainer = createContext<HTMLElement | null>(null);
type Content = { children: ReactNode };
type ScrollProps = Content & { container?: HTMLElement | null };
export function TableScrollProvider({ container = null, children }: ScrollProps) {
  return <ScrollContainer value={container}>{children}</ScrollContainer>;
}

export function useTableProps() {
  const offsetHeader = useContext(StickyOffset);
  const container = useContext(ScrollContainer);
  return {
    size: 'small' as const,
    scroll: { x: 'max-content' as const },
    sticky: container ? { offsetHeader: 0, getContainer: () => container } : { offsetHeader },
  };
}
type Count = { shown: number; total?: number; noun: string | readonly [string, string] };
type SectionSlot = 'title' | 'extra' | 'toolbar' | 'status' | 'footer';
type TableSectionProps = Content &
  Partial<Record<SectionSlot, ReactNode>> & {
    headingLevel?: 2 | 3;
    className?: string;
    count?: Count | null;
    card?: boolean;
  };
function RowCount({ shown, total = shown, noun }: Count) {
  const label = typeof noun === 'string' ? noun : noun[total === 1 ? 0 : 1];
  return (
    <span className="pk-table-section__count pk-text-secondary" role="status">
      {shown === total ? shown : `${shown} of ${total}`} {label}
    </span>
  );
}

export function TableSection(props: TableSectionProps) {
  const { title, count, extra, card = true, className = '' } = props;
  const id = useId();
  const Heading = props.headingLevel === 3 ? 'h3' : 'h2';
  const slot = (name: SectionSlot) =>
    props[name] && <div className={`pk-table-section__${name}`}>{props[name]}</div>;
  const heading =
    title && createElement(Heading, { className: 'pk-table-section__title', id }, title);
  const classes = `pk-table-section ${card ? 'pk-table-section--card' : ''} ${className}`;
  return (
    <section className={classes} aria-labelledby={title ? id : undefined}>
      {(title || count || extra) && (
        <div className="pk-table-section__header">
          <div className="pk-table-section__heading">
            {heading}
            {count && <RowCount {...count} />}
          </div>
          {slot('extra')}
        </div>
      )}
      {slot('toolbar')}
      {slot('status')}
      <div className="pk-table-section__body">{props.children}</div>
      {slot('footer')}
    </section>
  );
}
type Field = { label: string; children: ReactNode | ((id: string) => ReactNode) };
export function FilterField({ label, children }: Field) {
  const id = useId();
  const field = typeof children === 'function';
  const props = { className: 'pk-text-secondary', htmlFor: field ? id : undefined };
  return (
    <div className="pk-filter-field">
      {createElement(field ? 'label' : 'span', props, label)}
      {field ? children(id) : children}
    </div>
  );
}
type Filters = { filtered: boolean; onClear: () => void };
function ClearFilters({ onClear }: Pick<Filters, 'onClear'>) {
  function clear({ currentTarget: button }: React.MouseEvent<HTMLElement>) {
    const bar =
      button.closest<HTMLElement>('.pk-filter-bar') ??
      button.closest('section')?.querySelector<HTMLElement>('.pk-filter-bar');
    onClear();
    bar?.focus();
  }
  return createElement(Button, { type: 'link', size: 'small', onClick: clear }, 'Clear filters');
}

export function FilterBar({ filtered, onClear, children }: Content & Filters) {
  return (
    <div className="pk-filter-bar" role="group" tabIndex={-1} aria-label="Filters">
      {children}
      {filtered && <ClearFilters onClear={onClear} />}
    </div>
  );
}
type EmptyState = { noun: string; error?: boolean; loading?: boolean; empty?: ReactNode };
type EmptyProps = Partial<Filters> & EmptyState;
export function TableEmpty({ noun, filtered, onClear, error, loading, empty }: EmptyProps) {
  if (loading) return null;
  if (error) return <span className="pk-text-secondary">Couldn't load {noun}</span>;
  const description = filtered ? `No ${noun} match these filters` : (empty ?? `No ${noun}`);
  return (
    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={description}>
      {filtered && onClear && <ClearFilters onClear={onClear} />}
    </Empty>
  );
}
type MoreProps = { hasMore: boolean; onLoad: () => void; noun: string };
export function LoadMore({ hasMore, onLoad, noun }: MoreProps) {
  if (!hasMore) return null;
  return createElement(Button, { 'aria-label': `Load more ${noun}`, onClick: onLoad }, 'Load more');
}
