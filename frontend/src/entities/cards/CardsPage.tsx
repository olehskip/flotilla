import { pageStatus } from '../messages/pageStatus';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { modalLock } from '../sessions/operations';
import { PlusOutlined } from '@ant-design/icons';
import { Button, Card, Empty, Flex, Input, Modal, Tag, Typography } from 'antd';
import * as Board from '#board-ui';
import { useState } from 'react';
import { CARD_STATE_COLORS, cardKind, cardOwner } from './CardPopup';
import { CARD_STATES, addCard, fetchCards, type TaskCard } from './model';
import { usePageActive } from '../../app/tabs';
function cardItem({ id, title, owner, messages }: TaskCard) {
  const count = messages.length;
  return (
    <Card key={id} size="small">
      <Flex vertical gap={4}>
        <Board.EntityLink to={cardKind.ref(id)}>
          <span className="pk-mono">{id}</span> {title}
        </Board.EntityLink>
        <span className="pk-text-secondary">Owner: {cardOwner(owner)}</span>
        <Board.EntityLink to={cardKind.ref(id, { tab: 'thread' })}>
          {count === 1 ? '1 message' : `${count} messages`}
        </Board.EntityLink>
      </Flex>
    </Card>
  );
}

export function CardsPage() {
  const [adding, setAdding] = useState(false);
  const intervalMs = 3000;
  const { resource: cards, polling } = useSessionResource(fetchCards, {
    intervalMs,
    timeoutMs: 10_000,
    enabled: usePageActive(),
  });
  const refresh = useRefresh(polling);
  const add = (
    <Button type="primary" icon={<PlusOutlined />} onClick={() => setAdding(true)}>
      Add card
    </Button>
  );
  const { heading, status } = pageStatus(
    'Cards',
    { resource: cards, intervalMs },
    polling,
    undefined,
    add,
  );
  const loading = cards.loading && !cards.data;
  const style = { flex: '1 1 200px', minWidth: 200 };
  const columns = CARD_STATES.map((state) => {
    const column = cards.data?.filter((card) => card.state === state) ?? [];
    const title = (
      <Flex gap={8} align="center">
        <Tag color={CARD_STATE_COLORS[state]}>{state}</Tag>
        <span className="pk-text-secondary">{column.length}</span>
      </Flex>
    );
    return (
      <Card key={state} size="small" loading={loading} style={style} title={title}>
        <Flex vertical gap={8}>
          {column.length ? column.map(cardItem) : <Board.EmptyValue>no cards</Board.EmptyValue>}
        </Flex>
      </Card>
    );
  });
  return (
    <>
      {heading}
      {status}
      {cards.data?.length === 0 ? (
        <Empty description="No cards yet: add one here, or let the manager add them with flotilla card add." />
      ) : (
        <Flex gap={12} align="flex-start" wrap>
          {columns}
        </Flex>
      )}
      <AddCardDialog open={adding} onClose={() => setAdding(false)} refresh={refresh} />
    </>
  );
}
type DialogProps = { open: boolean; onClose: () => void; refresh: () => Promise<unknown> };
function AddCardDialog({ open, onClose, refresh }: DialogProps) {
  const act = Board.useAction();
  const key = 'add-card';
  const [title, setTitle] = useState('');
  const [spec, setSpec] = useState('');
  const target = title.trim();
  const pending = act.pending(key);
  const error = act.error(key);
  async function submit() {
    if (!target) return;
    const save = (signal: AbortSignal) => addCard(target, spec.trim(), signal);
    const outcome = await act.run(key, save, {
      name: 'Add card',
      target,
      timeoutMs: 15_000,
      success: (reply) => `Added card ${reply.id}`,
      refresh,
      inlineError: true,
    });
    if (outcome.status === 'ok') onClose();
  }
  function changeTitle(value: string) {
    setTitle(value);
    act.clearError(key);
  }
  type Change = (value: string) => void;
  function input(label: string, value: string, change: Change, placeholder = label) {
    const props = { 'aria-label': label, value, placeholder, onPressEnter: submit };
    return <Input {...props} onChange={(event) => change(event.target.value)} />;
  }
  return (
    <Modal
      title="Add card"
      open={open}
      onCancel={onClose}
      onOk={submit}
      okText="Add card"
      okButtonProps={{ disabled: !target }}
      confirmLoading={pending}
      {...modalLock(pending)}
      afterOpenChange={(visible) => {
        if (visible) return;
        changeTitle('');
        setSpec('');
      }}
      destroyOnHidden
    >
      <Flex vertical gap={8}>
        <p>The card starts open with no owner; a task message with --card assigns it.</p>
        {input('Title', title, changeTitle)}
        {input('Spec path', spec, setSpec, 'Spec path (optional)')}
        {error && <Typography.Text type="danger">{error}</Typography.Text>}
      </Flex>
    </Modal>
  );
}
