import * as assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  Poller,
  QuestionNotifier,
  ReviewCommentStore,
  formatDiagnosticMessage,
  formatReviewComments,
  formatSelectionMessage,
  formatStatusBar,
  formatTooltip,
  markdownFence,
} from "../formatting.js";
import type { MatchResult } from "../matching.js";
import type { BoardSession, OpenQuestion } from "../socket.js";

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

function matched(name: string, overrides: Partial<BoardSession> = {}): MatchResult {
  return { kind: "matched", name, session: makeSession(overrides), candidates: [name] };
}

function makeQuestion(overrides: Partial<OpenQuestion> = {}): OpenQuestion {
  return {
    id: "q1",
    session: "alpha",
    ts: "2026-12-16 01:00 UTC",
    multi: false,
    question: "Proceed?",
    options: ["Yes", "No"],
    ...overrides,
  };
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

describe("D3: formatStatusBar and formatTooltip", () => {
  it("D3: formats offline error state above all other states", () => {
    assert.equal(
      formatStatusBar(matched("alpha"), [makeQuestion()], new Error("socket down")),
      "$(debug-disconnect) Flotilla offline",
    );
  });

  it("D3: formats matched session states in exact spec priority order", () => {
    const qAlpha1 = makeQuestion({ id: "q1", session: "alpha" });
    const qAlpha2 = makeQuestion({ id: "q2", session: "alpha" });
    const qBeta = makeQuestion({ id: "q3", session: "beta" });
    const qForgotten = makeQuestion({ id: "q4", session: null });

    // 1. Open ask_user questions for matched session take highest priority.
    assert.equal(
      formatStatusBar(
        matched("alpha", { running: false, error: { text: "boom", ts: "t" } }),
        [qAlpha1, qAlpha2, qBeta, qForgotten],
        null,
      ),
      "$(bell-dot) alpha · 2 waiting",
    );

    // 2. waiting_input activity or attention includes "waiting".
    assert.equal(
      formatStatusBar(
        matched("alpha", { activity: { phase: "waiting_input" }, waking: true }),
        [qBeta],
        null,
      ),
      "$(bell-dot) alpha · waiting",
    );
    assert.equal(
      formatStatusBar(matched("alpha", { attention: ["waiting"] }), [], null),
      "$(bell-dot) alpha · waiting",
    );

    // 3. waking checked BEFORE !session.running.
    assert.equal(
      formatStatusBar(
        matched("alpha", { running: false, hibernated: true, waking: true, reloading: true }),
        [],
        null,
      ),
      "$(sync~spin) alpha · waking",
    );

    // 4. reloading checked BEFORE !session.running.
    assert.equal(
      formatStatusBar(
        matched("alpha", { running: false, hibernated: false, reloading: true }),
        [],
        null,
      ),
      "$(sync~spin) alpha · reloading",
    );

    // 5. sleeping (!running && hibernated).
    assert.equal(
      formatStatusBar(matched("alpha", { running: false, hibernated: true }), [], null),
      "$(debug-pause) alpha · sleeping",
    );

    // 6. stopped (!running).
    assert.equal(
      formatStatusBar(matched("alpha", { running: false, hibernated: false }), [], null),
      "$(debug-stop) alpha · stopped",
    );

    // 7. error (running with error != null).
    assert.equal(
      formatStatusBar(
        matched("alpha", { status: "busy", error: { text: "auth", ts: "t" } }),
        [],
        null,
      ),
      "$(error) alpha · error",
    );

    // 8. busy phases.
    assert.equal(
      formatStatusBar(matched("alpha", { status: "busy", activity: { phase: "typing" } }), [], null),
      "$(pulse) alpha · typing",
    );
    assert.equal(
      formatStatusBar(matched("alpha", { status: "busy", activity: { phase: "retrying" } }), [], null),
      "$(pulse) alpha · retrying",
    );
    assert.equal(
      formatStatusBar(
        matched("alpha", { status: "busy", activity: { phase: "tool", tool: "Bash" } }),
        [],
        null,
      ),
      "$(pulse) alpha · Bash",
    );
    assert.equal(
      formatStatusBar(
        matched("alpha", { status: "busy", activity: { phase: "tool", tool: null } }),
        [],
        null,
      ),
      "$(pulse) alpha · tool",
    );
    assert.equal(
      formatStatusBar(matched("alpha", { status: "busy", activity: { phase: "subagents" } }), [], null),
      "$(pulse) alpha · subagents",
    );
    assert.equal(
      formatStatusBar(matched("alpha", { status: "busy", activity: { phase: "model" } }), [], null),
      "$(pulse) alpha · thinking",
    );
    assert.equal(
      formatStatusBar(matched("alpha", { status: "busy", activity: null }), [], null),
      "$(pulse) alpha · busy",
    );

    // 9. idle.
    assert.equal(formatStatusBar(matched("alpha"), [], null), "$(check) alpha · idle");
  });

  it("D3: formats ambiguous and unmatched status bar labels, excluding forgotten questions", () => {
    const ambiguous: MatchResult = {
      kind: "ambiguous",
      name: null,
      session: null,
      candidates: ["alpha", "beta", "gamma"],
    };
    assert.equal(formatStatusBar(ambiguous, [], null), "$(question) Flotilla · 3 sessions");

    const none: MatchResult = { kind: "none", name: null, session: null, candidates: [] };
    const questions = [
      makeQuestion({ id: "q1", session: "alpha" }),
      makeQuestion({ id: "q2", session: "beta" }),
      makeQuestion({ id: "q3", session: null }),
    ];
    assert.equal(formatStatusBar(none, questions, null), "$(bell-dot) No session · 2 waiting");
    assert.equal(
      formatStatusBar(none, [makeQuestion({ id: "q3", session: null })], null),
      "$(circle-slash) No session",
    );
    assert.equal(formatStatusBar(none, [], null), "$(circle-slash) No session");
  });

  it("D3: formatTooltip includes name, driver/model, status, truncated summary, cost, context pct, and open question preview", () => {
    const longSummary = "  " + "x".repeat(250) + "  ";
    const m = matched("alpha", {
      driver: "claude",
      model: "claude-opus-4-6",
      status: "busy",
      activity: { phase: "tool", tool: "Bash", detail: "pytest tests/" },
      summary: longSummary,
      usage: { cost_usd: 1.234 },
      context: { used: 62000, window: 100000, pct: 62 },
    });
    const tip = formatTooltip(m, [makeQuestion({ id: "q7", session: "alpha", question: "Ship now?" })], null);
    assert.match(tip, /alpha/);
    assert.match(tip, /claude/);
    assert.match(tip, /claude-opus-4-6/);
    assert.match(tip, /\$1\.23/);
    assert.match(tip, /62%/);
    assert.match(tip, /Ship now\?/);
    // Truncated summary must include ellipsis and not include the full 250-char run.
    assert.ok(tip.includes("…"));
    assert.equal(tip.includes("x".repeat(201)), false);
  });
});

describe("D3: Poller", () => {
  it("D3: clamps interval >= 1000ms, pauses on blur, and triggers immediate poll on refocus", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
    let ticks = 0;
    const poller = new Poller(() => {
      ticks += 1;
    }, 200); // clamped to 1000ms

    poller.start();
    await flushMicrotasks();
    const initialTicks = ticks;

    // 999ms must not fire the next scheduled tick (proves clamp to >= 1000ms).
    t.mock.timers.tick(999);
    await flushMicrotasks();
    assert.equal(ticks, initialTicks);

    // At 1000ms the tick fires.
    t.mock.timers.tick(1);
    await flushMicrotasks();
    assert.equal(ticks, initialTicks + 1);

    // Blurring stops further ticks.
    poller.setFocused(false);
    const afterBlur = ticks;
    t.mock.timers.tick(10_000);
    await flushMicrotasks();
    assert.equal(ticks, afterBlur);

    // Refocusing triggers an immediate poll and resumes periodic polling.
    poller.setFocused(true);
    await flushMicrotasks();
    assert.equal(ticks, afterBlur + 1);

    t.mock.timers.tick(1000);
    await flushMicrotasks();
    assert.equal(ticks, afterBlur + 2);

    poller.stop();
    const afterStop = ticks;
    t.mock.timers.tick(10_000);
    await flushMicrotasks();
    assert.equal(ticks, afterStop);
  });
});

