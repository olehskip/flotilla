import { execFile } from "node:child_process";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export const BASE_URI_SCHEME = "flotilla-base";
export const MULTI_DIFF_URI_SCHEME = "flotilla-review";

export type ReviewDiffMode = "tips" | "mergeBase";

export type ChangedFileStatus = "M" | "A" | "D" | "R" | "U";

export interface NameStatusEntry {
  relPath: string;
  oldPath?: string;
  status: "M" | "A" | "D" | "R";
}

export interface NumstatEntry {
  added: number | null;
  removed: number | null;
}

export interface ChangedFile {
  relPath: string;
  oldPath?: string;
  status: ChangedFileStatus;
  added: number | null;
  removed: number | null;
  fingerprint: string;
}

export interface BranchReviewSnapshot {
  repoRoot: string;
  branch: string;
  baseBranch: string;
  diffMode: ReviewDiffMode;
  baseCommit: string | null;
  leftCommit: string | null;
  headCommit: string | null;
  targetBranch?: string | null;
  targetCommit?: string | null;
  sinceReviewRound?: { round: number; reviewedCommit: string; diverged: boolean } | null;
  files: ChangedFile[];
}

export interface BaseUriComponents {
  scheme: string;
  path: string;
  query: string;
}

export interface BaseUriQuery {
  repoRoot: string;
  ref: string;
  relPath: string;
  empty: boolean;
}

export type GitExec = (args: readonly string[], cwd: string) => Promise<string>;

export function parseNameStatus(output: string): NameStatusEntry[] {
  if (!output) {
    return [];
  }
  const tokens = output.split("\0");
  const entries: NameStatusEntry[] = [];
  let i = 0;
  while (i < tokens.length) {
    const statusToken = tokens[i++];
    if (!statusToken) {
      continue;
    }
    const code = statusToken[0];
    if (code === "R" || code === "C") {
      const oldPath = tokens[i++];
      const newPath = tokens[i++];
      if (!oldPath || !newPath) {
        continue;
      }
      if (code === "R") {
        entries.push({ status: "R", relPath: newPath, oldPath });
      } else {
        entries.push({ status: "A", relPath: newPath });
      }
      continue;
    }
    const relPath = tokens[i++];
    if (!relPath) {
      continue;
    }
    const status: NameStatusEntry["status"] =
      code === "A" || code === "D" || code === "M" ? code : "M";
    entries.push({ status, relPath });
  }
  return entries;
}

export function parseNumstat(output: string): Map<string, NumstatEntry> {
  const result = new Map<string, NumstatEntry>();
  if (!output) {
    return result;
  }
  const tokens = output.split("\0");
  let i = 0;
  while (i < tokens.length) {
    const entry = tokens[i++];
    if (!entry) {
      continue;
    }
    const firstTab = entry.indexOf("\t");
    if (firstTab === -1) {
      continue;
    }
    const secondTab = entry.indexOf("\t", firstTab + 1);
    if (secondTab === -1) {
      continue;
    }
    const addedRaw = entry.slice(0, firstTab);
    const removedRaw = entry.slice(firstTab + 1, secondTab);
    const pathPart = entry.slice(secondTab + 1);
    const added = addedRaw === "-" ? null : Number.parseInt(addedRaw, 10);
    const removed = removedRaw === "-" ? null : Number.parseInt(removedRaw, 10);
    if ((added !== null && Number.isNaN(added)) || (removed !== null && Number.isNaN(removed))) {
      continue;
    }
    if (pathPart.length === 0) {
      const oldPath = tokens[i++];
      const newPath = tokens[i++];
      if (!oldPath || !newPath) {
        continue;
      }
      result.set(newPath, { added, removed });
    } else {
      result.set(pathPart, { added, removed });
    }
  }
  return result;
}

export function parseNullSeparatedPaths(output: string): string[] {
  if (!output) {
    return [];
  }
  return output.split("\0").filter((entry) => entry.length > 0);
}

