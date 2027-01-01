"""Tests for specs/backend-ops-wave2.md (D13-D15): deterministic flotilla deploy / land CLI command."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import REPO, free_port

from flotilla.infra.deploy_cmd import DeployOptions, run_deploy
from flotilla.log import SCHEMA
from flotilla.server import Config

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    env.pop("FLOTILLA_RTK_FILTER", None)
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return r.stdout.strip()


class FakeDeployEnv:
    """Isolated temp git repo, bare origin remote, fake uv/npm shims, fake HTTP + UNIX serve."""

    def __init__(self, monkeypatch):
        self.base = Path(tempfile.mkdtemp(prefix="fdep")).resolve()
        self.origin = self.base / "origin.git"
        self.repo = self.base / "repo"
        self.fakebin = self.base / "bin"
        self.calls_log = self.base / "calls.jsonl"
        self.restarted_marker = self.base / "restarted"
        self.fakebin.mkdir()

        # Bare origin remote + local repo on main
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "remote", "add", "origin", str(self.origin))

        # Seed initial files mirroring flotilla layout
        (self.repo / "flotilla").mkdir()
        (self.repo / "flotilla" / "__init__.py").write_text("__version__ = '0.1.0'\n")
        (self.repo / "frontend" / "src").mkdir(parents=True)
        (self.repo / "frontend" / "dist").mkdir(parents=True)
        (self.repo / "frontend" / "package.json").write_text('{"name":"flotilla-ui"}\n')
        (self.repo / "frontend" / "src" / "app.ts").write_text("export const v = 1;\n")
        (self.repo / "frontend" / "dist" / "index.html").write_text("<html>v1</html>\n")
        (self.repo / "pyproject.toml").write_text('[project]\nname = "flotilla"\n')
        (self.repo / "uv.lock").write_text("version = 1\n")
        (self.repo / "prompts").mkdir()
        (self.repo / "prompts" / "role.md").write_text("# Role\n")

        # Git-exclude live state/ and graph.json just like real flotilla
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a") as fh:
            fh.write("\nstate/\ngraph.json\nfrontend/dist/\n")

        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial commit")
        _git(self.repo, "push", "-u", "origin", "main")
        self.initial_sha = _git(self.repo, "rev-parse", "HEAD")

        # Live graph.json and state/
        self.graph_json = self.repo / "graph.json"
        self.graph_json.write_text('{"edges": [["manager", "worker-1"]]}\n')
        self.state = self.repo / "state"
        self.state.mkdir(mode=0o700)
        self.serve_log = self.state / "serve.log"
        self.serve_log.write_text("INFO: Uvicorn running on http://127.0.0.1\n")

        # Fake HTTP + UNIX socket serve
        self.port = free_port()
        self.pre_http_status = 401
        self.post_http_status = 401
        self.pre_sessions = {
            "manager": {"id": "s-mgr", "name": "manager", "running": True},
            "worker-1": {"id": "s-w1", "name": "worker-1", "running": True},
        }
        self.post_sessions = dict(self.pre_sessions)
        self.serve_commit: str | None = self.initial_sha
        self.include_serve_commit: bool = True
        self._closing = False

        env_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                code = env_ref.post_http_status if env_ref.restarted_marker.exists() else env_ref.pre_http_status
                self.send_response(code)
                if code == 401:
                    self.send_header("WWW-Authenticate", 'Basic realm="flotilla"')
                self.end_headers()
                self.wfile.write(b"Unauthorized" if code == 401 else b"Error")

        self.http_server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.http_thread = threading.Thread(target=self.http_server.serve_forever, daemon=True)
        self.http_thread.start()

        self.sock_path = self.state / "flotilla.sock"
        self.unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.unix_sock.bind(str(self.sock_path))
        self.unix_sock.listen(16)
        self.unix_sock.settimeout(0.1)
        self.sock_thread = threading.Thread(target=self._serve_unix, daemon=True)
        self.sock_thread.start()

        self._install_shims()
        self.config = Config(
            home=self.repo,
            claude_home=self.base / "ch",
            harness=self.base / "harness.md",
            port=self.port,
            bind="127.0.0.1",
            frontend_dist=self.repo / "frontend" / "dist",
        )
        # Put fakebin first on PATH so uv, npm, screen, flotilla hit our isolated shims
        clean_path = os.pathsep.join(
            p for p in os.environ.get("PATH", "").split(os.pathsep) if "/flotilla/bin/rtk" not in p
        )
        self.path_str = f"{self.fakebin}{os.pathsep}{clean_path}"
        monkeypatch.setenv("PATH", self.path_str)
        monkeypatch.setenv("FLOTILLA_HOME", str(self.repo))
        monkeypatch.setenv("FLOTILLA_PORT", str(self.port))
        monkeypatch.setenv("FLOTILLA_BIND", "127.0.0.1")
        monkeypatch.delenv("FLOTILLA_RTK_FILTER", raising=False)

    def _serve_unix(self):
        while not self._closing:
            try:
                conn, _ = self.unix_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                line = conn.makefile().readline()
                if not line:
                    continue
                req = json.loads(line)
                op = req.get("op")
                if op == "board":
                    sessions = self.post_sessions if self.restarted_marker.exists() else self.pre_sessions
                    board = {
                        "sessions": sessions,
                        "cards": {},
                        "messages": [],
                    }
                    if self.include_serve_commit:
                        board["serve_commit"] = self.serve_commit
                    reply = {"code": 0, "message": json.dumps(board)}
                else:
                    reply = {"code": 2, "message": f"unknown request '{op}'"}
                conn.sendall((json.dumps(reply) + "\n").encode())
            except Exception:
                pass
            finally:
                conn.close()

    def _install_shims(self):
        py = sys.executable
        log_p = str(self.calls_log)
        rst_p = str(self.restarted_marker)
        slog_p = str(self.serve_log)

        uv_shim = self.fakebin / "uv"
        uv_shim.write_text(
            f"#!{py}\n"
            "import json, os, sys\n"
            f"LOG, RST, SLOG = {log_p!r}, {rst_p!r}, {slog_p!r}\n"
            "argv = sys.argv[1:]\n"
            "with open(LOG, 'a') as fh:\n"
            "    fh.write(json.dumps({'cmd': 'uv', 'argv': argv, 'bind': os.environ.get('FLOTILLA_BIND'), 'cwd': os.getcwd(), 'virtual_env': os.environ.get('VIRTUAL_ENV')}) + '\\n')\n"
            "if 'up' in argv:\n"
            "    open(RST, 'w').write('1')\n"
            "    open(SLOG, 'a').write('INFO: restarted via uv run flotilla up\\n')\n"
            "sys.exit(0)\n"
        )
        uv_shim.chmod(0o755)

        npm_shim = self.fakebin / "npm"
        npm_shim.write_text(
            f"#!{py}\n"
            "import json, os, sys\n"
            f"LOG = {log_p!r}\n"
            "argv = sys.argv[1:]\n"
            "with open(LOG, 'a') as fh:\n"
            "    fh.write(json.dumps({'cmd': 'npm', 'argv': argv, 'cwd': os.getcwd()}) + '\\n')\n"
            "if 'build' in argv:\n"
            "    os.makedirs('dist', exist_ok=True)\n"
            "    open('dist/index.html', 'w').write('<html>built</html>\\n')\n"
            "sys.exit(0)\n"
        )
        npm_shim.chmod(0o755)

        flotilla_shim = self.fakebin / "flotilla"
        flotilla_shim.write_text(
            f"#!{py}\n"
            "import json, os, sys\n"
            f"LOG, RST, SLOG = {log_p!r}, {rst_p!r}, {slog_p!r}\n"
            "argv = sys.argv[1:]\n"
            "with open(LOG, 'a') as fh:\n"
            "    fh.write(json.dumps({'cmd': 'flotilla', 'argv': argv, 'bind': os.environ.get('FLOTILLA_BIND')}) + '\\n')\n"
            "if argv and argv[0] == 'up':\n"
            "    open(RST, 'w').write('1')\n"
            "    open(SLOG, 'a').write('INFO: restarted via flotilla up\\n')\n"
            "sys.exit(0)\n"
        )
        flotilla_shim.chmod(0o755)

    def calls(self) -> list[dict]:
        if not self.calls_log.exists():
            return []
        return [json.loads(line) for line in self.calls_log.read_text().splitlines() if line.strip()]

    def mutating_calls(self) -> list[dict]:
        """Return all recorded external tool calls."""
        return self.calls()

    def make_branch(self, name: str, commits: list[tuple[dict[str, str], str]], *, worktree: Path | None = None) -> Path:
        """Create a branch off main with commits [(files_dict, msg), ...], optionally in a linked worktree."""
        if worktree is not None:
            _git(self.repo, "worktree", "add", "-b", name, str(worktree), "main")
            target = worktree
        else:
            _git(self.repo, "checkout", "-b", name, "main")
            target = self.repo
        try:
            for files, msg in commits:
                for rel, content in files.items():
                    p = target / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content)
                _git(target, "add", ".")
                _git(target, "commit", "-m", msg)
        finally:
            if worktree is None:
                _git(self.repo, "checkout", "main")
        return target

    def origin_main_sha(self) -> str:
        return _git(self.origin, "rev-parse", "refs/heads/main")

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            **GIT_ENV,
            "PATH": self.path_str,
            "PYTHONPATH": str(REPO),
            "FLOTILLA_HOME": str(self.repo),
            "FLOTILLA_PORT": str(self.port),
            "FLOTILLA_BIND": "127.0.0.1",
        }
        env.pop("FLOTILLA_RTK_FILTER", None)
        return subprocess.run(
            [sys.executable, "-P", "-m", "flotilla", *args],
            env=env,
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def close(self):
        self._closing = True
        self.http_server.shutdown()
        self.http_server.server_close()
        try:
            self.unix_sock.close()
        except OSError:
            pass
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture
def denv(monkeypatch):
    env = FakeDeployEnv(monkeypatch)
    yield env
    env.close()


# ---- D13: Preflight validation, --dry-run safety, and flotilla land alias


def test_d13_preflight_refusals_make_zero_mutations(denv):
    """D13: invalid repo, dirty tree, missing/0-ahead branch, >1 commits without --message, bad message, conflict, dirty worktree, and missing --yes all exit 2 with zero mutations."""
    # 1. Target --repo is not a git repo
    not_git = denv.base / "not_git"
    not_git.mkdir()
    rc, _ = run_deploy(denv.config, DeployOptions(repo=not_git, yes=True))
    assert rc == 2

    # 2. Missing branch
    rc, _ = run_deploy(denv.config, DeployOptions(branch="no-such-branch", repo=denv.repo, yes=True))
    assert rc == 2

    # 3. Branch with 0 commits ahead of main
    _git(denv.repo, "branch", "empty-branch", "main")
    rc, _ = run_deploy(denv.config, DeployOptions(branch="empty-branch", repo=denv.repo, yes=True))
    assert rc == 2

    # 4. Branch with >1 commits ahead and --message omitted
    denv.make_branch(
        "multi-commit",
        [
            ({"flotilla/a.py": "a = 1\n"}, "first"),
            ({"flotilla/b.py": "b = 2\n"}, "second"),
        ],
    )
    rc, _ = run_deploy(denv.config, DeployOptions(branch="multi-commit", repo=denv.repo, yes=True))
    assert rc == 2

    # 5. Empty / whitespace / multi-line --message
    for bad_msg in ("", "   ", "first line\nsecond line"):
        rc, _ = run_deploy(
            denv.config,
            DeployOptions(branch="multi-commit", message=bad_msg, repo=denv.repo, yes=True),
        )
        assert rc == 2, repr(bad_msg)

    # 6. Missing --yes without --dry-run
    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="multi-commit", message="squash multi", repo=denv.repo, yes=False, dry_run=False),
    )
    assert rc == 2

    # 7. Merge conflict detected by git merge-tree
    denv.make_branch("conflict-branch", [({"flotilla/__init__.py": "__version__ = 'conflict'\n"}, "conflict edit")])
    (denv.repo / "flotilla" / "__init__.py").write_text("__version__ = 'main-diverged'\n")
    _git(denv.repo, "add", "flotilla/__init__.py")
    _git(denv.repo, "commit", "-m", "main edit")
    main_after_edit = _git(denv.repo, "rev-parse", "HEAD")
    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="conflict-branch", message="try conflict", repo=denv.repo, yes=True),
    )
    assert rc == 2

    # 8. Dirty linked worktree with --prune-worktree
    wt_dir = denv.base / "wt-dirty"
    denv.make_branch("dirty-wt-branch", [({"frontend/src/a.ts": "export const a = 1;\n"}, "clean commit")], worktree=wt_dir)
    (wt_dir / "frontend" / "src" / "a.ts").write_text("export const a = 999;\n")
    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="dirty-wt-branch", repo=denv.repo, prune_worktree=True, yes=True),
    )
    assert rc == 2

    # 9. Dirty tracked working tree in target repo
    (denv.repo / "prompts" / "role.md").write_text("# Dirty\n")
    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="multi-commit", message="squash multi", repo=denv.repo, yes=True),
    )
    assert rc == 2
    _git(denv.repo, "checkout", "--", "prompts/role.md")

    # Zero mutations happened throughout all refusals
    assert _git(denv.repo, "rev-parse", "HEAD") == main_after_edit
    assert not (denv.state / "graph.json.bak").exists()
    assert denv.mutating_calls() == []


def test_d13_dry_run_plans_with_zero_mutations_and_land_alias_matches(denv):
    """D13: --dry-run runs preflight, prints plan (and JSON with --json), makes zero mutations, exits 0; flotilla land behaves identically."""
    wt_dir = denv.base / "wt-feat"
    denv.make_branch(
        "feat-both",
        [
            ({"flotilla/mod.py": "x = 1\n", "frontend/src/app.ts": "export const v = 2;\n"}, "add feature"),
        ],
        worktree=wt_dir,
    )

    r_deploy = denv.cli(
        "deploy",
        "feat-both",
        "--repo",
        str(denv.repo),
        "--push",
        "--prune-worktree",
        "--dry-run",
        "--json",
    )
    assert r_deploy.returncode == 0, (r_deploy.stdout, r_deploy.stderr)
    plan_deploy = json.loads(r_deploy.stdout)

    r_land = denv.cli(
        "land",
        "feat-both",
        "--repo",
        str(denv.repo),
        "--push",
        "--prune-worktree",
        "--dry-run",
        "--json",
    )
    assert r_land.returncode == 0, (r_land.stdout, r_land.stderr)
    plan_land = json.loads(r_land.stdout)
    assert plan_land == plan_deploy

    # Zero mutations to git, files, origin, worktree, or screens
    assert _git(denv.repo, "rev-parse", "HEAD") == denv.initial_sha
    assert denv.origin_main_sha() == denv.initial_sha
    assert wt_dir.exists()
    assert not (denv.state / "graph.json.bak").exists()
    assert denv.mutating_calls() == []


# ---- D14: Deterministic squash-land, backup, conditional build & restart


def test_d14_backend_and_frontend_branch_squash_backup_build_restart(denv):
    """D14: backend+frontend branch backs up graph.json, squashes into 1 commit on main, runs uv sync + npm build, restarts exact screen, verifies 401/log/sessions."""
    denv.make_branch(
        "feat-full",
        [
            ({"flotilla/new_mod.py": "VAL = 1\n"}, "wip 1"),
            ({"frontend/src/app.ts": "export const v = 2;\n"}, "wip 2"),
        ],
    )
    graph_bytes = denv.graph_json.read_bytes()

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-full", message="Add full feature", repo=denv.repo, yes=True),
    )
    assert rc == 0

    # Backup created with exact bytes
    bak = denv.state / "graph.json.bak"
    assert bak.exists() and bak.read_bytes() == graph_bytes

    # Squashed into exactly one commit ahead of initial_sha with exact one-line message
    assert _git(denv.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(denv.repo, "rev-list", "--count", f"{denv.initial_sha}..HEAD") == "1"
    assert _git(denv.repo, "log", "-1", "--format=%B") == "Add full feature"

    calls = denv.mutating_calls()
    assert any(c["cmd"] == "uv" and "sync" in c["argv"] for c in calls), calls
    assert any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls), calls
    down_idx = next(
        (i for i, c in enumerate(calls) if c["cmd"] == "uv" and c["argv"] == ["run", "flotilla", "down"]),
        None,
    )
    up_idx = next(
        (i for i, c in enumerate(calls) if c["cmd"] == "uv" and c["argv"] == ["run", "flotilla", "up"]),
        None,
    )
    assert down_idx is not None and up_idx is not None and down_idx < up_idx, calls
    assert not any(c["cmd"] == "screen" for c in calls), calls
    assert denv.restarted_marker.exists()
    # Without --push, origin is untouched
    assert denv.origin_main_sha() == denv.initial_sha


def test_d14_frontend_only_branch_builds_without_sync_or_restart(denv):
    """D14: frontend-only branch backs up graph.json, squashes, runs npm run build, skips uv sync and serve restart."""
    denv.make_branch("feat-ui", [({"frontend/src/app.ts": "export const v = 3;\n"}, "Update UI")])

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-ui", repo=denv.repo, yes=True),
    )
    assert rc == 0
    assert (denv.state / "graph.json.bak").exists()
    assert _git(denv.repo, "log", "-1", "--format=%B") == "Update UI"

    calls = denv.mutating_calls()
    assert any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls), calls
    assert not any(c["cmd"] == "uv" and "sync" in c["argv"] for c in calls), calls
    assert not any(c["cmd"] == "uv" and "down" in c["argv"] for c in calls), calls
    assert not denv.restarted_marker.exists()


def test_d14_backend_only_branch_syncs_and_restarts_without_npm_build(denv):
    """D14: backend-only branch with frontend/dist/index.html present runs uv sync and restarts serve without npm run build."""
    denv.make_branch("feat-be", [({"flotilla/be.py": "X = 42\n"}, "Update backend")])

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-be", repo=denv.repo, yes=True),
    )
    assert rc == 0
    assert _git(denv.repo, "log", "-1", "--format=%B") == "Update backend"

    calls = denv.mutating_calls()
    assert any(c["cmd"] == "uv" and "sync" in c["argv"] for c in calls), calls
    assert not any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls), calls
    assert denv.restarted_marker.exists()


def test_d14_no_restart_skips_serve_restart_even_on_backend_change(denv):
    """D14: --no-restart skips restarting flotilla-serve even when backend files changed."""
    denv.make_branch("feat-be-nr", [({"flotilla/nr.py": "NR = 1\n"}, "Backend change")])

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-be-nr", repo=denv.repo, no_restart=True, yes=True),
    )
    assert rc == 0
    calls = denv.mutating_calls()
    assert any(c["cmd"] == "uv" and "sync" in c["argv"] for c in calls), calls
    assert not any(c["cmd"] == "uv" and "down" in c["argv"] for c in calls), calls
    assert not denv.restarted_marker.exists()


def test_d14_deploy_current_main_diffs_against_serve_commit_and_falls_back_when_unknown(denv):
    """D14: deploying current main (no branch positional) diffs against serve_commit (socket or sqlite state/flotilla.db); unknown serve_commit rebuilds and restarts."""
    # Commit a frontend-only change directly on main while serve_commit is initial_sha
    (denv.repo / "frontend" / "src" / "app.ts").write_text("export const v = 9;\n")
    _git(denv.repo, "add", "frontend/src/app.ts")
    _git(denv.repo, "commit", "-m", "main ui tweak")

    rc, _ = run_deploy(denv.config, DeployOptions(branch=None, repo=denv.repo, yes=True))
    assert rc == 0
    calls = denv.mutating_calls()
    assert any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls), calls
    assert not denv.restarted_marker.exists()

    # Omit serve_commit from unix socket board (matching real say.board_json) -> read serve_revision from state/flotilla.db
    denv.calls_log.unlink(missing_ok=True)
    denv.include_serve_commit = False
    db_path = denv.state / "flotilla.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO events(ts, type, event) VALUES (?, ?, ?)",
            (
                "2026-01-01T00:00:00Z",
                "serve_revision",
                json.dumps({"type": "serve_revision", "commit": denv.initial_sha}),
            ),
        )
        db.commit()

    rc_db, _ = run_deploy(denv.config, DeployOptions(branch=None, repo=denv.repo, yes=True))
    assert rc_db == 0
    calls_db = denv.mutating_calls()
    assert any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls_db), calls_db
    assert not any(c["cmd"] == "uv" and "sync" in c["argv"] for c in calls_db), calls_db
    assert not denv.restarted_marker.exists()

    # Now serve_commit is unknown (not on socket and no DB fallback) -> falls back to rebuild + restart
    db_path.unlink(missing_ok=True)
    denv.calls_log.unlink(missing_ok=True)
    denv.include_serve_commit = True
    denv.serve_commit = None
    rc2, _ = run_deploy(denv.config, DeployOptions(branch=None, repo=denv.repo, yes=True))
    assert rc2 == 0
    calls2 = denv.mutating_calls()
    assert any(c["cmd"] == "npm" and "build" in c["argv"] for c in calls2), calls2
    assert denv.restarted_marker.exists()


def test_d14_deploy_from_worktree_restarts_serve_in_target_repo_with_clean_venv(denv, monkeypatch):
    """D14: deploying from a linked worktree with VIRTUAL_ENV set restarts serve in denv.repo with VIRTUAL_ENV stripped and prunes the worktree."""
    linked_worktree = denv.base / "wt-active"
    denv.make_branch(
        "feat-wt-cwd",
        [({"flotilla/wt_mod.py": "WT = 1\n"}, "Worktree backend change")],
        worktree=linked_worktree,
    )
    monkeypatch.chdir(linked_worktree)
    monkeypatch.setenv("VIRTUAL_ENV", "/fake/worktree/.venv")

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-wt-cwd", repo=denv.repo, prune_worktree=True, yes=True),
    )
    assert rc == 0

    up_calls = [c for c in denv.mutating_calls() if c["cmd"] == "uv" and c["argv"] == ["run", "flotilla", "up"]]
    assert len(up_calls) == 1, denv.mutating_calls()
    assert up_calls[0]["cwd"] == str(denv.repo)
    assert up_calls[0]["virtual_env"] is None
    assert not linked_worktree.exists()
    assert "feat-wt-cwd" not in _git(denv.repo, "branch")


# ---- D15: Health failure aborts push/prune; optional --push and --prune-worktree


def test_d15_http_health_failure_exits_1_and_aborts_push_and_prune(denv):
    """D15: when HTTP verification does not return 401 after restart, deploy exits 1 and does not push or prune worktree."""
    wt_dir = denv.base / "wt-fail-http"
    denv.make_branch("feat-http-fail", [({"flotilla/fail.py": "F = 1\n"}, "Break http")], worktree=wt_dir)
    denv.post_http_status = 500

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-http-fail", repo=denv.repo, push=True, prune_worktree=True, yes=True),
    )
    assert rc == 1
    assert denv.origin_main_sha() == denv.initial_sha
    assert wt_dir.exists()
    assert "feat-http-fail" in _git(denv.repo, "branch")


def test_d15_missing_session_after_restart_exits_1_and_aborts_push_and_prune(denv):
    """D15: when a pre-deploy board session is missing after restart, deploy exits 1 and does not push or prune worktree."""
    wt_dir = denv.base / "wt-fail-sess"
    denv.make_branch("feat-sess-fail", [({"flotilla/sess.py": "S = 1\n"}, "Drop session")], worktree=wt_dir)
    # Drop worker-1 from post-restart board sessions
    denv.post_sessions = {"manager": denv.pre_sessions["manager"]}

    rc, _ = run_deploy(
        denv.config,
        DeployOptions(branch="feat-sess-fail", repo=denv.repo, push=True, prune_worktree=True, yes=True),
    )
    assert rc == 1
    assert denv.origin_main_sha() == denv.initial_sha
    assert wt_dir.exists()
    assert "feat-sess-fail" in _git(denv.repo, "branch")


def test_d15_push_and_prune_worktree_succeed_after_passing_verification(denv):
    """D15: with --push and --prune-worktree and passing verification, pushes main to origin, removes clean linked worktree, deletes local branch, and preserves target repo."""
    wt_dir = denv.base / "wt-land-ok"
    denv.make_branch("feat-land-ok", [({"flotilla/ok.py": "OK = True\n"}, "Ship feature")], worktree=wt_dir)

    r = denv.cli("land", "feat-land-ok", "--repo", str(denv.repo), "--push", "--prune-worktree", "--yes")
    assert r.returncode == 0, (r.stdout, r.stderr)

    new_main = _git(denv.repo, "rev-parse", "HEAD")
    assert new_main != denv.initial_sha
    assert denv.origin_main_sha() == new_main
    assert not wt_dir.exists()
    assert "feat-land-ok" not in _git(denv.repo, "branch")
    assert denv.repo.is_dir() and _git(denv.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@pytest.mark.parametrize("action", ["compact", "clear", "reload", "switch-agent"])
def test_deploy_refuses_active_lifecycle_action(denv, action):
    """D7: Refuse a backend deploy before stopping an active session's serve."""
    denv.make_branch("feat-be", [({"flotilla/be.py": "X = 42\n"}, "Update backend")])
    denv.pre_sessions["worker-1"]["lifecycle_action"] = action
    rc, report = run_deploy(denv.config, DeployOptions(branch="feat-be", repo=denv.repo, yes=True))
    assert rc != 0, report
    assert action in report["error"].lower()
    assert not any("down" in c["argv"] for c in denv.mutating_calls())
