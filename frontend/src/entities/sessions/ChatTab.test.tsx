// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { getSharedValue, setSharedValue } from '../../app/uiState';
import { LiveBubble } from './LiveBubble';
import { WorkingLine } from './WorkingLine';
import { ChatTab, CITATION_HIT_MS } from './ChatTab';
import type { ChatItem, ToolItem } from './chat';
import type { SessionChat } from './useSessionChat';
import * as board from './board';
import * as model from './model';
import * as notify from '../notify/NotifyProvider';

const ts = '2026-12-15T10:34:00Z';
const session = {
  name: 'implementer',
  id: 'w1',
  running: true,
  status: 'idle',
  summary: 'Builds',
  draft: '',
  capabilities: { subagents: true, thinking: true, compaction: true, questions: true },
  flags: [],
  background_tasks: [],
  attention: [],
  runs: [],
} as unknown as model.SessionRow;
const sessions = { implementer: session, manager: { ...session, name: 'manager', id: 'm1' } };
const names = new Set(Object.keys(sessions));
const assistant = (text: string): ChatItem => ({ kind: 'assistant', ts, text });
const scroll = vi.fn();
const updateDraftLocal = vi.fn();

beforeEach(() => {
  Element.prototype.scrollIntoView = scroll;
  const poll = {
    board: { data: { sessions, flags: [], driver_capabilities: {} } },
    updateDraftLocal,
  } as unknown as ReturnType<typeof board.useBoard>;
  vi.spyOn(board, 'useBoard').mockReturnValue(poll);
  vi.spyOn(board, 'useOptionalBoard').mockReturnValue(poll);
  vi.spyOn(notify, 'useNotify').mockReturnValue({
    alerts: [],
    refreshAlerts: vi.fn().mockResolvedValue(undefined),
    recordAlertSeen: vi.fn(),
  } as unknown as ReturnType<typeof notify.useNotify>);
  vi.spyOn(model, 'markSessionSeen').mockResolvedValue({
    changed: false,
    resolved: 0,
    chat_seen_ts: null,
  });
  vi.spyOn(model, 'fetchSubagents').mockResolvedValue([]);
  vi.spyOn(model, 'saveSessionDraft').mockImplementation(async (_name, draft) => ({ draft }));
});

afterEach(() => {
  act(() => {
    if (getSharedValue('chat_visibility')) setSharedValue('chat_visibility', {});
    if (getSharedValue('thinking')) setSharedValue('thinking', 'short');
  });
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  scroll.mockClear();
  updateDraftLocal.mockClear();
});

function openChat(
  items: ChatItem[],
  from = 0,
  { pending, away, images = false }: { pending?: string; away?: ChatItem[]; images?: boolean } = {},
) {
  const goTo = vi.fn();
  const page = (items: ChatItem[], from: number) => ({
    items,
    from,
    session_id: 's1',
    cursor: String(from + items.length),
    since: ts,
  });
  const state = {
    polling: { refresh: vi.fn(), settled: vi.fn().mockResolvedValue(undefined) },
    queuePolling: { refresh: vi.fn(), settled: vi.fn().mockResolvedValue(undefined) },
    chat: { data: page(items, from) },
    queue: {
      data: pending
        ? [{ id: 'q1', text: pending, state: 'queued', ts, sent_ts: null, reason: null }]
        : [],
    },
    awayChat: { data: away ? page(away, 0) : null },
    goTo,
    latest: vi.fn(),
  };
  const view = (around: number, name = 'implementer') => (
    <ChatTab
      session={{ ...session, name, capabilities: { ...session.capabilities, images } }}
      state={{ ...state, away: away ? { around } : null } as unknown as SessionChat}
      sessions={names}
      refreshBoard={vi.fn()}
      active
      live={false}
    />
  );
  const { container, rerender } = render(view(0));
  return {
    container,
    goTo,
    change: (around: number, name?: string) => rerender(view(around, name)),
  };
}

function jump() {
  fireEvent.click(screen.getByRole('button', { name: /jump to quoted message/i }));
}

it('opens an older page for a queued message citation', () => {
  const { goTo } = openChat([assistant('More recent reply')], 50, {
    pending: '> [12:34 · assistant #42]\n> Cache invalidates on write.',
  });
  jump();
  expect(goTo.mock.calls).toEqual([[{ around: 42 }]]);
});

