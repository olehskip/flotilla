import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";

export type SocketErrorKind = "down" | "timeout" | "protocol" | "refused" | "failed";

export class FlotillaSocketError extends Error {
  readonly kind: SocketErrorKind;
  readonly code?: number;

  constructor(kind: SocketErrorKind, message: string, code?: number) {
    super(message);
    this.name = "FlotillaSocketError";
    this.kind = kind;
    this.code = code;
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export interface BoardActivity {
  phase?: string;
  tool?: string | null;
  input?: string | null;
  detail?: string | null;
  names?: string[];
}

export interface BoardSession {
  dir: string | null;
  running: boolean;
  status: string;
  driver: string | null;
  kind: string;
  model?: string | null;
  summary?: string;
  parent?: string | null;
  reloading?: boolean;
  hibernated?: boolean;
  waking?: boolean;
  error?: { text: string; ts: string } | null;
  attention?: string[];
  activity?: BoardActivity | null;
  usage?: { cost_usd?: number | null };
  context?: { used?: number; window?: number | null; pct?: number | null } | null;
  flags?: string[];
  worktree?: { path?: string; repo?: string; branch?: string; base?: string } | null;
  chat_unread_count?: number;
}

export interface BoardSnapshot {
  sessions: Record<string, BoardSession>;
}

export interface OpenQuestion {
  id: string;
  session: string | null;
  ts: string;
  multi: boolean;
  question: string;
  options: string[];
}

export interface ArtifactEntry {
  path: string;
  mtime: string;
}

export interface StarredArtifactEntry {
  kind: "path" | "abs";
  value: string;
  mtime: string | null;
  missing: boolean;
}

export interface SessionArtifacts {
  specs: ArtifactEntry[];
  decision_log: ArtifactEntry | null;
  docs: ArtifactEntry[];
  starred: StarredArtifactEntry[];
}

function expandTilde(raw: string, homeDir: string): string {
  if (raw === "~") {
    return homeDir;
  }
  if (raw.startsWith("~/")) {
    return path.join(homeDir, raw.slice(2));
  }
  return raw;
}

export function resolveFlotillaHome(
  setting?: string,
  env: NodeJS.ProcessEnv = process.env,
  homedir: string = os.homedir(),
): string {
  const trimmedSetting = setting?.trim();
  if (trimmedSetting) {
    return expandTilde(trimmedSetting, homedir);
  }
  const envHome = env.FLOTILLA_HOME?.trim();
  if (envHome) {
    return expandTilde(envHome, homedir);
  }
  return path.join(homedir, "flotilla");
}

const QUESTION_HEADER_RE = /^(\S+)  (\S+)  (\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC)(?:  (\(multi\)))?$/;

export function parseQuestions(text: string): OpenQuestion[] {
  if (!text || text.trim() === "" || text.trim() === "no open questions") {
    return [];
  }
  const lines = text.split("\n");
  const starts: Array<{ index: number; match: RegExpExecArray }> = [];
  for (let i = 0; i < lines.length; i++) {
    if (i === 0 || lines[i - 1] === "") {
      const match = QUESTION_HEADER_RE.exec(lines[i]);
      if (match) {
        starts.push({ index: i, match });
      }
    }
  }
  const results: OpenQuestion[] = [];
  for (let s = 0; s < starts.length; s++) {
    const start = starts[s].index;
    const end = s + 1 < starts.length ? starts[s + 1].index - 1 : lines.length;
    const headerMatch = starts[s].match;
    const id = headerMatch[1];
    const session = headerMatch[2] === "(forgotten)" ? null : headerMatch[2];
    const ts = headerMatch[3];
    const multi = Boolean(headerMatch[4]);
    const bodyLines = lines.slice(start + 1, end);

    let optionStart = bodyLines.length;
    const reversedOptions: string[] = [];
    let expected: number | null = null;
    for (let idx = bodyLines.length - 1; idx >= 1; idx--) {
      const match = /^  ([1-9]\d*)\. (.*)$/.exec(bodyLines[idx]);
      if (!match) {
        break;
      }
      const num = Number(match[1]);
      if (expected === null) {
        expected = num;
      } else if (num !== expected - 1) {
        expected = null;
        break;
      } else {
        expected = num;
      }
      reversedOptions.push(match[2]);
      if (expected === 1) {
        optionStart = idx;
        break;
      }
    }

    const hasValidOptions = expected === 1 && optionStart < bodyLines.length;
    const options = hasValidOptions ? reversedOptions.reverse() : [];
    const question = (hasValidOptions ? bodyLines.slice(0, optionStart) : bodyLines).join("\n");
    results.push({ id, session, ts, multi, question, options });
  }
  return results;
}

export class FlotillaClient {
  private readonly socketPath: string;
  private readonly timeoutMs: number;

  constructor(socketPath: string, timeoutMs = 5000) {
    this.socketPath = socketPath;
    this.timeoutMs = timeoutMs;
  }

  request(payload: Record<string, unknown>): Promise<{ code: number; message: string }> {
    return new Promise((resolve, reject) => {
      let settled = false;
      const chunks: Buffer[] = [];
      const socket = net.createConnection({ path: this.socketPath });

      const finish = (err: FlotillaSocketError | null, result?: { code: number; message: string }) => {
        if (settled) {
          return;
        }
        settled = true;
        clearTimeout(timer);
        socket.destroy();
        if (err) {
          reject(err);
        } else {
          resolve(result!);
        }
      };

      const timer = setTimeout(() => {
        finish(new FlotillaSocketError("timeout", `request timed out after ${this.timeoutMs}ms`));
      }, this.timeoutMs);

      socket.on("connect", () => {
        socket.write(`${JSON.stringify(payload)}\n`, "utf8");
      });

      socket.on("data", (chunk: Buffer) => {
        if (settled) {
          return;
        }
        const nlIndex = chunk.indexOf(0x0a);
        if (nlIndex === -1) {
          chunks.push(chunk);
          return;
        }
        chunks.push(chunk.subarray(0, nlIndex));
        const raw = Buffer.concat(chunks).toString("utf8");
        let parsed: unknown;
        try {
          parsed = JSON.parse(raw);
        } catch (err) {
          finish(new FlotillaSocketError("protocol", `invalid JSON response: ${(err as Error).message}`));
          return;
        }
        if (
          typeof parsed !== "object" ||
          parsed === null ||
          typeof (parsed as Record<string, unknown>).code !== "number" ||
          !Number.isFinite((parsed as Record<string, unknown>).code) ||
          typeof (parsed as Record<string, unknown>).message !== "string"
        ) {
          finish(new FlotillaSocketError("protocol", "invalid response shape"));
          return;
        }
        const { code, message } = parsed as { code: number; message: string };
        if (code === 0) {
          finish(null, { code, message });
        } else if (code === 2) {
          finish(new FlotillaSocketError("refused", message, code));
        } else {
          finish(new FlotillaSocketError("failed", message, code));
        }
      });

      socket.on("error", (err: NodeJS.ErrnoException) => {
        const kind: SocketErrorKind = err.code === "ENOENT" || err.code === "ECONNREFUSED" ? "down" : "failed";
        finish(new FlotillaSocketError(kind, err.message));
      });

      socket.on("end", () => {
        finish(new FlotillaSocketError("protocol", "unexpected EOF before newline"));
      });

      socket.on("close", () => {
        finish(new FlotillaSocketError("protocol", "socket closed before newline"));
      });
    });
  }

  async board(): Promise<BoardSnapshot> {
    const { message } = await this.request({ op: "board" });
    let parsed: unknown;
    try {
      parsed = JSON.parse(message);
    } catch (err) {
      throw new FlotillaSocketError("protocol", `invalid board JSON: ${(err as Error).message}`);
    }
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      typeof (parsed as Record<string, unknown>).sessions !== "object" ||
      (parsed as Record<string, unknown>).sessions === null ||
      Array.isArray((parsed as Record<string, unknown>).sessions)
    ) {
      throw new FlotillaSocketError("protocol", "board response missing sessions object");
    }
    return { sessions: (parsed as BoardSnapshot).sessions };
  }

  async send(name: string, text: string): Promise<string> {
    return (await this.request({ op: "send", name, text })).message;
  }

  async questions(): Promise<OpenQuestion[]> {
    return parseQuestions((await this.request({ op: "questions" })).message);
  }

  async answer(id: string, value: string | string[]): Promise<string> {
    return (await this.request({ op: "answer", id, answer: value })).message;
  }

  async chat(name: string, last?: number): Promise<string> {
    const payload: Record<string, unknown> = { op: "chat", name };
    if (last !== undefined) {
      payload.last = last;
    }
    return (await this.request(payload)).message;
  }

  async artifacts(name: string): Promise<SessionArtifacts> {
    const { message } = await this.request({ op: "artifacts", name });
    let parsed: unknown;
    try {
      parsed = JSON.parse(message);
    } catch (err) {
      throw new FlotillaSocketError("protocol", `invalid artifacts JSON: ${(err as Error).message}`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new FlotillaSocketError("protocol", "artifacts response must be a JSON object");
    }
    const data = parsed as Record<string, unknown>;
    const isArtifactEntry = (item: unknown): item is ArtifactEntry =>
      typeof item === "object" &&
      item !== null &&
      !Array.isArray(item) &&
      typeof (item as Record<string, unknown>).path === "string" &&
      typeof (item as Record<string, unknown>).mtime === "string";
    const isStarredEntry = (item: unknown): item is StarredArtifactEntry => {
      if (typeof item !== "object" || item === null || Array.isArray(item)) {
        return false;
      }
      const row = item as Record<string, unknown>;
      return (
        (row.kind === "path" || row.kind === "abs") &&
        typeof row.value === "string" &&
        (row.mtime === null || typeof row.mtime === "string") &&
        typeof row.missing === "boolean"
      );
    };
    if (
      !Array.isArray(data.specs) ||
      !data.specs.every(isArtifactEntry) ||
      !Array.isArray(data.docs) ||
      !data.docs.every(isArtifactEntry) ||
      !Array.isArray(data.starred) ||
      !data.starred.every(isStarredEntry) ||
      (data.decision_log !== null && !isArtifactEntry(data.decision_log))
    ) {
      throw new FlotillaSocketError("protocol", "artifacts response missing or invalid fields");
    }
    return {
      specs: data.specs,
      decision_log: data.decision_log,
      docs: data.docs,
      starred: data.starred,
    };
  }
}
