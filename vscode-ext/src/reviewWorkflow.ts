import * as path from "node:path";
import type { ReviewDiffMode } from "./branchReview.js";
import { parseGitLabMrInput } from "./gitlabMr.js";
import type { BoardSession, OpenQuestion } from "./socket.js";

export interface ReviewRoundCheckpoint {
  repoRoot: string;
  baseBranch: string;
  targetKey: string;
  reviewedCommit: string;
  round: number;
  finishedAt: string;
  diffMode: ReviewDiffMode;
}

export function reviewRoundKey(repoRoot: string, baseBranch: string, targetKey: string): string {
  return JSON.stringify([path.resolve(repoRoot), baseBranch, targetKey]);
}

function isValidReviewRoundCheckpoint(value: unknown): value is ReviewRoundCheckpoint {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const row = value as Record<string, unknown>;
  return (
    typeof row.repoRoot === "string" &&
    row.repoRoot.length > 0 &&
    typeof row.baseBranch === "string" &&
    typeof row.targetKey === "string" &&
    typeof row.reviewedCommit === "string" &&
    row.reviewedCommit.length > 0 &&
    typeof row.round === "number" &&
    Number.isSafeInteger(row.round) &&
    row.round >= 1 &&
    typeof row.finishedAt === "string" &&
    (row.diffMode === "tips" || row.diffMode === "mergeBase")
  );
}

/** Persist and increment per-comparison review round checkpoints. */
export class ReviewRoundStore {
  private readonly entries = new Map<string, ReviewRoundCheckpoint>();

  constructor(initial?: Record<string, ReviewRoundCheckpoint>) {
    if (initial && typeof initial === "object") {
      for (const value of Object.values(initial)) {
        if (isValidReviewRoundCheckpoint(value)) {
          const key = reviewRoundKey(value.repoRoot, value.baseBranch, value.targetKey);
          this.entries.set(key, { ...value });
        }
      }
    }
  }

  get(repoRoot: string, baseBranch: string, targetKey: string): ReviewRoundCheckpoint | undefined {
    const entry = this.entries.get(reviewRoundKey(repoRoot, baseBranch, targetKey));
    return entry ? { ...entry } : undefined;
  }

  save(entry: Omit<ReviewRoundCheckpoint, "round"> & { round?: number }): ReviewRoundCheckpoint {
    const key = reviewRoundKey(entry.repoRoot, entry.baseBranch, entry.targetKey);
    const existing = this.entries.get(key);
    const round =
      typeof entry.round === "number" && Number.isSafeInteger(entry.round) && entry.round >= 1
        ? entry.round
        : existing
          ? existing.round + 1
          : 1;
    const saved: ReviewRoundCheckpoint = {
      repoRoot: entry.repoRoot,
      baseBranch: entry.baseBranch,
      targetKey: entry.targetKey,
      reviewedCommit: entry.reviewedCommit,
      round,
      finishedAt: entry.finishedAt,
      diffMode: entry.diffMode,
    };
    this.entries.set(key, saved);
    return { ...saved };
  }

  remove(repoRoot: string, baseBranch: string, targetKey: string): boolean {
    return this.entries.delete(reviewRoundKey(repoRoot, baseBranch, targetKey));
  }

  list(): ReviewRoundCheckpoint[] {
    return [...this.entries.values()].map((entry) => ({ ...entry }));
  }

  toJSON(): Record<string, ReviewRoundCheckpoint> {
    const out: Record<string, ReviewRoundCheckpoint> = {};
    for (const [key, entry] of this.entries.entries()) {
      out[key] = { ...entry };
    }
    return out;
  }
}

export type ReviewThreadStatus = "sent" | "agent_responded" | "ready_for_verification" | "resolved";

const VALID_THREAD_STATUSES = new Set<ReviewThreadStatus>([
  "sent",
  "agent_responded",
  "ready_for_verification",
  "resolved",
]);