it('keeps the expanded tool mounted after the citation highlight expires', () => {
  vi.useFakeTimers();
  const { container } = openChat(
    [
      {
        kind: 'tool',
        ts,
        id: 't1',
        tool: 'Bash',
        input: 'echo ok',
        result: 'tool-output-10',
        result_ts: ts,
        error: false,
      },
      assistant('> [12:34 · Bash #10]\n> tool-output-10\n\nSee tool above.'),
    ],
    10,
  );
  const target = () => container.querySelector('[data-chat-index="10"]');
  expect(target()).toBeNull();
  jump();
  const mounted = target();
  expect(mounted?.textContent).toContain('tool-output-10');
  expect(container.querySelector('.flotilla-chat-hit')).toBeTruthy();
  expect(CITATION_HIT_MS).toBe(2500);
  act(() => vi.advanceTimersByTime(CITATION_HIT_MS));
  expect(container.querySelector('.flotilla-chat-hit')).toBeNull();
  expect(target()).toBe(mounted);
  expect(target()?.textContent).toContain('tool-output-10');
});

it('keeps the away anchor cleared after a local jump until page or session changes', () => {
  vi.useFakeTimers();
  const away = Array.from({ length: 20 }, (_, i) => assistant('Away item ' + i));
  away[19] = { kind: 'user', ts, text: '> [12:34 · assistant #15]\n> Away item 15\n\nCheck #15' };
  const { change, goTo, container } = openChat([assistant('Live item')], 20, { away });
  function expectHit(index: number) {
    const hits = container.querySelectorAll('.flotilla-chat-hit');
    expect(hits).toHaveLength(1);
    expect(hits[0].textContent).toContain('Away item ' + index);
    expect(scroll.mock.contexts).toContain(hits[0].querySelector(`[data-chat-index="${index}"]`));
    scroll.mockClear();
  }
  expectHit(0);
  jump();
  expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: 'center' }));
  expectHit(15);
  act(() => vi.advanceTimersByTime(CITATION_HIT_MS));
  expect(container.querySelector('.flotilla-chat-hit')).toBeNull();
  expect(scroll).not.toHaveBeenCalled();
  change(3);
  expectHit(3);
  jump();
  change(3, 'manager');
  expectHit(3);
  expect(goTo).not.toHaveBeenCalled();
});

it.each(['mouse', 'touch'])(
  'closes the mention menu and saves once on outside %s interaction',
  async (pointerType) => {
    openChat([assistant('ready')]);
    const input = screen.getByRole('textbox');
    act(() => input.focus());
    fireEvent.change(input, { target: { value: '@man' } });
    const option = await screen.findByRole('option');
    expect(model.saveSessionDraft).not.toHaveBeenCalled();
    fireEvent.pointerDown(option, { pointerType, pointerId: 1 });
    if (pointerType === 'mouse') {
      fireEvent.pointerUp(document.body, { pointerType, pointerId: 1 });
      act(() => input.blur());
    } else {
      act(() => input.blur());
      expect(screen.getByRole('listbox')).toBeTruthy();
      fireEvent.pointerUp(option, { pointerType, pointerId: 1 });
      fireEvent.pointerDown(document.body, { pointerType, pointerId: 2 });
      fireEvent.pointerUp(document.body, { pointerType, pointerId: 2 });
    }
    expect(screen.queryByRole('listbox')).toBeNull();
    await vi.waitFor(() => expect(model.saveSessionDraft).toHaveBeenCalledTimes(1));
    expect(
      vi.mocked(model.saveSessionDraft).mock.calls.map(([name, text]) => [name, text]),
    ).toEqual([['implementer', '@man']]);
  },
);

it.each(['accepted', 'refused'])(
  'D4, D5 saves fresh text immediately while a send is pending and keeps it when %s',
  async (outcome) => {
    vi.useFakeTimers();
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const send = vi.spyOn(model, 'sendText').mockImplementation(async () => {
      await pending;
      if (outcome === 'refused') throw new Error('Send refused');
      return { id: 'u1', state: 'queued' as const };
    });
    openChat([assistant('ready')]);
    const input = screen.getByRole('textbox') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: 'mine' } });
    await act(async () => {
      fireEvent.keyDown(input, { key: 'Enter' });
    });
    expect(send).toHaveBeenCalledTimes(1);
    expect(input.value).toBe('');
    await act(async () => {
      fireEvent.change(input, { target: { value: 'follow-up' } });
    });
    expect(vi.mocked(model.saveSessionDraft).mock.calls.map((call) => call[1])).toEqual([
      'follow-up',
    ]);
    await act(async () => finish());
    expect(input.value).toBe('follow-up');
    expect(updateDraftLocal.mock.calls.at(-1)?.[1]).toBe('follow-up');
  },
);

