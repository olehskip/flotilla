import { formatTimestamp } from '#board-ui';

const timeOf = (ts: string) => (formatTimestamp(ts) ?? '').slice(11, 16);

/** Muted HH:MM start time badge for chat items, with the full Kyiv timestamp on hover. */
export function ChatTime({ ts }: { ts: string }) {
  const time = timeOf(ts);
  if (!time) return null;
  return (
    <span
      className="pk-text-secondary"
      title={formatTimestamp(ts) ?? undefined}
      style={{
        fontStyle: 'normal',
        flexShrink: 0,
        whiteSpace: 'nowrap',
        fontVariantNumeric: 'tabular-nums',
      }}
    >
      {time}
    </span>
  );
}