export interface SubmittedReviewThread {
  id: string;
  sessionName: string;
  sendId?: string | null;
  uri: string;
  filePath: string;
  relPath?: string;
  repoRoot?: string | null;
  startLine: number | null;
  endLine: number | null;
  startChar: number;
  endChar: number;
  body: string;
  codeSnippet?: string;
  languageId?: string;
  isDirectory?: boolean;
  reviewContext?: {
    label: string;
    key: string;
    diffMode?: ReviewDiffMode;
    baseCommit?: string | null;
    leftCommit?: string | null;
    targetCommit?: string | null;
    headCommit?: string | null;
  };
  sentAt: string;
  sentBaseCommit?: string | null;
  status: ReviewThreadStatus;
  agentReply?: string | null;
  agentReplyAt?: string | null;
  commitRef?: string | null;
}

function cloneThread(thread: SubmittedReviewThread): SubmittedReviewThread {
  const copy: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(thread)) {
    if (value !== undefined) {
      copy[key] =
        key === "reviewContext" && value !== null && typeof value === "object"
          ? { ...(value as Record<string, unknown>) }
          : value;
    }
  }
  return copy as unknown as SubmittedReviewThread;
}

function isValidSubmittedThread(value: unknown): value is SubmittedReviewThread {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const row = value as Record<string, unknown>;
  return (
    typeof row.id === "string" &&
    row.id.length > 0 &&
    typeof row.sessionName === "string" &&
    typeof row.uri === "string" &&
    typeof row.filePath === "string" &&
    (row.startLine === null || typeof row.startLine === "number") &&
    (row.endLine === null || typeof row.endLine === "number") &&
    typeof row.startChar === "number" &&
    typeof row.endChar === "number" &&
    typeof row.body === "string" &&
    typeof row.sentAt === "string" &&
    typeof row.status === "string" &&
    VALID_THREAD_STATUSES.has(row.status as ReviewThreadStatus)
  );
}

/** Store sent review threads and their lifecycle transitions. */
export class SubmittedReviewThreadStore {
  private nextId = 1;
  private readonly items: SubmittedReviewThread[] = [];

  constructor(initial?: readonly SubmittedReviewThread[]) {
    if (Array.isArray(initial)) {
      const seen = new Set<string>();
      for (const item of initial) {
        if (!isValidSubmittedThread(item) || seen.has(item.id)) {
          continue;
        }
        seen.add(item.id);
        this.items.push(cloneThread(item));
        const match = /^t(\d+)$/.exec(item.id);
        if (match) {
          const num = Number.parseInt(match[1], 10);
          if (Number.isSafeInteger(num) && num >= this.nextId) {
            this.nextId = num + 1;
          }
        }
      }
    }
  }

  add(entry: Omit<SubmittedReviewThread, "id">): SubmittedReviewThread {
    let id = `t${this.nextId++}`;
    while (this.items.some((item) => item.id === id)) {
      id = `t${this.nextId++}`;
    }
    const created: SubmittedReviewThread = cloneThread({ ...entry, id });
    this.items.push(created);
    return cloneThread(created);
  }

  get(id: string): SubmittedReviewThread | undefined {
    const found = this.items.find((item) => item.id === id);
    return found ? cloneThread(found) : undefined;
  }

  list(): SubmittedReviewThread[] {
    return this.items.map(cloneThread);
  }

  setStatus(id: string, status: ReviewThreadStatus): SubmittedReviewThread | null {
    const found = this.items.find((item) => item.id === id);
    if (!found) {
      return null;
    }
    found.status = status;
    return cloneThread(found);
  }