describe("D4: markdownFence, formatSelectionMessage, and formatDiagnosticMessage", () => {
  it("D4: markdownFence returns at least 3 backticks and strictly more than longest run in code", () => {
    assert.equal(markdownFence("const x = 1;"), "```");
    assert.equal(markdownFence("a `b` c ``d``"), "```");
    assert.equal(markdownFence("```ts\nx\n```"), "````");
    assert.equal(markdownFence("`````"), "``````");
  });

  it("D4: formatSelectionMessage formats single-line with note, multi-line without note, and backtick-safe fence", () => {
    assert.equal(
      formatSelectionMessage({
        relPath: "src/a.ts",
        startLine: 12,
        endLine: 12,
        languageId: "typescript",
        code: "const x = 1;",
        note: "check type",
      }),
      ["`src/a.ts:L12`", "", "check type", "", "```typescript", "const x = 1;", "```"].join("\n"),
    );

    assert.equal(
      formatSelectionMessage({
        relPath: "src/a.ts",
        startLine: 10,
        endLine: 14,
        languageId: "typescript",
        code: "line1\nline2",
        note: "   \n  ",
      }),
      ["`src/a.ts:L10-L14`", "", "```typescript", "line1", "line2", "```"].join("\n"),
    );

    assert.equal(
      formatSelectionMessage({
        relPath: "README.md",
        startLine: 1,
        endLine: 3,
        languageId: "markdown",
        code: "```bash\necho hi\n```",
      }),
      ["`README.md:L1-L3`", "", "````markdown", "```bash", "echo hi", "```", "````"].join("\n"),
    );
  });

  it("D4: formatDiagnosticMessage formats header tags, multi-line quotes, context line numbers, and backtick fences", () => {
    const out = formatDiagnosticMessage({
      relPath: "flotilla/cli.py",
      line: 42,
      severity: "Error",
      source: "ruff",
      code: "F841",
      message: "Local variable unused",
      languageId: "python",
      startContextLine: 39,
      contextLines: ["l39", "l40", "l41", "l42", "l43", "l44", "l45"],
    });
    assert.equal(
      out,
      [
        "Diagnostic in `flotilla/cli.py:L42` (Error, ruff, F841):",
        "> Local variable unused",
        "",
        "```python",
        "39 | l39",
        "40 | l40",
        "41 | l41",
        "> 42 | l42",
        "43 | l43",
        "44 | l44",
        "45 | l45",
        "```",
      ].join("\n"),
    );

    const multiNoTags = formatDiagnosticMessage({
      relPath: "doc.md",
      line: 2,
      severity: "Warning",
      message: "First line\nSecond line",
      languageId: "markdown",
      startContextLine: 1,
      contextLines: ["```js", "bad()", "```"],
    });
    assert.equal(
      multiNoTags,
      [
        "Diagnostic in `doc.md:L2` (Warning):",
        "> First line",
        "> Second line",
        "",
        "````markdown",
        "1 | ```js",
        "> 2 | bad()",
        "3 | ```",
        "````",
      ].join("\n"),
    );
  });
});

