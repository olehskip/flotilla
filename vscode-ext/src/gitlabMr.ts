import * as fs from "node:fs";
import * as http from "node:http";
import * as https from "node:https";
import * as os from "node:os";
import * as path from "node:path";
import type { RealpathFn } from "./matching.js";
import type { BoardSession } from "./socket.js";

export type ParsedMrInput =
  | { kind: "iid"; iid: number }
  | { kind: "url"; origin: string; host: string; projectPath: string; iid: number; cleanUrl: string };

export interface ParsedGitRemote {
  host: string;
  projectPath: string;
}

export interface GitLabCredentials {
  url: string;
  token: string;
}

export interface GitLabMrMetadata {
  iid: number;
  projectPath: string;
  title: string;
  state: string;
  webUrl: string;
  sourceBranch: string;
  targetBranch: string;
  headSha: string;
  baseSha: string | null;
  pipelineStatus: string | null;
  pipelineUrl: string | null;
}

export interface ActiveGitLabMr extends GitLabMrMetadata {
  repoRoot: string;
  remoteName: string;
  matchedSession: string | null;
}

export type HttpJsonFetcher = (
  url: string,
  headers: Record<string, string>,
  timeoutMs?: number,
) => Promise<{ status: number; body: string }>;

function normalizeProjectPath(rawPath: string): string | null {
  let cleaned = rawPath.replace(/^\/+/, "").replace(/\/+$/, "");
  if (cleaned.toLowerCase().endsWith(".git")) {
    cleaned = cleaned.slice(0, -4).replace(/\/+$/, "");
  }
  if (!cleaned) {
    return null;
  }
  const segments = cleaned.split("/");
  if (segments.length < 2) {
    return null;
  }
  for (const segment of segments) {
    if (!segment || segment === "." || segment === ".." || /[@?#\s\\]/.test(segment)) {
      return null;
    }
  }
  return segments.join("/");
}

/** Parse a GitLab MR reference (`!24`) or MR URL into normalized components. */
export function parseGitLabMrInput(raw: string): ParsedMrInput | null {
  if (typeof raw !== "string") {
    return null;
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  const iidMatch = /^!([1-9]\d*)$/.exec(trimmed);
  if (iidMatch) {
    const iid = Number(iidMatch[1]);
    return Number.isSafeInteger(iid) && iid >= 1 ? { kind: "iid", iid } : null;
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return null;
  }
  const host = parsed.hostname.toLowerCase();
  if (!host) {
    return null;
  }
  const pathMatch = /^\/(.+?)\/-\/merge_requests\/([1-9]\d*)(?:\/.*)?$/.exec(parsed.pathname);
  if (!pathMatch) {
    return null;
  }
  const projectPath = normalizeProjectPath(pathMatch[1]);
  if (!projectPath) {
    return null;
  }
  const iid = Number(pathMatch[2]);
  if (!Number.isSafeInteger(iid) || iid < 1) {
    return null;
  }
  const origin = parsed.origin;
  const cleanUrl = `${origin}/${projectPath}/-/merge_requests/${iid}`;
  return { kind: "url", origin, host, projectPath, iid, cleanUrl };
}

/** Parse an SSH or HTTP(S) Git remote URL into `{ host, projectPath }`. */
export function parseGitRemote(remoteUrl: string): ParsedGitRemote | null {
  if (typeof remoteUrl !== "string") {
    return null;
  }
  const trimmed = remoteUrl.trim();
  if (!trimmed || /\s/.test(trimmed)) {
    return null;
  }
  if (/^(?:https?|ssh|git):\/\//i.test(trimmed)) {
    let parsed: URL;
    try {
      parsed = new URL(trimmed);
    } catch {
      return null;
    }
    const host = parsed.hostname.toLowerCase();
    if (!host) {
      return null;
    }
    const projectPath = normalizeProjectPath(parsed.pathname);
    return projectPath ? { host, projectPath } : null;
  }
  if (trimmed.includes("://") || trimmed.startsWith("/") || trimmed.startsWith(".")) {
    return null;
  }
  const scpMatch = /^(?:([^@/\s]+)@)?([A-Za-z0-9.-]+):([^\\\s]+)$/.exec(trimmed);
  if (!scpMatch) {
    return null;
  }
  const [, user, rawHost, rawPath] = scpMatch;
  if (!user && rawHost.length <= 1) {
    return null;
  }
  const host = rawHost.toLowerCase();
  const projectPath = normalizeProjectPath(rawPath);
  return projectPath ? { host, projectPath } : null;
}

function parseDotEnvValue(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed.startsWith('"') || trimmed.startsWith("'")) {
    const quote = trimmed[0];
    const closeIdx = trimmed.indexOf(quote, 1);
    if (closeIdx !== -1) {
      const rest = trimmed.slice(closeIdx + 1).trim();
      if (!rest || rest.startsWith("#")) {
        return trimmed.slice(1, closeIdx);
      }
    }
  }
  return trimmed.replace(/\s+#.*$/, "").trim();
}

function expandHome(rawPath: string, homedir: string): string {
  if (rawPath === "~") {
    return homedir;
  }
  if (rawPath.startsWith("~/")) {
    return path.join(homedir, rawPath.slice(2));
  }
  return rawPath;
}

/** Read GitLab URL and token from env or the file in `FLOTILLA_GITLAB_ENV`. */
export function readGitLabCredentials(
  env: NodeJS.ProcessEnv = process.env,
  homedir: string = os.homedir(),
): GitLabCredentials | null {
  const envUrl = env.GITLAB_URL?.trim() ?? "";
  const envToken = env.GITLAB_TOKEN?.trim() ?? "";
  if (envUrl && envToken) {
    return { url: envUrl, token: envToken };
  }
  const rawEnvPath = env.FLOTILLA_GITLAB_ENV?.trim() ?? "";
  if (!rawEnvPath) {
    return null;
  }
  const envPath = expandHome(rawEnvPath, homedir);
  let content: string;
  try {
    content = fs.readFileSync(envPath, "utf8");
  } catch {
    return null;
  }
  let fileUrl = "";
  let fileToken = "";
  for (const rawLine of content.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed || trimmed.startsWith("#")) {
      continue;
    }
    const withoutExport = trimmed.replace(/^export\s+/, "");
    const eqIdx = withoutExport.indexOf("=");
    if (eqIdx === -1) {
      continue;
    }
    const key = withoutExport.slice(0, eqIdx).trim();
    const val = parseDotEnvValue(withoutExport.slice(eqIdx + 1));
    if (key === "GITLAB_URL") {
      fileUrl = val;
    } else if (key === "GITLAB_TOKEN") {
      fileToken = val;
    }
  }
  const url = (envUrl || fileUrl).trim();
  const token = (envToken || fileToken).trim();
  if (!url || !token) {
    return null;
  }
  return { url, token };
}

function sanitizeToken(message: string, token: string): string {
  if (!token) {
    return message;
  }
  return message.split(token).join("[REDACTED]");
}

function defaultHttpJsonFetcher(
  url: string,
  headers: Record<string, string>,
  timeoutMs = 10_000,
): Promise<{ status: number; body: string }> {
  return new Promise((resolve, reject) => {
    let parsed: URL;
    try {
      parsed = new URL(url);
    } catch (err) {
      reject(err);
      return;
    }
    const mod = parsed.protocol === "https:" ? https : http;
    const req = mod.request(
      parsed,
      {
        method: "GET",
        headers,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (chunk: Buffer) => {
          chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
        });
        res.on("end", () => {
          resolve({
            status: res.statusCode ?? 0,
            body: Buffer.concat(chunks).toString("utf8"),
          });
        });
        res.on("error", reject);
      },
    );
    req.on("timeout", () => {
      req.destroy(new Error(`GitLab request timed out after ${timeoutMs}ms`));
    });
    req.on("error", reject);
    req.end();
  });
}