  recordAgentReply(
    id: string,
    update: { agentReply: string; agentReplyAt: string; commitRef?: string | null; status: ReviewThreadStatus },
  ): SubmittedReviewThread | null {
    const found = this.items.find((item) => item.id === id);
    if (!found) {
      return null;
    }
    found.agentReply = update.agentReply;
    found.agentReplyAt = update.agentReplyAt;
    if (update.commitRef !== undefined) {
      found.commitRef = update.commitRef;
    }
    found.status = update.status;
    return cloneThread(found);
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

  toJSON(): SubmittedReviewThread[] {
    return this.items.map(cloneThread);
  }
}

export interface ChatEntry {
  hhmm: string;
  kind: string;
  text: string;
}

const CHAT_HEADER_RE = /^\[(\d{2}:\d{2}|--:--)\] (.+)$/;

/** Parse `flotilla chat` plain-text transcript into ordered entries. */
export function parseChatTranscript(text: string): ChatEntry[] {
  if (!text || !text.trim()) {
    return [];
  }
  const lines = text.split(/\r?\n/);
  const entries: Array<{ hhmm: string; kind: string; bodyLines: string[] }> = [];

  for (const line of lines) {
    const header = CHAT_HEADER_RE.exec(line);
    if (header) {
      const hhmm = header[1];
      const rest = header[2];
      let kind: string;
      let bodyLines: string[];

      if (rest === "assistant:") {
        kind = "assistant";
        bodyLines = [];
      } else if (rest.startsWith("assistant: ")) {
        kind = "assistant";
        bodyLines = [rest.slice("assistant: ".length)];
      } else if (rest === "you:") {
        kind = "you";
        bodyLines = [""];
      } else if (rest.startsWith("you: ")) {
        kind = "you";
        bodyLines = [rest.slice("you: ".length)];
      } else if (rest.startsWith("tool ")) {
        kind = "tool";
        bodyLines = [rest.slice("tool ".length)];
      } else if (rest.startsWith("from ")) {
        kind = "message";
        bodyLines = [rest];
      } else if (rest.startsWith("alert ")) {
        kind = "alert";
        bodyLines = [rest.replace(/^alert\s*(?:\([^)]*\))?:\s*/, "")];
      } else if (rest === "notice:" || rest.startsWith("notice: ")) {
        kind = "notice";
        bodyLines = [rest === "notice:" ? "" : rest.slice("notice: ".length)];
      } else if (rest.startsWith("--- compacted")) {
        kind = "compaction";
        bodyLines = [rest];
      } else {
        const generic = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(rest);
        if (generic) {
          kind = generic[1];
          bodyLines = generic[2].length > 0 ? [generic[2]] : [];
        } else {
          kind = "other";
          bodyLines = [rest];
        }
      }
      entries.push({ hhmm, kind, bodyLines });
    } else if (entries.length > 0) {
      entries[entries.length - 1].bodyLines.push(line);
    }
  }

  return entries.map((entry) => ({
    hhmm: entry.hhmm,
    kind: entry.kind,
    text: entry.bodyLines.join("\n"),
  }));
}

const COMMIT_SHA_RE = /(?<![0-9a-zA-Z_])([0-9a-f]{7,40})(?![0-9a-zA-Z_])/gi;

/** Extract unique 7-40 hex commit SHA candidates while ignoring non-hex words and pure decimal numbers. */
export function extractCommitRefs(text: string): string[] {
  if (!text) {
    return [];
  }
  const seen = new Set<string>();
  const refs: string[] = [];
  for (const match of text.matchAll(COMMIT_SHA_RE)) {
    const candidate = match[1].toLowerCase();
    if (/^\d+$/.test(candidate)) {
      continue;
    }
    if (!seen.has(candidate)) {
      seen.add(candidate);
      refs.push(candidate);
    }
  }
  return refs;
}

/** Return the human-readable bracketed label for a submitted thread status. */
export function formatThreadStatusLabel(status: ReviewThreadStatus): string {
  switch (status) {
    case "sent":
      return "[Sent]";
    case "agent_responded":
      return "[Agent responded]";
    case "ready_for_verification":
      return "[Ready for verification]";
    case "resolved":
      return "[Resolved]";
  }
}

function findMatchingUserMessageIndex(
  thread: SubmittedReviewThread,
  chatEntries: readonly ChatEntry[],
): number {
  const body = thread.body.trim();
  const firstLine = body.split(/\r?\n/)[0]?.trim() ?? "";
  if (!body && !firstLine) {
    return -1;
  }
  const relPath = thread.relPath?.trim();
  const baseName = path.basename(thread.filePath);

  const matchesPathOrReview = (text: string): boolean =>
    Boolean(
      (relPath && text.includes(relPath)) ||
        (baseName && text.includes(baseName)) ||
        text.includes("Review comments"),
    );

  // Prefer the newest `you` message matching both body and file/review context.
  for (let i = chatEntries.length - 1; i >= 0; i--) {
    const entry = chatEntries[i];
    if (entry.kind !== "you") {
      continue;
    }
    if ((entry.text.includes(body) || (firstLine.length > 0 && entry.text.includes(firstLine))) &&
        matchesPathOrReview(entry.text)) {
      return i;
    }
  }

  // Fallback for minimal transcripts containing just the comment body.
  for (let i = chatEntries.length - 1; i >= 0; i--) {
    const entry = chatEntries[i];
    if (entry.kind !== "you") {
      continue;
    }
    if (entry.text.includes(body) || (firstLine.length >= 4 && entry.text.includes(firstLine))) {
      return i;
    }
  }

  return -1;
}