export function parseRawBlobOids(output: string): Map<string, string> {
  const result = new Map<string, string>();
  if (!output) {
    return result;
  }
  const tokens = output.split("\0");
  let i = 0;
  while (i < tokens.length) {
    const metaToken = tokens[i++]?.trim();
    if (!metaToken) {
      continue;
    }
    const body = metaToken.startsWith(":") ? metaToken.slice(1) : metaToken;
    const parts = body.split(" ");
    if (parts.length < 5) {
      continue;
    }
    const newOid = parts[3];
    const statusToken = parts[4];
    const code = statusToken[0];
    if (code === "R" || code === "C") {
      const oldPath = tokens[i++];
      const newPath = tokens[i++];
      if (!oldPath || !newPath) {
        continue;
      }
      result.set(newPath, newOid);
      continue;
    }
    const relPath = tokens[i++];
    if (!relPath) {
      continue;
    }
    result.set(relPath, code === "D" ? "deleted" : newOid);
  }
  return result;
}

export function fingerprintContent(content: Buffer | string | null): string {
  if (content === null) {
    return "deleted";
  }
  return crypto.createHash("sha256").update(content).digest("hex");
}

export function countTextLines(bytes: Buffer): NumstatEntry {
  if (bytes.length === 0) {
    return { added: 0, removed: 0 };
  }
  if (bytes.indexOf(0) !== -1) {
    return { added: null, removed: null };
  }
  let lines = 0;
  for (let i = 0; i < bytes.length; i++) {
    if (bytes[i] === 0x0a) {
      lines++;
    }
  }
  if (bytes[bytes.length - 1] !== 0x0a) {
    lines++;
  }
  return { added: lines, removed: 0 };
}

export function mergeChangedFiles(
  nameStatus: readonly NameStatusEntry[],
  numstat: ReadonlyMap<string, NumstatEntry>,
  untrackedPaths: readonly string[],
  fingerprints: ReadonlyMap<string, string>,
  untrackedStats?: ReadonlyMap<string, NumstatEntry>,
): ChangedFile[] {
  const byPath = new Map<string, ChangedFile>();
  for (const entry of nameStatus) {
    const stat = numstat.get(entry.relPath) ?? { added: 0, removed: 0 };
    const file: ChangedFile = {
      relPath: entry.relPath,
      status: entry.status,
      added: stat.added,
      removed: stat.removed,
      fingerprint: entry.status === "D" ? "deleted" : (fingerprints.get(entry.relPath) ?? ""),
    };
    if (entry.status === "R" && entry.oldPath) {
      file.oldPath = entry.oldPath;
    }
    byPath.set(entry.relPath, file);
  }
  for (const relPath of untrackedPaths) {
    if (!relPath || byPath.has(relPath)) {
      continue;
    }
    const stat = untrackedStats?.get(relPath) ?? { added: 0, removed: 0 };
    byPath.set(relPath, {
      relPath,
      status: "U",
      added: stat.added,
      removed: stat.removed,
      fingerprint: fingerprints.get(relPath) ?? "",
    });
  }
  return [...byPath.values()].sort((a, b) =>
    a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0,
  );
}

export class ViewedFilesStore {
  private readonly entries = new Map<string, string>();

  constructor(initial?: Record<string, string>) {
    if (initial && typeof initial === "object") {
      for (const [relPath, fp] of Object.entries(initial)) {
        if (typeof fp === "string" && fp.length > 0) {
          this.entries.set(relPath, fp);
        }
      }
    }
  }

  isViewed(relPath: string, currentFingerprint: string): boolean {
    if (!currentFingerprint) {
      return false;
    }
    return this.entries.get(relPath) === currentFingerprint;
  }

  markViewed(relPath: string, fingerprint: string): void {
    if (!fingerprint) {
      this.entries.delete(relPath);
      return;
    }
    this.entries.set(relPath, fingerprint);
  }

  unmarkViewed(relPath: string): void {
    this.entries.delete(relPath);
  }

  setViewed(relPath: string, fingerprint: string, viewed: boolean): void {
    if (viewed) {
      this.markViewed(relPath, fingerprint);
    } else {
      this.unmarkViewed(relPath);
    }
  }

