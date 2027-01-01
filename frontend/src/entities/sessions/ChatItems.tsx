import { keepEqual } from '../../api/keepEqual';
import { PeekButton } from '../../app/Peek';
import { firstDiffLine } from '../../app/vscodeLinks';
import { VSCodeLink } from '../../app/VSCodeLink';
import { InfoCircleOutlined, MessageOutlined } from '@ant-design/icons';
import { Button, Card, Collapse, Divider, Flex, Tag, Typography } from 'antd';
import { JsonView, formatTimestamp } from '#board-ui';
import React, { useContext, useMemo, useState } from 'react';
import { ErrorBoundary } from '../../ui/ErrorBoundary';
import { CopyCodeButton } from '../../ui/CopyCodeButton';
import { MarkdownText } from '../../ui/MarkdownText';
import { PlainChatText } from '../../ui/PlainChatText';
import { GitActivityCard } from './GitActivityCard';
import { SessionLink } from './SessionLink';
import * as Chat from './chat';
import type { ChatItem, ToolItem } from './chat';
import { QuestionContext, QuestionForm } from './QuestionForm';
import { HasImages, ImageRow } from './ChatImages';
import { SentImages, imagesOnly, splitImageLines } from './attachments';
import { ChatTime as Time } from './ChatTime';
import { SecretRequestCard } from './SecretRequestCard';
import { useClippedText, quoteProps } from './chat/TextTools';
import { ThinkingBlock } from './ThinkingBlock';
import type { ThinkingMode } from './thinking';
import { UserQuestionCard } from './UserQuestionCard';
import { formatCost, formatDuration, formatTokens } from './format';
import { parseCitations, type ChatCitation, type QuoteInput } from './quotes';
export type ChatActions = {
  thinking?: ThinkingMode;
  onQuote?: (input: QuoteInput) => void;
  onCiteJump?: (citation: ChatCitation, citingIndex: number | null) => void;
  canJumpCitation?: (citation: ChatCitation, citingIndex: number | null) => boolean;
};

export const ChatActionsContext = React.createContext<ChatActions | null>(null);

export { toolSummary } from './chat';
type QuestionAnswer = { id: string; line: string; answer: string };
type ShownAnswer = QuestionAnswer & { asked: boolean };
type AskedTool = ToolItem & { questions: NonNullable<ToolItem['questions']> };
type LinkedTool = ToolItem & { user_question: Chat.UserQuestion & { id: string } };
export type ChatBlock = { key: string } & (
  | { item: Item; answer?: ShownAnswer; hidden?: boolean }
  | { tools: ToolItem[] }
  | { question: AskedTool }
  | { userQuestion: LinkedTool }
  | { secretRequest: ToolItem & { secret_request: Chat.SecretRequest } }
);
export const ASK_TOOL = 'AskUserQuestion';
const ANSWER_HEAD = /^Answer to your question (q\d+) \("/;
const LINE_END = '"): ';

function answerLine(question: string): string {
  // eslint-disable-next-line no-control-regex
  const kept = question.replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g, '').trim();
  return kept.split(/[\n\u2028\u2029]/)[0];
}

/** Prefer the known question line when it contains the answer delimiter. */
export function parseAnswer(
  text: string,
  lines?: ReadonlyMap<string, string>,
): QuestionAnswer | null {
  const head = ANSWER_HEAD.exec(text);
  if (!head) return null;
  const id = head[1];
  const rest = text.slice(head[0].length);
  const known = lines?.get(id);
  if (known !== undefined && rest.startsWith(known + LINE_END)) {
    const answer = rest.slice(known.length + LINE_END.length);
    if (answer) return { id, line: known, answer };
  }
  const firstLine = rest.split('\n')[0];
  const at = firstLine.indexOf(LINE_END);
  const answer = rest.slice(at + LINE_END.length);
  return at >= 0 && answer ? { id, line: rest.slice(0, at), answer } : null;
}
const PROMPT_KINDS = new Set<ChatItem['kind']>(['user', 'message', 'alert', 'notice']);
const TURN_BOUNDS = new Set<ChatItem['kind']>([...PROMPT_KINDS, 'turn', 'compaction']);

// Only move linked cards before the last assistant text of the same turn.
function asksAfterText(blocks: ChatBlock[]) {
  const shown: ChatBlock[] = [];
  let start = 0;
  for (let end = 0; end <= blocks.length; end++) {
    const block = blocks[end];
    if (block && (!('item' in block) || !TURN_BOUNDS.has(block.item.kind))) continue;
    const turn = blocks.slice(start, end);
    const last = turn.findLastIndex((b) => 'item' in b && b.item.kind === 'assistant');
    const cards: ChatBlock[] = [];
    turn.forEach((b, i) => {
      if (i < last && ('userQuestion' in b || 'secretRequest' in b)) cards.push(b);
      else shown.push(b);
      if (i === last) shown.push(...cards);
    });
    if (block) shown.push(block);
    start = end + 1;
  }
  return shown;
}