/** Reconcile one open submitted review thread against parsed chat entries and Git commits. */
export async function reconcileThreadWithChat(
  thread: SubmittedReviewThread,
  chatEntries: readonly ChatEntry[],
  isSessionIdle: boolean,
  verifyCommit?: (sha: string) => Promise<string | null>,
  findTouchingCommit?: (sentBaseCommit: string, relPath: string) => Promise<string | null>,
): Promise<{ agentReply: string; agentReplyAt: string; commitRef: string | null; status: ReviewThreadStatus } | null> {
  if (thread.status === "resolved") {
    return null;
  }

  const assistantReplies: ChatEntry[] = [];
  const matchIdx = findMatchingUserMessageIndex(thread, chatEntries);
  if (matchIdx >= 0) {
    for (let i = matchIdx + 1; i < chatEntries.length; i++) {
      const entry = chatEntries[i];
      if (entry.kind === "you" && assistantReplies.length > 0) {
        break;
      }
      if (entry.kind === "assistant" && entry.text.trim().length > 0) {
        assistantReplies.push(entry);
      }
    }
  }

  const latestReply = assistantReplies.length > 0 ? assistantReplies[assistantReplies.length - 1] : null;
  const replyText = latestReply ? latestReply.text.trim() : (thread.agentReply ?? null);
  const replyAt = latestReply
    ? latestReply.text.trim() === (thread.agentReply ?? "") && thread.agentReplyAt
      ? thread.agentReplyAt
      : new Date().toISOString()
    : (thread.agentReplyAt ?? new Date().toISOString());

  let commitRef: string | null = thread.commitRef ?? null;

  if (!commitRef) {
    const textsToScan =
      assistantReplies.length > 0
        ? [...assistantReplies].reverse().map((entry) => entry.text)
        : replyText
          ? [replyText]
          : [];
    const seenCandidates = new Set<string>();
    for (const text of textsToScan) {
      for (const candidate of extractCommitRefs(text)) {
        if (seenCandidates.has(candidate)) {
          continue;
        }
        seenCandidates.add(candidate);
        if (verifyCommit) {
          const verified = await verifyCommit(candidate);
          if (verified) {
            commitRef = verified;
            break;
          }
        } else {
          commitRef = candidate;
          break;
        }
      }
      if (commitRef) {
        break;
      }
    }
  }

  if (!commitRef && isSessionIdle && findTouchingCommit && thread.sentBaseCommit && thread.relPath) {
    const touching = await findTouchingCommit(thread.sentBaseCommit, thread.relPath);
    if (touching) {
      commitRef = touching;
    }
  }

  let nextStatus: ReviewThreadStatus;
  if (commitRef) {
    nextStatus = "ready_for_verification";
  } else if (replyText && replyText.length > 0) {
    nextStatus = thread.status === "ready_for_verification" ? "ready_for_verification" : "agent_responded";
  } else {
    return null;
  }

  const finalReply = replyText ?? "";
  if (
    nextStatus === thread.status &&
    finalReply === (thread.agentReply ?? "") &&
    commitRef === (thread.commitRef ?? null)
  ) {
    return null;
  }

  return {
    agentReply: finalReply,
    agentReplyAt: replyAt,
    commitRef,
    status: nextStatus,
  };
}

export interface ReviewInboxEntry {
  id: string;
  sessionName: string;
  repoRoot: string;
  baseBranch: string | null;
  targetBranch: string | null;
  mrInput: string | null;
  questionId: string | null;
  reason: string;
  requestedAt: string | null;
  signalVersion: string;
  reviewedRound: ReviewRoundCheckpoint | null;
  draftCount: number;
  threadCount: number;
  readyThreadCount: number;
}

const REVIEW_REQUEST_RE =
  /(?:^\s*review\b|\b(?:ready\s+(?:for|to)\s+(?:your\s+|a\s+)?review|please\s+review|needs?\s+review|awaiting\s+review|for\s+review|review\s+(?:requested|branch|mr|pr|diff|changes|this|the\b|my\b|!\d+|https?:\/\/)))/i;

