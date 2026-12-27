import * as fs from "node:fs";
import * as path from "node:path";
import type { BoardSession } from "./socket.js";

export type MatchResult =
  | { kind: "pinned"; name: string; session: BoardSession; candidates: [string] }
  | { kind: "matched"; name: string; session: BoardSession; candidates: [string] }
  | { kind: "ambiguous"; name: null; session: null; candidates: string[] }
  | { kind: "none"; name: null; session: null; candidates: [] };

export type RealpathFn = (p: string) => string;

function canonicalize(targetPath: string, realpath: RealpathFn): string {
  try {
    return path.resolve(realpath(targetPath));
  } catch {
    const resolved = path.resolve(targetPath);
    const suffix: string[] = [];
    let current = resolved;
    while (true) {
      const parent = path.dirname(current);
      if (parent === current) {
        return resolved;
      }
      suffix.push(path.basename(current));
      current = parent;
      try {
        return path.resolve(realpath(current), ...suffix.reverse());
      } catch {
        // Walk up to the nearest existing ancestor.
      }
    }
  }
}

function isPathInside(target: string, dir: string): boolean {
  if (target === dir) {
    return true;
  }
  const prefix = dir.endsWith(path.sep) ? dir : dir + path.sep;
  return target.startsWith(prefix);
}

export function uriToFilePath(uri: { scheme: string; fsPath: string; query?: string }): string {
  if (uri.scheme === "git" && uri.query) {
    try {
      const parsed: unknown = JSON.parse(uri.query);
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        typeof (parsed as Record<string, unknown>).path === "string" &&
        ((parsed as Record<string, unknown>).path as string).length > 0
      ) {
        return (parsed as { path: string }).path;
      }
    } catch {
      // Fall through to fsPath.
    }
  }
  if (uri.scheme === "flotilla-base" && uri.query) {
    const params = new URLSearchParams(uri.query);
    const repo = params.get("repo");
    const relPath = params.get("path");
    if (repo && relPath) {
      return path.join(repo, relPath);
    }
  }
  return uri.fsPath;
}

export function matchSession(
  sessions: Record<string, BoardSession>,
  targetPaths: string[],
  pinnedName?: string | null,
  realpath: RealpathFn = fs.realpathSync,
): MatchResult {
  if (pinnedName && Object.prototype.hasOwnProperty.call(sessions, pinnedName)) {
    return {
      kind: "pinned",
      name: pinnedName,
      session: sessions[pinnedName],
      candidates: [pinnedName],
    };
  }

  const indexed: Array<{ name: string; session: BoardSession; dir: string }> = [];
  for (const [name, session] of Object.entries(sessions)) {
    if (typeof session.dir === "string" && session.dir.length > 0) {
      indexed.push({ name, session, dir: canonicalize(session.dir, realpath) });
    }
  }

  for (const rawTarget of targetPaths) {
    if (!rawTarget) {
      continue;
    }
    const target = canonicalize(rawTarget, realpath);
    const matches = indexed.filter((entry) => isPathInside(target, entry.dir));
    if (matches.length === 0) {
      continue;
    }
    let maxLen = 0;
    for (const entry of matches) {
      if (entry.dir.length > maxLen) {
        maxLen = entry.dir.length;
      }
    }
    const deepest = matches.filter((entry) => entry.dir.length === maxLen);
    if (deepest.length === 1) {
      return {
        kind: "matched",
        name: deepest[0].name,
        session: deepest[0].session,
        candidates: [deepest[0].name],
      };
    }

    const runningSdk = deepest.filter((entry) => entry.session.running && entry.session.kind === "sdk");
    if (runningSdk.length === 1) {
      return {
        kind: "matched",
        name: runningSdk[0].name,
        session: runningSdk[0].session,
        candidates: [runningSdk[0].name],
      };
    }
    if (runningSdk.length > 1) {
      return {
        kind: "ambiguous",
        name: null,
        session: null,
        candidates: runningSdk.map((entry) => entry.name).sort(),
      };
    }

    const hibernatedSdk = deepest.filter(
      (entry) => !entry.session.running && entry.session.hibernated === true && entry.session.kind === "sdk",
    );
    if (hibernatedSdk.length === 1) {
      return {
        kind: "matched",
        name: hibernatedSdk[0].name,
        session: hibernatedSdk[0].session,
        candidates: [hibernatedSdk[0].name],
      };
    }
    if (hibernatedSdk.length > 1) {
      return {
        kind: "ambiguous",
        name: null,
        session: null,
        candidates: hibernatedSdk.map((entry) => entry.name).sort(),
      };
    }

    return {
      kind: "ambiguous",
      name: null,
      session: null,
      candidates: deepest.map((entry) => entry.name).sort(),
    };
  }

  return { kind: "none", name: null, session: null, candidates: [] };
}

export function formatPathForSession(
  filePath: string,
  sessionDir: string | null | undefined,
  realpath: RealpathFn = fs.realpathSync,
): string {
  if (!sessionDir) {
    return filePath;
  }
  const target = canonicalize(filePath, realpath);
  const base = canonicalize(sessionDir, realpath);
  if (!isPathInside(target, base)) {
    return filePath;
  }
  return path.relative(base, target) || ".";
}

export function sessionUrl(
  boardUrl: string,
  name: string | null,
  session?: Pick<BoardSession, "parent"> | null,
): string {
  const base = boardUrl.replace(/\/+$/, "");
  if (!name) {
    return `${base}/sessions`;
  }
  if (session?.parent) {
    return `${base}/sessions/${encodeURIComponent(session.parent)}/agents/${encodeURIComponent(name)}`;
  }
  return `${base}/sessions/${encodeURIComponent(name)}`;
}