/** Keep transcript keys stable when cards move and timeline entries split tool groups. */
export function toBlocks(
  items: ChatItem[],
  from: number,
  compaction = true,
  timeline?: Chat.ChatTimelineRow[],
  hidden?: number[],
): ChatBlock[] {
  const cached = blocksCache.get(items);
  const inputs = [from, compaction, timeline, hidden];
  if (cached && inputs.every((value, i) => value === cached.inputs[i])) return cached.blocks;
  const anchors = timeline?.length ? new Set(timeline.map((row) => row.before)) : undefined;
  const raw = makeBlocks(items, from, compaction, anchors);
  const blocks =
    timeline?.length || hidden?.length
      ? mergeTimeline(raw, timeline ?? [], hidden, from + items.length)
      : raw;
  blocksCache.set(items, { inputs, blocks });
  return blocks;
}

const blocksCache = new WeakMap<ChatItem[], { inputs: unknown[]; blocks: ChatBlock[] }>();

function mergeTimeline(
  raw: ChatBlock[],
  timeline: Chat.ChatTimelineRow[],
  hidden: number[] | undefined,
  end: number,
) {
  const hiddenIndices = new Set(hidden);
  const blocks: ChatBlock[] = [];
  let next = 0;
  const addEntries = (before: number) => {
    while (next < timeline.length && timeline[next].before <= before) {
      const { key, item } = timeline[next++];
      blocks.push({ key, item });
    }
  };
  // Questions can move below later assistant text and turn summaries above queued
  // prompts. Consume anchors in transcript order while keeping those layouts.
  const movedTurns = new Set<string>();
  let nextRaw = Infinity;
  for (let at = raw.length - 1; at >= 0; at -= 1) {
    const block = raw[at];
    const index = Number(block.key);
    if ('item' in block && block.item.kind === 'turn' && (block.item.open || index > nextRaw)) {
      movedTurns.add(block.key);
    } else {
      nextRaw = Math.min(nextRaw, index);
    }
  }
  for (const block of raw) {
    const index = Number(block.key);
    if (!movedTurns.has(block.key)) addEntries(index);
    if (hiddenIndices.has(index) && 'item' in block) block.hidden = true;
    blocks.push(block);
  }
  addEntries(end);
  return blocks;
}

function makeBlocks(
  items: ChatItem[],
  from: number,
  compaction: boolean,
  anchors?: ReadonlySet<number>,
): ChatBlock[] {
  const blocks: ChatBlock[] = [];
  const asked = new Map<string, string>();
  let toolRunBroken = false;
  items.forEach((item, index) => {
    const last = toolRunBroken || anchors?.has(from + index) ? undefined : blocks.at(-1);
    toolRunBroken = false;
    const key = `${from + index}`;
    if (item.kind === 'compaction' && !compaction) {
      toolRunBroken = true;
      return;
    }
    if (item.kind === 'turn') {
      // A prompt sent while the turn ran shows from when it was queued; the turn's line stays under the turn's last
      // item, above prompts queued after the turn's last call.
      let at = blocks.length;
      while (at > 0) {
        const before = blocks[at - 1];
        if (!('item' in before) || !PROMPT_KINDS.has(before.item.kind)) break;
        if (!before.item.ts || before.item.ts <= item.ts) break;
        at -= 1;
      }
      blocks.splice(at, 0, { key, item });
      return;
    }
    if (item.kind !== 'tool') {
      const answer =
        item.kind === 'user' && !item.images?.length ? parseAnswer(item.text, asked) : null;
      if (answer) blocks.push({ key, item, answer: { ...answer, asked: asked.has(answer.id) } });
      else blocks.push({ key, item });
      return;
    }
    const { questions, user_question, secret_request } = item;
    if (item.tool === ASK_TOOL && Array.isArray(questions) && questions.length) {
      blocks.push({ key, question: { ...item, questions } });
    } else if (user_question?.id) {
      const { id } = user_question;
      asked.set(id, answerLine(user_question.question ?? ''));
      blocks.push({ key, userQuestion: { ...item, user_question: { ...user_question, id } } });
    } else if (!item.error && secret_request?.id) {
      const { id, session, ts } = secret_request;
      const request = { ...secret_request, id, session: session ?? null, ts: ts ?? item.ts };
      blocks.push({ key, secretRequest: { ...item, secret_request: request } });
    } else if (
      !item.git_activity?.length &&
      last &&
      'tools' in last &&
      !last.tools[0].git_activity?.length
    ) {
      last.tools.push(item);
    } else blocks.push({ key, tools: [item] });
  });
  return asksAfterText(blocks);
}

function payload(block: ChatBlock) {
  if ('item' in block) return block.item;
  if ('tools' in block) return block.tools;
  if ('question' in block) return block.question;
  return 'userQuestion' in block ? block.userQuestion : block.secretRequest;
}
export function blockDay(block: ChatBlock): string {
  const item = payload(block);
  const ts = Array.isArray(item) ? item[0].ts : item.ts;
  let day = days.get(ts);
  if (day === undefined) {
    if (days.size > 10_000) days.clear();
    day = (formatTimestamp(ts) ?? '').slice(0, 10);
    days.set(ts, day);
  }
  return day;
}

