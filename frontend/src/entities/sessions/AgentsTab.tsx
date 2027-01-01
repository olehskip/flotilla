import { useSessionResource, useRefresh } from './useSessionResource';
import { PeekButton } from '../../app/Peek';
import { DelegateInspector } from './PromptInspector';
import { ArrowLeftOutlined, PlusOutlined, StopOutlined } from '@ant-design/icons';
import { Button, Flex, Table, Tag, Tooltip, Typography } from 'antd';
import { useComposerInput } from './chat/ChatComposer';
import type { ColumnsType } from 'antd/es/table';
import * as Board from '#board-ui';
import React, { useEffect, useRef, useState } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { useBoard } from './board';
import { ActivityCell, ContextBar, Cost, tokenCount } from './cells';
import { column as tableColumn } from '../../ui/ResourceTable';
import { PendingBubble, useSendWindow } from './chat/PendingList';
import { useResourceTable } from './sessionCells';
import { ChatImagesProvider } from './ChatImages';
import { useChatNavigation, type ComposerHandle } from './ChatTab';
import { ComposerBox } from './ComposerBox';
import { NewChildAgentDialog } from './NewChildAgentDialog';
import { loadChatFrom, type ChatPage } from './chat';
import { formatElapsed } from './format';
import * as Model from './model';
import type { SessionRow, Subagent } from './model';
import { useNarrow } from '../../ui/useNarrow';

export const SUBAGENTS_POLL_MS = 3000;

const COLORS = {
  running: 'processing',
  finished: 'success',
  done: 'success',
  stopped: 'default',
  failed: 'error',
  timeout: 'error',
};

const MATCH_SKEW_MS = 15_000;
export const agentSendKey = (name: string, id: string) => `agent-send:${name}:${id}`;
export const stopAgentKey = (name: string, id: string) => `stop-agent:${name}:${id}`;

function stateTag({ status, state }: Subagent) {
  const shown = status ?? state;
  return <Tag color={COLORS[shown] ?? 'default'}>{shown}</Tag>;
}

function tokens({ tokens }: Subagent) {
  return tokenCount(tokens);
}

function cost({ kind, agent, model, cost_usd }: Subagent) {
  const flatRate =
    kind === 'delegate' ? agent === 'antigravity' || agent == null : !!model?.startsWith('gemini-');
  return <Cost usd={cost_usd} flatRate={flatRate} />;
}

function latestStep({ latest, steps, activity }: Subagent) {
  if (!latest) return <ActivityCell activity={activity} />;
  const label = latest.kind === 'tool' ? '' : `${latest.kind}: `;
  const hover = `${steps ?? 0} steps so far${latest.ts ? `, newest at ${latest.ts}` : ''}`;
  const title = `${latest.text}\n${hover}`;
  return (
    <span className="pk-text-secondary pk-truncate" style={{ maxWidth: 480 }} title={title}>
      {label}
      {latest.text}
    </span>
  );
}

const timeOf = (ts: string | null) => (ts ? Date.parse(ts) : 0);

type TabProps = {
  session: SessionRow;
  agent: string | null;
  onAgent: (id: string | null) => void;
  onCreatedChild?: (childName: string) => void;
  active: boolean;
  chatPollMs: number;
  sessions: ReadonlySet<string>;
};

type TableProps = Pick<TabProps, 'onAgent'> & {
  name: string;
  agents: ReturnType<typeof useAgentResource<Subagent[]>>;
  onNewChild?: () => void;
};