  countViewed(files: readonly Pick<ChangedFile, "relPath" | "fingerprint">[]): number {
    let count = 0;
    for (const file of files) {
      if (this.isViewed(file.relPath, file.fingerprint)) {
        count++;
      }
    }
    return count;
  }

  clear(): void {
    this.entries.clear();
  }

  toJSON(): Record<string, string> {
    return Object.fromEntries(this.entries);
  }
}

export function buildMultiDiffSourceUriComponents(
  snapshot: Pick<
    BranchReviewSnapshot,
    | "repoRoot"
    | "baseBranch"
    | "branch"
    | "diffMode"
    | "baseCommit"
    | "leftCommit"
    | "headCommit"
    | "targetBranch"
    | "targetCommit"
    | "sinceReviewRound"
  >,
): BaseUriComponents {
  const repoName = path.basename(snapshot.repoRoot).replace(/^\/+/, "") || "branch-review";
  const query = new URLSearchParams({
    repo: snapshot.repoRoot,
    base: snapshot.baseBranch,
    target: snapshot.targetBranch ?? "",
    branch: snapshot.targetBranch ? "" : snapshot.branch,
    mode: snapshot.diffMode,
    baseCommit: snapshot.baseCommit ?? "",
    leftCommit: snapshot.leftCommit ?? "",
    targetCommit: snapshot.targetCommit ?? "",
    headCommit: snapshot.headCommit ?? "",
  });
  if (snapshot.sinceReviewRound) {
    query.set("round", String(snapshot.sinceReviewRound.round));
    query.set("reviewedCommit", snapshot.sinceReviewRound.reviewedCommit);
    query.set("diverged", snapshot.sinceReviewRound.diverged ? "1" : "0");
  }
  return {
    scheme: MULTI_DIFF_URI_SCHEME,
    path: `/${repoName}`,
    query: query.toString(),
  };
}

export function buildBaseUriComponents(params: {
  repoRoot: string;
  ref: string;
  relPath: string;
  empty?: boolean;
  reviewContext?: string;
}): BaseUriComponents {
  const uriPath = `/${params.relPath.replace(/^\/+/, "")}`;
  if (params.empty) {
    return { scheme: BASE_URI_SCHEME, path: uriPath, query: "empty=1" };
  }
  const query = new URLSearchParams({
    repo: params.repoRoot,
    ref: params.ref,
    path: params.relPath,
  });
  if (params.reviewContext) {
    query.set("reviewContext", params.reviewContext);
  }
  return { scheme: BASE_URI_SCHEME, path: uriPath, query: query.toString() };
}

export function parseBaseUriQuery(query: string): BaseUriQuery | null {
  if (!query) {
    return null;
  }
  const params = new URLSearchParams(query);
  if (params.get("empty") === "1") {
    return { repoRoot: "", ref: "", relPath: "", empty: true };
  }
  const repoRoot = params.get("repo");
  const ref = params.get("ref");
  const relPath = params.get("path");
  if (!repoRoot || !ref || !relPath) {
    return null;
  }
  return { repoRoot, ref, relPath, empty: false };
}

type ReviewScope = Pick<BranchReviewSnapshot, "baseBranch" | "branch"> &
  Partial<Pick<BranchReviewSnapshot, "targetBranch" | "diffMode" | "sinceReviewRound">>;

/** Describe the branch pair or working tree in the selected mode. */
export function formatReviewScope(snapshot: ReviewScope): string {
  if (snapshot.sinceReviewRound) {
    const round = snapshot.sinceReviewRound;
    const target = snapshot.targetBranch ?? snapshot.branch;
    const base = `Round ${round.round} (${round.reviewedCommit.slice(0, 7)}) → ${target}${round.diverged ? " [rebased]" : ""}`;
    return snapshot.targetBranch ? base : `${base} (Working Tree)`;
  }
  const sinceSplit = snapshot.diffMode === "mergeBase";
  const mode = sinceSplit ? "since split" : "tips";
  if (!snapshot.targetBranch && snapshot.baseBranch === "HEAD") {
    return `Uncommitted (${mode})`;
  }
  const separator = sinceSplit ? "→" : "↔";
  const scope = `${snapshot.baseBranch} ${separator} ${snapshot.targetBranch ?? snapshot.branch} (${mode})`;
  return snapshot.targetBranch ? scope : `${scope} (Working Tree)`;
}

