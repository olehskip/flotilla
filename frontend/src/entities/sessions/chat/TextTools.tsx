import { Button } from 'antd';
import { useLayoutEffect, useRef, useState } from 'react';
import type { QuoteInput } from '../quotes';

/** Measure overflow again after text or layout changes. */
export function useClippedText(text: string, measure: boolean) {
  const [clipped, setClipped] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const element = box.current;
    if (!element || !measure) return;
    const check = () => setClipped(element.scrollHeight > element.clientHeight + 1);
    check();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(check);
    observer.observe(element);
    return () => observer.disconnect();
  }, [measure, text]);
  return { box, clipped };
}

export function quoteProps(
  text: string,
  ts: string,
  index: number | undefined,
  source?: string,
  onQuote?: (input: QuoteInput) => void,
) {
  const enabled = source !== undefined && !!text.trim();
  const attrs = {
    className: enabled ? 'flotilla-quotable' : undefined,
    'data-chat-index': index,
    'data-chat-ts': ts,
    'data-chat-source': enabled ? source : undefined,
  };
  const button = enabled && onQuote && (
    <Button
      size="small"
      type="text"
      className="flotilla-item-quote"
      aria-label="Quote"
      onClick={(event) => {
        event.stopPropagation();
        onQuote({ text, ts, index, source });
      }}
    >
      Quote
    </Button>
  );
  return { attrs, button };
}