describe("D5: ReviewCommentStore and formatReviewComments", () => {
  it("D5: ReviewCommentStore supports add, update, remove, clear, list, and count", () => {
    const store = new ReviewCommentStore();
    assert.equal(store.count(), 0);
    assert.deepEqual(store.list(), []);

    const c1 = store.add({
      filePath: "/w/app/a.py",
      startLine: 3,
      endLine: 3,
      body: "rename helper",
    });
    const c2 = store.add({
      filePath: "/w/app/b.py",
      startLine: 10,
      endLine: 12,
      body: "handle empty input",
      languageId: "python",
      codeSnippet: "if not items:\n    return",
    });
    assert.notEqual(c1.id, c2.id);
    assert.equal(store.count(), 2);

    const updated = store.update(c1.id, "rename helper cleanly");
    assert.equal(updated?.body, "rename helper cleanly");
    assert.equal(store.update("nonexistent", "x"), null);

    assert.equal(store.remove(c1.id), true);
    assert.equal(store.remove(c1.id), false);
    assert.equal(store.count(), 1);
    assert.deepEqual(
      store.list().map((c) => c.id),
      [c2.id],
    );

    store.clear();
    assert.equal(store.count(), 0);
    assert.deepEqual(store.list(), []);
  });

  it("D5: formatReviewComments returns null for empty list, groups by sorted relative path, sorts by line, and indents continuations/snippets", () => {
    assert.equal(formatReviewComments([], "/w/app"), null);

    const formatted = formatReviewComments(
      [
        {
          id: "2",
          filePath: "/w/app/b.py",
          startLine: 10,
          endLine: 12,
          body: "handle empty input",
          languageId: "python",
          codeSnippet: "if not items:\n    return",
        },
        {
          id: "1",
          filePath: "/w/app/a.py",
          startLine: 3,
          endLine: 3,
          body: "rename helper",
        },
      ],
      "/w/app",
    );

    assert.equal(
      formatted,
      [
        "Review comments (2):",
        "",
        "### `a.py`",
        "- **L3**: rename helper",
        "",
        "### `b.py`",
        "- **L10-L12**: handle empty input",
        "  ```python",
        "  if not items:",
        "      return",
        "  ```",
      ].join("\n"),
    );

    const multiLineBody = formatReviewComments(
      [
        {
          id: "b",
          filePath: "/w/app/x.ts",
          startLine: 5,
          endLine: 5,
          body: "second at L5",
        },
        {
          id: "a",
          filePath: "/w/app/x.ts",
          startLine: 5,
          endLine: 5,
          body: "first at L5\nwith extra detail",
          languageId: "markdown",
          codeSnippet: "```ts\n1\n```",
        },
      ],
      "/w/app",
    );
    // Preserves insertion order for identical (startLine, endLine) and indents multiline body + 4-backtick fence.
    assert.equal(
      multiLineBody,
      [
        "Review comments (2):",
        "",
        "### `x.ts`",
        "- **L5**: second at L5",
        "- **L5**: first at L5",
        "  with extra detail",
        "  ````markdown",
        "  ```ts",
        "  1",
        "  ```",
        "  ````",
      ].join("\n"),
    );
  });

  it("D5: formatReviewComments formats whole-file and directory comments without line prefix, before line comments, and with trailing slash on directories", () => {
    const store = new ReviewCommentStore();
    const dirComment = store.add({
      filePath: "/w/app/src/utils",
      startLine: null,
      endLine: null,
      body: "split helpers by domain\nkeep public index small",
      isDirectory: true,
    });
    assert.equal(dirComment.startLine, null);
    assert.equal(dirComment.endLine, null);
    assert.equal(dirComment.isDirectory, true);

    const formatted = formatReviewComments(
      [
        {
          id: "line1",
          filePath: "/w/app/src/app.ts",
          startLine: 4,
          endLine: 4,
          body: "avoid mutation here",
        },
        {
          id: "file1",
          filePath: "/w/app/src/app.ts",
          startLine: null,
          endLine: null,
          body: "overall file structure looks clean",
        },
        {
          id: "file2",
          filePath: "/w/app/src/app.ts",
          startLine: null,
          endLine: null,
          body: "add top-level module doc\nexplain lifecycle",
        },
        {
          id: "line2",
          filePath: "/w/app/src/app.ts",
          startLine: 10,
          endLine: 12,
          body: "extract guard",
        },
        dirComment,
      ],
      "/w/app",
    );

    assert.equal(
      formatted,
      [
        "Review comments (5):",
        "",
        "### `src/app.ts`",
        "- overall file structure looks clean",
        "- add top-level module doc",
        "  explain lifecycle",
        "- **L4**: avoid mutation here",
        "- **L10-L12**: extract guard",
        "",
        "### `src/utils/`",
        "- split helpers by domain",
        "  keep public index small",
      ].join("\n"),
    );
  });
});

