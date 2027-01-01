import { useAction } from '#board-ui';
import { Alert, Button, Drawer, Empty, Flex, Input, Spin, Tag } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { BOARD_POLL_MS, useBoard } from '../entities/sessions/board';
import { ContextBar, StateTag, StatusTag } from '../entities/sessions/cells';
import { loadChat, loadChatFrom, type ChatPage } from '../entities/sessions/chat';
import { ChatTime } from '../entities/sessions/ChatTime';
import { composerBlocker } from '../entities/sessions/chat/ChatComposer';
import {
  sendText,
  subagentChatPath,
  fetchSubagents,
  type SessionRow,
  type Subagent,
} from '../entities/sessions/model';
import { useSessionResource } from '../entities/sessions/useSessionResource';
import type { PeekTarget } from './Peek';
import { resolvedSessionPath } from './router';
import { openUrl } from './tabs';

function QuickMessage({ session, refresh }: { session: SessionRow; refresh: () => void }) {
  const { name, id } = session;
  const [text, setText] = useState('');
  const act = useAction();
  const key = `peek-send:${id ?? name}`;
  const pending = act.pending(key);
  const error = act.error(key);
  const disabled = pending || !text.trim();
  const clearErrorRef = useRef(act.clearError);
  clearErrorRef.current = act.clearError;
  useEffect(() => () => clearErrorRef.current(key), [key]);
  async function send() {
    if (disabled) return;
    const result = await act.run(key, (signal) => sendText(name, text, signal, id), {
      name: 'Send to',
      target: name,
      timeoutMs: 15000,
      inlineError: true,
      success: `Queued for ${name}`,
      refresh,
    });
    if (result.status === 'ok') setText('');
  }
  return (
    <Flex vertical gap={8}>
      {error && <Alert type="error" title={error} />}
      <Flex gap={8} align="end">
        <Input.TextArea
          aria-label="Quick message"
          placeholder={`Message ${name}`}
          autoSize={{ minRows: 1, maxRows: 5 }}
          value={text}
          disabled={pending}
          onChange={(event) => {
            act.clearError(key);
            setText(event.target.value);
          }}
          onPressEnter={(event) => {
            if (event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            void send();
          }}
        />
        <Button
          aria-label="Send"
          type="primary"
          loading={pending}
          disabled={disabled}
          onClick={send}
        >
          Send
        </Button>
      </Flex>
    </Flex>
  );
}

function DelegateDetails({ name, delegate }: { name: string; delegate: string }) {
  const { resource } = useSessionResource<Subagent[]>((signal) => fetchSubagents(name, signal), {
    intervalMs: BOARD_POLL_MS,
  });
  const run = resource.data?.find((row) => row.id === delegate);
  if (!run) return null;
  return (
    <>
      <Tag>{run.status ?? run.state}</Tag>
      {run.agent} {run.model}
      {run.context && <ContextBar context={run.context} inline />}
      {run.error && <Alert type="error" title={run.error} />}
    </>
  );
}

function RecentChat({ page }: { page: ChatPage }) {
  const messages = page.items
    .filter((item) => 'text' in item && item.kind !== 'thinking')
    .slice(-30);
  if (!messages.length) return <Empty description="No messages yet" />;
  return (
    <Flex vertical gap={16}>
      {messages.map((item, index) => (
        <div key={index} className="pk-break">
          <Flex gap={8} align="center" className="pk-text-secondary">
            {item.kind === 'user' ? 'You' : item.kind}
            <ChatTime ts={item.ts} />
          </Flex>
          <div className="flotilla-message-text">{item.text}</div>
        </div>
      ))}
    </Flex>
  );
}

export default function PeekDrawer({ name, delegate, close }: PeekTarget & { close: () => void }) {
  const { board } = useBoard();
  const sessions = board.data?.sessions;
  const session = sessions?.[name];
  const { resource: chat, polling } = useSessionResource<ChatPage>(
    (signal, previous) =>
      delegate
        ? loadChatFrom(subagentChatPath(name, delegate), previous, signal)
        : loadChat(name, previous, signal),
    { intervalMs: BOARD_POLL_MS, scope: session?.id ?? null },
  );
  function open() {
    close();
    openUrl(resolvedSessionPath(name, sessions, delegate ? 'agents' : 'chat', delegate), {
      fresh: true,
    });
  }
  const row = session && { ...session, name };
  return (
    <Drawer
      open
      title={
        <span className="pk-break">
          Peek {name}
          {delegate && ` / ${delegate}`}
        </span>
      }
      onClose={close}
      size="min(480px, 100vw)"
      zIndex={1100}
      extra={<Button onClick={open}>Open in tab</Button>}
      styles={{ body: { display: 'flex', flexDirection: 'column', gap: 16, overflow: 'hidden' } }}
      footer={
        !delegate &&
        row &&
        !composerBlocker(row) && <QuickMessage key={row.id} session={row} refresh={polling.hint} />
      }
    >
      <Flex align="center" gap={8} wrap className="pk-break">
        {delegate ? (
          <DelegateDetails name={name} delegate={delegate} />
        ) : session ? (
          <>
            {session.running ? (
              <StatusTag {...session} backgroundTasks={session.background_tasks} />
            ) : (
              <StateTag session={session} />
            )}
            {session.driver} {session.model}
            {session.context && <ContextBar context={session.context} inline />}
          </>
        ) : (
          'Session unavailable'
        )}
      </Flex>
      {chat.error && <Alert type="error" title={chat.error} />}
      <div style={{ display: 'flex', flexDirection: 'column-reverse', overflow: 'auto' }}>
        {chat.data ? <RecentChat page={chat.data} /> : !chat.error && <Spin />}
      </div>
    </Drawer>
  );
}