function AgentsTable({ name, agents, onAgent, onNewChild }: TableProps) {
  const { data } = agents;
  const narrow = useNarrow();
  const now = Board.useNow(30_000);
  const rows = data ?? [];
  const title = `Subagents of ${name}`;
  const noun = 'subagents';
  const empty = 'No subagents yet: they show here once the session starts one.';
  const tableProps = useResourceTable(agents, noun, empty);
  type Column = ColumnsType<Subagent>[number];
  const unknown = <Board.EmptyValue>unknown</Board.EmptyValue>;
  const timeColumn = (key: 'started' | 'updated', title: string): Column => ({
    key,
    title,
    sortDirections: ['descend', 'ascend', 'descend'],
    sorter: (a, b) => timeOf(a[key]) - timeOf(b[key]),
    render: (_, row) =>
      row[key] ? `${formatElapsed((now - timeOf(row[key])) / 1000)} ago` : unknown,
  });
  const column = tableColumn<Subagent>;
  const columns: ColumnsType<Subagent> = [
    column(
      'type',
      'Type',
      ({ type, access, kind, id }) => (
        <Flex gap={4} align="center" wrap>
          {type ? <Tag>{type}</Tag> : unknown}
          {access && <Tag>{access}</Tag>}
          {kind === 'delegate' && <PeekButton name={name} delegate={id} />}
        </Flex>
      ),
      narrow ? undefined : 'left',
    ),
    column('description', 'Description', ({ description }) => (
      <div className="pk-truncate" style={{ maxWidth: 360 }} title={description}>
        {description || <Board.EmptyValue />}
      </div>
    )),
    column('state', 'State', (row) => (
      <Flex gap={4} align="center" wrap={false}>
        {stateTag(row)}
        {row.error && row.status !== 'timeout' && (
          <Tooltip title={row.error}>
            <Tag color="error">error</Tag>
          </Tooltip>
        )}
      </Flex>
    )),
    column('activity', 'Activity', ({ state, activity }) =>
      state === 'running' ? <ActivityCell activity={activity} /> : <Board.EmptyValue />,
    ),
    { ...timeColumn('started', 'Started'), defaultSortOrder: 'descend' },
    timeColumn('updated', 'Last write'),
    column('tokens', 'Tokens', tokens, 'right'),
    column('cost', 'Cost', cost, 'right'),
  ];
  return (
    <Board.TableSection
      title={title}
      headingLevel={3}
      card={false}
      count={data ? { shown: rows.length, noun } : undefined}
      extra={
        <Flex gap={8} align="center" wrap>
          {agents.live(title)}
          {onNewChild && (
            <Button size="small" type="primary" icon={<PlusOutlined />} onClick={onNewChild}>
              New agent
            </Button>
          )}
        </Flex>
      }
    >
      <Table<Subagent>
        {...tableProps}
        rowKey="id"
        columns={columns}
        dataSource={rows}
        onRow={(row) => ({ onClick: () => onAgent(row.id), className: 'flotilla-row-link' })}
      />
    </Board.TableSection>
  );
}

function useAgentResource<T>(
  enabled: boolean,
  intervalMs: number,
  load: (signal: AbortSignal, previous: T | null) => Promise<T>,
) {
  const { resource, polling } = useSessionResource(load, { enabled, intervalMs, timeoutMs: 10000 });
  const refresh = useRefresh(polling);
  const statusProps = { resource, intervalMs };
  const onRetry = polling.refresh;
  return {
    ...resource,
    refresh,
    onRetry,
    live: (what: string) => <Board.LiveStatus mode="polling" {...statusProps} what={what} />,
    status: (what: string) => <Board.ResourceStatus {...statusProps} {...{ onRetry, what }} />,
  };
}

type Page = Pick<ChatPage, 'items' | 'from'>;

// Match sent messages to user entries once, in order, within the visible tail.
function AgentSends({ name, agent, items, from }: Page & { name: string; agent: Subagent }) {
  const { sends, kind } = agent;
  const { cutoff, expiry } = useSendWindow(items, sends, from);
  let cursor = 0;
  const users = kind === 'delegate' ? items.filter((item) => item.kind === 'user') : [];
  return sends
    .filter((send) => {
      if (send.state !== 'sent') return true;
      const sent = timeOf(send.sent_ts);
      if (send.sent_ts && (Number.isNaN(sent) || sent < expiry || (from > 0 && sent < cutoff)))
        return false;
      if (kind !== 'delegate') return true;
      const earliest = Date.parse(send.ts) - MATCH_SKEW_MS;
      const index = users.findIndex(
        (item, i) =>
          i >= cursor && Date.parse(item.ts) >= earliest && item.text.trim() === send.text.trim(),
      );
      if (index < 0) return true;
      cursor = index + 1;
      return false;
    })
    .map((entry) => <PendingBubble key={entry.id} entry={entry} name={name} />);
}

type AgentProps = { session: SessionRow; id: string; agent: Subagent | undefined };
type Refresh = () => Promise<unknown>;
type ComposerProps = AgentProps & {
  label: string;
  refresh: Refresh;
  handleRef: React.RefObject<ComposerHandle | null>;
};