const days = new Map<string, string>();

const secondsBetween = (start: string, end: string) => (Date.parse(end) - Date.parse(start)) / 1000;

function toolDuration(tool: ToolItem): string | null {
  return tool.result_ts === null ? null : formatDuration(secondsBetween(tool.ts, tool.result_ts));
}

export function groupSummary(tools: ToolItem[]): string {
  const running = tools.find((tool) => tool.result === null);
  if (running) {
    const name = Chat.toolDisplayName(running);
    const summary = Chat.toolSummary(running);
    return summary ? `running ${name}: ${summary}` : `running ${name}`;
  }
  const counts = new Map<string, number>();
  tools.forEach((tool) => {
    const name = Chat.toolDisplayName(tool);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  });
  const names = [...counts]
    .sort((a, b) => b[1] - a[1])
    .map(([tool, count]) => (count > 1 ? `${tool} ×${count}` : tool))
    .join(', ');
  const calls = tools.length === 1 ? '1 tool call' : `${tools.length} tool calls`;
  return `${calls} · ${names}`;
}

export function groupDuration(tools: ToolItem[]): string | null {
  if (tools.some((tool) => tool.result === null)) return null;
  const ends = tools.map((tool) => tool.result_ts).filter((ts) => ts !== null);
  const last = ends.sort().pop();
  return last ? formatDuration(secondsBetween(tools[0].ts, last)) : null;
}

function toolHeader(tools: ToolItem[]) {
  const summary = groupSummary(tools);
  const duration = groupDuration(tools);
  return { summary, duration, title: duration ? `${summary} · ${duration}` : summary };
}
export function groupLine(tools: ToolItem[]) {
  return toolHeader(tools).title;
}

function Outcome({ tool }: { tool: ToolItem }) {
  if (tool.result === null) return <Tag color="processing">running</Tag>;
  return tool.error ? <Tag color="error">error</Tag> : <Tag color="success">ok</Tag>;
}
const COMMAND_LINES = 16;
const RESULT_LINES = 40;
const RESULT_CHARS = 16_000;
const messageClass = 'flotilla-message-text pk-break';

function ToolInput({ input }: { input: string }) {
  let value: unknown;
  try {
    value = JSON.parse(input);
  } catch {
    // Cut at 200 characters: no longer JSON.
    return <pre className="flotilla-chat-code">{input}</pre>;
  }
  return <JsonView value={value} />;
}

type CitationProps = { citation: ChatCitation; citingIndex: number | null };
function CitationCard({ citation, citingIndex }: CitationProps) {
  const actions = useContext(ChatActionsContext);
  const [expanded, setExpanded] = useState(false);
  const { box: bodyRef, clipped } = useClippedText(citation.text, !expanded);
  const clickable =
    actions?.onCiteJump && actions.canJumpCitation?.(citation, citingIndex) !== false;
  const jump = () => actions?.onCiteJump?.(citation, citingIndex);
  const attribution = [citation.time, citation.source].filter(Boolean).join(' · ');
  const label = attribution || (citation.index !== null ? `#${citation.index}` : '');
  return (
    <div
      className={clickable ? 'flotilla-citation flotilla-citation-clickable' : 'flotilla-citation'}
    >
      <div
        className="flotilla-citation-main"
        role={clickable ? 'button' : undefined}
        tabIndex={clickable ? 0 : undefined}
        aria-label={clickable ? `Jump to quoted message${label ? ` (${label})` : ''}` : undefined}
        onClick={(event) => {
          if (!clickable || window.getSelection()?.toString().trim()) return;
          event.stopPropagation();
          jump();
        }}
        onKeyDown={(event) => {
          if (!clickable || (event.key !== 'Enter' && event.key !== ' ')) return;
          event.preventDefault();
          jump();
        }}
      >
        {label && <div className="flotilla-citation-head pk-text-secondary">{label}</div>}
        <div
          ref={bodyRef}
          className={`flotilla-citation-body ${messageClass}${expanded ? '' : ' flotilla-citation-body-clamp'}`}
        >
          {citation.text}
        </div>
      </div>
      {(expanded || clipped) && (
        <Button
          size="small"
          type="link"
          className="flotilla-citation-toggle"
          onClick={(event) => {
            event.stopPropagation();
            setExpanded((prev) => !prev);
          }}
        >
          {expanded ? 'Show less' : 'Show more'}
        </Button>
      )}
    </div>
  );
}

export function CitationBody({
  text,
  citingIndex = null,
  markdown = false,
  mentionSessions,
}: {
  text: string;
  citingIndex?: number | null;
  markdown?: boolean;
  mentionSessions?: ReadonlySet<string>;
}) {
  const segments = useMemo(() => parseCitations(text), [text]);
  const hasCitation = segments.some((segment) => segment.kind === 'citation');
  const content = (value: string, key?: number) =>
    markdown ? (
      <MarkdownText key={key} text={value} mentionSessions={mentionSessions} />
    ) : (
      <div key={key} className={messageClass}>
        <PlainChatText text={value} mentionSessions={mentionSessions} />
      </div>
    );
  if (!hasCitation) return content(text);
  return (
    <Flex vertical gap={6}>
      {segments.map((segment, key) =>
        segment.kind === 'citation' ? (
          <CitationCard key={key} citation={segment.citation} citingIndex={citingIndex} />
        ) : (
          content(segment.text, key)
        ),
      )}
    </Flex>
  );
}

