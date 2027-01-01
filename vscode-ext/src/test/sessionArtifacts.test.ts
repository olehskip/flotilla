import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, it } from "node:test";

import {
  discoverArtifactsFromDisk,
  isSpecFilePath,
  isUnknownArtifactsOpError,
  resolveArtifactAbsPath,
} from "../sessionArtifacts.js";
import { FlotillaSocketError } from "../socket.js";

const tempDirs: string[] = [];

function makeTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-artifacts-test-"));
  tempDirs.push(dir);
  return dir;
}

function putFile(root: string, rel: string, content: string | Buffer, mtimeSec: number): string {
  const full = path.join(root, rel);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, content);
  fs.utimesSync(full, mtimeSec, mtimeSec);
  return full;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("D34: isUnknownArtifactsOpError", () => {
  it("D34: returns true for refused unknown request 'artifacts' and false for other socket or non-socket errors", () => {
    assert.equal(
      isUnknownArtifactsOpError(new FlotillaSocketError("refused", "unknown request 'artifacts'", 2)),
      true,
    );
    assert.equal(
      isUnknownArtifactsOpError(new FlotillaSocketError("refused", "refused: unknown session alpha", 2)),
      false,
    );
    assert.equal(
      isUnknownArtifactsOpError(new FlotillaSocketError("protocol", "invalid JSON")),
      false,
    );
    assert.equal(
      isUnknownArtifactsOpError(new FlotillaSocketError("failed", "internal error", 1)),
      false,
    );
    assert.equal(
      isUnknownArtifactsOpError(new FlotillaSocketError("timeout", "timed out")),
      false,
    );
    assert.equal(isUnknownArtifactsOpError(new Error("unknown request 'artifacts'")), false);
    assert.equal(isUnknownArtifactsOpError(null), false);
    assert.equal(isUnknownArtifactsOpError(undefined), false);
  });
});

describe("D34: discoverArtifactsFromDisk", () => {
  it("D34: scans shallowly across root, specs/, docs/, and diagrams/, sorts newest mtime then path, excludes unsafe/invalid files, and returns starred: []", async () => {
    const root = makeTempDir();
    const outside = makeTempDir();
    const T = 1_767_225_600;

    // Valid shallow artifacts
    putFile(root, "specs/a.md", "# Spec A\n", T);
    putFile(root, "specs/b.md", "# Spec B\n", T + 10);
    putFile(root, "specs/arch.mmd", "flowchart TD\n  A-->B\n", T);
    putFile(root, "decision_log.md", "## 2026-12-25\n- decided\n", T + 5);
    putFile(root, "README.md", "# Readme\n", T);
    putFile(root, "overview.mermaid", "graph LR\n  X-->Y\n", T);
    putFile(root, "docs/design.md", "# Design\n", T + 20);
    putFile(root, "docs/flow.mmd", "graph TD\n  A-->B\n", T);
    putFile(root, "diagrams/net.mermaid", "graph TD\n  N-->M\n", T + 15);
    putFile(root, "specs/exact-limit.md", Buffer.alloc(524_288, 0x61), T - 5);

    // Excluded files:
    // - nested deeper than shallow
    putFile(root, "specs/sub/deep.md", "# Deep\n", T + 50);
    putFile(root, "docs/sub/deep.md", "# Deep doc\n", T + 50);
    putFile(root, "notes/deep.md", "# Other dir\n", T + 50);
    // - wrong extension (including .md inside diagrams/)
    putFile(root, "specs/notes.txt", "plain\n", T + 50);
    putFile(root, "diagrams/notes.md", "# Not diagram ext\n", T + 50);
    putFile(root, "secrets.env", "SECRET=1\n", T + 50);
    // - dotfiles
    putFile(root, ".hidden.md", "# Hidden\n", T + 50);
    putFile(root, "specs/.secret.md", "# Secret\n", T + 50);
    putFile(root, "docs/.dot.mmd", "graph TD\n", T + 50);
    // - state/ directory
    putFile(root, "state/private.md", "# State\n", T + 50);
    // - binary (NUL byte) and > 512 KiB
    putFile(root, "specs/binary.md", Buffer.from([0x23, 0x20, 0x00, 0x62]), T + 50);
    putFile(root, "specs/oversize.md", Buffer.alloc(524_289, 0x61), T + 50);
    // - symlinks
    const externalFile = putFile(outside, "leak.md", "# Leak\n", T + 50);
    fs.symlinkSync(externalFile, path.join(root, "specs", "symlink.md"));
    fs.symlinkSync(path.join(root, "README.md"), path.join(root, "docs", "local-link.md"));

    const result = await discoverArtifactsFromDisk(root);

    assert.deepEqual(result.starred, []);
    assert.deepEqual(
      result.specs.map((e) => e.path),
      ["specs/b.md", "specs/a.md", "specs/arch.mmd", "specs/exact-limit.md"],
    );
    assert.ok(result.decision_log);
    assert.equal(result.decision_log.path, "decision_log.md");
    assert.equal(Date.parse(result.decision_log.mtime), (T + 5) * 1000);
    assert.deepEqual(
      result.docs.map((e) => e.path),
      ["docs/design.md", "diagrams/net.mermaid", "README.md", "docs/flow.mmd", "overview.mermaid"],
    );
    for (const entry of [...result.specs, ...result.docs, result.decision_log]) {
      assert.ok(Number.isFinite(Date.parse(entry.mtime)), `invalid mtime for ${entry.path}: ${entry.mtime}`);
    }
  });

  it("D34: excludes symlinked specs/ or docs/ directories and handles empty directory cleanly", async () => {
    const root = makeTempDir();
    const externalSpecs = makeTempDir();
    putFile(externalSpecs, "outside.md", "# Outside\n", 1_767_225_600);
    fs.symlinkSync(externalSpecs, path.join(root, "specs"));

    const result = await discoverArtifactsFromDisk(root);
    assert.deepEqual(result, {
      specs: [],
      decision_log: null,
      docs: [],
      starred: [],
    });
  });
});

