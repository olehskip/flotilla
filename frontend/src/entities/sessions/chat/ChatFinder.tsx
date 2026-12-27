import { FieldTimeOutlined } from '@ant-design/icons';
import * as Ant from 'antd';
import * as Board from '#board-ui';
import React, { useEffect, useRef, useState } from 'react';
import { searchChat, type ChatMatch } from '../chat';
import type { ChatAway } from '../useSessionChat';
import { ThinkingControl } from '../ThinkingBlock';
import { useTouchTyping } from '../../../ui/useTouchTyping';

export const ChatFinder = React.memo(function ChatFinder(props: {
  name: string;
  onGo: (at: ChatAway) => void;
  thinking: boolean;
  sheet?: { onDone: () => void };
  focusKey?: number;
  onClose?: () => void;
}) {
  const { name, onGo: go, thinking, sheet, focusKey, onClose } = props;
  const onGo = (at: ChatAway) => {
    go(at);
    sheet?.onDone();
  };
  const matches = Board.useResource<ChatMatch[]>();
  const wide = !!Ant.Grid.useBreakpoint().lg;
  const [search, setSearch] = useState('');
  const [listed, setListed] = useState(false);
  const [jumpAt, setJumpAt] = useState('');
  const searchInput = useRef<React.ComponentRef<typeof Ant.Input.Search>>(null);
  useEffect(() => {
    if (focusKey) searchInput.current?.focus();
  }, [focusKey]);
  const touch = useTouchTyping();
  const closeKeyboard = () => {
    if (touch && document.activeElement instanceof HTMLElement) document.activeElement.blur();
  };
  const find = (text: string) => {
    const query = text.trim();
    setListed(!!query);
    if (query) void matches.load((signal) => searchChat(name, query, signal));
  };
  const width = (desktop: number) => ({ width: sheet ? '100%' : desktop });
  const count = matches.data?.length ?? 0;
  return (
    <Ant.Flex vertical gap={8} className={sheet ? 'flotilla-finder-sheet' : undefined}>
      <Ant.Flex gap={8} wrap align="center">
        <Ant.Input.Search
          ref={searchInput}
          onKeyDown={(event) => {
            if (event.key === 'Escape' && !event.nativeEvent.isComposing && !search) {
              onClose?.();
            }
          }}
          aria-label={`Search the chat of ${name}`}
          placeholder="Search the whole chat"
          allowClear
          value={search}
          loading={matches.loading}
          onChange={(event) => {
            setSearch(event.target.value);
            if (!event.target.value) setListed(false);
          }}
          onSearch={(text, _event, info) => {
            if (info?.source === 'input') closeKeyboard();
            find(text);
          }}
          style={width(280)}
        />
        <Ant.Flex gap={4} align="center" style={sheet ? { width: '100%' } : undefined}>
          <Ant.Input
            type="datetime-local"
            aria-label="Jump to a date and time"
            value={jumpAt}
            onChange={(event) => setJumpAt(event.target.value)}
            style={width(210)}
          />
          <Ant.Button
            icon={<FieldTimeOutlined />}
            disabled={!jumpAt}
            onClick={() => {
              closeKeyboard();
              onGo({ since: new Date(jumpAt).toISOString() });
            }}
          >
            Jump
          </Ant.Button>
        </Ant.Flex>
        {thinking && <ThinkingControl />}
      </Ant.Flex>
      {listed && (
        <div className="flotilla-chat-matches">
          <Board.ResourceStatus resource={matches} onRetry={() => find(search)} what="search" />
          {matches.data && (
            <Ant.Flex vertical gap={2}>
              <Ant.Flex justify="space-between" align="center">
                <span className="pk-text-secondary">
                  {count === 1 ? '1 match' : `${count} matches`}
                  {count >= 200 && ', the newest 200'}
                </span>
                <Ant.Button size="small" type="text" onClick={() => setListed(false)}>
                  Close
                </Ant.Button>
              </Ant.Flex>
              {matches.data.map((match) => (
                <Ant.Button
                  key={match.index}
                  type="text"
                  className="flotilla-chat-match"
                  onClick={() => {
                    // On a narrow screen the list would cover the chat it jumps in.
                    if (!wide) setListed(false);
                    onGo({ around: match.index });
                  }}
                >
                  <span className="pk-text-secondary">{Board.formatTimestamp(match.ts)}</span>
                  <Ant.Tag>{match.kind}</Ant.Tag>
                  <span className="pk-truncate">{match.snippet}</span>
                </Ant.Button>
              ))}
            </Ant.Flex>
          )}
        </div>
      )}
    </Ant.Flex>
  );
});
