import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, it } from "node:test";

import {
  FlotillaClient,
  FlotillaSocketError,
  parseQuestions,
  resolveFlotillaHome,
} from "../socket.js";

const tempDirs: string[] = [];

function makeTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-sock-test-"));
  tempDirs.push(dir);
  return dir;
}

async function startFakeServer(
  onConnection: (socket: net.Socket) => void,
): Promise<{ sockPath: string; server: net.Server; close: () => Promise<void> }> {
  const dir = makeTempDir();
  const sockPath = path.join(dir, "flotilla.sock");
  const server = net.createServer(onConnection);
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(sockPath, () => {
      server.off("error", reject);
      resolve();
    });
  });
  return {
    sockPath,
    server,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
      }),
  };
}

function readJsonLine(socket: net.Socket): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    socket.on("data", (chunk: Buffer) => {
      chunks.push(chunk);
      const buf = Buffer.concat(chunks);
      const nl = buf.indexOf(0x0a);
      if (nl !== -1) {
        try {
          resolve(JSON.parse(buf.subarray(0, nl).toString("utf8")) as Record<string, unknown>);
        } catch (err) {
          reject(err);
        }
      }
    });
    socket.on("error", reject);
  });
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
});

describe("D1: resolveFlotillaHome", () => {
  it("D1: returns explicit setting over env and homedir, expanding leading ~ and ~/", () => {
    assert.equal(
      resolveFlotillaHome("/srv/flotilla", { FLOTILLA_HOME: "/env/flotilla" }, "/home/alice"),
      "/srv/flotilla",
    );
    assert.equal(
      resolveFlotillaHome("~", { FLOTILLA_HOME: "/env/flotilla" }, "/home/alice"),
      "/home/alice",
    );
    assert.equal(
      resolveFlotillaHome("~/work/flotilla", { FLOTILLA_HOME: "/env/flotilla" }, "/home/alice"),
      path.join("/home/alice", "work/flotilla"),
    );
    assert.equal(
      resolveFlotillaHome("~bob/flotilla", {}, "/home/alice"),
      "~bob/flotilla",
    );
  });

  it("D1: falls back to FLOTILLA_HOME env with ~ expansion when setting is empty", () => {
    assert.equal(
      resolveFlotillaHome("", { FLOTILLA_HOME: "/opt/flotilla" }, "/home/alice"),
      "/opt/flotilla",
    );
    assert.equal(
      resolveFlotillaHome("   ", { FLOTILLA_HOME: "~/alt-flotilla" }, "/home/alice"),
      path.join("/home/alice", "alt-flotilla"),
    );
    assert.equal(
      resolveFlotillaHome(undefined, { FLOTILLA_HOME: "~" }, "/home/alice"),
      "/home/alice",
    );
  });

  it("D1: defaults to <homedir>/flotilla when both setting and env are empty", () => {
    assert.equal(
      resolveFlotillaHome("", {}, "/home/alice"),
      path.join("/home/alice", "flotilla"),
    );
    assert.equal(
      resolveFlotillaHome(undefined, { FLOTILLA_HOME: "" }, "/home/alice"),
      path.join("/home/alice", "flotilla"),
    );
    const home = resolveFlotillaHome("", {}, "/home/alice");
    assert.equal(path.join(home, "state", "flotilla.sock"), "/home/alice/flotilla/state/flotilla.sock");
  });
});