describe("D34/D35: resolveArtifactAbsPath", () => {
  it("D34/D35: resolves ArtifactEntry, relative StarredArtifactEntry, and absolute StarredArtifactEntry", () => {
    assert.equal(
      resolveArtifactAbsPath({ path: "specs/feature.md", mtime: "2026-12-25T10:00:00Z" }, "/work/app"),
      path.join("/work/app", "specs/feature.md"),
    );
    assert.equal(
      resolveArtifactAbsPath(
        { kind: "path", value: "docs/design.md", mtime: "2026-12-25T10:00:00Z", missing: false },
        "/work/app",
      ),
      path.join("/work/app", "docs/design.md"),
    );
    assert.equal(
      resolveArtifactAbsPath(
        { kind: "abs", value: "/opt/shared/report.md", mtime: null, missing: true },
        "/work/app",
      ),
      "/opt/shared/report.md",
    );
  });
});

describe("D36: isSpecFilePath", () => {
  it("D36: identifies Markdown files under specs/ or in knownSpecs and rejects non-Markdown and non-spec files", () => {
    assert.equal(isSpecFilePath("/work/app/specs/vscode-ext-batch.md", "/work/app"), true);
    assert.equal(isSpecFilePath("/work/app/specs/nested/plan.md", "/work/app"), true);
    assert.equal(isSpecFilePath("/work/app/specs/notes.txt", "/work/app"), false);
    assert.equal(isSpecFilePath("/work/app/specs/diagram.mmd", "/work/app"), false);
    assert.equal(isSpecFilePath("/work/app/README.md", "/work/app"), false);
    assert.equal(isSpecFilePath("/work/app/docs/design.md", "/work/app"), false);
    assert.equal(isSpecFilePath("/work/app/src/index.ts", "/work/app"), false);

    // Explicit knownSpecs membership (relative or absolute .md path)
    assert.equal(
      isSpecFilePath("/work/app/docs/custom-spec.md", "/work/app", ["docs/custom-spec.md"]),
      true,
    );
    assert.equal(
      isSpecFilePath("/work/app/docs/custom-spec.md", "/work/app", ["/work/app/docs/custom-spec.md"]),
      true,
    );
    // Non-Markdown listed in knownSpecs is still not a Markdown spec
    assert.equal(
      isSpecFilePath("/work/app/specs/flow.mmd", "/work/app", ["specs/flow.mmd"]),
      false,
    );

    // Non-spec path with null sessionDir returns false
    assert.equal(isSpecFilePath("/work/app/README.md", null), false);
    assert.equal(isSpecFilePath("/work/app/src/index.ts", null), false);
  });
});
