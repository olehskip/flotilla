import { TagsOutlined } from '@ant-design/icons';
import { Button, Flex, Popover, Select, Tag, Typography } from 'antd';
import { EmptyValue, useAction } from '#board-ui';
import { useState } from 'react';
import { flagsKey, saveFlags } from './operations';

/** The flag rule of the server (spec F1); used to drop bad flags from the URL. */
const FLAG_RULE = /^[a-z0-9][a-z0-9_-]{0,23}$/;

export const isFlag = (value: string) => FLAG_RULE.test(value);

const FLAG_COLORS = [
  'red',
  'orange',
  'gold',
  'green',
  'cyan',
  'blue',
  'purple',
  'magenta',
  'volcano',
  'lime',
] as const;

/** The tag colour of a flag: the same text always gets the same colour (spec F3). */
export function flagColor(flag: string): string {
  let hash = 2166136261;
  for (const char of flag) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619) >>> 0;
  return FLAG_COLORS[hash % FLAG_COLORS.length];
}

/** Every flag used on the board, sorted, for the pickers. */
export function usedFlags(rows: { flags: string[] }[]): string[] {
  return [...new Set(rows.flatMap((row) => row.flags))].sort();
}

/** The sort key of the Flags column: the sorted flags joined, or null without flags (spec F3). */
export function flagsSortKey(flags: string[]): string | null {
  return flags.length ? [...flags].sort().join(' ') : null;
}

export function FlagTag({ flag, onClose }: { flag: string; onClose?: () => void }) {
  return (
    <Tag color={flagColor(flag)} closable={!!onClose} onClose={onClose}>
      {flag}
    </Tag>
  );
}

/** The session's flags as coloured tags, with a button that edits them in place (spec F3). */
export function FlagsEditor({
  name,
  flags,
  allFlags,
  refresh,
}: {
  name: string;
  flags: string[];
  /** The flags used on the board, offered in the picker. */
  allFlags: string[];
  refresh: () => Promise<unknown>;
}) {
  const act = useAction();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(flags);
  const key = flagsKey(name);
  const pending = act.pending(key);
  const error = act.error(key);

  const toggle = (next: boolean) => {
    if (next) setDraft(flags);
    else act.clearError(key);
    setOpen(next);
  };
  /** Each pick or removal saves at once; a refusal puts the saved flags back. */
  const change = async (value: string[]) => {
    setDraft(value);
    const outcome = await saveFlags(act, name, value, refresh);
    if (outcome.status !== 'ok') setDraft(flags);
  };

  const editor = (
    <Flex vertical gap={8} style={{ width: 280 }}>
      <Select<string[]>
        mode="tags"
        aria-label={`Flags of ${name}`}
        autoFocus
        placeholder="Pick or type flags"
        value={draft}
        options={allFlags.map((flag) => ({ value: flag, label: flag }))}
        tokenSeparators={[',', ' ']}
        tagRender={({ value, onClose }) => <FlagTag flag={String(value)} onClose={onClose} />}
        onChange={(value) => void change(value)}
        loading={pending}
        disabled={pending}
      />
      {error ? (
        <Typography.Text type="danger">{error}</Typography.Text>
      ) : (
        <span className="pk-text-secondary">Each change saves at once.</span>
      )}
    </Flex>
  );

  return (
    <Flex gap={4} wrap align="center">
      {flags.length ? (
        flags.map((flag) => <FlagTag key={flag} flag={flag} />)
      ) : (
        <EmptyValue>no flags</EmptyValue>
      )}
      <Popover
        open={open}
        onOpenChange={toggle}
        trigger="click"
        title={`Flags of ${name}`}
        content={editor}
        destroyOnHidden
      >
        <Button
          size="small"
          type="text"
          aria-label={`Edit flags of ${name}`}
          icon={<TagsOutlined />}
          loading={pending}
        />
      </Popover>
    </Flex>
  );
}
