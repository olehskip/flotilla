import { LoadingOutlined } from '@ant-design/icons';
import { Flex } from 'antd';
import {
  Fragment,
  memo,
  useMemo,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { flushSync } from 'react-dom';
import { MarkdownText } from '../../ui/MarkdownText';
import { PlainChatText } from '../../ui/PlainChatText';
import type { AskQuestion, ChatItem, ToolItem, UserQuestion } from './chat';
import { toolSummary } from './ChatItems';
import { showCall } from './chatDisplay';
import { useChatVisibility } from './chatVisibility';
import { livePath } from './model';
import { ThinkingBlock } from './ThinkingBlock';

export type LiveQuestionEvent =
  | (Pick<UserQuestion, 'routed_to' | 'routed_message_id' | 'escalated_ts' | 'escalated_reason'> & {
      type: 'question';
      id: string;
      kind?: string;
      tool_use_id?: string | null;
      tool?: string | null;
      ts?: string;
      questions: AskQuestion[];
      approval_id?: string | null;
    })
  | (Pick<UserQuestion, 'answered_by' | 'answered_via' | 'routed_to'> & {
      type: 'question_closed';
      id: string;
      reason?: string;
      answer?: string;
      decision_kind?: string | null;
    })
  | { type: 'question_reset' };

type Delta = { text: string; replace?: boolean; truncated?: boolean };
type BlockKey = { block: 'text' | 'thinking'; index: number };
type ToolKey = { id: string; tool?: string | null; input?: string | null };
type LiveEvent =
  | ({ type: 'delta' } & BlockKey & Delta)
  | { type: 'refresh' }
  | { type: 'block_end' }
  | { type: 'status'; busy: boolean }
  | ({ type: 'tool_output' } & ToolKey & Delta)
  | { type: 'tool_output_end'; id: string }
  | LiveQuestionEvent;

type BufferText = { text: string; truncated: boolean };
type LiveBlock = BlockKey & BufferText;
type LiveMessage = {
  id: number;
  ts: string;
  blocks: LiveBlock[];
  ended: boolean;
  replaceable: boolean;
};
type LiveToolOutput = Required<ToolKey> & BufferText & { ended: boolean };
type LiveState = { messages: LiveMessage[]; toolOutputs: LiveToolOutput[] };
type LiveProps = {
  name: string;
  sessions: ReadonlySet<string>;
  conversation: string | null;
  enabled: boolean;
  items: ChatItem[];
  onLayout?: () => void;
  onRefresh?: () => void;
  onBusy?: (name: string, busy: boolean) => void;
  onQuestionEvent?: (event: LiveQuestionEvent) => void;
};

const RECONNECT_MS = 2000;
const ENDED_KEPT_MS = 8000;
const MATCH_ITEMS = 40;
const PARTIAL_MATCH_MIN_CHARS = 24;
const TOOL_OUTPUT_MAX_CHARS = 32_768;
const MAX_LIVE_TOOL_OUTPUTS = 16;
const RENDER_MS = 100;
let messageSeq = 0;

function mergeText(event: Delta, previous?: BufferText) {
  const prior = event.replace ? undefined : previous;
  return {
    text: (prior?.text ?? '') + event.text,
    truncated: !!(prior?.truncated || event.truncated),
  };
}

function apply(messages: LiveMessage[], event: LiveEvent): LiveMessage[] {
  const last = messages.at(-1);
  if (event.type !== 'delta') {
    const idle = event.type === 'status' && !event.busy;
    if (!last || last.ended || !(idle || event.type === 'block_end')) return messages;
    return [...messages.slice(0, -1), { ...last, ended: true, replaceable: idle }];
  }
  const { block, index } = event;
  const blocks = last && !last.ended ? [...last.blocks] : [];
  const at = blocks.findIndex((item) => item.index === index && item.block === block);
  blocks[at < 0 ? blocks.length : at] = { block, index, ...mergeText(event, blocks[at]) };
  const active = { blocks, ended: false, replaceable: false };
  if (last && (!last.ended || (event.replace && last.replaceable))) {
    return [...messages.slice(0, -1), { ...last, ...active }];
  }
  return [...messages, { id: ++messageSeq, ts: new Date().toISOString(), ...active }];
}

function applyToolOutputs(outputs: LiveToolOutput[], event: LiveEvent): LiveToolOutput[] {
  if (event.type === 'tool_output_end' || (event.type === 'status' && !event.busy)) {
    const ending = (item: LiveToolOutput) =>
      !item.ended && (event.type === 'status' || item.id === event.id);
    return outputs.some(ending)
      ? outputs.map((item) => (ending(item) ? { ...item, ended: true } : item))
      : outputs;
  }
  if (event.type !== 'tool_output') return outputs;
  const { id } = event;
  const at = outputs.findIndex((item) => item.id === id);
  const prev = outputs[at];
  const buffer = mergeText(event, prev);
  if (buffer.text.length > TOOL_OUTPUT_MAX_CHARS) {
    const characters = Array.from(buffer.text);
    if (characters.length > TOOL_OUTPUT_MAX_CHARS) {
      buffer.text = characters.slice(-TOOL_OUTPUT_MAX_CHARS).join('');
      buffer.truncated = true;
    }
  }
  const next = [...outputs];
  next[at < 0 ? next.length : at] = {
    id,
    tool: event.tool ?? prev?.tool ?? null,
    input: event.input ?? prev?.input ?? null,
    ...buffer,
    ended: false,
  };
  return next.length > MAX_LIVE_TOOL_OUTPUTS ? next.slice(-MAX_LIVE_TOOL_OUTPUTS) : next;
}

// Ended entries expire unless revived by a replay before the chat poll catches up.
function liveList<T extends { id: string | number; ended: boolean }>(
  reduce: (items: T[], event: LiveEvent) => T[],
  schedule: (soon: boolean) => void,
) {
  let items: T[] = [];
  const timers = new Map<T['id'], number>();
  function update(event: LiveEvent) {
    const next = reduce(items, event);
    if (next === items) return;
    items = next;
    const ended = new Set(items.filter((item) => item.ended).map((item) => item.id));
    for (const [id, timer] of timers) {
      if (ended.delete(id)) continue;
      window.clearTimeout(timer);
      timers.delete(id);
    }
    for (const id of ended) {
      const expire = () => {
        timers.delete(id);
        items = items.filter((item) => item.id !== id);
        schedule(true);
      };
      timers.set(id, window.setTimeout(expire, ENDED_KEPT_MS));
    }
    schedule(ended.size > 0);
  }
  return {
    update,
    read: () => items,
    clear: () => timers.forEach((timer) => window.clearTimeout(timer)),
  };
}

function useLiveStream({
  name,
  conversation,
  enabled,
  onQuestionEvent,
  onRefresh,
  onBusy,
}: LiveProps) {
  const [state, setState] = useState<LiveState>({ messages: [], toolOutputs: [] });
  const questionHandler = useRef(onQuestionEvent);
  questionHandler.current = onQuestionEvent;
  useEffect(() => {
    if (!enabled) return;
    let source: EventSource;
    let busy: boolean | undefined;
    const questions = new Set<string>();
    let retry: number | undefined;
    let pending: number | undefined;
    let due = 0;
    let flushed = -Infinity;
    let gap = RENDER_MS;
    const messages = liveList(apply, schedule);
    const outputs = liveList(applyToolOutputs, schedule);
    function flush() {
      pending = undefined;
      const start = performance.now();
      flushSync(() => setState({ messages: messages.read(), toolOutputs: outputs.read() }));
      flushed = performance.now();
      // Leave slow phones twice the Markdown render time between updates.
      gap = Math.max(RENDER_MS, 2 * (flushed - start));
    }
    function schedule(soon: boolean) {
      const at = flushed + (soon ? RENDER_MS : gap);
      if (pending !== undefined && at >= due) return;
      window.clearTimeout(pending);
      due = at;
      pending = window.setTimeout(flush, Math.max(0, at - performance.now()));
    }
    function update(event: LiveEvent) {
      messages.update(event);
      outputs.update(event);
    }
    function close() {
      source.close();
      questions.clear();
      questionHandler.current?.({ type: 'question_reset' });
    }
    function connect() {
      source = new EventSource(livePath(name));
      source.onmessage = ({ data }) => {
        let event: LiveEvent;
        try {
          event = JSON.parse(data);
        } catch {
          return;
        }
        if (event.type === 'refresh') return onRefresh?.();
        if (event.type === 'status') {
          if (busy !== undefined && busy !== event.busy) {
            onRefresh?.();
            onBusy?.(name, event.busy || questions.size > 0);
          }
          busy = event.busy;
        }
        if (event.type === 'question' || event.type === 'question_closed') {
          if (event.type === 'question') questions.add(event.id);
          else questions.delete(event.id);
          questionHandler.current?.(event);
        } else update(event);
      };
      source.onerror = () => {
        close();
        update({ type: 'status', busy: false });
        retry = window.setTimeout(connect, RECONNECT_MS);
      };
    }
    connect();
    return () => {
      close();
      window.clearTimeout(retry);
      window.clearTimeout(pending);
      messages.clear();
      outputs.clear();
      setState({ messages: [], toolOutputs: [] });
    };
  }, [name, conversation, enabled, onRefresh, onBusy]);
  return state;
}

function visible(block: LiveBlock, ended: boolean, recent: ChatItem[]) {
  const text = block.text.trim();
  const kind = block.block === 'text' ? 'assistant' : 'thinking';
  if (!text) return false;
  return !recent.some((item) => {
    if (item.kind !== kind) return false;
    const candidate = item.text.trim();
    if (candidate === text) return true;
    if (!ended) return false;
    if (block.truncated) return candidate.endsWith(text);
    return (
      text.length >= PARTIAL_MATCH_MIN_CHARS &&
      (candidate.startsWith(text) || candidate.endsWith(text))
    );
  });
}

function bubble(key: string | number, ended: boolean, content: ReactNode, label?: string) {
  const running = label ? 'running ' + label : 'writing…';
  const progress = (
    <>
      <LoadingOutlined /> {running}
    </>
  );
  return (
    <Flex key={key} vertical gap={4} className="flotilla-chat-live" aria-live="polite">
      <span className={label ? 'flotilla-live-tool-label' : 'pk-text-secondary'}>
        {ended ? (label ?? 'written') : progress}
      </span>
      {content}
    </Flex>
  );
}

const ToolBubble = memo(function ToolBubble({ output }: { output: LiveToolOutput }) {
  const { tool, id, input, text, truncated, ended } = output;
  const summary = input ? toolSummary({ tool: tool ?? '', input }).trim() : '';
  const label = (tool || 'tool') + (summary ? ': ' + summary : '');
  return bubble(
    'tool:' + id,
    ended,
    <>
      {truncated && <span className="pk-text-secondary">… earlier output truncated</span>}
      <pre className="flotilla-chat-code flotilla-live-output">
        <PlainChatText text={text} />
      </pre>
    </>,
    label,
  );
});

export function LiveBubble(props: LiveProps) {
  const { items, sessions, onLayout } = props;
  const { messages, toolOutputs } = useLiveStream(props);
  const visibility = useChatVisibility(props.name);
  const { thinking } = visibility;
  const recent = useMemo(() => items.slice(-MATCH_ITEMS), [items]);
  const calls = useMemo(() => {
    const calls = new Map<string, ToolItem>();
    for (const item of items) {
      if (item.kind === 'tool') calls.set(item.id, item);
    }
    return calls;
  }, [items]);
  const outputs = toolOutputs.filter((output) => {
    const call = calls.get(output.id);
    return output.text && (!call || call.result === null) && showCall(call ?? output, visibility);
  });
  const shown = useMemo(
    () =>
      messages.flatMap(({ id, ts, blocks, ended }) => {
        const remaining = blocks.filter(
          (block) =>
            (block.block !== 'thinking' || thinking !== 'off') && visible(block, ended, recent),
        );
        if (!remaining.length) return [];
        return bubble(
          id,
          ended,
          remaining.map(({ block, text, index, truncated }) =>
            block === 'thinking' ? (
              <ThinkingBlock
                key={'thinking-' + index}
                item={{ kind: block, ts, text }}
                hit={false}
                mode={thinking}
              />
            ) : (
              <Fragment key={'text-' + index}>
                {truncated && <span className="pk-text-secondary">… earlier text truncated</span>}
                <MarkdownText text={text} growing mentionSessions={sessions} unfinished={!ended} />
              </Fragment>
            ),
          ),
        );
      }),
    [messages, recent, sessions, thinking],
  );
  useLayoutEffect(() => {
    if (shown.length || outputs.length) onLayout?.();
  }, [shown, outputs, onLayout]);
  if (!shown.length && !outputs.length) return null;
  return (
    <>
      {outputs.map((output) => (
        <ToolBubble key={output.id} output={output} />
      ))}
      {shown}
    </>
  );
}