/** Fetch read-only merge request metadata from the GitLab REST API without following redirects. */
export async function fetchGitLabMr(
  params: {
    credentials: GitLabCredentials;
    projectPath: string;
    iid: number;
    expectedOrigin?: string;
  },
  fetcher: HttpJsonFetcher = defaultHttpJsonFetcher,
): Promise<GitLabMrMetadata> {
  const token = params.credentials?.token?.trim() ?? "";
  if (!token) {
    throw new Error("GitLab token is required.");
  }
  if (!Number.isSafeInteger(params.iid) || params.iid < 1) {
    throw new Error("Invalid GitLab MR iid.");
  }
  let baseUrl: URL;
  try {
    baseUrl = new URL(params.credentials.url.trim());
  } catch {
    throw new Error("Invalid GITLAB_URL.");
  }
  if (baseUrl.protocol !== "http:" && baseUrl.protocol !== "https:") {
    throw new Error("GITLAB_URL must use http or https.");
  }
  const configuredOrigin = baseUrl.origin;
  if (params.expectedOrigin !== undefined) {
    let expected: URL;
    try {
      expected = new URL(params.expectedOrigin);
    } catch {
      throw new Error(`Invalid MR origin: ${params.expectedOrigin}`);
    }
    if (expected.origin !== configuredOrigin) {
      throw new Error(
        `GitLab origin mismatch: ${expected.origin} does not match configured ${configuredOrigin}`,
      );
    }
  }
  const basePath = baseUrl.pathname.replace(/\/+$/, "");
  const encodedProject = encodeURIComponent(params.projectPath);
  const requestUrl = `${configuredOrigin}${basePath}/api/v4/projects/${encodedProject}/merge_requests/${params.iid}`;

  let response: { status: number; body: string };
  try {
    response = await fetcher(
      requestUrl,
      {
        "PRIVATE-TOKEN": token,
        Accept: "application/json",
      },
      10_000,
    );
  } catch (err) {
    const rawMsg = err instanceof Error ? err.message : String(err);
    throw new Error(sanitizeToken(`GitLab request failed: ${rawMsg}`, token));
  }

  if (response.status >= 300 && response.status < 400) {
    throw new Error(`GitLab API returned redirect HTTP ${response.status}; redirects are disabled.`);
  }
  if (response.status < 200 || response.status >= 300) {
    let detail = "";
    try {
      const parsedErr = JSON.parse(response.body) as Record<string, unknown>;
      if (typeof parsedErr?.message === "string") {
        detail = parsedErr.message;
      } else if (typeof parsedErr?.error === "string") {
        detail = parsedErr.error;
      }
    } catch {
      // Ignore non-JSON error bodies.
    }
    const suffix = detail ? `: ${detail}` : "";
    throw new Error(sanitizeToken(`GitLab API HTTP ${response.status}${suffix}`, token));
  }

  let data: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(response.body);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new Error("expected JSON object");
    }
    data = parsed as Record<string, unknown>;
  } catch (err) {
    const rawMsg = err instanceof Error ? err.message : String(err);
    throw new Error(sanitizeToken(`Invalid GitLab MR JSON response: ${rawMsg}`, token));
  }

  const iid = typeof data.iid === "number" && Number.isSafeInteger(data.iid) ? data.iid : params.iid;
  const title = typeof data.title === "string" ? data.title : "";
  const state = typeof data.state === "string" ? data.state : "unknown";
  const webUrl =
    typeof data.web_url === "string" && data.web_url.length > 0
      ? data.web_url
      : `${configuredOrigin}${basePath}/${params.projectPath}/-/merge_requests/${iid}`;
  const sourceBranch = typeof data.source_branch === "string" ? data.source_branch : "";
  const targetBranch = typeof data.target_branch === "string" ? data.target_branch : "";
  const diffRefs =
    typeof data.diff_refs === "object" && data.diff_refs !== null
      ? (data.diff_refs as Record<string, unknown>)
      : null;
  const headSha =
    typeof diffRefs?.head_sha === "string" && diffRefs.head_sha.length > 0
      ? diffRefs.head_sha
      : typeof data.sha === "string" && data.sha.length > 0
        ? data.sha
        : "";
  const baseSha =
    typeof diffRefs?.base_sha === "string" && diffRefs.base_sha.length > 0 ? diffRefs.base_sha : null;

  if (!headSha || !sourceBranch || !targetBranch) {
    throw new Error("GitLab MR response missing required commit or branch fields.");
  }

  const pipelineObj =
    (typeof data.head_pipeline === "object" && data.head_pipeline !== null
      ? (data.head_pipeline as Record<string, unknown>)
      : null) ??
    (typeof data.pipeline === "object" && data.pipeline !== null
      ? (data.pipeline as Record<string, unknown>)
      : null);
  const pipelineStatus =
    typeof pipelineObj?.status === "string" && pipelineObj.status.length > 0 ? pipelineObj.status : null;
  const pipelineUrl =
    typeof pipelineObj?.web_url === "string" && pipelineObj.web_url.length > 0 ? pipelineObj.web_url : null;

  return {
    iid,
    projectPath: params.projectPath,
    title,
    state,
    webUrl,
    sourceBranch,
    targetBranch,
    headSha,
    baseSha,
    pipelineStatus,
    pipelineUrl,
  };
}

