import { elementOf, watchSelection } from './selection';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

type Position = { top: number; left: number; width: number };
type SelectionPlacement =
  | { dock?: undefined; position: Position & { height: number } }
  | { dock: 'top' | 'bottom'; position: Position; rangeEdge: number; visibleHeight: number };
type Excerpt = { block: number; quote: string };
type SelectionAction = Excerpt & { start: number; hash: string } & SelectionPlacement;

const DISALLOWED_ENDPOINT_SELECTOR =
  '.flotilla-review-comment, .flotilla-review-editor, .flotilla-review-unplaced, .flotilla-review-footer, .flotilla-review-add, .flotilla-review-selection';

const SKIP_CONTENT_SELECTOR =
  '[aria-hidden="true"], button, .flotilla-fenced-copy, .flotilla-mermaid-bar, svg, style, script';

const structural = new Set('UL OL TABLE THEAD TBODY TFOOT TR BLOCKQUOTE'.split(' '));
const blocks = new Set('P LI TR H1 H2 H3 H4 H5 H6 BLOCKQUOTE PRE UL OL DIV'.split(' '));
const blockNeighbors = new Set([...blocks, 'TABLE', 'HR']);
const sourceSelector = '[data-review-source]';
const sourceOf = (node: Node) => elementOf(node)?.closest<HTMLElement>(sourceSelector);
const blockOf = (source: HTMLElement) => Number(source.dataset.reviewSource);

type Segment = { block: number; text: string };
export function joinReviewBlocks(segments: readonly Segment[]): Excerpt | null {
  const parts = segments.filter((part) => part.text.trim());
  const last = parts.at(-1);
  return last ? { block: last.block, quote: parts.map((part) => part.text).join('\n\n') } : null;
}

function isStructuralWhitespace(node: Text) {
  if (node.data.trim()) return false;
  const tag = node.parentElement?.tagName.toUpperCase() ?? '';
  if (structural.has(tag)) return true;
  if (tag !== 'LI' && tag !== 'DIV') return false;
  return [node.previousSibling, node.nextSibling].some((sibling) =>
    sibling?.nodeType === Node.ELEMENT_NODE
      ? blockNeighbors.has((sibling as Element).tagName.toUpperCase())
      : !sibling && node.data.includes('\n'),
  );
}

// A null slice lies outside the range. Empty slices still anchor literal selections.
function textSlice(node: Text, range: Range) {
  const start = node === range.startContainer ? range.startOffset : undefined;
  const end = node === range.endContainer ? range.endOffset : undefined;
  if (start === undefined && end === undefined && range.comparePoint(node, 0)) return null;
  return node.data.slice(start, end);
}