function AgentComposer({ session, id, agent, label, refresh, handleRef }: ComposerProps) {
  const { name } = session;
  const [text, setText] = useState('');
  const isDelegate = agent?.kind === 'delegate';
  const blocker = !session.running ? `${name} is not running` : null;
  const finished = !!agent && agent.state !== 'running';

  const { act, touch, narrow, input, textBox, selectionRef, beginSend, error } = useComposerInput(
    agentSendKey(name, id),
    handleRef,
    blocker,
    text,
    setText,
  );
  useEffect(() => {
    selectionRef.current = null;
  }, [name, id, selectionRef]);
  const submit = async () => {
    if (!text.trim() || blocker) return;
    const key = beginSend();
    setText('');
    const outcome = await act.run(key, (signal) => Model.sendToSubagent(name, id, text, signal), {
      name: 'Send to the agent of',
      target: name,
      timeoutMs: 15_000,
      success: ({ state, via }) => {
        const queued = `Queued for ${label}`;
        if (isDelegate) return state === 'queued' ? queued : `Sent follow-up to ${label}`;
        if (via === 'hook' && state !== 'forwarded')
          return state === 'sent' ? `Sent to ${label}` : queued;
        return `Sent to ${name} for ${label}; ${name} passes it on`;
      },
      refresh,
      inlineError: true,
    });
    if (outcome.status !== 'ok') setText((current) => current || text);
  };

  const hint = touch || narrow ? '' : ': Enter sends, Shift+Enter starts a new line';
  const onKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing || touch) return;
    event.preventDefault();
    void submit();
  };

  return (
    <div className="flotilla-chat-column flotilla-chat-composer">
      <span className="pk-text-secondary">
        {blocker
          ? `${blocker}: the text box is off.`
          : finished
            ? isDelegate
              ? 'Finished: your message continues this delegate run directly.'
              : `Finished: the message resumes it through ${name}.`
            : isDelegate
              ? 'Queued for this delegate: reaches it during this turn when possible, or as its next turn.'
              : 'The text reaches this agent word for word at its next tool call, or when it tries to finish.'}
      </span>
      <ComposerBox
        input={{
          'aria-label': `Text for the agent ${label}`,
          placeholder: blocker ?? `Type to the agent${hint}`,
          ...input,
          onKeyDown,
        }}
        inputRef={textBox}
        sendLabel={`Send to the agent ${label}`}
        canSend={!blocker && !!text.trim()}
        onSend={() => void submit()}
      />
      {error && <Typography.Text type="danger">{error}</Typography.Text>}
    </div>
  );
}

type ChatProps = AgentProps &
  Omit<TabProps, 'agent' | 'onCreatedChild'> & { refreshAgents: Refresh };

