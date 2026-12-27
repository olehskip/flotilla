import * as assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, it } from "node:test";

import {
  BASE_URI_SCHEME,
  MULTI_DIFF_URI_SCHEME,
  ViewedFilesStore,
  buildBaseUriComponents,
  buildMultiDiffSourceUriComponents,
  checkReviewRoundAncestry,
  countTextLines,
  discoverRepos,
  execGit,
  fingerprintContent,
  formatFileDescription,
  formatReviewDescription,
  formatReviewScope,
  listBranches,
  loadBaseFileContent,
  loadBranchReview,
  mergeChangedFiles,
  parseBaseUriQuery,
  parseNameStatus,
  parseNullSeparatedPaths,
  parseNumstat,
  resolveDefaultBaseBranch,
  resolveRepoRoot,
} from "../branchReview.js";
import type { GitExec, NameStatusEntry, NumstatEntry } from "../branchReview.js";
import { formatReviewComments } from "../formatting.js";
import {
  commonDependency,
  comparisonPath,
  dependencyPath,
  divergentReviewFixture,
} from "./diffModeFixture.js";

const tempDirs: string[] = [];

function makeTempDir(prefix = "flotilla-br-test-"): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("D1: pure git parsers, line counting, fingerprinting, and merging", () => {
  it("D1: parseNameStatus handles empty output, all statuses, renames/copies with spaces, and incomplete trailing records", () => {
    assert.deepEqual(parseNameStatus(""), []);

    const sample =
      "A\x00added.txt\x00" +
      "M\x00keep.txt\x00" +
      "D\x00del.txt\x00" +
      "R083\x00old name.txt\x00new name.txt\x00" +
      "C100\x00src.txt\x00copy.txt\x00" +
      "T\x00link.txt\x00";
    const parsed = parseNameStatus(sample);
    assert.deepEqual(parsed, [
      { status: "A", relPath: "added.txt" },
      { status: "M", relPath: "keep.txt" },
      { status: "D", relPath: "del.txt" },
      { status: "R", relPath: "new name.txt", oldPath: "old name.txt" },
      { status: "A", relPath: "copy.txt" },
      { status: "M", relPath: "link.txt" },
    ]);
    assert.equal("oldPath" in parsed[0], false);
    assert.equal("oldPath" in parsed[1], false);
    assert.equal("oldPath" in parsed[2], false);
    assert.equal("oldPath" in parsed[4], false);
    assert.equal("oldPath" in parsed[5], false);

    // Incomplete trailing records are skipped without throwing.
    assert.deepEqual(parseNameStatus("R100\x00only-old.txt\x00"), []);
    assert.deepEqual(parseNameStatus("M\x00"), []);
    assert.deepEqual(parseNameStatus("M\x00good.txt\x00R100\x00only-old.txt\x00"), [
      { status: "M", relPath: "good.txt" },
    ]);
    assert.deepEqual(parseNameStatus("A\x00ok.txt\x00C095\x00only-src.txt\x00"), [
      { status: "A", relPath: "ok.txt" },
    ]);
    assert.deepEqual(parseNameStatus("A\x00ok.txt\x00D"), [{ status: "A", relPath: "ok.txt" }]);
  });

  it("D1: parseNumstat handles empty output, text, binary, deletions, and NUL-delimited renames", () => {
    const empty = parseNumstat("");
    assert.equal(empty.size, 0);

    const sample =
      "2\t0\tadded.txt\x00" +
      "-\t-\tbin.dat\x00" +
      "0\t1\tdel.txt\x00" +
      "1\t0\t\x00old name.txt\x00new name.txt\x00";
    const map = parseNumstat(sample);
    assert.equal(map.size, 4);
    assert.deepEqual(map.get("added.txt"), { added: 2, removed: 0 });
    assert.deepEqual(map.get("bin.dat"), { added: null, removed: null });
    assert.deepEqual(map.get("del.txt"), { added: 0, removed: 1 });
    assert.deepEqual(map.get("new name.txt"), { added: 1, removed: 0 });

    // Binary rename and trailing incomplete rename record.
    const binRename = parseNumstat(
      "-\t-\t\x00old.png\x00new.png\x001\t0\t\x00truncated-old.txt\x00",
    );
    assert.equal(binRename.size, 1);
    assert.deepEqual(binRename.get("new.png"), { added: null, removed: null });
  });

  it("D1: parseNullSeparatedPaths handles empty string and paths with spaces", () => {
    assert.deepEqual(parseNullSeparatedPaths(""), []);
    assert.deepEqual(parseNullSeparatedPaths("a.txt\x00dir/b c.txt\x00"), [
      "a.txt",
      "dir/b c.txt",
    ]);
  });

  it("D1: fingerprintContent returns deleted for null and exact SHA-256 hex for empty/text/buffer", () => {
    assert.equal(fingerprintContent(null), "deleted");
    assert.equal(
      fingerprintContent(""),
      "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    );
    assert.equal(
      fingerprintContent(Buffer.alloc(0)),
      "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    );
    assert.equal(
      fingerprintContent("hello\n"),
      "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
    );
    assert.equal(
      fingerprintContent(Buffer.from("hello\n")),
      "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
    );
  });

  it("D1: countTextLines counts empty, trailing-newline, no-trailing-newline, and binary buffers", () => {
    assert.deepEqual(countTextLines(Buffer.alloc(0)), { added: 0, removed: 0 });
    assert.deepEqual(countTextLines(Buffer.from("a\nb\n")), { added: 2, removed: 0 });
    assert.deepEqual(countTextLines(Buffer.from("a\nb")), { added: 2, removed: 0 });
    assert.deepEqual(countTextLines(Buffer.from("single")), { added: 1, removed: 0 });
    assert.deepEqual(countTextLines(Buffer.from("\n")), { added: 1, removed: 0 });
    assert.deepEqual(countTextLines(Buffer.from([0x61, 0x00, 0x62])), {
      added: null,
      removed: null,
    });
  });

  it("D1: mergeChangedFiles merges tracked and untracked, deduplicates overlaps, enforces deleted fingerprint, preserves binary/default stats, omits unused oldPath, and sorts by code-unit order", () => {
    const nameStatus: NameStatusEntry[] = [
      { status: "M", relPath: "a.ts" },
      { status: "D", relPath: "B.ts" },
      { status: "R", relPath: "renamed.ts", oldPath: "orig.ts" },
      { status: "A", relPath: "img.bin" },
    ];
    const numstat = new Map<string, NumstatEntry>([
      ["a.ts", { added: 5, removed: 2 }],
      ["img.bin", { added: null, removed: null }],
      // Deliberately omit "B.ts" and "renamed.ts" to verify { added: 0, removed: 0 } default.
    ]);
    const untrackedPaths = ["a.ts", "A.ts", "untracked.bin"];
    const fingerprints = new Map<string, string>([
      ["a.ts", "fp-a"],
      ["B.ts", "should-be-ignored-for-deleted"],
      ["renamed.ts", "fp-r"],
      ["img.bin", "fp-img"],
      ["A.ts", "fp-cap-a"],
      ["untracked.bin", "fp-ub"],
    ]);
    const untrackedStats = new Map<string, NumstatEntry>([
      ["A.ts", { added: 3, removed: 0 }],
      ["untracked.bin", { added: null, removed: null }],
    ]);

    const merged = mergeChangedFiles(
      nameStatus,
      numstat,
      untrackedPaths,
      fingerprints,
      untrackedStats,
    );

    // Code-unit order places uppercase "A.ts" and "B.ts" before lowercase "a.ts".
    assert.deepEqual(merged, [
      {
        relPath: "A.ts",
        status: "U",
        added: 3,
        removed: 0,
        fingerprint: "fp-cap-a",
      },
      {
        relPath: "B.ts",
        status: "D",
        added: 0,
        removed: 0,
        fingerprint: "deleted",
      },
      {
        relPath: "a.ts",
        status: "M",
        added: 5,
        removed: 2,
        fingerprint: "fp-a",
      },
      {
        relPath: "img.bin",
        status: "A",
        added: null,
        removed: null,
        fingerprint: "fp-img",
      },
      {
        relPath: "renamed.ts",
        oldPath: "orig.ts",
        status: "R",
        added: 0,
        removed: 0,
        fingerprint: "fp-r",
      },
      {
        relPath: "untracked.bin",
        status: "U",
        added: null,
        removed: null,
        fingerprint: "fp-ub",
      },
    ]);

    for (const entry of merged) {
      if (entry.status === "R") {
        assert.equal(entry.oldPath, "orig.ts");
      } else {
        assert.equal("oldPath" in entry, false, `unexpected oldPath on ${entry.relPath}`);
      }
    }
  });
});

describe("D2: ViewedFilesStore persistence and automatic invalidation", () => {
  it("D2: constructor validates entries and defaults cleanly on undefined", () => {
    const empty = new ViewedFilesStore(undefined);
    assert.deepEqual(empty.toJSON(), {});

    const store = new ViewedFilesStore({
      "a.ts": "fp1",
      bad: 42 as unknown as string,
      nil: null as unknown as string,
    });
    assert.deepEqual(store.toJSON(), { "a.ts": "fp1" });
    assert.equal(store.isViewed("a.ts", "fp1"), true);
    assert.equal(store.isViewed("a.ts", "fp2"), false);
    assert.equal(store.isViewed("a.ts", ""), false);
    assert.equal(store.isViewed("bad", "42"), false);
  });

  it("D2: invalidates only modified files while keeping untouched files viewed and handles deleted/recreated files", () => {
    const store = new ViewedFilesStore();
    store.markViewed("a.ts", "fp1");
    store.markViewed("b.ts", "fp2");
    store.markViewed("old.ts", "deleted");

    assert.equal(store.isViewed("a.ts", "fp1-edited"), false);
    assert.equal(store.isViewed("b.ts", "fp2"), true);
    assert.equal(
      store.countViewed([
        { relPath: "a.ts", fingerprint: "fp1-edited" },
        { relPath: "b.ts", fingerprint: "fp2" },
      ]),
      1,
    );

    assert.equal(store.isViewed("old.ts", "deleted"), true);
    assert.equal(store.isViewed("old.ts", fingerprintContent("recreated\n")), false);
  });

  it("D2: setViewed, unmarkViewed, clear, and immutable toJSON round-trip", () => {
    const store = new ViewedFilesStore();
    store.setViewed("a.ts", "fp1", true);
    store.setViewed("b.ts", "fp2", true);
    assert.equal(store.isViewed("a.ts", "fp1"), true);
    assert.equal(store.isViewed("b.ts", "fp2"), true);

    store.setViewed("b.ts", "fp2", false);
    assert.equal(store.isViewed("b.ts", "fp2"), false);

    store.markViewed("c.ts", "fp3");
    store.unmarkViewed("c.ts");
    assert.equal(store.isViewed("c.ts", "fp3"), false);

    const snapshot: Record<string, string> = store.toJSON();
    assert.deepEqual<Record<string, string>>(snapshot, { "a.ts": "fp1" });
    // Mutating returned object does not mutate internal state.
    snapshot["a.ts"] = "mutated";
    snapshot["injected.ts"] = "fpX";
    assert.equal(store.isViewed("a.ts", "fp1"), true);
    assert.equal(store.isViewed("injected.ts", "fpX"), false);

    const restored = new ViewedFilesStore(store.toJSON());
    assert.deepEqual(restored.toJSON(), { "a.ts": "fp1" });
    assert.equal(restored.isViewed("a.ts", "fp1"), true);

    store.clear();
    assert.deepEqual(store.toJSON(), {});
    assert.equal(store.isViewed("a.ts", "fp1"), false);
  });
});

describe("D3: git resolution, branch listing, and loadBranchReview", () => {
  it("D3: resolveRepoRoot trims stdout and returns null on non-zero exit", async () => {
    const calls: { args: readonly string[]; cwd: string }[] = [];
    const okExec: GitExec = async (args, cwd) => {
      calls.push({ args, cwd });
      return "/repo/root\n";
    };
    assert.equal(await resolveRepoRoot("/repo/root/sub", okExec), "/repo/root");
    assert.deepEqual(calls, [{ args: ["rev-parse", "--show-toplevel"], cwd: "/repo/root/sub" }]);

    const failExec: GitExec = async () => {
      throw new Error("not a git repository");
    };
    assert.equal(await resolveRepoRoot("/tmp", failExec), null);
  });

  it("D3: resolveDefaultBaseBranch probes main, master, origin/main, origin/master in exact order and falls back to HEAD", async () => {
    const branchNames = (calls: string[][]) => [...new Set(calls.map((args) =>
      args[3].replace(/^refs\/(?:heads|remotes)\//, "").replace(/\^\{commit\}$/, ""),
    ))];
    const probed1: string[][] = [];
    const execOriginMain: GitExec = async (args) => {
      probed1.push([...args]);
      if (args[3] === "origin/main^{commit}") {
        return "deadbeef\n";
      }
      throw new Error("missing ref");
    };
    assert.equal(await resolveDefaultBaseBranch("/repo", execOriginMain), "origin/main");
    assert.deepEqual(branchNames(probed1), ["main", "master", "origin/main"]);

    const probed2: string[][] = [];
    const execNone: GitExec = async (args) => {
      probed2.push([...args]);
      throw new Error("missing ref");
    };
    assert.equal(await resolveDefaultBaseBranch("/repo", execNone), "HEAD");
    assert.deepEqual(branchNames(probed2), ["main", "master", "origin/main", "origin/master"]);
  });

  it("D3: listBranches filters empty lines, HEAD, and remote symbolic HEAD refs (without leaking remote names) and deduplicates preserving local-first order", async () => {
    const calls: string[][] = [];
    const exec: GitExec = async (args) => {
      calls.push([...args]);
      return [
        "refs/heads/main\tmain\t",
        "refs/heads/feat/mr\tfeat/mr\t",
        "refs/heads/topic/HEAD\ttopic/HEAD\t",
        "",
        "HEAD\tHEAD\t",
        "refs/heads/main\tmain\t",
        "refs/remotes/origin/HEAD\torigin\trefs/remotes/origin/main",
        "refs/remotes/origin/HEAD\torigin/HEAD\trefs/remotes/origin/main",
        "refs/remotes/origin/main\torigin/main\t",
        "refs/remotes/origin/feat/mr\torigin/feat/mr\t",
        "refs/remotes/origin/topic/HEAD\torigin/topic/HEAD\t",
        "refs/remotes/upstream/HEAD\tupstream\trefs/remotes/upstream/main",
        "refs/remotes/origin/main\torigin/main\t",
        "",
      ].join("\n");
    };
    const branches = await listBranches("/repo", exec);
    assert.deepEqual(calls, [
      ["for-each-ref", "--format=%(refname)\t%(refname:short)\t%(symref)", "refs/heads", "refs/remotes"],
    ]);
    assert.deepEqual(branches, [
      "main",
      "feat/mr",
      "topic/HEAD",
      "origin/main",
      "origin/feat/mr",
      "origin/topic/HEAD",
    ]);
  });

  it("D3: loadBranchReview returns null outside a Git repo", async () => {
    const exec: GitExec = async () => {
      throw new Error("not a git repo");
    };
    assert.equal(await loadBranchReview("/not/a/repo", null, exec), null);
  });

  it("D3: loadBranchReview handles unborn repository without throwing and lists untracked files", async () => {
    const repoRoot = makeTempDir();
    fs.writeFileSync(path.join(repoRoot, "draft.txt"), "line1\nline2\n");

    const execWithSymbolicRef: GitExec = async (args) => {
      if (args[0] === "rev-parse" && args[1] === "--show-toplevel") {
        return `${repoRoot}\n`;
      }
      if (args[0] === "rev-parse" && args.includes("HEAD^{commit}")) {
        throw new Error("unborn HEAD");
      }
      if (args[0] === "symbolic-ref" && args[1] === "--short" && args[2] === "HEAD") {
        return "main\n";
      }
      if (args[0] === "ls-files") {
        assert.deepEqual(args, ["ls-files", "--others", "--exclude-standard", "-z"]);
        return "draft.txt\x00";
      }
      throw new Error(`unexpected git args: ${args.join(" ")}`);
    };

    const snap = await loadBranchReview(repoRoot, "main", execWithSymbolicRef);
    assert.deepEqual(snap, {
      repoRoot,
      branch: "main",
      baseBranch: "HEAD",
      diffMode: "tips",
      baseCommit: null,
      leftCommit: null,
      headCommit: null,
      targetBranch: null,
      targetCommit: null,
      files: [
        {
          relPath: "draft.txt",
          status: "U",
          added: 2,
          removed: 0,
          fingerprint: fingerprintContent("line1\nline2\n"),
        },
      ],
    });

    const unbornMergeBase = await loadBranchReview(repoRoot, "main", execWithSymbolicRef, null, "mergeBase");
    assert.deepEqual(unbornMergeBase, { ...snap, diffMode: "mergeBase" });

    // When symbolic-ref also fails, branch falls back to "HEAD".
    const execFallbackHead: GitExec = async (args) => {
      if (args[0] === "rev-parse" && args[1] === "--show-toplevel") {
        return `${repoRoot}\n`;
      }
      if (args[0] === "ls-files") {
        return "";
      }
      throw new Error("unborn");
    };
    const snap2 = await loadBranchReview(repoRoot, undefined, execFallbackHead);
    assert.deepEqual(snap2, {
      repoRoot,
      branch: "HEAD",
      baseBranch: "HEAD",
      diffMode: "tips",
      baseCommit: null,
      leftCommit: null,
      headCommit: null,
      targetBranch: null,
      targetCommit: null,
      files: [],
    });
  });

  it("D3: loadBranchReview resolves configuredBase, falls back when deleted, handles HEAD/orphan merge-base, and handles ENOENT/EISDIR working-tree reads", async () => {
    const repoRoot = makeTempDir();
    fs.mkdirSync(path.join(repoRoot, "submod"));
    fs.writeFileSync(path.join(repoRoot, "mod.ts"), "export const x = 1;\n");
    fs.writeFileSync(path.join(repoRoot, "untracked.txt"), "u1\nu2\n");
    // Deliberately do NOT create "vanished.ts" (ENOENT) or "deleted.ts" (status D).

    const seenDiffArgs: string[][] = [];
    const makeExec = (opts: {
      validRefs: Set<string>;
      mergeBaseOutput?: string | Error;
      headSha: string;
      branchName: string;
    }): GitExec => {
      return async (args) => {
        if (args[0] === "rev-parse" && args[1] === "--show-toplevel") {
          return `${repoRoot}\n`;
        }
        if (args[0] === "rev-parse" && args.includes("HEAD^{commit}")) {
          return `${opts.headSha}\n`;
        }
        if (args[0] === "rev-parse" && args[1] === "--verify" && args[2] === "--quiet") {
          const ref = args[3].replace(/\^\{commit\}$/, "");
          if (opts.validRefs.has(ref)) {
            return "1111111111111111111111111111111111111111\n";
          }
          throw new Error(`missing ref ${ref}`);
        }
        if (
          (args[0] === "symbolic-ref" && args[1] === "--short" && args[2] === "HEAD") ||
          (args[0] === "rev-parse" && args[1] === "--abbrev-ref" && args[2] === "HEAD")
        ) {
          return `${opts.branchName}\n`;
        }
        if (args[0] === "rev-parse" && args[1] === "HEAD" && args.length === 2) {
          return `${opts.headSha}\n`;
        }
        if (args[0] === "merge-base") {
          if (opts.mergeBaseOutput instanceof Error) {
            throw opts.mergeBaseOutput;
          }
          return `${opts.mergeBaseOutput ?? "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}\n`;
        }
        if (args[0] === "diff") {
          seenDiffArgs.push([...args]);
          if (args.includes("--name-status")) {
            return (
              "M\x00mod.ts\x00" +
              "M\x00vanished.ts\x00" +
              "M\x00submod\x00" +
              "D\x00deleted.ts\x00"
            );
          }
          if (args.includes("--numstat")) {
            return (
              "1\t0\tmod.ts\x00" +
              "2\t1\tvanished.ts\x00" +
              "1\t1\tsubmod\x00" +
              "0\t3\tdeleted.ts\x00"
            );
          }
        }
        if (args[0] === "ls-files") {
          assert.deepEqual(args, ["ls-files", "--others", "--exclude-standard", "-z"]);
          return "untracked.txt\x00";
        }
        throw new Error(`unexpected git args: ${args.join(" ")}`);
      };
    };

    // 1. Deleted configuredBase falls back to resolveDefaultBaseBranch ("master").
    const snap1 = await loadBranchReview(
      repoRoot,
      "deleted-branch",
      makeExec({
        validRefs: new Set(["master"]),
        mergeBaseOutput: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        headSha: "cccccccccccccccccccccccccccccccccccccccc",
        branchName: "feat",
      }),
      null,
      "mergeBase",
    );
    assert.deepEqual(snap1, {
      repoRoot,
      branch: "feat",
      baseBranch: "master",
      diffMode: "mergeBase",
      baseCommit: "1111111111111111111111111111111111111111",
      leftCommit: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      headCommit: "cccccccccccccccccccccccccccccccccccccccc",
      targetBranch: null,
      targetCommit: null,
      files: [
        {
          relPath: "deleted.ts",
          status: "D",
          added: 0,
          removed: 3,
          fingerprint: "deleted",
        },
        {
          relPath: "mod.ts",
          status: "M",
          added: 1,
          removed: 0,
          fingerprint: fingerprintContent("export const x = 1;\n"),
        },
        {
          relPath: "submod",
          status: "M",
          added: 1,
          removed: 1,
          fingerprint: fingerprintContent(Buffer.alloc(0)),
        },
        {
          relPath: "untracked.txt",
          status: "U",
          added: 2,
          removed: 0,
          fingerprint: fingerprintContent("u1\nu2\n"),
        },
        {
          relPath: "vanished.ts",
          status: "M",
          added: 2,
          removed: 1,
          fingerprint: "deleted",
        },
      ],
    });
    assert.deepEqual(seenDiffArgs, [
      ["diff", "-M", "--name-status", "-z", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],
      ["diff", "-M", "--numstat", "-z", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],
    ]);

    // 2. configuredBase === "HEAD" resolves mergeBase via git rev-parse HEAD.
    const snapHead = await loadBranchReview(
      repoRoot,
      "HEAD",
      makeExec({
        validRefs: new Set(["main"]),
        mergeBaseOutput: new Error("merge-base should not be needed for HEAD"),
        headSha: "dddddddddddddddddddddddddddddddddddddddd",
        branchName: "feat",
      }),
    );
    assert.equal(snapHead?.baseBranch, "HEAD");
    assert.equal(snapHead?.leftCommit, "dddddddddddddddddddddddddddddddddddddddd");

    // 3. Orphan branch (merge-base fails) falls back to git rev-parse HEAD.
    const snapOrphan = await loadBranchReview(
      repoRoot,
      "orphan-base",
      makeExec({
        validRefs: new Set(["orphan-base"]),
        mergeBaseOutput: new Error("no common ancestor"),
        headSha: "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        branchName: "orphan-head",
      }),
      null,
      "mergeBase",
    );
    assert.equal(snapOrphan?.baseBranch, "orphan-base");
    assert.equal(snapOrphan?.leftCommit, "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee");
  });

  it("D3: loadBranchReview fingerprints broken and directory symlinks by target so retargeting invalidates ViewedFilesStore", async () => {
    const repoRoot = makeTempDir();
    fs.mkdirSync(path.join(repoRoot, "dir-a"));
    fs.mkdirSync(path.join(repoRoot, "dir-b"));
    fs.writeFileSync(path.join(repoRoot, "regular.txt"), "unchanged\n");
    const brokenLink = path.join(repoRoot, "broken-link");
    const dirLink = path.join(repoRoot, "dir-link");
    fs.symlinkSync("missing-target-a", brokenLink);
    fs.symlinkSync("dir-a", dirLink);

    const exec: GitExec = async (args) => {
      if (args[0] === "rev-parse" && args[1] === "--show-toplevel") {
        return `${repoRoot}\n`;
      }
      if (args[0] === "rev-parse" && args.includes("HEAD^{commit}")) {
        return "1111111111111111111111111111111111111111\n";
      }
      if (args[0] === "rev-parse" && args[1] === "--verify" && args[2] === "--quiet") {
        return "2222222222222222222222222222222222222222\n";
      }
      if (
        (args[0] === "symbolic-ref" && args[1] === "--short" && args[2] === "HEAD") ||
        (args[0] === "rev-parse" && args[1] === "--abbrev-ref" && args[2] === "HEAD")
      ) {
        return "feat\n";
      }
      if (args[0] === "merge-base") {
        return "3333333333333333333333333333333333333333\n";
      }
      if (args[0] === "diff" && args.includes("--name-status")) {
        return "M\x00broken-link\x00M\x00dir-link\x00M\x00regular.txt\x00";
      }
      if (args[0] === "diff" && args.includes("--numstat")) {
        return "1\t1\tbroken-link\x001\t1\tdir-link\x001\t0\tregular.txt\x00";
      }
      if (args[0] === "ls-files") {
        return "";
      }
      throw new Error(`unexpected git args: ${args.join(" ")}`);
    };

    const snap1 = await loadBranchReview(repoRoot, "main", exec);
    assert.ok(snap1);
    const byPath1 = new Map(snap1.files.map((f) => [f.relPath, f]));
    const broken1 = byPath1.get("broken-link")!;
    const dir1 = byPath1.get("dir-link")!;
    const reg1 = byPath1.get("regular.txt")!;

    assert.equal(broken1.fingerprint, fingerprintContent("symlink:missing-target-a"));
    assert.equal(dir1.fingerprint, fingerprintContent("symlink:dir-a"));
    assert.notEqual(broken1.fingerprint, "deleted");
    assert.notEqual(broken1.fingerprint, fingerprintContent(""));
    assert.notEqual(dir1.fingerprint, "deleted");
    assert.notEqual(dir1.fingerprint, fingerprintContent(""));

    const store = new ViewedFilesStore();
    store.markViewed(broken1.relPath, broken1.fingerprint);
    store.markViewed(dir1.relPath, dir1.fingerprint);
    store.markViewed(reg1.relPath, reg1.fingerprint);
    assert.equal(store.countViewed(snap1.files), 3);

    // Retarget both symlinks and reload.
    fs.unlinkSync(brokenLink);
    fs.symlinkSync("missing-target-b", brokenLink);
    fs.unlinkSync(dirLink);
    fs.symlinkSync("dir-b", dirLink);

    const snap2 = await loadBranchReview(repoRoot, "main", exec);
    assert.ok(snap2);
    const byPath2 = new Map(snap2.files.map((f) => [f.relPath, f]));
    const broken2 = byPath2.get("broken-link")!;
    const dir2 = byPath2.get("dir-link")!;
    const reg2 = byPath2.get("regular.txt")!;

    assert.equal(broken2.fingerprint, fingerprintContent("symlink:missing-target-b"));
    assert.equal(dir2.fingerprint, fingerprintContent("symlink:dir-b"));
    assert.notEqual(broken2.fingerprint, broken1.fingerprint);
    assert.notEqual(dir2.fingerprint, dir1.fingerprint);

    // Both retargeted symlinks are invalidated in ViewedFilesStore while regular.txt remains viewed.
    assert.equal(store.isViewed(broken2.relPath, broken2.fingerprint), false);
    assert.equal(store.isViewed(dir2.relPath, dir2.fingerprint), false);
    assert.equal(store.isViewed(reg2.relPath, reg2.fingerprint), true);
    assert.equal(store.countViewed(snap2.files), 1);
  });

  it("D3: execGit passes arguments verbatim via execFile without shell interpolation", async () => {
    const dir = makeTempDir();
    execFileSync("git", ["init", "-b", "main"], { cwd: dir });
    const marker = path.join(dir, "should-not-exist");
    await assert.rejects(() =>
      execGit(["rev-parse", "--verify", `$(touch ${marker})`], dir),
    );
    assert.equal(fs.existsSync(marker), false);
    const top = (await execGit(["rev-parse", "--show-toplevel"], dir)).trim();
    assert.equal(fs.realpathSync(top), fs.realpathSync(dir));
  });
});

describe("D4: base-content virtual document URI helpers and loadBaseFileContent", () => {
  it("D4: buildBaseUriComponents and parseBaseUriQuery round-trip normal, special-char, empty, and invalid queries", () => {
    assert.equal(BASE_URI_SCHEME, "flotilla-base");

    const normal = buildBaseUriComponents({
      repoRoot: "/repo",
      ref: "abc123",
      relPath: "src/a.ts",
    });
    assert.equal(normal.scheme, "flotilla-base");
    assert.equal(normal.path, "/src/a.ts");
    assert.deepEqual(parseBaseUriQuery(normal.query), {
      repoRoot: "/repo",
      ref: "abc123",
      relPath: "src/a.ts",
      empty: false,
    });

    const special = buildBaseUriComponents({
      repoRoot: "/repo with spaces/a&b",
      ref: "abc123",
      relPath: "dir name/file=1&2.ts",
    });
    assert.equal(special.scheme, "flotilla-base");
    assert.equal(special.path, "/dir name/file=1&2.ts");
    assert.deepEqual(parseBaseUriQuery(special.query), {
      repoRoot: "/repo with spaces/a&b",
      ref: "abc123",
      relPath: "dir name/file=1&2.ts",
      empty: false,
    });

    const emptyComp = buildBaseUriComponents({
      repoRoot: "/repo",
      ref: "abc123",
      relPath: "src/new.ts",
      empty: true,
    });
    assert.deepEqual(emptyComp, {
      scheme: "flotilla-base",
      path: "/src/new.ts",
      query: "empty=1",
    });
    assert.deepEqual(parseBaseUriQuery("empty=1"), {
      repoRoot: "",
      ref: "",
      relPath: "",
      empty: true,
    });

    assert.equal(parseBaseUriQuery(""), null);
    assert.equal(parseBaseUriQuery("repo=/r&ref=abc"), null);
    assert.equal(parseBaseUriQuery("repo=/r&path=a.ts"), null);
    assert.equal(parseBaseUriQuery("ref=abc&path=a.ts"), null);
  });

  it("D4: loadBaseFileContent returns empty string without git for empty/invalid queries, runs git show, and returns empty string on error", async () => {
    let called = 0;
    const neverCall: GitExec = async () => {
      called += 1;
      return "unexpected";
    };
    assert.equal(await loadBaseFileContent("empty=1", neverCall), "");
    assert.equal(await loadBaseFileContent("", neverCall), "");
    assert.equal(await loadBaseFileContent("repo=/r&ref=abc", neverCall), "");
    assert.equal(called, 0);

    const calls: { args: readonly string[]; cwd: string }[] = [];
    const okExec: GitExec = async (args, cwd) => {
      calls.push({ args, cwd });
      return "const base = 1;\n";
    };
    const q = buildBaseUriComponents({
      repoRoot: "/repo",
      ref: "abc123",
      relPath: "src/a.ts",
    }).query;
    assert.equal(await loadBaseFileContent(q, okExec), "const base = 1;\n");
    assert.deepEqual(calls, [{ args: ["show", "abc123:src/a.ts"], cwd: "/repo" }]);

    const failExec: GitExec = async () => {
      throw new Error("fatal: path does not exist");
    };
    assert.equal(await loadBaseFileContent(q, failExec), "");
  });
});

describe("D5: formatReviewDescription and formatFileDescription", () => {
  it("D5: formatReviewDescription names the comparison mode and retains the Uncommitted label", () => {
    assert.equal(
      formatReviewDescription({ diffMode: "tips", baseBranch: "main", branch: "feat" }, 1, 3),
      "main ↔ feat (tips) (Working Tree) (1/3 viewed)",
    );
    assert.equal(
      formatReviewDescription({ diffMode: "tips", baseBranch: "HEAD", branch: "feat" }, 0, 2),
      "Uncommitted (tips) (0/2 viewed)",
    );
    assert.equal(
      formatReviewDescription({ diffMode: "tips", baseBranch: "origin/main", branch: "fix" }, 0, 0),
      "origin/main ↔ fix (tips) (Working Tree) (0/0 viewed)",
    );
  });

  it("D5: formatFileDescription formats directory, diff stats or binary, and singular/plural comments", () => {
    assert.equal(
      formatFileDescription(
        { relPath: "vscode-ext/src/extension.ts", added: 12, removed: 3 },
        2,
      ),
      "vscode-ext/src · +12 -3 · 2 comments",
    );
    assert.equal(
      formatFileDescription({ relPath: "README.md", added: 4, removed: 1 }, 0),
      "+4 -1",
    );
    assert.equal(
      formatFileDescription({ relPath: "assets/logo.png", added: null, removed: null }, 1),
      "assets · binary · 1 comment",
    );
    assert.equal(
      formatFileDescription({ relPath: "logo.png", added: null, removed: null }, 0),
      "binary",
    );
    assert.equal(
      formatFileDescription({ relPath: "a/b/c.ts", added: 0, removed: 0 }, 0),
      "a/b · +0 -0",
    );
  });
});

function runGit(cwd: string, args: string[]): string {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

function initGitRepo(dir: string, branch = "main"): void {
  fs.mkdirSync(dir, { recursive: true });
  runGit(dir, ["init", "-b", branch]);
  runGit(dir, ["config", "user.name", "Flotilla Test"]);
  runGit(dir, ["config", "user.email", "test@flotilla.local"]);
  runGit(dir, ["config", "commit.gpgsign", "false"]);
}

describe("D1 (vscode-diff-branches): discoverRepos multi-repo discovery", () => {
  it("D1: discoverRepos deduplicates extraRoots, workspaceFolders, and immediate child .git dirs/files, skips hidden/non-git/missing/grandchild dirs", async () => {
    const root = makeTempDir("flotilla-discover-");

    const extraRepo = path.join(root, "extra-repo");
    initGitRepo(extraRepo);
    fs.writeFileSync(path.join(extraRepo, "README.md"), "extra\n");
    runGit(extraRepo, ["add", "-A"]);
    runGit(extraRepo, ["commit", "-m", "init extra"]);
    const extraSub = path.join(extraRepo, "sub");
    fs.mkdirSync(extraSub);

    const wsDirectRepo = path.join(root, "ws-direct");
    initGitRepo(wsDirectRepo);
    fs.writeFileSync(path.join(wsDirectRepo, "a.txt"), "direct\n");
    runGit(wsDirectRepo, ["add", "-A"]);
    runGit(wsDirectRepo, ["commit", "-m", "init direct"]);
    const wsDirectSub = path.join(wsDirectRepo, "nested");
    fs.mkdirSync(wsDirectSub);

    // Workspace container holding immediate child repos (.git dir and worktree .git file),
    // plus hidden repo, non-git dir, grandchild repo, and a regular file.
    const wsContainer = path.join(root, "ws-container");
    fs.mkdirSync(wsContainer);

    const childDirRepo = path.join(wsContainer, "child-repo");
    initGitRepo(childDirRepo);
    fs.writeFileSync(path.join(childDirRepo, "c.txt"), "child\n");
    runGit(childDirRepo, ["add", "-A"]);
    runGit(childDirRepo, ["commit", "-m", "init child"]);

    // Git worktree creates a `.git` file (not directory) inside child-wt.
    const childWorktree = path.join(wsContainer, "child-wt");
    runGit(extraRepo, ["worktree", "add", "-b", "wt-branch", childWorktree]);
    assert.equal(fs.statSync(path.join(childWorktree, ".git")).isFile(), true);

    const hiddenRepo = path.join(wsContainer, ".hidden-repo");
    initGitRepo(hiddenRepo);

    fs.mkdirSync(path.join(wsContainer, "plain-dir"));
    fs.writeFileSync(path.join(wsContainer, "plain-file.txt"), "not a dir\n");

    const grandchildRepo = path.join(wsContainer, "non-git-parent", "grandchild-repo");
    initGitRepo(grandchildRepo);

    const nonGitWorkspace = path.join(root, "plain-workspace");
    fs.mkdirSync(nonGitWorkspace);
    const missingDir = path.join(root, "does-not-exist");

    const repos = await discoverRepos(
      [wsDirectRepo, wsDirectSub, wsContainer, nonGitWorkspace, missingDir],
      [extraSub, extraRepo, missingDir],
    );

    const realExtra = fs.realpathSync(extraRepo);
    const realWsDirect = fs.realpathSync(wsDirectRepo);
    const realChildDir = fs.realpathSync(childDirRepo);
    const realChildWt = fs.realpathSync(childWorktree);

    assert.equal(repos.length, 4);
    assert.deepEqual(
      repos.slice(0, 2).map((p) => fs.realpathSync(p)),
      [realExtra, realWsDirect],
    );
    assert.deepEqual(
      repos
        .slice(2)
        .map((p) => fs.realpathSync(p))
        .sort(),
      [realChildDir, realChildWt].sort(),
    );
  });

  it("D1: discoverRepos preserves exact extraRoots -> workspaceFolders -> child order when repos overlap", async () => {
    const root = makeTempDir("flotilla-discover-order-");

    const repoA = path.join(root, "repo-a");
    initGitRepo(repoA);

    const ws1 = path.join(root, "ws1");
    const childB = path.join(ws1, "child-b");
    initGitRepo(childB);

    const ws2 = path.join(root, "ws2");
    const childC = path.join(ws2, "child-c");
    initGitRepo(childC);

    const repos = await discoverRepos([ws1, repoA, ws2], [childB, repoA]);

    assert.deepEqual(
      repos.map((p) => fs.realpathSync(p)),
      [fs.realpathSync(childB), fs.realpathSync(repoA), fs.realpathSync(childC)],
    );
  });

  it("D1: discoverRepos handles empty inputs, skips hidden/non-git children before exec, and ignores failing git roots", async () => {
    assert.deepEqual(await discoverRepos([]), []);
    assert.deepEqual(await discoverRepos([], []), []);

    const root = makeTempDir("flotilla-discover-unit-");
    const ws = path.join(root, "ws");
    fs.mkdirSync(ws);

    const goodChild = path.join(ws, "good-child");
    fs.mkdirSync(path.join(goodChild, ".git"), { recursive: true });

    const corruptChild = path.join(ws, "corrupt-child");
    fs.mkdirSync(corruptChild);
    fs.writeFileSync(path.join(corruptChild, ".git"), "gitdir: /nonexistent\n");

    const hiddenChild = path.join(ws, ".dot-child");
    fs.mkdirSync(path.join(hiddenChild, ".git"), { recursive: true });

    const noGitChild = path.join(ws, "no-git-child");
    fs.mkdirSync(noGitChild);

    const probedCwds: string[] = [];
    const exec: GitExec = async (args, cwd) => {
      assert.deepEqual(args, ["rev-parse", "--show-toplevel"]);
      probedCwds.push(cwd);
      if (cwd === goodChild) {
        return "/canonical/good-child\n";
      }
      throw new Error("not a git repository");
    };

    const repos = await discoverRepos(
      [ws, path.join(root, "missing-ws")],
      [path.join(root, "missing-extra")],
      exec,
    );
    assert.deepEqual(repos, ["/canonical/good-child"]);
    assert.equal(probedCwds.includes(hiddenChild), false);
    assert.equal(probedCwds.includes(noGitChild), false);
  });
});

describe("D2 (vscode-diff-branches): loadBranchReview branch-vs-branch snapshots", () => {
  it("D2: loadBranchReview(cwd, base, undefined, targetBranch) diffs merge-base..targetCommit with A/M/R/D/binary files, blob-OID fingerprints, and zero untracked or working-tree leaks", async () => {
    const repo = makeTempDir("flotilla-bvb-");
    initGitRepo(repo, "main");

    fs.writeFileSync(path.join(repo, "keep.txt"), "unchanged\n");
    fs.writeFileSync(path.join(repo, "mod.txt"), "line1\nline2\n");
    fs.writeFileSync(path.join(repo, "del.txt"), "remove me\n");
    fs.writeFileSync(path.join(repo, "old name.txt"), "rename content\nline2\n");
    fs.writeFileSync(path.join(repo, "img.bin"), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0x01, 0x02]));
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "base commit"]);
    const mergeBaseSha = runGit(repo, ["rev-parse", "HEAD"]);

    runGit(repo, ["checkout", "-b", "feature"]);
    fs.writeFileSync(path.join(repo, "mod.txt"), "line1\nline2-feature\nline3\n");
    fs.unlinkSync(path.join(repo, "del.txt"));
    fs.renameSync(path.join(repo, "old name.txt"), path.join(repo, "new name.txt"));
    fs.writeFileSync(path.join(repo, "added.txt"), "hello\nworld\n");
    fs.writeFileSync(path.join(repo, "img.bin"), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0x09, 0x08]));
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "feature commit"]);
    const featureSha = runGit(repo, ["rev-parse", "HEAD"]);

    // Advance main past mergeBase so mergeBase != tip of main.
    runGit(repo, ["checkout", "main"]);
    fs.writeFileSync(path.join(repo, "main-only.txt"), "only on main\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "advance main"]);

    // Pollute working tree with dirty edits and untracked files; none may leak into branch-vs-branch diff.
    fs.writeFileSync(path.join(repo, "mod.txt"), "DIRTY WORKING TREE CONTENT\n");
    fs.writeFileSync(path.join(repo, "added.txt"), "WRONG WORKING TREE ADDED\n");
    fs.writeFileSync(path.join(repo, "untracked-wt.txt"), "should never appear\n");

    const addedOid = runGit(repo, ["rev-parse", "feature:added.txt"]);
    const imgOid = runGit(repo, ["rev-parse", "feature:img.bin"]);
    const modOid = runGit(repo, ["rev-parse", "feature:mod.txt"]);
    const renamedOid = runGit(repo, ["rev-parse", "feature:new name.txt"]);

    const snap = await loadBranchReview(repo, "main", undefined, "feature", "mergeBase");
    assert.ok(snap);
    assert.equal(fs.realpathSync(snap.repoRoot), fs.realpathSync(repo));
    assert.equal(snap.branch, "main");
    assert.equal(snap.baseBranch, "main");
    assert.equal(snap.leftCommit, mergeBaseSha);
    assert.equal(snap.targetBranch, "feature");
    assert.equal(snap.targetCommit, featureSha);
    assert.deepEqual(snap.files, [
      {
        relPath: "added.txt",
        status: "A",
        added: 2,
        removed: 0,
        fingerprint: addedOid,
      },
      {
        relPath: "del.txt",
        status: "D",
        added: 0,
        removed: 1,
        fingerprint: "deleted",
      },
      {
        relPath: "img.bin",
        status: "M",
        added: null,
        removed: null,
        fingerprint: imgOid,
      },
      {
        relPath: "mod.txt",
        status: "M",
        added: 2,
        removed: 1,
        fingerprint: modOid,
      },
      {
        relPath: "new name.txt",
        oldPath: "old name.txt",
        status: "R",
        added: 0,
        removed: 0,
        fingerprint: renamedOid,
      },
    ]);

    const tips = await loadBranchReview(repo, "main", undefined, "feature");
    assert.ok(tips);
    assert.deepEqual(tips.files.filter((file) => file.relPath !== "main-only.txt"), snap.files);
    assert.deepEqual(tips.files.find((file) => file.relPath === "main-only.txt"), {
      relPath: "main-only.txt", status: "D", added: 0, removed: 1, fingerprint: "deleted",
    });

    for (const file of snap.files) {
      if (file.status !== "R") {
        assert.equal("oldPath" in file, false, `unexpected oldPath on ${file.relPath}`);
      }
      if (file.status !== "D") {
        assert.match(file.fingerprint, /^[0-9a-f]{40}$/);
        assert.notEqual(file.fingerprint, fingerprintContent("DIRTY WORKING TREE CONTENT\n"));
        assert.notEqual(file.fingerprint, fingerprintContent("WRONG WORKING TREE ADDED\n"));
      }
    }

    // ViewedFilesStore invalidates only the file whose blob OID changes in a subsequent target commit.
    const store = new ViewedFilesStore();
    for (const f of snap.files) {
      store.markViewed(f.relPath, f.fingerprint);
    }
    assert.equal(store.countViewed(snap.files), 5);

    runGit(repo, ["checkout", "--", "mod.txt"]);
    fs.unlinkSync(path.join(repo, "added.txt"));
    fs.unlinkSync(path.join(repo, "untracked-wt.txt"));
    runGit(repo, ["checkout", "feature"]);
    fs.writeFileSync(path.join(repo, "mod.txt"), "line1\nline2-feature-v2\nline3\n");
    runGit(repo, ["add", "mod.txt"]);
    runGit(repo, ["commit", "-m", "update mod on feature"]);

    const snap2 = await loadBranchReview(repo, "main", undefined, "feature", "mergeBase");
    assert.ok(snap2);
    assert.equal(store.countViewed(snap2.files), 4);
    for (const f of snap2.files) {
      assert.equal(store.isViewed(f.relPath, f.fingerprint), f.relPath !== "mod.txt", f.relPath);
    }
  });

  it("D2: loadBranchReview returns null when targetBranch is invalid or repo is unborn", async () => {
    const repo = makeTempDir("flotilla-bvb-invalid-");
    initGitRepo(repo, "main");
    fs.writeFileSync(path.join(repo, "a.txt"), "hello\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "init"]);

    assert.equal(await loadBranchReview(repo, "main", undefined, "no-such-branch"), null);

    const unbornRepo = makeTempDir("flotilla-bvb-unborn-");
    initGitRepo(unbornRepo, "main");
    assert.equal(await loadBranchReview(unbornRepo, "main", undefined, "main"), null);
  });

  it("D2: loadBranchReview falls back to baseBranch commit for disjoint orphan branches with no common ancestor", async () => {
    const repo = makeTempDir("flotilla-bvb-orphan-");
    initGitRepo(repo, "main");
    fs.writeFileSync(path.join(repo, "base.txt"), "from main\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "main root"]);
    const mainSha = runGit(repo, ["rev-parse", "HEAD"]);

    runGit(repo, ["checkout", "--orphan", "orphan-feat"]);
    runGit(repo, ["rm", "-rf", "."]);
    fs.writeFileSync(path.join(repo, "orphan.txt"), "from orphan\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "orphan root"]);
    const orphanSha = runGit(repo, ["rev-parse", "HEAD"]);
    const orphanOid = runGit(repo, ["rev-parse", "orphan-feat:orphan.txt"]);

    const snap = await loadBranchReview(repo, "main", undefined, "orphan-feat", "mergeBase");
    assert.ok(snap);
    assert.equal(snap.baseBranch, "main");
    assert.equal(snap.leftCommit, mainSha);
    assert.equal(snap.targetBranch, "orphan-feat");
    assert.equal(snap.targetCommit, orphanSha);
    assert.deepEqual(snap.files, [
      {
        relPath: "base.txt",
        status: "D",
        added: 0,
        removed: 1,
        fingerprint: "deleted",
      },
      {
        relPath: "orphan.txt",
        status: "A",
        added: 1,
        removed: 0,
        fingerprint: orphanOid,
      },
    ]);
  });

  it("D2: loadBranchReview in branch-vs-branch mode resolves default baseBranch, invokes git diff --name-status/--numstat/--raw, never runs ls-files, and makes zero working-tree reads", async () => {
    const virtualRepo = "/nonexistent/virtual/repo-root";
    const mergeBaseSha = "1111111111111111111111111111111111111111";
    const targetSha = "2222222222222222222222222222222222222222";
    const headSha = "3333333333333333333333333333333333333333";
    const addedBlob = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const modBlob = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const renBlob = "cccccccccccccccccccccccccccccccccccccccc";

    const seenDiffArgs: string[][] = [];
    const exec: GitExec = async (args) => {
      if (args[0] === "rev-parse" && args[1] === "--show-toplevel") {
        return `${virtualRepo}\n`;
      }
      if (args[0] === "rev-parse" && args[1] === "--verify" && args[2] === "--quiet") {
        const ref = args[3];
        if (ref === "feature^{commit}") {
          return `${targetSha}\n`;
        }
        if (ref === "main^{commit}") {
          return `${mergeBaseSha}\n`;
        }
        if (ref === "HEAD^{commit}") {
          return `${headSha}\n`;
        }
        throw new Error(`missing ref ${ref}`);
      }
      if (
        (args[0] === "symbolic-ref" && args[1] === "--short" && args[2] === "HEAD") ||
        (args[0] === "rev-parse" && args[1] === "--abbrev-ref" && args[2] === "HEAD")
      ) {
        return "dev\n";
      }
      if (args[0] === "rev-parse" && args[1] === "HEAD" && args.length === 2) {
        return `${headSha}\n`;
      }
      if (args[0] === "merge-base") {
        return `${mergeBaseSha}\n`;
      }
      if (args[0] === "diff") {
        seenDiffArgs.push([...args]);
        if (args.includes("--name-status")) {
          return "A\x00added.ts\x00D\x00del.ts\x00M\x00mod.ts\x00R095\x00old.ts\x00new.ts\x00";
        }
        if (args.includes("--numstat")) {
          return "3\t0\tadded.ts\x000\t2\tdel.ts\x004\t1\tmod.ts\x001\t1\t\x00old.ts\x00new.ts\x00";
        }
        if (args.includes("--raw")) {
          return (
            `:000000 100644 0000000000000000000000000000000000000000 ${addedBlob} A\x00added.ts\x00` +
            ":100644 000000 dddddddddddddddddddddddddddddddddddddddd 0000000000000000000000000000000000000000 D\x00del.ts\x00" +
            `:100644 100644 eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee ${modBlob} M\x00mod.ts\x00` +
            `:100644 100644 ffffffffffffffffffffffffffffffffffffffff ${renBlob} R095\x00old.ts\x00new.ts\x00`
          );
        }
      }
      if (args[0] === "ls-files") {
        throw new Error("ls-files must not be called in branch-vs-branch mode");
      }
      throw new Error(`unexpected git args: ${args.join(" ")}`);
    };

    const snap = await loadBranchReview(virtualRepo, null, exec, "feature", "mergeBase");
    assert.deepEqual(snap, {
      repoRoot: virtualRepo,
      branch: "dev",
      baseBranch: "main",
      diffMode: "mergeBase",
      baseCommit: mergeBaseSha,
      leftCommit: mergeBaseSha,
      headCommit: null,
      targetBranch: "feature",
      targetCommit: targetSha,
      files: [
        { relPath: "added.ts", status: "A", added: 3, removed: 0, fingerprint: addedBlob },
        { relPath: "del.ts", status: "D", added: 0, removed: 2, fingerprint: "deleted" },
        { relPath: "mod.ts", status: "M", added: 4, removed: 1, fingerprint: modBlob },
        { relPath: "new.ts", oldPath: "old.ts", status: "R", added: 1, removed: 1, fingerprint: renBlob },
      ],
    });
    assert.deepEqual(
      seenDiffArgs.map((a) => a.join(" ")).sort(),
      [
        `diff -M --name-status -z ${mergeBaseSha} ${targetSha}`,
        `diff -M --numstat -z ${mergeBaseSha} ${targetSha}`,
        `diff -M --raw --no-abbrev -z ${mergeBaseSha} ${targetSha}`,
      ].sort(),
    );
  });

  it("D2: loadBranchReview in Working Tree mode (targetBranch omitted or null) returns targetBranch: null, targetCommit: null, and includes untracked files", async () => {
    const repo = makeTempDir("flotilla-bvb-wt-");
    initGitRepo(repo, "main");
    fs.writeFileSync(path.join(repo, "a.txt"), "v1\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "init"]);
    const mainSha = runGit(repo, ["rev-parse", "HEAD"]);

    runGit(repo, ["checkout", "-b", "feat"]);
    fs.writeFileSync(path.join(repo, "a.txt"), "v2\n");
    fs.writeFileSync(path.join(repo, "untracked.txt"), "u1\n");

    const snapOmitted = await loadBranchReview(repo, "main");
    const snapNull = await loadBranchReview(repo, "main", undefined, null);

    for (const snap of [snapOmitted, snapNull]) {
      assert.ok(snap);
      assert.equal(snap.baseBranch, "main");
      assert.equal(snap.leftCommit, mainSha);
      assert.equal(snap.targetBranch, null);
      assert.equal(snap.targetCommit, null);
      assert.deepEqual(snap.files, [
        {
          relPath: "a.txt",
          status: "M",
          added: 1,
          removed: 1,
          fingerprint: fingerprintContent("v2\n"),
        },
        {
          relPath: "untracked.txt",
          status: "U",
          added: 1,
          removed: 0,
          fingerprint: fingerprintContent("u1\n"),
        },
      ]);
    }
  });
});

describe("D2 (vscode-diff-branches): formatReviewDescription with targetBranch and showRepoName", () => {
  it("D2: formatReviewDescription formats targetBranch range without Uncommitted special case and optional repo basename prefix", () => {
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "main", branch: "dev", targetBranch: "feature" },
        2,
        5,
      ),
      "main ↔ feature (tips) (2/5 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "HEAD", branch: "dev", targetBranch: "feature" },
        1,
        4,
      ),
      "HEAD ↔ feature (tips) (1/4 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "main", branch: "dev", targetBranch: "feature" },
        2,
        5,
        false,
      ),
      "main ↔ feature (tips) (2/5 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "main", branch: "dev", targetBranch: "feature" },
        2,
        5,
        true,
      ),
      "my-repo · main ↔ feature (tips) (2/5 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "HEAD", branch: "dev", targetBranch: "feature" },
        1,
        4,
        true,
      ),
      "my-repo · HEAD ↔ feature (tips) (1/4 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "main", branch: "feat", targetBranch: null },
        1,
        3,
        true,
      ),
      "my-repo · main ↔ feat (tips) (Working Tree) (1/3 viewed)",
    );
    assert.equal(
      formatReviewDescription(
        { diffMode: "tips", repoRoot: "/work/my-repo", baseBranch: "HEAD", branch: "feat", targetBranch: null },
        0,
        2,
        true,
      ),
      "my-repo · Uncommitted (tips) (0/2 viewed)",
    );
  });
});