export function formatReviewDescription(
  snapshot: ReviewScope & Partial<Pick<BranchReviewSnapshot, "repoRoot">>,
  viewedCount: number,
  totalCount: number,
  showRepoName = false,
): string {
  const prefix = showRepoName && snapshot.repoRoot ? `${path.basename(snapshot.repoRoot)} · ` : "";
  return `${prefix}${formatReviewScope(snapshot)} (${viewedCount}/${totalCount} viewed)`;
}

export function formatFileDescription(
  file: Pick<ChangedFile, "relPath" | "added" | "removed">,
  commentCount: number,
): string {
  const parts: string[] = [];
  const dir = path.posix.dirname(file.relPath);
  if (dir && dir !== ".") {
    parts.push(dir);
  }
  if (file.added === null || file.removed === null) {
    parts.push("binary");
  } else {
    parts.push(`+${file.added} -${file.removed}`);
  }
  if (commentCount > 0) {
    parts.push(commentCount === 1 ? "1 comment" : `${commentCount} comments`);
  }
  return parts.join(" · ");
}

export async function execGit(args: readonly string[], cwd: string): Promise<string> {
  const { stdout } = await execFileAsync("git", [...args], {
    cwd,
    maxBuffer: 16 * 1024 * 1024,
    encoding: "utf8",
  });
  return stdout;
}

async function tryGit(args: readonly string[], cwd: string, exec: GitExec): Promise<string | null> {
  try {
    return await exec(args, cwd);
  } catch {
    return null;
  }
}

export async function resolveRepoRoot(cwd: string, exec: GitExec = execGit): Promise<string | null> {
  const out = await tryGit(["rev-parse", "--show-toplevel"], cwd, exec);
  const trimmed = out?.trim();
  return trimmed ? trimmed : null;
}

async function findChildGitDirs(folder: string): Promise<string[]> {
  let entries: fs.Dirent[];
  try {
    entries = await fs.promises.readdir(folder, { withFileTypes: true });
  } catch {
    return [];
  }
  const visible = entries
    .filter((entry) => entry.name.length > 0 && !entry.name.startsWith("."))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  const checked = await Promise.all(
    visible.map(async (entry) => {
      const childPath = path.join(folder, entry.name);
      if (!entry.isDirectory()) {
        if (!entry.isSymbolicLink()) {
          return null;
        }
        try {
          const stat = await fs.promises.stat(childPath);
          if (!stat.isDirectory()) {
            return null;
          }
        } catch {
          return null;
        }
      }
      try {
        const gitStat = await fs.promises.stat(path.join(childPath, ".git"));
        return gitStat.isDirectory() || gitStat.isFile() ? childPath : null;
      } catch {
        return null;
      }
    }),
  );
  return checked.filter((dir): dir is string => dir !== null);
}

export async function discoverRepos(
  workspaceFolders: readonly string[],
  extraRoots: readonly string[] = [],
  exec: GitExec = execGit,
): Promise<string[]> {
  const folderChildLists = await Promise.all(
    workspaceFolders.map((folder) => (folder ? findChildGitDirs(folder) : Promise.resolve([]))),
  );
  const candidates: string[] = [];
  const seenCandidates = new Set<string>();
  const pushCandidate = (dir: string): void => {
    if (!dir || seenCandidates.has(dir)) {
      return;
    }
    seenCandidates.add(dir);
    candidates.push(dir);
  };
  for (const dir of extraRoots) {
    pushCandidate(dir);
  }
  for (let i = 0; i < workspaceFolders.length; i++) {
    const folder = workspaceFolders[i];
    if (!folder) {
      continue;
    }
    pushCandidate(folder);
    for (const child of folderChildLists[i]) {
      pushCandidate(child);
    }
  }
  const resolved = await Promise.all(candidates.map((dir) => resolveRepoRoot(dir, exec)));
  const canonicalized = await Promise.all(
    resolved.map(async (root) => {
      if (!root) {
        return null;
      }
      const normalized = path.resolve(root);
      try {
        return await fs.promises.realpath(normalized);
      } catch {
        return normalized;
      }
    }),
  );
  const roots: string[] = [];
  const seenRoots = new Set<string>();
  for (const root of canonicalized) {
    if (root && !seenRoots.has(root)) {
      seenRoots.add(root);
      roots.push(root);
    }
  }
  return roots;
}

