"""Tests for specs/deploy-notice.md (D1-D18, D11 in part): the board's live version route GET /api/version, the commits
between two versions (commit_subjects on a temp repo), the vite build's version.json, and the page's deciding and notice
text functions in frontend/src/entities/deploy/model.ts, run through node the way test_sessions_table.py runs frontend
TypeScript. D19-D25 are checked by review and by hand on a scratch serve, not here.
"""

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from flotilla.infra.deploy import commit_subjects
from inproc_fixtures import inproc  # noqa: F401
from node_runner import run_node_eval


@pytest.fixture
def flotilla(inproc):
    inproc._serve_commit = head()
    orig = inproc.start_server
    def _start(password=True, **kw):
        return orig(password=password, serve_commit=inproc._serve_commit, **kw)
    inproc.start_server = _start
    return inproc

FRONTEND = REPO / "frontend"
MODEL_TS = FRONTEND / "src" / "entities" / "deploy" / "model.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"
VITE_JS = FRONTEND / "node_modules" / "vite" / "bin" / "vite.js"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
HAS_VITE = shutil.which("node") is not None and shutil.which("npx") is not None and VITE_JS.exists()
needs_vite = pytest.mark.skipif(not HAS_VITE, reason="node, npx or frontend vite missing (run npm ci in frontend)")


# ---- git helpers

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
                          env={**os.environ, **GIT_ENV})
    return proc.stdout.strip()


def commit(repo: Path, name: str, message: str) -> str:
    """Commit one new file named after `name` with the commit message `message` (may hold a body); return its id."""
    (repo / f"{name}.txt").write_text(message)
    git(repo, "add", "-A")
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-F", "-"],
                   input=message, text=True, check=True, env={**os.environ, **GIT_ENV})
    return git(repo, "rev-parse", "HEAD")


def make_repo(path: Path) -> dict:
    """The spec's temp repo: c0 "zero", c1 "one", c2 "two" (with a body), c3 "three" on main, one file each."""
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    ids = {"c0": commit(path, "f0", "zero")}
    ids["c1"] = commit(path, "f1", "one")
    ids["c2"] = commit(path, "f2", "two\n\nA body line that is not the subject.\n")
    ids["c3"] = commit(path, "f3", "three")
    return ids


def subjects(repo: Path, since: str, until: str, limit: int | None = None) -> dict:
    if limit is None:
        return asyncio.run(commit_subjects(repo, since, until))
    return asyncio.run(commit_subjects(repo, since, until, limit))


# ---- D1-D5: the route, with the flotilla fixture

def head() -> str:
    return git(REPO, "rev-parse", "HEAD")


def write_version(flotilla, payload) -> None:
    (flotilla.dist / "version.json").write_text(payload if isinstance(payload, str) else json.dumps(payload))


def test_d1_version_json_and_recorded_serve_commit_are_answered(flotilla):
    """D1: dist/version.json gives page {build, commit}; serve_commit is the commit serve started on (HEAD)."""
    commit_id = head()
    write_version(flotilla, {"build": "b2", "commit": commit_id})
    flotilla.start_server()
    got = flotilla.get_json("/api/version")
    assert got == {"serve_commit": commit_id, "page": {"build": "b2", "commit": commit_id}, "changes": None}


def test_deploy_announcement_persists_across_serve_restarts(flotilla):
    """The countdown records deploy text and commit against the outgoing server boot."""
    from flotilla.cli import parse
    from flotilla.control import cli_request

    assert parse(["deploy-notice", "--text", "Board update"]) == (
        "deploy-notice", [], {"--text": "Board update"}
    )
    flotilla.start_server()
    initial = flotilla.get_json("/api/deploy-notice")
    assert initial["notice"] is None
    status, _ = asyncio.run(cli_request(flotilla._server, {
        "op": "deploy-notice", "text": "Board update"
    }))
    assert status == 0
    active = flotilla.get_json("/api/deploy-notice")
    assert active["notice"]["boot"] == active["boot"] == initial["boot"]
    assert active["notice"]["commit"] == head()
    assert active["notice"]["text"] == "Board update"
    flotilla.stop_server()
    flotilla.start_server()
    recovered = flotilla.get_json("/api/deploy-notice")
    assert recovered["boot"] != active["boot"]
    assert recovered["notice"] == active["notice"]


