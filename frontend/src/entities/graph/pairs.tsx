import { useAction, type useConfirmAction } from '#board-ui';
import { Button, Flex, Select, Switch } from 'antd';
import { useState } from 'react';
import { useOptionalBoard } from '../sessions/board';
import { EVERYONE, addPair, pairLabel, removePair, setPairManages, type Pair } from './model';

type Confirm = ReturnType<typeof useConfirmAction>;
type Refresh = () => Promise<unknown>;

const PICK_WIDTH = 180;

export const addPairKey = ([one, other]: Pair) => `add-pair:${one}|${other}`;
export const removePairKey = ([one, other]: Pair) => `remove-pair:${one}|${other}`;

/** The choices of a pair end: the board's sessions, then `everyone (*)`. */
export const partyOptions = (sessions: string[]) => [
  ...sessions.map((name) => ({ value: name, label: name })),
  { value: EVERYONE, label: 'everyone (*)' },
];

/** Edit management rights on a pair with a manager endpoint. */
export function ManagePair({ pair, refresh }: { pair: Pair; refresh: Refresh }) {
  const board = useOptionalBoard()?.board;
  const act = useAction();
  const [a, b, flags] = pair;
  const sessions = board?.data?.sessions;
  if (sessions?.[a]?.role !== 'manager' && sessions?.[b]?.role !== 'manager') return null;
  const key = `manage-pair:${a}|${b}`;
  return (
    <Flex align="center" gap={4}>
      <span>Manages</span>
      <Switch
        size="small"
        aria-label="Manages"
        checked={flags?.manages ?? true}
        loading={act.pending(key)}
        onChange={(manages) =>
          void act.run(key, (signal) => setPairManages(pair, manages, signal), {
            name: 'Change Manages',
            success: null,
            target: pairLabel(pair),
            refresh,
          })
        }
      />
    </Flex>
  );
}

/** Remove a graph.json pair, confirmed; both ends are alerted. */
export function confirmRemovePair(
  confirm: Confirm,
  pair: Pair,
  refresh: Refresh,
  dismissSignal?: AbortSignal,
) {
  const label = pairLabel(pair);
  return confirm.run({
    key: removePairKey(pair),
    title: `Remove pair ${label}?`,
    effect: (
      <p>
        graph.json loses the pair {label}: messages it allowed are refused from now on, unless
        another pair still allows them. Both ends are alerted. A session&apos;s prompt file lists
        its peers anew on its next reload. Adding the pair again undoes it.
      </p>
    ),
    okText: 'Remove pair',
    name: 'Remove pair',
    target: label,
    danger: true,
    dismissSignal,
    action: (signal) => removePair(pair, signal),
    timeoutMs: 15_000,
    success: `Removed pair ${label}`,
    refresh,
  });
}

/** Add a graph.json pair after confirmation (used by drag-to-pair); both ends are alerted. */
export function confirmAddPair(confirm: Confirm, pair: Pair, refresh: Refresh) {
  const label = pairLabel(pair);
  return confirm.run({
    key: addPairKey(pair),
    title: `Allow ${label}?`,
    effect: (
      <p>
        graph.json gains the pair {label}, letting both sessions message each other right away. Both
        ends are alerted. A session&apos;s prompt file lists its peers anew on its next reload.
      </p>
    ),
    okText: 'Allow pair',
    name: 'Allow pair',
    target: label,
    action: (signal) => addPair(pair, signal),
    timeoutMs: 15_000,
    success: `Allowed pair ${label}`,
    refresh,
  });
}

/**
 * Two pair ends and Add, or one end and Add when `fixed` is the other: adds the graph.json pair;
 * a refusal shows as an action error.
 */
export function AddPairRow({
  sessions,
  fixed,
  refresh,
  disabled = false,
  fullWidth = false,
}: {
  sessions: string[];
  fixed?: string;
  refresh: Refresh;
  disabled?: boolean;
  fullWidth?: boolean;
}) {
  const board = useOptionalBoard()?.board.data;
  const act = useAction();
  const [first, setFirst] = useState<string | null>(null);
  const [second, setSecond] = useState<string | null>(null);
  const one = fixed ?? first;
  const pair: Pair | null = one && second ? [one, second] : null;
  const options = partyOptions(sessions.filter((name) => !board?.sessions[name]?.isolated));
  const picker = {
    placeholder: 'session',
    showSearch: true,
    disabled,
    options,
    style: { width: PICK_WIDTH },
  };
  const add = async () => {
    if (!pair || disabled) return;
    const label = pairLabel(pair);
    const outcome = await act.run(addPairKey(pair), (signal) => addPair(pair, signal), {
      name: 'Add pair',
      target: label,
      timeoutMs: 15_000,
      success: (reply) => (reply.added ? `Added pair ${label}` : `graph.json already has ${label}`),
      refresh,
    });
    if (outcome.status === 'ok') {
      setFirst(null);
      setSecond(null);
    }
  };
  return (
    <Flex gap={8} wrap={!fullWidth} align="center">
      {fixed === undefined && (
        <Select<string>
          aria-label="First end of the pair"
          {...picker}
          value={first}
          onChange={setFirst}
        />
      )}
      {fixed === undefined && <span aria-hidden>↔</span>}
      <Select<string>
        aria-label={fixed === undefined ? 'Second end of the pair' : `Pair ${fixed} with`}
        {...picker}
        style={fullWidth ? { flex: 1, minWidth: 0 } : picker.style}
        value={second}
        options={fixed === undefined ? options : options.filter((option) => option.value !== fixed)}
        onChange={setSecond}
      />
      <Button
        disabled={disabled || !pair}
        loading={pair !== null && act.pending(addPairKey(pair))}
        onClick={() => void add()}
      >
        Add
      </Button>
    </Flex>
  );
}
