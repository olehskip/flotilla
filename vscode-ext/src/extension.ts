import * as fs from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";
import {
  BASE_URI_SCHEME,
  buildBaseUriComponents,
  buildMultiDiffSourceUriComponents,
  checkReviewRoundAncestry,
  discoverRepos,
  execGit,
  formatFileDescription,
  formatReviewDescription,
  formatReviewScope,
  listBranches,
  listBranchRefs,
  loadBaseFileContent,
  loadBranchReview,
  MULTI_DIFF_URI_SCHEME,
  parseBaseUriQuery,
  resolveRepoRoot,
  ViewedFilesStore,
  type BranchReviewSnapshot,
  type ChangedFile,
  type ReviewDiffMode,
} from "./branchReview.js";
import {
  fetchGitLabMr,
  formatMrBadge,
  matchSessionForMr,
  parseGitLabMrInput,
  parseGitRemote,
  readGitLabCredentials,
  type ActiveGitLabMr,
  type GitLabMrMetadata,
  type ParsedGitRemote,
} from "./gitlabMr.js";
import {
  formatDiagnosticMessage,
  formatReviewComments,
  formatSelectionMessage,
  formatStatusBar,
  formatTooltip,
  Poller,
  QuestionNotifier,
  ReviewCommentStore,
  type DraftReviewComment,
  type NotifyQuestionsMode,
} from "./formatting.js";
import { formatPathForSession, matchSession, sessionUrl, uriToFilePath, type MatchResult } from "./matching.js";
import {
  buildReviewInbox,
  formatThreadStatusLabel,
  parseChatTranscript,
  reconcileThreadWithChat,
  ReviewRoundStore,
  SubmittedReviewThreadStore,
  type ReviewInboxEntry,
  type ReviewRoundCheckpoint,
  type SubmittedReviewThread,
} from "./reviewWorkflow.js";
import {
  discoverArtifactsFromDisk,
  isSpecFilePath,
  isUnknownArtifactsOpError,
  resolveArtifactAbsPath,
} from "./sessionArtifacts.js";
import {
  FlotillaClient,
  FlotillaSocketError,
  resolveFlotillaHome,
  type BoardSession,
  type BoardSnapshot,
  type OpenQuestion,
  type SessionArtifacts,
} from "./socket.js";

const PINNED_SESSION_KEY = "flotilla.pinnedSession";
const REVIEW_DRAFTS_KEY = "flotilla.reviewDrafts";
const REVIEW_HIDDEN_KEY = "flotilla.reviewHidden";
const REVIEW_VIEWED_KEY = "flotilla.reviewViewed";
const REVIEW_BASE_KEY = "flotilla.reviewBaseBranch";
const REVIEW_REPO_KEY = "flotilla.reviewRepoRoot";
const REVIEW_TARGET_KEY = "flotilla.reviewTargetBranch";
const REVIEW_MODE_KEY = "flotilla.reviewDiffMode";
const REVIEW_MODE_SETTING = "branchReview.diffMode";
const REVIEW_GROUP_KEY = "flotilla.reviewGroupByFolder";
const ACTIVE_MR_KEY = "flotilla.activeGitLabMr";
const REVIEW_ROUNDS_KEY = "flotilla.reviewRounds";
const SUBMITTED_THREADS_KEY = "flotilla.submittedReviewThreads";
const DISMISSED_INBOX_KEY = "flotilla.dismissedReviewInbox";

type ReviewNode = ChangedFile | { folder: string };
type SessionFileGroupKind = "specs" | "starred" | "docs";
type SessionFileNode =
  | { kind: "group"; group: SessionFileGroupKind; label: string }
  | {
      kind: "file";
      group: SessionFileGroupKind;
      displayPath: string;
      absPath: string;
      missing: boolean;
      mtime: string | null;
      isSpec: boolean;
    };

interface GitRepository {
  rootUri: vscode.Uri;
  state?: { onDidChange: vscode.Event<void> };
}

interface GitApi {
  repositories: readonly GitRepository[];
  onDidOpenRepository?: vscode.Event<GitRepository>;
  onDidCloseRepository?: vscode.Event<GitRepository>;
}

interface DiffInput {
  original?: vscode.Uri;
  modified?: vscode.Uri;
  textDiffs?: readonly DiffInput[];
  multiDiffSourceUri?: vscode.Uri;
  multiDiffSource?: vscode.Uri;
}

function isActiveGitLabMr(value: unknown): value is ActiveGitLabMr {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const mr = value as Record<string, unknown>;
  return (
    typeof mr.iid === "number" &&
    Number.isSafeInteger(mr.iid) &&
    mr.iid >= 1 &&
    typeof mr.projectPath === "string" &&
    typeof mr.webUrl === "string" &&
    typeof mr.sourceBranch === "string" &&
    typeof mr.targetBranch === "string" &&
    typeof mr.headSha === "string" &&
    typeof mr.repoRoot === "string" &&
    typeof mr.remoteName === "string"
  );
}

class ReviewComment implements vscode.Comment {
  readonly id: string;
  readonly parent: vscode.CommentThread;
  savedBody: string;
  body: string | vscode.MarkdownString;
  mode: vscode.CommentMode;
  author: vscode.CommentAuthorInformation;

  constructor(id: string, parent: vscode.CommentThread, body: string) {
    this.id = id;
    this.parent = parent;
    this.savedBody = body;
    this.body = new vscode.MarkdownString(body);
    this.mode = vscode.CommentMode.Preview;
    this.author = { name: "You" };
  }
}

interface ReviewComparison {
  label: string;
  key: string;
  diffMode?: ReviewDiffMode;
  baseCommit?: string | null;
  leftCommit?: string | null;
  targetCommit?: string | null;
  headCommit?: string | null;
}

interface DraftMeta {
  uri: string;
  reviewContext?: ReviewComparison;
  startLine: number | null;
  endLine: number | null;
  startChar: number;
  endChar: number;
}

interface PersistedReviewDraft {
  uri: string;
  reviewContext?: ReviewComparison;
  filePath: string;
  startLine: number | null;
  endLine: number | null;
  startChar: number;
  endChar: number;
  body: string;
  languageId?: string;
  codeSnippet?: string;
  isDirectory?: boolean;
}

interface PendingSelection {
  reviewContext?: ReviewComparison;
  range: vscode.Range;
  code: string;
  startLine: number;
  endLine: number;
  languageId?: string;
}

interface ExtensionConfig {
  home: string;
  boardUrl: string;
  pollIntervalMs: number;
  notifyQuestions: NotifyQuestionsMode;
  reviewDiffMode: ReviewDiffMode;
}

function readConfig(): ExtensionConfig {
  const cfg = vscode.workspace.getConfiguration("flotilla");
  const notify = cfg.get<string>("notifyQuestions", "matched");
  const notifyQuestions: NotifyQuestionsMode =
    notify === "all" || notify === "off" || notify === "matched" ? notify : "matched";
  return {
    home: cfg.get<string>("home", ""),
    boardUrl: cfg.get<string>("boardUrl", "http://127.0.0.1:8005"),
    pollIntervalMs: cfg.get<number>("pollIntervalMs", 3000),
    notifyQuestions,
    reviewDiffMode: cfg.get<string>(REVIEW_MODE_SETTING, "tips") === "mergeBase" ? "mergeBase" : "tips",
  };
}

function severityLabel(severity: vscode.DiagnosticSeverity): string {
  switch (severity) {
    case vscode.DiagnosticSeverity.Error:
      return "Error";
    case vscode.DiagnosticSeverity.Warning:
      return "Warning";
    case vscode.DiagnosticSeverity.Information:
      return "Information";
    case vscode.DiagnosticSeverity.Hint:
      return "Hint";
    default:
      return "Diagnostic";
  }
}

type WaitingPrompt =
  | (OpenQuestion & { kind: "ask_user"; session: string })
  | { kind: "permission"; session: string; id: string; ts: string | null; tool: string | null;
      question: string; options: string[]; prompt: string }
  | { kind: "native_question"; session: string; id: string; ts: string | null };

function fileStatusLabel(file: ChangedFile): string {
  switch (file.status) {
    case "A":
      return "Added";
    case "D":
      return "Deleted";
    case "R":
      return file.oldPath ? `Renamed from \`${file.oldPath}\`` : "Renamed";
    case "U":
      return "Untracked";
    default:
      return "Modified";
  }
}

function reviewComparison(snapshot: BranchReviewSnapshot): ReviewComparison {
  const {
    repoRoot, branch, baseBranch, baseCommit, leftCommit, diffMode, targetBranch, targetCommit, headCommit,
  } = snapshot;
  return {
    label: `${path.basename(repoRoot)}: ${formatReviewScope(snapshot)}`,
    key: JSON.stringify([repoRoot, baseBranch, targetBranch, targetBranch === null ? branch : null,
      diffMode, baseCommit, leftCommit, targetCommit, headCommit]),
    diffMode,
    baseCommit,
    leftCommit,
    targetCommit,
    headCommit,
  };
}

function isReviewComparison(value: unknown): value is ReviewComparison {
  if (typeof value !== "object" || value === null ||
      !("key" in value) || typeof value.key !== "string" ||
      !("label" in value) || typeof value.label !== "string") {
    return false;
  }
  if (!("diffMode" in value)) {
    return true;
  }
  const fields = value as Record<string, unknown>;
  return (value.diffMode === "tips" || value.diffMode === "mergeBase") &&
    ["baseCommit", "leftCommit", "targetCommit", "headCommit"].every(
      (key) => fields[key] === null || typeof fields[key] === "string",
    );
}

function reviewComparisonLabel(comparison: ReviewComparison): string {
  const { label, diffMode } = comparison;
  const uncommitted = /^((?:.*: )?)(?:Uncommitted \(mergeBase\)|uncommitted on \S+)$/.exec(label);
  if (uncommitted) {
    return `${uncommitted[1]}Uncommitted (since split)`;
  }
  const dotted = /^((?:.*: )?)(\S+?)(\.{2,3})(\S+)( \(Working Tree\))?$/.exec(label);
  if (!dotted) {
    return label;
  }
  const [, prefix, baseBranch, dots, branch, workingTreeSuffix] = dotted;
  let workingTree = Boolean(workingTreeSuffix);
  if (!diffMode && !workingTree) {
    // Older drafts only recorded the target commit in the comparison key.
    try {
      const key: unknown = JSON.parse(comparison.key);
      workingTree = Array.isArray(key) && key.length === 5 && key[4] === null;
    } catch {
      // An unknown key format does not identify a Working Tree comparison.
    }
  }
  return prefix + formatReviewScope({
    baseBranch, branch, targetBranch: workingTree ? null : branch,
    diffMode: diffMode ?? (dots === "..." ? "mergeBase" : "tips"),
  });
}

function reviewContextText(comparison: ReviewComparison): string {
  const { baseCommit, leftCommit, targetCommit, headCommit } = comparison;
  return [
    reviewComparisonLabel(comparison),
    baseCommit && `base ${baseCommit}`,
    targetCommit ? `target ${targetCommit}` : headCommit && `Working Tree HEAD ${headCommit}`,
    leftCommit && leftCommit !== baseCommit && `left ${leftCommit}`,
  ].filter(Boolean).join(" · ");
}

function buildBranchDiffUris(
  snapshot: BranchReviewSnapshot,
  file: ChangedFile,
): { fileUri: vscode.Uri; leftUri?: vscode.Uri; rightUri?: vscode.Uri; title: string } {
  const ref = snapshot.leftCommit ?? "";
  const reviewContext = JSON.stringify(reviewComparison(snapshot));
  const targetCommit = snapshot.targetCommit ?? null;
  const scope = formatReviewScope(snapshot);
  const fileUri = vscode.Uri.file(path.join(snapshot.repoRoot, file.relPath));
  const oldPath = file.status === "R" ? file.oldPath : undefined;
  const leftUri = file.status === "A" || file.status === "U"
    ? undefined
    : vscode.Uri.from(buildBaseUriComponents({
        repoRoot: snapshot.repoRoot, ref, relPath: oldPath ?? file.relPath, empty: !ref, reviewContext,
      }));
  const rightUri = file.status === "D"
    ? undefined
    : targetCommit === null
      ? fileUri
      : vscode.Uri.from(buildBaseUriComponents({
          repoRoot: snapshot.repoRoot, ref: targetCommit, relPath: file.relPath, reviewContext,
        }));
  const label = oldPath ? `${oldPath} → ${file.relPath}` : file.relPath;
  const detail = leftUri && rightUri ? scope : `${fileStatusLabel(file)} · ${scope}`;
  return { fileUri, leftUri, rightUri, title: `${label} (${detail})` };
}

let activeCleanup: (() => void) | null = null;