/** Resolve a branch to a pinned commit, preferring branch refs over ambiguous tags. */
async function resolveCommit(repoRoot: string, name: string, exec: GitExec): Promise<string | null> {
  if (name.startsWith("-")) {
    return null;
  }
  const refs = name === "HEAD" || name.startsWith("refs/")
    ? [name]
    : [`refs/heads/${name}`, ...(name.includes("/") ? [`refs/remotes/${name}`] : []), name];
  for (const ref of refs) {
    const commit = await tryGit(["rev-parse", "--verify", "--quiet", `${ref}^{commit}`], repoRoot, exec);
    if (commit?.trim()) {
      return commit.trim();
    }
  }
  return null;
}

/** Resolve the first available default base and retain its pinned commit. */
async function defaultBaseRevision(
  repoRoot: string,
  exec: GitExec,
): Promise<{ baseBranch: string; baseCommit: string } | null> {
  for (const baseBranch of ["main", "master", "origin/main", "origin/master"]) {
    const baseCommit = await resolveCommit(repoRoot, baseBranch, exec);
    if (baseCommit !== null) {
      return { baseBranch, baseCommit };
    }
  }
  return null;
}

export async function resolveDefaultBaseBranch(
  repoRoot: string,
  exec: GitExec = execGit,
): Promise<string> {
  return (await defaultBaseRevision(repoRoot, exec))?.baseBranch ?? "HEAD";
}

export async function listBranchRefs(repoRoot: string, exec: GitExec = execGit): Promise<Map<string, string>> {
  const output = await exec(
    ["for-each-ref", "--format=%(refname)\t%(refname:short)\t%(symref)", "refs/heads", "refs/remotes"],
    repoRoot,
  );
  const branches = new Map<string, string>();
  for (const line of output.split(/\r?\n/)) {
    const [ref, short, symbolicTarget] = line.split("\t");
    if (!short || short === "HEAD" || (ref.startsWith("refs/remotes/") && symbolicTarget)) {
      continue;
    }
    branches.set(ref, short);
  }
  return branches;
}

export async function listBranches(repoRoot: string, exec: GitExec = execGit): Promise<string[]> {
  return [...new Set((await listBranchRefs(repoRoot, exec)).values())];
}

export async function loadBaseFileContent(
  query: string,
  exec: GitExec = execGit,
): Promise<string> {
  const parsed = parseBaseUriQuery(query);
  if (!parsed || parsed.empty) {
    return "";
  }
  return (await tryGit(["show", `${parsed.ref}:${parsed.relPath}`], parsed.repoRoot, exec)) ?? "";
}

async function readWorkingTreeFile(
  repoRoot: string,
  relPath: string,
  withStats: boolean,
): Promise<{ fingerprint: string; stats: NumstatEntry | null }> {
  const absPath = path.join(repoRoot, relPath);
  try {
    const stat = await fs.promises.lstat(absPath);
    if (stat.isSymbolicLink()) {
      const target = await fs.promises.readlink(absPath);
      return {
        fingerprint: fingerprintContent(Buffer.from(`symlink:${target}`, "utf8")),
        stats: withStats ? countTextLines(Buffer.from(target, "utf8")) : null,
      };
    }
    const bytes = await fs.promises.readFile(absPath);
    return {
      fingerprint: fingerprintContent(bytes),
      stats: withStats ? countTextLines(bytes) : null,
    };
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    if (code === "ENOENT") {
      return { fingerprint: "deleted", stats: null };
    }
    return { fingerprint: fingerprintContent(Buffer.alloc(0)), stats: null };
  }
}

