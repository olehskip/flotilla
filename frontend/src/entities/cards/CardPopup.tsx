import { details } from '../messages/details';
import type { ReactNode } from 'react';
import { snapshotReload } from '../../ui/board/popups';
import { Empty, Flex, Tag } from 'antd';
import * as Board from '#board-ui';
import { MessagesTable } from '../messages/MessagesTable';
import type { MessageRow } from '../messages/model';
import { useBoard } from '../sessions/board';
import { Link, sessionPath } from '../../app/router';
import { SessionLink } from '../sessions/SessionLink';
import { fetchCardThread, fetchCards, type CardState, type TaskCard } from './model';
type CardTab = 'general' | 'thread';
export const CARD_STATE_COLORS: Record<CardState, string> = {
  open: 'default',
  assigned: 'processing',
  doing: 'processing',
  blocked: 'error',
  done: 'success',
};
export const cardKind = Board.defineEntityKind<string, CardTab>({
  kind: 'card',
  identity: (id) => [id],
  label: (id) => `Card ${id}`,
  tabs: ['general', 'thread'],
  component: CardPopup,
});
export function cardOwner(owner: TaskCard['owner']) {
  return owner ? (
    <Link to={sessionPath(owner)}>{owner}</Link>
  ) : (
    <Board.EmptyValue>none</Board.EmptyValue>
  );
}

function cardDetails({ title, owner, by, spec, messages }: TaskCard, state: ReactNode) {
  return details({
    Title: title,
    State: state,
    Owner: cardOwner(owner),
    'Added by': by,
    Spec: spec ? <span className="pk-mono pk-break">{spec}</span> : null,
    Messages: messages.length,
  });
}
function CardPopup({ id, popup }: Board.EntityPopupProps<string, CardTab>) {
  const cards = Board.useResource<TaskCard[]>();
  const thread = Board.useResource<MessageRow[]>();
  const { board } = useBoard();
  const sessions = new Set(Object.keys(board.data?.sessions ?? {}));
  const findCard = (items: TaskCard[]) => items.find((item) => item.id === id);
  const loadCards = () => cards.load(fetchCards);
  const loadThread = () =>
    thread.load(async (signal) => {
      const card = findCard(await fetchCards(signal));
      if (!card) throw new Error(`no card ${id}`);
      return fetchCardThread(card, signal);
    });
  Board.useActivation(popup, (tab, reason) => {
    const refresh = reason !== 'promote' && reason !== 'return';
    if (refresh || cards.interrupted) void loadCards();
    if (tab === 'thread' && (refresh || thread.interrupted)) void loadThread();
  });
  const card = cards.data && findCard(cards.data);
  const status = card && <Tag color={CARD_STATE_COLORS[card.state]}>{card.state}</Tag>;
  const label = cardKind.label(id);
  const general = (
    <Flex vertical gap={16}>
      <Board.ResourceStatus resource={cards} onRetry={loadCards} what={`card ${id}`} />
      {cards.data && !card && <Empty description={`No card ${id}`} />}
      {card && cardDetails(card, status)}
    </Flex>
  );
  const messages = (
    <MessagesTable
      title={`Messages of card ${id}`}
      headingLevel={3}
      card={false}
      messages={thread}
      renderEnd={(end) => <SessionLink end={end} sessions={sessions} />}
      onRefresh={loadThread}
      extra={snapshotReload(thread, `Thread of card ${id}`, loadThread, 'Reload thread')}
      status={<Board.ResourceStatus resource={thread} onRetry={loadThread} what="thread" />}
    />
  );
  return (
    <Board.EntityPopup
      popup={popup}
      title={card ? `${label}: ${card.title}` : label}
      status={status}
      tabBarExtra={snapshotReload(cards, label, loadCards, 'Refresh card', true)}
      tabs={[
        { key: 'general', label: 'General', children: general },
        { key: 'thread', label: 'Thread', children: messages },
      ]}
    />
  );
}
