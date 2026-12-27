import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, it } from "node:test";

import {
  formatPathForSession,
  matchSession,
  sessionUrl,
  uriToFilePath,
} from "../matching.js";
import type { BoardSession } from "../socket.js";

function makeSession(overrides: Partial<BoardSession> = {}): BoardSession {
  return {
    dir: "/w/app",
    running: true,
    status: "idle",
    driver: "claude",
    kind: "sdk",
    ...overrides,
  };
}

describe("D2: matchSession", () => {
  const baseSessions: Record<string, BoardSession> = {
    root: makeSession({ dir: "/w/app", running: true, kind: "sdk" }),
    nested: makeSession({ dir: "/w/app/pkg", running: true, kind: "sdk" }),
    sibling: makeSession({ dir: "/w/app-wt", running: true, kind: "sdk" }),
  };

  it("D2: picks deepest matching dir on the highest-priority target path", () => {
    const result = matchSession(baseSessions, ["/w/app/pkg/src/a.ts", "/w/app"]);
    assert.deepEqual(result, {
      kind: "matched",
      name: "nested",
      session: baseSessions.nested,
      candidates: ["nested"],
    });
  });

  it("D2: enforces path.sep boundary so /w/app-wt does not match /w/app", () => {
    const withSibling = matchSession(baseSessions, ["/w/app-wt/file.py"]);
    assert.deepEqual(withSibling, {
      kind: "matched",
      name: "sibling",
      session: baseSessions.sibling,
      candidates: ["sibling"],
    });

    const onlyRoot = matchSession({ root: baseSessions.root }, ["/w/app-wt/file.py"]);
    assert.deepEqual(onlyRoot, {
      kind: "none",
      name: null,
      session: null,
      candidates: [],
    });
  });

  it("D2: returns none for unrelated target paths and skips sessions with null dir", () => {
    const sessions: Record<string, BoardSession> = {
      ...baseSessions,
      nodir: makeSession({ dir: null }),
    };
    assert.deepEqual(matchSession(sessions, ["/unrelated/x.py"]), {
      kind: "none",
      name: null,
      session: null,
      candidates: [],
    });

    // Falls back to lower-priority target path when higher-priority path has no match.
    assert.deepEqual(matchSession(sessions, ["/unrelated/x.py", "/w/app"]), {
      kind: "matched",
      name: "root",
      session: baseSessions.root,
      candidates: ["root"],
    });
  });

  it("D2: resolves symlinks via realpath (both custom realpath and real filesystem symlink)", () => {
    const sessions = { app: makeSession({ dir: "/real/app" }) };
    const fakeRealpath = (p: string) =>
      p === "/link/app" || p.startsWith("/link/app/")
        ? "/real/app" + p.slice("/link/app".length)
        : p;

    assert.deepEqual(matchSession(sessions, ["/link/app/a.py"], null, fakeRealpath), {
      kind: "matched",
      name: "app",
      session: sessions.app,
      candidates: ["app"],
    });

    // Real filesystem symlink test with default realpath.
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-match-sym-"));
    try {
      const realApp = path.join(tmp, "real", "app");
      fs.mkdirSync(realApp, { recursive: true });
      const filePath = path.join(realApp, "a.py");
      fs.writeFileSync(filePath, "print(1)\n");
      const linkApp = path.join(tmp, "link-app");
      fs.symlinkSync(realApp, linkApp);

      const realSessions = { app: makeSession({ dir: realApp }) };
      const res = matchSession(realSessions, [path.join(linkApp, "a.py")]);
      assert.equal(res.kind, "matched");
      assert.equal(res.name, "app");
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("D2: breaks ties at identical deepest dir by running SDK > hibernated SDK > ambiguous (sorted)", () => {
    const runningWins: Record<string, BoardSession> = {
      screenRun: makeSession({ dir: "/w/app", running: true, kind: "screen" }),
      hibernated: makeSession({ dir: "/w/app", running: false, hibernated: true, kind: "sdk" }),
      stopped: makeSession({ dir: "/w/app", running: false, hibernated: false, kind: "sdk" }),
      activeSdk: makeSession({ dir: "/w/app", running: true, kind: "sdk" }),
    };
    assert.deepEqual(matchSession(runningWins, ["/w/app/x.ts"]), {
      kind: "matched",
      name: "activeSdk",
      session: runningWins.activeSdk,
      candidates: ["activeSdk"],
    });

    const hibernatedWins: Record<string, BoardSession> = {
      screenRun: makeSession({ dir: "/w/app", running: true, kind: "screen" }),
      stopped: makeSession({ dir: "/w/app", running: false, hibernated: false, kind: "sdk" }),
      sleepingSdk: makeSession({ dir: "/w/app", running: false, hibernated: true, kind: "sdk" }),
    };
    assert.deepEqual(matchSession(hibernatedWins, ["/w/app/x.ts"]), {
      kind: "matched",
      name: "sleepingSdk",
      session: hibernatedWins.sleepingSdk,
      candidates: ["sleepingSdk"],
    });

    const twoRunning: Record<string, BoardSession> = {
      beta: makeSession({ dir: "/w/app", running: true, kind: "sdk" }),
      alpha: makeSession({ dir: "/w/app", running: true, kind: "sdk" }),
      stopped: makeSession({ dir: "/w/app", running: false, kind: "sdk" }),
    };
    assert.deepEqual(matchSession(twoRunning, ["/w/app/x.ts"]), {
      kind: "ambiguous",
      name: null,
      session: null,
      candidates: ["alpha", "beta"],
    });

    const twoStopped: Record<string, BoardSession> = {
      zeta: makeSession({ dir: "/w/app", running: false, kind: "sdk" }),
      alpha: makeSession({ dir: "/w/app", running: false, kind: "screen" }),
    };
    assert.deepEqual(matchSession(twoStopped, ["/w/app/x.ts"]), {
      kind: "ambiguous",
      name: null,
      session: null,
      candidates: ["alpha", "zeta"],
    });
  });

  it("D2: respects pinnedName when present and falls through to auto-matching when absent", () => {
    assert.deepEqual(matchSession(baseSessions, ["/unrelated/x.py"], "root"), {
      kind: "pinned",
      name: "root",
      session: baseSessions.root,
      candidates: ["root"],
    });

    assert.deepEqual(matchSession(baseSessions, ["/w/app/pkg/a.ts"], "deleted-session"), {
      kind: "matched",
      name: "nested",
      session: baseSessions.nested,
      candidates: ["nested"],
    });
  });
});

describe("D2: uriToFilePath, formatPathForSession, and sessionUrl", () => {
  it("D2: uriToFilePath extracts query.path for git URIs and falls back to fsPath", () => {
    assert.equal(
      uriToFilePath({
        scheme: "git",
        fsPath: "/wrong/path.ts",
        query: JSON.stringify({ path: "/w/app/src/a.ts", ref: "HEAD" }),
      }),
      "/w/app/src/a.ts",
    );
    assert.equal(
      uriToFilePath({ scheme: "git", fsPath: "/fallback/a.ts", query: "{invalid" }),
      "/fallback/a.ts",
    );
    assert.equal(
      uriToFilePath({
        scheme: "git",
        fsPath: "/fallback/a.ts",
        query: JSON.stringify({ path: "" }),
      }),
      "/fallback/a.ts",
    );
    assert.equal(
      uriToFilePath({ scheme: "file", fsPath: "/w/app/src/a.ts", query: '{"path":"/ignored"}' }),
      "/w/app/src/a.ts",
    );
  });

  it("D2: uriToFilePath decodes flotilla-base URIs from repo/path query params and falls back to fsPath when empty or incomplete", () => {
    const standardQuery = new URLSearchParams({
      repo: "/w/app",
      ref: "abc123",
      path: "src/a.ts",
    }).toString();
    assert.equal(
      uriToFilePath({ scheme: "flotilla-base", fsPath: "/src/a.ts", query: standardQuery }),
      path.join("/w/app", "src/a.ts"),
    );

    const encodedQuery = new URLSearchParams({
      repo: "/w/my app/a&b",
      ref: "abc123",
      path: "docs/old name.md",
    }).toString();
    assert.equal(
      uriToFilePath({
        scheme: "flotilla-base",
        fsPath: "/docs/old name.md",
        query: encodedQuery,
      }),
      path.join("/w/my app/a&b", "docs/old name.md"),
    );

    // empty=1 and missing/empty query parameters fall back cleanly to fsPath.
    assert.equal(
      uriToFilePath({ scheme: "flotilla-base", fsPath: "/src/new.ts", query: "empty=1" }),
      "/src/new.ts",
    );
    assert.equal(
      uriToFilePath({ scheme: "flotilla-base", fsPath: "/fallback/a.ts", query: "" }),
      "/fallback/a.ts",
    );
    assert.equal(
      uriToFilePath({ scheme: "flotilla-base", fsPath: "/fallback/a.ts", query: "repo=%2Fw%2Fapp" }),
      "/fallback/a.ts",
    );
    assert.equal(
      uriToFilePath({ scheme: "flotilla-base", fsPath: "/fallback/a.ts", query: "path=src%2Fa.ts" }),
      "/fallback/a.ts",
    );
    assert.equal(
      uriToFilePath({
        scheme: "file",
        fsPath: "/w/app/other.ts",
        query: standardQuery,
      }),
      "/w/app/other.ts",
    );
  });

  it("D2: formatPathForSession relativizes paths inside sessionDir and preserves outside or sibling paths", () => {
    assert.equal(formatPathForSession("/w/app/src/a.ts", "/w/app"), "src/a.ts");
    assert.equal(formatPathForSession("/other/x.ts", "/w/app"), "/other/x.ts");
    assert.equal(formatPathForSession("/w/app-wt/x.ts", "/w/app"), "/w/app-wt/x.ts");
    assert.equal(formatPathForSession("/w/app/src/a.ts", null), "/w/app/src/a.ts");
    assert.equal(formatPathForSession("/w/app/src/a.ts", undefined), "/w/app/src/a.ts");

    const fakeRealpath = (p: string) =>
      p.startsWith("/link/app") ? "/real/app" + p.slice("/link/app".length) : p;
    assert.equal(
      formatPathForSession("/link/app/src/a.ts", "/real/app", fakeRealpath),
      "src/a.ts",
    );
  });

  it("D2: sessionUrl builds top-level, child-agent, encoded, and unmatched URLs", () => {
    assert.equal(
      sessionUrl("http://127.0.0.1:8005/", "implementer", { parent: null }),
      "http://127.0.0.1:8005/sessions/implementer",
    );
    assert.equal(
      sessionUrl("http://127.0.0.1:8005", "implementer", { parent: null }),
      "http://127.0.0.1:8005/sessions/implementer",
    );
    assert.equal(
      sessionUrl("http://127.0.0.1:8005/", "sub-1", { parent: "implementer" }),
      "http://127.0.0.1:8005/sessions/implementer/agents/sub-1",
    );
    assert.equal(
      sessionUrl("http://127.0.0.1:8005/", "sub 1/2", { parent: "parent/a" }),
      "http://127.0.0.1:8005/sessions/parent%2Fa/agents/sub%201%2F2",
    );
    assert.equal(
      sessionUrl("http://127.0.0.1:8005/", null, null),
      "http://127.0.0.1:8005/sessions",
    );
  });
});