function canonicalizePath(targetPath: string, realpath: RealpathFn): string {
  try {
    return path.resolve(realpath(targetPath));
  } catch {
    return path.resolve(targetPath);
  }
}

function isPathInsideDir(target: string, dir: string): boolean {
  if (target === dir) {
    return true;
  }
  const prefix = dir.endsWith(path.sep) ? dir : dir + path.sep;
  return target.startsWith(prefix);
}

function readCheckedOutBranchSync(dir: string): string | null {
  try {
    const dotGit = path.join(dir, ".git");
    const stat = fs.statSync(dotGit);
    let gitDir = dotGit;
    if (stat.isFile()) {
      const text = fs.readFileSync(dotGit, "utf8").trim();
      const match = /^gitdir:\s*(.+)$/.exec(text);
      if (!match) {
        return null;
      }
      gitDir = path.resolve(dir, match[1].trim());
    }
    const head = fs.readFileSync(path.join(gitDir, "HEAD"), "utf8").trim();
    const refMatch = /^ref:\s*refs\/heads\/(.+)$/.exec(head);
    return refMatch ? refMatch[1] : null;
  } catch {
    return null;
  }
}

/** Match a unique Flotilla session for an MR's repository, preferring one on `sourceBranch`. */
export function matchSessionForMr(
  sessions: Record<string, BoardSession>,
  repoRoot: string,
  sourceBranch: string,
  realpath: RealpathFn = fs.realpathSync,
): { name: string; session: BoardSession } | null {
  const canonicalRepo = canonicalizePath(repoRoot, realpath);
  const inRepo: Array<{ name: string; session: BoardSession; branch: string | null }> = [];
  for (const [name, session] of Object.entries(sessions)) {
    if (!session || typeof session.dir !== "string" || !session.dir) {
      continue;
    }
    const sessionDir = canonicalizePath(session.dir, realpath);
    const worktreeRepo = session.worktree?.repo ? canonicalizePath(session.worktree.repo, realpath) : null;
    if (!isPathInsideDir(sessionDir, canonicalRepo) && worktreeRepo !== canonicalRepo) {
      continue;
    }
    const branch = session.worktree?.branch ?? readCheckedOutBranchSync(sessionDir);
    inRepo.push({ name, session, branch });
  }
  if (inRepo.length === 0) {
    return null;
  }
  if (sourceBranch) {
    const onSourceBranch = inRepo.filter((entry) => entry.branch === sourceBranch);
    if (onSourceBranch.length === 1) {
      return { name: onSourceBranch[0].name, session: onSourceBranch[0].session };
    }
    if (onSourceBranch.length > 1) {
      return null;
    }
  }
  if (inRepo.length === 1) {
    return { name: inRepo[0].name, session: inRepo[0].session };
  }
  return null;
}

/** Format the MR and pipeline status badge shown in the Branch Review view description. */
export function formatMrBadge(
  mr: Pick<GitLabMrMetadata, "iid" | "pipelineStatus" | "state">,
): string {
  const stateSuffix = mr.state && mr.state !== "opened" ? ` (${mr.state})` : "";
  const base = `MR !${mr.iid}${stateSuffix}`;
  return mr.pipelineStatus ? `${base} · CI: ${mr.pipelineStatus}` : base;
}
