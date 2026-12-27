import * as assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  ReviewRoundStore,
  SubmittedReviewThreadStore,
  buildReviewInbox,
  extractCommitRefs,
  extractReviewHints,
  formatThreadStatusLabel,
  isReviewRequestText,
  parseChatTranscript,
  reconcileThreadWithChat,
  reviewRoundKey,
} from "../reviewWorkflow.js";
import type {
  ChatEntry,
  ReviewRoundCheckpoint,
  ReviewThreadStatus,
  SubmittedReviewThread,
} from "../reviewWorkflow.js";
import type { BoardSession, OpenQuestion } from "../socket.js";

function makeBoardSession(overrides: Partial<BoardSession> = {}): BoardSession {
  return {
    dir: "/work/app",
    running: true,
    status: "idle",
    driver: "claude",
    kind: "sdk",
    ...overrides,
  };
}

function makeThreadInput(
  overrides: Partial<Omit<SubmittedReviewThread, "id">> = {},
): Omit<SubmittedReviewThread, "id"> {
  return {
    sessionName: "worker-1",
    sendId: "s42",
    uri: "file:///work/app/src/auth.ts",
    filePath: "/work/app/src/auth.ts",
    relPath: "src/auth.ts",
    repoRoot: "/work/app",
    startLine: 12,
    endLine: 14,
    startChar: 0,
    endChar: 20,
    body: "Guard against null user token here.",
    codeSnippet: "const token = user.token;",
    languageId: "typescript",
    isDirectory: false,
    reviewContext: {
      label: "main ↔ feat (tips)",
      key: "/work/app::main::feat::tips",
      diffMode: "tips",
      baseCommit: "1111111111111111111111111111111111111111",
      leftCommit: "1111111111111111111111111111111111111111",
      targetCommit: "2222222222222222222222222222222222222222",
      headCommit: null,
    },
    sentAt: "2026-12-25T10:00:00.000Z",
    sentBaseCommit: "2222222222222222222222222222222222222222",
    status: "sent",
    agentReply: null,
    agentReplyAt: null,
    commitRef: null,
    ...overrides,
  };
}

