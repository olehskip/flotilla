"""Tests for specs/vscode-ext.md D1, D7, and D8: Node unit suite, real serve e2e, VSIX packaging, and properties."""

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from functools import partial
from pathlib import Path

import pytest
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import lines, post, start
from flotilla.control import format_questions
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import mcp_session

VSCODE_EXT = REPO / "vscode-ext"
PACKAGE_VSIX = VSCODE_EXT / "scripts" / "package_vsix.py"

HAS_NODE = shutil.which("node") is not None


def _find_tsc_and_node_modules() -> tuple[Path, Path] | None:
    """Locate the TypeScript compiler and its sibling node_modules directory."""
    candidates = [
        VSCODE_EXT / "node_modules",
        REPO / "frontend" / "node_modules",
        Path.home() / "flotilla" / "frontend" / "node_modules",
    ]
    for nm in candidates:
        tsc = nm / ".bin" / "tsc"
        if tsc.is_file() and (nm / "@types").is_dir():
            return tsc, nm
    return None


HAS_TSC = _find_tsc_and_node_modules() is not None
needs_node_ts = pytest.mark.skipif(not (HAS_NODE and HAS_TSC), reason="node or typescript/@types not available")


@pytest.fixture(scope="session")
def vscode_build(tmp_path_factory, worker_id) -> Path:
    """Publish one compiled extension for all readers in this pytest run."""
    found = _find_tsc_and_node_modules()
    assert found is not None, "tsc and @types not found in vscode-ext, ../frontend, or ~/flotilla/frontend"
    tsc, nm = found
    base = tmp_path_factory.getbasetemp()
    if worker_id != "master":
        base = base.parent  # xdist puts each worker below this run's base.
    extension = base / "vscode-build"
    with (base / "vscode-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not extension.is_dir():
            with tempfile.TemporaryDirectory(dir=base) as temp:
                staging = Path(temp) / "vscode-ext"
                res = subprocess.run(
                    [
                        str(tsc),
                        "-p",
                        str(VSCODE_EXT / "tsconfig.json"),
                        "--typeRoots",
                        str(nm / "@types"),
                        "--outDir",
                        str(staging / "out"),
                    ],
                    cwd=VSCODE_EXT,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert res.returncode == 0, f"tsc compile failed:\n{res.stdout}\n{res.stderr}"
                for name in ("package.json", "README.md"):
                    shutil.copy2(VSCODE_EXT / name, staging / name)
                (staging / "scripts").mkdir()
                shutil.copy2(PACKAGE_VSIX, staging / "scripts" / PACKAGE_VSIX.name)
                staging.rename(extension)
    return extension


_WORKER_SCRIPT = r"""
const readline = require("node:readline");
const path = require("node:path");
const outDir = process.argv[1];
const socketMod = require(path.join(outDir, "socket.js"));
const matchingMod = require(path.join(outDir, "matching.js"));
const formattingMod = require(path.join(outDir, "formatting.js"));
const branchReviewMod = require(path.join(outDir, "branchReview.js"));

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  try {
    const req = JSON.parse(line);
    let result;
    if (req.op === "matchSession") {
      const aliasMap = req.aliases || {};
      const realpath = (p) => {
        for (const [link, target] of Object.entries(aliasMap)) {
          if (p === link || p.startsWith(link + "/")) {
            return target + p.slice(link.length);
          }
        }
        return p;
      };
      result = matchingMod.matchSession(req.sessions, req.targetPaths, req.pinnedName ?? null, realpath);
    } else if (req.op === "parseQuestions") {
      result = socketMod.parseQuestions(req.text);
    } else if (req.op === "formatFences") {
      result = {
        selection: formattingMod.formatSelectionMessage({
          relPath: "src/a.md",
          startLine: 1,
          endLine: 3,
          languageId: "markdown",
          code: req.code,
          note: "check",
        }),
        diagnostic: formattingMod.formatDiagnosticMessage({
          relPath: "src/a.md",
          line: 2,
          severity: "Error",
          source: "lint",
          code: "E1",
          message: "bad",
          languageId: "markdown",
          startContextLine: 1,
          contextLines: req.code.split("\n"),
        }),
        review: formattingMod.formatReviewComments(
          [
            {
              id: "1",
              filePath: "/w/app/src/a.md",
              startLine: 1,
              endLine: 2,
              body: "fix snippet",
              languageId: "markdown",
              codeSnippet: req.code,
            },
          ],
          "/w/app",
        ),
      };
    } else if (req.op === "mergeChangedFiles") {
      const numstat = new Map(Object.entries(req.numstat || {}));
      const fingerprints = new Map(Object.entries(req.fingerprints || {}));
      const untrackedStats = req.untrackedStats ? new Map(Object.entries(req.untrackedStats)) : undefined;
      result = branchReviewMod.mergeChangedFiles(
        req.nameStatus,
        numstat,
        req.untrackedPaths,
        fingerprints,
        untrackedStats,
      );
    } else if (req.op === "viewedFilesCheck") {
      const fpOf = (b64) =>
        b64 === null ? branchReviewMod.fingerprintContent(null) : branchReviewMod.fingerprintContent(Buffer.from(b64, "base64"));
      const store = new branchReviewMod.ViewedFilesStore();
      for (const [relPath, b64] of req.initialFiles) {
        store.markViewed(relPath, fpOf(b64));
      }
      const storeJson = store.toJSON();
      const restored = new branchReviewMod.ViewedFilesStore(storeJson);
      const restoredJson = restored.toJSON();
      const afterWithFp = req.afterFiles.map(([relPath, b64]) => ({ relPath, fingerprint: fpOf(b64) }));
      result = {
        storeJson,
        restoredJson,
        afterStates: afterWithFp.map(({ relPath, fingerprint }) => ({
          relPath,
          storeViewed: store.isViewed(relPath, fingerprint),
          restoredViewed: restored.isViewed(relPath, fingerprint),
        })),
        countViewed: restored.countViewed(afterWithFp),
      };
    } else {
      throw new Error("unknown op: " + req.op);
    }
    process.stdout.write(JSON.stringify({ ok: true, result }) + "\n");
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(err && err.stack ? err.stack : err) }) + "\n");
  }
});
"""


class _NodeExtWorker:
    """Persistent Node process that invokes compiled vscode-ext/out/*.js functions over JSON lines."""

    def __init__(self, out_dir: Path) -> None:
        self._proc = subprocess.Popen(
            ["node", "-e", _WORKER_SCRIPT, str(out_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def call(self, payload: dict) -> object:
        """Send one request dict and return its decoded JSON result."""
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"node worker exited unexpectedly: {stderr}")
        reply = json.loads(line)
        assert reply.get("ok"), reply.get("error")
        return reply["result"]

    def close(self) -> None:
        """Terminate the background Node process."""
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()


@pytest.fixture(scope="session")
def node_worker(vscode_build):
    """Keep a separate Node process for this pytest worker's property examples."""
    worker = _NodeExtWorker(vscode_build / "out")
    try:
        yield worker
    finally:
        worker.close()


# ---- D7: Manifest, tsconfig, npm scripts, and VSIX packaging


def test_d7_package_json_manifest_commands_and_comment_menus():
    """D5/D7: package.json declares exact manifest metadata, zero runtime deps, commands, settings, and scoped comment menus."""
    pkg = json.loads((VSCODE_EXT / "package.json").read_text())
    assert pkg["name"] == "flotilla-vscode"
    assert pkg["publisher"] == "flotilla"
    assert pkg["license"] == "AGPL-3.0-only"
    assert pkg["extensionKind"] == ["workspace"]
    assert pkg["activationEvents"] == ["onStartupFinished"]
    assert pkg["main"] == "./out/extension.js"
    assert pkg["engines"]["vscode"] == "^1.95.0"
    assert not pkg.get("dependencies"), f"runtime dependencies must be empty: {pkg.get('dependencies')}"

    contributes = pkg["contributes"]
    props = contributes["configuration"]["properties"]
    assert props["flotilla.home"]["default"] == ""
    assert props["flotilla.home"].get("scope") == "machine-overridable"
    assert props["flotilla.boardUrl"]["default"] == "http://127.0.0.1:8005"
    assert props["flotilla.boardUrl"].get("scope") == "machine-overridable"
    assert props["flotilla.pollIntervalMs"]["default"] == 3000
    assert props["flotilla.notifyQuestions"]["default"] == "matched"

    assert contributes["views"]["scm"] == [
        {"id": "flotilla.reviewInbox", "name": "Flotilla Ready for Review"},
        {"id": "flotilla.branchReview", "name": "Flotilla Branch Review"},
        {"id": "flotilla.sessionFiles", "name": "Flotilla Specs & Starred"},
    ]

    expected_commands = {
        "flotilla.showMenu",
        "flotilla.switchSession",
        "flotilla.openInBrowser",
        "flotilla.refresh",
        "flotilla.sendSelection",
        "flotilla.addSelectionToReview",
        "flotilla.addResourceToReview",
        "flotilla.sendDiagnostic",
        "flotilla.addReviewComment",
        "flotilla.editReviewComment",
        "flotilla.saveReviewComment",
        "flotilla.cancelEditReviewComment",
        "flotilla.deleteReviewComment",
        "flotilla.sendSingleReviewComment",
        "flotilla.sendReviewComments",
        "flotilla.clearReviewComments",
        "flotilla.toggleReviewComments",
        "flotilla.showReviewComments",
        "flotilla.answerQuestion",
        "flotilla.openAllBranchDiffs",
        "flotilla.pickReviewBase",
        "flotilla.refreshBranchReview",
        "flotilla.openBranchDiff",
        "flotilla.diffBranches",
        "flotilla.pickReviewRepo",
        "flotilla.toggleReviewDiffMode",
    }
    commands_by_id = {c["command"]: c for c in contributes["commands"]}
    declared_commands = set(commands_by_id)
    assert expected_commands.issubset(declared_commands), expected_commands - declared_commands
    assert commands_by_id["flotilla.addSelectionToReview"]["title"] == "Add Selection to Review"
    assert commands_by_id["flotilla.addResourceToReview"]["title"] == "Add to Review"
    assert commands_by_id["flotilla.sendSingleReviewComment"].get("icon") == "$(reply)"
    assert commands_by_id["flotilla.sendReviewComments"].get("icon") == "$(send)"
    assert commands_by_id["flotilla.toggleReviewComments"].get("icon") == "$(eye-closed)"
    assert commands_by_id["flotilla.showReviewComments"].get("icon") == "$(eye)"
    assert commands_by_id["flotilla.openAllBranchDiffs"]["title"] == "Open All Changes"
    assert commands_by_id["flotilla.openAllBranchDiffs"].get("icon") == "$(diff-multiple)"
    assert commands_by_id["flotilla.pickReviewBase"]["title"] == "Pick Review Base Branch"
    assert commands_by_id["flotilla.pickReviewBase"].get("icon") == "$(git-branch)"
    assert commands_by_id["flotilla.refreshBranchReview"]["title"] == "Refresh Branch Review"
    assert commands_by_id["flotilla.refreshBranchReview"].get("icon") == "$(refresh)"
    assert commands_by_id["flotilla.openBranchDiff"]["title"] == "Open Branch Diff"
    assert commands_by_id["flotilla.diffBranches"]["title"] == "Diff Two Branches"
    assert commands_by_id["flotilla.diffBranches"]["category"] == "Flotilla"
    assert commands_by_id["flotilla.diffBranches"].get("icon") == "$(git-compare)"
    assert commands_by_id["flotilla.pickReviewRepo"]["title"] == "Select Review Repository"
    assert commands_by_id["flotilla.pickReviewRepo"]["category"] == "Flotilla"
    assert commands_by_id["flotilla.pickReviewRepo"].get("icon") == "$(repo)"

    mode_titles = {"Compare since split point", "Compare tips"}
    mode_commands = {cmd for cmd, meta in commands_by_id.items() if meta["title"] in mode_titles}
    keybindings = contributes["keybindings"]
    sel_kb = [k for k in keybindings if k.get("command") == "flotilla.sendSelection"]
    assert len(sel_kb) == 1
    assert sel_kb[0]["key"] == "ctrl+alt+f"
    assert sel_kb[0]["mac"] == "cmd+alt+f"
    assert sel_kb[0]["when"] == "editorTextFocus"

    review_sel_kb = [k for k in keybindings if k.get("command") == "flotilla.addSelectionToReview"]
    assert len(review_sel_kb) == 1
    assert review_sel_kb[0]["key"] == "ctrl+alt+r"
    assert review_sel_kb[0]["mac"] == "cmd+alt+r"
    assert review_sel_kb[0]["when"] == "editorTextFocus"

    menus = contributes["menus"]
    editor_title = [
        (e.get("command"), e.get("when"), e.get("group"))
        for e in menus.get("editor/title", [])
        if e.get("command") not in mode_commands | {"flotilla.reloadBranchDiff", "flotilla.toggleReviewDiffMode"}
    ]
    assert editor_title == [
        (
            "flotilla.toggleReviewComments",
            "flotilla.hasReviewComments && !flotilla.reviewCommentsHidden",
            "navigation@1",
        ),
        (
            "flotilla.showReviewComments",
            "flotilla.hasReviewComments && flotilla.reviewCommentsHidden",
            "navigation@1",
        ),
        (
            "flotilla.sendReviewComments",
            "flotilla.hasReviewComments",
            "navigation@2",
        ),
        ("flotilla.openMrInGitLab", "(isInDiffEditor || resourceScheme == flotilla-base || activeEditor == multiDiffEditor) && flotilla.hasActiveMr", "navigation@5"),
    ]

    editor_ctx = menus["editor/context"]
    assert sorted(e["command"] for e in editor_ctx) == [
        "flotilla.addSelectionToReview",
        "flotilla.sendDiagnostic",
        "flotilla.sendSelection",
    ]
    for entry in editor_ctx:
        assert "when" not in entry
        if entry["command"] == "flotilla.addSelectionToReview":
            assert entry["group"] == "flotilla@2"

    assert [entry["command"] for entry in menus["comments/commentThread/title"]] == [
        "flotilla.showReviewThreadFix", "flotilla.markReviewThreadReady",
        "flotilla.resolveReviewThread", "flotilla.dismissReviewThread",
    ]

    comment_menu_keys = [k for k in menus if k.startswith("comments/")]
    assert comment_menu_keys, "expected comments/* menu entries"
    for menu_key in comment_menu_keys:
        for entry in menus[menu_key]:
            assert "commentController == flotilla-review" in entry.get("when", ""), (menu_key, entry)
            assert str(entry.get("group", "")).startswith("inline@"), (menu_key, entry)

    comment_title_pairs = [
        (int(str(e["group"]).split("@", 1)[1]), e["command"])
        for e in menus["comments/comment/title"]
    ]
    assert comment_title_pairs == [
        (1, "flotilla.sendSingleReviewComment"),
        (2, "flotilla.sendReviewComments"),
        (3, "flotilla.toggleReviewComments"),
        (4, "flotilla.editReviewComment"),
        (5, "flotilla.deleteReviewComment"),
    ]

    comment_ctx_cmds = {e["command"] for e in menus["comments/comment/context"]}
    assert {"flotilla.saveReviewComment", "flotilla.cancelEditReviewComment"}.issubset(comment_ctx_cmds)

    view_title_entries = menus.get("view/title", [])
    view_title_cmds = [e.get("command") for e in view_title_entries]
    assert len(view_title_cmds) == len(set(view_title_cmds)), view_title_cmds
    view_title_by_cmd = {e.get("command"): (e.get("when"), e.get("group")) for e in view_title_entries}
    expected_view_title_when = {
        "flotilla.toggleReviewGrouping": "view == flotilla.branchReview",
        "flotilla.manageReviewComments": "view == flotilla.branchReview",
        "flotilla.openAllBranchDiffs": "view == flotilla.branchReview",
        "flotilla.diffBranches": "view == flotilla.branchReview",
        "flotilla.pickReviewRepo": "view == flotilla.branchReview",
        "flotilla.pickReviewBase": "view == flotilla.branchReview",
        "flotilla.refreshBranchReview": "view == flotilla.branchReview",
        "flotilla.sendReviewComments": "view == flotilla.branchReview && flotilla.hasReviewComments",
        "flotilla.openGitLabMr": "view == flotilla.branchReview",
        "flotilla.openMrInGitLab": "view == flotilla.branchReview && flotilla.hasActiveMr",
        "flotilla.finishReviewRound": "view == flotilla.branchReview",
        "flotilla.reviewNewChanges": "view == flotilla.branchReview && flotilla.hasReviewRound && !flotilla.reviewingNewChanges",
        "flotilla.showFullBranchReview": "view == flotilla.branchReview && flotilla.reviewingNewChanges",
        "flotilla.refreshReviewInbox": "view == flotilla.reviewInbox",
        "flotilla.refreshSessionFiles": "view == flotilla.sessionFiles",
    }
    assert set(view_title_by_cmd) - mode_commands == set(expected_view_title_when), view_title_by_cmd
    for cmd, expected_when in expected_view_title_when.items():
        when, group = view_title_by_cmd[cmd]
        assert when == expected_when, (cmd, when)
        assert re.match(r"^navigation@\d+$", str(group or "")), (cmd, group)

    view_item_ctx = [
        (e.get("command"), e.get("when"), e.get("group"))
        for e in menus.get("view/item/context", [])
    ]
    assert view_item_ctx == [
        (
            "flotilla.addResourceToReview",
            "view == flotilla.branchReview && viewItem != reviewFolder",
            "flotilla@1",
        ),
        ("flotilla.dismissReviewInboxItem", "view == flotilla.reviewInbox && viewItem == reviewInboxItem", "inline@1"),
        ("flotilla.addResourceToReview", "view == flotilla.sessionFiles && viewItem != sessionFileGroup", "flotilla@1"),
    ]

    explorer_ctx = [
        (e.get("command"), e.get("when"), e.get("group"))
        for e in menus.get("explorer/context", [])
    ]
    assert explorer_ctx == [
        ("flotilla.addResourceToReview", None, "flotilla@1"),
    ]

    palette_when = {e["command"]: e.get("when") for e in menus.get("commandPalette", [])}
    for hidden_cmd in (
        "flotilla.addReviewComment",
        "flotilla.editReviewComment",
        "flotilla.saveReviewComment",
        "flotilla.cancelEditReviewComment",
        "flotilla.deleteReviewComment",
        "flotilla.sendSingleReviewComment",
        "flotilla.showReviewComments",
        "flotilla.openBranchDiff",
    ):
        assert palette_when.get(hidden_cmd) == "false", (hidden_cmd, palette_when.get(hidden_cmd))
    assert palette_when.get("flotilla.toggleReviewComments") == "flotilla.hasReviewComments"
    for visible_cmd in ("flotilla.diffBranches", "flotilla.pickReviewRepo"):
        assert palette_when.get(visible_cmd) != "false", (visible_cmd, palette_when.get(visible_cmd))


def test_extension_has_no_runtime_dependencies():
    """Keep the extension free of runtime dependencies."""
    pkg = json.loads((VSCODE_EXT / "package.json").read_text())
    assert not pkg.get("dependencies"), f"runtime dependencies must be empty: {pkg.get('dependencies')}"


def test_d7_tsconfig_uses_node16_and_node_types():
    """D7: tsconfig.json uses Node16 module/moduleResolution and types: ['node'] for TypeScript 6 compatibility."""
    raw = (VSCODE_EXT / "tsconfig.json").read_text()
    cleaned = re.sub(r"//[^\n]*", "", raw)
    tsconfig = json.loads(cleaned)
    opts = tsconfig["compilerOptions"]
    assert opts["module"] == "Node16"
    assert opts["moduleResolution"] == "Node16"
    assert opts["types"] == ["node"]


@needs_node_ts
def test_d7_npm_typecheck_compile_and_node_test_suite(tmp_path):
    """D7: npm run typecheck, npm run compile, and npm test inside vscode-ext/ all exit 0 with zero npm install."""
    extension = tmp_path / "vscode-ext"
    shutil.copytree(VSCODE_EXT, extension, ignore=shutil.ignore_patterns("out", "dist", "node_modules"))
    for directory in ("vscode-ext", "frontend"):
        node_modules = REPO / directory / "node_modules"
        if node_modules.is_dir():
            link = tmp_path / directory / "node_modules"
            link.parent.mkdir(exist_ok=True)
            link.symlink_to(node_modules, target_is_directory=True)
    for script in ("typecheck", "compile", "test"):
        res = subprocess.run(
            ["npm", "run", script],
            cwd=extension,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert res.returncode == 0, f"npm run {script} failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


@needs_node_ts
def test_d7_package_vsix_valid_opc_archive_and_missing_build_error(tmp_path, vscode_build):
    """D7: package_vsix.py writes a valid OPC .vsix excluding tests/node_modules and exits 1 when out/extension.js is missing."""
    out_vsix = tmp_path / "flotilla-vscode.vsix"
    res = subprocess.run(
        [sys.executable, str(vscode_build / "scripts" / PACKAGE_VSIX.name), "--out", str(out_vsix)],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert str(out_vsix) in res.stdout
    assert out_vsix.is_file()

    pkg = json.loads((VSCODE_EXT / "package.json").read_text())
    with zipfile.ZipFile(out_vsix, "r") as zf:
        names = set(zf.namelist())
        assert "[Content_Types].xml" in names
        assert "extension.vsixmanifest" in names
        assert "extension/package.json" in names
        for mod in ("extension.js", "socket.js", "matching.js", "formatting.js", "branchReview.js"):
            assert f"extension/out/{mod}" in names, names
        assert not any(n.startswith("extension/out/test/") or "/test/" in n for n in names), names
        assert not any("node_modules/" in n for n in names), names

        # Validate [Content_Types].xml has dotless Extension attributes including js, json, vsixmanifest.
        ct_root = ET.fromstring(zf.read("[Content_Types].xml"))
        extensions = {el.attrib["Extension"] for el in ct_root if "Extension" in el.attrib}
        assert {"js", "json", "vsixmanifest"}.issubset(extensions), extensions
        assert all(not ext.startswith(".") for ext in extensions), extensions

        # Validate extension.vsixmanifest Identity matches package.json.
        man_root = ET.fromstring(zf.read("extension.vsixmanifest"))
        identities = [el for el in man_root.iter() if el.tag.endswith("Identity")]
        assert len(identities) == 1
        ident = identities[0].attrib
        assert ident["Publisher"] == pkg["publisher"]
        assert ident["Id"] == pkg["name"]
        assert ident["Version"] == pkg["version"]

    # Missing out/extension.js must exit 1 with an error message on stderr.
    stub_ext = tmp_path / "vscode-ext-missing"
    (stub_ext / "scripts").mkdir(parents=True)
    shutil.copy2(VSCODE_EXT / "package.json", stub_ext / "package.json")
    shutil.copy2(PACKAGE_VSIX, stub_ext / "scripts" / "package_vsix.py")
    bad = subprocess.run(
        [sys.executable, str(stub_ext / "scripts" / "package_vsix.py"), "--out", str(tmp_path / "fail.vsix")],
        cwd=str(stub_ext),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad.returncode == 1, (bad.returncode, bad.stdout, bad.stderr)
    assert bad.stderr.strip(), "expected error message on stderr when out/extension.js is missing"


@needs_node_ts
def test_d7_real_git_branch_review_e2e(tmp_path, vscode_build):
    """D7: compiled out/branchReview.js works end-to-end against a real Git repo with all change kinds and single-file auto-uncheck."""
    out_dir = vscode_build / "out"
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
        return res.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Flotilla Test")
    git("config", "user.email", "test@flotilla.local")

    (repo / "mod.txt").write_text("line1\nline2\n")
    (repo / "del.txt").write_text("remove me\n")
    (repo / "old name.txt").write_text("rename me\nline2\n")
    (repo / "img.bin").write_bytes(b"\x89PNG\x00\x01\x02")
    git("add", "-A")
    git("commit", "-m", "initial")
    main_sha = git("rev-parse", "HEAD")

    git("checkout", "-b", "feat")
    mod_new = b"line1\nline2-edited\nline3\n"
    added_new = b"hello\nworld\n"
    img_new = b"\x89PNG\x00\x09\x08\x07"
    untracked_new = b"u1\nu2\n"
    (repo / "mod.txt").write_bytes(mod_new)
    (repo / "del.txt").unlink()
    (repo / "old name.txt").rename(repo / "new name.txt")
    (repo / "added.txt").write_bytes(added_new)
    (repo / "img.bin").write_bytes(img_new)
    git("add", "-A")
    git("commit", "-m", "feature changes")
    (repo / "untracked.txt").write_bytes(untracked_new)

    expected_hashes = {
        "added.txt": hashlib.sha256(added_new).hexdigest(),
        "img.bin": hashlib.sha256(img_new).hexdigest(),
        "mod.txt": hashlib.sha256(mod_new).hexdigest(),
        "new name.txt": hashlib.sha256(b"rename me\nline2\n").hexdigest(),
        "untracked.txt": hashlib.sha256(untracked_new).hexdigest(),
    }

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const br = require(path.join(process.argv[1], "branchReview.js"));

(async () => {
  const repoRoot = fs.realpathSync(process.argv[2]);
  const mainSha = process.argv[3];
  const expectedHashes = JSON.parse(process.argv[4]);

  assert.deepEqual(await br.listBranches(repoRoot), ["feat", "main"]);

  const snap = await br.loadBranchReview(repoRoot);
  assert.ok(snap);
  assert.equal(fs.realpathSync(snap.repoRoot), repoRoot);
  assert.equal(snap.branch, "feat");
  assert.equal(snap.baseBranch, "main");
  assert.equal(snap.diffMode, "tips");
  assert.equal(snap.baseCommit, mainSha);
  assert.equal(snap.leftCommit, mainSha);
  const headSha = require("node:child_process").execFileSync(
    "git", ["rev-parse", "HEAD"], { cwd: repoRoot, encoding: "utf8" }
  ).trim();
  assert.equal(snap.headCommit, headSha);
  assert.equal(snap.targetBranch, null);
  assert.equal(snap.targetCommit, null);
  assert.deepEqual(snap.files, [
    { relPath: "added.txt", status: "A", added: 2, removed: 0, fingerprint: expectedHashes["added.txt"] },
    { relPath: "del.txt", status: "D", added: 0, removed: 1, fingerprint: "deleted" },
    { relPath: "img.bin", status: "M", added: null, removed: null, fingerprint: expectedHashes["img.bin"] },
    { relPath: "mod.txt", status: "M", added: 2, removed: 1, fingerprint: expectedHashes["mod.txt"] },
    {
      relPath: "new name.txt",
      oldPath: "old name.txt",
      status: "R",
      added: 0,
      removed: 0,
      fingerprint: expectedHashes["new name.txt"],
    },
    { relPath: "untracked.txt", status: "U", added: 2, removed: 0, fingerprint: expectedHashes["untracked.txt"] },
  ]);

  const baseModQuery = br.buildBaseUriComponents({ repoRoot, ref: mainSha, relPath: "mod.txt" }).query;
  assert.equal(await br.loadBaseFileContent(baseModQuery), "line1\nline2\n");
  const baseRenamedQuery = br.buildBaseUriComponents({ repoRoot, ref: mainSha, relPath: "old name.txt" }).query;
  assert.equal(await br.loadBaseFileContent(baseRenamedQuery), "rename me\nline2\n");
  const emptyQuery = br.buildBaseUriComponents({ repoRoot, ref: mainSha, relPath: "added.txt", empty: true }).query;
  assert.equal(await br.loadBaseFileContent(emptyQuery), "");

  // Mark all 6 files viewed, edit only mod.txt on disk, reload, and verify only mod.txt unchecks.
  const store = new br.ViewedFilesStore();
  for (const f of snap.files) {
    store.markViewed(f.relPath, f.fingerprint);
  }
  assert.equal(store.countViewed(snap.files), 6);

  fs.writeFileSync(path.join(repoRoot, "mod.txt"), "line1\nchanged again\n");
  const snap2 = await br.loadBranchReview(repoRoot);
  assert.ok(snap2);
  assert.equal(store.countViewed(snap2.files), 5);
  for (const f of snap2.files) {
    assert.equal(store.isViewed(f.relPath, f.fingerprint), f.relPath !== "mod.txt", f.relPath);
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run(
        ["node", "-e", script, str(out_dir), str(repo), main_sha, json.dumps(expected_hashes)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"real-git e2e failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


# ---- D1: End-to-end against real flotilla serve (AF_UNIX state/flotilla.sock)


@needs_screen
@needs_node_ts
def test_d1_e2e_flotilla_client_against_real_serve(mc, vscode_build):
    """D1: FlotillaClient talks to real flotilla serve's state/flotilla.sock for board (including isolated), send, questions, answer, and error mapping."""
    out_dir = vscode_build / "out"
    start(mc)

    alpha, _, client_alpha = mcp_session(mc, "alpha")
    status, body = post(
        mc,
        f"/api/sessions/{alpha}/agents",
        {"name": "iso-child", "title": "Isolated Child", "isolated": True, "notify_parent": False},
    )
    assert status in (200, 201), (status, body)
    mc.wait_session("iso-child", {"running": True}, timeout=20)

    q_single = client_alpha.call(
        "ask_user",
        question="Pick database?",
        options=["postgres", "sqlite"],
        multi=False,
    )["id"]
    q_multi = client_alpha.call(
        "ask_user",
        question="Pick features?",
        options=["Option A", "Option B"],
        multi=True,
    )["id"]

    script = r"""
const assert = require("node:assert/strict");
const path = require("node:path");
const { FlotillaClient, FlotillaSocketError } = require(path.join(process.argv[1], "socket.js"));

(async () => {
  const sockPath = process.argv[2];
  const qSingle = process.argv[3];
  const qMulti = process.argv[4];
  const missingSock = process.argv[5];

  const client = new FlotillaClient(sockPath, 5000);

  // 1. board() returns both normal and isolated sessions.
  const board = await client.board();
  assert.ok(board.sessions.alpha, "alpha should be on board");
  assert.ok(board.sessions["iso-child"], "isolated child session should be visible on board");
  assert.equal(board.sessions.alpha.running, true);
  assert.equal(board.sessions.alpha.kind, "sdk");

  // 2. send() queues message and returns "queued <id> for alpha".
  const sendRes = await client.send("alpha", "hello from vscode-ext");
  assert.match(sendRes, /^queued \S+ for alpha$/);

  // 3. questions() returns both open ask_user questions with exact fields.
  const openQs = await client.questions();
  assert.equal(openQs.length, 2);
  const byId = Object.fromEntries(openQs.map((q) => [q.id, q]));
  assert.equal(byId[qSingle].session, "alpha");
  assert.equal(byId[qSingle].multi, false);
  assert.equal(byId[qSingle].question, "Pick database?");
  assert.deepEqual(byId[qSingle].options, ["postgres", "sqlite"]);

  assert.equal(byId[qMulti].session, "alpha");
  assert.equal(byId[qMulti].multi, true);
  assert.equal(byId[qMulti].question, "Pick features?");
  assert.deepEqual(byId[qMulti].options, ["Option A", "Option B"]);

  // 4. answer() works for single-choice index and multi-select array.
  const a1 = await client.answer(qSingle, "1");
  assert.equal(a1, `answered ${qSingle} (alpha): postgres`);
  const a2 = await client.answer(qMulti, ["Option A", "Option B"]);
  assert.equal(a2, `answered ${qMulti} (alpha): Option A, Option B`);

  // 5. questions() returns [] once all are answered.
  assert.deepEqual(await client.questions(), []);

  // 6. Refused errors (unknown session and already-answered question) map to kind "refused".
  await assert.rejects(
    () => client.send("no-such-session", "hi"),
    (err) => err instanceof FlotillaSocketError && err.kind === "refused" && err.code === 2,
  );
  await assert.rejects(
    () => client.answer(qSingle, "1"),
    (err) => err instanceof FlotillaSocketError && err.kind === "refused" && err.code === 2,
  );

  // 7. Missing socket maps to kind "down".
  const downClient = new FlotillaClient(missingSock, 1000);
  await assert.rejects(
    () => downClient.board(),
    (err) => err instanceof FlotillaSocketError && err.kind === "down",
  );
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run(
        ["node", "-e", script, str(out_dir), str(mc.sock), q_single, q_multi, str(mc.tmp("nope.sock"))],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"Node e2e failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert wait_for(lambda: "hello from vscode-ext" in lines(mc, f"flotilla_{alpha}"), 15, 0.1)


# ---- D8: Hypothesis property tests

_SEGMENT = st.sampled_from(["a", "b", "app", "app-wt", "app_2", "pkg", "src", "sub", "x"])


def _is_ancestor(parent_dir: str, target_path: str) -> bool:
    """Return whether canonical POSIX parent_dir contains target_path at a '/' boundary."""
    p = parent_dir.rstrip("/") or "/"
    t = target_path.rstrip("/") or "/"
    if p == "/":
        return True
    return t == p or t.startswith(p + "/")


@needs_node_ts
@given(
    session_specs=st.lists(
        st.tuples(
            st.lists(_SEGMENT, min_size=1, max_size=4),
            st.booleans(),
            st.booleans(),
            st.sampled_from(["sdk", "screen"]),
        ),
        min_size=0,
        max_size=6,
    ),
    target_segs=st.lists(st.lists(_SEGMENT, min_size=1, max_size=5), min_size=1, max_size=3),
    symlink_seg=st.lists(_SEGMENT, min_size=1, max_size=2),
)
def test_d8_property_session_matching_containment_specificity_and_symlinks(
    node_worker, session_specs, target_segs, symlink_seg
):
    """D8: matchSession obeys '/' containment, maximal canonical dir specificity, and symlink equivalence."""
    sessions = {}
    for idx, (segs, running, hibernated, kind) in enumerate(session_specs):
        name = f"s{idx}"
        sessions[name] = {
            "dir": "/" + "/".join(segs),
            "running": running,
            "hibernated": hibernated,
            "status": "idle",
            "driver": "claude",
            "kind": kind,
        }

    canonical_targets = ["/" + "/".join(segs) for segs in target_segs]
    canonical_res = node_worker.call(
        {"op": "matchSession", "sessions": sessions, "targetPaths": canonical_targets, "aliases": {}}
    )
    assert isinstance(canonical_res, dict)

    # Check symlink invariance: alias the first target's prefix through /sym/... -> canonical prefix.
    first_prefix = "/" + "/".join(target_segs[0][: max(1, len(target_segs[0]) - 1)])
    sym_prefix = "/sym/" + "/".join(symlink_seg)
    aliases = {sym_prefix: first_prefix}
    symlinked_targets = [
        sym_prefix + t[len(first_prefix) :] if t == first_prefix or t.startswith(first_prefix + "/") else t
        for t in canonical_targets
    ]
    symlink_res = node_worker.call(
        {"op": "matchSession", "sessions": sessions, "targetPaths": symlinked_targets, "aliases": aliases}
    )
    assert symlink_res == canonical_res

    # Check containment and maximal canonical dir length for the first matched target path.
    first_matched_target = None
    matching_for_target: dict[str, int] = {}
    for target in canonical_targets:
        found = {name: len(s["dir"]) for name, s in sessions.items() if _is_ancestor(s["dir"], target)}
        if found:
            first_matched_target = target
            matching_for_target = found
            break

    if first_matched_target is None:
        assert canonical_res == {"kind": "none", "name": None, "session": None, "candidates": []}
    else:
        max_len = max(matching_for_target.values())
        assert canonical_res["kind"] in ("matched", "ambiguous")
        candidates = canonical_res["candidates"]
        assert len(candidates) >= 1
        for cand in candidates:
            cand_dir = sessions[cand]["dir"]
            assert _is_ancestor(cand_dir, first_matched_target), (cand_dir, first_matched_target)
            assert len(cand_dir) == max_len, (cand, cand_dir, matching_for_target)


_HEADER_RE = re.compile(r"^q\d+  .+  \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC(?:  \(multi\))?$")
_OPT_LINE_RE = re.compile(r"^  \d+\. ")

_SAFE_LINE = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")),
    min_size=1,
    max_size=40,
).map(lambda s: s.strip()).filter(lambda s: bool(s) and not _HEADER_RE.match(s))

_QUESTION_BODY = st.lists(
    st.lists(_SAFE_LINE, min_size=1, max_size=3).map("\n".join),
    min_size=1,
    max_size=3,
).map("\n\n".join)

_OPTION_STR = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")),
    min_size=1,
    max_size=30,
).map(lambda s: s.strip()).filter(bool)

_SESSION_NAME = st.one_of(
    st.none(),
    st.from_regex(r"[a-z][a-z0-9-]{0,10}", fullmatch=True),
)


@needs_node_ts
@given(
    raw_items=st.lists(
        st.tuples(_SESSION_NAME, st.booleans(), _QUESTION_BODY, st.lists(_OPTION_STR, min_size=0, max_size=4)),
        min_size=0,
        max_size=5,
    )
)
def test_d8_property_question_format_parse_roundtrip(node_worker, raw_items):
    """D8: format_questions(items) -> parseQuestions(text) recovers exact id, session, multi, question, and options."""
    items = []
    for idx, (session, multi, body, options) in enumerate(raw_items, start=1):
        # Spec D8 precondition: when options is empty, avoid trailing fake "  1. ..." option line.
        if not options and _OPT_LINE_RE.match(body.split("\n")[-1]):
            body = body + "\n?"
        items.append(
            {
                "id": f"q{idx}",
                "session": session,
                "ts": f"2026-12-16T01:{idx:02d}:00.000Z",
                "multi": multi,
                "question": body,
                "options": options if options else None,
            }
        )

    formatted = format_questions(items)
    parsed = node_worker.call({"op": "parseQuestions", "text": formatted})
    assert isinstance(parsed, list)
    assert len(parsed) == len(items)
    for item, got in zip(items, parsed, strict=True):
        assert got["id"] == item["id"]
        assert got["session"] == item["session"]
        assert got["multi"] == item["multi"]
        assert got["question"] == item["question"]
        assert got["options"] == (item["options"] or [])


_CODE_WITH_BACKTICKS = st.lists(
    st.one_of(
        st.text(alphabet=st.characters(blacklist_characters="`", blacklist_categories=("Cs",)), min_size=0, max_size=20),
        st.integers(min_value=0, max_value=10).map(lambda n: "`" * n),
    ),
    min_size=1,
    max_size=8,
).map("".join).filter(lambda s: s.strip() != "")


def _max_backtick_run(text: str) -> int:
    """Return the length of the longest consecutive backtick run in text."""
    runs = re.findall(r"`+", text)
    return max((len(r) for r in runs), default=0)


def _assert_fence_strictly_longer(markdown: str, body: str, indent: str = "") -> None:
    """Verify opening and closing fences match in length and exceed every backtick run in body."""
    min_required = max(3, _max_backtick_run(body) + 1)
    fence_lines = [
        ln[len(indent) :]
        for ln in markdown.split("\n")
        if ln.startswith(indent + "```")
    ]
    assert len(fence_lines) >= 2, f"expected opening and closing fences in:\n{markdown}"
    open_match = re.match(r"^(`+)", fence_lines[0])
    close_match = re.match(r"^(`+)$", fence_lines[-1])
    assert open_match and close_match, (fence_lines[0], fence_lines[-1])
    open_len = len(open_match.group(1))
    close_len = len(close_match.group(1))
    assert open_len == close_len, (open_len, close_len)
    assert open_len >= min_required, (open_len, min_required, body)


@needs_node_ts
@given(code=_CODE_WITH_BACKTICKS)
def test_d8_property_markdown_fence_safety(node_worker, code):
    """D8: formatSelectionMessage, formatDiagnosticMessage, and formatReviewComments emit fences strictly longer than any backtick run in code."""
    out = node_worker.call({"op": "formatFences", "code": code})
    assert isinstance(out, dict)
    _assert_fence_strictly_longer(out["selection"], code, indent="")
    _assert_fence_strictly_longer(out["diagnostic"], code, indent="")
    _assert_fence_strictly_longer(out["review"], code, indent="  ")


_REVIEW_PATH = st.lists(
    st.sampled_from(["A", "B", "a", "b", "src", "docs", "pkg", "file 1.ts", "img.bin", "README.md"]),
    min_size=1,
    max_size=3,
).map("/".join)

_NUMSTAT_VALUE = st.one_of(
    st.none(),
    st.just({"added": None, "removed": None}),
    st.builds(
        lambda a, r: {"added": a, "removed": r},
        st.integers(min_value=0, max_value=500),
        st.integers(min_value=0, max_value=500),
    ),
)


@needs_node_ts
@given(data=st.data())
def test_d8_property_merge_changed_files_ordering_completeness_and_deleted_fingerprint(node_worker, data):
    """D8: mergeChangedFiles returns strictly ascending unique relPaths with complete non-overlapping coverage and deleted fingerprints."""
    raw_tracked = data.draw(
        st.lists(
            st.tuples(_REVIEW_PATH, st.sampled_from(["M", "A", "D", "R"]), _REVIEW_PATH),
            min_size=0,
            max_size=10,
            unique_by=lambda item: item[0],
        )
    )
    name_status = []
    for rel_path, status, old_path in raw_tracked:
        entry: dict[str, str] = {"relPath": rel_path, "status": status}
        if status == "R":
            entry["oldPath"] = old_path
        name_status.append(entry)

    tracked_paths = {entry["relPath"] for entry in name_status}
    extra_untracked = data.draw(st.lists(_REVIEW_PATH, min_size=0, max_size=8, unique=True))
    overlap_untracked = (
        data.draw(st.sets(st.sampled_from(sorted(tracked_paths)), max_size=len(tracked_paths)))
        if tracked_paths
        else set()
    )
    untracked_paths = list(dict.fromkeys([*extra_untracked, *sorted(overlap_untracked)]))

    all_paths = tracked_paths | set(untracked_paths)
    numstat = {}
    fingerprints = {}
    for p in sorted(all_paths):
        stat = data.draw(_NUMSTAT_VALUE)
        if stat is not None:
            numstat[p] = stat
        fingerprints[p] = f"fp-{hashlib.sha256(p.encode()).hexdigest()[:12]}"

    merged = node_worker.call(
        {
            "op": "mergeChangedFiles",
            "nameStatus": name_status,
            "numstat": numstat,
            "untrackedPaths": untracked_paths,
            "fingerprints": fingerprints,
        }
    )
    assert isinstance(merged, list)

    rel_paths = [entry["relPath"] for entry in merged]
    assert len(rel_paths) == len(all_paths)
    assert set(rel_paths) == all_paths
    for i in range(len(rel_paths) - 1):
        assert rel_paths[i] < rel_paths[i + 1], (rel_paths[i], rel_paths[i + 1])

    ns_by_path = {entry["relPath"]: entry for entry in name_status}
    for entry in merged:
        p = entry["relPath"]
        if p in ns_by_path:
            assert entry["status"] == ns_by_path[p]["status"]
            if entry["status"] == "D":
                assert entry["fingerprint"] == "deleted"
            if entry["status"] == "R":
                assert entry.get("oldPath") == ns_by_path[p]["oldPath"]
            else:
                assert "oldPath" not in entry
        else:
            assert entry["status"] == "U"
            assert "oldPath" not in entry


@needs_node_ts
@given(data=st.data())
def test_d8_property_viewed_files_invalidation_and_json_roundtrip(node_worker, data):
    """D8: ViewedFilesStore unmarks every mutated path, preserves every untouched path, and round-trips identically via toJSON()."""
    initial_pairs = data.draw(
        st.lists(
            st.tuples(_REVIEW_PATH, st.one_of(st.none(), st.binary(min_size=0, max_size=64))),
            min_size=1,
            max_size=10,
            unique_by=lambda item: item[0],
        )
    )
    mutated_indices = data.draw(
        st.sets(st.integers(min_value=0, max_value=len(initial_pairs) - 1), min_size=1)
    )

    initial_payload = [
        [rel_path, None if raw is None else base64.b64encode(raw).decode("ascii")]
        for rel_path, raw in initial_pairs
    ]
    after_payload = []
    mutated_paths = set()
    for idx, (rel_path, raw) in enumerate(initial_pairs):
        if idx in mutated_indices:
            mutated_paths.add(rel_path)
            if raw is None:
                new_raw: bytes | None = data.draw(st.binary(min_size=0, max_size=64))
            else:
                new_raw = data.draw(
                    st.one_of(st.none(), st.binary(min_size=0, max_size=64).filter(lambda b, old=raw: b != old))
                )
            after_payload.append(
                [rel_path, None if new_raw is None else base64.b64encode(new_raw).decode("ascii")]
            )
        else:
            after_payload.append(
                [rel_path, None if raw is None else base64.b64encode(raw).decode("ascii")]
            )

    res = node_worker.call(
        {
            "op": "viewedFilesCheck",
            "initialFiles": initial_payload,
            "afterFiles": after_payload,
        }
    )
    assert isinstance(res, dict)
    assert res["storeJson"] == res["restoredJson"]
    assert res["countViewed"] == len(initial_pairs) - len(mutated_paths)
    for item in res["afterStates"]:
        expected_viewed = item["relPath"] not in mutated_paths
        assert item["storeViewed"] is expected_viewed, item
        assert item["restoredViewed"] is expected_viewed, item


def test_polish_command_entry_points():
    """D23: expose all five commands in the palette, the reload button and the global shortcut."""
    contributes = json.loads((VSCODE_EXT / "package.json").read_text())["contributes"]
    commands = {entry["command"]: entry for entry in contributes["commands"]}
    menus = contributes["menus"]
    for command, title in {
        "flotilla.manageReviewComments": "Manage Review Comments",
        "flotilla.toggleReviewGrouping": "Toggle Folder Grouping",
        "flotilla.openSessionInNewWindow": "Open Session in New Window",
        "flotilla.nextWaiting": "Next Waiting",
        "flotilla.reloadBranchDiff": "Reload Branch Diff",
    }.items():
        assert command in commands
        assert commands[command]["title"] == title
        assert commands[command]["category"] == "Flotilla"
        assert all(
            not e.get("when") or e["when"] == "true"
            for e in menus["commandPalette"]
            if e["command"] == command
        )
    [shortcut] = [
        e for e in contributes["keybindings"] if e["command"] == "flotilla.nextWaiting"
    ]
    assert (shortcut["key"], shortcut["mac"]) == ("ctrl+alt+j", "cmd+alt+j")
    assert shortcut.get("when", "true") == "true"
    reload_id = "flotilla.reloadBranchDiff"
    assert commands[reload_id]["icon"] == "$(refresh)"
    [reload] = [e for e in menus["editor/title"] if e["command"] == reload_id]
    assert reload["group"].split("@")[0] == "navigation"
    assert {"isInDiffEditor", "resourceScheme == flotilla-base"} <= set(
        reload["when"].split(" || ")
    )


def test_branch_review_diff_mode_contributions():
    """D9: branch diff mode defaults to tips and both titles offer the two named destinations."""
    contributes = json.loads((VSCODE_EXT / "package.json").read_text())["contributes"]
    properties = contributes["configuration"]["properties"]
    assert "flotilla.branchReview.diffMode" in properties
    mode = properties["flotilla.branchReview.diffMode"]
    assert mode["default"] == "tips"
    assert set(mode["enum"]) == {"tips", "mergeBase"}
    commands_by_id = {entry["command"]: entry["title"] for entry in contributes["commands"]}
    for menu in ("view/title", "editor/title"):
        actions = [
            entry
            for entry in contributes["menus"][menu]
            if commands_by_id.get(entry["command"]) in {"Compare since split point", "Compare tips"}
        ]
        assert sorted(commands_by_id[entry["command"]] for entry in actions) == [
            "Compare since split point",
            "Compare tips",
        ]
        for action in actions:
            assert action["group"].split("@")[0] == "navigation"
            assert action.get("when")
        assert actions[0]["when"] != actions[1]["when"]


@pytest.fixture
def socket_request(vscode_build):
    """Return a caller that uses the shared build with this test's isolated serve."""
    return partial(_socket_request, vscode_build / "out" / "socket.js")


def _socket_request(socket_js, home, payload, expected_code=0):
    """Call the installed client against this test's isolated serve and check its error mapping."""
    script = r"""
const { FlotillaClient } = require(process.argv[1]);
const client = new FlotillaClient(process.argv[2], 5000);
client.request(JSON.parse(process.argv[3])).then(
  result => console.log(JSON.stringify(typeof result === "string" ? {code: 0, message: result} : result)),
  err => console.log(JSON.stringify({code: err.code, kind: err.kind, message: err.message})),
);
"""
    result = subprocess.run(
        [
            "node",
            "-e",
            script,
            str(socket_js),
            str(home.sock),
            json.dumps(payload),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    reply = json.loads(result.stdout)
    assert reply["code"] == expected_code, reply
    if expected_code == 2:
        assert reply["kind"] == "refused"
    return reply["message"]


@needs_screen
@needs_node_ts
def test_polish_waiting_and_permission_identity(ctl, monkeypatch, socket_request):
    """D18/D20–22: round-trip same-ID prompts independently through the socket and real runner."""
    from acp_fake import acp_op_async, acp_sid_of, install_acp_fake
    from conftest import TS_RE
    from ctl_fixtures import events_of
    from sdk_fixtures import sdk_new
    from test_agy_permission_prompts import (
        SPEC_QUESTION_TEXT,
        _read_reply,
        _spec_permission_params,
    )

    install_acp_fake(ctl)
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "CLAUDE_CODE_")):
            monkeypatch.delenv(key)
    start(ctl)
    replies = {}
    alerts = {}
    for name in ("beta", "alpha"):
        _, sid = sdk_new(ctl, "--driver", "antigravity", name=name)
        acp_sid = acp_sid_of(ctl, sid)
        replies[name] = acp_op_async(
            ctl,
            acp_sid,
            {
                "op": "server_request",
                "id": f"request-{name}",
                "method": "session/request_permission",
                "params": _spec_permission_params(acp_sid, tool_call_id="p1"),
            },
        )
        alert = wait_for(
            lambda: next(
                (
                    e
                    for e in events_of(ctl, "user_alert")
                    if (e.get("data") or {}).get("driver_question_id") == "p1"
                    and e["id"] not in alerts.values()
                ),
                None,
            ),
            10,
            0.05,
        )
        assert alert
        alerts[name] = alert["id"]

    board = json.loads(socket_request(ctl, {"op": "board"}))
    assert {"sessions", "cards", "messages"} <= board.keys()
    assert board["sessions"]["beta"]["activity"]["phase"] == "waiting_input"
    assert SPEC_QUESTION_TEXT not in json.dumps(board)
    assert '"Deny"' not in json.dumps(board)
    waiting = {"op": "waiting"}
    rows = json.loads(socket_request(ctl, waiting))
    assert [row["session"] for row in rows] == ["beta", "alpha"]
    for row in rows:
        assert TS_RE.fullmatch(row["ts"])
        assert isinstance(row["prompt"], str) and row["prompt"]
        assert row == dict(
            kind="permission",
            id="p1",
            session=row["session"],
            ts=row["ts"],
            prompt=row["prompt"],
            question=SPEC_QUESTION_TEXT,
            tool="run_command",
            options=["Allow", "Deny"],
        )
    beta, alpha = rows
    answer = dict(
        op="answer_permission",
        name="beta",
        id="p1",
        ts=beta["ts"],
        prompt=beta["prompt"],
        answer="Deny",
    )
    for change in (
        {"ts": None},
        {"prompt": alpha["prompt"]},
        {"name": "alpha"},
        {"prompt": "stale"},
        {"id": "p9"},
    ):
        assert (
            socket_request(ctl, answer | change, 2)
            == f"refused: no open permission {change.get('id', 'p1')}"
        )
    assert (
        socket_request(ctl, answer | {"answer": "deny"}, 2)
        == "refused: invalid permission choice"
    )
    assert json.loads(socket_request(ctl, waiting)) == rows
    assert socket_request(ctl, answer) == "answered p1 (beta)"
    assert _read_reply(replies["beta"])["result"]["outcome"] == {
        "outcome": "selected",
        "optionId": "deny",
    }
    assert socket_request(ctl, answer, 2) == "refused: no open permission p1"
    assert json.loads(socket_request(ctl, waiting)) == [alpha]
    assert [
        e["id"]
        for e in events_of(ctl, "user_alert_resolved")
        if e["id"] in alerts.values()
    ] == [alerts["beta"]]
    allow = answer | dict(
        name="alpha", prompt=alpha["prompt"], ts=alpha["ts"], answer="Allow"
    )
    assert socket_request(ctl, allow) == "answered p1 (alpha)"
    assert _read_reply(replies["alpha"])["result"]["outcome"] == {
        "outcome": "selected",
        "optionId": "allow",
    }
    assert socket_request(ctl, waiting) == "[]"


@needs_screen
@needs_node_ts
def test_polish_native_then_ask_user(mc, socket_request):
    """D18/D19/D22/D24: use the Claude tool time, omit closed questions and keep native answers on the board."""
    from conftest import TS_RE
    from sdk_fixtures import fake_op, sdk_new
    from test_dead_ask_user import QUESTIONS, ask_items_of

    start(mc)
    _, _, client = mcp_session(mc, "alpha")
    closed = client.call("ask_user", question="Already answered?")["id"]
    socket_request(mc, {"op": "answer", "id": closed, "answer": "yes"})
    _, sid = sdk_new(mc, name="beta")
    fake_op(
        mc,
        sid,
        {"op": "ask", "tool_use_id": "native1", "questions": QUESTIONS},
        wait=False,
    )
    assert wait_for(
        lambda: ask_items_of(mc.get_json("/api/sessions/beta/chat")), 10, 0.1
    )
    transcript = mc.claude_home / "projects" / "x" / f"{sid}.jsonl"
    [tool] = [
        json.loads(line)
        for line in transcript.read_text().splitlines()
        if "native1" in line and "AskUserQuestion" in line
    ]
    qid = client.call("ask_user", question="Still open?")["id"]
    native, ask = json.loads(socket_request(mc, {"op": "waiting"}))
    assert native == dict(
        kind="native_question", id="native1", session="beta", ts=tool["timestamp"]
    )
    assert TS_RE.fullmatch(native["ts"]) and native["ts"] <= ask["ts"]
    assert TS_RE.fullmatch(ask["ts"])
    assert ask == dict(
        kind="ask_user",
        session="alpha",
        id=qid,
        ts=ask["ts"],
        question="Still open?",
        options=[],
        multi=False,
    )
    refusal = dict(
        op="answer_permission",
        name="beta",
        id="native1",
        ts=native["ts"],
        prompt="x",
        answer="Allow",
    )
    assert socket_request(mc, refusal, 2) == "refused: no open permission native1"
    assert json.loads(socket_request(mc, {"op": "waiting"})) == [native, ask]
