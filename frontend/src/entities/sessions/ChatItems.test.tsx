// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server';
import { useContext } from 'react';
import { fireEvent, render, renderHook, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ChatActionsContext, ChatBlockView, CitationBody, toBlocks } from './ChatItems';
import { type ChatItem, type ToolItem } from './chat';
import { ChatImagesProvider } from './ChatImages';
import { hitOf } from './ChatTab';
import { MentionMenu } from './MentionMenu';
import { buildMentionCandidates } from './mentions';
import { ThinkingBlock } from './ThinkingBlock';
import { setThinkingMode } from './thinking';

const ts = '2026-12-15T10:34:00Z';
const quote = '> [12:34 · assistant #42]\n> Cache invalidates on write.';
const tool: ToolItem = {
  kind: 'tool',
  ts,
  tool: 'Bash',
  id: 't1',
  input: 'ls',
  result: 'file1.ts\nfile2.ts',
  result_ts: ts,
  error: false,
};
const sessions = new Set(['manager']);
beforeEach(() => {
  setThinkingMode('full');
});
afterEach(() => {
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
});

it('quotes complete messages and tool output while keeping thinking selection-only', async () => {
  expect(renderHook(() => useContext(ChatActionsContext)).result.current).toBeNull();
  const markdown = '**Deploy** after `suite` passes.';
  const items: ChatItem[] = [
    { kind: 'assistant', ts, text: 'Cache invalidates on write.' },
    { kind: 'user', ts, text: '[image: /tmp/a.png]\nCheck this please' },
    { kind: 'user', ts, text: '[image: /tmp/only.png]' },
    { kind: 'thinking', ts, text: 'Let me trace the cache.' },
    { kind: 'message', ts, from: 'manager', msg_kind: 'ask', text: markdown },
    { kind: 'message', ts, from: 'manager', msg_kind: 'ack', text: 'ok' },
    tool,
    { ...tool, id: 't2', tool: 'Read', result: null, result_ts: null },
    { kind: 'assistant', ts, text: '   ' },
  ];
  const blocks = toBlocks(items, 10);
  const target = hitOf(blocks, 16);
  const onQuote = vi.fn();
  const { container } = render(
    <ChatImagesProvider name="implementer" conversation={null} items={items} from={10}>
      <ChatActionsContext value={{ onQuote }}>
        {blocks.map((block, i) => (
          <ChatBlockView
            key={block.key}
            block={block}
            sessions={sessions}
            hit={i === target?.position ? target.inner : null}
          />
        ))}
      </ChatActionsContext>
    </ChatImagesProvider>,
  );
  expect((await screen.findByText('Deploy')).tagName).toBe('STRONG');
  expect(screen.getByText('suite').tagName).toBe('CODE');
  for (const [index, source] of [
    [10, 'assistant'],
    [11, 'you'],
    [13, 'thinking'],
    [14, 'manager'],
    [16, 'Bash'],
  ]) {
    expect(
      container
        .querySelector(`[data-chat-index="${index}"][data-chat-source="${source}"]`)
        ?.getAttribute('data-chat-ts'),
    ).toBe(ts);
  }
  const buttons = container.querySelectorAll('.flotilla-item-quote');
  expect(buttons).toHaveLength(4);
  buttons.forEach((button) => fireEvent.click(button));
  expect(onQuote.mock.calls).toEqual([
    [{ index: 10, ts, source: 'assistant', text: 'Cache invalidates on write.' }],
    [{ index: 11, ts, source: 'you', text: 'Check this please' }],
    [{ index: 14, ts, source: 'manager', text: markdown }],
    [{ index: 16, ts, source: 'Bash', text: tool.result }],
  ]);
});

it.each(['short', 'full'] as const)(
  'omits quote metadata on streaming thoughts in %s mode',
  (mode) => {
    setThinkingMode(mode);
    const item = { kind: 'thinking', ts, text: 'Mid-stream thought' } as const;
    const { container, rerender } = render(<ThinkingBlock item={item} hit={false} />);
    expect(container.textContent).toContain(item.text);
    expect(
      container.querySelector('[data-chat-source],[data-chat-index],.flotilla-item-quote'),
    ).toBeNull();
    for (const index of [0, 7]) {
      rerender(<ThinkingBlock item={item} hit={false} index={index} />);
      expect(
        container
          .querySelector(`[data-chat-index="${index}"][data-chat-source="thinking"]`)
          ?.getAttribute('data-chat-ts'),
      ).toBe(ts);
      expect(container.querySelector('.flotilla-item-quote')).toBeNull();
    }
  },
);

