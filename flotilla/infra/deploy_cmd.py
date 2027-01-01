"""Deterministic flotilla deploy / land CLI command orchestration."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla.server import REPO, make_state

if TYPE_CHECKING:
    from flotilla.server import Config

UV_STRIP_ENV: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "UV_RUN_RECURSION_DEPTH",
    "UV",
    "PYTHONPATH",
)

SERVE_STRIP_ENV: tuple[str, ...] = (
    "FLOTILLA_NAME",
    "FLOTILLA_ID",
    "FLOTILLA_RUNNER_PID",
)


def _clean_uv_env(
    extra: dict[str, str] | None = None, *, strip: tuple[str, ...] = ()
) -> dict[str, str]:
    """Return an environment stripped of caller venv/uv overrides so uv runs in the target repo."""
    drop = set(UV_STRIP_ENV) | set(strip)
    return {k: v for k, v in os.environ.items() if k not in drop} | (extra or {})


@dataclass(frozen=True)
class DeployOptions:
    """Options for running flotilla deploy / land."""

    branch: str | None = None
    message: str | None = None
    repo: Path | None = None
    bind: str | None = None
    port: int | None = None
    push: bool = False
    prune_worktree: bool = False
    no_restart: bool = False
    dry_run: bool = False
    yes: bool = False
    as_json: bool = False


def _run(args, **options):
    """Run a noninteractive deploy command with captured diagnostics."""
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        **options,
    )


def _git(repo: Path, *args: str) -> str | None:
    """Return trimmed git output, distinguishing failure from empty output."""
    result = _run(["git", "-C", str(repo), *args])
    return None if result.returncode else result.stdout.strip()


def _find_linked_worktree(repo: Path, branch: str) -> Path | None:
    """Find a checkout of the requested branch outside the deployment root."""
    listing = _git(repo, "worktree", "list", "--porcelain") or ""
    for entry in listing.split("\n\n"):
        fields = {}
        for line in entry.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value.strip()
        if fields.get("branch") == f"refs/heads/{branch}" and "worktree" in fields:
            path = Path(fields["worktree"])
            try:
                resolved = path.resolve()
            except OSError:
                return path
            if resolved != repo.resolve():
                return resolved


def _query_board(sock_path: Path) -> dict | None:
    """Query the live board over the unix socket and return its parsed dict, or None if unavailable."""
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5.0)
            connection.connect(str(sock_path))
            connection.sendall(b'{"op": "board"}\n')
            line = connection.makefile().readline()
        response = json.loads(line)
        if response.get("code") != 0:
            return None
        board = json.loads(response["message"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return board if isinstance(board, dict) else None


def _read_serve_commit(config: Config) -> str | None:
    """Read the running serve commit from the live board socket, else state/flotilla.db read-only."""
    board = _query_board(config.state / "flotilla.sock")
    if board is not None:
        for key in ("serve_commit", "serve_revision"):
            value = board.get(key)
            if isinstance(value, str) and value:
                return value
        if "serve_commit" in board or "serve_revision" in board:
            return None
    db_path = config.db
    if not db_path.is_file():
        return None
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT event FROM events WHERE type = 'serve_revision' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        event = json.loads(row[0]) if row else {}
    except (sqlite3.Error, OSError, ValueError):
        return None
    commit = event.get("commit")
    return commit if isinstance(commit, str) and commit else None


def _query_board_sessions(sock_path: Path) -> dict | None:
    """Return live session rows, or None when serve is unavailable."""
    board = _query_board(sock_path)
    sessions = board.get("sessions") if board else None
    return sessions if isinstance(sessions, dict) else None


def _deploy_blocker(sessions: dict | None) -> str | None:
    """Check current actions and the progress fields exposed by older servers."""
    for name, row in (sessions or {}).items():
        action = row.get("lifecycle_action")
        if row.get("reloading"):
            action = "reload"
        elif row.get("switch_progress"):
            action = "switch-agent"
        if action:
            return f"cannot deploy while {name} has {action} in progress"
    return None


def _check_http_status(url: str, *, retries: int = 1) -> int | None:
    """Send an unauthenticated GET request to url (bypassing proxies) and return the HTTP status code or None."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(max(retries, 1)):
        try:
            with opener.open(url, timeout=5.0) as response:
                return response.status
        except urllib.error.HTTPError as err:
            return err.code
        except (urllib.error.URLError, OSError):
            if attempt + 1 < retries:
                time.sleep(0.2)
    return None


def _tail_file(path: Path, lines: int = 20) -> list[str]:
    """Return the last N lines of path if it exists, else an empty list."""
    try:
        return (
            path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
            if path.is_file()
            else []
        )
    except OSError:
        return []


def _restart_serve(
    config: Config, bind: str, port: int, repo: Path
) -> tuple[bool, str | None]:
    """Stop the running flotilla serve (if any) and start a fresh one from repo's venv."""
    home = {"FLOTILLA_HOME": str(config.home)}
    overrides = {
        "FLOTILLA_BIND": bind,
        "FLOTILLA_PORT": str(port),
        "FLOTILLA_FRONTEND_DIST": str(repo / "frontend" / "dist"),
    }
    for action, extra in (("down", home), ("up", home | overrides)):
        env = _clean_uv_env(extra, strip=SERVE_STRIP_ENV)
        result = _run(["uv", "run", "flotilla", action], cwd=str(repo), env=env)
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            return False, f"flotilla {action} failed" + (
                f": {detail}" if detail else ""
            )
    return True, None


