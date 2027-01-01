// @vitest-environment jsdom
import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, it, expect, vi } from 'vitest';
import { toolSummary, type ToolItem, type ToolDiffLine } from './chat';
import { ChatImagesProvider } from './ChatImages';
import { LiveBubble } from './LiveBubble';
import { activityText } from './activity';
import { ChatActionsContext, ChatBlockView, toBlocks } from './ChatItems';

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderTool(fields: Partial<ToolItem>, onQuote = vi.fn(), hit: number | null = 0) {
  const tool: ToolItem = {
    kind: 'tool',
    id: 't1',
    ts: '2026-12-16T10:00:00Z',
    result_ts: '2026-12-16T10:00:01Z',
    tool: 'Bash',
    input: 'true',
    result: null,
    error: false,
    ...fields,
  };
  return render(
    <ChatImagesProvider name="w1" conversation={null} from={0} items={[tool]}>
      <ChatActionsContext value={{ onQuote }}>
        <ChatBlockView block={toBlocks([tool], 0)[0]} sessions={new Set()} hit={hit} />
      </ChatActionsContext>
    </ChatImagesProvider>,
  ).container;
}
it.each([
  {
    cells: 6,
    lines: [
      { kind: 'context', text: 'a', old_line: 10, new_line: 10 },
      { kind: 'remove', text: 'b', old_line: 11, new_line: null },
      { kind: 'add', text: 'c', old_line: null, new_line: 11 },
    ],
  },
  { cells: 1, lines: [{ kind: 'add', text: 'hello', old_line: null, new_line: 1 }] },
  {
    cells: 0,
    lines: [
      { kind: 'remove', text: 'old', old_line: null, new_line: null },
      { kind: 'add', text: 'new', old_line: null, new_line: null },
    ],
  },
] satisfies { cells: number; lines: ToolDiffLine[] }[])(
  'D8 shows $cells gutter cells for available line numbers',
  ({ cells, lines }) => {
    const container = renderTool({
      tool: cells === 1 ? 'Write' : 'Edit',
      input: '{"file_path":"a.py","note":"edited source"}',
      result: 'Updated',
      diff: {
        path: 'a.py',
        hunks: [{ lines }],
        added: 1,
        removed: cells === 1 ? 0 : 1,
        truncated: cells === 6,
      },
    });
    expect(container.querySelectorAll('.flotilla-diff-ln')).toHaveLength(cells);
    if (cells === 6) {
      const stat = container.querySelector('.flotilla-diff-stat')!;
      expect(
        screen.getByText('Edit').compareDocumentPosition(stat) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(stat.textContent).toContain('+1');
      expect(stat.textContent).toContain('-1');
      expect(container.querySelector('.flotilla-diff')).not.toBeNull();
      expect(container.textContent).toContain('Truncated');
      fireEvent.click(screen.getByText('Raw'));
      expect(container.querySelector('.flotilla-diff')).toBeNull();
      expect(container.textContent).toContain('a.py');
      expect(container.textContent).toContain('edited source');
      fireEvent.click(screen.getByText('Diff'));
      expect(container.querySelectorAll('.flotilla-diff-ln')).toHaveLength(6);
    }
  },
);
it.each([null, '   \n\t  '])('D9 hides empty tool results (%j)', (result) => {
  const container = renderTool({ result, ...(result === null ? { result_ts: null } : {}) });
  expect(screen.getByText(result === null ? 'running' : 'ok')).toBeTruthy();
  expect(container.textContent).not.toMatch(/Result|no result yet/);
  expect(container.querySelectorAll('.flotilla-chat-code').length).toBeLessThanOrEqual(1);
});
it('D9 preserves errors without a result box', () => {
  const container = renderTool({ error: true, result: '', input: 'false' });
  expect(screen.getByText('error')).toBeTruthy();
  expect(container.textContent).toContain('The tool returned an error.');
  expect(container.textContent).not.toContain('Result');
});
it('D9 preserves screenshots without a result box', () => {
  vi.stubGlobal('IntersectionObserver', ResizeObserver);
  const container = renderTool({
    tool: 'Screenshot',
    result: '',
    images: [{ k: 1, media_type: 'image/png', bytes: 1024 }],
  });
  expect(container.querySelector('.flotilla-chat-image')).not.toBeNull();
  expect(container.innerHTML).toContain('image/png');
  expect(container.textContent).not.toContain('Result');
});
it('D9 labels nonempty results', () => {
  expect(renderTool({ result: 'hello world' }).textContent).toMatch(/Result.*hello world/);
});

const shell = {
  command: 'printf hello',
  input: '{"command":"printf hello","timeout":10}',
  result: 'hello',
};

it('D1 D2 keeps the result visible below the command when inspecting raw arguments', () => {
  const panel = renderTool(shell);
  expect(screen.getByRole('button', { name: /printf hello/ }).textContent).toContain('ok');
  expect(panel.textContent).toMatch(/Command.*printf hello.*Result.*hello/s);
  expect(panel.textContent).not.toContain('timeout');
  fireEvent.click(screen.getByText('Raw'));
  expect(panel.textContent).toMatch(/"command":\s*"printf hello".*"timeout":\s*10.*Result.*hello/s);
  fireEvent.click(screen.getByText('Command'));
  expect(panel.textContent).not.toContain('timeout');
  expect(panel.textContent).toMatch(/Command.*printf hello.*Result.*hello/s);
});

const numbered = (prefix: string, count: number) =>
  Array.from({ length: count }, (_, i) => `  ${prefix} ${i + 1}`).join('\n');

it.each([0, 1])(
  'D3 previews and expands command and result independently (%i extra lines)',
  (extra) => {
    const command = numbered('echo', 16 + extra);
    const result = numbered('line', 40 + extra);
    const panel = renderTool({ command, input: JSON.stringify({ command }), result });
    expect(panel.textContent).toContain(numbered('echo', 16));
    expect(panel.textContent).toContain(numbered('line', 40));
    expect(screen.queryAllByText(/^Show all \d+ lines$/)).toHaveLength(extra * 2);
    if (extra) {
      expect(panel.textContent).not.toContain(command);
      expect(panel.textContent).not.toContain(result);
      fireEvent.click(screen.getByText('Show all 17 lines'));
      expect(panel.textContent).toContain(command);
      expect(panel.textContent).not.toContain(result);
      fireEvent.click(screen.getByText('Show all 41 lines'));
      expect(panel.textContent).toContain(result);
    }
  },
);

it('D3 copies and quotes complete original text while previews are collapsed', () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  const command = numbered('echo', 17);
  const result = numbered('line', 41);
  const onQuote = vi.fn();
  renderTool({ command, input: JSON.stringify({ command }), result }, onQuote);
  fireEvent.click(screen.getByRole('button', { name: 'Copy command' }));
  fireEvent.click(screen.getByRole('button', { name: 'Copy result' }));
  expect(writeText.mock.calls).toEqual([[command], [result]]);
  fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
  expect(onQuote).toHaveBeenCalledWith(expect.objectContaining({ text: result }));
});