/** Return true when an `ask_user` question is asking the user to review changes. */
export function isReviewRequestText(text: string): boolean {
  if (typeof text !== "string") {
    return false;
  }
  const trimmed = text.trim();
  if (!trimmed) {
    return false;
  }
  return REVIEW_REQUEST_RE.test(trimmed);
}

const BRANCH_STOP_WORDS = new Set([
  "is",
  "are",
  "was",
  "were",
  "to",
  "for",
  "and",
  "or",
  "the",
  "a",
  "an",
  "with",
  "please",
  "ready",
  "review",
  "changes",
  "diff",
  "branch",
  "mr",
  "pr",
]);

function cleanBranchCandidate(raw: string | undefined): string | null {
  if (!raw) {
    return null;
  }
  const cleaned = raw.trim().replace(/^[`'"]+|[`'",.:;!?)\]]+$/g, "");
  if (
    !cleaned ||
    cleaned.startsWith(".") ||
    cleaned.startsWith("/") ||
    cleaned.endsWith("/") ||
    cleaned.startsWith("!") ||
    cleaned.includes("://") ||
    cleaned.includes("..") ||
    BRANCH_STOP_WORDS.has(cleaned.toLowerCase())
  ) {
    return null;
  }
  return cleaned;
}

/** Extract GitLab MR reference and base/target branch hints from free-text review prompts. */
export function extractReviewHints(
  text: string,
): { mrInput: string | null; baseBranch: string | null; targetBranch: string | null } {
  if (typeof text !== "string" || !text.trim()) {
    return { mrInput: null, baseBranch: null, targetBranch: null };
  }

  let mrInput: string | null = null;
  const urlMatch = /(https?:\/\/[^\s)>"'`]+\/-\/merge_requests\/[1-9]\d*(?:\/[^\s)>"'`]*)?)/i.exec(text);
  if (urlMatch) {
    const parsedUrl = parseGitLabMrInput(urlMatch[1].replace(/[.,;:!?)]+$/, ""));
    if (parsedUrl?.kind === "url") {
      mrInput = parsedUrl.cleanUrl;
    }
  }
  if (!mrInput) {
    const iidMatch = /(?:^|[\s(`'\[])(![1-9]\d*)(?=$|[\s.,;:)!?\]'"`/])/.exec(text);
    if (iidMatch) {
      const parsedIid = parseGitLabMrInput(iidMatch[1]);
      if (parsedIid?.kind === "iid") {
        mrInput = `!${parsedIid.iid}`;
      }
    }
  }

  let baseBranch: string | null = null;
  let targetBranch: string | null = null;

  // Strip URLs before scanning for branch ranges so URL paths are never misinterpreted.
  const withoutUrls = text.replace(/https?:\/\/\S+/gi, " ");
  const rangeMatch =
    /(?:^|[\s(`'"])([A-Za-z0-9_][A-Za-z0-9._/-]*)\s*(?:\.{2,3}|->|→)\s*([A-Za-z0-9_][A-Za-z0-9._/-]*)(?=$|[\s.,;:)!?'"`])/.exec(
      withoutUrls,
    );
  if (rangeMatch) {
    const left = cleanBranchCandidate(rangeMatch[1]);
    const right = cleanBranchCandidate(rangeMatch[2]);
    if (left && right) {
      baseBranch = left;
      targetBranch = right;
    }
  }

  if (!targetBranch) {
    const branchAgainst =
      /\bbranch\s+[`'"]?([A-Za-z0-9._/-]+)[`'"]?\s+(?:against|vs\.?|into|onto|from|on\s+base)\s+[`'"]?([A-Za-z0-9._/-]+)[`'"]?/i.exec(
        withoutUrls,
      );
    if (branchAgainst) {
      targetBranch = cleanBranchCandidate(branchAgainst[1]);
      baseBranch = cleanBranchCandidate(branchAgainst[2]);
    }
  }

  if (!targetBranch) {
    const branchOnly = /\bbranch\s+[`'"]?([A-Za-z0-9._/-]+)[`'"]?/i.exec(withoutUrls);
    if (branchOnly) {
      targetBranch = cleanBranchCandidate(branchOnly[1]);
    }
  }

  if (!baseBranch) {
    const baseOnly = /\b(?:against|base(?:\s+branch)?|into)\s+[`'"]?([A-Za-z0-9._/-]+)[`'"]?/i.exec(
      withoutUrls,
    );
    if (baseOnly) {
      baseBranch = cleanBranchCandidate(baseOnly[1]);
    }
  }

  return { mrInput, baseBranch, targetBranch };
}

function parseTimestampMs(ts: string | null | undefined): number {
  if (!ts) {
    return Number.NEGATIVE_INFINITY;
  }
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? Number.NEGATIVE_INFINITY : ms;
}

function isNewerTimestamp(candidate: string | null, existing: string | null): boolean {
  if (!candidate) {
    return false;
  }
  if (!existing) {
    return true;
  }
  const candMs = parseTimestampMs(candidate);
  const existMs = parseTimestampMs(existing);
  if (candMs !== Number.NEGATIVE_INFINITY && existMs !== Number.NEGATIVE_INFINITY) {
    return candMs > existMs;
  }
  return candidate > existing;
}

function isInsideDir(filePath: string, dir: string): boolean {
  if (!filePath || !dir) {
    return false;
  }
  const resolvedFile = path.resolve(filePath);
  const resolvedDir = path.resolve(dir);
  if (resolvedFile === resolvedDir) {
    return true;
  }
  const prefix = resolvedDir.endsWith(path.sep) ? resolvedDir : resolvedDir + path.sep;
  return resolvedFile.startsWith(prefix);
}

function isReviewFlag(flag: string): boolean {
  const lower = flag.toLowerCase();
  return lower === "review" || lower === "ready-for-review";
}

function truncateReason(text: string, maxLen = 80): string {
  const singleLine = text.replace(/\s+/g, " ").trim();
  if (singleLine.length <= maxLen) {
    return singleLine;
  }
  return `${singleLine.slice(0, maxLen - 1)}…`;
}

function normalizeBranchName(branch: string): string {
  const trimmed = branch.trim();
  const strippedRefs = trimmed
    .replace(/^refs\/remotes\/[^/]+\//, "")
    .replace(/^refs\/heads\//, "")
    .replace(/^remotes\/[^/]+\//, "");
  return strippedRefs.startsWith("origin/") ? strippedRefs.slice("origin/".length) : strippedRefs;
}

function findMatchingRound(
  rounds: readonly ReviewRoundCheckpoint[],
  repoRoot: string,
  baseBranch: string | null,
  targetBranch: string | null,
  targetKey: string,
): ReviewRoundCheckpoint | null {
  if (!repoRoot) {
    return null;
  }
  const resolvedRepo = path.resolve(repoRoot);
  const normalizedBase = baseBranch ? normalizeBranchName(baseBranch) : null;
  const byRepoAndBase = rounds.filter(
    (round) =>
      path.resolve(round.repoRoot) === resolvedRepo &&
      (!baseBranch ||
        round.baseBranch === baseBranch ||
        normalizeBranchName(round.baseBranch) === normalizedBase),
  );
  const exact = byRepoAndBase.filter(
    (round) =>
      round.targetKey === targetKey ||
      (targetBranch !== null && round.targetKey === targetBranch),
  );
  let candidates: ReviewRoundCheckpoint[];
  if (exact.length > 0) {
    candidates = exact;
  } else if (targetBranch === null && targetKey === "working-tree") {
    candidates = [...byRepoAndBase];
  } else {
    candidates = byRepoAndBase.filter(
      (round) => round.targetKey === "working-tree" || round.targetKey === "",
    );
  }
  if (candidates.length === 0) {
    return null;
  }
  candidates.sort(
    (a, b) => b.round - a.round || parseTimestampMs(b.finishedAt) - parseTimestampMs(a.finishedAt),
  );
  return { ...candidates[0] };
}

/** Build the deduplicated, filtered, and sorted Ready for Review inbox list. */
export function buildReviewInbox(params: {
  sessions: Record<string, BoardSession>;
  openQuestions: readonly OpenQuestion[];
  drafts: readonly { filePath: string }[];
  threads: readonly SubmittedReviewThread[];
  rounds: readonly ReviewRoundCheckpoint[];
  dismissed: Readonly<Record<string, string>>;
}): ReviewInboxEntry[] {
  interface Accumulator {
    id: string;
    sessionName: string;
    repoRoot: string;
    baseBranch: string | null;
    targetBranch: string | null;
    targetKey: string;
    mrInput: string | null;
    questionId: string | null;
    reason: string;
    reasonPriority: number;
    requestedAt: string | null;
    signals: Set<string>;
  }

  const byKey = new Map<string, Accumulator>();

  const upsert = (input: {
    sessionName: string;
    repoRoot: string;
    baseBranch: string | null;
    targetBranch: string | null;
    targetKey: string;
    mrInput: string | null;
    questionId: string | null;
    reason: string;
    reasonPriority: number;
    requestedAt: string | null;
    signal: string;
  }): void => {
    const normalizedRepo = input.repoRoot ? path.resolve(input.repoRoot) : "";
    const id = JSON.stringify([input.sessionName, normalizedRepo, input.targetKey]);
    const existing = byKey.get(id);
    if (!existing) {
      byKey.set(id, {
        id,
        sessionName: input.sessionName,
        repoRoot: normalizedRepo,
        baseBranch: input.baseBranch,
        targetBranch: input.targetBranch,
        targetKey: input.targetKey,
        mrInput: input.mrInput,
        questionId: input.questionId,
        reason: input.reason,
        reasonPriority: input.reasonPriority,
        requestedAt: input.requestedAt,
        signals: new Set([input.signal]),
      });
      return;
    }
    existing.signals.add(input.signal);
    if (!existing.baseBranch && input.baseBranch) {
      existing.baseBranch = input.baseBranch;
    }
    if (!existing.targetBranch && input.targetBranch) {
      existing.targetBranch = input.targetBranch;
    }
    if (!existing.mrInput && input.mrInput) {
      existing.mrInput = input.mrInput;
    }
    if (!existing.questionId && input.questionId) {
      existing.questionId = input.questionId;
    }
    if (isNewerTimestamp(input.requestedAt, existing.requestedAt)) {
      existing.requestedAt = input.requestedAt;
    }
    if (input.reasonPriority < existing.reasonPriority) {
      existing.reason = input.reason;
      existing.reasonPriority = input.reasonPriority;
    }
  };

  // Source 1: Open ask_user questions matching review requests.
  for (const question of params.openQuestions) {
    if (!question.session || !isReviewRequestText(question.question)) {
      continue;
    }
    const session = params.sessions[question.session];
    if (!session) {
      continue;
    }
    const hints = extractReviewHints(question.question);
    const repoRoot = session.worktree?.path || session.dir || session.worktree?.repo || "";
    if (!repoRoot && !hints.mrInput) {
      continue;
    }
    const baseBranch = hints.baseBranch ?? session.worktree?.base ?? null;
    const targetBranch = hints.targetBranch ?? session.worktree?.branch ?? null;
    const targetKey = targetBranch ?? hints.mrInput ?? "working-tree";
    upsert({
      sessionName: question.session,
      repoRoot,
      baseBranch,
      targetBranch,
      targetKey,
      mrInput: hints.mrInput,
      questionId: question.id,
      reason: truncateReason(question.question),
      reasonPriority: 1,
      requestedAt: question.ts || null,
      signal: `q:${question.id}:${question.ts}`,
    });
  }

  // Source 2: Open submitted review threads in ready_for_verification or agent_responded.
  for (const thread of params.threads) {
    if (thread.status !== "ready_for_verification" && thread.status !== "agent_responded") {
      continue;
    }
    const session = params.sessions[thread.sessionName];
    const repoRoot =
      thread.repoRoot ||
      session?.worktree?.path ||
      session?.dir ||
      path.dirname(thread.filePath);
    if (!repoRoot) {
      continue;
    }
    const baseBranch = session?.worktree?.base ?? null;
    const targetBranch = session?.worktree?.branch ?? null;
    const targetKey = targetBranch ?? "working-tree";
    const isReady = thread.status === "ready_for_verification";
    upsert({
      sessionName: thread.sessionName,
      repoRoot,
      baseBranch,
      targetBranch,
      targetKey,
      mrInput: null,
      questionId: null,
      reason: isReady ? "Ready for verification" : "Agent responded",
      reasonPriority: isReady ? 0 : 2,
      requestedAt: thread.agentReplyAt ?? thread.sentAt ?? null,
      signal: `t:${thread.id}:${thread.status}:${thread.commitRef ?? ""}:${thread.agentReplyAt ?? thread.sentAt}`,
    });
  }

  // Source 3: Sessions flagged with "review" or "ready-for-review" and non-empty dir.
  for (const [sessionName, session] of Object.entries(params.sessions)) {
    if (!session || typeof session.dir !== "string" || !session.dir.trim()) {
      continue;
    }
    const reviewFlags = (session.flags ?? []).filter(isReviewFlag);
    if (reviewFlags.length === 0) {
      continue;
    }
    const repoRoot = session.worktree?.path || session.dir;
    const normalizedRepo = path.resolve(repoRoot);
    const baseBranch = session.worktree?.base ?? null;
    const targetBranch = session.worktree?.branch ?? null;
    const flagSignal = `f:${sessionName}:${reviewFlags.map((f) => f.toLowerCase()).sort().join(",")}`;
    const existingForSessionRepo = [...byKey.values()].find(
      (entry) => entry.sessionName === sessionName && entry.repoRoot === normalizedRepo,
    );
    if (existingForSessionRepo) {
      existingForSessionRepo.signals.add(flagSignal);
      if (!existingForSessionRepo.baseBranch && baseBranch) {
        existingForSessionRepo.baseBranch = baseBranch;
      }
      if (!existingForSessionRepo.targetBranch && targetBranch) {
        existingForSessionRepo.targetBranch = targetBranch;
      }
      continue;
    }
    const targetKey = targetBranch ?? "working-tree";
    upsert({
      sessionName,
      repoRoot,
      baseBranch,
      targetBranch,
      targetKey,
      mrInput: null,
      questionId: null,
      reason: "Flagged for review",
      reasonPriority: 3,
      requestedAt: null,
      signal: flagSignal,
    });
  }

  const entries: ReviewInboxEntry[] = [];
  for (const acc of byKey.values()) {
    const signalVersion = [...acc.signals].sort().join("|");
    if (params.dismissed[acc.id] === signalVersion) {
      continue;
    }

    const draftCount = acc.repoRoot
      ? params.drafts.filter((draft) => isInsideDir(draft.filePath, acc.repoRoot)).length
      : 0;

    let threadCount = 0;
    let readyThreadCount = 0;
    for (const thread of params.threads) {
      if (thread.status === "resolved" || thread.sessionName !== acc.sessionName) {
        continue;
      }
      if (acc.repoRoot) {
        const threadRepo = thread.repoRoot ? path.resolve(thread.repoRoot) : null;
        const matchesRepo = threadRepo
          ? threadRepo === acc.repoRoot
          : isInsideDir(thread.filePath, acc.repoRoot);
        if (!matchesRepo) {
          continue;
        }
      }
      threadCount++;
      if (thread.status === "ready_for_verification") {
        readyThreadCount++;
      }
    }

    const reviewedRound = findMatchingRound(
      params.rounds,
      acc.repoRoot,
      acc.baseBranch,
      acc.targetBranch,
      acc.targetKey,
    );

    entries.push({
      id: acc.id,
      sessionName: acc.sessionName,
      repoRoot: acc.repoRoot,
      baseBranch: acc.baseBranch,
      targetBranch: acc.targetBranch,
      mrInput: acc.mrInput,
      questionId: acc.questionId,
      reason: acc.reason,
      requestedAt: acc.requestedAt,
      signalVersion,
      reviewedRound,
      draftCount,
      threadCount,
      readyThreadCount,
    });
  }

  entries.sort((a, b) => {
    const aPriority = a.readyThreadCount > 0 || a.questionId !== null ? 0 : 1;
    const bPriority = b.readyThreadCount > 0 || b.questionId !== null ? 0 : 1;
    if (aPriority !== bPriority) {
      return aPriority - bPriority;
    }
    const aTime = parseTimestampMs(a.requestedAt);
    const bTime = parseTimestampMs(b.requestedAt);
    if (aTime !== bTime) {
      return bTime - aTime;
    }
    const sessionCmp = a.sessionName.localeCompare(b.sessionName);
    if (sessionCmp !== 0) {
      return sessionCmp;
    }
    return a.id.localeCompare(b.id);
  });

  return entries;
}