def _changed_paths(repo, base, tip):
    """Preserve the distinction between an unknown and an empty diff."""
    paths = _git(repo, "diff", "--name-only", base, tip)
    if paths is not None:
        return [line.strip() for line in paths.splitlines() if line.strip()]


def run_deploy(config: Config, opts: DeployOptions) -> tuple[int, dict]:
    """Plan and optionally execute a deterministic deploy; return (exit_code, result_dict)."""

    plan = None
    actions: list[str] = []

    def outcome(code=0, error=None, **details):
        """Include the plan and completed actions in every deploy outcome."""
        return code, {
            "ok": code == 0,
            "dry_run": opts.dry_run,
            "plan": plan,
            "actions": actions,
            "error": error,
            **details,
        }

    refuse = partial(outcome, 2)

    if opts.message is not None and (
        "\n" in opts.message or "\r" in opts.message or not opts.message.strip()
    ):
        return refuse("--message must be a non-empty single line")
    repo = opts.repo.expanduser().resolve() if opts.repo is not None else REPO
    if not repo.is_dir():
        return refuse(f"repo is not a directory: {repo}")
    git = partial(_git, repo)
    verify = partial(git, "rev-parse", "--verify", "--quiet")
    if git("rev-parse", "--is-inside-work-tree") != "true":
        return refuse(f"not a git repository: {repo}")
    root = git("rev-parse", "--show-toplevel")
    if root is None or Path(root).resolve() != repo:
        return refuse(f"not a git repository root: {repo}")
    if verify("refs/heads/main") is None:
        return refuse(f"branch 'main' does not exist in {repo}")
    dirty = git("status", "--porcelain", "--untracked-files=no")
    if dirty is None:
        return refuse(f"git status failed in {repo}")
    if dirty:
        return refuse("tracked working tree is dirty")
    on_main = git("symbolic-ref", "--short", "-q", "HEAD") == "main"
    branch = opts.branch
    prune = opts.prune_worktree and branch is not None
    commit_message = linked_worktree = changed_paths = None
    if branch is None:
        if not on_main:
            return refuse("not on main; pass <branch> or checkout main")
        revision = _read_serve_commit(config)
        if revision is not None and verify(f"{revision}^{{commit}}") is not None:
            changed_paths = _changed_paths(repo, revision, "HEAD")
    else:
        if verify(f"refs/heads/{branch}") is None:
            return refuse(f"branch '{branch}' does not exist")
        count = git("rev-list", "--count", f"main..{branch}")
        if count is None:
            return refuse(f"failed to inspect commits ahead of main for '{branch}'")
        ahead = int(count or "0")
        if ahead < 1:
            return refuse(f"branch '{branch}' has 0 commits ahead of main")
        if opts.message is not None:
            commit_message = opts.message.strip()
        elif ahead > 1:
            return refuse(
                f"branch '{branch}' has {ahead} commits ahead of main; pass --message"
            )
        else:
            commit_message = git("log", "-1", "--format=%s", branch)
            if not commit_message:
                return refuse(f"could not read commit message from '{branch}'")
        tree = git("merge-tree", "--write-tree", "main", branch)
        if tree is None:
            return refuse(f"merge conflict between main and '{branch}'")
        changed_paths = _changed_paths(repo, "main", tree.splitlines()[0].strip())
        if changed_paths is None:
            return refuse("failed to diff merged tree against main")
        if prune:
            linked_worktree = _find_linked_worktree(repo, branch)
            if linked_worktree and _git(linked_worktree, "status", "--porcelain") != "":
                return refuse(
                    f"linked worktree {linked_worktree} for '{branch}' is dirty"
                )
    if not opts.dry_run and not opts.yes:
        return refuse("deploy requires --yes (or pass --dry-run to preview)")
    frontend_dir = repo / "frontend"
    dist_index = frontend_dir / "dist" / "index.html"
    # An unknown running revision requires a full build.
    need_uv_sync = changed_paths is None or any(
        p.startswith(("flotilla/", "prompts/", "bin/"))
        or p in ("pyproject.toml", "uv.lock")
        for p in changed_paths
    )
    need_frontend_build = frontend_dir.is_dir() and (
        changed_paths is None
        or any(p.startswith("frontend/") for p in changed_paths)
        or not dist_index.exists()
    )
    need_restart = need_uv_sync and not opts.no_restart
    bind = opts.bind if opts.bind is not None else config.bind
    port = opts.port if opts.port is not None else config.port
    connect_host = "127.0.0.1" if bind == "0.0.0.0" else bind
    verify_url = f"http://{connect_host}:{port}/"
    graph_src, graph_bak = repo / "graph.json", config.state / "graph.json.bak"
    will_backup_graph = graph_src.is_file()

    plan = {
        "repo": str(repo),
        "branch": opts.branch,
        "target": "main",
        "squash": opts.branch is not None,
        "message": commit_message,
        "changed_paths": changed_paths,
        "backup_graph": will_backup_graph,
        "graph_backup_path": str(graph_bak) if will_backup_graph else None,
        "uv_sync": need_uv_sync,
        "frontend_build": need_frontend_build,
        "restart": need_restart,
        "verify_url": verify_url,
        "push": opts.push,
        "prune_worktree": prune,
        "worktree_path": str(linked_worktree) if linked_worktree else None,
        "delete_branch": prune,
    }

    if opts.dry_run:
        return outcome()

    sock_path = config.state / "flotilla.sock"
    pre_sessions = _query_board_sessions(sock_path)
    if blocker := _deploy_blocker(pre_sessions):
        return refuse(blocker)

    if will_backup_graph:
        make_state(config)
        shutil.copy2(graph_src, graph_bak)
        actions.append("backup_graph")

    failed = partial(outcome, 1)

    def git_step(label, *args):
        """Keep arguments separate from the human-readable step name."""
        result = _run(["git", "-C", str(repo), *label.split(), *args])
        if result.returncode:
            return f"git {label} failed: {(result.stderr or result.stdout).strip()}"

    if branch is not None:
        if not on_main and (error := git_step("checkout main")):
            return failed(error)
        if error := git_step("merge --squash", branch):
            return failed(error)
        if error := git_step("commit", "--allow-empty", "-m", commit_message):
            return failed(error)
        actions.append("squash_merge")
    head_commit = git("rev-parse", "HEAD")
    for enabled, action, cwd, args in (
        (need_uv_sync, "uv_sync", repo, ["uv", "sync"]),
        (need_frontend_build, "frontend_build", frontend_dir, ["npm", "run", "build"]),
    ):
        if enabled:
            env = {"env": _clean_uv_env()} if action == "uv_sync" else {}
            result = _run(args, cwd=str(cwd), **env)
            if result.returncode:
                return failed(
                    f"{' '.join(args)} failed: {(result.stderr or result.stdout).strip()}"
                )
            actions.append(action)
    if need_restart:
        if blocker := _deploy_blocker(_query_board_sessions(sock_path)):
            return failed(blocker)
        restarted, restart_err = _restart_serve(config, bind, port, repo)
        if not restarted:
            return failed(restart_err or "failed to restart flotilla serve")
        actions.append("restart_serve")

    http_status = _check_http_status(verify_url, retries=15 if need_restart else 3)
    serve_log_tail = _tail_file(config.state / "serve.log")
    health = {"http_status": http_status, "serve_log_tail": serve_log_tail}
    if http_status != 401:
        return failed(
            f"health check failed: expected HTTP 401 from {verify_url}, got {http_status}",
            **health,
        )
    post_sessions = _query_board_sessions(sock_path)
    if pre_sessions is not None:
        if post_sessions is None:
            return failed(
                "health check failed: board socket unavailable after deploy", **health
            )
        if missing := sorted(pre_sessions.keys() - post_sessions.keys()):
            return failed(
                f"health check failed: sessions missing after deploy: {', '.join(missing)}",
                **health,
            )
    actions.append("verify_health")

    for enabled, action, label, args in (
        (opts.push, "push", "push origin main", ()),
        (linked_worktree, "prune_worktree", "worktree remove", (str(linked_worktree),)),
        (prune, "delete_branch", "branch -D", (branch,)),
    ):
        if enabled:
            if error := git_step(label, *args):
                return failed(error)
            actions.append(action)

    return outcome(
        commit=head_commit,
        sessions=sorted(post_sessions) if post_sessions is not None else [],
        **health,
    )