def test_d2_page_version_is_read_on_each_request_without_a_serve_restart(flotilla):
    """D2: a frontend-only deploy rewrites version.json; the next /api/version shows the new page build, and serve_commit
    stays what serve started on."""
    commit_id = head()
    write_version(flotilla, {"build": "b2", "commit": commit_id})
    flotilla.start_server()
    assert flotilla.get_json("/api/version") == {
        "serve_commit": commit_id, "page": {"build": "b2", "commit": commit_id}, "changes": None}
    write_version(flotilla, {"build": "b3", "commit": None})
    assert flotilla.get_json("/api/version") == {
        "serve_commit": commit_id, "page": {"build": "b3", "commit": None}, "changes": None}


def test_d3_missing_or_malformed_version_json_gives_null_page_and_still_200(flotilla):
    """D3: no file, a file that is not JSON, a build missing, empty or not a string: page is null, the answer is 200."""
    flotilla.start_server()
    cases = [
        ("no version.json", None),
        ("not JSON", "{"),
        ("build missing", {"commit": "abc1234"}),
        ("build empty", {"build": ""}),
        ("build not a string", {"build": 5}),
    ]
    for label, payload in cases:
        version = flotilla.dist / "version.json"
        if payload is None:
            version.unlink(missing_ok=True)
        else:
            write_version(flotilla, payload)
        got = flotilla.get_json("/api/version")  # asserts 200
        assert got["page"] is None, f"{label}: page should be null, got {got}"


def test_d3_a_commit_that_is_not_a_string_becomes_null(flotilla):
    """D3: a build that is a string with a commit that is not a string keeps the build and gives commit null."""
    write_version(flotilla, {"build": "b1", "commit": 5})
    flotilla.start_server()
    got = flotilla.get_json("/api/version")
    assert got["page"] == {"build": "b1", "commit": None}


def test_d4_since_and_until_give_the_commits_between_them(flotilla):
    """D4: a one-commit linear range lists that commit and subject, even when serve runs at a merge."""
    head_id = head()
    until_id = git(REPO, "rev-list", "--first-parent", "--no-merges", "-n", "1", head_id)
    parent_id = git(REPO, "rev-parse", f"{until_id}~1")
    subject = git(REPO, "log", "-1", "--format=%s", until_id)
    flotilla.start_server()
    got = flotilla.get_json(f"/api/version?since={parent_id}&until={until_id}")
    assert got["changes"] == {"changes": [{"commit": until_id, "subject": subject}], "more": 0, "history": "linear"}
    assert got["serve_commit"] == head_id


def test_d5_bad_commit_ids_and_a_lone_since_or_until_are_422_with_detail(flotilla):
    """D5: ids that are not 7-40 lowercase hex, and a lone since or until, are 422 with the spec's detail."""
    head_id = head()
    parent_id = git(REPO, "rev-parse", "HEAD~1")
    flotilla.start_server()
    bad = [
        ("since", "HEAD", "since is not a commit id: HEAD"),
        ("since", "--output=x", "since is not a commit id: --output=x"),
        ("since", "abc12", "since is not a commit id: abc12"),
        ("since", "a" * 41, f"since is not a commit id: {'a' * 41}"),
        ("since", "ABCDEF1", "since is not a commit id: ABCDEF1"),
        ("until", "HEAD", "until is not a commit id: HEAD"),
        ("until", "--output=x", "until is not a commit id: --output=x"),
        ("until", "abc12", "until is not a commit id: abc12"),
        ("until", "a" * 41, f"until is not a commit id: {'a' * 41}"),
        ("until", "ABCDEF1", "until is not a commit id: ABCDEF1"),
    ]
    for which, value, detail in bad:
        if which == "since":
            query = f"since={value}&until={head_id}"
        else:
            query = f"since={parent_id}&until={value}"
        status, _, body = flotilla.http(f"/api/version?{query}")
        assert status == 422, f"{query}: answered {status}: {body[:200]!r}"
        assert json.loads(body)["detail"] == detail, f"{query}: {body[:200]!r}"


def test_d5_a_lone_since_or_until_is_422_since_and_until_go_together(flotilla):
    """D5: only one of since and until given is 422 with the detail "since and until go together"."""
    head_id = head()
    parent_id = git(REPO, "rev-parse", "HEAD~1")
    flotilla.start_server()
    for query in (f"since={parent_id}", f"until={head_id}"):
        status, _, body = flotilla.http(f"/api/version?{query}")
        assert status == 422, f"{query}: answered {status}: {body[:200]!r}"
        assert json.loads(body)["detail"] == "since and until go together", f"{query}: {body[:200]!r}"