describe("D1: FlotillaClient operations", () => {
  it("D1: board() sends {op:'board'} without from/from_id and decodes multi-byte UTF-8 split across chunks", async () => {
    const received: Record<string, unknown>[] = [];
    const boardPayload = {
      sessions: {
        alpha: {
          dir: "/w/app",
          running: true,
          status: "idle",
          driver: "claude",
          kind: "sdk",
          summary: "Привет 🚀 — 日本語 summary",
        },
        iso: {
          dir: "/w/iso",
          running: true,
          status: "busy",
          driver: "antigravity",
          kind: "sdk",
        },
      },
      cards: [],
      messages: [],
    };
    const replyBytes = Buffer.from(
      JSON.stringify({ code: 0, message: JSON.stringify(boardPayload) }) + "\n",
      "utf8",
    );

    const { sockPath, close } = await startFakeServer((socket) => {
      void readJsonLine(socket).then((req) => {
        received.push(req);
        // Write 1 byte per chunk to guarantee multi-byte UTF-8 sequences are split across chunks.
        let offset = 0;
        const writeNext = () => {
          if (offset >= replyBytes.length) {
            socket.end();
            return;
          }
          socket.write(replyBytes.subarray(offset, offset + 1));
          offset += 1;
          setImmediate(writeNext);
        };
        writeNext();
      });
    });

    try {
      const client = new FlotillaClient(sockPath, 2000);
      const snapshot = await client.board();
      assert.deepEqual(received, [{ op: "board" }]);
      assert.equal("from" in received[0], false);
      assert.equal("from_id" in received[0], false);
      assert.equal(snapshot.sessions.alpha.summary, "Привет 🚀 — 日本語 summary");
      assert.equal(snapshot.sessions.iso.dir, "/w/iso");
    } finally {
      await close();
    }
  });

  it("D1: send(), questions(), and answer() (string and string[]) send exact protocol payloads", async () => {
    const received: Record<string, unknown>[] = [];
    const { sockPath, close } = await startFakeServer((socket) => {
      void readJsonLine(socket).then((req) => {
        received.push(req);
        let reply: { code: number; message: string };
        if (req.op === "send") {
          reply = { code: 0, message: `queued s1 for ${String(req.name)}` };
        } else if (req.op === "questions") {
          reply =
            received.filter((r) => r.op === "questions").length === 1
              ? { code: 0, message: "no open questions" }
              : {
                  code: 0,
                  message:
                    "q1  alpha  2026-12-16 01:00 UTC\nPick DB?\n  1. postgres\n  2. sqlite",
                };
        } else if (req.op === "answer") {
          const val = Array.isArray(req.answer) ? req.answer.join(", ") : String(req.answer);
          reply = { code: 0, message: `answered ${String(req.id)} (alpha): ${val}` };
        } else {
          reply = { code: 1, message: "unexpected" };
        }
        socket.end(JSON.stringify(reply) + "\n");
      });
    });

    try {
      const client = new FlotillaClient(sockPath, 2000);
      assert.equal(await client.send("alpha", "hello"), "queued s1 for alpha");
      assert.deepEqual(await client.questions(), []);
      assert.deepEqual(await client.questions(), [
        {
          id: "q1",
          session: "alpha",
          ts: "2026-12-16 01:00 UTC",
          multi: false,
          question: "Pick DB?",
          options: ["postgres", "sqlite"],
        },
      ]);
      assert.equal(await client.answer("q1", "1"), "answered q1 (alpha): 1");
      assert.equal(
        await client.answer("q2", ["Option A", "Option B"]),
        "answered q2 (alpha): Option A, Option B",
      );
      assert.deepEqual(received, [
        { op: "send", name: "alpha", text: "hello" },
        { op: "questions" },
        { op: "questions" },
        { op: "answer", id: "q1", answer: "1" },
        { op: "answer", id: "q2", answer: ["Option A", "Option B"] },
      ]);
    } finally {
      await close();
    }
  });
});