def format_deploy_report(result: dict) -> str:
    """Format a human-readable summary or dry-run plan for flotilla deploy / land."""
    plan = result.get("plan")
    if not isinstance(plan, dict):
        return result.get("error") or ""
    header = "Deploy plan (dry-run):" if result.get("dry_run") else "Deploy complete:"
    target = (
        f"squash: {plan['branch']} -> main ({plan['message']})"
        if plan["squash"]
        else "target: current main (no squash)"
    )
    lines = [header, f"  {target}"]
    lines.append(
        f"  backup graph.json: {'yes -> ' + plan['graph_backup_path'] if plan['backup_graph'] else 'no'}"
    )
    lines.append(f"  uv sync: {'yes' if plan['uv_sync'] else 'no'}")
    lines.append(f"  frontend build: {'yes' if plan['frontend_build'] else 'no'}")
    lines.append(f"  restart flotilla serve: {'yes' if plan['restart'] else 'no'}")
    lines.append(
        f"  verify health: {plan['verify_url']} (HTTP 401, serve.log, sessions)"
    )
    lines.append(f"  push origin main: {'yes' if plan['push'] else 'no'}")
    wt_detail = (
        (plan["worktree_path"] or "branch only (no linked worktree)")
        if plan["prune_worktree"]
        else "no"
    )
    lines.append(f"  prune worktree: {wt_detail}")
    if result.get("commit"):
        lines.append(f"  commit: {result['commit']}")
    return "\n".join(lines)