it('keeps only the first copy of each pasted image in the current draft', async () => {
  const create = vi.fn(() => 'blob:preview');
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = create;
      static revokeObjectURL = vi.fn();
    },
  );
  const { change, container } = openChat([assistant('ready')], 0, { images: true });
  const paste = (...files: File[]) =>
    fireEvent.paste(screen.getByRole('textbox'), { clipboardData: { files } });
  const image = (name: string, bytes = 'abc') => new File([bytes], name, { type: 'image/png' });
  const names = () =>
    [...container.querySelectorAll('.flotilla-attachment')].map((el) => el.getAttribute('title'));
  expect(paste()).toBe(true);
  expect(paste(image('first.png'), image('copy.png'))).toBe(false);
  paste(image('renamed.png'), image('first.png', 'xyz'));
  await waitFor(() => expect(names()).toEqual(['first.png', 'first.png']));
  expect(create).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getAllByRole('button', { name: 'Remove first.png' })[0]);
  paste(image('again.png'));
  await waitFor(() => expect(names()).toEqual(['first.png', 'again.png']));
  change(0, 'manager');
  expect(names()).toEqual([]);
  paste(image('manager.png'));
  await waitFor(() => expect(names()).toEqual(['manager.png']));
});

it('restores failed uploads before newer pastes and releases duplicate previews', async () => {
  const revoke = vi.fn();
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = (file: File) => `blob:${file.name}`;
      static revokeObjectURL = revoke;
    },
  );
  let fail!: (error: Error) => void;
  const pending = new Promise<never>((_, reject) => {
    fail = reject;
  });
  const upload = vi.spyOn(model, 'uploadImage').mockReturnValue(pending);
  const { container } = openChat([assistant('ready')], 0, { images: true });
  const input = screen.getByRole('textbox');
  const paste = (name: string, bytes: string) => {
    const file = new File([bytes], name, { type: 'image/png' });
    fireEvent.paste(input, { clipboardData: { files: [file] } });
  };
  const names = () =>
    [...container.querySelectorAll('.flotilla-attachment')].map((el) => el.getAttribute('title'));
  paste('first.png', 'abc');
  fireEvent.keyDown(input, { key: 'Enter' });
  await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
  paste('copy.png', 'abc');
  paste('second.png', 'xy');
  expect(names()).toEqual(['copy.png', 'second.png']);
  paste('third.png', 'xyz');
  await act(async () => fail(new Error('Upload refused')));
  await waitFor(() => expect(names()).toEqual(['first.png', 'second.png', 'third.png']));
  expect(revoke.mock.calls).toEqual([['blob:copy.png']]);
});

const call = (id: string, tool: string): ToolItem => ({
  kind: 'tool',
  ts,
  id,
  tool,
  input: id,
  result: id + ' result',
  result_ts: ts,
  error: false,
});
const thought: ChatItem = {
  kind: 'thinking',
  ts,
  text: 'first line\nsecond line\nthird line\nfourth line',
};
const transcript: ChatItem[] = [
  { kind: 'user', ts, text: 'Please delegate this' },
  thought,
  call('shell', 'Bash'),
  call('child', 'mcp__flotilla__delegate'),
  call('file', 'Read'),
  { kind: 'alert', ts, alert: 'delegate', text: 'Finished child' },
  assistant('Did delegate this'),
];
function expectOrdinaryCalls() {
  screen.getByRole('button', { name: /1 tool call · Bash/i });
  screen.getByRole('button', { name: /1 tool call · Read/i });
  expect(screen.queryByRole('button', { name: /3 tool calls|flotilla:delegate/i })).toBeNull();
}

function viewport(width: number) {
  vi.stubGlobal('innerWidth', width);
  const matchMedia = window.matchMedia.bind(window);
  vi.spyOn(window, 'matchMedia').mockImplementation((query) => {
    const media = matchMedia(query);
    const size = query.match(/(min|max)-width:\s*(\d+)px/);
    if (size)
      Object.defineProperty(media, 'matches', {
        configurable: true,
        value: size[1] === 'min' ? width >= Number(size[2]) : width <= Number(size[2]),
      });
    return media;
  });
}

it.each([
  [390, false, 'Checking'],
  [390, true, null],
  [1280, false, null],
] as const)('shows phone sync at width %i with history open %s', (width, history, expected) => {
  viewport(width);
  const { container } = openChat([assistant('Latest')], 0, {
    away: history ? [assistant('Older')] : undefined,
  });
  const status = container.querySelector('.flotilla-chat-sync');
  expect(status?.textContent ?? null).toBe(expected);
});