describe("D1: FlotillaClient error mapping", () => {
  it("D1: maps ENOENT (missing socket) and ECONNREFUSED (stale socket) to kind 'down'", async () => {
    const dir = makeTempDir();
    const missing = path.join(dir, "missing.sock");
    const clientMissing = new FlotillaClient(missing, 500);
    await assert.rejects(
      () => clientMissing.board(),
      (err: unknown) => {
        assert.ok(err instanceof FlotillaSocketError);
        assert.equal(err.kind, "down");
        return true;
      },
    );

    // Create a socket file that nobody is listening on by closing server while leaving path, or binding and unlinking?
    // On Linux, net.Server.close() unlinks the socket; create a stale socket by closing a raw server or duplicating path:
    // Actually listen, then open a second path via linkSync before close!
    const { sockPath, close } = await startFakeServer((socket) => {
      socket.end();
    });
    const stalePath = path.join(path.dirname(sockPath), "stale.sock");
    fs.linkSync(sockPath, stalePath);
    await close();

    const clientRefused = new FlotillaClient(stalePath, 500);
    await assert.rejects(
      () => clientRefused.board(),
      (err: unknown) => {
        assert.ok(err instanceof FlotillaSocketError);
        assert.equal(err.kind, "down");
        return true;
      },
    );
  });

  it("D1: maps stalled server timeout to kind 'timeout' and closes the socket", async () => {
    let serverSawClose = false;
    let resolveClose!: () => void;
    const closedPromise = new Promise<void>((resolve) => {
      resolveClose = resolve;
    });
    const sockets: net.Socket[] = [];

    const { sockPath, close } = await startFakeServer((socket) => {
      sockets.push(socket);
      socket.on("close", () => {
        serverSawClose = true;
        resolveClose();
      });
      socket.resume();
      // Send partial data without newline and stall forever.
      socket.write('{"code":0,"message":"partial');
    });

    try {
      const client = new FlotillaClient(sockPath, 50);
      await assert.rejects(
        () => client.board(),
        (err: unknown) => {
          assert.ok(err instanceof FlotillaSocketError);
          assert.equal(err.kind, "timeout");
          return true;
        },
      );
      await Promise.race([
        closedPromise,
        new Promise<void>((resolve) => setTimeout(resolve, 500)),
      ]);
      assert.equal(serverSawClose, true);
    } finally {
      for (const s of sockets) {
        s.destroy();
      }
      await close();
    }
  });

  it("D1: maps EOF before newline, invalid JSON, malformed envelope, and bad board() message JSON to kind 'protocol'", async () => {
    const cases: { name: string; raw: string; callBoard?: boolean }[] = [
      { name: "EOF before newline", raw: '{"code":0,"message":"ok"}' },
      { name: "empty EOF", raw: "" },
      { name: "invalid outer JSON", raw: "{not json\n" },
      { name: "null JSON", raw: "null\n" },
      { name: "missing numeric code", raw: '{"code":"0","message":"ok"}\n' },
      { name: "missing message string", raw: '{"code":0,"message":42}\n' },
      { name: "invalid JSON inside board() response.message", raw: '{"code":0,"message":"not-json"}\n', callBoard: true },
    ];

    for (const tc of cases) {
      const { sockPath, close } = await startFakeServer((socket) => {
        void readJsonLine(socket).then(() => {
          socket.end(tc.raw);
        });
      });
      try {
        const client = new FlotillaClient(sockPath, 1000);
        await assert.rejects(
          () => (tc.callBoard ? client.board() : client.request({ op: "questions" })),
          (err: unknown) => {
            assert.ok(err instanceof FlotillaSocketError, tc.name);
            assert.equal(err.kind, "protocol", tc.name);
            return true;
          },
        );
      } finally {
        await close();
      }
    }
  });

  it("D1: maps code 2 to kind 'refused' and code 1 (or other non-0/non-2) to kind 'failed' with exact message", async () => {
    const replies = [
      { code: 2, message: "unknown session: ghost", wantKind: "refused" as const },
      { code: 1, message: "database unavailable", wantKind: "failed" as const },
      { code: 3, message: "unexpected error", wantKind: "failed" as const },
    ];

    for (const r of replies) {
      const { sockPath, close } = await startFakeServer((socket) => {
        void readJsonLine(socket).then(() => {
          socket.end(JSON.stringify({ code: r.code, message: r.message }) + "\n");
        });
      });
      try {
        const client = new FlotillaClient(sockPath, 1000);
        await assert.rejects(
          () => client.send("ghost", "hi"),
          (err: unknown) => {
            assert.ok(err instanceof FlotillaSocketError);
            assert.equal(err.kind, r.wantKind);
            assert.equal(err.message, r.message);
            assert.equal(err.code, r.code);
            return true;
          },
        );
      } finally {
        await close();
      }
    }
  });
});

