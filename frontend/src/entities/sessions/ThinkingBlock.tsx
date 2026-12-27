import { Button, Flex, Segmented, Typography } from 'antd';
import { formatTimestamp } from '#board-ui';
import { quoteProps, useClippedText } from './chat/TextTools';
import { useState } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { PlainChatText } from '../../ui/PlainChatText';
import type { ChatItem } from './chat';
import { ChatTime } from './ChatTime';
import type { QuoteInput } from './quotes';
import { THINKING_MODES, setThinkingMode, useThinkingMode, type ThinkingMode } from './thinking';

type ThinkingItem = Extract<ChatItem, { kind: 'thinking' }>;

const MODE_LABELS: Record<ThinkingMode, string> = { off: 'Off', short: 'Short', full: 'Full' };

/** The chat toolbar's Thinking switch (spec V4); Alt+T cycles it on any page. */
export function ThinkingControl() {
  const mode = useThinkingMode();
  return (
    <Flex gap={8} align="center">
      <span className="pk-text-secondary">Thinking</span>
      <HoverTooltip title="Alt+T cycles">
        <Segmented<ThinkingMode>
          aria-label="Thinking"
          size="small"
          options={THINKING_MODES.map((value) => ({
            value,
            label: MODE_LABELS[value],
          }))}
          value={mode}
          onChange={setThinkingMode}
        />
      </HoverTooltip>
    </Flex>
  );
}

/**
 * A thinking block, muted and italic, as the viewer's mode says (spec V4): hidden, cut to 3 lines
 * with "more" that opens this block, or whole. A search match or jump target shows whole.
 */
export function ThinkingBlock({
  item,
  hit,
  index,
  onQuote,
}: {
  item: ThinkingItem;
  hit: boolean;
  index?: number;
  onQuote?: (input: QuoteInput) => void;
}) {
  const mode = useThinkingMode();
  const [open, setOpen] = useState(false);
  const cut = mode === 'short' && !open && !hit;
  const { box, clipped } = useClippedText(item.text, cut);
  const { attrs, button } = quoteProps(
    item.text,
    item.ts,
    index,
    index === undefined ? undefined : 'thinking',
    onQuote,
  );
  if (mode === 'off' && !hit) return null;
  return (
    <Flex
      justify="space-between"
      align="flex-start"
      gap={8}
      {...attrs}
      className={attrs.className ? 'flotilla-thinking flotilla-quotable' : 'flotilla-thinking'}
    >
      <Flex vertical align="flex-start" gap={2} style={{ flex: '1 1 0%', minWidth: 0 }}>
        <div
          ref={box}
          className={`flotilla-message-text pk-break${cut ? ' flotilla-summary-clamp' : ''}`}
          style={{ width: '100%' }}
          title={`Thinking, ${formatTimestamp(item.ts)}`}
        >
          <Typography.Text type="secondary">
            <PlainChatText text={item.text} />
          </Typography.Text>
        </div>
        {mode === 'short' && !hit && (open || clipped) && (
          <Button size="small" type="link" onClick={() => setOpen(!open)}>
            {open ? 'less' : 'more'}
          </Button>
        )}
      </Flex>
      <Flex gap={6} align="center" className="flotilla-chat-meta">
        {button}
        <ChatTime ts={item.ts} />
      </Flex>
    </Flex>
  );
}
