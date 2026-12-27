import { formatPathForSession, type MatchResult, type RealpathFn } from "./matching.js";
import type { BoardActivity, OpenQuestion } from "./socket.js";

export interface SelectionPayload {
  relPath: string;
  startLine: number;
  endLine: number;
  languageId: string;
  code: string;
  note?: string;
}

export interface DiagnosticPayload {
  relPath: string;
  line: number;
  severity: string;
  source?: string;
  code?: string;
  message: string;
  languageId: string;
  startContextLine: number;
  contextLines: string[];
}

export interface DraftReviewComment {
  id: string;
  filePath: string;
  startLine: number | null;
  endLine: number | null;
  body: string;
  languageId?: string;
  codeSnippet?: string;
  isDirectory?: boolean;
  reviewContext?: string;
}

export type NotifyQuestionsMode = "matched" | "all" | "off";

function lineRef(startLine: number, endLine: number): string {
  return startLine === endLine ? `L${startLine}` : `L${startLine}-L${endLine}`;
}

export function markdownFence(code: string): string {
  let maxRun = 0;
  for (const match of code.matchAll(/`+/g)) {
    if (match[0].length > maxRun) {
      maxRun = match[0].length;
    }
  }
  return "`".repeat(Math.max(3, maxRun + 1));
}

export function formatSelectionMessage(input: SelectionPayload): string {
  const header = `\`${input.relPath}:${lineRef(input.startLine, input.endLine)}\``;
  const fence = markdownFence(input.code);
  const block = `${fence}${input.languageId}\n${input.code}\n${fence}`;
  const note = input.note?.trim();
  return note ? `${header}\n\n${note}\n\n${block}` : `${header}\n\n${block}`;
}

export function formatDiagnosticMessage(input: DiagnosticPayload): string {
  const tags = [input.severity, input.source, input.code].filter(
    (tag): tag is string => Boolean(tag && tag.trim().length > 0),
  );
  const header = `Diagnostic in \`${input.relPath}:L${input.line}\` (${tags.join(", ")}):`;
  const quoted = input.message
    .split(/\r?\n/)
    .map((line) => `> ${line}`)
    .join("\n");
  const numbered = input.contextLines.map((text, idx) => {
    const num = input.startContextLine + idx;
    return num === input.line ? `> ${num} | ${text}` : `${num} | ${text}`;
  });
  const contextBody = numbered.join("\n");
  const fence = markdownFence(contextBody);
  return `${header}\n${quoted}\n\n${fence}${input.languageId}\n${contextBody}\n${fence}`;
}

export function formatReviewComments(
  comments: readonly DraftReviewComment[],
  sessionDir: string | null | undefined,
  realpath?: RealpathFn,
  reviewContext?: string | null,
): string | null {
  if (comments.length === 0) {
    return null;
  }
  const grouped = new Map<string, Array<{ comment: DraftReviewComment; order: number }>>();
  comments.forEach((comment, order) => {
    const rel = formatPathForSession(comment.filePath, sessionDir, realpath);
    const key = comment.isDirectory && !rel.endsWith("/") ? `${rel}/` : rel;
    const list = grouped.get(key);
    if (list) {
      list.push({ comment, order });
    } else {
      grouped.set(key, [{ comment, order }]);
    }
  });

  const trimmedContext = reviewContext?.trim();
  const header = trimmedContext
    ? `Review comments (${trimmedContext}):`
    : `Review comments (${comments.length}):`;
  const sections: string[] = [header];
  for (const file of [...grouped.keys()].sort()) {
    const entries = grouped.get(file)!;
    entries.sort(
      (a, b) =>
        (a.comment.startLine ?? 0) - (b.comment.startLine ?? 0) ||
        (a.comment.endLine ?? 0) - (b.comment.endLine ?? 0) ||
        a.order - b.order,
    );
    const lines: string[] = [`### \`${file}\``];
    for (const { comment } of entries) {
      const bodyLines = comment.body.trim().split(/\r?\n/);
      const prefix =
        comment.startLine !== null && comment.endLine !== null
          ? `**${lineRef(comment.startLine, comment.endLine)}**: `
          : "";
      lines.push(`- ${prefix}${bodyLines[0]}`);
      for (const extra of bodyLines.slice(1)) {
        lines.push(`  ${extra}`);
      }
      if (comment.reviewContext && !trimmedContext) {
        lines.push(`  Review context: ${comment.reviewContext}`);
      }
      if (comment.codeSnippet && comment.codeSnippet.trim().length > 0) {
        const fence = markdownFence(comment.codeSnippet);
        lines.push(`  ${fence}${comment.languageId ?? ""}`);
        for (const snippetLine of comment.codeSnippet.split(/\r?\n/)) {
          lines.push(`  ${snippetLine}`);
        }
        lines.push(`  ${fence}`);
      }
    }
    sections.push(lines.join("\n"));
  }
  return sections.join("\n\n");
}

function formatBusyPhase(activity: BoardActivity | null | undefined): string {
  switch (activity?.phase) {
    case "typing":
      return "typing";
    case "retrying":
      return "retrying";
    case "tool":
      return activity.tool || "tool";
    case "subagents":
      return "subagents";
    case "model":
      return "thinking";
    default:
      return "busy";
  }
}

function truncateText(text: string, maxChars: number): string {
  const trimmed = text.trim();
  if (trimmed.length <= maxChars) {
    return trimmed;
  }
  return `${trimmed.slice(0, maxChars - 1)}…`;
}

export function formatStatusBar(
  match: MatchResult,
  openQuestions: readonly OpenQuestion[],
  error: Error | null,
): string {
  if (error !== null) {
    return "$(debug-disconnect) Flotilla offline";
  }
  if (match.kind === "matched" || match.kind === "pinned") {
    const { name, session } = match;
    const sessionQuestions = openQuestions.filter((q) => q.session === name).length;
    if (sessionQuestions > 0) {
      return `$(bell-dot) ${name} · ${sessionQuestions} waiting`;
    }
    if (session.activity?.phase === "waiting_input" || session.attention?.includes("waiting")) {
      return `$(bell-dot) ${name} · waiting`;
    }
    if (session.waking) {
      return `$(sync~spin) ${name} · waking`;
    }
    if (session.reloading) {
      return `$(sync~spin) ${name} · reloading`;
    }
    if (!session.running && session.hibernated) {
      return `$(debug-pause) ${name} · sleeping`;
    }
    if (!session.running) {
      return `$(debug-stop) ${name} · stopped`;
    }
    if (session.error != null) {
      return `$(error) ${name} · error`;
    }
    if (session.status === "busy") {
      return `$(pulse) ${name} · ${formatBusyPhase(session.activity)}`;
    }
    return `$(check) ${name} · idle`;
  }
  if (match.kind === "ambiguous") {
    return `$(question) Flotilla · ${match.candidates.length} sessions`;
  }
  const activeQuestions = openQuestions.filter((q) => q.session !== null).length;
  if (activeQuestions > 0) {
    return `$(bell-dot) No session · ${activeQuestions} waiting`;
  }
  return "$(circle-slash) No session";
}

export function formatTooltip(
  match: MatchResult,
  openQuestions: readonly OpenQuestion[],
  error: Error | null,
): string {
  if (error !== null) {
    return `Flotilla offline\n${error.message}`;
  }
  const lines: string[] = [];
  if (match.kind === "matched" || match.kind === "pinned") {
    const { name, session } = match;
    const heading = match.kind === "pinned" ? `${name} (pinned)` : name;
    const runtime = [session.driver, session.model].filter(Boolean).join(" / ");
    lines.push(runtime ? `${heading} — ${runtime}` : heading);

    let stateLine: string;
    if (session.activity?.phase === "waiting_input" || session.attention?.includes("waiting")) {
      stateLine = "Status: waiting for input";
    } else if (session.waking) {
      stateLine = "Status: waking";
    } else if (session.reloading) {
      stateLine = "Status: reloading";
    } else if (!session.running && session.hibernated) {
      stateLine = "Status: sleeping";
    } else if (!session.running) {
      stateLine = "Status: stopped";
    } else if (session.error != null) {
      stateLine = `Status: error — ${session.error.text}`;
    } else if (session.status === "busy") {
      const detail = session.activity?.detail || session.activity?.input;
      const phase = formatBusyPhase(session.activity);
      stateLine = detail ? `Status: ${phase} (${detail})` : `Status: ${phase}`;
    } else {
      stateLine = "Status: idle";
    }
    lines.push(stateLine);

    if (session.summary && session.summary.trim().length > 0) {
      lines.push(truncateText(session.summary, 200));
    }

    const metrics: string[] = [];
    if (session.usage?.cost_usd != null) {
      metrics.push(`$${session.usage.cost_usd.toFixed(2)}`);
    }
    if (session.context?.pct != null) {
      metrics.push(`${Math.round(session.context.pct)}%`);
    }
    if (metrics.length > 0) {
      lines.push(metrics.join(" · "));
    }

    const relevant = openQuestions.filter((q) => q.session === name);
    if (relevant.length > 0) {
      lines.push("Open questions:");
      for (const q of relevant) {
        const preview = truncateText(q.question.replace(/\s+/g, " "), 120);
        lines.push(`- ${q.id}: ${preview}`);
      }
    }
    return lines.join("\n");
  }

  if (match.kind === "ambiguous") {
    lines.push(`Multiple sessions match: ${match.candidates.join(", ")}`);
  } else {
    lines.push("No Flotilla session matched this workspace");
  }
  const active = openQuestions.filter((q) => q.session !== null);
  if (active.length > 0) {
    lines.push("Open questions:");
    for (const q of active) {
      const preview = truncateText(q.question.replace(/\s+/g, " "), 120);
      lines.push(`- ${q.id} (${q.session}): ${preview}`);
    }
  }
  return lines.join("\n");
}

export class ReviewCommentStore {
  private nextId = 1;
  private readonly items: DraftReviewComment[] = [];

  add(comment: Omit<DraftReviewComment, "id">): DraftReviewComment {
    const entry: DraftReviewComment = { ...comment, id: `c${this.nextId++}` };
    this.items.push(entry);
    return { ...entry };
  }

  update(id: string, body: string): DraftReviewComment | null {
    const entry = this.items.find((item) => item.id === id);
    if (!entry) {
      return null;
    }
    entry.body = body;
    return { ...entry };
  }

  remove(id: string): boolean {
    const idx = this.items.findIndex((item) => item.id === id);
    if (idx === -1) {
      return false;
    }
    this.items.splice(idx, 1);
    return true;
  }

  clear(): void {
    this.items.length = 0;
  }

  list(): DraftReviewComment[] {
    return this.items.map((item) => ({ ...item }));
  }

  count(): number {
    return this.items.length;
  }
}

export class QuestionNotifier {
  private readonly seen = new Set<string>();

  check(
    questions: readonly OpenQuestion[],
    matchedSession: string | null,
    mode: NotifyQuestionsMode,
  ): OpenQuestion[] {
    if (mode === "off") {
      return [];
    }
    const fresh: OpenQuestion[] = [];
    for (const q of questions) {
      if (q.session === null || this.seen.has(q.id)) {
        continue;
      }
      if (mode === "matched" && q.session !== matchedSession) {
        continue;
      }
      this.seen.add(q.id);
      fresh.push(q);
    }
    return fresh;
  }
}

export class Poller {
  private readonly tick: () => Promise<void> | void;
  private intervalMs: number;
  private running = false;
  private focused = true;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private inFlight: Promise<void> | null = null;

  constructor(tick: () => Promise<void> | void, intervalMs = 3000) {
    this.tick = tick;
    this.intervalMs = Math.max(1000, intervalMs);
  }

  start(): void {
    if (this.running) {
      return;
    }
    this.running = true;
    if (this.focused && !this.timer && !this.inFlight) {
      this.schedule();
    }
  }

  stop(): void {
    this.running = false;
    this.clearTimer();
  }

  setFocused(focused: boolean): void {
    if (this.focused === focused) {
      return;
    }
    this.focused = focused;
    if (!focused) {
      this.clearTimer();
    } else if (this.running) {
      void this.triggerNow().catch(() => {});
    }
  }

  setIntervalMs(intervalMs: number): void {
    this.intervalMs = Math.max(1000, intervalMs);
    if (this.running && this.focused && this.timer !== null) {
      this.clearTimer();
      this.schedule();
    }
  }

  triggerNow(): Promise<void> {
    this.clearTimer();
    if (this.inFlight) {
      return this.inFlight;
    }
    const run = Promise.resolve()
      .then(() => this.tick())
      .finally(() => {
        this.inFlight = null;
        if (this.running && this.focused && this.timer === null) {
          this.schedule();
        }
      });
    this.inFlight = run;
    return run;
  }

  private schedule(): void {
    this.clearTimer();
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.triggerNow().catch(() => {});
    }, this.intervalMs);
    this.timer.unref?.();
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }
}