it('keeps citations in a read-only chat and suppresses navigation while selecting text', () => {
  const onCiteJump = vi.fn();
  const items: ChatItem[] = [{ kind: 'user', ts, text: quote + '\n\nFollow up' }];
  const block = toBlocks(items, 50)[0];
  const view = (enabled: boolean) => (
    <ChatActionsContext value={{ onCiteJump, canJumpCitation: () => enabled }}>
      <ChatImagesProvider name="implementer" conversation={null} items={items} from={50}>
        <ChatBlockView block={block} sessions={sessions} />
      </ChatImagesProvider>
    </ChatActionsContext>
  );
  const { container, rerender } = render(view(true));
  expect(screen.queryByRole('button', { name: 'Quote' })).toBeNull();
  const card = screen.getByRole('button', { name: /jump to quoted message/i });
  expect(card.textContent).toContain('12:34');
  expect(card.textContent).toContain('assistant');
  expect(card.textContent).toContain('Cache invalidates on write.');
  fireEvent.click(card);
  expect(onCiteJump).toHaveBeenCalledWith(expect.objectContaining({ index: 42 }), 50);
  window.getSelection()!.selectAllChildren(card);
  fireEvent.click(card);
  window.getSelection()!.removeAllRanges();
  rerender(view(false));
  const disabled = container.querySelector('.flotilla-citation')!;
  expect(screen.queryByRole('button')).toBeNull();
  expect(disabled.hasAttribute('tabindex')).toBe(false);
  fireEvent.click(disabled);
  expect(onCiteJump).toHaveBeenCalledTimes(1);
  rerender(<CitationBody text="> ordinary quote" />);
  expect(container.querySelector('.flotilla-citation')).toBeNull();
  expect(container.textContent).toContain('> ordinary quote');
});

it('expands a long citation without triggering the jump or bubbling', () => {
  const jump = vi.fn(),
    bubble = vi.fn();
  vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockReturnValue(200);
  render(
    <div onClick={bubble}>
      <ChatActionsContext value={{ onCiteJump: jump, canJumpCitation: () => true }}>
        <CitationBody text={quote + '\n> long line'.repeat(10)} />
      </ChatActionsContext>
    </div>,
  );
  const toggle = screen.getByRole('button', { name: /^show more$/i });
  expect(toggle.parentElement?.closest('button')).toBeNull();
  fireEvent.click(toggle);
  expect(screen.getByRole('button', { name: /^show less$/i })).toBeTruthy();
  expect(jump).not.toHaveBeenCalled();
  expect(bubble).not.toHaveBeenCalled();
});

it('mounts the targeted tool before effects even across a skipped compaction', () => {
  const blocks = toBlocks(
    [
      tool,
      {
        kind: 'compaction',
        ts,
        trigger: null,
        auto: false,
        pre_tokens: null,
        post_tokens: null,
        duration_ms: null,
        summary: null,
      },
      { ...tool, id: 't2', result: 'ok' },
    ],
    10,
    false,
  );
  expect(hitOf(blocks, 11)).toBeNull();
  expect(hitOf(blocks, 99)).toBeNull();
  const { position, inner } = hitOf(blocks, 12)!;
  const view = (hit: number | null) => (
    <ChatBlockView block={blocks[position]} hit={hit} sessions={sessions} />
  );
  const html = renderToStaticMarkup(view(inner));
  expect(html).toContain('data-chat-index="12"');
  expect(html).toContain('ok');
  render(view(999));
});

it('shows family, status and distinct mention tokens and preserves focus on mousedown', () => {
  const active = { running: true, status: 'idle', summary: '' };
  const candidates = buildMentionCandidates(
    'worker',
    [
      { ...active, name: 'worker', parent: 'implementer' },
      { ...active, name: 'implementer' },
      { ...active, name: 'implementer-rev', title: 'Reviewer', parent: 'worker' },
      { ...active, name: 'manager' },
      { ...active, name: 'scraper', running: false },
    ],
    [
      {
        id: 'd1',
        type: 'antigravity · gemini',
        description: 'Check CSS contrast',
        state: 'running',
      },
    ],
  );
  const order = ['d1', 'implementer', 'implementer-rev', 'manager', 'scraper'];
  const options = order.map((token) => candidates.find((c) => c.token === token)!);
  const onSelect = vi.fn();
  render(
    <MentionMenu
      candidates={options}
      activeIndex={2}
      currentParent="implementer"
      onHover={vi.fn()}
      onSelect={onSelect}
    />,
  );
  expect(
    screen
      .getByRole('listbox', { name: 'Mention a session or subagent' })
      .classList.contains('flotilla-mention-menu'),
  ).toBe(true);
  const rows = screen.getAllByRole('option');
  expect(rows.map((row) => row.ariaSelected)).toEqual(['false', 'false', 'true', 'false', 'false']);
  for (const [i, parts] of [
    ['subagent', 'Check CSS contrast', '@d1', 'antigravity · gemini · d1'],
    ['parent', 'implementer'],
    ['agent', 'Reviewer', '@implementer-rev'],
    ['manager', 'idle'],
    ['scraper', 'stopped'],
  ].entries()) {
    for (const part of parts)
      expect(rows[i].textContent?.toLowerCase()).toContain(part.toLowerCase());
  }
  expect(rows[3].textContent).not.toContain('@manager');
  expect(fireEvent.mouseDown(rows[0])).toBe(false);
  fireEvent.click(rows[0]);
  expect(onSelect.mock.calls).toEqual([[options[0]]]);
});