export function activate(context: vscode.ExtensionContext): void {
  activeCleanup?.();

  let config = readConfig();
  let client = new FlotillaClient(path.join(resolveFlotillaHome(config.home), "state", "flotilla.sock"));
  let pinnedName: string | null = context.workspaceState.get<string>(PINNED_SESSION_KEY) ?? null;
  let snapshot: BoardSnapshot = { sessions: {} };
  let openQuestions: OpenQuestion[] = [];
  let lastError: Error | null = null;
  let currentMatch: MatchResult = { kind: "none", name: null, session: null, candidates: [] };

  const reviewStore = new ReviewCommentStore();
  const draftMetaById = new Map<string, DraftMeta>();
  const threadsById = new Map<string, vscode.CommentThread>();
  const pendingSelectionByThread = new Map<vscode.CommentThread, PendingSelection>();
  const sendingDraftIds = new Set<string>();
  let sendingAllReview = false;
  let commentsHidden = context.workspaceState.get<boolean>(REVIEW_HIDDEN_KEY) === true;
  const reviewRoundStore = new ReviewRoundStore(
    context.workspaceState.get<Record<string, ReviewRoundCheckpoint>>(REVIEW_ROUNDS_KEY),
  );
  const submittedThreadStore = new SubmittedReviewThreadStore(
    context.workspaceState.get<SubmittedReviewThread[]>(SUBMITTED_THREADS_KEY),
  );
  const submittedThreadsById = new Map<string, vscode.CommentThread>();
  const submittedThreadIdByThread = new WeakMap<vscode.CommentThread, string>();
  const savedDismissedInbox = context.workspaceState.get<Record<string, string>>(DISMISSED_INBOX_KEY);
  const dismissedInbox: Record<string, string> =
    savedDismissedInbox && typeof savedDismissedInbox === "object" ? { ...savedDismissedInbox } : {};
  let reviewSinceLastRound = false;
  let reviewInboxEntries: ReviewInboxEntry[] = [];
  const reviewInboxEmitter = new vscode.EventEmitter<ReviewInboxEntry | undefined | void>();
  let sessionArtifacts: SessionArtifacts | null = null;
  let sessionArtifactsSessionName: string | null = null;
  let sessionArtifactsSessionDir: string | null = null;
  let sessionFilesLoadSeq = 0;
  const sessionFilesEmitter = new vscode.EventEmitter<SessionFileNode | undefined | void>();
  const viewedStore = new ViewedFilesStore(
    context.workspaceState.get<Record<string, string>>(REVIEW_VIEWED_KEY),
  );
  let configuredReviewRepo: string | null = context.workspaceState.get<string>(REVIEW_REPO_KEY) ?? null;
  let configuredReviewBase: string | null = context.workspaceState.get<string>(REVIEW_BASE_KEY) ?? null;
  let configuredReviewTarget = context.workspaceState.get<string>(REVIEW_TARGET_KEY) ?? null;
  const savedReviewMode = context.workspaceState.get<string>(REVIEW_MODE_KEY);
  let reviewDiffMode: ReviewDiffMode =
    savedReviewMode === "tips" || savedReviewMode === "mergeBase" ? savedReviewMode : config.reviewDiffMode;
  let groupByFolder = context.workspaceState.get<boolean>(REVIEW_GROUP_KEY) === true;
  const savedActiveMr = context.workspaceState.get<unknown>(ACTIVE_MR_KEY);
  let activeMr: ActiveGitLabMr | null = isActiveGitLabMr(savedActiveMr) ? savedActiveMr : null;
  let externalReviewRepo: string | null = activeMr?.repoRoot ?? null;
  let reviewingWorkingTree = configuredReviewTarget === null && activeMr === null;
  let discoveredRepoCount = 0;
  let reviewSnapshot: BranchReviewSnapshot | null = null;
  const snapshotByFile = new WeakMap<ChangedFile, BranchReviewSnapshot>();
  let reviewLoadSeq = 0;
  let saveRefreshTimer: ReturnType<typeof setTimeout> | null = null;
  const branchReviewEmitter = new vscode.EventEmitter<ReviewNode | undefined | void>();
  const notifier = new QuestionNotifier();
  const reviewDecoration = vscode.window.createTextEditorDecorationType({
    backgroundColor: new vscode.ThemeColor("editor.findMatchHighlightBackground"),
    borderRadius: "2px",
    overviewRulerColor: new vscode.ThemeColor("editorOverviewRuler.infoForeground"),
  });

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  statusBar.command = "flotilla.showMenu";
  statusBar.show();

  const knownSpecPaths = (): string[] => sessionArtifacts?.specs.map((item) => item.path) ?? [];

  const isMarkdownSpecUri = (uri: vscode.Uri): boolean => {
    if (uri.scheme !== "file") {
      return false;
    }
    const filePath = uriToFilePath(uri);
    const sessionDir = sessionArtifactsSessionDir ?? currentMatch.session?.dir ?? null;
    if (isSpecFilePath(filePath, sessionDir, knownSpecPaths())) {
      return true;
    }
    if (reviewSnapshot?.repoRoot && isSpecFilePath(filePath, reviewSnapshot.repoRoot)) {
      return true;
    }
    return false;
  };

  const specContextForUri = (uri: vscode.Uri): ReviewComparison => {
    const filePath = uriToFilePath(uri);
    let canonicalPath = path.resolve(filePath);
    try {
      canonicalPath = fs.realpathSync(canonicalPath);
    } catch {
      // Keep resolved path.
    }
    const baseDir =
      sessionArtifactsSessionDir ?? currentMatch.session?.dir ?? reviewSnapshot?.repoRoot ?? null;
    const relPath = formatPathForSession(filePath, baseDir).split(path.sep).join("/");
    return {
      label: `Spec: ${relPath}`,
      key: `spec:${canonicalPath}`,
    };
  };

  const commentController = vscode.comments.createCommentController("flotilla-review", "Flotilla Review");
  commentController.options = {
    prompt: "Add a review comment for Flotilla…",
    placeHolder: "Type your review comment",
  };
  commentController.commentingRangeProvider = {
    provideCommentingRanges(document: vscode.TextDocument): vscode.Range[] {
      if (document.lineCount === 0) {
        return [];
      }
      const scheme = document.uri.scheme;
      if (scheme === BASE_URI_SCHEME) {
        const parsed = parseBaseUriQuery(document.uri.query);
        if (!parsed || parsed.empty) {
          return [];
        }
        return [new vscode.Range(0, 0, document.lineCount - 1, 0)];
      }
      if (scheme === "file" && isMarkdownSpecUri(document.uri)) {
        return [new vscode.Range(0, 0, document.lineCount - 1, 0)];
      }
      if ((scheme !== "file" && scheme !== "git") || workingTreeReviewForUri(document.uri)) {
        return [];
      }
      return [new vscode.Range(0, 0, document.lineCount - 1, 0)];
    },
  };

  const submittedCommentController = vscode.comments.createCommentController(
    "flotilla-review-threads",
    "Flotilla Review Threads",
  );

  const formatThreadLabel = (meta: Pick<DraftMeta, "startLine" | "endLine">): string => {
    const target = currentMatch.name ? `→ ${currentMatch.name}` : "Pending";
    if (meta.startLine === null || meta.endLine === null) {
      return target;
    }
    const loc =
      meta.startLine === meta.endLine ? `L${meta.startLine}` : `L${meta.startLine}–L${meta.endLine}`;
    return `${target} · ${loc}`;
  };

  const formatSubmittedThreadLabel = (entry: SubmittedReviewThread): string => {
    const statusTag = formatThreadStatusLabel(entry.status);
    const loc =
      entry.startLine !== null && entry.endLine !== null
        ? entry.startLine === entry.endLine
          ? ` · L${entry.startLine}`
          : ` · L${entry.startLine}–L${entry.endLine}`
        : "";
    const sha = entry.commitRef ? ` (${entry.commitRef.slice(0, 7)})` : "";
    return `${statusTag} → ${entry.sessionName}${loc}${sha}`;
  };

  const buildSubmittedThreadComments = (entry: SubmittedReviewThread): vscode.Comment[] => {
    const list: vscode.Comment[] = [
      {
        body: new vscode.MarkdownString(entry.body),
        mode: vscode.CommentMode.Preview,
        author: { name: "You" },
      },
    ];
    if (entry.agentReply && entry.agentReply.trim().length > 0) {
      list.push({
        body: new vscode.MarkdownString(entry.agentReply),
        mode: vscode.CommentMode.Preview,
        author: { name: entry.sessionName },
        label: entry.commitRef ? `Commit ${entry.commitRef.slice(0, 7)}` : undefined,
      });
    }
    return list;
  };

  const disposeSubmittedThread = (id: string): void => {
    const existing = submittedThreadsById.get(id);
    if (existing) {
      submittedThreadsById.delete(id);
      existing.dispose();
    }
  };

  const disposeAllSubmittedThreads = (): void => {
    for (const thread of submittedThreadsById.values()) {
      thread.dispose();
    }
    submittedThreadsById.clear();
  };

  const mountOrUpdateSubmittedThread = (entry: SubmittedReviewThread): void => {
    if (entry.status === "resolved" || entry.isDirectory) {
      disposeSubmittedThread(entry.id);
      return;
    }
    const existing = submittedThreadsById.get(entry.id);
    if (existing) {
      existing.label = formatSubmittedThreadLabel(entry);
      existing.contextValue = `flotilla-thread-${entry.status}`;
      existing.comments = buildSubmittedThreadComments(entry);
      return;
    }
    const startLineIdx = entry.startLine !== null ? Math.max(0, entry.startLine - 1) : 0;
    const endLineIdx = entry.endLine !== null ? Math.max(startLineIdx, entry.endLine - 1) : startLineIdx;
    const thread = submittedCommentController.createCommentThread(
      vscode.Uri.parse(entry.uri),
      new vscode.Range(startLineIdx, 0, endLineIdx, 0),
      [],
    );
    thread.canReply = false;
    thread.label = formatSubmittedThreadLabel(entry);
    thread.contextValue = `flotilla-thread-${entry.status}`;
    thread.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    thread.comments = buildSubmittedThreadComments(entry);
    submittedThreadsById.set(entry.id, thread);
    submittedThreadIdByThread.set(thread, entry.id);
  };

  const persistSubmittedThreads = (notifyInbox = true): void => {
    void context.workspaceState.update(SUBMITTED_THREADS_KEY, submittedThreadStore.toJSON());
    void vscode.commands.executeCommand(
      "setContext",
      "flotilla.hasSubmittedReviewThreads",
      submittedThreadStore.list().length > 0,
    );
    if (notifyInbox) {
      syncReviewInbox();
    }
  };

  const restoreSubmittedThreads = (): void => {
    if (!commentsHidden) {
      for (const entry of submittedThreadStore.list()) {
        if (entry.status !== "resolved") {
          mountOrUpdateSubmittedThread(entry);
        }
      }
    }
    void vscode.commands.executeCommand(
      "setContext",
      "flotilla.hasSubmittedReviewThreads",
      submittedThreadStore.list().length > 0,
    );
  };

  const persistReviewState = (): void => {
    const drafts: PersistedReviewDraft[] = [];
    for (const item of reviewStore.list()) {
      const meta = draftMetaById.get(item.id);
      if (!meta) {
        continue;
      }
      drafts.push({
        uri: meta.uri,
        reviewContext: meta.reviewContext,
        filePath: item.filePath,
        startLine: item.startLine,
        endLine: item.endLine,
        startChar: meta.startChar,
        endChar: meta.endChar,
        body: item.body,
        languageId: item.languageId,
        codeSnippet: item.codeSnippet,
        isDirectory: item.isDirectory,
      });
    }
    void context.workspaceState.update(REVIEW_DRAFTS_KEY, drafts);
    void context.workspaceState.update(REVIEW_HIDDEN_KEY, commentsHidden);
  };

  const syncReviewDecorations = (): void => {
    for (const editor of vscode.window.visibleTextEditors) {
      if (commentsHidden) {
        editor.setDecorations(reviewDecoration, []);
        continue;
      }
      const editorUri = editor.document.uri.toString();
      const ranges: vscode.Range[] = [];
      for (const meta of draftMetaById.values()) {
        if (meta.uri === editorUri && meta.startLine !== null && meta.endLine !== null) {
          ranges.push(new vscode.Range(meta.startLine - 1, meta.startChar, meta.endLine - 1, meta.endChar));
        }
      }
      editor.setDecorations(reviewDecoration, ranges);
    }
  };

  let reviewInboxView: vscode.TreeView<ReviewInboxEntry> | null = null;
  let sessionFilesView: vscode.TreeView<SessionFileNode> | null = null;

  const syncReviewInbox = (): void => {
    reviewInboxEntries = buildReviewInbox({
      sessions: snapshot.sessions,
      openQuestions,
      drafts: reviewStore.list(),
      threads: submittedThreadStore.list(),
      rounds: reviewRoundStore.list(),
      dismissed: dismissedInbox,
    });
    if (reviewInboxView) {
      reviewInboxView.description = reviewInboxEntries.length > 0 ? `${reviewInboxEntries.length}` : undefined;
      reviewInboxView.message = reviewInboxEntries.length === 0 ? "No reviews waiting." : undefined;
    }
    reviewInboxEmitter.fire();
  };

  const refreshSessionFiles = async (activeClient: FlotillaClient = client): Promise<void> => {
    const matchedName = currentMatch.name;
    const matchedSession = currentMatch.session;
    if (!matchedName || !matchedSession) {
      sessionArtifacts = null;
      sessionArtifactsSessionName = null;
      sessionArtifactsSessionDir = null;
      if (sessionFilesView) {
        sessionFilesView.description = undefined;
        sessionFilesView.message = "No session matched.";
      }
      sessionFilesEmitter.fire();
      return;
    }
    const seq = ++sessionFilesLoadSeq;
    const sessionDir = matchedSession.dir ?? null;
    let next: SessionArtifacts | null = null;
    try {
      next = await activeClient.artifacts(matchedName);
    } catch (err) {
      if (
        sessionDir &&
        (isUnknownArtifactsOpError(err) || (err instanceof FlotillaSocketError && err.kind === "down"))
      ) {
        next = await discoverArtifactsFromDisk(sessionDir);
      } else {
        next = null;
      }
    }
    if (disposed || seq !== sessionFilesLoadSeq || activeClient !== client) {
      return;
    }
    sessionArtifacts = next;
    sessionArtifactsSessionName = matchedName;
    sessionArtifactsSessionDir = sessionDir;
    const hasAny =
      next !== null &&
      (next.specs.length > 0 ||
        next.starred.length > 0 ||
        next.docs.length > 0 ||
        next.decision_log !== null);
    if (sessionFilesView) {
      sessionFilesView.description = matchedName;
      sessionFilesView.message = hasAny ? undefined : `No specs or starred files for ${matchedName}.`;
    }
    sessionFilesEmitter.fire();
  };

  const syncReviewContext = (persist = true): void => {
    void vscode.commands.executeCommand("setContext", "flotilla.hasReviewComments", reviewStore.count() > 0);
    void vscode.commands.executeCommand("setContext", "flotilla.reviewCommentsHidden", commentsHidden);
    syncReviewDecorations();
    if (persist) {
      persistReviewState();
      branchReviewEmitter.fire();
      sessionFilesEmitter.fire();
      syncReviewInbox();
    }
  };

  const disposePendingSelectionThreads = (): void => {
    for (const thread of pendingSelectionByThread.keys()) {
      thread.dispose();
    }
    pendingSelectionByThread.clear();
  };

  const disposeAllThreads = (): void => {
    for (const thread of threadsById.values()) {
      thread.dispose();
    }
    threadsById.clear();
    disposePendingSelectionThreads();
  };

  const mountThreadForDraft = (draft: { id: string; body: string }, meta: DraftMeta): void => {
    if (threadsById.has(draft.id) || meta.startLine === null || meta.endLine === null) {
      return;
    }
    const thread = commentController.createCommentThread(
      vscode.Uri.parse(meta.uri),
      new vscode.Range(meta.startLine - 1, 0, meta.endLine - 1, 0),
      [],
    );
    thread.canReply = false;
    thread.label = formatThreadLabel(meta);
    thread.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    thread.comments = [new ReviewComment(draft.id, thread, draft.body)];
    threadsById.set(draft.id, thread);
  };

  const restoreSavedDrafts = (): void => {
    const saved = context.workspaceState.get<PersistedReviewDraft[]>(REVIEW_DRAFTS_KEY);
    if (Array.isArray(saved)) {
      for (const item of saved) {
        if (!item || typeof item.body !== "string" || typeof item.uri !== "string" || typeof item.filePath !== "string") {
          continue;
        }
        const startLine = typeof item.startLine === "number" ? item.startLine : null;
        const endLine = typeof item.endLine === "number" ? item.endLine : null;
        const draft = reviewStore.add({
          filePath: item.filePath,
          startLine,
          endLine,
          body: item.body,
          languageId: item.languageId,
          codeSnippet: item.codeSnippet,
          isDirectory: item.isDirectory === true ? true : undefined,
        });
        const meta: DraftMeta = {
          uri: item.uri,
          reviewContext: isReviewComparison(item.reviewContext) ? item.reviewContext : undefined,
          startLine,
          endLine,
          startChar: typeof item.startChar === "number" ? item.startChar : 0,
          endChar: typeof item.endChar === "number" ? item.endChar : 0,
        };
        draftMetaById.set(draft.id, meta);
        if (!commentsHidden) {
          mountThreadForDraft(draft, meta);
        }
      }
    }
    syncReviewContext(false);
  };
  restoreSavedDrafts();
  restoreSubmittedThreads();

  const getTargetPaths = (): string[] => {
    const targets: string[] = [];
    const editor = vscode.window.activeTextEditor;
    if (
      editor &&
      (editor.document.uri.scheme === "file" ||
        editor.document.uri.scheme === "git" ||
        (editor.document.uri.scheme === BASE_URI_SCHEME &&
          !parseBaseUriQuery(editor.document.uri.query)?.empty))
    ) {
      const editorPath = uriToFilePath(editor.document.uri);
      if (editorPath) {
        targets.push(editorPath);
      }
    }
    for (const folder of vscode.workspace.workspaceFolders ?? []) {
      if (folder.uri.fsPath) {
        targets.push(folder.uri.fsPath);
      }
    }
    return targets;
  };

  const updateStatusBar = (triggerArtifactsRefresh = true): void => {
    const prevName = currentMatch.name;
    const prevDir = currentMatch.session?.dir ?? null;
    currentMatch = matchSession(snapshot.sessions, getTargetPaths(), pinnedName);
    statusBar.text = formatStatusBar(currentMatch, openQuestions, lastError);
    statusBar.tooltip = formatTooltip(currentMatch, openQuestions, lastError);
    for (const [id, thread] of threadsById.entries()) {
      const meta = draftMetaById.get(id);
      if (meta) {
        thread.label = formatThreadLabel(meta);
      }
    }
    const nextDir = currentMatch.session?.dir ?? null;
    if (triggerArtifactsRefresh && (currentMatch.name !== prevName || nextDir !== prevDir)) {
      void refreshSessionFiles();
    }
  };

  const answerOneQuestion = async (question: OpenQuestion): Promise<void> => {
    const title = `${question.id} (${question.session ?? "forgotten"})`;
    let payload: string | string[];

    if (question.options.length === 0) {
      const text = await vscode.window.showInputBox({ title, prompt: question.question });
      if (!text || text.trim().length === 0) {
        return;
      }
      payload = text.trim();
    } else if (question.multi) {
      const items = [
        ...question.options.map((label) => ({ label, isCustom: false })),
        { label: "Custom answer…", isCustom: true },
      ];
      const picked = await vscode.window.showQuickPick(items, {
        title,
        placeHolder: question.question,
        canPickMany: true,
      });
      if (!picked || picked.length === 0) {
        return;
      }
      const selected = picked.filter((item) => !item.isCustom).map((item) => item.label);
      if (picked.some((item) => item.isCustom)) {
        const custom = await vscode.window.showInputBox({ title, prompt: question.question });
        if (custom === undefined) {
          return;
        }
        if (custom.trim().length > 0) {
          selected.push(custom.trim());
        }
      }
      if (selected.length === 0) {
        return;
      }
      payload = selected;
    } else {
      const items = [
        ...question.options.map((label, index) => ({ label, index })),
        { label: "Custom answer…", index: -1 },
      ];
      const picked = await vscode.window.showQuickPick(items, {
        title,
        placeHolder: question.question,
      });
      if (!picked) {
        return;
      }
      if (picked.index >= 0) {
        payload = String(picked.index + 1);
      } else {
        const custom = await vscode.window.showInputBox({ title, prompt: question.question });
        if (!custom || custom.trim().length === 0) {
          return;
        }
        payload = custom.trim();
      }
    }

    try {
      const reply = await client.answer(question.id, payload);
      void vscode.window.showInformationMessage(`Flotilla: ${reply}`);
      void poller.triggerNow();
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    }
  };

  let disposed = false;
  let refreshPending = false;

  const reconcileSubmittedThreads = async (activeClient: FlotillaClient): Promise<void> => {
    const openThreads = submittedThreadStore
      .list()
      .filter((item) => item.status === "sent" || item.status === "agent_responded");
    if (openThreads.length === 0) {
      return;
    }
    const bySession = new Map<string, SubmittedReviewThread[]>();
    for (const thread of openThreads) {
      const list = bySession.get(thread.sessionName);
      if (list) {
        list.push(thread);
      } else {
        bySession.set(thread.sessionName, [thread]);
      }
    }
    let changed = false;
    for (const [sessionName, sessionThreads] of bySession.entries()) {
      if (disposed || activeClient !== client) {
        return;
      }
      let chatText = "";
      try {
        chatText = await activeClient.chat(sessionName, 20);
      } catch {
        // Ignore gracefully when offline or chat op is unsupported.
      }
      if (disposed || activeClient !== client) {
        return;
      }
      const chatEntries = parseChatTranscript(chatText);
      const sess = snapshot.sessions[sessionName];
      const isIdle = Boolean(sess && sess.running && sess.status === "idle");

      for (const thread of sessionThreads) {
        if (disposed || activeClient !== client) {
          return;
        }
        const currentThread = submittedThreadStore.get(thread.id);
        if (!currentThread || currentThread.status === "resolved") {
          continue;
        }
        const repoDir = currentThread.repoRoot || sess?.worktree?.path || sess?.dir || null;
        const verifyCommit = repoDir
          ? async (sha: string): Promise<string | null> => {
              try {
                const out = await execGit(
                  ["rev-parse", "--verify", "--quiet", `${sha}^{commit}`],
                  repoDir,
                );
                return out.trim() || null;
              } catch {
                return null;
              }
            }
          : undefined;
        const findTouchingCommit = repoDir
          ? async (sentBaseCommit: string, relPath: string): Promise<string | null> => {
              try {
                const out = await execGit(
                  ["log", "-n", "1", "--format=%H", `${sentBaseCommit}..HEAD`, "--", relPath],
                  repoDir,
                );
                return out.trim() || null;
              } catch {
                return null;
              }
            }
          : undefined;

        const update = await reconcileThreadWithChat(
          currentThread,
          chatEntries,
          isIdle,
          verifyCommit,
          findTouchingCommit,
        );
        if (disposed || activeClient !== client) {
          return;
        }
        if (update) {
          const updated = submittedThreadStore.recordAgentReply(currentThread.id, update);
          if (updated) {
            changed = true;
            if (!commentsHidden) {
              mountOrUpdateSubmittedThread(updated);
            }
          }
        }
      }
    }
    if (changed) {
      persistSubmittedThreads(false);
    }
  };

  const refresh = async (): Promise<void> => {
    const activeClient = client;
    try {
      const [board, questions] = await Promise.all([activeClient.board(), activeClient.questions()]);
      if (disposed || activeClient !== client) {
        return;
      }
      snapshot = board;
      openQuestions = questions;
      lastError = null;
      const prevArtifactsSession = sessionArtifactsSessionName;
      const prevArtifactsDir = sessionArtifactsSessionDir;
      updateStatusBar(false);
      const fresh = notifier.check(openQuestions, currentMatch.name, config.notifyQuestions);
      for (const question of fresh) {
        const preview = question.question.replace(/\s+/g, " ").trim();
        const prompt = `Flotilla (${question.session}): ${preview.length > 100 ? `${preview.slice(0, 99)}…` : preview}`;
        void vscode.window.showInformationMessage(prompt, "Answer").then((choice) => {
          if (!disposed && choice === "Answer") {
            void answerOneQuestion(question);
          }
        });
      }
      await reconcileSubmittedThreads(activeClient);
      if (disposed || activeClient !== client) {
        return;
      }
      syncReviewInbox();
      if (
        currentMatch.name !== prevArtifactsSession ||
        (currentMatch.session?.dir ?? null) !== prevArtifactsDir ||
        (currentMatch.name !== null && sessionArtifacts === null)
      ) {
        await refreshSessionFiles(activeClient);
      }
    } catch (err) {
      if (disposed || activeClient !== client) {
        return;
      }
      lastError = err instanceof Error ? err : new Error(String(err));
      updateStatusBar(false);
      syncReviewInbox();
    } finally {
      if (!disposed && refreshPending) {
        refreshPending = false;
        void refresh();
      }
    }
  };

  const poller = new Poller(refresh, config.pollIntervalMs);
  poller.setFocused(vscode.window.state?.focused ?? true);

  const pickSession = async (
    names: string[],
    placeHolder: string,
    includeAutoMatch = false,
  ): Promise<{ action: "auto" } | { action: "session"; name: string } | null> => {
    type SessionPickItem = vscode.QuickPickItem & {
      action: "auto" | "session";
      sessionName?: string;
    };
    const items: SessionPickItem[] = [];
    if (includeAutoMatch) {
      items.push({
        label: "Auto-match workspace",
        description: "Clear pinned session",
        action: "auto",
      });
    }
    for (const name of names) {
      const session = snapshot.sessions[name];
      items.push({
        label: name,
        description: session?.dir ?? undefined,
        detail: session ? `${session.running ? session.status : session.hibernated ? "sleeping" : "stopped"}` : undefined,
        action: "session",
        sessionName: name,
      });
    }
    const picked = await vscode.window.showQuickPick(items, { placeHolder });
    if (!picked) {
      return null;
    }
    if (picked.action === "auto") {
      return { action: "auto" };
    }
    return { action: "session", name: picked.sessionName! };
  };

  const resolveTargetSession = async (reviewPath?: string): Promise<{ name: string; session: BoardSession } | null> => {
    if (Object.keys(snapshot.sessions).length === 0) {
      await refresh();
    }
    const match = reviewPath ? matchSession(snapshot.sessions, [reviewPath], pinnedName) : currentMatch;
    if (match.kind === "matched" || match.kind === "pinned") {
      return { name: match.name, session: match.session };
    }
    const candidates = match.kind === "ambiguous" ? match.candidates : Object.keys(snapshot.sessions).sort();
    if (candidates.length === 0) {
      void vscode.window.showWarningMessage("Flotilla: No sessions available.");
      return null;
    }
    const choice = await pickSession(candidates, "Select a Flotilla session");
    if (!choice || choice.action !== "session") {
      return null;
    }
    const session = snapshot.sessions[choice.name];
    return session ? { name: choice.name, session } : null;
  };

  const openInBrowser = async (): Promise<void> => {
    const url = sessionUrl(config.boardUrl, currentMatch.name, currentMatch.session);
    await vscode.env.openExternal(vscode.Uri.parse(url));
  };

  const switchSession = async (): Promise<void> => {
    if (Object.keys(snapshot.sessions).length === 0) {
      await refresh();
    }
    const names = Object.keys(snapshot.sessions).sort((a, b) => {
      const aRun = snapshot.sessions[a].running && snapshot.sessions[a].kind === "sdk" ? 0 : 1;
      const bRun = snapshot.sessions[b].running && snapshot.sessions[b].kind === "sdk" ? 0 : 1;
      return aRun - bRun || a.localeCompare(b);
    });
    if (names.length === 0 && pinnedName === null) {
      void vscode.window.showWarningMessage("Flotilla: No sessions available.");
      return;
    }
    const choice = await pickSession(names, "Switch or pin a Flotilla session", pinnedName !== null);
    if (!choice) {
      return;
    }
    pinnedName = choice.action === "auto" ? null : choice.name;
    await context.workspaceState.update(PINNED_SESSION_KEY, pinnedName);
    updateStatusBar();
  };

  const openSessionInNewWindow = async (): Promise<void> => {
    const target = await resolveTargetSession();
    if (!target) {
      return;
    }
    if (!target.session.dir) {
      void vscode.window.showWarningMessage("Flotilla: No session directory.");
      return;
    }
    await vscode.commands.executeCommand("vscode.openFolder", vscode.Uri.file(target.session.dir), { forceNewWindow: true });
  };

  const answerQuestion = async (oldest = false): Promise<void> => {
    try {
      const { message } = await client.request({ op: "waiting" });
      const rows: WaitingPrompt[] = JSON.parse(message);
      if (!rows.length) {
        void vscode.window.showInformationMessage("Flotilla: No open questions.");
        return;
      }
      let row: WaitingPrompt;
      if (oldest) {
        const time = (q: WaitingPrompt) => q.ts ? Date.parse(q.ts) : Infinity;
        row = rows.sort((a, b) => time(a) - time(b))[0];
      } else {
        const matched = (q: WaitingPrompt) => Number(q.session === currentMatch.name);
        const items = rows.sort((a, b) => matched(b) - matched(a)).map((q) => ({
          label: `${q.id} · ${q.session}`,
          description: q.kind === "permission" ? q.tool ?? "Permission"
            : q.kind === "native_question" ? "Open in Flotilla"
            : q.multi ? "multi-select" : q.options.length ? `${q.options.length} options` : "free-text",
          detail: q.kind === "native_question" ? undefined : q.question,
          question: q,
        }));
        const picked = await vscode.window.showQuickPick(items, {
          placeHolder: "Select an open Flotilla question to answer",
          matchOnDescription: true,
          matchOnDetail: true,
        });
        if (!picked) {
          return;
        }
        row = picked.question;
      }
      if (row.kind === "ask_user") {
        await answerOneQuestion(row);
      } else if (row.kind === "native_question") {
        const board = await client.board();
        const url = sessionUrl(config.boardUrl, row.session, board.sessions[row.session]);
        await vscode.env.openExternal(vscode.Uri.parse(url));
      } else {
        const { session, tool, question, options, id, ts, prompt } = row;
        const choice = await vscode.window.showQuickPick(options.map((label) => ({ label, detail: question })), {
          title: `${session} · ${tool ?? "Permission"}`,
          placeHolder: question,
        });
        if (!choice) {
          return;
        }
        const reply = await client.request({ op: "answer_permission", name: session, id, ts, prompt, answer: choice.label });
        void vscode.window.showInformationMessage(`Flotilla: ${reply.message}`);
        void poller.triggerNow();
      }
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    }
  };

  const withLiveLineRange = (draft: DraftReviewComment): DraftReviewComment => {
    if (draft.startLine === null || draft.endLine === null) {
      return draft;
    }
    const range = threadsById.get(draft.id)?.range;
    if (!range) {
      return draft;
    }
    const startLine = range.start.line + 1;
    const endLine = Math.max(startLine, range.end.line + 1);
    return { ...draft, startLine, endLine };
  };

  const addResourceToReview = async (arg?: vscode.Uri | ChangedFile | SessionFileNode): Promise<void> => {
    let targetUri: vscode.Uri | undefined;
    let sourceSnapshot: BranchReviewSnapshot | undefined;
    if (arg && "scheme" in arg && "fsPath" in arg) {
      targetUri = arg;
    } else if (arg && "kind" in arg) {
      if (arg.kind !== "file") {
        return;
      }
      if (arg.missing) {
        void vscode.window.showWarningMessage(`Flotilla: File is missing: ${arg.displayPath}`);
        return;
      }
      targetUri = vscode.Uri.file(arg.absPath);
    } else if (arg && "relPath" in arg) {
      sourceSnapshot = snapshotByFile.get(arg) ?? reviewSnapshot ?? undefined;
      if (!sourceSnapshot) {
        return;
      }
      const { leftUri, rightUri } = buildBranchDiffUris(sourceSnapshot, arg);
      targetUri = rightUri ?? leftUri;
    } else {
      targetUri = vscode.window.activeTextEditor?.document.uri;
    }
    if (!targetUri) {
      void vscode.window.showWarningMessage("Flotilla: No file or folder selected.");
      return;
    }
    const filePath = uriToFilePath(targetUri);
    const reviewContext = sourceSnapshot
      ? reviewComparison(sourceSnapshot)
      : reviewContextForUri(targetUri);
    let isDirectory = false;
    if (targetUri.scheme === "file") {
      try {
        isDirectory = fs.statSync(filePath).isDirectory();
      } catch {
        isDirectory = false;
      }
    }
    const baseName = path.basename(filePath) || filePath;
    const label = isDirectory ? `${baseName}/` : baseName;
    const note = await vscode.window.showInputBox({
      prompt: `Review comment for ${label}`,
      placeHolder: "Type your review comment",
    });
    if (disposed) {
      return;
    }
    const body = note?.trim();
    if (!body) {
      return;
    }
    const draft = reviewStore.add({
      filePath,
      startLine: null,
      endLine: null,
      body,
      isDirectory: isDirectory || undefined,
    });
    draftMetaById.set(draft.id, {
      uri: targetUri.toString(),
      reviewContext,
      startLine: null,
      endLine: null,
      startChar: 0,
      endChar: 0,
    });
    syncReviewContext();
    void vscode.window.showInformationMessage(
      `Flotilla: Added review comment for ${label} (${reviewStore.count()} pending).`,
    );
  };

  const isInsideRepo = (filePath: string, repoRoot: string): boolean => {
    if (!filePath) {
      return false;
    }
    const rel = formatPathForSession(path.resolve(filePath), repoRoot);
    return !path.isAbsolute(rel);
  };

  /** Match an editable file to its originating Branch Review diff or all-changes tab. */
  const workingTreeReviewForUri = (uri: vscode.Uri): BranchReviewSnapshot | undefined => {
    const selected = uri.scheme === "file" ? recognizedReviewTab() : undefined;
    if (!selected || selected.snapshot.targetBranch) {
      return undefined;
    }
    const files = selected.file ? [selected.file] : selected.snapshot.files;
    const filePath = uriToFilePath(uri);
    return files.some((file) => file.status !== "D" && path.join(selected.snapshot.repoRoot, file.relPath) === filePath)
      ? selected.snapshot
      : undefined;
  };

  const reviewContextForUri = (uri: vscode.Uri, includeOrdinary = true): ReviewComparison | undefined => {
    if (uri.scheme === BASE_URI_SCHEME) {
      const encoded = new URLSearchParams(uri.query).get("reviewContext");
      if (encoded) {
        try {
          const comparison: unknown = JSON.parse(encoded);
          if (isReviewComparison(comparison)) {
            return comparison;
          }
        } catch {
          return undefined;
        }
      }
      return undefined;
    }
    if (uri.scheme === "file" && isMarkdownSpecUri(uri)) {
      return specContextForUri(uri);
    }
    const origin = workingTreeReviewForUri(uri);
    if (origin) {
      return reviewComparison(origin);
    }
    if (includeOrdinary && reviewSnapshot && !reviewSnapshot.targetBranch &&
        isInsideRepo(uriToFilePath(uri), reviewSnapshot.repoRoot)) {
      return reviewComparison(reviewSnapshot);
    }
    return undefined;
  };

  const formatDrafts = (drafts: readonly DraftReviewComment[], sessionDir: string | null | undefined) => {
    const comparisons = drafts.map((draft) => draftMetaById.get(draft.id)?.reviewContext);
    const first = comparisons[0];
    const shared = first && comparisons.every((comparison) => comparison?.key === first.key)
      ? reviewContextText(first)
      : null;
    const comments = drafts.map((draft, index) => {
      const comparison = comparisons[index];
      return !shared && comparison ? { ...draft, reviewContext: reviewContextText(comparison) } : draft;
    });
    return formatReviewComments(comments, sessionDir, undefined, shared);
  };

  const recordSubmittedDrafts = async (
    draftEntries: ReadonlyArray<{ draft: DraftReviewComment; meta: DraftMeta | undefined }>,
    target: { name: string; session: BoardSession },
    reply: string,
  ): Promise<void> => {
    const sendIdMatch = /^queued\s+(\S+)\s+for\s+/.exec(reply.trim());
    const sendId = sendIdMatch?.[1] ?? null;
    const sentAt = new Date().toISOString();
    const headCache = new Map<string, string | null>();
    const repoRootCache = new Map<string, string | null>();

    for (const { draft, meta } of draftEntries) {
      let repoRoot: string | null = null;
      if (reviewSnapshot && isInsideRepo(draft.filePath, reviewSnapshot.repoRoot)) {
        repoRoot = reviewSnapshot.repoRoot;
      } else if (target.session.dir && isInsideRepo(draft.filePath, target.session.dir)) {
        if (!repoRootCache.has(target.session.dir)) {
          repoRootCache.set(target.session.dir, (await resolveRepoRoot(target.session.dir)) ?? target.session.dir);
        }
        repoRoot = repoRootCache.get(target.session.dir) ?? target.session.dir;
      }
      const relPath = formatPathForSession(draft.filePath, repoRoot ?? target.session.dir)
        .split(path.sep)
        .join("/");
      let sentBaseCommit =
        meta?.reviewContext?.targetCommit ??
        meta?.reviewContext?.headCommit ??
        (reviewSnapshot && repoRoot === reviewSnapshot.repoRoot
          ? (reviewSnapshot.targetCommit ?? reviewSnapshot.headCommit)
          : null);
      if (!sentBaseCommit && repoRoot) {
        if (!headCache.has(repoRoot)) {
          headCache.set(repoRoot, await resolveLocalCommit(repoRoot, "HEAD"));
        }
        sentBaseCommit = headCache.get(repoRoot) ?? null;
      }
      const created = submittedThreadStore.add({
        sessionName: target.name,
        sendId,
        uri: meta?.uri ?? vscode.Uri.file(draft.filePath).toString(),
        filePath: draft.filePath,
        relPath,
        repoRoot,
        startLine: draft.startLine,
        endLine: draft.endLine,
        startChar: meta?.startChar ?? 0,
        endChar: meta?.endChar ?? 0,
        body: draft.body,
        codeSnippet: draft.codeSnippet,
        languageId: draft.languageId,
        isDirectory: draft.isDirectory,
        reviewContext: meta?.reviewContext,
        sentAt,
        sentBaseCommit,
        status: "sent",
        agentReply: null,
        agentReplyAt: null,
        commitRef: null,
      });
      if (!commentsHidden) {
        mountOrUpdateSubmittedThread(created);
      }
    }
    persistSubmittedThreads();
  };

  const sendSingleReviewComment = async (comment: { id: string; parent?: vscode.CommentThread }): Promise<void> => {
    const id = comment?.id;
    const draft = reviewStore.list().find((item) => item.id === id);
    if (!draft || sendingDraftIds.has(id)) {
      return;
    }
    sendingDraftIds.add(id);
    try {
      const target = await resolveTargetSession(draft.filePath);
      if (!target) {
        return;
      }
      const freshDraft = reviewStore.list().find((item) => item.id === id);
      if (!freshDraft) {
        return;
      }
      const meta = draftMetaById.get(id);
      const liveDraft = withLiveLineRange(freshDraft);
      const markdown = formatDrafts([liveDraft], target.session.dir);
      if (!markdown) {
        return;
      }
      const reply = await client.send(target.name, markdown);
      deleteReviewComment(comment);
      await recordSubmittedDrafts([{ draft: liveDraft, meta }], target, reply);
      void vscode.window.showInformationMessage(`Flotilla: ${reply}`);
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    } finally {
      sendingDraftIds.delete(id);
    }
  };

  const sendReviewComments = async (): Promise<void> => {
    if (sendingAllReview) {
      return;
    }
    if (reviewStore.count() === 0) {
      void vscode.window.showInformationMessage("Flotilla: No draft review comments to send.");
      return;
    }
    sendingAllReview = true;
    let inFlightIds: string[] = [];
    try {
      const allDrafts = reviewStore.list();
      const allSpecDrafts =
        allDrafts.length > 0 &&
        allDrafts.every((item) => draftMetaById.get(item.id)?.reviewContext?.key.startsWith("spec:"));
      const targetPath = allSpecDrafts
        ? allDrafts[0].filePath
        : (reviewSnapshot?.repoRoot ?? allDrafts[0]?.filePath);
      const target = await resolveTargetSession(targetPath);
      if (!target) {
        return;
      }
      const drafts = reviewStore.list().filter((item) => !sendingDraftIds.has(item.id));
      if (drafts.length === 0) {
        return;
      }
      inFlightIds = drafts.map((item) => item.id);
      for (const id of inFlightIds) {
        sendingDraftIds.add(id);
      }
      const liveDrafts = drafts.map(withLiveLineRange);
      const metas = liveDrafts.map((item) => ({ draft: item, meta: draftMetaById.get(item.id) }));
      const markdown = formatDrafts(liveDrafts, target.session.dir);
      if (!markdown) {
        return;
      }
      const reply = await client.send(target.name, markdown);
      for (const id of inFlightIds) {
        reviewStore.remove(id);
        draftMetaById.delete(id);
        const thread = threadsById.get(id);
        threadsById.delete(id);
        thread?.dispose();
      }
      if (reviewStore.count() === 0) {
        disposePendingSelectionThreads();
        if (commentsHidden) {
          commentsHidden = false;
          for (const entry of submittedThreadStore.list()) {
            if (entry.status !== "resolved") {
              mountOrUpdateSubmittedThread(entry);
            }
          }
        }
      }
      syncReviewContext();
      await recordSubmittedDrafts(metas, target, reply);
      void vscode.window.showInformationMessage(`Flotilla: ${reply}`);
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    } finally {
      for (const id of inFlightIds) {
        sendingDraftIds.delete(id);
      }
      sendingAllReview = false;
    }
  };

  const clearReviewComments = (): void => {
    disposeAllThreads();
    draftMetaById.clear();
    reviewStore.clear();
    if (commentsHidden) {
      commentsHidden = false;
      for (const entry of submittedThreadStore.list()) {
        if (entry.status !== "resolved") {
          mountOrUpdateSubmittedThread(entry);
        }
      }
    }
    syncReviewContext();
  };

  const toggleReviewComments = (): void => {
    commentsHidden = !commentsHidden;
    if (commentsHidden) {
      disposeAllThreads();
      disposeAllSubmittedThreads();
    } else {
      for (const draft of reviewStore.list()) {
        const meta = draftMetaById.get(draft.id);
        if (meta) {
          mountThreadForDraft(draft, meta);
        }
      }
      for (const entry of submittedThreadStore.list()) {
        if (entry.status !== "resolved") {
          mountOrUpdateSubmittedThread(entry);
        }
      }
    }
    syncReviewContext();
  };

  const showMenu = async (): Promise<void> => {
    type MenuItem = vscode.QuickPickItem & { run: () => Promise<void> | void };
    const items: MenuItem[] = [
      {
        label: "Switch / pin session",
        description: currentMatch.name ?? undefined,
        run: switchSession,
      },
    ];
    if (pinnedName !== null) {
      items.push({
        label: "Auto-match workspace",
        description: `Unpin ${pinnedName}`,
        run: async () => {
          pinnedName = null;
          await context.workspaceState.update(PINNED_SESSION_KEY, null);
          updateStatusBar();
        },
      });
    }
    items.push({
      label: "Open in Flotilla",
      description: sessionUrl(config.boardUrl, currentMatch.name, currentMatch.session),
      run: openInBrowser,
    });
    items.push(
      { label: "Open Session in New Window", run: openSessionInNewWindow },
      { label: "Answer open question", run: () => answerQuestion() },
      { label: "Manage Review Comments", run: manageReviewComments },
    );
    const draftCount = reviewStore.count();
    if (draftCount > 0) {
      items.push({
        label: `Send ${draftCount} review comments`,
        run: sendReviewComments,
      });
      items.push({
        label: commentsHidden ? `Show ${draftCount} review comments` : `Hide ${draftCount} review comments`,
        run: toggleReviewComments,
      });
    }
    items.push({
      label: "Refresh now",
      run: () => poller.triggerNow(),
    });
    const picked = await vscode.window.showQuickPick(items, { placeHolder: "Flotilla" });
    if (picked) {
      await picked.run();
    }
  };

  const readEditorSelection = (
    editor: vscode.TextEditor,
  ): { startLine: number; endLine: number; code: string; range: vscode.Range } => {
    const sel = editor.selection;
    if (sel.isEmpty) {
      const line = sel.active.line + 1;
      const lineObj = editor.document.lineAt(sel.active.line);
      return { startLine: line, endLine: line, code: lineObj.text, range: lineObj.range };
    }
    const startLine = sel.start.line + 1;
    const trimTrailingLine = sel.end.character === 0 && sel.end.line > sel.start.line;
    const endLineIdx = trimTrailingLine ? sel.end.line - 1 : sel.end.line;
    const endLine = endLineIdx + 1;
    const endChar = trimTrailingLine ? editor.document.lineAt(endLineIdx).text.length : sel.end.character;
    const range = new vscode.Range(sel.start.line, sel.start.character, endLineIdx, endChar);
    const code = editor.document.getText(range);
    return { startLine, endLine, code, range };
  };

  const sendSelection = async (): Promise<void> => {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      void vscode.window.showWarningMessage("Flotilla: No active editor.");
      return;
    }
    const comparison = reviewContextForUri(editor.document.uri, false);
    const target = await resolveTargetSession();
    if (!target) {
      return;
    }
    const { startLine, endLine, code } = readEditorSelection(editor);

    const note = await vscode.window.showInputBox({
      prompt: `Optional note for ${target.name}`,
      placeHolder: "Leave empty to send without a note",
    });
    if (note === undefined) {
      return;
    }
    const filePath = uriToFilePath(editor.document.uri);
    const relPath = formatPathForSession(filePath, target.session.dir);
    const message = formatSelectionMessage({
      relPath,
      startLine,
      endLine,
      languageId: editor.document.languageId,
      code,
      note,
    });
    try {
      const reply = await client.send(target.name, comparison
        ? `Review context: ${reviewContextText(comparison)}\n\n${message}`
        : message);
      void vscode.window.showInformationMessage(`Flotilla: ${reply}`);
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    }
  };

  const sendDiagnostic = async (
    docOrUri?: vscode.TextDocument | vscode.Uri,
    diagArg?: vscode.Diagnostic,
  ): Promise<void> => {
    let document: vscode.TextDocument | undefined;
    if (docOrUri && "uri" in docOrUri && "lineAt" in docOrUri) {
      document = docOrUri;
    } else if (docOrUri && "scheme" in docOrUri && "fsPath" in docOrUri) {
      const targetUri = docOrUri.toString();
      document =
        vscode.workspace.textDocuments.find((d) => d.uri.toString() === targetUri) ??
        vscode.window.activeTextEditor?.document;
    } else {
      document = vscode.window.activeTextEditor?.document;
    }
    if (!document) {
      void vscode.window.showWarningMessage("Flotilla: No active document.");
      return;
    }
    let diagnostic = diagArg;
    if (!diagnostic) {
      const allDiags = vscode.languages.getDiagnostics(document.uri);
      if (allDiags.length === 0) {
        void vscode.window.showInformationMessage("Flotilla: No diagnostics in this file.");
        return;
      }
      const cursorLine = vscode.window.activeTextEditor?.selection.active.line;
      const onLine =
        cursorLine !== undefined
          ? allDiags.filter((d) => d.range.start.line <= cursorLine && cursorLine <= d.range.end.line)
          : [];
      const candidates = onLine.length > 0 ? onLine : allDiags;
      if (candidates.length === 1) {
        diagnostic = candidates[0];
      } else {
        const picked = await vscode.window.showQuickPick(
          candidates.map((d) => ({
            label: `L${d.range.start.line + 1}: ${d.message}`,
            description: [severityLabel(d.severity), d.source].filter(Boolean).join(", "),
            diagnostic: d,
          })),
          { placeHolder: "Select a diagnostic to send to Flotilla" },
        );
        if (!picked) {
          return;
        }
        diagnostic = picked.diagnostic;
      }
    }
    const target = await resolveTargetSession();
    if (!target) {
      return;
    }
    const diagLine = diagnostic.range.start.line;
    const startIdx = Math.max(0, diagLine - 3);
    const endIdx = Math.min(Math.max(0, document.lineCount - 1), diagLine + 3);
    const contextLines: string[] = [];
    for (let idx = startIdx; idx <= endIdx && idx < document.lineCount; idx++) {
      contextLines.push(document.lineAt(idx).text);
    }
    const rawCode = diagnostic.code;
    const code =
      typeof rawCode === "object" && rawCode !== null
        ? String(rawCode.value)
        : rawCode != null
          ? String(rawCode)
          : undefined;
    const filePath = uriToFilePath(document.uri);
    const relPath = formatPathForSession(filePath, target.session.dir);
    const message = formatDiagnosticMessage({
      relPath,
      line: diagLine + 1,
      severity: severityLabel(diagnostic.severity),
      source: diagnostic.source,
      code,
      message: diagnostic.message,
      languageId: document.languageId,
      startContextLine: startIdx + 1,
      contextLines,
    });
    try {
      const reply = await client.send(target.name, message);
      void vscode.window.showInformationMessage(`Flotilla: ${reply}`);
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
    }
  };

  const addSelectionToReview = (): void => {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      void vscode.window.showWarningMessage("Flotilla: No active editor.");
      return;
    }
    if (commentsHidden) {
      toggleReviewComments();
    }
    const { startLine, endLine, code, range } = readEditorSelection(editor);
    const loc = startLine === endLine ? `L${startLine}` : `L${startLine}–L${endLine}`;
    const thread = commentController.createCommentThread(
      editor.document.uri,
      new vscode.Range(startLine - 1, 0, endLine - 1, 0),
      [],
    );
    thread.canReply = true;
    thread.collapsibleState = vscode.CommentThreadCollapsibleState.Expanded;
    thread.label = `Review ${loc}`;
    pendingSelectionByThread.set(thread, {
      reviewContext: reviewContextForUri(editor.document.uri),
      range,
      code,
      startLine,
      endLine,
      languageId: editor.document.languageId,
    });
  };

  const addReviewComment = (reply: vscode.CommentReply): void => {
    const body = reply.text.trim();
    const thread = reply.thread;
    const pending = pendingSelectionByThread.get(thread);
    pendingSelectionByThread.delete(thread);
    if (!body) {
      thread.dispose();
      return;
    }
    if (commentsHidden) {
      toggleReviewComments();
    }
    const filePath = uriToFilePath(thread.uri);
    const targetUri = thread.uri.toString();
    let startLine = (thread.range?.start.line ?? 0) + 1;
    let endLine = (thread.range?.end.line ?? startLine - 1) + 1;
    let startChar = 0;
    let endChar = 0;
    let codeSnippet: string | undefined;
    let languageId: string | undefined;

    if (pending) {
      startLine = pending.startLine;
      endLine = pending.endLine;
      startChar = pending.range.start.character;
      endChar = pending.range.end.character;
      const trimmed = pending.code.trim();
      if (trimmed.length > 0) {
        codeSnippet = trimmed;
        languageId = pending.languageId;
      }
    } else {
      const startLineIdx = startLine - 1;
      const endLineIdx = endLine - 1;
      const doc = vscode.workspace.textDocuments.find((d) => d.uri.toString() === targetUri);
      if (doc && thread.range && doc.lineCount > 0) {
        const from = Math.max(0, Math.min(startLineIdx, doc.lineCount - 1));
        const to = Math.max(from, Math.min(endLineIdx, doc.lineCount - 1));
        const lines: string[] = [];
        for (let i = from; i <= to; i++) {
          lines.push(doc.lineAt(i).text);
        }
        endChar = doc.lineAt(to).text.length;
        const trimmed = lines.join("\n").trim();
        if (trimmed.length > 0) {
          codeSnippet = trimmed;
          languageId = doc.languageId;
        }
      }
    }

    const draft = reviewStore.add({
      filePath,
      startLine,
      endLine,
      body,
      languageId,
      codeSnippet,
    });
    // Native file templates do not identify their originating editor.
    const comparison = pending
      ? pending.reviewContext
      : isMarkdownSpecUri(thread.uri)
        ? reviewContextForUri(thread.uri)
        : workingTreeReviewForUri(thread.uri)
          ? undefined
          : reviewContextForUri(thread.uri);
    const meta: DraftMeta = {
      uri: targetUri,
      reviewContext: comparison,
      startLine,
      endLine,
      startChar,
      endChar,
    };
    draftMetaById.set(draft.id, meta);
    thread.canReply = false;
    thread.label = formatThreadLabel(meta);
    const comment = new ReviewComment(draft.id, thread, body);
    thread.comments = [comment];
    thread.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    threadsById.set(draft.id, thread);
    syncReviewContext();
  };

  const editReviewComment = (comment: ReviewComment): void => {
    comment.savedBody = typeof comment.body === "string" ? comment.body : comment.body.value;
    comment.body = comment.savedBody;
    comment.mode = vscode.CommentMode.Editing;
    comment.parent.collapsibleState = vscode.CommentThreadCollapsibleState.Expanded;
    comment.parent.comments = [...comment.parent.comments];
  };

  const saveReviewComment = (comment: ReviewComment): void => {
    const nextBody = (typeof comment.body === "string" ? comment.body : comment.body.value).trim();
    if (nextBody.length > 0) {
      reviewStore.update(comment.id, nextBody);
      comment.savedBody = nextBody;
      persistReviewState();
    }
    comment.body = new vscode.MarkdownString(comment.savedBody);
    comment.mode = vscode.CommentMode.Preview;
    comment.parent.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    comment.parent.comments = [...comment.parent.comments];
  };

  const cancelEditReviewComment = (comment: ReviewComment): void => {
    comment.body = new vscode.MarkdownString(comment.savedBody);
    comment.mode = vscode.CommentMode.Preview;
    comment.parent.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
    comment.parent.comments = [...comment.parent.comments];
  };

  const deleteReviewComment = (comment: { id: string; parent?: vscode.CommentThread }): void => {
    reviewStore.remove(comment.id);
    draftMetaById.delete(comment.id);
    const currentThread = threadsById.get(comment.id);
    threadsById.delete(comment.id);
    currentThread?.dispose();
    if (comment.parent && comment.parent !== currentThread) {
      comment.parent.dispose();
    }
    if (reviewStore.count() === 0) {
      commentsHidden = false;
    }
    syncReviewContext();
  };

  const resolveSubmittedThreadId = (threadOrId?: unknown): string | null => {
    if (typeof threadOrId === "string" && threadOrId.length > 0) {
      return threadOrId;
    }
    if (threadOrId && typeof threadOrId === "object") {
      const direct = submittedThreadIdByThread.get(threadOrId as vscode.CommentThread);
      if (direct) {
        return direct;
      }
      const row = threadOrId as { parent?: vscode.CommentThread; id?: unknown };
      if (row.parent) {
        const fromParent = submittedThreadIdByThread.get(row.parent);
        if (fromParent) {
          return fromParent;
        }
      }
      if (typeof row.id === "string" && row.id.length > 0) {
        return row.id;
      }
    }
    return null;
  };

  const markReviewThreadReady = (threadOrId?: unknown): void => {
    const id = resolveSubmittedThreadId(threadOrId);
    if (!id) {
      return;
    }
    const updated = submittedThreadStore.setStatus(id, "ready_for_verification");
    if (!updated) {
      return;
    }
    if (!commentsHidden) {
      mountOrUpdateSubmittedThread(updated);
    }
    persistSubmittedThreads();
  };

  const resolveReviewThread = (threadOrId?: unknown): void => {
    const id = resolveSubmittedThreadId(threadOrId);
    if (!id) {
      return;
    }
    const updated = submittedThreadStore.setStatus(id, "resolved");
    if (!updated) {
      return;
    }
    disposeSubmittedThread(id);
    persistSubmittedThreads();
  };

  const reopenReviewThread = (threadOrId?: unknown): void => {
    const id = resolveSubmittedThreadId(threadOrId);
    if (!id) {
      return;
    }
    const existing = submittedThreadStore.get(id);
    if (!existing || existing.status !== "resolved") {
      return;
    }
    const nextStatus = existing.agentReply ? "ready_for_verification" : "sent";
    const updated = submittedThreadStore.setStatus(id, nextStatus);
    if (!updated) {
      return;
    }
    if (!commentsHidden) {
      mountOrUpdateSubmittedThread(updated);
    }
    persistSubmittedThreads();
  };

  const dismissReviewThread = (threadOrId?: unknown): void => {
    const id = resolveSubmittedThreadId(threadOrId);
    if (!id) {
      return;
    }
    if (!submittedThreadStore.remove(id)) {
      return;
    }
    disposeSubmittedThread(id);
    persistSubmittedThreads();
  };

  const showReviewThreadFix = async (threadOrId?: unknown): Promise<void> => {
    const id = resolveSubmittedThreadId(threadOrId);
    if (!id) {
      return;
    }
    const thread = submittedThreadStore.get(id);
    if (!thread) {
      return;
    }
    const selection =
      thread.startLine !== null && thread.endLine !== null
        ? new vscode.Range(
            Math.max(0, thread.startLine - 1),
            thread.startChar,
            Math.max(0, thread.endLine - 1),
            thread.endChar,
          )
        : undefined;

    if (thread.commitRef && thread.repoRoot) {
      const relPath =
        thread.relPath ||
        formatPathForSession(thread.filePath, thread.repoRoot).split(path.sep).join("/");
      const shortSha = thread.commitRef.slice(0, 7);
      const title = `${relPath} (Fix ${shortSha})`;
      const leftRef = thread.sentBaseCommit ?? `${thread.commitRef}~1`;
      const leftUri = vscode.Uri.from(
        buildBaseUriComponents({ repoRoot: thread.repoRoot, ref: leftRef, relPath }),
      );
      const rightUri = vscode.Uri.from(
        buildBaseUriComponents({ repoRoot: thread.repoRoot, ref: thread.commitRef, relPath }),
      );
      const fileUri = vscode.Uri.file(path.join(thread.repoRoot, relPath));

      let isGitRepo = false;
      try {
        await execGit(["rev-parse", "--git-dir"], thread.repoRoot);
        isGitRepo = true;
      } catch {
        isGitRepo = false;
      }

      if (isGitRepo) {
        const hasBlob = async (ref: string): Promise<boolean> => {
          try {
            await execGit(["cat-file", "-e", `${ref}:${relPath}`], thread.repoRoot!);
            return true;
          } catch {
            return false;
          }
        };
        const [leftExists, rightExists] = await Promise.all([hasBlob(leftRef), hasBlob(thread.commitRef)]);
        if (leftExists && !rightExists) {
          await vscode.commands.executeCommand("vscode.changes", title, [[fileUri, leftUri, undefined]]);
          return;
        }
        if (!leftExists && rightExists) {
          await vscode.commands.executeCommand("vscode.changes", title, [[fileUri, undefined, rightUri]]);
          return;
        }
      }

      if (selection) {
        await vscode.commands.executeCommand("vscode.diff", leftUri, rightUri, title, { selection });
      } else {
        await vscode.commands.executeCommand("vscode.diff", leftUri, rightUri, title);
      }
      return;
    }

    if (thread.sentBaseCommit && thread.repoRoot) {
      const relPath =
        thread.relPath ||
        formatPathForSession(thread.filePath, thread.repoRoot).split(path.sep).join("/");
      const shortSha = thread.sentBaseCommit.slice(0, 7);
      const title = `${relPath} (Fix since ${shortSha})`;
      const leftUri = vscode.Uri.from(
        buildBaseUriComponents({ repoRoot: thread.repoRoot, ref: thread.sentBaseCommit, relPath }),
      );
      const rightUri = vscode.Uri.file(thread.filePath);
      if (selection) {
        await vscode.commands.executeCommand("vscode.diff", leftUri, rightUri, title, { selection });
      } else {
        await vscode.commands.executeCommand("vscode.diff", leftUri, rightUri, title);
      }
      return;
    }

    await vscode.window.showTextDocument(
      vscode.Uri.parse(thread.uri),
      selection ? { selection } : undefined,
    );
  };

  const manageReviewComments = async (): Promise<void> => {
    type ManagedItem =
      | (vscode.QuickPickItem & { kind: "draft"; draft: DraftReviewComment })
      | (vscode.QuickPickItem & { kind: "submitted"; thread: SubmittedReviewThread });

    const formatLoc = (isDirectory: boolean | undefined, startLine: number | null, endLine: number | null): string =>
      isDirectory
        ? "Folder"
        : startLine === null
          ? "Whole file"
          : startLine === endLine
            ? `Line ${startLine}`
            : `Lines ${startLine}–${endLine}`;

    const draftItems: ManagedItem[] = reviewStore.list().map(withLiveLineRange).map((draft) => {
      const location = formatLoc(draft.isDirectory, draft.startLine, draft.endLine);
      const comparison = draftMetaById.get(draft.id)?.reviewContext;
      const parts = ["Draft", location, ...(comparison ? [reviewComparisonLabel(comparison)] : [])];
      return {
        kind: "draft",
        label: draft.filePath + (draft.isDirectory ? "/" : ""),
        description: parts.join(" · "),
        detail: draft.body,
        draft,
      };
    });

    const submittedItems: ManagedItem[] = submittedThreadStore.list().map((thread) => {
      const location = formatLoc(thread.isDirectory, thread.startLine, thread.endLine);
      const statusLabel = formatThreadStatusLabel(thread.status);
      const shaPart = thread.commitRef ? ` (${thread.commitRef.slice(0, 7)})` : "";
      const detail = thread.agentReply ? `${thread.body} — Reply: ${thread.agentReply}` : thread.body;
      return {
        kind: "submitted",
        label: thread.filePath + (thread.isDirectory ? "/" : ""),
        description: `${statusLabel}${shaPart} · → ${thread.sessionName} · ${location}`,
        detail,
        thread,
      };
    });

    const items: ManagedItem[] = [...draftItems, ...submittedItems];
    if (!items.length) {
      void vscode.window.showInformationMessage("Flotilla: No draft review comments to send.");
      return;
    }
    const picked = await vscode.window.showQuickPick(items, {
      title: "Manage Review Comments", matchOnDescription: true, matchOnDetail: true,
    });
    if (!picked || disposed) {
      return;
    }

    if (picked.kind === "submitted") {
      const actions =
        picked.thread.status === "resolved"
          ? ["Show Fix", "Jump", "Reopen", "Dismiss"]
          : ["Show Fix", "Jump", "Mark Ready for Verification", "Resolve", "Dismiss"];
      const action = await vscode.window.showQuickPick(
        actions.map((label) => ({ label })),
        { title: picked.label },
      );
      if (!action || disposed) {
        return;
      }
      const { id } = picked.thread;
      if (action.label === "Show Fix") {
        await showReviewThreadFix(id);
      } else if (action.label === "Mark Ready for Verification") {
        markReviewThreadReady(id);
      } else if (action.label === "Resolve") {
        resolveReviewThread(id);
      } else if (action.label === "Reopen") {
        reopenReviewThread(id);
      } else if (action.label === "Dismiss") {
        dismissReviewThread(id);
      } else {
        const uri = vscode.Uri.parse(picked.thread.uri);
        if (picked.thread.isDirectory) {
          await vscode.commands.executeCommand("revealInExplorer", uri);
        } else {
          const selection =
            picked.thread.startLine === null
              ? undefined
              : new vscode.Range(
                  Math.max(0, picked.thread.startLine - 1),
                  picked.thread.startChar,
                  Math.max(0, (picked.thread.endLine ?? picked.thread.startLine) - 1),
                  picked.thread.endChar,
                );
          await vscode.window.showTextDocument(uri, { selection });
        }
      }
      return;
    }

    const action = await vscode.window.showQuickPick(["Jump", "Edit", "Delete", "Send"].map((label) => ({ label })), {
      title: picked.label,
    });
    const { id } = picked.draft;
    const meta = draftMetaById.get(id);
    if (!meta || !action || disposed || sendingDraftIds.has(id)) {
      return;
    }
    if (action.label === "Send") {
      await sendSingleReviewComment({ id });
    } else if (action.label === "Delete") {
      deleteReviewComment({ id });
    } else if (action.label === "Edit") {
      const body = (await vscode.window.showInputBox({ prompt: "Edit review comment", value: picked.draft.body }))?.trim();
      if (!body || disposed || sendingDraftIds.has(id) || !draftMetaById.has(id)) {
        return;
      }
      reviewStore.update(id, body);
      const thread = threadsById.get(id);
      if (thread) {
        thread.comments = [new ReviewComment(id, thread, body)];
        thread.collapsibleState = vscode.CommentThreadCollapsibleState.Collapsed;
      }
      syncReviewContext();
    } else {
      const uri = vscode.Uri.parse(meta.uri);
      const draft = withLiveLineRange(picked.draft);
      if (draft.isDirectory) {
        await vscode.commands.executeCommand("revealInExplorer", uri);
      } else {
        const selection = draft.startLine === null ? undefined : threadsById.get(id)?.range ??
          new vscode.Range(draft.startLine - 1, meta.startChar, draft.endLine! - 1, meta.endChar);
        await vscode.window.showTextDocument(uri, { selection });
      }
    }
  };

  const codeActionProvider: vscode.CodeActionProvider = {
    provideCodeActions(
      document: vscode.TextDocument,
      _range: vscode.Range | vscode.Selection,
      contextInfo: vscode.CodeActionContext,
    ): vscode.CodeAction[] {
      if (contextInfo.diagnostics.length === 0) {
        return [];
      }
      const title = currentMatch.name
        ? `Send diagnostic to Flotilla (${currentMatch.name})`
        : "Send diagnostic to Flotilla";
      const action = new vscode.CodeAction(title, vscode.CodeActionKind.QuickFix);
      action.diagnostics = [...contextInfo.diagnostics];
      action.command = {
        title,
        command: "flotilla.sendDiagnostic",
        arguments: [document, contextInfo.diagnostics[0]],
      };
      return [action];
    },
  };

  const baseContentProvider = vscode.workspace.registerTextDocumentContentProvider(BASE_URI_SCHEME, {
    provideTextDocumentContent(uri: vscode.Uri): Promise<string> {
      return loadBaseFileContent(uri.query);
    },
  });

  const countPendingComments = (snapshot: BranchReviewSnapshot, file: ChangedFile): number => {
    let count = 0;
    const key = reviewComparison(snapshot).key;
    for (const draft of reviewStore.list()) {
      if (draft.isDirectory || draftMetaById.get(draft.id)?.reviewContext?.key !== key) {
        continue;
      }
      const normalized = formatPathForSession(draft.filePath, snapshot.repoRoot).split(path.sep).join("/");
      if (normalized === file.relPath || (file.status === "R" && normalized === file.oldPath)) {
        count++;
      }
    }
    return count;
  };

  const viewedFileKey = (snapshot: BranchReviewSnapshot, relPath: string): string =>
    JSON.stringify([snapshot.repoRoot, snapshot.baseBranch, snapshot.targetBranch,
      snapshot.targetBranch === null ? snapshot.branch : null, snapshot.diffMode, snapshot.leftCommit, relPath]);

  const branchReviewProvider: vscode.TreeDataProvider<ReviewNode> = {
    onDidChangeTreeData: branchReviewEmitter.event,
    getTreeItem(file: ReviewNode): vscode.TreeItem {
      if ("folder" in file) {
        const item = new vscode.TreeItem(path.posix.basename(file.folder), vscode.TreeItemCollapsibleState.Collapsed);
        item.contextValue = "reviewFolder";
        if (reviewSnapshot!.targetCommit == null) {
          item.resourceUri = vscode.Uri.file(path.join(reviewSnapshot!.repoRoot, file.folder));
        }
        return item;
      }
      const snapshot = snapshotByFile.get(file) ?? reviewSnapshot!;
      const item = new vscode.TreeItem(
        path.posix.basename(file.relPath),
        vscode.TreeItemCollapsibleState.None,
      );
      const commentCount = countPendingComments(snapshot, file);
      const viewedKey = viewedFileKey(snapshot, file.relPath);
      const viewed = viewedStore.isViewed(viewedKey, file.fingerprint);
      item.id = viewedKey;
      if (snapshot.targetCommit == null) {
        item.resourceUri = vscode.Uri.file(path.join(snapshot.repoRoot, file.relPath));
      }
      const description = formatFileDescription(file, commentCount);
      item.description = file.status === "A" || file.status === "D" || file.status === "U"
        ? `${fileStatusLabel(file)} · ${description}`
        : description;
      item.checkboxState = viewed
        ? vscode.TreeItemCheckboxState.Checked
        : vscode.TreeItemCheckboxState.Unchecked;
      item.command = {
        title: "Open Diff",
        command: "flotilla.openBranchDiff",
        arguments: [file],
      };
      const statsLabel =
        file.added === null || file.removed === null ? "binary" : `+${file.added} -${file.removed}`;
      const commentLabel = commentCount === 1 ? "1 pending comment" : `${commentCount} pending comments`;
      item.tooltip = new vscode.MarkdownString(
        [
          `**${file.relPath}**`,
          `${fileStatusLabel(file)} · ${statsLabel}`,
          `${viewed ? "Viewed" : "Not viewed"} · ${commentLabel}`,
        ].join("\n\n"),
      );
      return item;
    },
    getChildren(element?: ReviewNode): ReviewNode[] {
      if (!reviewSnapshot || (element && !("folder" in element))) {
        return [];
      }
      if (!groupByFolder) {
        return reviewSnapshot.files;
      }
      const prefix = element ? element.folder + "/" : "";
      const nodes: ReviewNode[] = [];
      const folders = new Set<string>();
      for (const file of reviewSnapshot.files) {
        if (!file.relPath.startsWith(prefix)) {
          continue;
        }
        const slash = file.relPath.indexOf("/", prefix.length);
        if (slash < 0) {
          nodes.push(file);
        } else {
          const folder = file.relPath.slice(0, slash);
          if (!folders.has(folder)) {
            folders.add(folder);
            nodes.push({ folder });
          }
        }
      }
      return nodes;
    },
  };

  const toggleReviewGrouping = async (): Promise<void> => {
    groupByFolder = !groupByFolder;
    branchReviewEmitter.fire();
    await context.workspaceState.update(REVIEW_GROUP_KEY, groupByFolder);
  };

  const branchReviewView = vscode.window.createTreeView("flotilla.branchReview", {
    treeDataProvider: branchReviewProvider,
    manageCheckboxStateManually: true,
  });

  const targetKeyForSnapshot = (snap: Pick<BranchReviewSnapshot, "targetBranch" | "branch">): string =>
    snap.targetBranch ?? (snap.branch || "working-tree");

  const syncReviewRoundContext = (snap: BranchReviewSnapshot | null = reviewSnapshot): void => {
    const hasRound = Boolean(
      snap && reviewRoundStore.get(snap.repoRoot, snap.baseBranch, targetKeyForSnapshot(snap)),
    );
    const reviewingNew = Boolean(reviewSinceLastRound && snap?.sinceReviewRound);
    void vscode.commands.executeCommand("setContext", "flotilla.hasReviewRound", hasRound);
    void vscode.commands.executeCommand("setContext", "flotilla.reviewingNewChanges", reviewingNew);
  };

  const syncBranchReviewView = (): void => {
    const current = reviewSnapshot;
    const withMrBadge = (baseDesc: string, snap: BranchReviewSnapshot): string =>
      activeMr && activeMr.repoRoot === snap.repoRoot
        ? `${formatMrBadge(activeMr)} · ${baseDesc}`
        : baseDesc;
    if (!current) {
      branchReviewView.description = undefined;
      branchReviewView.message = "Open a Git repository to review branch changes.";
    } else if (current.files.length === 0) {
      branchReviewView.description = withMrBadge(
        formatReviewDescription(
          current,
          0,
          0,
          discoveredRepoCount > 1,
        ),
        current,
      );
      branchReviewView.message = current.sinceReviewRound
        ? `No new changes since Round ${current.sinceReviewRound.round} (${current.sinceReviewRound.reviewedCommit.slice(0, 7)}).`
        : current.targetBranch
          ? `No changes between ${current.baseBranch} and ${current.targetBranch}.`
          : `No changes vs ${current.baseBranch}.`;
    } else {
      const viewedCount = viewedStore.countViewed(
        current.files.map((file) => ({
          relPath: viewedFileKey(current, file.relPath),
          fingerprint: file.fingerprint,
        })),
      );
      branchReviewView.description = withMrBadge(
        formatReviewDescription(
          current,
          viewedCount,
          current.files.length,
          discoveredRepoCount > 1,
        ),
        current,
      );
      branchReviewView.message = undefined;
    }
    syncReviewRoundContext(current);
    branchReviewEmitter.fire();
  };

  const checkboxListener = branchReviewView.onDidChangeCheckboxState((event) => {
    if (disposed) {
      return;
    }
    for (const [file, state] of event.items) {
      if ("folder" in file) {
        continue;
      }
      const snapshot = snapshotByFile.get(file);
      if (!snapshot) {
        continue;
      }
      viewedStore.setViewed(
        viewedFileKey(snapshot, file.relPath),
        file.fingerprint,
        state === vscode.TreeItemCheckboxState.Checked,
      );
    }
    void context.workspaceState.update(REVIEW_VIEWED_KEY, viewedStore.toJSON());
    syncBranchReviewView();
  });

  const gitListeners: vscode.Disposable[] = [];
  const repoListeners = new Map<string, vscode.Disposable>();

  const connectGit = async (): Promise<GitApi | undefined> => {
    const git = vscode.extensions?.getExtension<{ getAPI(version: number): GitApi }>("vscode.git");
    if (!git) {
      return;
    }
    try {
      const extension = git.isActive === false ? await git.activate() : git.exports;
      if (disposed) {
        return;
      }
      const api = extension.getAPI(1);
      const watch = (repo: GitRepository) => {
        const root = path.resolve(repo.rootUri.fsPath);
        if (!disposed && repo.state && !repoListeners.has(root)) {
          repoListeners.set(root, repo.state.onDidChange(scheduleSaveRefresh));
        }
      };
      for (const repo of api.repositories) {
        watch(repo);
      }
      if (api.onDidOpenRepository) {
        gitListeners.push(api.onDidOpenRepository((repo) => {
          watch(repo);
          scheduleSaveRefresh();
        }));
      }
      if (api.onDidCloseRepository) {
        gitListeners.push(api.onDidCloseRepository((repo) => {
          const root = path.resolve(repo.rootUri.fsPath);
          repoListeners.get(root)?.dispose();
          repoListeners.delete(root);
          scheduleSaveRefresh();
        }));
      }
      return api;
    } catch {
      // Git can be disabled. Discovery via the Git CLI and save events still work.
      return;
    }
  };

  const getReviewRepos = async (includeExternal = true): Promise<string[]> => {
    const workspacePaths = (vscode.workspace.workspaceFolders ?? [])
      .map((folder) => folder.uri.fsPath)
      .filter((fsPath): fsPath is string => Boolean(fsPath));
    const api = await gitApi;
    const extraRoots = api?.repositories.map((repo) => repo.rootUri.fsPath) ?? [];
    if (includeExternal && externalReviewRepo) {
      extraRoots.push(externalReviewRepo);
    }
    if (workspacePaths.length === 0) {
      const editor = vscode.window.activeTextEditor;
      if (editor && editor.document.uri.scheme === "file" && editor.document.uri.fsPath) {
        extraRoots.push(path.dirname(editor.document.uri.fsPath));
      }
    }
    return discoverRepos(workspacePaths, extraRoots);
  };

  const resolveLocalCommit = async (repoRoot: string, ref: string): Promise<string | null> => {
    try {
      const out = await execGit(["rev-parse", "--verify", "--quiet", `${ref}^{commit}`], repoRoot);
      const trimmed = out.trim();
      return trimmed ? trimmed : null;
    } catch {
      return null;
    }
  };

  const listGitRemotes = async (
    repoRoot: string,
  ): Promise<Array<{ name: string; url: string; parsed: ParsedGitRemote }>> => {
    let out: string;
    try {
      out = await execGit(["config", "--get-regexp", "^remote\\..*\\.url$"], repoRoot);
    } catch {
      return [];
    }
    const remotes: Array<{ name: string; url: string; parsed: ParsedGitRemote }> = [];
    for (const line of out.split(/\r?\n/)) {
      const space = line.indexOf(" ");
      if (space === -1) {
        continue;
      }
      const key = line.slice(0, space);
      const url = line.slice(space + 1).trim();
      const match = /^remote\.(.+)\.url$/.exec(key);
      if (!match || !url) {
        continue;
      }
      const parsed = parseGitRemote(url);
      if (parsed) {
        remotes.push({ name: match[1], url, parsed });
      }
    }
    remotes.sort((a, b) => (a.name === "origin" ? -1 : b.name === "origin" ? 1 : 0));
    return remotes;
  };

  const ensureMrCommitsFetched = async (
    repoRoot: string,
    remoteName: string,
    mr: Pick<GitLabMrMetadata, "iid" | "targetBranch" | "sourceBranch" | "headSha" | "baseSha">,
  ): Promise<{ baseRef: string; headResolvable: boolean }> => {
    const remoteTargetRef = `refs/remotes/${remoteName}/${mr.targetBranch}`;
    const localTargetRef = `refs/heads/${mr.targetBranch}`;
    let hasHead = (await resolveLocalCommit(repoRoot, mr.headSha)) !== null;
    let remoteTargetCommit = await resolveLocalCommit(repoRoot, remoteTargetRef);
    let localTargetCommit = await resolveLocalCommit(repoRoot, localTargetRef);
    const baseShaOk = mr.baseSha ? (await resolveLocalCommit(repoRoot, mr.baseSha)) !== null : true;
    const hasBase = baseShaOk && (remoteTargetCommit !== null || localTargetCommit !== null || mr.baseSha !== null);

    if (!hasHead || !hasBase) {
      let fetchOk = false;
      try {
        await execGit(["fetch", remoteName, mr.targetBranch, `refs/merge-requests/${mr.iid}/head`], repoRoot);
        fetchOk = true;
      } catch {
        fetchOk = false;
      }
      hasHead = (await resolveLocalCommit(repoRoot, mr.headSha)) !== null;
      if (!fetchOk || !hasHead) {
        try {
          await execGit(["fetch", remoteName, mr.targetBranch, mr.sourceBranch], repoRoot);
        } catch {
          // Verified below via resolveLocalCommit.
        }
        hasHead = (await resolveLocalCommit(repoRoot, mr.headSha)) !== null;
      }
      remoteTargetCommit = await resolveLocalCommit(repoRoot, remoteTargetRef);
      localTargetCommit = await resolveLocalCommit(repoRoot, localTargetRef);
    }

    let baseRef = mr.targetBranch;
    if (remoteTargetCommit !== null) {
      baseRef = `${remoteName}/${mr.targetBranch}`;
    } else if (localTargetCommit !== null) {
      baseRef = mr.targetBranch;
    } else if (mr.baseSha && (await resolveLocalCommit(repoRoot, mr.baseSha)) !== null) {
      baseRef = mr.baseSha;
    }

    return { baseRef, headResolvable: hasHead };
  };

  const syncActiveMrContext = () =>
    vscode.commands.executeCommand("setContext", "flotilla.hasActiveMr", activeMr !== null);

  const clearActiveMr = async (): Promise<void> => {
    if (activeMr === null) {
      return;
    }
    activeMr = null;
    await Promise.all([
      syncActiveMrContext(),
      context.workspaceState.update(ACTIVE_MR_KEY, null),
    ]);
  };

  const refreshBranchReview = async (): Promise<void> => {
    if (saveRefreshTimer !== null) {
      clearTimeout(saveRefreshTimer);
      saveRefreshTimer = null;
    }
    const seq = ++reviewLoadSeq;
    const mode = reviewDiffMode;
    const repos = await getReviewRepos();
    if (disposed || seq !== reviewLoadSeq) {
      return;
    }
    if (activeMr) {
      let currentMr = activeMr;
      const creds = readGitLabCredentials();
      if (creds) {
        try {
          const live = await fetchGitLabMr({
            credentials: creds,
            projectPath: currentMr.projectPath,
            iid: currentMr.iid,
          });
          currentMr = { ...currentMr, ...live };
        } catch {
          // Fall back to cached MR metadata if GitLab is temporarily unreachable.
        }
      }
      if (disposed || seq !== reviewLoadSeq) {
        return;
      }
      if (currentMr !== activeMr) {
        activeMr = currentMr;
        void context.workspaceState.update(ACTIVE_MR_KEY, activeMr);
      }
      let next: BranchReviewSnapshot | null = null;
      try {
        const { baseRef, headResolvable } = await ensureMrCommitsFetched(
          currentMr.repoRoot,
          currentMr.remoteName,
          currentMr,
        );
        if (disposed || seq !== reviewLoadSeq) {
          return;
        }
        if (headResolvable) {
          const mrTargetLabel = currentMr.sourceBranch || currentMr.headSha.slice(0, 7);
          const roundCheckpoint = reviewSinceLastRound
            ? reviewRoundStore.get(currentMr.repoRoot, baseRef, mrTargetLabel)
            : undefined;
          next = await loadBranchReview(
            currentMr.repoRoot,
            baseRef,
            undefined,
            currentMr.headSha,
            mode,
            roundCheckpoint
              ? { round: roundCheckpoint.round, reviewedCommit: roundCheckpoint.reviewedCommit }
              : null,
          );
          if (next) {
            next.targetBranch = mrTargetLabel;
          }
        }
      } catch {
        next = null;
      }
      if (disposed || seq !== reviewLoadSeq) {
        return;
      }
      if (reviewSinceLastRound && !next?.sinceReviewRound) {
        reviewSinceLastRound = false;
      }
      discoveredRepoCount = repos.length;
      reviewingWorkingTree = false;
      reviewSnapshot = next;
      if (next) {
        for (const file of next.files) {
          snapshotByFile.set(file, next);
        }
      }
      syncBranchReviewView();
      return;
    }
    let targetRepo: string | null = null;
    if (configuredReviewRepo) {
      if (repos.includes(configuredReviewRepo)) {
        targetRepo = configuredReviewRepo;
      } else {
        let canonicalConfigured = path.resolve(configuredReviewRepo);
        try {
          canonicalConfigured = await fs.promises.realpath(canonicalConfigured);
        } catch {
          // Keep resolved path.
        }
        if (disposed || seq !== reviewLoadSeq) {
          return;
        }
        if (repos.includes(canonicalConfigured)) {
          targetRepo = canonicalConfigured;
        }
      }
    }
    const target = targetRepo ? configuredReviewTarget : null;
    targetRepo ??= repos[0];
    let next: BranchReviewSnapshot | null = null;
    let deleted = false;
    if (targetRepo) {
      try {
        let targetRef: string | undefined;
        if (target) {
          const refs = await listBranchRefs(targetRepo);
          if (disposed || seq !== reviewLoadSeq) {
            return;
          }
          // Git's short label changes when a tag or another branch acquires the same name.
          targetRef = [`refs/heads/${target}`, `refs/remotes/${target}`, `refs/${target}`, target]
            .find((ref) => refs.has(ref));
          deleted = !targetRef;
        }
        const effectiveTargetKey =
          target && targetRef ? target : (reviewSnapshot?.repoRoot === targetRepo && reviewSnapshot.branch ? reviewSnapshot.branch : "working-tree");
        const activeBase = configuredReviewBase ?? reviewSnapshot?.baseBranch ?? null;
        const roundCheckpoint =
          reviewSinceLastRound && activeBase
            ? reviewRoundStore.get(targetRepo, activeBase, effectiveTargetKey)
            : undefined;
        next = await loadBranchReview(
          targetRepo,
          configuredReviewBase,
          undefined,
          targetRef,
          mode,
          roundCheckpoint
            ? { round: roundCheckpoint.round, reviewedCommit: roundCheckpoint.reviewedCommit }
            : null,
        );
        if (next && targetRef) {
          next.targetBranch = target;
        }
      } catch {
        next = null;
      }
    }
    if (disposed || seq !== reviewLoadSeq) {
      return;
    }
    if (deleted) {
      configuredReviewTarget = null;
      void context.workspaceState.update(REVIEW_TARGET_KEY, undefined);
    }
    if (reviewSinceLastRound && !next?.sinceReviewRound) {
      reviewSinceLastRound = false;
    }
    discoveredRepoCount = repos.length;
    reviewingWorkingTree = !target || deleted;
    reviewSnapshot = next;
    if (next) {
      for (const file of next.files) {
        snapshotByFile.set(file, next);
      }
    }
    syncBranchReviewView();
  };

  const scheduleSaveRefresh = (): void => {
    if (disposed || !reviewingWorkingTree) {
      return;
    }
    if (saveRefreshTimer !== null) {
      clearTimeout(saveRefreshTimer);
    }
    saveRefreshTimer = setTimeout(() => {
      saveRefreshTimer = null;
      if (!disposed && reviewingWorkingTree) {
        void refreshBranchReview();
      }
    }, 300);
    saveRefreshTimer.unref?.();
  };

  const gitApi = connectGit();
  const saveListener = vscode.workspace.onDidSaveTextDocument((document) => {
    if (document.uri.scheme === "file") {
      scheduleSaveRefresh();
      const lower = document.uri.fsPath.toLowerCase();
      if (lower.endsWith(".md") || lower.endsWith(".mmd") || lower.endsWith(".mermaid")) {
        void refreshSessionFiles();
      }
    }
  });

  const activeTab = () => vscode.window.tabGroups?.activeTabGroup.activeTab;
  const reviewTabs = new WeakMap<vscode.Tab, { snapshot: BranchReviewSnapshot; file?: ChangedFile }>();
  const tabGroups = vscode.window.tabGroups;
  let previousTabGroups = tabGroups?.all ?? [];
  const tabGroupListener = tabGroups?.onDidChangeTabGroups?.(({ opened, closed }) => {
    const before = previousTabGroups.filter((group) => !closed.includes(group));
    previousTabGroups = tabGroups.all;
    const after = previousTabGroups.filter((group) => !opened.includes(group));
    if (before.length !== after.length) {
      return;
    }
    // VS Code 1.95 rebuilds every Tab on group changes. Transfer only directly
    // observed ownership across unchanged surviving tab lists.
    before.forEach((group, groupIndex) => {
      const replacement = after[groupIndex];
      if (group === replacement) {
        return;
      }
      const oldTabs = group.tabs;
      const newTabs = replacement.tabs;
      if (oldTabs.length !== newTabs.length || !oldTabs.some((tab) => reviewTabs.has(tab))) {
        return;
      }
      const sameTab = (tab: vscode.Tab, index: number) => {
        const next = newTabs[index];
        return tab === next || (tab.label === next.label &&
          Object.getPrototypeOf(tab.input ?? {}) === Object.getPrototypeOf(next.input ?? {}) &&
          JSON.stringify(tab.input) === JSON.stringify(next.input));
      };
      if (oldTabs.every(sameTab)) {
        oldTabs.forEach((tab, index) => {
          const review = reviewTabs.get(tab);
          if (review) {
            reviewTabs.set(newTabs[index], review);
          }
        });
      }
    });
  });

  const isMultiDiffTabMatchingSource = (tab: vscode.Tab, sourceUri: vscode.Uri): boolean => {
    const input = tab.input as DiffInput | undefined;
    const tabSource = input?.multiDiffSourceUri ?? input?.multiDiffSource;
    return tabSource?.toString() === sourceUri.toString();
  };

  const recognizedReviewTab = (tab = activeTab()): { snapshot: BranchReviewSnapshot; file?: ChangedFile } | undefined => {
    if (!tab) {
      return undefined;
    }
    const opened = reviewTabs.get(tab);
    const snapshot = opened?.snapshot ?? reviewSnapshot;
    if (!snapshot) {
      return undefined;
    }
    const input = tab.input as DiffInput | undefined;
    const files = opened?.file ? [opened.file] : snapshot.files;
    const matches = (pair: DiffInput, leftUri?: vscode.Uri, rightUri?: vscode.Uri) =>
      pair.original?.toString() === leftUri?.toString() && pair.modified?.toString() === rightUri?.toString();
    if (input?.textDiffs) {
      const entries = input.textDiffs;
      const resources = files.map((file) => buildBranchDiffUris(snapshot, file));
      const matchesEntries = (expected: typeof resources) => entries.length === expected.length &&
        expected.every(({ leftUri, rightUri }, index) => matches(entries[index], leftUri, rightUri));
      const twoSided = resources.filter(({ leftUri, rightUri }) => leftUri && rightUri);
      // Some VS Code versions only expose entries with both sides.
      if ((entries.length > 0 && (matchesEntries(resources) || matchesEntries(twoSided))) ||
          (opened && matchesEntries(twoSided))) {
        return opened ?? { snapshot };
      }
      if (input.multiDiffSourceUri || input.multiDiffSource) {
        const sourceUri = vscode.Uri.from(buildMultiDiffSourceUriComponents(snapshot));
        if (isMultiDiffTabMatchingSource(tab, sourceUri)) {
          return opened ?? { snapshot };
        }
      }
    } else if (input?.multiDiffSourceUri || input?.multiDiffSource) {
      const sourceUri = vscode.Uri.from(buildMultiDiffSourceUriComponents(snapshot));
      if (isMultiDiffTabMatchingSource(tab, sourceUri)) {
        return opened ?? { snapshot };
      }
    } else if (input?.original || input?.modified) {
      if (input.original && input.modified) {
        const file = files.find((candidate) => {
          const { leftUri, rightUri } = buildBranchDiffUris(snapshot, candidate);
          return matches(input, leftUri, rightUri);
        });
        if (file) {
          return { snapshot, file };
        }
      }
    } else if (opened) {
      return opened;
    }
    return undefined;
  };

  const findOpenMultiDiffTabs = (
    includeUnmatchedScheme = false,
  ): Array<{ tab: vscode.Tab; snapshot: BranchReviewSnapshot | null }> => {
    const found: Array<{ tab: vscode.Tab; snapshot: BranchReviewSnapshot | null }> = [];
    const seen = new Set<vscode.Tab>();
    const inspect = (tab: vscode.Tab | undefined): void => {
      if (!tab || seen.has(tab)) {
        return;
      }
      const tracked = reviewTabs.get(tab);
      if (tracked) {
        if (tracked.file === undefined) {
          seen.add(tab);
          found.push({ tab, snapshot: tracked.snapshot });
        }
        return;
      }
      const recognized = recognizedReviewTab(tab);
      if (recognized && recognized.file === undefined) {
        seen.add(tab);
        found.push({ tab, snapshot: recognized.snapshot });
        return;
      }
      if (includeUnmatchedScheme) {
        const input = tab.input as DiffInput | undefined;
        const tabSource = input?.multiDiffSourceUri ?? input?.multiDiffSource;
        if (tabSource?.scheme === MULTI_DIFF_URI_SCHEME) {
          seen.add(tab);
          found.push({ tab, snapshot: null });
        }
      }
    };
    for (const group of vscode.window.tabGroups?.all ?? []) {
      for (const tab of group.tabs) {
        inspect(tab);
      }
      inspect(group.activeTab);
    }
    return found;
  };

  const closeOpenMultiDiffTabs = async (extraTabs: readonly vscode.Tab[] = []): Promise<boolean> => {
    const existing = new Set<vscode.Tab>(findOpenMultiDiffTabs(true).map((entry) => entry.tab));
    for (const tab of extraTabs) {
      if (tab) {
        existing.add(tab);
      }
    }
    const toClose = [...existing];
    if (toClose.length === 0) {
      return false;
    }
    for (const tab of toClose) {
      reviewTabs.delete(tab);
    }
    if (typeof vscode.window.tabGroups?.close === "function") {
      try {
        await vscode.window.tabGroups.close(toClose, true);
      } catch {
        // Ignore close errors if a tab was already closed.
      }
    }
    return true;
  };

  const openSingleFileDiff = async (current: BranchReviewSnapshot, file: ChangedFile): Promise<void> => {
    const { fileUri, leftUri, rightUri, title } = buildBranchDiffUris(current, file);
    const previous = activeTab();
    if (leftUri && rightUri) {
      await vscode.commands.executeCommand("vscode.diff", leftUri, rightUri, title);
    } else {
      await vscode.commands.executeCommand("vscode.changes", title, [[fileUri, leftUri, rightUri]]);
    }
    const opened = activeTab();
    if (opened && opened !== previous) {
      reviewTabs.set(opened, { snapshot: current, file });
    }
  };

  const openBranchDiff = async (file?: ChangedFile): Promise<void> => {
    if (!file || !reviewSnapshot) {
      return;
    }
    const current = snapshotByFile.get(file) ?? reviewSnapshot;
    const currentKey = reviewComparison(current).key;
    const matchingMultiDiff = findOpenMultiDiffTabs().find(
      (entry) => entry.snapshot !== null && reviewComparison(entry.snapshot).key === currentKey,
    );
    if (matchingMultiDiff) {
      const multiDiffSourceUri = vscode.Uri.from(buildMultiDiffSourceUriComponents(current));
      const title = `Branch Review: ${formatReviewScope(current)}`;
      const resources = current.files.map((item) => {
        const { leftUri, rightUri } = buildBranchDiffUris(current, item);
        return { originalUri: leftUri, modifiedUri: rightUri };
      });
      const { leftUri, rightUri } = buildBranchDiffUris(current, file);
      const reveal: { originalUri?: vscode.Uri; modifiedUri?: vscode.Uri } =
        leftUri && rightUri
          ? { originalUri: leftUri, modifiedUri: rightUri }
          : rightUri
            ? { modifiedUri: rightUri }
            : { originalUri: leftUri };
      try {
        await vscode.commands.executeCommand("_workbench.openMultiDiffEditor", {
          multiDiffSourceUri,
          title,
          resources,
          reveal,
        });
        reviewTabs.set(matchingMultiDiff.tab, { snapshot: current });
        const focused = activeTab();
        if (focused && (focused === matchingMultiDiff.tab || isMultiDiffTabMatchingSource(focused, multiDiffSourceUri))) {
          reviewTabs.set(focused, { snapshot: current });
        }
        return;
      } catch {
        // Fall back to single-file diff when _workbench.openMultiDiffEditor is unavailable.
      }
    }
    await openSingleFileDiff(current, file);
  };

  const openAllBranchDiffs = async (): Promise<void> => {
    if (!reviewSnapshot) {
      await refreshBranchReview();
    }
    if (disposed) {
      return;
    }
    if (!reviewSnapshot) {
      void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      return;
    }
    if (reviewSnapshot.files.length === 0) {
      await closeOpenMultiDiffTabs();
      const emptyMsg = reviewSnapshot.targetBranch
        ? `Flotilla: No changes between ${reviewSnapshot.baseBranch} and ${reviewSnapshot.targetBranch}.`
        : `Flotilla: No changes vs ${reviewSnapshot.baseBranch}.`;
      void vscode.window.showInformationMessage(emptyMsg);
      return;
    }
    const current = reviewSnapshot;
    const title = `Branch Review: ${formatReviewScope(current)}`;
    const multiDiffSourceUri = vscode.Uri.from(buildMultiDiffSourceUriComponents(current));
    const diffEntries = current.files.map((file) => buildBranchDiffUris(current, file));
    const resources = diffEntries.map(({ leftUri, rightUri }) => ({
      originalUri: leftUri,
      modifiedUri: rightUri,
    }));
    const triples = diffEntries.map(({ fileUri, leftUri, rightUri }) => [fileUri, leftUri, rightUri]);
    await closeOpenMultiDiffTabs();
    if (disposed) {
      return;
    }
    const beforeTabs = new Set<vscode.Tab>();
    for (const group of vscode.window.tabGroups?.all ?? []) {
      for (const tab of group.tabs) {
        beforeTabs.add(tab);
      }
    }
    const previous = activeTab();
    try {
      await vscode.commands.executeCommand("_workbench.openMultiDiffEditor", {
        multiDiffSourceUri,
        title,
        resources,
      });
    } catch {
      await vscode.commands.executeCommand("vscode.changes", title, triples);
    }
    const opened = activeTab();
    if (opened && opened !== previous) {
      reviewTabs.set(opened, { snapshot: current });
    } else {
      for (const group of vscode.window.tabGroups?.all ?? []) {
        for (const tab of group.tabs) {
          if (!beforeTabs.has(tab) || isMultiDiffTabMatchingSource(tab, multiDiffSourceUri)) {
            reviewTabs.set(tab, { snapshot: current });
          }
        }
      }
    }
  };

  const reloadBranchDiff = async (refreshWithoutDiff = false): Promise<void> => {
    const tab = activeTab();
    const current = reviewSnapshot;
    const opened = recognizedReviewTab(tab);
    if (tab && opened && !reviewTabs.has(tab)) {
      reviewTabs.set(tab, opened);
    }
    const openMultiBefore = refreshWithoutDiff && !opened && current
      ? findOpenMultiDiffTabs().filter((entry) => entry.snapshot?.repoRoot === current.repoRoot)
      : [];
    for (const entry of openMultiBefore) {
      if (entry.snapshot && !reviewTabs.has(entry.tab)) {
        reviewTabs.set(entry.tab, { snapshot: entry.snapshot });
      }
    }
    const canReopenActive = Boolean(opened && current && opened.snapshot.repoRoot === current.repoRoot);
    const canReopenBackgroundMulti = openMultiBefore.length > 0;
    if (!canReopenActive && !refreshWithoutDiff) {
      return;
    }
    const seq = reviewLoadSeq + 1;
    await refreshBranchReview();
    if (disposed || seq !== reviewLoadSeq || !current || reviewSnapshot?.repoRoot !== current.repoRoot) {
      return;
    }
    if (canReopenActive && opened) {
      const active = activeTab();
      const stillOpen = active === tab || (active !== undefined && reviewTabs.get(active) === opened);
      if (!stillOpen) {
        return;
      }
      const relPath = opened.file?.relPath;
      if (relPath !== undefined) {
        const nextFile = reviewSnapshot.files.find((file) => file.relPath === relPath);
        if (nextFile) {
          await openSingleFileDiff(reviewSnapshot, nextFile);
        }
      } else if (reviewSnapshot.files.length === 0) {
        await closeOpenMultiDiffTabs(active ? [active] : []);
        if (!refreshWithoutDiff) {
          const emptyMsg = reviewSnapshot.targetBranch
            ? `Flotilla: No changes between ${reviewSnapshot.baseBranch} and ${reviewSnapshot.targetBranch}.`
            : `Flotilla: No changes vs ${reviewSnapshot.baseBranch}.`;
          void vscode.window.showInformationMessage(emptyMsg);
        }
      } else {
        await openAllBranchDiffs();
      }
      return;
    }
    if (canReopenBackgroundMulti) {
      const stillOpenMulti = findOpenMultiDiffTabs().filter(
        (entry) => entry.snapshot?.repoRoot === current.repoRoot,
      );
      if (stillOpenMulti.length === 0) {
        return;
      }
      if (reviewSnapshot.files.length === 0) {
        await closeOpenMultiDiffTabs(stillOpenMulti.map((entry) => entry.tab));
      } else {
        await openAllBranchDiffs();
      }
    }
  };

  const syncReviewModeContext = () =>
    vscode.commands.executeCommand("setContext", "flotilla.branchReviewDiffMode", reviewDiffMode);

  const setReviewDiffMode = async (mode: ReviewDiffMode): Promise<void> => {
    if (mode === reviewDiffMode) {
      return;
    }
    reviewDiffMode = mode;
    await Promise.all([
      syncReviewModeContext(),
      context.workspaceState.update(REVIEW_MODE_KEY, mode),
      reloadBranchDiff(true),
    ]);
  };

  const toggleReviewDiffMode = () => setReviewDiffMode(reviewDiffMode === "tips" ? "mergeBase" : "tips");

  const pickReviewRepo = async (): Promise<void> => {
    const repos = await getReviewRepos();
    if (disposed) {
      return;
    }
    discoveredRepoCount = repos.length;
    if (repos.length === 0) {
      void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      return;
    }
    const currentRepo = reviewSnapshot?.repoRoot ?? configuredReviewRepo;
    const orderedRepos = [...repos].sort((a, b) => {
      if (a === currentRepo) {
        return -1;
      }
      if (b === currentRepo) {
        return 1;
      }
      return 0;
    });
    const items: Array<vscode.QuickPickItem & { repoRoot: string }> = orderedRepos.map((repoRoot) => ({
      label: path.basename(repoRoot) || repoRoot,
      description: repoRoot === currentRepo ? `(current) ${repoRoot}` : repoRoot,
      picked: repoRoot === currentRepo,
      repoRoot,
    }));
    const picked = await vscode.window.showQuickPick(items, {
      placeHolder: "Select repository for Flotilla Branch Review",
      matchOnDescription: true,
    });
    if (!picked || disposed) {
      return;
    }
    ++reviewLoadSeq;
    reviewSinceLastRound = false;
    configuredReviewRepo = picked.repoRoot;
    configuredReviewTarget = null;
    if (picked.repoRoot !== externalReviewRepo) {
      externalReviewRepo = null;
    }
    reviewingWorkingTree = true;
    await Promise.all([
      clearActiveMr(),
      context.workspaceState.update(REVIEW_REPO_KEY, configuredReviewRepo),
      context.workspaceState.update(REVIEW_TARGET_KEY, undefined),
    ]);
    if (disposed) {
      return;
    }
    await refreshBranchReview();
  };

  const diffBranches = async (): Promise<void> => {
    const repos = await getReviewRepos();
    if (disposed) {
      return;
    }
    discoveredRepoCount = repos.length;
    if (repos.length === 0) {
      void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      return;
    }
    let repoRoot: string;
    if (repos.length === 1) {
      repoRoot = repos[0];
    } else {
      const currentRepo = reviewSnapshot?.repoRoot ?? configuredReviewRepo;
      const orderedRepos = [...repos].sort((a, b) => {
        if (a === currentRepo) {
          return -1;
        }
        if (b === currentRepo) {
          return 1;
        }
        return 0;
      });
      const repoPicked = await vscode.window.showQuickPick(
        orderedRepos.map((root) => ({
          label: path.basename(root) || root,
          description: root === currentRepo ? `(current) ${root}` : root,
          picked: root === currentRepo,
          repoRoot: root,
        })),
        {
          title: "Flotilla: Diff Two Branches (1/3) — Repository",
          placeHolder: "Select repository to compare branches in",
          matchOnDescription: true,
        },
      );
      if (!repoPicked || disposed) {
        return;
      }
      repoRoot = repoPicked.repoRoot;
    }

    let branches: string[];
    try {
      branches = await listBranches(repoRoot);
    } catch {
      branches = [];
    }
    if (disposed) {
      return;
    }

    const currentBase =
      reviewSnapshot?.repoRoot === repoRoot ? reviewSnapshot.baseBranch : configuredReviewBase;
    const baseItems: Array<vscode.QuickPickItem & { base: string }> = [
      {
        label: "HEAD",
        description: currentBase === "HEAD" ? "Current commit · (current)" : "Current commit",
        picked: currentBase === "HEAD",
        base: "HEAD",
      },
      ...branches.map((branch) => ({
        label: branch,
        description: currentBase === branch ? "(current)" : undefined,
        picked: currentBase === branch,
        base: branch,
      })),
    ];
    const basePicked = await vscode.window.showQuickPick(baseItems, {
      title: `Diff Two Branches (${path.basename(repoRoot) || repoRoot}) — Base`,
      placeHolder: "Select base branch (left side of diff)",
    });
    if (!basePicked || disposed) {
      return;
    }

    const targetItems: Array<vscode.QuickPickItem & { target: string | null }> = [
      {
        label: "Working Tree (current branch)",
        description: "Compare against local uncommitted & branch changes",
        target: null,
      },
      ...branches.map((branch) => ({
        label: branch,
        description: branch === basePicked.base ? "(base)" : undefined,
        target: branch,
      })),
    ];
    const targetPicked = await vscode.window.showQuickPick(targetItems, {
      title: `Diff Two Branches (${path.basename(repoRoot) || repoRoot}) — Target`,
      placeHolder: `Select target branch to compare against ${basePicked.base} (right side of diff)`,
    });
    if (!targetPicked || disposed) {
      return;
    }

    const selection = ++reviewLoadSeq;
    reviewSinceLastRound = false;
    configuredReviewRepo = repoRoot;
    configuredReviewBase = basePicked.base;
    configuredReviewTarget = targetPicked.target;
    if (repoRoot !== externalReviewRepo) {
      externalReviewRepo = null;
    }
    reviewingWorkingTree = configuredReviewTarget === null;
    await Promise.all([
      clearActiveMr(),
      context.workspaceState.update(REVIEW_REPO_KEY, configuredReviewRepo),
      context.workspaceState.update(REVIEW_BASE_KEY, configuredReviewBase),
      context.workspaceState.update(REVIEW_TARGET_KEY, configuredReviewTarget ?? undefined),
    ]);
    if (disposed || selection !== reviewLoadSeq) {
      return;
    }
    await refreshBranchReview();
    if (!disposed && selection + 1 === reviewLoadSeq && reviewSnapshot) {
      await openAllBranchDiffs();
    }
  };

  const openGitLabMr = async (initialInput?: unknown, preferredRepoRoot?: string): Promise<void> => {
    const rawInput =
      typeof initialInput === "string"
        ? initialInput
        : await vscode.window.showInputBox({
            title: "Open GitLab MR in Branch Review",
            prompt: "Enter a GitLab MR number (!24) or URL",
            placeHolder: "!24 or https://gitlab.example.com/group/project/-/merge_requests/24",
          });
    if (disposed || rawInput === undefined) {
      return;
    }
    if (rawInput.trim().length === 0) {
      if (typeof initialInput === "string") {
        void vscode.window.showWarningMessage(
          "Flotilla: Invalid GitLab MR input. Expected !123 or a GitLab MR URL.",
        );
      }
      return;
    }
    const parsed = parseGitLabMrInput(rawInput);
    if (!parsed) {
      void vscode.window.showWarningMessage(
        "Flotilla: Invalid GitLab MR input. Expected !123 or a GitLab MR URL.",
      );
      return;
    }
    const credentials = readGitLabCredentials();
    if (!credentials) {
      void vscode.window.showWarningMessage(
        "Flotilla: GitLab credentials not found (set GITLAB_URL and GITLAB_TOKEN or FLOTILLA_GITLAB_ENV).",
      );
      return;
    }
    let credUrl: URL;
    try {
      credUrl = new URL(credentials.url.trim());
    } catch {
      void vscode.window.showErrorMessage("Flotilla: Invalid GITLAB_URL.");
      return;
    }
    const credOrigin = credUrl.origin;
    const credHost = credUrl.hostname.toLowerCase();
    if (parsed.kind === "url" && parsed.origin !== credOrigin) {
      void vscode.window.showErrorMessage(
        `Flotilla: GitLab origin mismatch: ${parsed.origin} does not match configured ${credOrigin}`,
      );
      return;
    }

    if (Object.keys(snapshot.sessions).length === 0) {
      await refresh();
      if (disposed) {
        return;
      }
    }

    const workspaceRepos = await getReviewRepos(false);
    if (disposed) {
      return;
    }
    const sessionDirs: string[] = [];
    for (const session of Object.values(snapshot.sessions)) {
      if (session.dir) {
        sessionDirs.push(session.dir);
      }
      if (session.worktree?.path) {
        sessionDirs.push(session.worktree.path);
      }
      if (session.worktree?.repo) {
        sessionDirs.push(session.worktree.repo);
      }
    }
    const sessionRepos = sessionDirs.length > 0 ? await discoverRepos([], sessionDirs) : [];
    const preferredRoots = preferredRepoRoot ? await discoverRepos([], [preferredRepoRoot]) : [];
    if (disposed) {
      return;
    }

    const orderedCandidates: string[] = [];
    const seenCandidates = new Set<string>();
    const addCandidate = (root: string | null | undefined): void => {
      if (root && !seenCandidates.has(root)) {
        seenCandidates.add(root);
        orderedCandidates.push(root);
      }
    };
    for (const root of preferredRoots) {
      addCandidate(root);
    }
    const currentRepo = reviewSnapshot?.repoRoot ?? configuredReviewRepo;
    addCandidate(currentRepo);
    for (const root of workspaceRepos) {
      addCandidate(root);
    }
    for (const root of sessionRepos) {
      addCandidate(root);
    }

    const repoRemotes = await Promise.all(
      orderedCandidates.map(async (repoRoot) => ({
        repoRoot,
        remotes: await listGitRemotes(repoRoot),
      })),
    );
    if (disposed) {
      return;
    }

    let matchedRepo: string | null = null;
    let matchedRemote: string | null = null;
    let projectPath: string | null = null;

    if (parsed.kind === "url") {
      const targetProjectLower = parsed.projectPath.toLowerCase();
      // Prefer exact projectPath case match first, then case-insensitive match.
      for (const exact of [true, false]) {
        for (const entry of repoRemotes) {
          const hit = entry.remotes.find(
            (r) =>
              r.parsed.host === parsed.host &&
              (exact
                ? r.parsed.projectPath === parsed.projectPath
                : r.parsed.projectPath.toLowerCase() === targetProjectLower),
          );
          if (hit) {
            matchedRepo = entry.repoRoot;
            matchedRemote = hit.name;
            projectPath = parsed.projectPath;
            break;
          }
        }
        if (matchedRepo) {
          break;
        }
      }
      if (!matchedRepo || !matchedRemote || !projectPath) {
        void vscode.window.showWarningMessage(
          `Flotilla: No local Git repository found matching ${parsed.projectPath} (${parsed.host}).`,
        );
        return;
      }
    } else {
      for (const entry of repoRemotes) {
        const hit = entry.remotes.find((r) => r.parsed.host === credHost);
        if (hit) {
          matchedRepo = entry.repoRoot;
          matchedRemote = hit.name;
          projectPath = hit.parsed.projectPath;
          break;
        }
      }
      if (!matchedRepo || !matchedRemote || !projectPath) {
        void vscode.window.showWarningMessage(
          `Flotilla: No local Git repository with a ${credHost} remote found.`,
        );
        return;
      }
    }

    let mr: GitLabMrMetadata;
    try {
      mr = await fetchGitLabMr({
        credentials,
        projectPath,
        iid: parsed.iid,
        expectedOrigin: parsed.kind === "url" ? parsed.origin : undefined,
      });
    } catch (err) {
      void vscode.window.showErrorMessage(`Flotilla: ${(err as Error).message}`);
      return;
    }
    if (disposed) {
      return;
    }

    const { baseRef, headResolvable } = await ensureMrCommitsFetched(matchedRepo, matchedRemote, mr);
    if (disposed) {
      return;
    }
    if (!headResolvable) {
      void vscode.window.showErrorMessage(
        `Flotilla: Could not resolve MR !${mr.iid} commit ${mr.headSha.slice(0, 7)} locally.`,
      );
      return;
    }

    const mode: ReviewDiffMode = "mergeBase";
    const next = await loadBranchReview(matchedRepo, baseRef, undefined, mr.headSha, mode);
    if (disposed) {
      return;
    }
    if (!next) {
      void vscode.window.showErrorMessage(`Flotilla: Failed to load diff for MR !${mr.iid}.`);
      return;
    }
    next.targetBranch = mr.sourceBranch || mr.headSha.slice(0, 7);

    const matchedSession = matchSessionForMr(snapshot.sessions, matchedRepo, mr.sourceBranch);
    if (matchedSession) {
      pinnedName = matchedSession.name;
      await context.workspaceState.update(PINNED_SESSION_KEY, pinnedName);
      updateStatusBar();
    }

    ++reviewLoadSeq;
    reviewSinceLastRound = false;
    reviewDiffMode = mode;
    activeMr = {
      ...mr,
      repoRoot: matchedRepo,
      remoteName: matchedRemote,
      matchedSession: matchedSession?.name ?? null,
    };
    configuredReviewRepo = matchedRepo;
    configuredReviewBase = baseRef;
    configuredReviewTarget = null;
    externalReviewRepo = workspaceRepos.includes(matchedRepo) ? null : matchedRepo;
    reviewingWorkingTree = false;
    discoveredRepoCount = workspaceRepos.includes(matchedRepo)
      ? workspaceRepos.length
      : workspaceRepos.length + 1;
    reviewSnapshot = next;
    for (const file of next.files) {
      snapshotByFile.set(file, next);
    }
    await Promise.all([
      syncReviewModeContext(),
      syncActiveMrContext(),
      context.workspaceState.update(ACTIVE_MR_KEY, activeMr),
      context.workspaceState.update(REVIEW_MODE_KEY, mode),
      context.workspaceState.update(REVIEW_REPO_KEY, configuredReviewRepo),
      context.workspaceState.update(REVIEW_BASE_KEY, configuredReviewBase),
      context.workspaceState.update(REVIEW_TARGET_KEY, undefined),
    ]);
    syncBranchReviewView();
    await openAllBranchDiffs();
  };

  const openMrInGitLab = async (): Promise<void> => {
    if (!activeMr?.webUrl) {
      void vscode.window.showWarningMessage("Flotilla: No active GitLab MR.");
      return;
    }
    await vscode.env.openExternal(vscode.Uri.parse(activeMr.webUrl));
  };

  const pickReviewBase = async (): Promise<void> => {
    let repoRoot = reviewSnapshot?.repoRoot ?? null;
    if (!repoRoot) {
      const repos = await getReviewRepos();
      if (disposed) {
        return;
      }
      discoveredRepoCount = repos.length;
      repoRoot =
        (configuredReviewRepo && repos.includes(configuredReviewRepo) ? configuredReviewRepo : repos[0]) ??
        null;
    }
    if (!repoRoot || disposed) {
      if (!disposed) {
        void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      }
      return;
    }
    let branches: string[];
    try {
      branches = await listBranches(repoRoot);
    } catch {
      branches = [];
    }
    if (disposed) {
      return;
    }
    const currentBase = reviewSnapshot?.baseBranch ?? configuredReviewBase;
    const items: Array<vscode.QuickPickItem & { base: string }> = [
      {
        label: "HEAD",
        description:
          currentBase === "HEAD" ? "Uncommitted changes only · current" : "Uncommitted changes only",
        base: "HEAD",
      },
      ...branches.map((branch) => ({
        label: branch,
        description: currentBase === branch ? "(current)" : undefined,
        base: branch,
      })),
    ];
    const picked = await vscode.window.showQuickPick(items, {
      placeHolder: "Select base branch for Flotilla Branch Review",
    });
    if (!picked || disposed) {
      return;
    }
    ++reviewLoadSeq;
    reviewSinceLastRound = false;
    await clearActiveMr();
    configuredReviewBase = picked.base;
    reviewingWorkingTree = configuredReviewTarget === null;
    await context.workspaceState.update(REVIEW_BASE_KEY, configuredReviewBase);
    if (disposed) {
      return;
    }
    await refreshBranchReview();
  };

  const finishReviewRound = async (): Promise<void> => {
    if (!reviewSnapshot) {
      await refreshBranchReview();
    }
    if (disposed) {
      return;
    }
    if (!reviewSnapshot) {
      void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      return;
    }
    const current = reviewSnapshot;
    const reviewedCommit = current.targetCommit ?? current.headCommit;
    if (!reviewedCommit) {
      void vscode.window.showWarningMessage("Flotilla: Cannot finish review round without a commit.");
      return;
    }
    const targetKey = targetKeyForSnapshot(current);
    const saved = reviewRoundStore.save({
      repoRoot: current.repoRoot,
      baseBranch: current.baseBranch,
      targetKey,
      reviewedCommit,
      finishedAt: new Date().toISOString(),
      diffMode: current.diffMode,
    });
    await context.workspaceState.update(REVIEW_ROUNDS_KEY, reviewRoundStore.toJSON());
    const wasIncremental = reviewSinceLastRound || Boolean(current.sinceReviewRound);
    reviewSinceLastRound = false;
    if (wasIncremental) {
      await refreshBranchReview();
    } else {
      syncReviewRoundContext(current);
    }
    syncReviewInbox();
    void vscode.window.showInformationMessage(
      `Flotilla: Saved Review Round ${saved.round} at ${saved.reviewedCommit.slice(0, 7)}.`,
    );
  };

  const reviewNewChanges = async (): Promise<void> => {
    if (!reviewSnapshot) {
      await refreshBranchReview();
    }
    if (disposed) {
      return;
    }
    if (!reviewSnapshot) {
      void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
      return;
    }
    const current = reviewSnapshot;
    const targetKey = targetKeyForSnapshot(current);
    const checkpoint = reviewRoundStore.get(current.repoRoot, current.baseBranch, targetKey);
    if (!checkpoint) {
      void vscode.window.showWarningMessage("Flotilla: No saved review round for this comparison.");
      return;
    }

    let baseRef = current.baseBranch;
    let targetRef: string | undefined;
    let targetLabel: string | null = current.targetBranch ?? null;
    let currentCommit: string | null = null;

    if (activeMr && activeMr.repoRoot === current.repoRoot) {
      let currentMr = activeMr;
      const creds = readGitLabCredentials();
      if (creds) {
        try {
          const live = await fetchGitLabMr({
            credentials: creds,
            projectPath: currentMr.projectPath,
            iid: currentMr.iid,
          });
          currentMr = { ...currentMr, ...live };
          activeMr = currentMr;
          void context.workspaceState.update(ACTIVE_MR_KEY, activeMr);
        } catch {
          // Fall back to cached MR metadata.
        }
      }
      if (disposed) {
        return;
      }
      const fetched = await ensureMrCommitsFetched(currentMr.repoRoot, currentMr.remoteName, currentMr);
      if (disposed) {
        return;
      }
      baseRef = fetched.baseRef;
      targetRef = currentMr.headSha;
      targetLabel = currentMr.sourceBranch || currentMr.headSha.slice(0, 7);
      currentCommit = fetched.headResolvable ? currentMr.headSha : null;
    } else if (configuredReviewTarget) {
      const refs = await listBranchRefs(current.repoRoot);
      if (disposed) {
        return;
      }
      targetRef = [
        `refs/heads/${configuredReviewTarget}`,
        `refs/remotes/${configuredReviewTarget}`,
        `refs/${configuredReviewTarget}`,
        configuredReviewTarget,
      ].find((ref) => refs.has(ref));
      targetLabel = targetRef ? configuredReviewTarget : null;
      currentCommit = targetRef
        ? await resolveLocalCommit(current.repoRoot, targetRef)
        : await resolveLocalCommit(current.repoRoot, "HEAD");
    } else {
      currentCommit = await resolveLocalCommit(current.repoRoot, "HEAD");
    }

    if (disposed) {
      return;
    }
    if (!currentCommit) {
      void vscode.window.showWarningMessage("Flotilla: Cannot review new changes without a commit.");
      return;
    }

    const ancestry = await checkReviewRoundAncestry(
      current.repoRoot,
      checkpoint.reviewedCommit,
      currentCommit,
    );
    if (disposed) {
      return;
    }
    if (ancestry === "missing") {
      reviewSinceLastRound = false;
      void vscode.commands.executeCommand("setContext", "flotilla.reviewingNewChanges", false);
      void vscode.window.showWarningMessage(
        `Flotilla: Saved reviewed commit ${checkpoint.reviewedCommit.slice(0, 7)} from Round ${checkpoint.round} is no longer available locally; showing full branch diff.`,
      );
      await refreshBranchReview();
      return;
    }

    const next = await loadBranchReview(
      current.repoRoot,
      baseRef,
      undefined,
      targetRef,
      reviewDiffMode,
      { round: checkpoint.round, reviewedCommit: checkpoint.reviewedCommit },
    );
    if (disposed || !next) {
      return;
    }
    if (targetLabel) {
      next.targetBranch = targetLabel;
    }

    const nextTargetCommit = next.targetCommit ?? next.headCommit;
    if (
      ancestry === "ancestor" &&
      checkpoint.reviewedCommit === nextTargetCommit &&
      next.files.length === 0
    ) {
      void vscode.window.showInformationMessage(
        `Flotilla: No new changes since Round ${checkpoint.round} (${checkpoint.reviewedCommit.slice(0, 7)}).`,
      );
      return;
    }

    ++reviewLoadSeq;
    reviewSinceLastRound = true;
    reviewSnapshot = next;
    for (const file of next.files) {
      snapshotByFile.set(file, next);
    }
    syncBranchReviewView();
    if (ancestry === "diverged") {
      void vscode.window.showWarningMessage(
        `Flotilla: Branch was rebased or force-pushed since Round ${checkpoint.round} (${checkpoint.reviewedCommit.slice(0, 7)}); diff may include rebased changes.`,
      );
    }
    await openAllBranchDiffs();
  };

  const showFullBranchReview = async (): Promise<void> => {
    const hadMultiDiff = findOpenMultiDiffTabs().some(
      (entry) => entry.snapshot?.repoRoot === reviewSnapshot?.repoRoot,
    );
    reviewSinceLastRound = false;
    void vscode.commands.executeCommand("setContext", "flotilla.reviewingNewChanges", false);
    await refreshBranchReview();
    if (disposed || !hadMultiDiff || !reviewSnapshot) {
      return;
    }
    if (reviewSnapshot.files.length > 0) {
      await openAllBranchDiffs();
    } else {
      await closeOpenMultiDiffTabs();
    }
  };

  const reviewInboxProvider: vscode.TreeDataProvider<ReviewInboxEntry> = {
    onDidChangeTreeData: reviewInboxEmitter.event,
    getTreeItem(entry: ReviewInboxEntry): vscode.TreeItem {
      const targetLabel = entry.mrInput ?? entry.targetBranch ?? "Working Tree";
      const item = new vscode.TreeItem(
        `${entry.sessionName} · ${targetLabel}`,
        vscode.TreeItemCollapsibleState.None,
      );
      item.id = entry.id;
      item.contextValue = "reviewInboxItem";
      item.iconPath = new vscode.ThemeIcon(
        entry.readyThreadCount > 0
          ? "pass-filled"
          : entry.questionId
            ? "bell-dot"
            : "git-pull-request",
      );
      const descParts: string[] = [];
      if (entry.repoRoot) {
        descParts.push(path.basename(entry.repoRoot) || entry.repoRoot);
      }
      if (entry.reason) {
        descParts.push(entry.reason);
      }
      if (entry.reviewedRound) {
        descParts.push(`Round ${entry.reviewedRound.round}`);
      }
      if (entry.readyThreadCount > 0) {
        descParts.push(
          entry.readyThreadCount === 1
            ? "1 ready"
            : `${entry.readyThreadCount} ready`,
        );
      } else if (entry.threadCount > 0) {
        descParts.push(
          entry.threadCount === 1 ? "1 thread" : `${entry.threadCount} threads`,
        );
      }
      if (entry.draftCount > 0) {
        descParts.push(entry.draftCount === 1 ? "1 draft" : `${entry.draftCount} drafts`);
      }
      item.description = descParts.join(" · ");
      item.command = {
        title: "Open Ready for Review Item",
        command: "flotilla.openReviewInboxItem",
        arguments: [entry],
      };
      const tipLines = [
        `**${entry.sessionName}** — ${targetLabel}`,
        entry.repoRoot ? `Repo: \`${entry.repoRoot}\`` : "",
        `Reason: ${entry.reason}`,
        entry.reviewedRound
          ? `Last reviewed: Round ${entry.reviewedRound.round} (${entry.reviewedRound.reviewedCommit.slice(0, 7)})`
          : "",
      ].filter(Boolean);
      item.tooltip = new vscode.MarkdownString(tipLines.join("\n\n"));
      return item;
    },
    getChildren(element?: ReviewInboxEntry): ReviewInboxEntry[] {
      return element ? [] : reviewInboxEntries;
    },
  };

  reviewInboxView = vscode.window.createTreeView("flotilla.reviewInbox", {
    treeDataProvider: reviewInboxProvider,
  });

  const dismissReviewInboxItem = async (entry?: ReviewInboxEntry): Promise<void> => {
    if (!entry?.id) {
      return;
    }
    dismissedInbox[entry.id] = entry.signalVersion;
    await context.workspaceState.update(DISMISSED_INBOX_KEY, dismissedInbox);
    syncReviewInbox();
  };

  const openReviewInboxItem = async (entry?: ReviewInboxEntry): Promise<void> => {
    if (!entry) {
      return;
    }
    pinnedName = entry.sessionName;
    await context.workspaceState.update(PINNED_SESSION_KEY, pinnedName);
    updateStatusBar();

    const shouldUnhideComments =
      commentsHidden && (entry.draftCount > 0 || entry.threadCount > 0);
    if (shouldUnhideComments) {
      commentsHidden = false;
      for (const draft of reviewStore.list()) {
        const meta = draftMetaById.get(draft.id);
        if (meta) {
          mountThreadForDraft(draft, meta);
        }
      }
      for (const thread of submittedThreadStore.list()) {
        if (thread.status !== "resolved") {
          mountOrUpdateSubmittedThread(thread);
        }
      }
      syncReviewContext();
    }

    let resolvedRepo: string;
    let openedViaMr = false;
    if (entry.mrInput) {
      await openGitLabMr(entry.mrInput, entry.repoRoot || undefined);
      if (disposed) {
        return;
      }
      if (pinnedName !== entry.sessionName) {
        pinnedName = entry.sessionName;
        await context.workspaceState.update(PINNED_SESSION_KEY, pinnedName);
        updateStatusBar();
      }
      if (!reviewSnapshot) {
        return;
      }
      resolvedRepo = reviewSnapshot.repoRoot;
      openedViaMr = true;
    } else {
      const workspaceRepos = await getReviewRepos(false);
      if (disposed) {
        return;
      }
      const discovered = entry.repoRoot ? await discoverRepos([], [entry.repoRoot]) : [];
      if (disposed) {
        return;
      }
      const candidateRepo = discovered[0] ?? (entry.repoRoot ? path.resolve(entry.repoRoot) : null);
      if (!candidateRepo) {
        void vscode.window.showWarningMessage("Flotilla: No Git repository found.");
        return;
      }
      resolvedRepo = candidateRepo;

      ++reviewLoadSeq;
      reviewSinceLastRound = false;
      configuredReviewRepo = resolvedRepo;
      configuredReviewBase =
        entry.baseBranch ??
        entry.reviewedRound?.baseBranch ??
        (resolvedRepo !== reviewSnapshot?.repoRoot ? null : configuredReviewBase);
      configuredReviewTarget = entry.targetBranch ?? null;
      externalReviewRepo = workspaceRepos.includes(resolvedRepo) ? null : resolvedRepo;
      reviewingWorkingTree = configuredReviewTarget === null;
      await Promise.all([
        clearActiveMr(),
        context.workspaceState.update(REVIEW_REPO_KEY, configuredReviewRepo),
        context.workspaceState.update(REVIEW_BASE_KEY, configuredReviewBase ?? undefined),
        context.workspaceState.update(REVIEW_TARGET_KEY, configuredReviewTarget ?? undefined),
      ]);
      if (disposed) {
        return;
      }
      await refreshBranchReview();
      if (disposed || !reviewSnapshot) {
        return;
      }
    }

    const round =
      entry.reviewedRound ??
      reviewRoundStore.get(
        reviewSnapshot.repoRoot,
        reviewSnapshot.baseBranch,
        targetKeyForSnapshot(reviewSnapshot),
      );
    let activatedIncremental = false;
    if (round) {
      const currentCommit = reviewSnapshot.targetCommit ?? reviewSnapshot.headCommit;
      if (currentCommit) {
        const ancestry = await checkReviewRoundAncestry(
          reviewSnapshot.repoRoot,
          round.reviewedCommit,
          currentCommit,
        );
        if (!disposed && ancestry !== "missing") {
          let targetRef: string | undefined;
          if (openedViaMr && activeMr) {
            targetRef = activeMr.headSha;
          } else if (configuredReviewTarget) {
            const refs = await listBranchRefs(reviewSnapshot.repoRoot);
            targetRef = [
              `refs/heads/${configuredReviewTarget}`,
              `refs/remotes/${configuredReviewTarget}`,
              `refs/${configuredReviewTarget}`,
              configuredReviewTarget,
            ].find((ref) => refs.has(ref));
          }
          const incSnap = await loadBranchReview(
            reviewSnapshot.repoRoot,
            reviewSnapshot.baseBranch,
            undefined,
            targetRef,
            reviewDiffMode,
            { round: round.round, reviewedCommit: round.reviewedCommit },
          );
          if (!disposed && incSnap && incSnap.sinceReviewRound && incSnap.files.length > 0) {
            if (openedViaMr && activeMr) {
              incSnap.targetBranch = activeMr.sourceBranch || activeMr.headSha.slice(0, 7);
            } else if (targetRef && configuredReviewTarget) {
              incSnap.targetBranch = configuredReviewTarget;
            }
            reviewSinceLastRound = true;
            reviewSnapshot = incSnap;
            for (const file of incSnap.files) {
              snapshotByFile.set(file, incSnap);
            }
            activatedIncremental = true;
            syncBranchReviewView();
          }
        }
      }
    }

    if (commentsHidden) {
      const repoHasComments =
        reviewStore.list().some((d) => isInsideRepo(d.filePath, resolvedRepo)) ||
        submittedThreadStore
          .list()
          .some((t) => t.status !== "resolved" && (t.repoRoot === resolvedRepo || isInsideRepo(t.filePath, resolvedRepo)));
      if (repoHasComments) {
        commentsHidden = false;
        for (const draft of reviewStore.list()) {
          const meta = draftMetaById.get(draft.id);
          if (meta) {
            mountThreadForDraft(draft, meta);
          }
        }
        for (const thread of submittedThreadStore.list()) {
          if (thread.status !== "resolved") {
            mountOrUpdateSubmittedThread(thread);
          }
        }
        syncReviewContext();
      }
    }

    if (!disposed && (!openedViaMr || activatedIncremental)) {
      await openAllBranchDiffs();
    }
  };

  const canonicalizeSync = (targetPath: string): string => {
    try {
      return path.resolve(fs.realpathSync(targetPath));
    } catch {
      return path.resolve(targetPath);
    }
  };

  const countPendingCommentsForFile = (absPath: string): number => {
    const target = canonicalizeSync(absPath);
    let count = 0;
    for (const draft of reviewStore.list()) {
      if (draft.isDirectory) {
        continue;
      }
      if (canonicalizeSync(draft.filePath) === target) {
        count++;
      }
    }
    return count;
  };

  const sessionFilesProvider: vscode.TreeDataProvider<SessionFileNode> = {
    onDidChangeTreeData: sessionFilesEmitter.event,
    getTreeItem(node: SessionFileNode): vscode.TreeItem {
      if (node.kind === "group") {
        const state =
          node.group === "docs"
            ? vscode.TreeItemCollapsibleState.Collapsed
            : vscode.TreeItemCollapsibleState.Expanded;
        const item = new vscode.TreeItem(node.label, state);
        item.id = `group:${node.group}`;
        item.contextValue = "sessionFileGroup";
        return item;
      }
      const label = path.basename(node.displayPath) || node.displayPath;
      const item = new vscode.TreeItem(label, vscode.TreeItemCollapsibleState.None);
      item.id = `${node.group}:${node.displayPath}`;
      item.contextValue = node.isSpec ? "sessionSpecFile" : "sessionArtifactFile";
      item.iconPath = new vscode.ThemeIcon(
        node.missing
          ? "warning"
          : node.group === "starred"
            ? "star-full"
            : node.isSpec
              ? "file-text"
              : "markdown",
      );
      const descParts: string[] = [];
      const dir = path.posix.dirname(node.displayPath.replace(/\\/g, "/"));
      if (dir && dir !== "." && dir !== "/") {
        descParts.push(dir);
      }
      if (node.missing) {
        descParts.push("missing");
      }
      const pendingCount = countPendingCommentsForFile(node.absPath);
      if (pendingCount > 0) {
        descParts.push(pendingCount === 1 ? "1 comment" : `${pendingCount} comments`);
      }
      if (descParts.length > 0) {
        item.description = descParts.join(" · ");
      }
      item.command = {
        title: "Open Session File",
        command: "flotilla.openSessionFile",
        arguments: [node],
      };
      const tipLines = [
        `**${node.displayPath}**`,
        node.missing ? "Missing on disk" : `\`${node.absPath}\``,
        node.mtime ? `Modified: ${node.mtime}` : "",
      ].filter(Boolean);
      item.tooltip = new vscode.MarkdownString(tipLines.join("\n\n"));
      return item;
    },
    getChildren(element?: SessionFileNode): SessionFileNode[] {
      if (!sessionArtifacts) {
        return [];
      }
      const baseDir = sessionArtifactsSessionDir ?? "";
      if (!element) {
        const groups: SessionFileNode[] = [];
        if (sessionArtifacts.specs.length > 0) {
          groups.push({ kind: "group", group: "specs", label: "Specs" });
        }
        if (sessionArtifacts.starred.length > 0) {
          groups.push({ kind: "group", group: "starred", label: "Starred" });
        }
        if (sessionArtifacts.decision_log || sessionArtifacts.docs.length > 0) {
          groups.push({ kind: "group", group: "docs", label: "Docs & Decision Log" });
        }
        return groups;
      }
      if (element.kind !== "group") {
        return [];
      }
      const specsList = knownSpecPaths();
      if (element.group === "specs") {
        return sessionArtifacts.specs.map((entry) => {
          const absPath = resolveArtifactAbsPath(entry, baseDir);
          return {
            kind: "file",
            group: "specs",
            displayPath: entry.path,
            absPath,
            missing: false,
            mtime: entry.mtime,
            isSpec: entry.path.toLowerCase().endsWith(".md"),
          };
        });
      }
      if (element.group === "starred") {
        return sessionArtifacts.starred.map((entry) => {
          const absPath = resolveArtifactAbsPath(entry, baseDir);
          return {
            kind: "file",
            group: "starred",
            displayPath: entry.value,
            absPath,
            missing: entry.missing,
            mtime: entry.mtime,
            isSpec: isSpecFilePath(absPath, sessionArtifactsSessionDir, specsList),
          };
        });
      }
      const docEntries = [
        ...(sessionArtifacts.decision_log ? [sessionArtifacts.decision_log] : []),
        ...sessionArtifacts.docs,
      ];
      return docEntries.map((entry) => {
        const absPath = resolveArtifactAbsPath(entry, baseDir);
        return {
          kind: "file",
          group: "docs",
          displayPath: entry.path,
          absPath,
          missing: false,
          mtime: entry.mtime,
          isSpec: isSpecFilePath(absPath, sessionArtifactsSessionDir, specsList),
        };
      });
    },
  };

  sessionFilesView = vscode.window.createTreeView("flotilla.sessionFiles", {
    treeDataProvider: sessionFilesProvider,
  });
  sessionFilesView.message = "No session matched.";

  const openSessionFile = async (node?: SessionFileNode): Promise<void> => {
    if (!node || node.kind !== "file") {
      return;
    }
    if (node.missing) {
      void vscode.window.showWarningMessage(`Flotilla: File is missing: ${node.displayPath}`);
      return;
    }
    try {
      await fs.promises.access(node.absPath);
    } catch {
      void vscode.window.showWarningMessage(`Flotilla: File is missing: ${node.displayPath}`);
      return;
    }
    await vscode.window.showTextDocument(vscode.Uri.file(node.absPath));
  };

  const cleanup = (): void => {
    if (disposed) {
      return;
    }
    disposed = true;
    refreshPending = false;
    if (saveRefreshTimer !== null) {
      clearTimeout(saveRefreshTimer);
      saveRefreshTimer = null;
    }
    poller.stop();
    disposeAllThreads();
    disposeAllSubmittedThreads();
    reviewStore.clear();
    saveListener.dispose();
    tabGroupListener?.dispose();
    for (const listener of [...gitListeners, ...repoListeners.values()]) {
      listener.dispose();
    }
    checkboxListener.dispose();
    baseContentProvider.dispose();
    branchReviewView.dispose();
    branchReviewEmitter.dispose();
    reviewInboxView?.dispose();
    reviewInboxEmitter.dispose();
    sessionFilesView?.dispose();
    sessionFilesEmitter.dispose();
    statusBar.dispose();
    commentController.dispose();
    submittedCommentController.dispose();
    reviewDecoration.dispose();
    if (activeCleanup === cleanup) {
      activeCleanup = null;
    }
  };
  activeCleanup = cleanup;

  context.subscriptions.push(
    { dispose: cleanup },
    vscode.commands.registerCommand("flotilla.showMenu", showMenu),
    vscode.commands.registerCommand("flotilla.switchSession", switchSession),
    vscode.commands.registerCommand("flotilla.openInBrowser", openInBrowser),
    vscode.commands.registerCommand("flotilla.refresh", () => poller.triggerNow()),
    vscode.commands.registerCommand("flotilla.sendSelection", sendSelection),
    vscode.commands.registerCommand("flotilla.addSelectionToReview", addSelectionToReview),
    vscode.commands.registerCommand("flotilla.addResourceToReview", addResourceToReview),
    vscode.commands.registerCommand("flotilla.sendDiagnostic", sendDiagnostic),
    vscode.commands.registerCommand("flotilla.addReviewComment", addReviewComment),
    vscode.commands.registerCommand("flotilla.editReviewComment", editReviewComment),
    vscode.commands.registerCommand("flotilla.saveReviewComment", saveReviewComment),
    vscode.commands.registerCommand("flotilla.cancelEditReviewComment", cancelEditReviewComment),
    vscode.commands.registerCommand("flotilla.deleteReviewComment", deleteReviewComment),
    vscode.commands.registerCommand("flotilla.sendSingleReviewComment", sendSingleReviewComment),
    vscode.commands.registerCommand("flotilla.sendReviewComments", sendReviewComments),
    vscode.commands.registerCommand("flotilla.clearReviewComments", clearReviewComments),
    vscode.commands.registerCommand("flotilla.toggleReviewComments", toggleReviewComments),
    vscode.commands.registerCommand("flotilla.showReviewComments", () => {
      if (commentsHidden) {
        toggleReviewComments();
      }
    }),
    vscode.commands.registerCommand("flotilla.answerQuestion", () => answerQuestion()),
    vscode.commands.registerCommand("flotilla.nextWaiting", () => answerQuestion(true)),
    vscode.commands.registerCommand("flotilla.openSessionInNewWindow", openSessionInNewWindow),
    vscode.commands.registerCommand("flotilla.manageReviewComments", manageReviewComments),
    vscode.commands.registerCommand("flotilla.toggleReviewGrouping", toggleReviewGrouping),
    vscode.commands.registerCommand("flotilla.reloadBranchDiff", () => reloadBranchDiff()),
    vscode.commands.registerCommand("flotilla.toggleReviewDiffMode", toggleReviewDiffMode),
    vscode.commands.registerCommand("flotilla.compareReviewTips", () => setReviewDiffMode("tips")),
    vscode.commands.registerCommand("flotilla.compareReviewSinceSplit", () => setReviewDiffMode("mergeBase")),
    vscode.commands.registerCommand("flotilla.openBranchDiff", openBranchDiff),
    vscode.commands.registerCommand("flotilla.openAllBranchDiffs", openAllBranchDiffs),
    vscode.commands.registerCommand("flotilla.pickReviewBase", pickReviewBase),
    vscode.commands.registerCommand("flotilla.pickReviewRepo", pickReviewRepo),
    vscode.commands.registerCommand("flotilla.diffBranches", diffBranches),
    vscode.commands.registerCommand("flotilla.openGitLabMr", openGitLabMr),
    vscode.commands.registerCommand("flotilla.openMrInGitLab", openMrInGitLab),
    vscode.commands.registerCommand("flotilla.refreshBranchReview", refreshBranchReview),
    vscode.commands.registerCommand("flotilla.finishReviewRound", finishReviewRound),
    vscode.commands.registerCommand("flotilla.reviewNewChanges", reviewNewChanges),
    vscode.commands.registerCommand("flotilla.showFullBranchReview", showFullBranchReview),
    vscode.commands.registerCommand("flotilla.showReviewThreadFix", showReviewThreadFix),
    vscode.commands.registerCommand("flotilla.markReviewThreadReady", markReviewThreadReady),
    vscode.commands.registerCommand("flotilla.resolveReviewThread", resolveReviewThread),
    vscode.commands.registerCommand("flotilla.reopenReviewThread", reopenReviewThread),
    vscode.commands.registerCommand("flotilla.dismissReviewThread", dismissReviewThread),
    vscode.commands.registerCommand("flotilla.openReviewInboxItem", openReviewInboxItem),
    vscode.commands.registerCommand("flotilla.dismissReviewInboxItem", dismissReviewInboxItem),
    vscode.commands.registerCommand("flotilla.refreshReviewInbox", async () => {
      await poller.triggerNow();
      syncReviewInbox();
    }),
    vscode.commands.registerCommand("flotilla.openSessionFile", openSessionFile),
    vscode.commands.registerCommand("flotilla.refreshSessionFiles", () => refreshSessionFiles()),
    vscode.languages.registerCodeActionsProvider({ pattern: "**" }, codeActionProvider, {
      providedCodeActionKinds: [vscode.CodeActionKind.QuickFix],
    }),
    vscode.window.onDidChangeActiveTextEditor(() => updateStatusBar()),
    vscode.window.onDidChangeVisibleTextEditors(() => syncReviewDecorations()),
    vscode.workspace.onDidChangeWorkspaceFolders(() => {
      updateStatusBar();
      void refreshBranchReview();
    }),
    vscode.window.onDidChangeWindowState((state) => poller.setFocused(state.focused)),
    vscode.workspace.onDidChangeConfiguration((event) => {
      const modeChanged = event.affectsConfiguration(`flotilla.${REVIEW_MODE_SETTING}`);
      if (!modeChanged && !event.affectsConfiguration("flotilla")) {
        return;
      }
      const next = readConfig();
      if (modeChanged) {
        reviewDiffMode = next.reviewDiffMode;
        void syncReviewModeContext();
        void context.workspaceState.update(REVIEW_MODE_KEY, undefined);
        void reloadBranchDiff(true);
      }
      const homeChanged = next.home !== config.home;
      config = next;
      poller.setIntervalMs(config.pollIntervalMs);
      if (homeChanged) {
        client = new FlotillaClient(path.join(resolveFlotillaHome(config.home), "state", "flotilla.sock"));
        refreshPending = true;
        void poller.triggerNow();
      } else {
        updateStatusBar();
      }
    }),
  );

  updateStatusBar(false);
  syncReviewInbox();
  void refreshSessionFiles();
  void syncReviewModeContext();
  void syncActiveMrContext();
  syncReviewRoundContext(reviewSnapshot);
  poller.start();
  void poller.triggerNow();
  void refreshBranchReview();
}

export function deactivate(): void {
  activeCleanup?.();
}