describe("D6: parseQuestions", () => {
  it("D6: returns [] on 'no open questions' and empty/whitespace input", () => {
    assert.deepEqual(parseQuestions("no open questions"), []);
    assert.deepEqual(parseQuestions("no open questions\n"), []);
    assert.deepEqual(parseQuestions(""), []);
    assert.deepEqual(parseQuestions("   \n\t\n"), []);
  });

  it("D6: parses single-choice, (multi), free-text, (forgotten), and multi-paragraph blocks", () => {
    const text = [
      "q1  alpha  2026-12-16 01:00 UTC",
      "Deploy now?",
      "  1. Yes",
      "  2. No",
      "",
      "q2  beta  2026-12-16 01:05 UTC  (multi)",
      "Pick targets:",
      "",
      "Include staging if ready.",
      "  1. prod",
      "  2. staging",
      "  3. dev",
      "",
      "q3  (forgotten)  2026-12-16 01:10 UTC",
      "Old question with no options",
      "",
      "Second paragraph of free text.",
    ].join("\n");

    assert.deepEqual(parseQuestions(text), [
      {
        id: "q1",
        session: "alpha",
        ts: "2026-12-16 01:00 UTC",
        multi: false,
        question: "Deploy now?",
        options: ["Yes", "No"],
      },
      {
        id: "q2",
        session: "beta",
        ts: "2026-12-16 01:05 UTC",
        multi: true,
        question: "Pick targets:\n\nInclude staging if ready.",
        options: ["prod", "staging", "dev"],
      },
      {
        id: "q3",
        session: null,
        ts: "2026-12-16 01:10 UTC",
        multi: false,
        question: "Old question with no options\n\nSecond paragraph of free text.",
        options: [],
      },
    ]);
  });

  it("D6: preserves numbered lines inside the question body when not part of the trailing 1..k option list", () => {
    const withTrailingOptions = [
      "q10  alpha  2026-12-16 02:00 UTC",
      "Steps to review:",
      "  1. First step",
      "  2. Second step",
      "Proceed?",
      "  1. Approve",
      "  2. Reject",
    ].join("\n");

    assert.deepEqual(parseQuestions(withTrailingOptions), [
      {
        id: "q10",
        session: "alpha",
        ts: "2026-12-16 02:00 UTC",
        multi: false,
        question: "Steps to review:\n  1. First step\n  2. Second step\nProceed?",
        options: ["Approve", "Reject"],
      },
    ]);

    const nonContiguous = [
      "q11  alpha  2026-12-16 02:01 UTC",
      "Check items:",
      "  1. Item one",
      "  3. Item three",
    ].join("\n");

    assert.deepEqual(parseQuestions(nonContiguous), [
      {
        id: "q11",
        session: "alpha",
        ts: "2026-12-16 02:01 UTC",
        multi: false,
        question: "Check items:\n  1. Item one\n  3. Item three",
        options: [],
      },
    ]);

    const notStartingAtOne = [
      "q12  alpha  2026-12-16 02:02 UTC",
      "Only step two:",
      "  2. Second item",
    ].join("\n");

    assert.deepEqual(parseQuestions(notStartingAtOne), [
      {
        id: "q12",
        session: "alpha",
        ts: "2026-12-16 02:02 UTC",
        multi: false,
        question: "Only step two:\n  2. Second item",
        options: [],
      },
    ]);
  });
});