it('D4 shows the failure status and supplied output', () => {
  renderTool({ error: true, result: 'permission denied' });
  expect(screen.getByText('error')).toBeTruthy();
  expect(screen.getByText('permission denied')).toBeTruthy();
  expect(screen.getByText('The tool returned an error.')).toBeTruthy();
});

it.each(['{"file_path":"a.py"}', '{"file_path":"a'])(
  'D5 preserves Read input %s above its result',
  (input) => {
    const panel = renderTool({ tool: 'Read', input, result: 'x = 1' });
    const body = panel.textContent!.split('Input').at(-1)!;
    expect(panel.textContent).toContain('Input');
    expect(body.split('Result')[0]).toContain(input.endsWith('}') ? 'a.py' : input);
    expect(body).toMatch(/Result.*x = 1/s);
  },
);

it('D5 keeps both MCP labels', () => {
  renderTool({ tool: 'call_mcp_tool', mcp: { server: 'files', tool: 'read' }, result: 'ok' });
  expect(screen.getByText('files')).toBeTruthy();
  expect(screen.getByText('read')).toBeTruthy();
});

function streamTool(tool: ToolItem, input: string, text: string) {
  class FakeStream extends EventTarget {
    static instance: FakeStream;
    onmessage?: (event: MessageEvent) => void;
    constructor() {
      super();
      FakeStream.instance = this;
    }
    close() {}
  }
  vi.stubGlobal('EventSource', FakeStream);
  const view = (item: ToolItem) => (
    <LiveBubble name="w1" conversation={null} enabled items={[item]} sessions={new Set()} />
  );
  const { container, rerender } = render(view(tool));
  act(() => {
    const event = new MessageEvent('message', {
      data: JSON.stringify({
        type: 'tool_output',
        id: tool.id,
        tool: tool.tool,
        input,
        text,
        truncated: true,
      }),
    });
    FakeStream.instance.dispatchEvent(event);
    FakeStream.instance.onmessage?.(event);
  });
  return { container, rerender, view };
}

it('D9 keeps streaming JSON literal without adding empty arguments', async () => {
  const text = '[{"name":"worker"}]';
  const { container } = streamTool(
    {
      kind: 'tool',
      id: 'a',
      ts: '2026-12-16T10:00:00Z',
      result_ts: null,
      ...peers,
      result: null,
      error: false,
    },
    peers.input,
    text,
  );
  await screen.findByText(/earlier output truncated/);
  expect(container.textContent).toContain(text);
  expect(container.textContent).toMatch(/flotilla.*peers/);
  expect(container.textContent).not.toMatch(/\{\s*\}|peers\s*[:·|]\s*…/);
});

