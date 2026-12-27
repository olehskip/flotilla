import * as fs from "node:fs";
import * as path from "node:path";
import { FlotillaSocketError, type ArtifactEntry, type SessionArtifacts, type StarredArtifactEntry } from "./socket.js";

const MAX_ARTIFACT_BYTES = 512 * 1024;
const MERMAID_SUFFIXES = [".mmd", ".mermaid"];
const ARTIFACT_SUFFIXES = [".md", ...MERMAID_SUFFIXES];
const utf8Decoder = new TextDecoder("utf-8", { fatal: true });

function hasSuffix(name: string, suffixes: readonly string[]): boolean {
  const lower = name.toLowerCase();
  return suffixes.some((suffix) => lower.endsWith(suffix));
}

function isSecretName(name: string): boolean {
  const lower = name.toLowerCase();
  return lower.includes("oauth-token") || lower.includes("credentials");
}

function hasBinaryBytes(buf: Buffer): boolean {
  for (let i = 0; i < buf.length; i++) {
    const b = buf[i];
    if (
      (b >= 0x00 && b <= 0x08) ||
      b === 0x0b ||
      b === 0x0c ||
      (b >= 0x0e && b <= 0x1f) ||
      b === 0x7f
    ) {
      return true;
    }
  }
  return false;
}

function canonicalizePath(targetPath: string): string {
  try {
    return path.resolve(fs.realpathSync(targetPath));
  } catch {
    return path.resolve(targetPath);
  }
}

/** Return true when `err` indicates an older `flotilla serve` without the `artifacts` socket op. */
export function isUnknownArtifactsOpError(err: unknown): boolean {
  return (
    err instanceof FlotillaSocketError &&
    err.kind === "refused" &&
    /unknown request ['"]?artifacts['"]?/i.test(err.message)
  );
}

/** Shallowly discover reviewable Markdown and Mermaid artifacts from `sessionDir` on disk. */
export async function discoverArtifactsFromDisk(sessionDir: string): Promise<SessionArtifacts> {
  const empty: SessionArtifacts = { specs: [], decision_log: null, docs: [], starred: [] };
  if (!sessionDir || !sessionDir.trim()) {
    return empty;
  }
  let root: string;
  try {
    root = await fs.promises.realpath(sessionDir);
    const rootStat = await fs.promises.stat(root);
    if (!rootStat.isDirectory()) {
      return empty;
    }
  } catch {
    return empty;
  }

  const specs: Array<{ mtimeMs: number; entry: ArtifactEntry }> = [];
  const docs: Array<{ mtimeMs: number; entry: ArtifactEntry }> = [];
  let decisionLog: ArtifactEntry | null = null;

  for (const prefix of ["", "specs", "docs", "diagrams"] as const) {
    const folderPath = prefix ? path.join(root, prefix) : root;
    if (prefix) {
      try {
        const dirStat = await fs.promises.lstat(folderPath);
        if (dirStat.isSymbolicLink() || !dirStat.isDirectory()) {
          continue;
        }
      } catch {
        continue;
      }
    }

    let names: string[];
    try {
      names = await fs.promises.readdir(folderPath);
    } catch {
      continue;
    }

    const suffixes = prefix === "diagrams" ? MERMAID_SUFFIXES : ARTIFACT_SUFFIXES;
    for (const name of names) {
      if (!name || name.startsWith(".") || isSecretName(name)) {
        continue;
      }
      if (!hasSuffix(name, suffixes)) {
        continue;
      }
      const absPath = path.join(folderPath, name);
      let st: fs.Stats;
      try {
        st = await fs.promises.lstat(absPath);
      } catch {
        continue;
      }
      if (st.isSymbolicLink() || !st.isFile() || st.size > MAX_ARTIFACT_BYTES) {
        continue;
      }
      let data: Buffer;
      try {
        data = await fs.promises.readFile(absPath);
      } catch {
        continue;
      }
      if (data.length > MAX_ARTIFACT_BYTES || hasBinaryBytes(data)) {
        continue;
      }
      try {
        utf8Decoder.decode(data);
      } catch {
        continue;
      }
      const relPath = prefix ? `${prefix}/${name}` : name;
      const item: ArtifactEntry = {
        path: relPath,
        mtime: new Date(st.mtimeMs).toISOString(),
      };
      if (relPath === "decision_log.md") {
        decisionLog = item;
      } else if (prefix === "specs") {
        specs.push({ mtimeMs: st.mtimeMs, entry: item });
      } else {
        docs.push({ mtimeMs: st.mtimeMs, entry: item });
      }
    }
  }

  const sortEntries = (rows: Array<{ mtimeMs: number; entry: ArtifactEntry }>): ArtifactEntry[] =>
    rows
      .sort((a, b) =>
        b.mtimeMs !== a.mtimeMs
          ? b.mtimeMs - a.mtimeMs
          : a.entry.path < b.entry.path
            ? -1
            : a.entry.path > b.entry.path
              ? 1
              : 0,
      )
      .map((row) => row.entry);

  return {
    specs: sortEntries(specs),
    decision_log: decisionLog,
    docs: sortEntries(docs),
    starred: [],
  };
}

/** Resolve an artifact or starred entry to an absolute filesystem path. */
export function resolveArtifactAbsPath(
  entry: ArtifactEntry | StarredArtifactEntry,
  sessionDir: string,
): string {
  if ("kind" in entry) {
    return entry.kind === "abs" ? path.resolve(entry.value) : path.resolve(sessionDir, entry.value);
  }
  return path.isAbsolute(entry.path) ? path.resolve(entry.path) : path.resolve(sessionDir, entry.path);
}

/** Return true when `filePath` is a Markdown spec under `specs/` or listed in `knownSpecs`. */
export function isSpecFilePath(
  filePath: string,
  sessionDir: string | null,
  knownSpecs?: readonly string[],
): boolean {
  if (!filePath || !filePath.toLowerCase().endsWith(".md")) {
    return false;
  }
  const canonicalFile = canonicalizePath(filePath);
  const canonicalSession = sessionDir ? canonicalizePath(sessionDir) : null;

  if (knownSpecs && knownSpecs.length > 0) {
    for (const spec of knownSpecs) {
      if (!spec || !spec.toLowerCase().endsWith(".md")) {
        continue;
      }
      if (path.isAbsolute(spec)) {
        if (canonicalizePath(spec) === canonicalFile) {
          return true;
        }
      } else if (canonicalSession) {
        if (canonicalizePath(path.resolve(canonicalSession, spec)) === canonicalFile) {
          return true;
        }
      } else {
        const normalizedSpec = spec.replace(/\\/g, "/").replace(/^\/+/, "");
        const normalizedFile = canonicalFile.replace(/\\/g, "/");
        if (normalizedFile === normalizedSpec || normalizedFile.endsWith(`/${normalizedSpec}`)) {
          return true;
        }
      }
    }
  }

  if (canonicalSession) {
    const rel = path.relative(canonicalSession, canonicalFile).split(path.sep).join("/");
    if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
      return false;
    }
    return rel.startsWith("specs/");
  }

  const parentSegments = path.dirname(canonicalFile).split(path.sep);
  return parentSegments.includes("specs");
}