describe("D25/D33: FlotillaClient.chat and FlotillaClient.artifacts", () => {
  it("D25: chat(name, last?) sends exact chat op payload and returns transcript text or maps refused/failed errors", async () => {
    const received: Record<string, unknown>[] = [];
    const transcript = [
      "[10:01] you: Please fix null check",
      "[10:02] assistant:",
      "Fixed in commit a1b2c3d.",
    ].join("\n");

    const { sockPath, close } = await startFakeServer((socket) => {
      void readJsonLine(socket).then((req) => {
        received.push(req);
        if (req.name === "alpha") {
          socket.end(JSON.stringify({ code: 0, message: transcript }) + "\n");
        } else if (req.name === "ghost") {
          socket.end(JSON.stringify({ code: 2, message: "refused: unknown session ghost" }) + "\n");
        } else {
          socket.end(JSON.stringify({ code: 1, message: "internal failure" }) + "\n");
        }
      });
    });

    try {
      const client = new FlotillaClient(sockPath, 2000);
      assert.equal(await client.chat("alpha", 20), transcript);
      assert.equal(await client.chat("alpha"), transcript);
      await assert.rejects(
        () => client.chat("ghost", 10),
        (err: unknown) => {
          assert.ok(err instanceof FlotillaSocketError);
          assert.equal(err.kind, "refused");
          assert.equal(err.code, 2);
          assert.equal(err.message, "refused: unknown session ghost");
          return true;
        },
      );
      await assert.rejects(
        () => client.chat("broken"),
        (err: unknown) => {
          assert.ok(err instanceof FlotillaSocketError);
          assert.equal(err.kind, "failed");
          assert.equal(err.code, 1);
          return true;
        },
      );

      assert.deepEqual(received, [
        { op: "chat", name: "alpha", last: 20 },
        { op: "chat", name: "alpha" },
        { op: "chat", name: "ghost", last: 10 },
        { op: "chat", name: "broken" },
      ]);
    } finally {
      await close();
    }
  });

  it("D33: artifacts(name) sends {op:'artifacts', name} and returns validated SessionArtifacts", async () => {
    const received: Record<string, unknown>[] = [];
    const payloads = [
      {
        specs: [{ path: "specs/batch.md", mtime: "2026-12-25T12:00:00Z" }],
        decision_log: { path: "decision_log.md", mtime: "2026-12-25T11:00:00Z" },
        docs: [
          { path: "README.md", mtime: "2026-12-25T10:00:00Z" },
          { path: "diagrams/flow.mmd", mtime: "2026-12-25T09:00:00Z" },
        ],
        starred: [
          { kind: "path", value: "docs/design.md", mtime: "2026-12-25T08:00:00Z", missing: false },
          { kind: "abs", value: "/opt/shared/notes.md", mtime: null, missing: true },
        ],
      },
      {
        specs: [],
        decision_log: null,
        docs: [],
        starred: [],
      },
    ];
    let idx = 0;

    const { sockPath, close } = await startFakeServer((socket) => {
      void readJsonLine(socket).then((req) => {
        received.push(req);
        const body = payloads[idx++];
        socket.end(JSON.stringify({ code: 0, message: JSON.stringify(body) }) + "\n");
      });
    });

    try {
      const client = new FlotillaClient(sockPath, 2000);
      assert.deepEqual(await client.artifacts("alpha"), payloads[0]);
      assert.deepEqual(await client.artifacts("beta"), payloads[1]);
      assert.deepEqual(received, [
        { op: "artifacts", name: "alpha" },
        { op: "artifacts", name: "beta" },
      ]);
    } finally {
      await close();
    }
  });

  it("D33: artifacts(name) throws FlotillaSocketError('protocol') on invalid JSON or malformed fields and maps code 2 to 'refused'", async () => {
    const protocolCases: { name: string; message: string }[] = [
      { name: "invalid JSON", message: "{broken" },
      { name: "null root", message: "null" },
      { name: "array root", message: "[]" },
      { name: "missing specs", message: JSON.stringify({ decision_log: null, docs: [], starred: [] }) },
      { name: "non-array specs", message: JSON.stringify({ specs: {}, decision_log: null, docs: [], starred: [] }) },
      { name: "missing docs", message: JSON.stringify({ specs: [], decision_log: null, starred: [] }) },
      { name: "non-array docs", message: JSON.stringify({ specs: [], decision_log: null, docs: "no", starred: [] }) },
      { name: "missing starred", message: JSON.stringify({ specs: [], decision_log: null, docs: [] }) },
      { name: "non-array starred", message: JSON.stringify({ specs: [], decision_log: null, docs: [], starred: 123 }) },
      { name: "invalid decision_log primitive", message: JSON.stringify({ specs: [], decision_log: "decision_log.md", docs: [], starred: [] }) },
      { name: "invalid decision_log array", message: JSON.stringify({ specs: [], decision_log: [], docs: [], starred: [] }) },
    ];

    for (const tc of protocolCases) {
      const { sockPath, close } = await startFakeServer((socket) => {
        void readJsonLine(socket).then(() => {
          socket.end(JSON.stringify({ code: 0, message: tc.message }) + "\n");
        });
      });
      try {
        const client = new FlotillaClient(sockPath, 2000);
        await assert.rejects(
          () => client.artifacts("alpha"),
          (err: unknown) => {
            assert.ok(err instanceof FlotillaSocketError, tc.name);
            assert.equal(err.kind, "protocol", tc.name);
            return true;
          },
        );
      } finally {
        await close();
      }
    }

    const { sockPath, close } = await startFakeServer((socket) => {
      void readJsonLine(socket).then(() => {
        socket.end(JSON.stringify({ code: 2, message: "unknown request 'artifacts'" }) + "\n");
      });
    });
    try {
      const client = new FlotillaClient(sockPath, 2000);
      await assert.rejects(
        () => client.artifacts("alpha"),
        (err: unknown) => {
          assert.ok(err instanceof FlotillaSocketError);
          assert.equal(err.kind, "refused");
          assert.equal(err.code, 2);
          assert.equal(err.message, "unknown request 'artifacts'");
          return true;
        },
      );
    } finally {
      await close();
    }
  });
});