describe("D3 (vscode-diff-branches): formatReviewComments optional reviewContext header", () => {
  it("D3: formatReviewComments includes reviewContext in header when non-empty and preserves default header when omitted/null/blank", () => {
    const comments = [
      {
        id: "1",
        filePath: "/w/app/src/a.ts",
        startLine: 4,
        endLine: 4,
        body: "check logic",
      },
    ];

    const withContext = formatReviewComments(
      comments,
      "/w/app",
      undefined,
      "airflow-meta: main...feature",
    );
    assert.equal(
      withContext,
      [
        "Review comments (airflow-meta: main...feature):",
        "",
        "### `src/a.ts`",
        "- **L4**: check logic",
      ].join("\n"),
    );

    const defaultFormatted = formatReviewComments(comments, "/w/app");
    assert.equal(
      defaultFormatted,
      ["Review comments (1):", "", "### `src/a.ts`", "- **L4**: check logic"].join("\n"),
    );
    assert.equal(formatReviewComments(comments, "/w/app", undefined, null), defaultFormatted);
    assert.equal(formatReviewComments(comments, "/w/app", undefined, ""), defaultFormatted);
    assert.equal(formatReviewComments(comments, "/w/app", undefined, "   "), defaultFormatted);
  });
});

describe("Branch Review diff mode", () => {
  it("D1: identical independent dependency changes disappear in the default direct-tip comparison", async () => {
    const repo = makeTempDir();
    initGitRepo(repo);
    const { ancestor, base, target, write } = divergentReviewFixture(repo, (args) => runGit(repo, args));
    write(comparisonPath, "uncommitted value must not appear\n");
    write("untracked.txt", "untracked value must not appear\n");

    for (const [mode, left, expectedPaths] of [
      ["tips", base, [comparisonPath, "other.txt"]],
      ["mergeBase", ancestor, [comparisonPath, "other.txt", dependencyPath]],
    ] as const) {
      const diffs: string[][] = [];
      const recordGit: GitExec = async (args, cwd) => {
        if (args[0] === "diff") diffs.push([...args]);
        return execGit(args, cwd);
      };
      const snapshot = mode === "tips"
        ? await loadBranchReview(repo, "main", recordGit, "target")
        : await loadBranchReview(repo, "main", recordGit, "target", mode);
      assert.ok(snapshot);
      assert.deepEqual(snapshot.files.map((file) => file.relPath), [...expectedPaths]);
      assert.equal(snapshot.diffMode, mode);
      assert.equal(snapshot.baseCommit, base);
      assert.equal(snapshot.leftCommit, left);
      assert.equal(snapshot.targetCommit, target);
      assert.equal(snapshot.headCommit, null);
      assert.deepEqual(diffs.map((args) => args.filter((arg) => arg === left || arg === target)),
        [[left, target], [left, target], [left, target]]);
      for (const option of ["--name-status", "--numstat", "--raw"]) {
        assert.equal(diffs.filter((args) => args.includes(option)).length, 1, option);
      }
      const dependency = snapshot.files.find((file) => file.relPath === dependencyPath);
      if (mode === "mergeBase") {
        assert.equal(dependency?.added, 1);
        assert.equal(dependency?.removed, 1);
        const query = buildBaseUriComponents({ repoRoot: repo, ref: snapshot.leftCommit!, relPath: dependencyPath }).query;
        assert.equal(await loadBaseFileContent(query), commonDependency);
      }
    }
  });

  it("D2/D3: named Working Tree comparisons and HEAD choose the correct original, even with colliding tags", async () => {
    const repo = makeTempDir();
    initGitRepo(repo);
    const { ancestor, base, target, write } = divergentReviewFixture(repo, (args) => runGit(repo, args));
    runGit(repo, ["tag", "main", ancestor]);
    runGit(repo, ["tag", "target", ancestor]);
    assert.deepEqual((await loadBranchReview(repo, "main", undefined, "target"))?.files.map((f) => f.relPath),
      [comparisonPath, "other.txt"]);

    for (const [mode, left, expectedPaths] of [
      ["tips", base, [comparisonPath, "other.txt"]],
      ["mergeBase", ancestor, [comparisonPath, "other.txt", dependencyPath]],
    ] as const) {
      const work = await loadBranchReview(repo, "main", undefined, null, mode);
      assert.ok(work);
      assert.deepEqual(work.files.map((file) => file.relPath), [...expectedPaths]);
      assert.equal(work.baseCommit, base);
      assert.equal(work.leftCommit, left);
      assert.equal(work.headCommit, target);
      assert.equal(work.targetCommit, null);
      const head = await loadBranchReview(repo, "HEAD", undefined, null, mode);
      assert.ok(head);
      assert.equal(head.baseCommit, target);
      assert.equal(head.leftCommit, target);
      assert.deepEqual(head.files, []);
    }

    write(dependencyPath, "staged dependency\n");
    runGit(repo, ["add", dependencyPath]);
    write(comparisonPath, "unstaged comparison\n");
    fs.unlinkSync(path.join(repo, "other.txt"));
    write("untracked.txt", "new work\n");

    for (const mode of ["tips", "mergeBase"] as const) {
      const head = await loadBranchReview(repo, "HEAD", undefined, null, mode);
      assert.deepEqual(head?.files.map(({ relPath, status }) => [relPath, status]), [
        [comparisonPath, "M"], ["other.txt", "D"], [dependencyPath, "M"], ["untracked.txt", "U"],
      ]);
      const work = await loadBranchReview(repo, "main", undefined, null, mode);
      assert.equal(work?.files.find((file) => file.relPath === dependencyPath)?.fingerprint,
        fingerprintContent("staged dependency\n"));
    }
  });
});