describe("D6: QuestionNotifier", () => {
  it("D6: respects off/matched/all modes, ignores forgotten questions, and deduplicates seen ids", () => {
    const notifier = new QuestionNotifier();
    const qAlpha = makeQuestion({ id: "q1", session: "alpha" });
    const qBeta = makeQuestion({ id: "q2", session: "beta" });
    const qForgotten = makeQuestion({ id: "q3", session: null });
    const all = [qAlpha, qBeta, qForgotten];

    // "off" returns nothing.
    assert.deepEqual(notifier.check(all, "alpha", "off"), []);

    // "matched" returns unseen questions for matched session only, ignoring forgotten.
    assert.deepEqual(notifier.check(all, "alpha", "matched"), [qAlpha]);
    // Subsequent poll does not repeat q1.
    assert.deepEqual(notifier.check(all, "alpha", "matched"), []);

    // Switching to "all" returns unseen non-forgotten q2, does not repeat q1, and ignores q3.
    assert.deepEqual(notifier.check(all, "alpha", "all"), [qBeta]);
    assert.deepEqual(notifier.check(all, "alpha", "all"), []);

    // Matched with null session returns nothing.
    const qNew = makeQuestion({ id: "q4", session: "gamma" });
    assert.deepEqual(notifier.check([qNew], null, "matched"), []);
    assert.deepEqual(notifier.check([qNew], "gamma", "matched"), [qNew]);
  });
});