it.each([390, 1280])(
  'D1 D2 D9 keeps citation addresses when hiding a call at width %i',
  (width) => {
    viewport(width);
    const { container } = openChat(
      [...transcript, assistant('> [12:34 · Read #44]\n> file result\n\nSee above.')],
      40,
    );
    expect(container.textContent).toMatch(/third line/);
    expect(
      container.querySelector('.flotilla-thinking .flotilla-summary-clamp')?.textContent,
    ).toContain('fourth line');
    act(() => setSharedValue('thinking', 'full'));
    expect(container.querySelector('.flotilla-thinking .flotilla-summary-clamp')).toBeNull();
    expect(container.textContent).toContain('fourth line');
    expect(container.textContent).toContain('Finished child');
    screen.getByRole('button', { name: /3 tool calls.*Bash.*delegate.*Read/i });
    act(() => setSharedValue('chat_visibility', { delegates: false }));
    expectOrdinaryCalls();
    expect(container.textContent).not.toMatch(/Finished child|flotilla:delegate/);
    expect(container.textContent).toContain('Please delegate this');
    expect(container.querySelector('[data-chat-index="46"]')?.textContent).toContain(
      'Did delegate this',
    );
    jump();
    expect(container.querySelector('[data-chat-index="44"]')?.textContent).toContain('file result');
    expect(container.textContent).not.toContain('child result');
    act(() => setSharedValue('chat_visibility', { delegates: true }));
    expect(container.textContent).toContain('Finished child');
    screen.getByRole('button', { name: /3 tool calls.*delegate/i });
  },
);

it('D3 D4 switches sessions with independent overrides and restores inheritance', () => {
  setSharedValue('thinking', 'off');
  const override = { thinking: 'full', delegates: true, tools: false } as const;
  setSharedValue('chat_visibility', { delegates: false, sessions: { implementer: override } });
  const { container, change } = openChat(transcript, 40);
  expect(container.textContent).toMatch(/fourth line.*Finished child/s);
  expect(container.textContent).not.toMatch(/Bash|Read/);
  change(0, 'manager');
  expect(container.textContent).not.toMatch(/first line|Finished child/);
  expectOrdinaryCalls();
  act(() => setSharedValue('thinking', 'short'));
  expect(container.textContent).toContain('third line');
  expect(
    container.querySelector('.flotilla-thinking .flotilla-summary-clamp')?.textContent,
  ).toContain('fourth line');
  change(0);
  expect(container.querySelector('.flotilla-thinking .flotilla-summary-clamp')).toBeNull();
  expect(container.textContent).toContain('fourth line');
  act(() =>
    setSharedValue('chat_visibility', {
      delegates: false,
      sessions: { implementer: { tools: false } },
    }),
  );
  expect(container.textContent).toContain('third line');
  expect(
    container.querySelector('.flotilla-thinking .flotilla-summary-clamp')?.textContent,
  ).toContain('fourth line');
  expect(container.textContent).not.toMatch(/Finished child|Bash|Read|flotilla:delegate/);
});

it('D6 distinguishes Flotilla delegate variants from tool arguments and ordinary alerts', () => {
  const calls = ['delegate', 'delegate_send', 'delegate_result', 'delegate_stop'].flatMap(
    (tool) => [
      { ...call('structured-' + tool, 'call_mcp_tool'), mcp: { server: 'flotilla', tool } },
      call('encoded-' + tool, 'mcp__flotilla__' + tool),
      {
        ...call('wrapped-' + tool, 'call_mcp_tool'),
        input: JSON.stringify({ ServerName: 'flotilla', ToolName: tool }),
      },
    ],
  );
  setSharedValue('chat_visibility', { delegates: false });
  const { container } = openChat([
    ...calls,
    call('echo delegate', 'Bash'),
    call('foreign', 'mcp__other__delegate'),
    { kind: 'alert', alert: 'error', ts, text: 'Normal warning' },
    {
      kind: 'compaction',
      ts,
      auto: true,
      trigger: 'auto',
      summary: null,
      pre_tokens: 5000,
      post_tokens: 500,
      duration_ms: 300,
    },
  ]);
  screen.getByRole('button', { name: /2 tool calls.*Bash.*other:delegate/i });
  expect(container.textContent).toContain('Normal warning');
  expect(container.textContent).toMatch(/compact/i);
});