function ToolHeading({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Flex align="center" wrap gap={4} className="flotilla-tool-heading flotilla-chat-meta">
      <strong>{title}</strong>
      {children}
    </Flex>
  );
}

type Peer = {
  name: string;
  agent?: string;
  state?: string;
  status?: string;
  summary?: string;
  open_from_me: number;
  open_to_me: number;
};

/** Fall back to JSON for mixed arrays or unexpected field types. */
function isPeer(value: unknown): value is Peer {
  if (!value || typeof value !== 'object') return false;
  const peer = value as Partial<Peer>;
  return (
    typeof peer.name === 'string' &&
    !!peer.name.trim() &&
    [peer.name, peer.agent, peer.state, peer.status, peer.summary].every(
      (field) => field === undefined || (typeof field === 'string' && field.length <= RESULT_CHARS),
    ) &&
    typeof peer.open_from_me === 'number' &&
    typeof peer.open_to_me === 'number'
  );
}

/** Keep plain, incomplete or excessively nested output readable as received. */
function formatResult(result: string, peers: boolean): Peer[] | string | null {
  if (result.length > 1_000_000 || !/^\s*[[{]/.test(result)) return null;
  try {
    const value: unknown = JSON.parse(result);
    if (peers && Array.isArray(value) && value.length && value.every(isPeer)) return value;
    // Bound indentation before a short, deeply nested input can grow quadratically.
    const depths = new WeakMap<object, number>();
    let remaining = 100_000;
    return JSON.stringify(
      value,
      function (this: object, _key, child: unknown) {
        const depth = depths.get(this) ?? 0;
        if (depth > 64 || --remaining < 0) throw new RangeError('JSON preview too large');
        if (child && typeof child === 'object') depths.set(child, depth + 1);
        return child;
      },
      2,
    );
  } catch {
    return null;
  }
}

function ToolResult({
  tool,
  result,
  children,
}: {
  tool: ToolItem;
  result: string;
  children: React.ReactNode;
}) {
  const [raw, setRaw] = useState(false);
  const [all, setAll] = useState(false);
  const mcp = Chat.mcpBadgeInfo(tool);
  const peers = !tool.error && mcp?.server === 'flotilla' && mcp.tool === 'peers';
  const formatted = useMemo(() => formatResult(result, peers), [result, peers]);
  const display = raw ? result : (formatted ?? result);
  const rows = typeof display === 'string' ? display.split('\n') : display;
  const cutLines = !all && rows.length > RESULT_LINES;
  const preview =
    cutLines && typeof display === 'string' ? rows.slice(0, RESULT_LINES).join('\n') : display;
  const cutText = !all && typeof preview === 'string' && preview.length > RESULT_CHARS;
  return (
    <section className="flotilla-tool-section">
      <ToolHeading title="Result">
        {formatted !== null && (
          <Button
            size="small"
            type="text"
            onClick={() => {
              setRaw(!raw);
              setAll(false);
            }}
          >
            {raw ? 'Formatted' : 'Raw result'}
          </Button>
        )}
        {children}
      </ToolHeading>
      {typeof preview === 'string' ? (
        <pre className="flotilla-chat-code">
          <PlainChatText text={cutText ? preview.slice(0, RESULT_CHARS) : preview} />
        </pre>
      ) : (
        <ul className="flotilla-tool-peers">
          {preview.slice(0, all ? undefined : RESULT_LINES).map((peer, index) => (
            <li key={index}>
              <Flex wrap align="baseline" gap="small">
                <strong>{peer.name}</strong>
                <span className="pk-text-secondary">
                  {[peer.agent, peer.state, peer.status].filter(Boolean).join(' · ')}
                </span>
              </Flex>
              {peer.summary && <div>{peer.summary}</div>}
              <Flex wrap gap="small" className="pk-text-secondary">
                <span>{peer.open_from_me} from me</span>
                <span>{peer.open_to_me} to me</span>
              </Flex>
            </li>
          ))}
        </ul>
      )}
      {(cutLines || cutText) && (
        <Button size="small" type="link" onClick={() => setAll(true)}>
          {cutLines
            ? `Show all ${rows.length} ${typeof display === 'string' ? 'lines' : 'peers'}`
            : 'Show all text'}
        </Button>
      )}
    </section>
  );
}

function ToolDetails({ tool, index }: { tool: ToolItem; index: number }) {
  const actions = useContext(ChatActionsContext);
  const [allCommand, setAllCommand] = useState(false);
  const [raw, setRaw] = useState(false);
  const diff = raw ? null : tool.diff;
  const command = raw || diff ? null : (tool.command ?? null);
  const commandLines = command ? command.split('\n') : [];
  const cutCommand = !!command && !allCommand && commandLines.length > COMMAND_LINES;
  const result = tool.result ?? '';
  const hasResult = !!result.trim();
  const quote = quoteProps(result, tool.ts, index, Chat.toolDisplayName(tool), actions?.onQuote);
  const inputLabel = diff ? 'Diff' : command ? 'Command' : 'Input';
  const toggleLabel = raw ? (tool.diff ? 'Diff' : 'Command') : 'Raw';
  return (
    <Flex vertical gap={8} {...quote.attrs}>
      {(tool.diff || tool.command || Chat.toolArguments(tool).trim()) && (
        <section className="flotilla-tool-section">
          <ToolHeading title={inputLabel}>
            {diff?.truncated && <span className="pk-text-secondary">Truncated</span>}
            {(tool.diff || tool.command) && (
              <Button size="small" type="text" onClick={() => setRaw(!raw)}>
                {toggleLabel}
              </Button>
            )}
            {command && <CopyCodeButton code={command} label="Copy command" />}
          </ToolHeading>
          {diff ? (
            <div className="flotilla-diff">
              {diff.path && (
                <div className="pk-mono">
                  {diff.path}
                  <VSCodeLink path={diff.path} line={firstDiffLine(diff)} />
                </div>
              )}
              {diff.hunks.map((hunk, hunkIndex) => {
                const columns = (['old_line', 'new_line'] as const)
                  .filter((key) => hunk.lines.some((line) => line[key] != null))
                  .map((key) => ({
                    key,
                    minWidth:
                      Math.max(2, ...hunk.lines.map((line) => String(line[key] ?? '').length)) +
                      'ch',
                  }));
                return (
                  <pre key={hunkIndex}>
                    {hunk.lines.map((line, lineIndex) => (
                      <span key={lineIndex} className={`flotilla-diff-${line.kind}`}>
                        {columns.map(({ key, minWidth }) => (
                          <span key={key} className="flotilla-diff-ln" style={{ minWidth }}>
                            {line[key] ?? ''}
                          </span>
                        ))}
                        {line.kind === 'add' ? '+' : line.kind === 'remove' ? '-' : ' '}
                        {line.text}
                      </span>
                    ))}
                  </pre>
                );
              })}
            </div>
          ) : command ? (
            <>
              <pre className="flotilla-chat-code">
                <PlainChatText
                  text={cutCommand ? commandLines.slice(0, COMMAND_LINES).join('\n') : command}
                />
              </pre>
              {cutCommand && (
                <Button size="small" type="link" onClick={() => setAllCommand(true)}>
                  Show all {commandLines.length} lines
                </Button>
              )}
            </>
          ) : (
            <ToolInput input={tool.input} />
          )}
        </section>
      )}
      {tool.error && <Typography.Text type="danger">The tool returned an error.</Typography.Text>}
      {hasResult && (
        <ToolResult tool={tool} result={result}>
          {quote.button}
          <CopyCodeButton code={result} label="Copy result" />
        </ToolResult>
      )}
      {tool.images?.length ? <ImageRow index={index} images={tool.images} /> : null}
    </Flex>
  );
}
const TOOL_COLLAPSE_STYLES = {
  header: { alignItems: 'center', minWidth: 0 },
  title: { minWidth: 0, overflow: 'hidden' },
} as const;

const imageCount = (tool: ToolItem) => tool.images?.length ?? 0;
const collapse = { ghost: true, size: 'small', styles: TOOL_COLLAPSE_STYLES } as const;
const row = {
  align: 'center',
  wrap: false,
  style: { minWidth: 0, width: '100%', overflow: 'hidden' },
} as const;
const extra = { align: 'center', wrap: false, gap: 8, style: { flexShrink: 0 } } as const;
const fill = { minWidth: 0, flex: '1 1 0%' };
const tag = { flexShrink: 0, margin: 0 };
const toolKey = (tool: ToolItem, index: number) => `${tool.id}-${index}`;

// Ant mounts the nested panel on first open. Delay parsing tool inputs until then.
function ToolCalls({
  tools,
  first,
  innerKeys,
  onChange,
}: {
  tools: ToolItem[];
  first: number;
  innerKeys: string[];
  onChange: (keys: string[]) => void;
}) {
  const items = tools.map((tool, index) => {
    const mcp = Chat.mcpBadgeInfo(tool);
    const badge = Chat.toolBadgeLabel(tool);
    const summary = Chat.toolSummary(tool);
    const { diff } = tool;
    return {
      key: toolKey(tool, index),
      label: (
        <Flex {...row} gap={6}>
          {mcp && (
            <Tag color="geekblue" style={tag}>
              {mcp.server}
            </Tag>
          )}
          <Tag style={tag}>{badge}</Tag>
          {summary && (
            <span className="pk-mono pk-truncate" title={tool.command ?? tool.input} style={fill}>
              {summary}
            </span>
          )}
          {diff && (
            <span className="flotilla-diff-stat">
              <span className="flotilla-diff-stat-add">+{diff.added}</span>{' '}
              <span className="flotilla-diff-stat-remove">-{diff.removed}</span>
            </span>
          )}
          <HasImages count={imageCount(tool)} />
        </Flex>
      ),
      extra: (
        <Flex {...extra}>
          <Time ts={tool.ts} />
          <span className="pk-text-secondary flotilla-tool-duration">{toolDuration(tool)}</span>
          <Outcome tool={tool} />
        </Flex>
      ),
      children: <ToolDetails tool={tool} index={first + index} />,
    };
  });
  return <Collapse {...collapse} activeKey={innerKeys} onChange={onChange} items={items} />;
}

type ToolGroupProps = { tools: ToolItem[]; first: number; hit: number | null };
function ToolGroup({ tools, first, hit }: ToolGroupProps) {
  const hitItemKey = hit !== null && tools[hit] ? toolKey(tools[hit], hit) : null;
  const [outerKeys, setOuterKeys] = useState<string[]>(() => (hitItemKey ? ['calls'] : []));
  const [innerKeys, setInnerKeys] = useState<string[]>(() => (hitItemKey ? [hitItemKey] : []));
  const [prevHitKey, setPrevHitKey] = useState(hitItemKey);
  if (hitItemKey !== prevHitKey) {
    setPrevHitKey(hitItemKey);
    if (hitItemKey !== null) {
      if (!outerKeys.includes('calls')) setOuterKeys(['calls']);
      if (!innerKeys.includes(hitItemKey)) setInnerKeys([...innerKeys, hitItemKey]);
    }
  }
  const { duration, summary, title } = toolHeader(tools);
  const label = (
    <Flex {...row} gap={8}>
      <div className="pk-text-secondary pk-mono pk-truncate" title={title} style={fill}>
        {summary}
      </div>
      <Flex {...extra}>
        <HasImages count={tools.reduce((sum, t) => sum + imageCount(t), 0)} />
        {duration && <span className="pk-text-secondary flotilla-tool-duration">{duration}</span>}
        <Time ts={tools[0].ts} />
      </Flex>
    </Flex>
  );
  const children = (
    <ToolCalls tools={tools} first={first} innerKeys={innerKeys} onChange={setInnerKeys} />
  );
  return (
    <Collapse
      {...collapse}
      activeKey={outerKeys}
      onChange={setOuterKeys}
      className="flotilla-chat-tools"
      items={[{ key: 'calls', label, children }]}
    />
  );
}

export function promptBody(
  { text, paths }: ReturnType<typeof splitImageLines>,
  sessions: ReadonlySet<string>,
  index?: number,
  images = 0,
) {
  return text ? (
    <CitationBody text={text} citingIndex={index} mentionSessions={sessions} />
  ) : (
    <div className={messageClass}>{imagesOnly(paths.length + images)}</div>
  );
}
type CompactionItem = Extract<ChatItem, { kind: 'compaction' }>;

function CompactionDivider({ item }: { item: CompactionItem }) {
  const [open, setOpen] = useState(false);
  return (
    <Flex vertical gap={4}>
      <Divider plain>
        <span className="pk-text-secondary" title={formatTimestamp(item.ts) ?? undefined}>
          {(item.auto ?? item.trigger === 'auto') ? 'Auto-compacted' : 'Compacted'}
          {item.pre_tokens != null && ` · ${formatTokens(item.pre_tokens)} tokens before`}
          {item.post_tokens != null && ` · ${formatTokens(item.post_tokens)} tokens after`}
          {item.duration_ms != null && ` · ${formatDuration(item.duration_ms / 1000)}`}
        </span>
      </Divider>
      {item.summary && (
        <Flex vertical align="center" gap={4}>
          <Button size="small" type="link" onClick={() => setOpen(!open)}>
            {open ? 'Hide summary' : 'Show summary'}
          </Button>
          {open && (
            <div className="flotilla-chat-note flotilla-compaction-summary">
              <MarkdownText text={item.summary} />
            </div>
          )}
        </Flex>
      )}
    </Flex>
  );
}

function turnLine(item: Chat.TurnItem): string {
  const { open, cost_usd, calls, tokens, context_added, subagents } = item;
  const cost = item.subagents_cost_usd;
  return [
    open && 'so far',
    cost_usd !== null && formatCost(cost_usd),
    calls !== null && `${calls} call${calls === 1 ? '' : 's'}`,
    `${formatTokens(tokens)} tokens`,
    `${context_added < 0 ? '-' : '+'}${formatTokens(Math.abs(context_added))} ctx`,
    subagents !== undefined &&
      `subagents ${cost == null ? '' : formatCost(cost) + ' '}(${subagents})`,
  ]
    .filter(Boolean)
    .join(' · ');
}
type RequestBlock = Exclude<ChatBlock, { item: unknown } | { tools: unknown }>;
function Request({ block, index }: { block: RequestBlock; index: number }) {
  const target = useContext(QuestionContext);
  const name = target?.name ?? '';
  const onDone = target?.refresh;
  const card = (content: React.ReactNode, attrs?: Record<string, string>) => (
    <div data-chat-index={index} {...attrs}>
      {content}
    </div>
  );
  if ('userQuestion' in block) {
    const question = block.userQuestion.user_question;
    return card(<UserQuestionCard {...{ name, question, onDone }} />, {
      'data-question-id': question.id,
    });
  }
  if ('secretRequest' in block) {
    const request = block.secretRequest.secret_request;
    return card(<SecretRequestCard {...{ request, onDone }} />, {
      'data-secret-request-id': request.id,
    });
  }
  const { id, questions, result, dead } = block.question;
  const answerable = !!target?.answerable && result === null && !dead;
  return card(
    <QuestionForm {...{ name, id, questions, answerable }} answer={result} dead={!!dead} />,
  );
}
function showQuestion(event: React.MouseEvent<HTMLElement>, id: string) {
  event.preventDefault();
  event.currentTarget
    .closest('.flotilla-chat-column')
    ?.querySelector(`[data-question-id="${CSS.escape(id)}"]`)
    ?.scrollIntoView({ block: 'center' });
}

function AnswerBlock({ answer, ts }: { answer: ShownAnswer; ts: string }) {
  return (
    <Flex vertical align="flex-end" gap={2}>
      <Card
        size="small"
        style={{ maxWidth: '75%', minWidth: 0 }}
        title={
          <Flex gap={8} align="center">
            <MessageOutlined />
            <span>Answer</span>
            {answer.asked ? (
              <Typography.Link
                href={`#${answer.id}`}
                title="Show the question"
                onClick={(event) => showQuestion(event, answer.id)}
              >
                {answer.id}
              </Typography.Link>
            ) : (
              <span className="pk-text-secondary">{answer.id}</span>
            )}
            <Tag color="success">sent</Tag>
          </Flex>
        }
      >
        <Flex vertical gap={4}>
          <div
            className="pk-text-secondary pk-truncate"
            title={answer.line}
            style={{ fontSize: 'var(--ant-font-size-sm, 12px)' }}
          >
            {answer.line}
          </div>
          <div className={messageClass}>{answer.answer}</div>
        </Flex>
      </Card>
      <Time ts={ts} />
    </Flex>
  );
}

const sameItem = <T,>(a: T, b: T) => a === b || keepEqual(a, b) === a;

/** Reuse unchanged blocks across polls without serializing whole tool groups. */
function sameBlock(a: ChatBlockProps, b: ChatBlockProps) {
  if (a.hit !== b.hit || a.block.key !== b.block.key) return false;
  if (a.sessions !== b.sessions && 'item' in b.block) {
    const { item } = b.block;
    if (
      item.kind === 'message' ||
      ((item.kind === 'assistant' || item.kind === 'user') && item.text.includes('@'))
    )
      return false;
  }
  if (a.block === b.block) return true;
  const { block: left } = a;
  const { block: right } = b;
  if ('tools' in left)
    return (
      'tools' in right &&
      left.tools.length === right.tools.length &&
      left.tools.every((item, i) => sameItem(item, right.tools[i]))
    );
  if ('item' in left)
    return (
      'item' in right &&
      left.answer?.asked === right.answer?.asked &&
      sameItem(left.item, right.item)
    );
  if ('tools' in right || 'item' in right) return false;
  return sameItem(left, right);
}
export const ChatBlockView = React.memo(function GuardedChatBlock(props: ChatBlockProps) {
  const { block } = props;
  return (
    <ErrorBoundary what="This item" item={payload(block)} resetKey={block}>
      <ChatBlockContent {...props} />
    </ErrorBoundary>
  );
}, sameBlock);
type ChatBlockProps = { block: ChatBlock; sessions: ReadonlySet<string>; hit?: number | null };

function chatNote(
  item: Chat.ChatPeerItem | Chat.ChatAlertItem,
  index: number | undefined,
  label: React.ReactNode,
  sessions?: ReadonlySet<string>,
  quote?: ReturnType<typeof quoteProps>,
) {
  const alert = item.kind === 'alert';
  const details = alert
    ? [...new Set([item.level, item.state, item.status])]
    : [item.msg_kind, item.id];
  const modifier = alert ? 'flotilla-chat-alert' : quote?.attrs.className;
  const className = ['flotilla-chat-note', modifier].filter(Boolean).join(' ');
  return (
    <div data-chat-index={index} {...quote?.attrs} className={className}>
      <Flex gap={8} wrap align="baseline" className="flotilla-chat-meta pk-text-secondary">
        <span>{label}</span>
        {details.map((detail, i) => detail && <span key={i}>{detail}</span>)}
        <Time ts={item.ts} />
        {quote?.button}
      </Flex>
      {alert ? (
        <div className={messageClass}>{item.text}</div>
      ) : (
        <MarkdownText text={item.text} mentionSessions={sessions} />
      )}
    </div>
  );
}

function peerBubble(item: Chat.ChatPeerItem, { index, sessions, onQuote }: RenderContext) {
  const outgoing = item.direction === 'out';
  const peer = outgoing ? item.to : (item.from ?? 'unknown peer');
  const label = (
    <>
      {outgoing ? 'to' : 'from'} <SessionLink peek end={peer} sessions={sessions} />
    </>
  );
  if (item.msg_kind === 'ack') {
    return (
      <Flex justify="center" data-chat-index={index}>
        <span className="pk-text-secondary flotilla-chat-system flotilla-chat-ack pk-break">
          {label} · ack{item.id ? ` · ${item.id}` : ''}
          {item.re ? ` · acknowledged ${item.re}` : ''}
          {item.re_text ? ` (“${item.re_text}”)` : ''}
          {item.text.trim() ? `: ${item.text.trim()}` : ''} <Time ts={item.ts} />
        </span>
      </Flex>
    );
  }
  const source = !outgoing && index !== undefined ? peer : undefined;
  const quote = quoteProps(item.text, item.ts, index, source, onQuote);
  return chatNote(item, index, label, sessions, quote);
}
type RenderContext = Pick<ChatBlockProps, 'sessions' | 'hit'> &
  Pick<ChatActions, 'onQuote' | 'thinking'> & { index?: number };
type Item = Exclude<ChatItem, ToolItem>;
type ByKind = { [K in Item['kind']]: Extract<Item, { kind: K }> };
type Renderers = {
  [K in keyof ByKind]: (item: ByKind[K], context: RenderContext) => React.ReactNode;
};
function timestamped(ts: string, text: React.ReactNode, system = false) {
  const className = system ? 'pk-text-secondary flotilla-chat-system' : 'pk-text-secondary';
  return (
    <span className={className} title={formatTimestamp(ts) ?? undefined}>
      {text}
    </span>
  );
}
function DelegatePeek({ id }: { id: string }) {
  const owner = useContext(QuestionContext);
  return owner && <PeekButton name={owner.name} delegate={id} />;
}

const renderers: Renderers = {
  message: peerBubble,
  alert: (item, { index }) =>
    chatNote(
      item,
      index,
      <>
        <InfoCircleOutlined /> {item.alert ? `${item.alert} alert` : 'Alert'}
        {item.alert === 'delegate' && item.id && <DelegatePeek id={item.id} />}
      </>,
    ),
  compaction: (item) => <CompactionDivider item={item} />,
  thinking: (item, { index, hit, thinking }) => (
    <ThinkingBlock item={item} hit={hit != null} index={index!} mode={thinking} />
  ),
  turn: (item) => timestamped(item.ts, turnLine(item)),
  notice: ({ text, ts, from_driver }, { index }) =>
    from_driver !== undefined ? (
      <Divider plain>{timestamped(ts, text)}</Divider>
    ) : (
      <Flex justify="center" data-chat-index={index}>
        {timestamped(ts, text, true)}
      </Flex>
    ),
  user: (item, { sessions, index, onQuote }) => {
    const { text, paths } = splitImageLines(item.text);
    const { attrs, button } = quoteProps(text, item.ts, index, 'you', onQuote);
    return (
      <Flex vertical gap={4} {...attrs}>
        <Flex vertical align="flex-end" gap={2}>
          <div className="flotilla-chat-user">
            {promptBody({ text, paths }, sessions, index, item.images?.length)}
          </div>
          <Flex gap={8} align="center" justify="flex-end" className="flotilla-chat-meta">
            {button}
            <Time ts={item.ts} />
          </Flex>
        </Flex>
        {item.images?.length ? <ImageRow index={index!} images={item.images} end /> : null}
        <SentImages paths={paths} />
      </Flex>
    );
  },
  assistant: ({ text, ts }, { sessions, index, onQuote }) => {
    const { attrs, button } = quoteProps(text, ts, index, 'assistant', onQuote);
    return (
      <Flex vertical gap={2} {...attrs}>
        <CitationBody text={text} citingIndex={index} markdown mentionSessions={sessions} />
        <Flex gap={8} align="center" className="flotilla-chat-meta">
          <Time ts={ts} />
          {button}
        </Flex>
      </Flex>
    );
  },
};
function renderItem<K extends keyof ByKind>(item: ByKind[K] & { kind: K }, context: RenderContext) {
  return renderers[item.kind](item, context);
}
function ChatBlockContent({ block, sessions, hit = null }: ChatBlockProps) {
  const { onQuote, thinking } = useContext(ChatActionsContext) ?? {};
  const index = Number(block.key);
  if ('tools' in block) {
    const group = <ToolGroup tools={block.tools} first={index} hit={hit} />;
    const activities = block.tools[0].git_activity;
    if (!activities?.length) return group;
    return (
      <Flex vertical gap={6}>
        {group}
        {activities.map((activity) => (
          <GitActivityCard key={activity.id} activity={activity} compact />
        ))}
      </Flex>
    );
  }
  if (!('item' in block)) return <Request block={block} index={index} />;
  if (block.answer)
    return (
      <div data-chat-index={index}>
        <AnswerBlock answer={block.answer} ts={block.item.ts} />
      </div>
    );
  return renderItem(block.item, {
    thinking,
    sessions,
    hit,
    onQuote,
    index: Number.isNaN(index) ? undefined : index,
  });
}