export type ReviewRoundAncestry = "ancestor" | "diverged" | "missing";

/** Check whether a previously reviewed commit is an ancestor of, diverged from, or missing relative to `currentCommit`. */
export async function checkReviewRoundAncestry(
  repoRoot: string,
  reviewedCommit: string,
  currentCommit: string,
  exec: GitExec = execGit,
): Promise<ReviewRoundAncestry> {
  const reviewed = reviewedCommit.trim();
  const current = currentCommit.trim();
  if (!reviewed || reviewed.startsWith("-")) {
    return "missing";
  }
  const resolvedReviewed = await tryGit(
    ["rev-parse", "--verify", "--quiet", `${reviewed}^{commit}`],
    repoRoot,
    exec,
  );
  if (!resolvedReviewed?.trim()) {
    return "missing";
  }
  if (!current || current.startsWith("-")) {
    return "diverged";
  }
  if (resolvedReviewed.trim() === current || reviewed === current) {
    return "ancestor";
  }
  const isAncestor = await tryGit(
    ["merge-base", "--is-ancestor", reviewed, current],
    repoRoot,
    exec,
  );
  return isAncestor !== null ? "ancestor" : "diverged";
}

/** Load a comparison from one set of resolved revisions. */
export async function loadBranchReview(
  cwd: string,
  configuredBase?: string | null,
  exec: GitExec = execGit,
  targetBranch?: string | null,
  configuredMode: ReviewDiffMode = "tips",
  sinceReviewRound: { round: number; reviewedCommit: string } | null = null,
): Promise<BranchReviewSnapshot | null> {
  const repoRoot = await resolveRepoRoot(cwd, exec);
  if (!repoRoot) {
    return null;
  }

  const branchOut = await tryGit(["symbolic-ref", "--short", "HEAD"], repoRoot, exec);
  const branch = branchOut?.trim() || "HEAD";
  const normalizedTarget = targetBranch?.trim() || null;
  const rightRef = normalizedTarget ?? "HEAD";
  const diffMode = configuredMode === "mergeBase" ? "mergeBase" : "tips";
  const rightCommit = await resolveCommit(repoRoot, rightRef, exec);
  if (rightCommit === null) {
    if (normalizedTarget !== null) {
      return null;
    }
    const untrackedRaw =
      (await tryGit(["ls-files", "--others", "--exclude-standard", "-z"], repoRoot, exec)) ?? "";
    const untrackedPaths = parseNullSeparatedPaths(untrackedRaw);
    const fingerprints = new Map<string, string>();
    const untrackedStats = new Map<string, NumstatEntry>();
    await Promise.all(
      untrackedPaths.map(async (relPath) => {
        const meta = await readWorkingTreeFile(repoRoot, relPath, true);
        fingerprints.set(relPath, meta.fingerprint);
        if (meta.stats) {
          untrackedStats.set(relPath, meta.stats);
        }
      }),
    );
    const files = mergeChangedFiles([], new Map(), untrackedPaths, fingerprints, untrackedStats);
    return {
      repoRoot,
      branch,
      baseBranch: "HEAD",
      diffMode,
      baseCommit: null,
      leftCommit: null,
      headCommit: null,
      targetBranch: null,
      targetCommit: null,
      files,
    };
  }

  const headCommit = normalizedTarget === null ? rightCommit : null;
  let baseBranch = configuredBase || "HEAD";
  let baseCommit = configuredBase
    ? (configuredBase === rightRef ? rightCommit : await resolveCommit(repoRoot, configuredBase, exec))
    : null;
  if (baseCommit === null) {
    const defaultBase = await defaultBaseRevision(repoRoot, exec);
    baseBranch = defaultBase?.baseBranch ?? "HEAD";
    baseCommit = defaultBase?.baseCommit ?? headCommit ?? await resolveCommit(repoRoot, "HEAD", exec);
  }
  if (baseCommit === null) {
    return null;
  }

  let leftCommit = baseCommit;
  if (diffMode === "mergeBase" && baseCommit !== rightCommit) {
    const ancestor = await tryGit(["merge-base", baseCommit, rightCommit], repoRoot, exec);
    leftCommit = ancestor?.trim() || headCommit || baseCommit;
  }

  let snapshotSinceReviewRound: BranchReviewSnapshot["sinceReviewRound"];
  if (sinceReviewRound) {
    const ancestry = await checkReviewRoundAncestry(
      repoRoot,
      sinceReviewRound.reviewedCommit,
      rightCommit,
      exec,
    );
    if (ancestry !== "missing") {
      const resolvedReviewed =
        (await resolveCommit(repoRoot, sinceReviewRound.reviewedCommit, exec)) ??
        sinceReviewRound.reviewedCommit;
      leftCommit = resolvedReviewed;
      snapshotSinceReviewRound = {
        round: sinceReviewRound.round,
        reviewedCommit: resolvedReviewed,
        diverged: ancestry === "diverged",
      };
    }
  }

  if (normalizedTarget !== null) {
    const [nameStatusRaw, numstatRaw, rawRaw] = await Promise.all([
      exec(["diff", "-M", "--name-status", "-z", leftCommit, rightCommit], repoRoot),
      exec(["diff", "-M", "--numstat", "-z", leftCommit, rightCommit], repoRoot),
      exec(["diff", "-M", "--raw", "--no-abbrev", "-z", leftCommit, rightCommit], repoRoot),
    ]);
    const nameStatus = parseNameStatus(nameStatusRaw);
    const numstat = parseNumstat(numstatRaw);
    const fingerprints = parseRawBlobOids(rawRaw);
    return {
      repoRoot,
      branch,
      baseBranch,
      diffMode,
      baseCommit,
      leftCommit,
      headCommit,
      targetBranch: normalizedTarget,
      targetCommit: rightCommit,
      ...(snapshotSinceReviewRound ? { sinceReviewRound: snapshotSinceReviewRound } : {}),
      files: mergeChangedFiles(nameStatus, numstat, [], fingerprints),
    };
  }

  const [nameStatusRaw, numstatRaw, untrackedRaw] = await Promise.all([
    exec(["diff", "-M", "--name-status", "-z", leftCommit], repoRoot),
    exec(["diff", "-M", "--numstat", "-z", leftCommit], repoRoot),
    exec(["ls-files", "--others", "--exclude-standard", "-z"], repoRoot),
  ]);

  const nameStatus = parseNameStatus(nameStatusRaw);
  const numstat = parseNumstat(numstatRaw);
  const untrackedPaths = parseNullSeparatedPaths(untrackedRaw);

  const trackedPaths = new Set<string>();
  const readTargets: Array<{ relPath: string; isUntracked: boolean }> = [];
  for (const entry of nameStatus) {
    trackedPaths.add(entry.relPath);
    if (entry.status !== "D") {
      readTargets.push({ relPath: entry.relPath, isUntracked: false });
    }
  }
  const seenUntracked = new Set<string>();
  for (const relPath of untrackedPaths) {
    if (!relPath || trackedPaths.has(relPath) || seenUntracked.has(relPath)) {
      continue;
    }
    seenUntracked.add(relPath);
    readTargets.push({ relPath, isUntracked: true });
  }

  const fingerprints = new Map<string, string>();
  const untrackedStats = new Map<string, NumstatEntry>();
  await Promise.all(
    readTargets.map(async ({ relPath, isUntracked }) => {
      const meta = await readWorkingTreeFile(repoRoot, relPath, isUntracked);
      fingerprints.set(relPath, meta.fingerprint);
      if (isUntracked && meta.stats) {
        untrackedStats.set(relPath, meta.stats);
      }
    }),
  );

  const files = mergeChangedFiles(nameStatus, numstat, untrackedPaths, fingerprints, untrackedStats);
  return {
    repoRoot,
    branch,
    baseBranch,
    diffMode,
    baseCommit,
    leftCommit,
    headCommit,
    targetBranch: null,
    targetCommit: null,
    ...(snapshotSinceReviewRound ? { sinceReviewRound: snapshotSinceReviewRound } : {}),
    files,
  };
}