describe("D18: ReviewRoundStore and reviewRoundKey", () => {
  it("D18: reviewRoundKey produces deterministic keys distinct across repoRoot, baseBranch, and targetKey without delimiter collisions", () => {
    const k1 = reviewRoundKey("/work/app", "main", "feat");
    const k2 = reviewRoundKey("/work/app", "main", "feat");
    assert.equal(k1, k2);
    assert.ok(k1.length > 0);

    const distinct = new Set([
      k1,
      reviewRoundKey("/work/other", "main", "feat"),
      reviewRoundKey("/work/app", "develop", "feat"),
      reviewRoundKey("/work/app", "main", "working-tree"),
      reviewRoundKey("/work/app:main", "feat", "x"),
      reviewRoundKey("/work/app", "main:feat", "x"),
    ]);
    assert.equal(distinct.size, 6);
  });

  it("D18: ReviewRoundStore auto-increments rounds per key, supports get/remove/list, and returns immutable toJSON", () => {
    const store = new ReviewRoundStore();
    assert.deepEqual(store.list(), []);
    assert.equal(store.get("/work/app", "main", "feat"), undefined);

    const r1 = store.save({
      repoRoot: "/work/app",
      baseBranch: "main",
      targetKey: "feat",
      reviewedCommit: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      finishedAt: "2026-12-25T10:00:00.000Z",
      diffMode: "tips",
    });
    assert.equal(r1.round, 1);
    assert.deepEqual(store.get("/work/app", "main", "feat"), r1);

    const r2 = store.save({
      repoRoot: "/work/app",
      baseBranch: "main",
      targetKey: "feat",
      reviewedCommit: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      finishedAt: "2026-12-25T11:00:00.000Z",
      diffMode: "mergeBase",
    });
    assert.equal(r2.round, 2);
    assert.equal(store.get("/work/app", "main", "feat")?.reviewedCommit, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
    assert.equal(store.get("/work/app", "main", "feat")?.diffMode, "mergeBase");

    const otherBranch = store.save({
      repoRoot: "/work/app",
      baseBranch: "main",
      targetKey: "fix/login",
      reviewedCommit: "cccccccccccccccccccccccccccccccccccccccc",
      finishedAt: "2026-12-25T11:05:00.000Z",
      diffMode: "tips",
    });
    assert.equal(otherBranch.round, 1);
    assert.equal(store.list().length, 2);

    const explicit = store.save({
      repoRoot: "/work/app",
      baseBranch: "main",
      targetKey: "explicit-branch",
      reviewedCommit: "dddddddddddddddddddddddddddddddddddddddd",
      round: 5,
      finishedAt: "2026-12-25T11:10:00.000Z",
      diffMode: "tips",
    });
    assert.equal(explicit.round, 5);

    const serialized = store.toJSON();
    for (const key of Object.keys(serialized)) {
      serialized[key] = { ...serialized[key], round: 999 };
    }
    assert.equal(store.get("/work/app", "main", "feat")?.round, 2);

    const restored = new ReviewRoundStore(store.toJSON());
    assert.deepEqual(restored.get("/work/app", "main", "feat"), r2);
    assert.deepEqual(restored.get("/work/app", "main", "fix/login"), otherBranch);
    assert.deepEqual(restored.get("/work/app", "main", "explicit-branch"), explicit);

    assert.equal(store.remove("/work/app", "main", "feat"), true);
    assert.equal(store.remove("/work/app", "main", "feat"), false);
    assert.equal(store.get("/work/app", "main", "feat"), undefined);
  });
});

describe("D23/D26: SubmittedReviewThreadStore", () => {
  it("D23/D26: add, get, list, setStatus, recordAgentReply, remove, clear, and reload preserve all fields and prevent ID collisions", () => {
    const store = new SubmittedReviewThreadStore();
    assert.deepEqual(store.list(), []);

    const t1 = store.add(makeThreadInput());
    const t2 = store.add(makeThreadInput({ filePath: "/work/app/src/b.ts", relPath: "src/b.ts", startLine: null, endLine: null }));
    assert.ok(typeof t1.id === "string" && t1.id.length > 0);
    assert.ok(typeof t2.id === "string" && t2.id.length > 0);
    assert.notEqual(t1.id, t2.id);
    assert.deepEqual(store.get(t1.id), t1);
    assert.equal(store.list().length, 2);

    const updatedReply = store.recordAgentReply(t1.id, {
      agentReply: "Fixed in commit deadbeef1234.",
      agentReplyAt: "2026-12-25T10:05:00.000Z",
      commitRef: "deadbeef1234567890abcdef1234567890abcdef",
      status: "ready_for_verification",
    });
    assert.ok(updatedReply);
    assert.equal(updatedReply.status, "ready_for_verification");
    assert.equal(updatedReply.agentReply, "Fixed in commit deadbeef1234.");
    assert.equal(updatedReply.agentReplyAt, "2026-12-25T10:05:00.000Z");
    assert.equal(updatedReply.commitRef, "deadbeef1234567890abcdef1234567890abcdef");
    assert.equal(store.recordAgentReply("missing-id", { agentReply: "x", agentReplyAt: "t", status: "agent_responded" }), null);

    const resolved = store.setStatus(t1.id, "resolved");
    assert.equal(resolved?.status, "resolved");
    assert.equal(store.get(t1.id)?.status, "resolved");
    assert.equal(store.setStatus("missing-id", "resolved"), null);

    // Reload from toJSON and ensure newly added ID does not collide with existing IDs.
    const snapshot = store.toJSON();
    snapshot.push({ ...t1, id: "mutated-copy" });
    assert.equal(store.list().length, 2);

    const reloaded = new SubmittedReviewThreadStore(store.toJSON());
    assert.deepEqual(reloaded.list(), store.list());
    const t3 = reloaded.add(makeThreadInput({ body: "third comment" }));
    assert.notEqual(t3.id, t1.id);
    assert.notEqual(t3.id, t2.id);

    assert.equal(store.remove(t2.id), true);
    assert.equal(store.remove(t2.id), false);
    assert.equal(store.get(t2.id), undefined);

    store.clear();
    assert.deepEqual(store.list(), []);
    assert.deepEqual(store.toJSON(), []);
  });
});

describe("D24: parseChatTranscript and extractCommitRefs", () => {
  it("D24: parseChatTranscript parses [HH:MM] you, multiline assistant, tool, and [--:--] lines into ordered ChatEntry[]", () => {
    assert.deepEqual(parseChatTranscript(""), []);
    assert.deepEqual(parseChatTranscript("   \n\n  "), []);

    const transcript = [
      "[--:--] you: initial prompt",
      "[10:01] you: Review comments (main ↔ feat):",
      "### `src/auth.ts`",
      "- **L12**: Guard against null user token here.",
      "[10:02] tool Read: src/auth.ts",
      "[10:03] assistant:",
      "I added a null check in `src/auth.ts`.",
      "",
      "Committed as a1b2c3d.",
      "[10:04] assistant: All tests pass now.",
    ].join("\n");

    const parsed = parseChatTranscript(transcript);
    assert.equal(parsed.length, 5);
    assert.deepEqual(parsed[0], { hhmm: "--:--", kind: "you", text: "initial prompt" });
    assert.equal(parsed[1].hhmm, "10:01");
    assert.equal(parsed[1].kind, "you");
    assert.equal(
      parsed[1].text,
      "Review comments (main ↔ feat):\n### `src/auth.ts`\n- **L12**: Guard against null user token here.",
    );
    assert.equal(parsed[2].hhmm, "10:02");
    assert.equal(parsed[2].kind, "tool");
    assert.ok(parsed[2].text.includes("Read: src/auth.ts"));
    assert.deepEqual(parsed[3], {
      hhmm: "10:03",
      kind: "assistant",
      text: "I added a null check in `src/auth.ts`.\n\nCommitted as a1b2c3d.",
    });
    assert.deepEqual(parsed[4], {
      hhmm: "10:04",
      kind: "assistant",
      text: "All tests pass now.",
    });
  });

  it("D24: extractCommitRefs extracts unique 7-40 hex SHA candidates and ignores non-hex words, short/long tokens, and pure decimal numbers", () => {
    const full40 = "0123456789abcdef0123456789abcdef01234567";
    const tooLong41 = `${full40}a`;
    const text = [
      "Fixed in `a1b2c3d` and follow-up deadbeef (duplicate a1b2c3d).",
      `Full commit: ${full40}.`,
      `Ignore short abc123, decimal 1234567 and 2026122501, non-hex abcdefg feature1 commit12, and 41-char ${tooLong41}.`,
    ].join("\n");

    assert.deepEqual(extractCommitRefs(text), ["a1b2c3d", "deadbeef", full40]);
    assert.deepEqual(extractCommitRefs("No commits here, just 12345678 and updated."), []);
  });
});

describe("D23/D25/D28: formatThreadStatusLabel", () => {
  it("D23/D25/D28: formats all four ReviewThreadStatus values", () => {
    assert.equal(formatThreadStatusLabel("sent"), "[Sent]");
    assert.equal(formatThreadStatusLabel("agent_responded"), "[Agent responded]");
    assert.equal(formatThreadStatusLabel("ready_for_verification"), "[Ready for verification]");
    assert.equal(formatThreadStatusLabel("resolved"), "[Resolved]");
  });
});

describe("D25: reconcileThreadWithChat", () => {
  it("D25: ignores older assistant messages before the matching review prompt and returns null when no reply arrived yet", async () => {
    const thread: SubmittedReviewThread = { id: "t1", ...makeThreadInput() };
    const chat: ChatEntry[] = [
      { hhmm: "09:50", kind: "assistant", text: "Earlier unrelated reply with deadbeef" },
      { hhmm: "10:00", kind: "you", text: "Review comments (1):\n### `src/auth.ts`\n- **L12-L14**: Guard against null user token here." },
    ];
    assert.equal(await reconcileThreadWithChat(thread, chat, false), null);
  });

  it("D25: advances sent -> agent_responded when assistant replies after matching you: message without a verified commit", async () => {
    const thread: SubmittedReviewThread = { id: "t1", ...makeThreadInput() };
    const chat: ChatEntry[] = [
      { hhmm: "10:00", kind: "you", text: "Review comments:\n- **L12**: Guard against null user token here." },
      { hhmm: "10:01", kind: "tool", text: "Edit: src/auth.ts" },
      { hhmm: "10:02", kind: "assistant", text: "Looking into it, referenced fake sha 999999a." },
    ];
    const verified: string[] = [];
    const res = await reconcileThreadWithChat(
      thread,
      chat,
      false,
      async (sha) => {
        verified.push(sha);
        return null;
      },
    );
    assert.deepEqual(verified, ["999999a"]);
    assert.ok(res);
    assert.equal(res.status, "agent_responded");
    assert.equal(res.agentReply, "Looking into it, referenced fake sha 999999a.");
    assert.equal(res.commitRef, null);
    assert.ok(typeof res.agentReplyAt === "string" && res.agentReplyAt.length > 0);
  });

  it("D25: advances to ready_for_verification when assistant reply contains a verified commit SHA", async () => {
    const thread: SubmittedReviewThread = { id: "t1", ...makeThreadInput() };
    const fullSha = "abcdef1234567890abcdef1234567890abcdef12";
    const chat: ChatEntry[] = [
      { hhmm: "10:00", kind: "you", text: "Guard against null user token here." },
      { hhmm: "10:02", kind: "assistant", text: "Fixed in commit abcdef1 and added a unit test." },
    ];
    const res = await reconcileThreadWithChat(
      thread,
      chat,
      false,
      async (sha) => (sha === "abcdef1" ? fullSha : null),
    );
    assert.ok(res);
    assert.equal(res.status, "ready_for_verification");
    assert.equal(res.commitRef, fullSha);
    assert.equal(res.agentReply, "Fixed in commit abcdef1 and added a unit test.");
  });

  it("D25: advances to ready_for_verification when session is idle and a new commit after sentBaseCommit touches relPath", async () => {
    const thread: SubmittedReviewThread = { id: "t1", ...makeThreadInput() };
    const touchingSha = "fedcba9876543210fedcba9876543210fedcba98";
    const chat: ChatEntry[] = [
      { hhmm: "10:00", kind: "you", text: "Guard against null user token here." },
      { hhmm: "10:03", kind: "assistant", text: "Done! Added the null check." },
    ];
    const touchCalls: Array<[string, string]> = [];
    const res = await reconcileThreadWithChat(
      thread,
      chat,
      true,
      async () => null,
      async (sentBase, relPath) => {
        touchCalls.push([sentBase, relPath]);
        return touchingSha;
      },
    );
    assert.deepEqual(touchCalls, [["2222222222222222222222222222222222222222", "src/auth.ts"]]);
    assert.ok(res);
    assert.equal(res.status, "ready_for_verification");
    assert.equal(res.commitRef, touchingSha);
    assert.equal(res.agentReply, "Done! Added the null check.");

    // Does NOT advance via touching commit while session is busy (not idle).
    const busyRes = await reconcileThreadWithChat(
      thread,
      chat,
      false,
      async () => null,
      async () => touchingSha,
    );
    assert.equal(busyRes?.status, "agent_responded");
    assert.equal(busyRes?.commitRef, null);
  });

  it("D25: never mutates resolved threads", async () => {
    const resolved: SubmittedReviewThread = {
      id: "t1",
      ...makeThreadInput({ status: "resolved" }),
    };
    const chat: ChatEntry[] = [
      { hhmm: "10:00", kind: "you", text: "Guard against null user token here." },
      { hhmm: "10:03", kind: "assistant", text: "Fixed in a1b2c3d." },
    ];
    assert.equal(
      await reconcileThreadWithChat(resolved, chat, true, async () => "a1b2c3d000000000000000000000000000000000"),
      null,
    );
  });
});

describe("D29: isReviewRequestText, extractReviewHints, and buildReviewInbox", () => {
  it("D29: isReviewRequestText matches review request phrasings and rejects ordinary questions", () => {
    for (const yes of [
      "Ready for review: auth refactor on feat/auth",
      "Please review branch feat/login",
      "Review !24",
      "Can you review MR !42 before merge?",
      "Changes are ready for your review",
    ]) {
      assert.equal(isReviewRequestText(yes), true, `expected true for: ${yes}`);
    }
    for (const no of [
      "",
      "Which database should we use?",
      "Should I deploy to staging now?",
      "Build failed with exit code 1",
    ]) {
      assert.equal(isReviewRequestText(no), false, `expected false for: ${no}`);
    }
  });

  it("D29: extractReviewHints parses MR shorthand, MR URL, and branch/range hints", () => {
    assert.deepEqual(extractReviewHints("Review !24 please"), {
      mrInput: "!24",
      baseBranch: null,
      targetBranch: null,
    });

    const urlHints = extractReviewHints(
      "Ready for review: https://gitlab.example.com/art/tools/app/-/merge_requests/24/diffs#note_1",
    );
    assert.ok(
      urlHints.mrInput === "https://gitlab.example.com/art/tools/app/-/merge_requests/24" ||
        urlHints.mrInput === "https://gitlab.example.com/art/tools/app/-/merge_requests/24/diffs#note_1",
      `unexpected mrInput: ${String(urlHints.mrInput)}`,
    );

    const rangeHints = extractReviewHints("Ready for review: main..feat/auth");
    assert.equal(rangeHints.mrInput, null);
    assert.equal(rangeHints.baseBranch, "main");
    assert.equal(rangeHints.targetBranch, "feat/auth");

    const branchHints = extractReviewHints("Please review branch feat/billing");
    assert.equal(branchHints.mrInput, null);
    assert.equal(branchHints.targetBranch, "feat/billing");

    assert.deepEqual(extractReviewHints("Ready for review"), {
      mrInput: null,
      baseBranch: null,
      targetBranch: null,
    });
  });

  it("D29: buildReviewInbox combines all 3 sources, deduplicates, attaches rounds/counts, respects dismissal versions, and sorts priority first", () => {
    const sessions: Record<string, BoardSession> = {
      qWorker: makeBoardSession({
        dir: "/work/repo-a",
        worktree: { path: "/work/repo-a", branch: "feat/q", base: "main" },
        flags: ["review"],
      }),
      threadWorker: makeBoardSession({
        dir: "/work/repo-b",
        worktree: { path: "/work/repo-b", branch: "feat/t", base: "main" },
      }),
      flagWorker: makeBoardSession({
        dir: "/work/repo-c",
        flags: ["ready-for-review"],
      }),
      noDirFlagWorker: makeBoardSession({
        dir: null,
        flags: ["review"],
      }),
      sentOnlyWorker: makeBoardSession({
        dir: "/work/repo-d",
      }),
    };

    const openQuestions: OpenQuestion[] = [
      {
        id: "q1",
        session: "qWorker",
        ts: "2026-12-25 10:00 UTC",
        multi: false,
        question: "Ready for review: please check !24",
        options: [],
      },
      {
        id: "q2",
        session: "sentOnlyWorker",
        ts: "2026-12-25 11:00 UTC",
        multi: false,
        question: "Which cache TTL do you want?",
        options: ["5m", "15m"],
      },
    ];

    const threads: SubmittedReviewThread[] = [
      {
        id: "th-ready",
        ...makeThreadInput({
          sessionName: "threadWorker",
          repoRoot: "/work/repo-b",
          filePath: "/work/repo-b/src/x.ts",
          status: "ready_for_verification",
          sentAt: "2026-12-25T10:30:00.000Z",
          agentReply: "Fixed in abcdef1",
          agentReplyAt: "2026-12-25T10:35:00.000Z",
          commitRef: "abcdef1234567890abcdef1234567890abcdef12",
        }),
      },
      {
        id: "th-sent",
        ...makeThreadInput({
          sessionName: "sentOnlyWorker",
          repoRoot: "/work/repo-d",
          filePath: "/work/repo-d/src/y.ts",
          status: "sent",
        }),
      },
      {
        id: "th-resolved",
        ...makeThreadInput({
          sessionName: "sentOnlyWorker",
          repoRoot: "/work/repo-d",
          filePath: "/work/repo-d/src/z.ts",
          status: "resolved",
        }),
      },
    ];

    const roundB: ReviewRoundCheckpoint = {
      repoRoot: "/work/repo-b",
      baseBranch: "main",
      targetKey: "feat/t",
      reviewedCommit: "1111111111111111111111111111111111111111",
      round: 2,
      finishedAt: "2026-12-25T09:00:00.000Z",
      diffMode: "tips",
    };

    const drafts = [
      { filePath: "/work/repo-b/src/x.ts" },
      { filePath: "/work/repo-b/src/other.ts" },
    ];

    const entries = buildReviewInbox({
      sessions,
      openQuestions,
      drafts,
      threads,
      rounds: [roundB],
      dismissed: {},
    });

    // Only qWorker (deduped question+flag), threadWorker (ready thread), and flagWorker appear.
    // noDirFlagWorker (null dir) and sentOnlyWorker (non-review question + only sent/resolved threads) are excluded.
    assert.deepEqual(
      entries.map((e) => e.sessionName),
      ["threadWorker", "qWorker", "flagWorker"],
    );

    const thEntry = entries[0];
    assert.equal(thEntry.repoRoot, "/work/repo-b");
    assert.equal(thEntry.baseBranch, "main");
    assert.equal(thEntry.targetBranch, "feat/t");
    assert.equal(thEntry.readyThreadCount, 1);
    assert.equal(thEntry.threadCount, 1);
    assert.equal(thEntry.draftCount, 2);
    assert.deepEqual(thEntry.reviewedRound, roundB);

    const qEntry = entries[1];
    assert.equal(qEntry.repoRoot, "/work/repo-a");
    assert.equal(qEntry.mrInput, "!24");
    assert.equal(qEntry.questionId, "q1");

    const flagEntry = entries[2];
    assert.equal(flagEntry.repoRoot, "/work/repo-c");
    assert.equal(flagEntry.questionId, null);
    assert.equal(flagEntry.readyThreadCount, 0);

    // Dismissing flagEntry hides it while signalVersion is unchanged.
    const afterDismiss = buildReviewInbox({
      sessions,
      openQuestions,
      drafts,
      threads,
      rounds: [roundB],
      dismissed: { [flagEntry.id]: flagEntry.signalVersion },
    });
    assert.deepEqual(
      afterDismiss.map((e) => e.sessionName),
      ["threadWorker", "qWorker"],
    );

    // A newer signal (e.g. an open review question on flagWorker) advances signalVersion and resurfaces it!
    const afterNewSignal = buildReviewInbox({
      sessions,
      openQuestions: [
        ...openQuestions,
        {
          id: "q99",
          session: "flagWorker",
          ts: "2026-12-25 12:00 UTC",
          multi: false,
          question: "Ready for review round 2",
          options: [],
        },
      ],
      drafts,
      threads,
      rounds: [roundB],
      dismissed: { [flagEntry.id]: flagEntry.signalVersion },
    });
    assert.ok(afterNewSignal.some((e) => e.sessionName === "flagWorker"));
  });
});

describe("D39 (Property): persistent thread & review round serialization round-trip", () => {
  it("D39: arbitrary valid ReviewRoundCheckpoints and SubmittedReviewThreads round-trip losslessly via toJSON()", () => {
    let seed = 0x51a7f00d;
    const rand = () => {
      seed = (seed + 0x6d2b79f5) >>> 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
    const pick = <T,>(arr: readonly T[]): T => arr[Math.floor(rand() * arr.length)];
    const randHex = (len: number): string =>
      Array.from({ length: len }, () => "0123456789abcdef"[Math.floor(rand() * 16)]).join("");

    const statuses: ReviewThreadStatus[] = [
      "sent",
      "agent_responded",
      "ready_for_verification",
      "resolved",
    ];
    const diffModes = ["tips", "mergeBase"] as const;

    for (let trial = 0; trial < 30; trial++) {
      const roundStore = new ReviewRoundStore();
      const expectedRounds: ReviewRoundCheckpoint[] = [];
      const roundCount = 1 + Math.floor(rand() * 5);
      for (let i = 0; i < roundCount; i++) {
        const saved = roundStore.save({
          repoRoot: `/work/repo-${i}-${Math.floor(rand() * 10)}`,
          baseBranch: pick(["main", "develop", "release/1.0"]),
          targetKey: pick(["working-tree", "feat/a", `mr-${i}`]),
          reviewedCommit: randHex(40),
          round: 1 + Math.floor(rand() * 10),
          finishedAt: `2026-12-${String(10 + (i % 15)).padStart(2, "0")}T12:00:00.000Z`,
          diffMode: pick(diffModes),
        });
        expectedRounds.push(saved);
      }
      const roundJson = JSON.parse(JSON.stringify(roundStore.toJSON())) as Record<
        string,
        ReviewRoundCheckpoint
      >;
      const restoredRounds = new ReviewRoundStore(roundJson);
      for (const cp of expectedRounds) {
        assert.deepEqual(
          restoredRounds.get(cp.repoRoot, cp.baseBranch, cp.targetKey),
          cp,
          `trial ${trial} round checkpoint mismatch`,
        );
      }

      const threadStore = new SubmittedReviewThreadStore();
      const expectedThreads: SubmittedReviewThread[] = [];
      const threadCount = 1 + Math.floor(rand() * 6);
      for (let i = 0; i < threadCount; i++) {
        const hasLines = rand() > 0.25;
        const startLine = hasLines ? 1 + Math.floor(rand() * 200) : null;
        const endLine = hasLines ? startLine! + Math.floor(rand() * 15) : null;
        const status = pick(statuses);
        const hasReply = status !== "sent" || rand() > 0.5;
        const hasCommit = status === "ready_for_verification" || rand() > 0.5;
        const added = threadStore.add({
          sessionName: `sess-${i}`,
          sendId: rand() > 0.3 ? `s${trial}_${i}` : null,
          uri: `file:///work/repo/dir/file_${i}.ts`,
          filePath: `/work/repo/dir/file_${i}.ts`,
          relPath: `dir/file_${i}.ts`,
          repoRoot: rand() > 0.2 ? "/work/repo" : null,
          startLine,
          endLine,
          startChar: Math.floor(rand() * 40),
          endChar: Math.floor(rand() * 80),
          body: `Comment #${trial}-${i}\nwith "quotes" & unicode π`,
          ...(rand() > 0.4 ? { codeSnippet: "const x = 1;" } : {}),
          ...(rand() > 0.4 ? { languageId: "typescript" } : {}),
          isDirectory: rand() > 0.85,
          ...(rand() > 0.3
            ? {
                reviewContext: {
                  label: "main ↔ feat",
                  key: `/work/repo::main::feat::${pick(diffModes)}`,
                  diffMode: pick(diffModes),
                  baseCommit: randHex(40),
                  leftCommit: randHex(40),
                  targetCommit: rand() > 0.5 ? randHex(40) : null,
                  headCommit: rand() > 0.5 ? randHex(40) : null,
                },
              }
            : {}),
          sentAt: `2026-12-25T10:${String(i).padStart(2, "0")}:00.000Z`,
          sentBaseCommit: rand() > 0.2 ? randHex(40) : null,
          status,
          agentReply: hasReply ? `Agent reply ${trial}-${i}\nline 2` : null,
          agentReplyAt: hasReply ? `2026-12-25T11:${String(i).padStart(2, "0")}:00.000Z` : null,
          commitRef: hasCommit ? randHex(40) : null,
        });
        expectedThreads.push(added);
      }

      const threadJson = JSON.parse(
        JSON.stringify(threadStore.toJSON()),
      ) as SubmittedReviewThread[];
      const restoredThreads = new SubmittedReviewThreadStore(threadJson);
      assert.deepEqual(
        restoredThreads.list(),
        expectedThreads,
        `trial ${trial} thread list round-trip mismatch`,
      );
      for (const th of expectedThreads) {
        assert.deepEqual(restoredThreads.get(th.id), th);
      }
    }
  });
});