it('D7 hides activity details while preserving waiting and retry warnings', () => {
  setSharedValue('chat_visibility', { delegates: false, tools: false });
  setSharedValue('thinking', 'off');
  const line = (activity: Partial<model.Activity>) => (
    <WorkingLine
      session={{
        ...session,
        status: 'busy',
        activity: {
          kind: 'idle',
          tool: null,
          input: null,
          since: ts,
          ...activity,
        } as model.Activity,
      }}
    />
  );
  const hidden: Partial<model.Activity>[] = [
    { phase: 'subagents', names: ['secret-worker'] },
    { phase: 'tool', tool: 'Bash', input: 'private-command', kind: 'tool' },
    { phase: 'model', detail: 'private-thought' },
  ];
  const { container, rerender } = render(line(hidden[0]));
  for (const activity of hidden) {
    rerender(line(activity));
    expect(container.textContent).toContain('working…');
    expect(container.textContent).not.toMatch(/secret-worker|private-command|Bash|private-thought/);
  }
  rerender(line({ phase: 'waiting_input' }));
  expect(container.textContent).toMatch(/waiting for you/i);
  rerender(line({ phase: 'retrying', detail: 'retry warning' }));
  expect(container.textContent).toMatch(/retry/i);
});

it('D8 keeps linked questions answerable when all categories are hidden', async () => {
  setSharedValue('thinking', 'off');
  setSharedValue('chat_visibility', { delegates: false, tools: false });
  const request = vi
    .spyOn(globalThis, 'fetch')
    .mockResolvedValue(Response.json({ id: 'q42', answer: 'Blue' }));
  openChat([
    {
      ...call('ask', 'mcp__flotilla__ask_user'),
      user_question: {
        id: 'q42',
        question: 'Which colour?',
        options: ['Blue', 'Green'],
        multi: false,
        answer: null,
        answered_ts: null,
        dismissed_ts: null,
      },
    },
  ]);
  fireEvent.click(screen.getByText('Blue'));
  fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
  await screen.findByText('Sent; the session goes on with the answer.');
  await waitFor(() =>
    expect(request.mock.calls.filter(([url]) => url === '/api/user-questions/q42/answer')).toEqual([
      [
        '/api/user-questions/q42/answer',
        expect.objectContaining({ method: 'POST', body: JSON.stringify({ answer: 'Blue' }) }),
      ],
    ]),
  );
});

it('D8 preserves prompts, failures and messages even with all activity hidden', () => {
  setSharedValue('thinking', 'off');
  setSharedValue('chat_visibility', { delegates: false, tools: false });
  const pending = { ...call('request', 'AskUserQuestion'), result: null, result_ts: null };
  const { container } = openChat(
    [
      {
        ...pending,
        questions: [
          { question: 'Allow deployment?', options: [{ label: 'Allow once' }, { label: 'Deny' }] },
        ],
      },
      {
        ...pending,
        id: 'secret',
        tool: 'mcp__flotilla__request_secret',
        secret_request: {
          id: 's1',
          name: 'TOKEN',
          label: 'Deploy token',
          description: null,
          env_var: 'TOKEN',
          target_file: null,
          state: 'pending',
          file_path: null,
          target_file_written: false,
          provided_ts: null,
          declined_ts: null,
          decline_reason: null,
          revoked_ts: null,
        },
      },
      { ...call('failed', 'Bash'), error: true },
      { kind: 'message', ts, from: 'manager', msg_kind: 'ask', text: 'Peer note' },
      { kind: 'alert', ts, alert: 'error', level: 'error', text: 'Build aborted' },
    ],
    0,
    { pending: 'Queued text' },
  );
  for (const text of [
    'Allow deployment?',
    'Deploy token',
    'Bash',
    'Peer note',
    'Build aborted',
    'Queued text',
  ])
    expect(container.textContent).toContain(text);
});

it('D7 suppresses streaming thoughts and tool output while retaining text deltas', async () => {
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
  setSharedValue('thinking', 'off');
  setSharedValue('chat_visibility', { delegates: false, tools: false });
  const { container } = render(
    <LiveBubble name="w1" conversation={null} enabled items={[]} sessions={new Set()} />,
  );
  const emit = (data: object) =>
    act(() => {
      const event = new MessageEvent('message', { data: JSON.stringify(data) });
      FakeStream.instance.dispatchEvent(event);
      FakeStream.instance.onmessage?.(event);
    });
  emit({ type: 'delta', block: 'thinking', index: 0, text: 'hidden thought' });
  emit({
    type: 'tool_output',
    id: 'cmd',
    tool: 'Bash',
    input: 'echo hidden',
    text: 'hidden result',
  });
  emit({ type: 'delta', block: 'text', index: 1, text: 'visible answer' });
  await screen.findByText('visible answer');
  expect(container.textContent).not.toMatch(/hidden|Bash/);
});