# ---- D6-D10: commit_subjects on a temp repo

def test_d6_lists_commits_newest_first_with_full_ids_and_subject_lines(tmp_path):
    """D6: commit_subjects(c1, c3) gives c3 and c2, newest first, full ids, the first line of each message only."""
    ids = make_repo(tmp_path / "r")
    got = subjects(tmp_path / "r", ids["c1"], ids["c3"])
    assert got == {
        "changes": [{"commit": ids["c3"], "subject": "three"}, {"commit": ids["c2"], "subject": "two"}],
        "more": 0,
        "history": "linear",
    }


def test_d7_caps_the_list_at_ten_and_counts_the_rest_in_more(tmp_path):
    """D7: twelve commits after c3; c3..s12 gives s12..s3 (ten) with more 2; limit 1 gives s12 with more 11."""
    ids = make_repo(tmp_path / "r")
    repo = tmp_path / "r"
    s = {i: commit(repo, f"s{i}", f"s{i}") for i in range(1, 13)}
    got = subjects(repo, ids["c3"], s[12])
    assert got == {
        "changes": [{"commit": s[i], "subject": f"s{i}"} for i in range(12, 2, -1)],
        "more": 2,
        "history": "linear",
    }
    got_one = subjects(repo, ids["c3"], s[12], limit=1)
    assert got_one == {"changes": [{"commit": s[12], "subject": "s12"}], "more": 11, "history": "linear"}


def test_d8_same_commit_on_both_sides_gives_no_changes(tmp_path):
    """D8: since equal to until gives an empty list, linear history."""
    ids = make_repo(tmp_path / "r")
    assert subjects(tmp_path / "r", ids["c2"], ids["c2"]) == {"changes": [], "more": 0, "history": "linear"}


@pytest.mark.parametrize("case", ["since unknown", "until unknown", "not a git repo", "no git on PATH"])
def test_d9_missing_history_gives_unknown_and_never_raises(tmp_path, monkeypatch, case):
    """D9: a well-formed id not in the repo, a folder that is not a git repo, or no git on PATH gives history unknown."""
    ids = make_repo(tmp_path / "r")
    repo = tmp_path / "r"
    since, until = ids["c1"], ids["c3"]
    if case == "since unknown":
        since = "0" * 40
    elif case == "until unknown":
        until = "0" * 40
    elif case == "not a git repo":
        repo = tmp_path / "plain"
        repo.mkdir()
    else:
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
    got = subjects(repo, since, until)
    assert got == {"changes": [], "more": 0, "history": "unknown"}, case


def test_d10_another_branch_lists_what_since_lacks_and_says_diverged(tmp_path):
    """D10: x1 on a side branch from c1; commit_subjects(x1, c3) gives c3 and c2, history diverged."""
    ids = make_repo(tmp_path / "r")
    repo = tmp_path / "r"
    git(repo, "switch", "-q", "-c", "side", ids["c1"])
    x1 = commit(repo, "x1", "side work")
    git(repo, "switch", "-q", "main")
    got = subjects(repo, x1, ids["c3"])
    assert got == {
        "changes": [{"commit": ids["c3"], "subject": "three"}, {"commit": ids["c2"], "subject": "two"}],
        "more": 0,
        "history": "diverged",
    }


# ---- D11: the build output (a temp out dir; never frontend/dist)

def _vite_build(out: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    merged = {**(os.environ if env is None else env), "RAYON_NUM_THREADS": "4", "TOKIO_WORKER_THREADS": "4"}
    script = (
        'import("./node_modules/vite/dist/node/index.js").then(async ({ build }) => {'
        f' await build({{ build: {{ outDir: {json.dumps(str(out))} }} }});'
        ' process.exit(0);'
        '}).catch((e) => { console.error(e); process.exit(1); });'
    )
    return subprocess.run(["node", "-e", script], cwd=str(FRONTEND), capture_output=True,
                          text=True, timeout=600, check=False, env=merged)


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory):
    """Run one vite build for the module and reuse it across d11 checks."""
    out = tmp_path_factory.mktemp("vite_dist")
    proc = _vite_build(out)
    assert proc.returncode == 0, f"vite build failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
    return out


