/**
 * The page title (spec D3, round 4 D15): the count of sessions with attention, and a mark first
 * while a plan limit is at its warning or rejected, e.g. `⚠ (2) flotilla`.
 */
const parts: { attention: number; usage: 'warning' | 'rejected' | null } = {
  attention: 0,
  usage: null,
};

let unread: number | null = null;

const USAGE_MARKS = { warning: '⚠ ', rejected: '⛔ ' } as const;

function write() {
  const mark = parts.usage ? USAGE_MARKS[parts.usage] : '';
  const count = unread ?? parts.attention;
  document.title = `${mark}${count ? `(${count}) ` : ''}flotilla`;
}

/** Set how many sessions need attention. */
export function setTitleAttention(count: number) {
  parts.attention = count;
  write();
}

/** Set the worst state of the plan limits, or null when every limit is fine. */
export function setTitleUsage(level: 'warning' | 'rejected' | null) {
  parts.usage = level;
  write();
}

/** Set the bell's unread count in the browser tab title. */
export function setTitleUnread(count: number) {
  unread = count;
  write();
}