function AgentChat(props: ChatProps) {
  const { session, id, agent, active, chatPollMs, sessions, onAgent, refreshAgents } = props;
  const { name } = session;
  const confirm = Board.useConfirmAction();
  const chat = useAgentResource<ChatPage>(active, chatPollMs, (signal, previous) =>
    loadChatFrom(Model.subagentChatPath(name, id), previous, signal),
  );
  const label = [agent?.type, agent?.description].filter(Boolean).join(': ') || id;
  const canControl = agent?.kind === 'delegate' || Model.can(session, 'subagents');
  const blocker = !session.running
    ? `${name} is not running`
    : agent && agent.state !== 'running'
      ? 'the agent is not running'
      : null;
  const key = stopAgentKey(name, id);
  const pending = confirm.pending(key);
  const canQuote = session.running && canControl;
  const { composerHandle, images, renderFrame } = useChatNavigation(
    session,
    chat.data,
    sessions,
    canQuote,
  );
  const { items, from } = images;
  const refresh = () => Promise.all([chat.refresh(), refreshAgents()]);
  const stopEffect =
    agent?.kind !== 'delegate' && !Model.can(session, 'interrupt_subagent')
      ? `The agent will stop at its next hook. Its current tool call can finish. ${name} and the other agents keep running.`
      : `flotilla asks the runner of ${name} to stop this agent's task. Its current tool call is cut off and it does no more work; what it wrote stays in its transcript, and ${name} gets the task's end as its result.`;
  const stop = () =>
    confirm.run({
      key,
      title: `Stop the agent ${label}?`,
      effect: <p>{stopEffect}</p>,
      okText: 'Stop agent',
      name: 'Stop agent',
      target: label,
      danger: true,
      action: (signal) => Model.stopSubagent(name, id, signal),
      timeoutMs: 15_000,
      success: (reply) => reply.message,
      refresh,
    });

  return (
    <div className="flotilla-chat">
      <Flex gap={8} align="center" wrap>
        <Button type="link" icon={<ArrowLeftOutlined />} onClick={() => onAgent(null)}>
          Agents
        </Button>
        {agent?.type && <Tag>{agent.type}</Tag>}
        {active && agent?.kind === 'delegate' && (
          <DelegateInspector key={name + '/' + id} name={name} id={id} />
        )}
        {agent?.access && <Tag>{agent.access}</Tag>}
        <strong className="pk-truncate" style={{ maxWidth: 480 }} title={agent?.description}>
          {agent?.description || id}
        </strong>
        {agent && stateTag(agent)}
        {agent?.state === 'running' && latestStep(agent)}
        {agent && (
          <span className="pk-text-secondary">
            {tokens(agent)} tokens · {cost(agent)}
            {agent.context && (
              <>
                {' '}
                · <ContextBar context={agent.context} inline />
              </>
            )}
          </span>
        )}
        {agent?.error && <Typography.Text type="danger">{agent.error}</Typography.Text>}
        <Flex gap={8} align="center" style={{ marginLeft: 'auto' }}>
          {chat.live(`Conversation of the agent ${label}`)}
          {canControl && (
            <HoverTooltip title={blocker}>
              <Button
                danger
                icon={<StopOutlined />}
                disabled={!!blocker && !pending}
                loading={pending}
                onClick={() => void stop()}
              >
                Stop agent
              </Button>
            </HoverTooltip>
          )}
        </Flex>
      </Flex>
      {chat.status("the agent's conversation")}
      <ChatImagesProvider {...images} subagent={id}>
        {renderFrame(
          { name, answerable: false, refresh },
          {
            before: chat.data && items.length === 0 && (
              <span className="pk-text-secondary">No conversation in this agent yet.</span>
            ),
            after: agent && <AgentSends {...{ name, agent, items, from }} />,
          },
        )}
      </ChatImagesProvider>
      {canControl ? (
        <AgentComposer {...{ session, id, agent, label, refresh }} handleRef={composerHandle} />
      ) : (
        agent && (
          <div className="flotilla-chat-column flotilla-chat-composer">
            <span className="pk-text-secondary">
              Read-only: this driver does not support messaging or stopping native subagents.
            </span>
          </div>
        )
      )}
    </div>
  );
}

export function AgentsTab({ agent, onCreatedChild, ...props }: TabProps) {
  const { session, active, onAgent } = props;
  const { name } = session;
  const { refresh: refreshBoard } = useBoard();
  const [newChildOpen, setNewChildOpen] = useState(false);
  const agents = useAgentResource<Subagent[]>(active, SUBAGENTS_POLL_MS, (signal) =>
    Model.fetchSubagents(name, signal),
  );
  const { refresh: refreshAgents, onRetry } = agents;
  const selected = agents.data?.find((item) => item.id === agent);
  const refreshedMissingRef = useRef<string | null>(null);
  const missing = active && agent !== null && !!agents.data && !selected;
  useEffect(() => {
    if (missing && refreshedMissingRef.current !== agent) onRetry();
    refreshedMissingRef.current = missing ? agent : null;
  }, [missing, agent, onRetry]);
  const onNewChild = session.parent ? undefined : () => setNewChildOpen(true);
  const refreshAll = () => Promise.all([refreshAgents(), refreshBoard()]);
  return (
    <>
      {agents.status('the subagents')}
      {agent !== null ? (
        <AgentChat key={agent} {...props} id={agent} {...{ agent: selected, refreshAgents }} />
      ) : (
        <>
          <AgentsTable {...{ name, agents, onAgent, onNewChild }} />
          <NewChildAgentDialog
            session={session}
            open={newChildOpen}
            onClose={() => setNewChildOpen(false)}
            refresh={refreshAll}
            onCreatedChild={onCreatedChild}
          />
        </>
      )}
    </>
  );
}