def _entry_js(out: Path) -> Path:
    html = (out / "index.html").read_text()
    match = re.search(r'<script[^>]*\bsrc="([^"]+\.js)"', html)
    assert match, f"index.html has no module script: {html[:300]!r}"
    return out / match.group(1).lstrip("/")


@pytest.mark.xdist_group("vite")
@needs_vite
def test_d11_build_writes_version_json_and_bakes_the_same_build_into_the_entry_js(built_dist):
    """D11: vite build writes version.json {build (non-empty), commit (HEAD)}; the build string is in the entry JS and in
    no other asset JS."""
    out = built_dist
    assert (out / "version.json").exists(), "vite build wrote no version.json"
    data = json.loads((out / "version.json").read_text())
    assert set(data) == {"build", "commit"}
    assert isinstance(data["build"], str) and data["build"] != ""
    assert data["commit"] == head()
    entry = _entry_js(out)
    assert data["build"] in entry.read_text(), "the build id is not baked into the page's entry JS"
    holders = sorted(p.name for p in (out / "assets").glob("*.js") if data["build"] in p.read_text())
    assert holders == [entry.name], f"the build id is in {holders}, not only in the entry {entry.name}"


@pytest.mark.xdist_group("vite")
@needs_vite
def test_d11_a_second_build_gives_a_different_build_id(built_dist, tmp_path):
    """D11: two builds of the same checkout give different build ids."""
    second = tmp_path / "second"
    proc = _vite_build(second)
    assert proc.returncode == 0, f"vite build failed:\n{proc.stderr[-1500:]}"
    assert (second / "version.json").exists(), f"{second.name}: vite build wrote no version.json"
    builds = [json.loads((out / "version.json").read_text())["build"] for out in (built_dist, second)]
    assert builds[0] != builds[1], f"two builds gave the same build id {builds[0]!r}"


@needs_vite
def test_d11_build_without_git_gives_null_commit_and_still_succeeds(tmp_path):
    """D11: with no git on PATH the commit is unresolvable: commit is null, the build succeeds."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "node").symlink_to(shutil.which("node"))
    out = tmp_path / "out"
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}
    proc = _vite_build(out, env=env)
    assert proc.returncode == 0, f"vite build failed without git:\n{proc.stderr[-1500:]}"
    assert (out / "version.json").exists(), "vite build wrote no version.json"
    data = json.loads((out / "version.json").read_text())
    assert data["commit"] is None
    assert isinstance(data["build"], str) and data["build"] != ""


@needs_vite
def test_d11_dev_server_serves_no_version_json(tmp_path):
    """D11: npm run dev serves no version.json (the dev build bakes build null; the bake itself is not checked here)."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = {k: v for k, v in os.environ.items() if k != "FLOTILLA_MOCK"}
    log = open(tmp_path / "vite.log", "wb")
    proc = subprocess.Popen(["node", str(VITE_JS), "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
                            cwd=str(FRONTEND), stdout=log, stderr=log, env=env, start_new_session=True)
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).read()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail(f"vite dev did not come up: {(tmp_path / 'vite.log').read_text()[-1500:]}")
                time.sleep(0.5)
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/version.json", timeout=10).read().decode(errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        assert not (isinstance(parsed, dict) and "build" in parsed), f"dev server served a version.json: {body[:200]!r}"
    finally:
        os.killpg(proc.pid, 15)
        proc.wait(10)
        log.close()


# ---- D12-D18: the deciding and the notice text, through node

PRELUDE = r"""
const fs = require("fs");
const ts = require("typescript");
const vm = require("vm");
const { outputText } = ts.transpileModule(fs.readFileSync(MODEL_FILE, "utf8"), {
  fileName: MODEL_FILE,
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const mod = { exports: {} };
vm.runInNewContext(outputText, {
  exports: mod.exports, module: mod, console, Math, Set, Map, Array, Object, JSON, String, Number, Boolean, Error,
  TypeError, RangeError, Symbol, RegExp,
});
const M = mod.exports;
"""


