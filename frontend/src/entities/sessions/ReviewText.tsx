import { memo, useLayoutEffect, useMemo, useRef, type CSSProperties, type RefObject } from 'react';
import { splitSourceLines, type ReviewLines } from './reviewArtifactPath';
import { reviewAnchor } from './reviewDrafts';

/** Scroll once per highlight, including when a hidden tab becomes active. */
export function useReviewHighlight(
  root: RefObject<HTMLElement | null>,
  active: boolean,
  key: string | null,
  selector: string,
  markdownLines?: number,
) {
  const scrolled = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (key === null) {
      scrolled.current = null;
      return;
    }
    if (!active || key === scrolled.current) return;
    const target = root.current?.querySelector(selector);
    if (!target) return;
    scrolled.current = key;
    const tall =
      markdownLines !== undefined &&
      target.getBoundingClientRect().height >
        (window.visualViewport?.height ?? document.documentElement.clientHeight) * 0.6;
    target.scrollIntoView({ block: tall ? 'start' : 'center', inline: 'nearest' });
  }, [root, active, key, selector, markdownLines]);
}

/** Render numbered source lines in a CSS Grid so wrapped lines keep 1-to-1 gutter alignment. */
export const ReviewText = memo(function ReviewText({
  source,
  lines,
  active = true,
  wrap = false,
}: {
  source: string;
  lines?: ReviewLines;
  active?: boolean;
  wrap?: boolean;
}) {
  const box = useRef<HTMLPreElement>(null);
  const sourceLines = useMemo(() => splitSourceLines(source), [source]);
  const count = sourceLines.length;
  const start = lines && lines.line <= count ? lines.line : undefined;
  const end = start !== undefined ? Math.min(lines?.end ?? start, count) : undefined;
  const digits = Math.max(2, String(count).length);
  const gutterStyle = useMemo(
    () =>
      ({
        '--flotilla-review-gutter': `calc(${digits}ch + 2 * var(--ant-padding-sm))`,
      }) as CSSProperties,
    [digits],
  );

  useReviewHighlight(
    box,
    active,
    start === undefined ? null : `${start}:${end}`,
    `[data-line="${start}"]`,
  );
  return (
    <pre
      ref={box}
      className="flotilla-review-text"
      aria-label="File contents"
      data-highlight-line={start}
      data-highlight-end={end}
      data-wrap={wrap ? '' : undefined}
      style={gutterStyle}
      tabIndex={0}
    >
      <code className="flotilla-review-source" data-review-source={0}>
        {sourceLines.map((lineText, index) => {
          const lineNumber = index + 1;
          const highlighted =
            start !== undefined && end !== undefined && lineNumber >= start && lineNumber <= end;
          return (
            <span
              key={lineNumber}
              className="flotilla-review-line"
              data-line={lineNumber}
              data-line-highlighted={highlighted ? '' : undefined}
            >
              <span className="flotilla-review-line-num" aria-hidden="true">
                {lineNumber}
              </span>
              <span className="flotilla-review-line-text">{lineText}</span>
            </span>
          );
        })}
      </code>
    </pre>
  );
});

/** Store complete lines for placement and the exact selected fragment for sending. */
export function textAnchor(source: string, hash: string, start: number, quote: string) {
  const first = start ? source.lastIndexOf('\n', start - 1) + 1 : 0;
  const end = source.indexOf('\n', start + quote.length - 1);
  const lines = source.slice(first, end < 0 ? undefined : end);
  const index = source.slice(0, first).split('\n').length - 1;
  const last = index + lines.split('\n').length;
  const heading = last === index + 1 ? `Line ${last}` : `Lines ${index + 1}–${last}`;
  return reviewAnchor({ index, source: lines, heading }, hash, quote);
}
