/** What the page reports of one error (spec page-crash C4). */
export type ErrorReport = {
  message: string;
  stack: string | null;
  /** React's component stack, for an error a boundary caught. */
  componentStack?: string | null;
  /** The chat item, tool group or question a chat block failed on. */
  item?: unknown;
};

/** The same message and stack go to serve at most once in this time (spec C4). */
const REPEAT_MS = 60_000;
/** Serve refuses a report over 64 KiB; the item is cut to keep under it. */
const MAX_BODY_BYTES = 60_000;
/**
 * Each text field is cut to this many bytes as JSON first; together they stay well under
 * MAX_BODY_BYTES, so cutting the item always brings the report under it.
 */
const MAX_FIELD_BYTES = {
  message: 8_000,
  stack: 12_000,
  component_stack: 12_000,
  url: 2_000,
  user_agent: 1_000,
};

const lastSent = new Map<string, number>();

/** The message and stack of anything thrown or rejected. */
export function describeError(error: unknown): { message: string; stack: string | null } {
  if (error instanceof Error)
    return { message: error.message || error.name, stack: error.stack ?? null };
  return { message: String(error), stack: null };
}

/** An item as JSON for a report or for "Copy details"; null when there is none. */
export function itemJson(item: unknown): string | null {
  if (item === undefined) return null;
  try {
    return JSON.stringify(item, null, 1);
  } catch {
    return String(item);
  }
}

const bytes = (value: unknown) => new TextEncoder().encode(JSON.stringify(value)).length;

/** text cut so that it takes at most maxBytes as JSON (a control character takes 6). */
function cut(text: string | null | undefined, maxBytes: number): string | null {
  if (text === null || text === undefined) return null;
  let out = text;
  let size = bytes(out);
  while (size > maxBytes) {
    // strictly shorter each time, and "" takes 2 bytes, so this ends
    out = out.slice(0, Math.floor((out.length * maxBytes) / size));
    size = bytes(out);
  }
  return out;
}

/**
 * Send an error to serve's `state/client-errors.log` (`POST /api/client-errors`), unless the same
 * message and stack went in the last minute. A failed send is dropped: it must not raise another
 * error to report.
 */
export function reportError(report: ErrorReport) {
  const key = `${report.message}\n${report.stack ?? ''}`;
  const now = Date.now();
  if (now - (lastSent.get(key) ?? -Infinity) < REPEAT_MS) return;
  lastSent.set(key, now);
  const body = {
    message: cut(report.message, MAX_FIELD_BYTES.message),
    stack: cut(report.stack, MAX_FIELD_BYTES.stack),
    component_stack: cut(report.componentStack, MAX_FIELD_BYTES.component_stack),
    url: cut(window.location.href, MAX_FIELD_BYTES.url),
    user_agent: cut(navigator.userAgent, MAX_FIELD_BYTES.user_agent),
    item: itemJson(report.item),
    client_ts: new Date(now).toISOString(),
  };
  while (body.item !== null && bytes(body) > MAX_BODY_BYTES) {
    body.item = body.item === '' ? null : body.item.slice(0, Math.floor(body.item.length / 2));
  }
  void fetch('/api/client-errors', {
    method: 'POST',
    credentials: 'same-origin',
    keepalive: true,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }).catch(() => undefined);
}

/** Report every uncaught error and unhandled promise rejection of the page (spec C4). */
export function reportUncaughtErrors() {
  // A script of another origin gives no error, only "Script error.".
  window.addEventListener('error', (event) =>
    reportError(describeError(event.error ?? event.message)),
  );
  window.addEventListener('unhandledrejection', (event) =>
    reportError(describeError(event.reason)),
  );
}