function extractSourceText(source: HTMLElement, range: Range) {
  let text = '';
  let separator = '';
  let afterBreak = false;
  // Defer separators through empty elements. A row break takes precedence over a cell tab.
  function boundary(tag: string) {
    if (blocks.has(tag)) separator = '\n';
    else if (tag === 'TH' || tag === 'TD') separator ||= '\t';
    else return;
    if (!text) separator = '';
    afterBreak = false;
  }
  function visit(node: Node, pre: boolean) {
    if (node.nodeType === Node.TEXT_NODE) {
      const child = node as Text;
      if (!pre && isStructuralWhitespace(child)) return;
      let chunk = textSlice(child, range);
      if (!chunk) return;
      if (!pre && afterBreak) {
        afterBreak = false;
        chunk = chunk.replace(/^\r?\n/, '');
        if (!chunk) return;
      }
      if (pre || separator !== '\n' || !text.endsWith('\n')) text += separator;
      text += chunk;
      separator = '';
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const element = node as Element;
    if (element.matches(SKIP_CONTENT_SELECTOR) || !range.intersectsNode(element)) return;
    const tag = element.tagName.toUpperCase();
    if (tag === 'BR') {
      text += separator + '\n';
      separator = '';
      afterBreak = true;
      return;
    }
    boundary(tag);
    for (const child of node.childNodes) visit(child, pre || tag === 'PRE');
    boundary(tag);
  }
  for (const child of source.childNodes) visit(child, false);
  return text;
}

export function extractMarkdownSelection(mdRoot: HTMLElement, range: Range): Excerpt | null {
  if (range.collapsed) return null;
  for (const node of [range.startContainer, range.endContainer])
    if (!mdRoot.contains(node) || elementOf(node)?.closest(DISALLOWED_ENDPOINT_SELECTOR))
      return null;
  const segments: Segment[] = [];
  for (const source of mdRoot.querySelectorAll<HTMLElement>(sourceSelector)) {
    if (!range.intersectsNode(source)) continue;
    const block = blockOf(source);
    if (!Number.isFinite(block)) continue;
    segments.push({ block, text: extractSourceText(source, range) });
  }
  return joinReviewBlocks(segments);
}

export function extractLiteralSelection(
  source: HTMLElement,
  range: Range,
): { quote: string; start: number } {
  if (range.collapsed) return { quote: '', start: 0 };
  const walker = source.ownerDocument.createTreeWalker(source, NodeFilter.SHOW_TEXT);
  let quote = '';
  let offset = 0;
  let start: number | undefined;
  for (let current = walker.nextNode(); current; current = walker.nextNode()) {
    const node = current as Text;
    const hidden = node.parentElement?.closest('[aria-hidden="true"]');
    if (hidden && hidden !== source && source.contains(hidden)) continue;
    const chunk = textSlice(node, range);
    if (node === range.startContainer) start = offset + range.startOffset;
    if (chunk !== null) {
      if (chunk || node !== range.endContainer) start ??= offset;
      quote += chunk;
    }
    if (node === range.endContainer) break;
    offset += node.length;
  }
  return { quote, start: start ?? 0 };
}

function selectionPlacement(
  range: Range,
  source: HTMLElement,
  canHover: boolean,
): SelectionPlacement | null {
  const root = document.documentElement;
  const {
    offsetLeft: x = 0,
    offsetTop: y = 0,
    width = root.clientWidth,
    height = root.clientHeight,
  } = window.visualViewport ?? {};
  const viewportBottom = y + height;
  const page = source.closest('.flotilla-page');
  const pageBox = page?.getBoundingClientRect();
  const header = page?.parentElement?.querySelector(':scope > .flotilla-head');
  const dockTop = Math.max(y, header?.getBoundingClientRect().bottom ?? y);
  const leftEdge = Math.max(x, pageBox?.left ?? x);
  const topEdge = Math.max(dockTop, pageBox?.top ?? dockTop);
  const rightEdge = Math.min(x + width, pageBox?.right ?? Infinity);
  const bottomEdge = Math.min(viewportBottom, pageBox?.bottom ?? Infinity);
  const sourceBox = (source.closest('.flotilla-review-text') ?? source).getBoundingClientRect();
  const rect = range.getBoundingClientRect();
  const left = Math.max(leftEdge, sourceBox.left, rect.left);
  const right = Math.min(rightEdge, sourceBox.right, rect.right);
  const top = Math.max(topEdge, sourceBox.top, rect.top);
  const bottom = Math.min(bottomEdge, sourceBox.bottom, rect.bottom);
  if (left >= right || top >= bottom) return null;

  if (!canHover) {
    const dock = top + bottom >= topEdge + bottomEdge ? 'top' : 'bottom';
    return {
      dock,
      rangeEdge: dock === 'top' ? top : bottom,
      visibleHeight: bottomEdge - topEdge,
      position: { left: x, top: dock === 'top' ? dockTop : viewportBottom, width },
    };
  }
  const button = { width: 84, height: 28 };
  const gap = 6;
  const minX = leftEdge + gap;
  const minY = topEdge + gap;
  const maxX = rightEdge - gap - button.width;
  const maxY = bottomEdge - gap - button.height;
  if (minX > maxX || minY > maxY) return null;
  const above = top - button.height - gap;
  const center = (left + right - button.width) / 2;
  const buttonTop = Math.max(minY, Math.min(above >= minY ? above : bottom + gap, maxY));
  return { position: { ...button, top: buttonTop, left: Math.max(minX, Math.min(center, maxX)) } };
}

export function useReviewSelection(
  reader: React.RefObject<HTMLElement | null>,
  enabled: boolean,
  hash: string,
) {
  const [selection, setSelection] = useState<SelectionAction | null>(null);
  const [touch, setTouch] = useState<{ block: number; hash: string } | null>(null);
  const pressed = useRef<{ pointerId: number; button: HTMLElement } | null>(null);
  const dockRef = useRef<HTMLDivElement>(null);
  const activeSelection = enabled && selection?.hash === hash ? selection : null;

  useLayoutEffect(() => {
    const root = reader.current;
    const dock = dockRef.current;
    if (!activeSelection?.dock || !root || !dock) return;
    const dockBox = dock.getBoundingClientRect();
    if (dockBox.height >= activeSelection.visibleHeight) return;
    const atTop = activeSelection.dock === 'top';
    const { rangeEdge } = activeSelection;
    if (atTop ? dockBox.bottom <= rangeEdge : dockBox.top >= rangeEdge) return;

    // Reserve the covered strip without reflowing or replacing the selected text.
    const readerBox = root.getBoundingClientRect();
    const top = atTop ? Math.max(0, dockBox.bottom - readerBox.top) : 0;
    const bottom = atTop ? 0 : Math.max(0, readerBox.bottom - dockBox.top);
    const previous = root.style.clipPath;
    root.style.clipPath = `inset(${top}px 0px ${bottom}px)`;
    return () => {
      root.style.clipPath = previous;
    };
  }, [activeSelection, reader]);

  useEffect(() => {
    if (!enabled) {
      setSelection(null);
      setTouch(null);
      return;
    }
    const coarse = window.matchMedia('(pointer: coarse)');
    const hover = window.matchMedia('(hover: hover) and (pointer: fine)');
    const viewport = window.visualViewport;
    let releaseTimer: number | undefined;
    const update = () => {
      if (pressed.current !== null) return;
      const current = window.getSelection();
      const root = reader.current;
      if (!root || !current?.rangeCount || current.isCollapsed) return setSelection(null);
      const range = current.getRangeAt(0);
      const startSource = sourceOf(range.startContainer);
      const endSource = sourceOf(range.endContainer);

      const literal = startSource?.tagName === 'CODE' || endSource?.tagName === 'CODE';
      const source = literal ? startSource : root.querySelector<HTMLElement>('.flotilla-md');
      if (!source || (literal && (source !== endSource || !root.contains(source))))
        return setSelection(null);
      const excerpt = literal
        ? { block: blockOf(source), ...extractLiteralSelection(source, range) }
        : extractMarkdownSelection(source, range);
      if (!excerpt?.quote.trim()) return setSelection(null);
      const placement = selectionPlacement(range, source, hover.matches);
      setSelection(placement ? { start: 0, ...excerpt, hash, ...placement } : null);
    };
    const release = () => {
      pressed.current = null;
      update();
    };
    const finishPress = (event: globalThis.PointerEvent) => {
      const press = pressed.current;
      if (press?.pointerId !== event.pointerId) return;
      if (event.type === 'pointercancel') return release();
      const target = event.isTrusted
        ? document.elementFromPoint(event.clientX, event.clientY)
        : event.target;
      if (!(target instanceof Node) || !press.button.contains(target)) return release();
      // Safari can send its synthesized click after the pointerup task.
      releaseTimer = window.setTimeout(() => {
        if (pressed.current === press) release();
      }, 400);
    };
    const activate = (event: MouseEvent) => {
      const target = event.target;
      if (!event.isTrusted || !(target instanceof Element)) return;
      const source = sourceOf(target);
      const tapped =
        ('pointerType' in event && event.pointerType === 'touch') ||
        (coarse.matches && event.detail > 0);
      if (source && reader.current?.contains(source) && tapped) {
        setTouch({ block: blockOf(source), hash });
      } else if (!target.closest('.flotilla-review-block') || !reader.current?.contains(target)) {
        setTouch(null);
      }
    };
    const controller = watchSelection(update, document);
    const capture = { signal: controller.signal, capture: true };
    document.addEventListener('click', activate, capture);
    for (const event of ['pointerup', 'pointercancel'] as const)
      document.addEventListener(event, finishPress, capture);
    window.addEventListener('blur', release, controller);
    hover.addEventListener('change', update, controller);
    viewport?.addEventListener('resize', update, controller);
    viewport?.addEventListener('scroll', update, controller);
    return () => {
      window.clearTimeout(releaseTimer);
      pressed.current = null;
      controller.abort();
    };
  }, [enabled, hash, reader]);

  const clearSelection = useCallback(() => {
    pressed.current = null;
    setSelection(null);
    window.getSelection()?.removeAllRanges();
  }, []);

  return {
    selection: activeSelection,
    dockRef,
    touchBlock: enabled && touch?.hash === hash ? touch.block : null,
    holdSelection: (event: React.PointerEvent<HTMLElement>) => {
      if (event.button !== 0) return;
      event.preventDefault();
      pressed.current = { pointerId: event.pointerId, button: event.currentTarget };
      setSelection(selection);
    },
    clearSelection,
  };
}