def _run_model(body: str, args: dict):
    """Run `body` after the loader; the body prints one JSON line, which is returned parsed."""
    script = f"const MODEL_FILE = {json.dumps(str(MODEL_TS))};\nconst ARGS = {json.dumps(args)};\n" + PRELUDE + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout[-800:]}\nSTDERR:\n{proc.stderr[-1500:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _outdated(cases: list) -> list:
    return _run_model("console.log(JSON.stringify(ARGS.cases.map((c) => M.outdated(c.baked, c.firstServe, c.live) ?? null)));",
                      {"cases": cases})


def _notice(cases: list) -> list:
    return _run_model("console.log(JSON.stringify(ARGS.cases.map((c) => M.noticeText(c))));", {"cases": cases})


BAKED = {"build": "b1", "commit": "A1"}


@needs_node
def test_d12_matching_versions_give_null_including_on_the_first_check():
    """D12: live build b1 and serve S1, the same as baked and the first serve: null."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1",
                      "live": {"serve_commit": "S1", "page": {"build": "b1", "commit": "A1"}}}])
    assert got == [None]


@needs_node
def test_d13_new_page_only_gives_page_with_the_commits_of_both_builds():
    """D13: a new page build b2 at B2 with the same serve: page true, serve false, key b2|S1, since A1, until B2."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1",
                      "live": {"serve_commit": "S1", "page": {"build": "b2", "commit": "B2"}}}])
    assert got == [{"page": True, "serve": False, "key": "b2|S1", "since": "A1", "until": "B2"}]


@needs_node
def test_d14_new_serve_only_gives_serve_with_first_serve_and_live_serve():
    """D14: a new serve S2 with the same page: page false, serve true, key b1|S2, since S1, until S2."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1",
                      "live": {"serve_commit": "S2", "page": {"build": "b1", "commit": "A1"}}}])
    assert got == [{"page": False, "serve": True, "key": "b1|S2", "since": "S1", "until": "S2"}]


@needs_node
def test_d15_both_new_gives_the_page_commit_as_until_and_since_from_the_page():
    """D15: a new page and a new serve: key b2|S2, since A1, until B2 (the page commit wins)."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1",
                      "live": {"serve_commit": "S2", "page": {"build": "b2", "commit": "B2"}}}])
    assert got == [{"page": True, "serve": True, "key": "b2|S2", "since": "A1", "until": "B2"}]


@needs_node
def test_d16_a_dev_build_with_null_build_gives_null():
    """D16: baked build null (npm run dev) gives null, whatever the live versions say."""
    got = _outdated([{"baked": {"build": None, "commit": None}, "firstServe": "S1",
                      "live": {"serve_commit": "S2", "page": {"build": "b2", "commit": "B2"}}}])
    assert got == [None]