it('D8 removes truncated live output when its completed transcript item arrives', async () => {
  const tool: ToolItem = {
    kind: 'tool',
    id: 'a',
    ts: '2026-12-16T10:00:00Z',
    result_ts: null,
    tool: 'Bash',
    ...shell,
    result: null,
    error: false,
  };
  const { container, rerender, view } = streamTool(tool, shell.command, 'hello');
  await screen.findByText(/earlier output truncated/);
  expect(container.textContent).toMatch(/printf hello.*… earlier output truncated.*hello/s);
  rerender(view({ ...tool, result: 'hello', result_ts: tool.ts }));
  expect(container.textContent).not.toContain('hello');
  expect(container.textContent).not.toContain('earlier output truncated');
});

it('D7 folds consecutive calls and targets only the second result and its actions', () => {
  const ts = '2026-12-16T10:00:00Z';
  const items: ToolItem[] = ['first', 'second'].map((id) => ({
    kind: 'tool',
    id,
    ts,
    result_ts: ts,
    tool: 'Bash',
    input: `echo ${id}`,
    result: `${id} output`,
    error: false,
  }));
  const block = toBlocks(items, 0)[0];
  const onQuote = vi.fn();
  const view = (hit: number | null) => (
    <ChatImagesProvider name="w1" conversation={null} from={0} items={items}>
      <ChatActionsContext value={{ onQuote }}>
        <ChatBlockView block={block} sessions={new Set()} hit={hit} />
      </ChatActionsContext>
    </ChatImagesProvider>
  );
  const { rerender } = render(view(null));
  expect(
    screen.getByRole('button', { name: /2 tool calls · Bash ×2/, expanded: false }),
  ).toBeTruthy();
  rerender(view(1));
  expect(screen.getByText('second output')).toBeTruthy();
  expect(screen.queryByText('first output')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
  expect(onQuote).toHaveBeenCalledWith(
    expect.objectContaining({ index: 1, text: 'second output' }),
  );
});

const peers = { tool: 'mcp__flotilla__peers', input: '{}' };
const worker = {
  name: 'worker',
  agent: 'codex',
  state: 'running',
  status: 'busy',
  summary: 'Fix chat',
  open_from_me: 0,
  open_to_me: 2,
  flotilla_code: {
    state: 'current',
    runner_commit: 'abcdef123456',
    serve_commit: 'abcdef123456',
  },
};
const peerResult =
  '  ' +
  JSON.stringify([
    worker,
    { name: 'manager', status: 'idle', summary: '', open_from_me: 1, open_to_me: 0 },
  ]) +
  ' ';

it.each(['{}', '{ \n }'])('D1 omits empty arguments %j before and after opening peers', (input) => {
  const panel = renderTool({ ...peers, input, result: peerResult }, vi.fn(), null);
  fireEvent.click(
    screen.getByRole('button', { name: /1 tool call.*flotilla.*peers/i, expanded: false }),
  );
  const call = screen.getByRole('button', { name: /flotilla.*peers/i, expanded: false });
  expect(call.textContent).not.toMatch(/\{\s*\}/);
  fireEvent.click(call);
  expect(panel.textContent).toContain('Result');
  expect(panel.textContent).not.toMatch(/Input|\{\s*\}/);
});

it('D1 retains nonempty input with a zero value', () => {
  const panel = renderTool({ ...peers, input: '{"limit":0}', result: peerResult });
  expect(panel.textContent).toMatch(/Input.*limit.*0.*Result/s);
});

it.each([
  peers,
  { tool: 'mcp_flotilla_peers', input: '{}' },
  { tool: 'call_mcp_tool', input: '{}', mcp: { server: 'flotilla', tool: 'peers' } },
  { tool: 'call_mcp_tool', input: '{"ServerName":"flotilla","ToolName":"peers","Arguments":{}}' },
])('D2 D3 shows peer details and directional counts for $tool $input', (call) => {
  const panel = renderTool({ ...call, result: peerResult });
  expect(panel.textContent).not.toMatch(/Input|\{\s*\}|flotilla_code|abcdef123456/);
  const [beforeManager, manager] = panel.textContent!.split('manager');
  const worker = beforeManager.split('worker')[1];
  for (const value of ['codex', 'running', 'busy', 'Fix chat']) expect(worker).toContain(value);
  expect(worker).toMatch(/0\s*from me|from me\s*:?\s*0/i);
  expect(worker).toMatch(/2\s*to me|to me\s*:?\s*2/i);
  expect(manager).toContain('idle');
  expect(manager).toMatch(/1\s*from me|from me\s*:?\s*1/i);
  expect(manager).toMatch(/0\s*to me|to me\s*:?\s*0/i);
});

it('D3 keeps metadata in the generic JSON preview on another server', () => {
  const panel = renderTool({ tool: 'mcp__other__peers', input: '{}', result: peerResult });
  expect(panel.textContent).toContain('flotilla_code');
  expect(panel.textContent).toContain('abcdef123456');
  expect(panel.textContent).not.toContain(peerResult.trim());
});

function renderWithActions(result: string, tool = peers.tool) {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  const onQuote = vi.fn();
  const panel = renderTool({ ...peers, tool, result }, onQuote);
  function checkActions() {
    fireEvent.click(screen.getByRole('button', { name: 'Copy result' }));
    fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
    expect(writeText.mock.calls).toEqual([[result]]);
    expect(onQuote.mock.calls).toEqual([[expect.objectContaining({ text: result })]]);
    writeText.mockClear();
    onQuote.mockClear();
  }
  return { panel, checkActions };
}

it('D4 shows the original line in Raw and copies and quotes it in both views', () => {
  const { panel, checkActions } = renderWithActions(peerResult);
  checkActions();
  fireEvent.click(screen.getByText(/^Raw( result)?$/i));
  expect(panel.textContent).toContain(peerResult);
  checkActions();
  fireEvent.click(
    screen.queryByText(/^(Peers|Formatted|Pretty|Summary)$/) ??
      screen.getByText(/^Raw( result)?$/i),
  );
  expect(panel.textContent).toMatch(/worker.*manager/s);
  expect(panel.textContent).not.toContain('abcdef123456');
});

it.each([
  ['lookup', '{"items":[{"ok":true,"count":0}],"next":null}'],
  ['lookup', '[{"ok":false},{"ok":true}]'],
  [peers.tool, '[{"name":"worker"},42]'],
])('D5 separates JSON values for %s and preserves %s in Raw', (tool, result) => {
  const panel = renderTool({ tool, input: '{}', result });
  expect(panel.textContent).not.toContain(result);
  const preview = panel.textContent!.split('Result').at(-1)!;
  for (const token of result.match(/\w+/g)!) expect(preview).toContain(token);
  const rows = panel.querySelectorAll('li, tr, [role="row"], [role="listitem"]');
  expect(preview.includes('\n') || rows.length >= 2).toBe(true);
  fireEvent.click(screen.getByText(/^Raw( result)?$/i));
  expect(panel.textContent).toContain(result);
});

it('D5 shows an empty array explicitly', () => {
  expect(renderTool({ ...peers, result: '[]' }).textContent).toMatch(
    /Result.*(\[\s*\]|no peers|0 peers)/is,
  );
});

it.each([
  { tool: peers.tool, record: worker },
  { tool: peers.tool, record: {} },
  { tool: 'lookup', record: {} },
])(
  'D4 D6 folds a large single-line $tool array and keeps all records available %#',
  ({ tool, record }) => {
    const result = JSON.stringify(
      Array.from({ length: 1000 }, (_, i) => ({ ...record, name: 'worker-' + i })),
    );
    const { panel, checkActions } = renderWithActions(result, tool);
    expect(panel.textContent).toContain('worker-0');
    expect(panel.textContent).not.toContain('worker-999');
    if (record === worker) expect(panel.textContent).not.toMatch(/flotilla_code|abcdef123456/);
    checkActions();
    fireEvent.click(screen.getByText(/^(show (all|more)|expand)/i));
    expect(panel.textContent).toContain('worker-999');
  },
);

it.each(['done', '[{"name":', '['.repeat(10000) + '0' + ']'.repeat(10000)])(
  'D6 D7 preserves literal and deeply nested output %#',
  (result) => {
    const panel = renderTool({ tool: 'lookup', input: '{}', result });
    const expand = screen.queryByText(/^(show (all|more)|expand)/i);
    if (expand) fireEvent.click(expand);
    expect(panel.textContent).toContain(result);
  },
);

it('D9 keeps the path for Read image lookups', () => {
  expect(toolSummary({ tool: 'Read', input: '{"file_path":"/tmp/test.png"}' })).toBe(
    '/tmp/test.png',
  );
});

it('D9 omits the empty argument separator in activity', () => {
  expect(activityText({ kind: 'tool', phase: 'tool', ...peers, since: null }, 0)).toBe(
    'running flotilla:peers',
  );
});

it('D9 omits empty arguments in a running group', () => {
  const panel = renderTool({ ...peers, result_ts: null }, vi.fn(), null);
  expect(panel.textContent).toMatch(/flotilla.*peers/);
  expect(panel.textContent).not.toMatch(/\{\s*\}|peers\s*[·:|]/);
});