describe("D9/D10: buildMultiDiffSourceUriComponents", () => {
  it("D9/D10: returns deterministic flotilla-review URI components that distinguish every comparison dimension", () => {
    assert.equal(MULTI_DIFF_URI_SCHEME, "flotilla-review");

    const baseSnapshot = {
      repoRoot: "/work/app",
      baseBranch: "main",
      branch: "feat",
      diffMode: "tips" as const,
      baseCommit: "1111111111111111111111111111111111111111",
      leftCommit: "1111111111111111111111111111111111111111",
      headCommit: "2222222222222222222222222222222222222222",
      targetBranch: null as string | null,
      targetCommit: null as string | null,
      sinceReviewRound: null as { round: number; reviewedCommit: string; diverged: boolean } | null,
    };

    const first = buildMultiDiffSourceUriComponents(baseSnapshot);
    const second = buildMultiDiffSourceUriComponents({ ...baseSnapshot });
    assert.equal(first.scheme, "flotilla-review");
    assert.ok(first.path.startsWith("/"), `expected leading slash in path: ${first.path}`);
    assert.equal(typeof first.query, "string");
    assert.deepEqual(first, second);

    const keyOf = (c: { scheme: string; path: string; query: string }) =>
      `${c.scheme}:${c.path}?${c.query}`;
    const variants = [
      { ...baseSnapshot, repoRoot: "/work/other" },
      { ...baseSnapshot, baseBranch: "develop" },
      { ...baseSnapshot, diffMode: "mergeBase" as const },
      { ...baseSnapshot, leftCommit: "3333333333333333333333333333333333333333" },
      { ...baseSnapshot, baseCommit: "4444444444444444444444444444444444444444" },
      { ...baseSnapshot, headCommit: "5555555555555555555555555555555555555555" },
      {
        ...baseSnapshot,
        headCommit: null,
        targetBranch: "feat",
        targetCommit: "2222222222222222222222222222222222222222",
      },
      {
        ...baseSnapshot,
        sinceReviewRound: {
          round: 1,
          reviewedCommit: "6666666666666666666666666666666666666666",
          diverged: false,
        },
      },
    ];

    const seen = new Set<string>([keyOf(first)]);
    for (const variant of variants) {
      const comp = buildMultiDiffSourceUriComponents(variant);
      assert.equal(comp.scheme, "flotilla-review");
      assert.ok(comp.path.startsWith("/"));
      const k = keyOf(comp);
      assert.equal(seen.has(k), false, `expected distinct multi-diff URI for variant: ${k}`);
      seen.add(k);
    }
  });
});