@needs_node
def test_d16_a_null_live_page_with_the_same_serve_gives_null():
    """D16: live page null and the serve unchanged (S1): nothing to compare, null."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1", "live": {"serve_commit": "S1", "page": None}}])
    assert got == [None]


@needs_node
def test_d16_a_null_live_serve_with_the_same_page_gives_null():
    """D16: live serve_commit null and the page unchanged: null."""
    got = _outdated([{"baked": BAKED, "firstServe": "S1",
                      "live": {"serve_commit": None, "page": {"build": "b1", "commit": "A1"}}}])
    assert got == [None]


@needs_node
def test_d16_a_null_first_serve_with_the_same_page_gives_null():
    """D16: firstServe null (no first answer yet) and the page unchanged: null."""
    got = _outdated([{"baked": BAKED, "firstServe": None,
                      "live": {"serve_commit": "S2", "page": {"build": "b1", "commit": "A1"}}}])
    assert got == [None]


@needs_node
def test_d16_a_new_page_with_unknown_commits_still_counts_as_new_and_gives_null_commits():
    """D16: baked commit null and a new page B2: page true, since null, until B2, key b2|S1."""
    got = _outdated([{"baked": {"build": "b1", "commit": None}, "firstServe": "S1",
                      "live": {"serve_commit": "S1", "page": {"build": "b2", "commit": "B2"}}}])
    assert got == [{"page": True, "serve": False, "key": "b2|S1", "since": None, "until": "B2"}]


CHANGE_C3 = {"commit": "c3", "subject": "Restore: refuses a held conversation"}
CHANGE_C2 = {"commit": "c2", "subject": "two"}
CHANGE_C1 = {"commit": "c1", "subject": "three"}


@needs_node
def test_d17_one_change_gives_its_subject_and_many_give_the_newest_and_how_many_more():
    """D17: one linear change gives its subject; three gives the newest and "and 2 more"; ten with more 2 gives
    "and 11 more" (the rest counted as the list's length minus one plus more)."""
    one = {"changes": [{"commit": "c", "subject": "Board: Ctrl+K opens a quick switcher"}], "more": 0,
           "history": "linear"}
    three = {"changes": [CHANGE_C3, CHANGE_C2, CHANGE_C1], "more": 0, "history": "linear"}
    ten = {"changes": [{"commit": f"c{i}", "subject": "Newest change" if i == 0 else f"s{i}"} for i in range(10)],
           "more": 2, "history": "linear"}
    got = _notice([one, three, ten])
    assert got == [
        "Board updated: Board: Ctrl+K opens a quick switcher",
        "Board updated: Restore: refuses a held conversation and 2 more",
        "Board updated: Newest change and 11 more",
    ]


@needs_node
def test_d17_diverged_history_gives_the_same_text_as_linear():
    """D17: history diverged reads the same as linear."""
    diverged = {"changes": [CHANGE_C3, CHANGE_C2, CHANGE_C1], "more": 0, "history": "diverged"}
    assert _notice([diverged]) == ["Board updated: Restore: refuses a held conversation and 2 more"]


@needs_node
def test_d17_no_changes_says_rebuilt_from_the_same_commit():
    """D17: an empty list with linear history says the build was rebuilt from the same commit."""
    got = _notice([{"changes": [], "more": 0, "history": "linear"}])
    assert got == ["Board updated: rebuilt from the same commit"]


@needs_node
def test_d17_unknown_history_or_no_answer_says_a_new_version_is_live():
    """D17: history unknown (with or without changes), or null (no answer, or since/until null): a new version is live."""
    got = _notice([
        {"changes": [], "more": 0, "history": "unknown"},
        {"changes": [CHANGE_C2], "more": 0, "history": "unknown"},
        None,
    ])
    assert got == ["Board updated: a new version is live"] * 3


_build = st.sampled_from(["b1", "b2"])
_commit = st.sampled_from(["A1", "B2", None])
_serve = st.sampled_from(["S1", "S2", None])
_baked = st.fixed_dictionaries({"build": st.sampled_from(["b1", "b2", None]), "commit": _commit})
_page = st.none() | st.fixed_dictionaries({"build": _build, "commit": _commit})
_case = st.fixed_dictionaries({
    "baked": _baked,
    "firstServe": _serve,
    "live": st.fixed_dictionaries({"serve_commit": _serve, "page": _page}),
})


def _expected_flags(case: dict) -> tuple[bool, bool]:
    """The spec's definition of new: both builds non-null and different; both serve commits non-null and different."""
    page = case["live"]["page"]
    page_new = case["baked"]["build"] is not None and page is not None and page["build"] != case["baked"]["build"]
    serve_new = (case["firstServe"] is not None and case["live"]["serve_commit"] is not None
                 and case["live"]["serve_commit"] != case["firstServe"])
    return page_new, serve_new


@needs_node
@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(cases=st.lists(_case, min_size=1, max_size=25))
def test_d18_outdated_is_null_exactly_when_neither_side_is_new(cases):
    """D18 (hypothesis): a baked build of null (D16) always gives null; otherwise null exactly when neither side is new,
    key is page build or '' and '|' and serve commit or ''; and null whenever the live page build and serve equal the
    baked build and the first serve."""
    got = _outdated(cases)
    assert len(got) == len(cases)
    for case, out in zip(cases, got):
        page_new, serve_new = _expected_flags(case)
        live, page = case["live"], case["live"]["page"]
        if case["baked"]["build"] is None:
            assert out is None, f"baked build null (D16) must give null for {case}, got {out}"
        elif not (page_new or serve_new):
            assert out is None, f"expected null for {case}, got {out}"
        else:
            assert out is not None, f"expected a result for {case}, got null"
            assert out["page"] == page_new and out["serve"] == serve_new, f"flags for {case}: {out}"
            expected_key = f"{page['build'] if page else ''}|{live['serve_commit'] or ''}"
            assert out["key"] == expected_key, f"key for {case}: {out}"
            assert out["since"] == (case["baked"]["commit"] if page_new else case["firstServe"]), f"since for {case}"
            assert out["until"] == (page["commit"] if page_new else live["serve_commit"]), f"until for {case}"
        if page is not None and page["build"] == case["baked"]["build"] and live["serve_commit"] == case["firstServe"]:
            assert out is None, f"equal versions must give null for {case}, got {out}"