describe("D18–D22: checkReviewRoundAncestry, incremental loadBranchReview, and review-round scope formatting", () => {
  it("D19/D20/D21: checkReviewRoundAncestry returns 'ancestor', 'diverged', or 'missing' on real git commits", async () => {
    const repo = makeTempDir("flotilla-ancestry-");
    initGitRepo(repo, "main");
    fs.writeFileSync(path.join(repo, "a.txt"), "v1\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "c1"]);
    const c1 = runGit(repo, ["rev-parse", "HEAD"]);

    runGit(repo, ["checkout", "-b", "feat"]);
    fs.writeFileSync(path.join(repo, "a.txt"), "v2\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "c2"]);
    const c2 = runGit(repo, ["rev-parse", "HEAD"]);

    fs.writeFileSync(path.join(repo, "b.txt"), "b1\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "c3"]);
    const c3 = runGit(repo, ["rev-parse", "HEAD"]);

    // Create a sibling/rebased branch from c1 so c2 is NOT an ancestor of rebasedHead.
    runGit(repo, ["checkout", "-b", "rebased", c1]);
    fs.writeFileSync(path.join(repo, "c.txt"), "rebased\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "rebased commit"]);
    const rebasedHead = runGit(repo, ["rev-parse", "HEAD"]);

    assert.equal(await checkReviewRoundAncestry(repo, c2, c3), "ancestor");
    assert.equal(await checkReviewRoundAncestry(repo, c3, c3), "ancestor");
    assert.equal(await checkReviewRoundAncestry(repo, c2, rebasedHead), "diverged");
    assert.equal(
      await checkReviewRoundAncestry(repo, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", c3),
      "missing",
    );
  });

  it("D19/D20: loadBranchReview with sinceReviewRound diffs from reviewedCommit for both ancestor and diverged commits in committed and Working Tree modes", async () => {
    const repo = makeTempDir("flotilla-round-diff-");
    initGitRepo(repo, "main");
    fs.writeFileSync(path.join(repo, "base.txt"), "base\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "base"]);
    const baseSha = runGit(repo, ["rev-parse", "HEAD"]);

    runGit(repo, ["checkout", "-b", "feat"]);
    fs.writeFileSync(path.join(repo, "round1.txt"), "in round 1\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "round 1"]);
    const r1Sha = runGit(repo, ["rev-parse", "HEAD"]);

    fs.writeFileSync(path.join(repo, "round2.txt"), "in round 2\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "round 2"]);
    const r2Sha = runGit(repo, ["rev-parse", "HEAD"]);

    // 1. Committed target (ancestor): only round2.txt appears, not round1.txt.
    const incCommitted = await loadBranchReview(
      repo,
      "main",
      undefined,
      "feat",
      "tips",
      { round: 1, reviewedCommit: r1Sha },
    );
    assert.ok(incCommitted);
    assert.equal(incCommitted.leftCommit, r1Sha);
    assert.equal(incCommitted.targetCommit, r2Sha);
    assert.deepEqual(incCommitted.sinceReviewRound, {
      round: 1,
      reviewedCommit: r1Sha,
      diverged: false,
    });
    assert.deepEqual(incCommitted.files.map((f) => f.relPath), ["round2.txt"]);

    // 2. Same commit (no new changes): files is empty.
    const sameCommit = await loadBranchReview(
      repo,
      "main",
      undefined,
      "feat",
      "tips",
      { round: 2, reviewedCommit: r2Sha },
    );
    assert.ok(sameCommit);
    assert.equal(sameCommit.leftCommit, r2Sha);
    assert.deepEqual(sameCommit.files, []);
    assert.deepEqual(sameCommit.sinceReviewRound, {
      round: 2,
      reviewedCommit: r2Sha,
      diverged: false,
    });

    // 3. Working tree incremental diff includes committed round2.txt + uncommitted edit.
    fs.writeFileSync(path.join(repo, "wt-new.txt"), "untracked after r1\n");
    const incWt = await loadBranchReview(
      repo,
      "main",
      undefined,
      null,
      "tips",
      { round: 1, reviewedCommit: r1Sha },
    );
    assert.ok(incWt);
    assert.equal(incWt.leftCommit, r1Sha);
    assert.equal(incWt.targetCommit, null);
    assert.deepEqual(incWt.sinceReviewRound, {
      round: 1,
      reviewedCommit: r1Sha,
      diverged: false,
    });
    assert.deepEqual(incWt.files.map((f) => f.relPath), ["round2.txt", "wt-new.txt"]);
    fs.unlinkSync(path.join(repo, "wt-new.txt"));

    // 4. Diverged (rebased) branch: reviewedCommit exists in Git but is not an ancestor of target.
    runGit(repo, ["checkout", "-b", "rebased-feat", baseSha]);
    fs.writeFileSync(path.join(repo, "rebased.txt"), "rebased change\n");
    runGit(repo, ["add", "-A"]);
    runGit(repo, ["commit", "-m", "rebased commit"]);

    const diverged = await loadBranchReview(
      repo,
      "main",
      undefined,
      "rebased-feat",
      "tips",
      { round: 1, reviewedCommit: r1Sha },
    );
    assert.ok(diverged);
    assert.equal(diverged.leftCommit, r1Sha);
    assert.deepEqual(diverged.sinceReviewRound, {
      round: 1,
      reviewedCommit: r1Sha,
      diverged: true,
    });
    assert.deepEqual(
      diverged.files.map((f) => f.relPath),
      ["rebased.txt", "round1.txt"],
    );
  });

  it("D19/D20: formatReviewScope and formatReviewDescription render Round N (<shortSha>) and [rebased] suffix", () => {
    const sha = "abcdef1234567890abcdef1234567890abcdef12";
    assert.equal(
      formatReviewScope({
        baseBranch: "main",
        branch: "dev",
        targetBranch: "feat",
        diffMode: "tips",
        sinceReviewRound: { round: 2, reviewedCommit: sha, diverged: false },
      }),
      "Round 2 (abcdef1) → feat",
    );
    assert.equal(
      formatReviewScope({
        baseBranch: "main",
        branch: "dev",
        targetBranch: "feat",
        diffMode: "tips",
        sinceReviewRound: { round: 2, reviewedCommit: sha, diverged: true },
      }),
      "Round 2 (abcdef1) → feat [rebased]",
    );
    assert.equal(
      formatReviewScope({
        baseBranch: "main",
        branch: "feat",
        targetBranch: null,
        diffMode: "tips",
        sinceReviewRound: { round: 1, reviewedCommit: sha, diverged: false },
      }),
      "Round 1 (abcdef1) → feat (Working Tree)",
    );
    assert.equal(
      formatReviewScope({
        baseBranch: "main",
        branch: "feat",
        targetBranch: null,
        diffMode: "tips",
        sinceReviewRound: { round: 1, reviewedCommit: sha, diverged: true },
      }),
      "Round 1 (abcdef1) → feat [rebased] (Working Tree)",
    );
    assert.equal(
      formatReviewDescription(
        {
          repoRoot: "/work/my-repo",
          baseBranch: "main",
          branch: "feat",
          targetBranch: "feat",
          diffMode: "tips",
          sinceReviewRound: { round: 3, reviewedCommit: sha, diverged: true },
        },
        1,
        4,
        true,
      ),
      "my-repo · Round 3 (abcdef1) → feat [rebased] (1/4 viewed)",
    );
  });
});
