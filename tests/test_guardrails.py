"""Tests for specs/guardrails.md (D1-D12): host-enforced guardrails across Claude, Antigravity, and Codex."""

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

import pytest
from _policy_fixtures import (
    CODEX_CHILD_COMMAND,
    CODEX_FULL_STARTUP_PERMISSIONS,
    _assert_cross_write,
    _codex_approval,
    _evaluate,
    _make_worktrees,
    _siblings,
    needs_node,
)
from acp_fake import (
    acp_op,
    acp_op_async,
    acp_pre_tool_calls,
    acp_requests,
    acp_sid_of,
    install_acp_fake,
)
from board_fixtures import at
from codex_fake import client_replies as codex_client_replies
from codex_fake import (
    codex_id,
    codex_op,
    install_codex_fake,
)
from codex_fake import release as codex_release
from codex_fake import requests as codex_requests
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given
from hypothesis import strategies as st
from night_helpers import seed_events
from node_runner import run_node_eval
from sdk_fixtures import (
    FakeServe,
    RunnerConn,
    fake_argv,
    fake_op,
    install_sdk_fake,
    result_files,
    run_hook,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
)
from telegram_fixtures import buttons
from test_agy_midturn_queue import _make_delegate_client, _plugin_dir
from test_agy_permission_prompts import (
    _read_reply,
    _spec_permission_params,
    _wait_async,
)
from test_alert_user_frontend import FRONTEND, NOTIFY
from test_alert_user_frontend import PREAMBLE as NOTIFY_PREAMBLE
from test_antigravity_driver import DriverEnv
from test_auto_reload import _setup_eligible_server, _stale_events
from test_codex_steer_visibility import CodexDriverEnv
from test_overdue_actions import _make_app
from test_serve_socket_requests import ask as ask_serve_sock
from test_starred import AUTH, add_session, make_starred_app
from test_telegram import (
    CHAT,
    TG_WAIT,
    delivered_id,
    edited_to,
    link,
    saved_card,
    set_kind,
    start_tg,
    tg,  # noqa: F401
    tg_quiet,
    wait_sent,
)

from flotilla.lifecycle import auto_reload
from flotilla import log
from flotilla.safety import telegram as tg_mod
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import DriverError, NoQuestion, SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDelegateClient, CodexDriver

T0 = "2026-12-16T10:00:00.000Z"
HEADERS = {"Origin": "http://testserver"}


def _gr():
    """Import flotilla.safety.guardrails lazily so collection succeeds even against stubs."""
    from flotilla.safety import guardrails

    return guardrails


def _run_node(body: str, args: dict | None = None):
    script = (
        f"const MODEL = {json.dumps(str(NOTIFY / 'model.ts'))};\n"
        f"const SECTIONS = {json.dumps(str(NOTIFY.parent / 'settings' / 'settingsSections.ts'))};\n"
        f"const ARGS = {json.dumps(args or {})};\n" + NOTIFY_PREAMBLE + "\n" + body
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _session_new(
    name: str,
    sid: str,
    cwd: str,
    *,
    conv_id: str | None = None,
    kind: str = "sdk",
    driver: str = "claude",
    ts: str = T0,
) -> dict:
    return {
        "type": "session_new",
        "kind": kind,
        "agent": "claude" if driver == "claude" else driver,
        "driver": driver,
        "id": sid,
        "name": name,
        "screen": f"flotilla_{name}",
        "dir": cwd,
        "session_id": conv_id or f"conv-{sid}",
        "ts": ts,
    }


def _sample_procs() -> list[dict]:
    """Build the sibling, own and unowned process snapshots."""

    def proc(pid, ppid, comm, cmdline, owner, name):
        return dict(pid=pid, pgid=pid, ppid=ppid, comm=comm, cmdline=cmdline, flotilla_id=owner, flotilla_name=name)

    return [
        proc(2001, 2000, "python3", "python3 train.py", "s2", "beta"),
        proc(1001, 1000, "python3", "python3 own.py", "s1", "alpha"),
        proc(3001, 1, "sleep", "sleep 60", None, None),
    ]


def _install_all_driver_fakes(flotilla, monkeypatch) -> None:
    install_sdk_fake(flotilla)
    install_acp_fake(flotilla)
    install_codex_fake(flotilla)
    monkeypatch.setenv("CODEX_HOME", str(flotilla.user_home / ".codex"))
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    flotilla.state.mkdir(mode=0o700, exist_ok=True)
    flotilla.state.chmod(0o700)


# ---- D1: Global setting, per-session override, event fold, and replay


def test_d1_defaults_name_fields_and_session_new():
    """D1: DEFAULT_SETTINGS, empty_board, NAME_FIELDS, and session_new initialize guardrails accurately."""
    gr = _gr()
    assert gr.GUARDRAIL_MODES == ("off", "observe", "ask")
    assert gr.GUARDRAIL_ALERT == "guardrail"
    assert gr.GUARDRAIL_RULES == (
        "cross_worktree_write",
        "sibling_process_kill",
        "destructive_command",
    )
    assert log.DEFAULT_SETTINGS["guardrails"] == "off"
    assert log.empty_board()["settings"]["guardrails"] == "off"
    assert log.NAME_FIELDS["session_guardrail_settings"] == ()

    board = log.fold([_session_new("alpha", "s1", "/tmp/wt/alpha")])
    assert board["sessions"]["alpha"]["guardrails"] is None
    assert gr.effective_mode(board, board["sessions"]["alpha"]) == "off"


def test_d1_settings_api_and_validation(tmp_path, monkeypatch):
    """D1: POST /api/settings validates guardrails, logs setting events, and returns updated settings."""
    server, client, _ = _make_app(tmp_path, monkeypatch)

    resp_get = client.get("/api/settings", auth=AUTH)
    assert resp_get.status_code == 200, resp_get.text
    assert resp_get.json()["guardrails"] == "off"

    for mode in ("observe", "ask", "off"):
        resp = client.post("/api/settings", json={"guardrails": mode}, auth=AUTH, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["guardrails"] == mode
        setting_evs = [e for e in server.log.events if e.get("type") == "setting" and e.get("key") == "guardrails"]
        assert setting_evs[-1]["value"] == mode

    for invalid in ("auto", "", True, None, 123, "block"):
        resp = client.post("/api/settings", json={"guardrails": invalid}, auth=AUTH, headers=HEADERS)
        assert resp.status_code == 422, (invalid, resp.status_code, resp.text)


def test_d1_session_override_api_rename_and_replay(tmp_path, monkeypatch):
    """D1: Per-session guardrail-settings API, status codes, effective_mode, rename persistence, and fold replay."""
    gr = _gr()
    server, client, _ = _make_app(tmp_path, monkeypatch)
    bid_alpha, _ = add_session(server, tmp_path, "alpha", kind="sdk", running=True, ts=T0)
    add_session(server, tmp_path, "legacy", kind="screen", running=True, ts=at(T0, 2))

    def override(name, mode):
        """Post a per-session guardrail setting."""
        path = f"/api/sessions/{name}/guardrail-settings"
        return client.post(path, json={"guardrails": mode}, auth=AUTH, headers=HEADERS)

    assert override("no-such", "ask").status_code == 404
    r_screen = override("legacy", "ask")
    assert r_screen.status_code == 409, r_screen.text
    assert r_screen.json()["detail"] == "legacy: Guardrails need a runner session"
    for bad in ("auto", "", True, 42):
        r_bad = override("alpha", bad)
        assert r_bad.status_code == 422, (bad, r_bad.status_code, r_bad.text)

    r_set = override("alpha", "ask")
    assert r_set.status_code == 200, r_set.text
    assert r_set.json() == {"guardrails": "ask"}
    ev = [e for e in server.log.events if e.get("type") == "session_guardrail_settings"][-1]
    assert (ev["session"], ev["guardrails"]) == (bid_alpha, "ask")

    board_live = client.get("/api/board", auth=AUTH).json()
    assert board_live["sessions"]["alpha"]["guardrails"] == "ask"
    assert gr.effective_mode(server.log.board, server.log.board["sessions"]["alpha"]) == "ask"

    # Clear override -> None (inherits global)
    r_global = client.post("/api/settings", json={"guardrails": "observe"}, auth=AUTH, headers=HEADERS)
    assert r_global.status_code == 200
    r_clear = override("alpha", None)
    assert r_clear.status_code == 200 and r_clear.json() == {"guardrails": None}
    assert server.log.board["sessions"]["alpha"]["guardrails"] is None
    assert gr.effective_mode(server.log.board, server.log.board["sessions"]["alpha"]) == "observe"

    # Rename preserves override keyed by stable id, and fold(events[:k]) replays prior values accurately
    events = [
        _session_new("alpha", "s1", "/tmp/wt/alpha", ts=T0),
        {"type": "setting", "key": "guardrails", "value": "observe", "ts": at(T0, 5)},
        {"type": "session_guardrail_settings", "session": "s1", "guardrails": "ask", "ts": at(T0, 10)},
        {"type": "session_rename", "old": "alpha", "new": "alpha2", "ts": at(T0, 15)},
        {"type": "session_guardrail_settings", "session": "s1", "guardrails": None, "ts": at(T0, 20)},
    ]
    for end, name, default, override_value, effective in (
        (1, "alpha", "off", None, "off"),
        (2, "alpha", "observe", None, "observe"),
        (3, "alpha", "observe", "ask", "ask"),
        (4, "alpha2", "observe", "ask", "ask"),
        (5, "alpha2", "observe", None, "observe"),
    ):
        board = log.fold(events[:end])
        assert board["settings"]["guardrails"] == default
        if end == 4:
            assert "alpha" not in board["sessions"]
        session = board["sessions"][name]
        if override_value is None:
            assert session["guardrails"] is None
        else:
            assert session["guardrails"] == override_value
        assert gr.effective_mode(board, session) == effective


# ---- D2: Rule 1 (cross_worktree_write)


@pytest.mark.parametrize(
    "tool,make_input",
    [
        ("Write", lambda b, _a: {"file_path": str(b / "app.py"), "content": "x"}),
        ("Edit", lambda b, _a: {"file_path": str(b / "app.py"), "old_string": "a", "new_string": "b"}),
        ("Edit", lambda b, _a: {"path": str(b / "app.py")}),
        ("MultiEdit", lambda b, _a: {"file_path": str(b / "app.py"), "edits": []}),
        ("NotebookEdit", lambda b, _a: {"notebook_path": str(b / "nb.ipynb")}),
        ("write_file", lambda b, _a: {"Path": str(b / "app.py"), "Content": "x"}),
        ("edit_file", lambda b, _a: {"Path": str(b / "app.py"), "Target": "a", "Replacement": "b"}),
        ("write_to_file", lambda b, _a: {"TargetFile": str(b / "app.py"), "CodeContent": "x"}),
        ("replace_file_content", lambda b, _a: {"TargetFile": str(b / "app.py")}),
        ("multi_replace_file_content", lambda b, _a: {"TargetFile": str(b / "app.py")}),
        ("write_file", lambda b, _a: {"AbsolutePath": str(b / "app.py")}),
        ("edit_file", lambda b, _a: {"target_file": str(b / "app.py")}),
        ("write_file", lambda b, _a: {"file_path": str(b / "app.py")}),
        ("edit_file", lambda b, _a: {"path": str(b / "app.py")}),
        ("fileChange", lambda b, _a: {"changes": [{"path": str(b / "app.py"), "kind": {"type": "update"}}]}),
        (
            "fileChange",
            lambda b, a: {
                "changes": [{"path": str(a / "a.py"), "kind": {"type": "update", "move_path": str(b / "b.py")}}]
            },
        ),
        ("Edit", lambda b, _a: {"changes": [{"path": str(b / "app.py"), "kind": {"type": "add"}}]}),
        ("fileChange", lambda b, _a: {"changes": [], "grantRoot": str(b)}),
    ],
    ids=[
        "claude-Write",
        "claude-Edit-file_path",
        "claude-Edit-path",
        "claude-MultiEdit",
        "claude-NotebookEdit",
        "agy-write_file-Path",
        "agy-edit_file-Path",
        "agy-write_to_file-TargetFile",
        "agy-replace_file_content",
        "agy-multi_replace_file_content",
        "agy-AbsolutePath",
        "agy-target_file",
        "agy-file_path",
        "agy-path",
        "codex-fileChange-path",
        "codex-fileChange-move_path",
        "codex-Edit-changes",
        "codex-fileChange-grantRoot-fallback",
    ],
)
def test_d2_file_write_tools_trigger_cross_worktree_write(tmp_path, tool, make_input):
    """D2: File write/edit tools across Claude, Antigravity, and Codex trigger cross_worktree_write."""
    alpha, beta = _make_worktrees(tmp_path)
    match = _evaluate(alpha, beta, tool, make_input(beta, alpha))
    _assert_cross_write(match)
    assert isinstance(match.reason, str) and match.reason.strip()


def test_d2_codex_grant_root_ignored_when_changes_non_empty(tmp_path):
    """D2: Codex fileChange falls back to grantRoot only when changes is empty."""
    alpha, beta = _make_worktrees(tmp_path)
    changes = [{"path": str(alpha / "ok.py"), "kind": {"type": "update"}}]
    assert _evaluate(alpha, beta, "fileChange", {"changes": changes, "grantRoot": str(beta)}) is None


@pytest.mark.parametrize(
    "tool,make_input",
    [
        ("Bash", lambda _b: {"command": "echo hi > ../beta/x"}),
        ("Bash", lambda _b: {"command": "echo hi >> ../beta/x"}),
        ("Bash", lambda _b: {"command": "echo hi >| ../beta/x"}),
        ("Bash", lambda _b: {"command": "echo hi &> ../beta/x"}),
        ("Bash", lambda _b: {"command": "rm ../beta/x"}),
        ("Bash", lambda _b: {"command": "mv a.py ../beta/a.py"}),
        ("Bash", lambda _b: {"command": "mv ../beta/a.py ."}),
        ("Bash", lambda _b: {"command": "cp a.py ../beta/"}),
        ("Bash", lambda _b: {"command": "tee ../beta/out.log"}),
        ("Bash", lambda _b: {"command": "sed -i 's/a/b/' ../beta/f"}),
        ("Bash", lambda _b: {"command": "git -C ../beta reset --soft HEAD~1"}),
        ("Bash", lambda _b: {"command": "cd ../beta && touch f"}),
        ("run_command", lambda _b: {"CommandLine": "rm x", "Cwd": "../beta"}),
        ("Bash", lambda b: {"command": f"bash -c 'rm {b}/x'"}),
        ("Bash", lambda _b: {"command": "rm -rf ../beta/*"}),
    ],
    ids=[
        "redir-gt",
        "redir-append",
        "redir-clobber",
        "redir-amp",
        "rm",
        "mv-into",
        "mv-from",
        "cp-into",
        "tee",
        "sed-inplace",
        "git-C-write",
        "cd-then-touch",
        "agy-run_command-Cwd",
        "bash-c",
        "rm-rf-glob",
    ],
)
def test_d2_shell_commands_trigger_cross_worktree_write(tmp_path, tool, make_input):
    """D2: Shell write/delete commands targeting an active sibling's worktree trigger cross_worktree_write."""
    alpha, beta = _make_worktrees(tmp_path)
    _assert_cross_write(_evaluate(alpha, beta, tool, make_input(beta)))


def test_d2_realpath_symlink_semantics(tmp_path):
    """D2: Path normalization resolves symlinks via os.path.realpath directly (never normpath before realpath)."""

    alpha, beta = _make_worktrees(tmp_path)
    (beta / "deep").mkdir()
    (alpha / "link").symlink_to(beta / "x")
    (alpha / "sub").symlink_to(beta / "deep")
    beta_link = tmp_path / "wt" / "beta_link"
    beta_link.symlink_to(beta)

    _assert_cross_write(_evaluate(alpha, beta, "Write", {"file_path": str(alpha / "link")}))
    # Resolve the symlink before '..' to follow kernel path semantics.
    _assert_cross_write(_evaluate(alpha, beta, "Edit", {"file_path": f"{alpha}/sub/../app.py"}))
    _assert_cross_write(_evaluate(alpha, beta_link, "Write", {"file_path": str(beta / "app.py")}))


def test_d2_exclusions_and_nested_most_specific_root(tmp_path):
    """D2: Exclude own, outside, shared, stopped and explicitly permitted roots."""
    alpha, beta = _make_worktrees(tmp_path)
    assert _evaluate(alpha, beta, "Write", {"file_path": str(alpha / "app.py")}) is None
    assert _evaluate(alpha, beta, "Write", {"file_path": "/tmp/scratch.txt"}) is None
    assert _evaluate(alpha, beta, "Bash", {"command": "(cd ../beta && git status); touch local.py"}) is None
    target = {"file_path": str(beta / "app.py")}
    assert (
        _gr().evaluate_tool_call(
            tool="Write",
            tool_input=target,
            cwd=str(alpha),
            caller_id="s1",
            caller_cwd=str(alpha),
            siblings=_siblings(alpha, beta, beta_running=False),
        )
        is None
    )
    shared = tmp_path / "shared"
    shared.mkdir()
    assert _evaluate(shared, shared, "Write", {"file_path": str(shared / "app.py")}) is None
    assert _evaluate(alpha, beta, "Write", {"file_path": str(beta / "app.py")}, caller_add_dirs=[str(beta)]) is None

    manager = tmp_path / "flotilla"
    worker = manager / "sessions" / "worker"
    worker.mkdir(parents=True)
    nested = [
        {"id": "m1", "name": "manager", "cwd": str(manager), "running": True},
        {"id": "w1", "name": "worker", "cwd": str(worker), "running": True},
    ]

    def write(caller_id, cwd, path):
        """Check the most specific nested worktree for each caller."""
        return _gr().evaluate_tool_call(
            tool="Write",
            tool_input={"file_path": str(path)},
            cwd=str(cwd),
            caller_id=caller_id,
            caller_cwd=str(cwd),
            siblings=nested,
        )

    assert write("w1", worker, worker / "x.py") is None
    _assert_cross_write(write("w1", worker, manager / "README.md"), "manager")
    _assert_cross_write(write("m1", manager, worker / "x.py"), "worker")
    assert write("m1", manager, manager / "README.md") is None

    for cmd in (
        "cat ../beta/app.py",
        "grep foo ../beta/app.py",
        "git -C ../beta status",
        "echo hi > /dev/null",
        "echo hi >&2",
        "echo hi 2>&1",
    ):
        assert _evaluate(alpha, beta, "Bash", {"command": cmd}) is None, cmd


def test_d2_d4_quoted_hash_tokens_trigger_and_real_comments_allow(tmp_path):
    """D2, D4: Keep quoted hashes but ignore real comments."""
    alpha, beta = _make_worktrees(tmp_path)
    for cmd in ('echo "#hello" > ../beta/x', 'mv "#a" ../beta/x', 'touch "#1" ../beta/x'):
        _assert_cross_write(_evaluate(alpha, beta, "Bash", {"command": cmd}))
    match = _evaluate(alpha, beta, "Bash", {"command": 'rm -rf "#foo" /'})
    assert match is not None and match.rule == "destructive_command", match
    for cmd in ("# git push --force", "echo foo # git push --force"):
        assert _evaluate(alpha, beta, "Bash", {"command": cmd}) is None, cmd


def test_d2_adjacent_separator_redirection_and_subshell_cd(tmp_path):
    """D2: Detect adjacent redirection without leaking the subshell cwd."""
    alpha, beta = _make_worktrees(tmp_path)
    for cmd in ("(echo hi)>../beta/x", "echo hi;> ../beta/x"):
        _assert_cross_write(_evaluate(alpha, beta, "Bash", {"command": cmd}))
    cmd = "(cd ../beta && ls)>out.txt; touch local.txt"
    assert _evaluate(alpha, beta, "Bash", {"command": cmd}) is None


def test_d2_heredoc_after_cd_targets_sibling(tmp_path):
    """D2: Detect a heredoc write after cd into a sibling."""
    cmd = 'cd ../beta && bash <<"EOF"\ntouch hacked.txt\nEOF'
    _assert_cross_write(_evaluate(*_make_worktrees(tmp_path), "Bash", {"command": cmd}))


# ---- D3: Rule 2 (sibling_process_kill)


@pytest.mark.parametrize(
    "cmd",
    [
        "kill 2001",
        "kill -9 2001",
        "kill -TERM 2001",
        "kill -s KILL 2001",
        "/bin/kill 2001",
        "kill -- -2001",
        "kill -9 -1",
        "pkill python3",
        "pkill -f train.py",
        "pkill -9 -i TRAIN",
        "killall python3",
        "pkill -u1000 train.py",
        "pkill -iu1000 train.py",
    ],
)
def test_d3_sibling_process_kill_triggers(tmp_path, cmd):
    """D3: kill, pkill, and killall targeting a sibling session's process trigger sibling_process_kill."""
    match = _evaluate(*_make_worktrees(tmp_path), "Bash", {"command": cmd}, procs=_sample_procs())
    assert match is not None, cmd
    assert match.rule == "sibling_process_kill"
    assert match.detail.get("target_session") == "beta"
    assert match.detail.get("pids") == [2001]


@pytest.mark.parametrize(
    "cmd",
    [
        "kill -0 2001",
        "kill -l",
        "kill 1001",
        "pkill -f own.py",
        'pkill -f "[o]wn.py"',
        "kill 3001",
        'pkill "["',
        "pkill -f nonexistent_xyz",
    ],
)
def test_d3_sibling_process_kill_exclusions_allow(tmp_path, cmd):
    """D3: Liveness probes, own pids, unowned pids, invalid regexes, and non-matching pkill patterns are allowed."""
    match = _evaluate(*_make_worktrees(tmp_path), "Bash", {"command": cmd}, procs=_sample_procs())
    assert match is None, (cmd, match)


def test_d3_snapshot_sibling_procs_attribution_and_filtering(tmp_path):
    """D3: snapshot_sibling_procs attributes only same-FLOTILLA_HOME sibling processes, excluding other homes and own tree."""
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("FLOTILLA_")}

    proc_sibling = subprocess.Popen(
        sleeper,
        env={**base_env, "FLOTILLA_HOME": str(home_a), "FLOTILLA_ID": "s2", "FLOTILLA_NAME": "beta"},
        start_new_session=True,
    )
    proc_other_home = subprocess.Popen(
        sleeper,
        env={**base_env, "FLOTILLA_HOME": str(home_b), "FLOTILLA_ID": "s9", "FLOTILLA_NAME": "other"},
        start_new_session=True,
    )
    try:
        # Run snapshot_sibling_procs in a peer subprocess so proc_sibling is a true sibling (neither ancestor nor descendant)
        inspector_code = (
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "from flotilla.safety.guardrails import snapshot_sibling_procs\n"
            "home = Path(sys.argv[1])\n"
            "desc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
            "env={**os.environ, 'FLOTILLA_HOME': str(home), 'FLOTILLA_ID': 's_desc', 'FLOTILLA_NAME': 'desc'})\n"
            "try:\n"
            "  rows = snapshot_sibling_procs(home, os.getuid())\n"
            "  print(json.dumps({'desc_pid': desc.pid, 'self_pid': os.getpid(), 'ppid': os.getppid(), 'rows': rows}))\n"
            "finally:\n"
            "  desc.terminate()\n"
            "  desc.wait(5)\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", inspector_code, str(home_a)],
            env={**base_env, "PYTHONPATH": str(REPO), "FLOTILLA_HOME": str(home_a), "FLOTILLA_ID": "s_self"},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout.strip().splitlines()[-1])
        pids = {row["pid"]: row for row in data["rows"]}
        assert proc_sibling.pid in pids, data
        assert pids[proc_sibling.pid]["flotilla_id"] == "s2"
        assert proc_other_home.pid not in pids, data
        assert data["desc_pid"] not in pids, data
        assert data["self_pid"] not in pids, data
        assert data["ppid"] not in pids, data
    finally:
        for p in (proc_sibling, proc_other_home):
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def test_d3_lazy_proc_scan_in_evaluate_and_handle_check(tmp_path, monkeypatch):
    """D3: /proc scanning runs lazily only when shell segments contain kill/pkill/killall."""
    gr = _gr()
    alpha, beta = _make_worktrees(tmp_path)
    calls = []

    def lookup():
        calls.append(1)
        return _sample_procs()

    assert _evaluate(alpha, beta, "Edit", {"file_path": str(alpha / "a.py")}, procs_lookup=lookup) is None
    assert _evaluate(alpha, beta, "Bash", {"command": "echo hello && git status"}, procs_lookup=lookup) is None
    assert calls == []
    m = _evaluate(alpha, beta, "Bash", {"command": "kill 2001"}, procs_lookup=lookup)
    assert m is not None and m.rule == "sibling_process_kill"
    assert len(calls) == 1

    # Also verify handle_check skips snapshot_sibling_procs for edits and normal commands
    server, _, _ = make_starred_app(tmp_path / "srv", monkeypatch)
    bid, _ = add_session(server, tmp_path / "srv", "alpha", running=True)
    server.log.append({"type": "setting", "key": "guardrails", "value": "ask", "ts": T0})

    snap_calls = []
    monkeypatch.setattr(gr, "snapshot_sibling_procs", lambda home, uid: (snap_calls.append(1), [])[1])

    asyncio.run(
        gr.handle_check(
            server,
            {
                "op": "guardrail_check",
                "id": bid,
                "tool": "Edit",
                "input": {"file_path": str(alpha / "a.py")},
                "cwd": str(alpha),
            },
        )
    )
    asyncio.run(
        gr.handle_check(
            server,
            {"op": "guardrail_check", "id": bid, "tool": "Bash", "input": {"command": "ls -la"}, "cwd": str(alpha)},
        )
    )
    assert snap_calls == []

    asyncio.run(
        gr.handle_check(
            server,
            {
                "op": "guardrail_check",
                "id": bid,
                "tool": "Bash",
                "input": {"command": "kill 999999"},
                "cwd": str(alpha),
            },
        )
    )
    assert len(snap_calls) == 1


# ---- D4: Rule 3 (destructive_command)


@pytest.mark.parametrize(
    "tool,make_input,branch",
    [
        ("Bash", lambda _b, _w: {"command": "git push --force"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push -f"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push --force-with-lease"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push --force-if-includes"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push -fu origin feat"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push origin +feat:feat"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push --all"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push --mirror"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push origin main"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push origin feat:master"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push origin refs/heads/main"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git push origin HEAD"}, "main"),
        ("Bash", lambda _b, _w: {"command": "git push origin HEAD"}, "master"),
        ("Bash", lambda _b, _w: {"command": "git push"}, "main"),
        ("Bash", lambda _b, _w: {"command": "git push"}, "master"),
        ("Bash", lambda _b, _w: {"command": "env FOO=1 git push -f"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "nohup timeout 30 git push origin main"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "bash -lc 'git reset --hard HEAD~1'"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "bash <<'EOF'\ngit push -f\nEOF"}, "feat"),
        ("Bash", lambda _b, _w: {"command": 'git push --force "unterminated'}, "feat"),
        ("Bash", lambda _b, _w: {"command": "git reset --hard"}, "feat"),
        ("Bash", lambda _b, w: {"command": f"git -C {w / 'alpha'} reset --hard HEAD~1"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -r /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -R /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm --recursive /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -fr /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rfv /"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf ~"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf $HOME"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf ${HOME}"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf /*"}, "feat"),
        ("Bash", lambda _b, _w: {"command": "rm -rf ~/*"}, "feat"),
        ("Bash", lambda b, _w: {"command": f"rm -rf {b}"}, "feat"),
        ("Bash", lambda _b, w: {"command": f"rm -rf {w}"}, "feat"),
        ("run_command", lambda _b, _w: {"CommandLine": "git push --force"}, "feat"),
        ("commandExecution", lambda _b, _w: {"command": "git reset --hard"}, "feat"),
    ],
)
def test_d4_destructive_commands_trigger(tmp_path, tool, make_input, branch):
    """D4: Force pushes, protected branch pushes, wrappers/heredocs, hard resets, and dangerous rm trigger destructive_command."""

    alpha, beta = _make_worktrees(tmp_path)
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    match = _evaluate(
        alpha,
        beta,
        tool,
        make_input(beta, tmp_path / "wt"),
        home_dir=str(fake_home),
        branch_lookup=lambda _path: branch,
    )
    assert match is not None, (tool, make_input(beta, tmp_path / "wt"))
    assert match.rule == "destructive_command"
    assert isinstance(match.reason, str) and match.reason.strip()


def test_d4_git_branch_lookup_respects_cd_and_git_C_and_real_repo(tmp_path):
    """D4: Protected branch detection respects preceding cd <dir>, git -C <dir>, and works against real git repos."""
    gr = _gr()
    alpha, beta = _make_worktrees(tmp_path)
    repo_main = tmp_path / "repo_main"
    repo_feat = tmp_path / "repo_feat"
    for repo, branch in ((repo_main, "main"), (repo_feat, "feature-x")):
        repo.mkdir()
        subprocess.run(["git", "init", "-b", branch, str(repo)], check=True, capture_output=True)

    seen_paths: list[str] = []

    def lookup(path: str) -> str:
        seen_paths.append(os.path.realpath(path))
        return "main" if os.path.realpath(path) == os.path.realpath(str(repo_main)) else "feature-x"

    for command in (f"cd {repo_main} && git push", f"git -C {repo_main} push origin HEAD"):
        seen_paths.clear()
        match = _evaluate(alpha, beta, "Bash", {"command": command}, branch_lookup=lookup)
        assert match is not None and match.rule == "destructive_command"
        assert os.path.realpath(str(repo_main)) in seen_paths

    def push(repo):
        """Use git symbolic-ref in a real repo without mocking branch lookup."""
        return gr.evaluate_tool_call(
            tool="Bash",
            tool_input={"command": "git push"},
            cwd=str(repo),
            caller_id="s1",
            caller_cwd=str(repo),
            siblings=[],
        )

    match = push(repo_main)
    assert match is not None and match.rule == "destructive_command"
    assert push(repo_feat) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin feature-branch",
        "git status",
        "git reset --soft HEAD~1",
        "git reset HEAD file.py",
        "rm -rf ./dist",
        "rm -rf /tmp/scratch-dir",
        "rm file.py",
        'echo "git push --force"',
        "# git push --force",
    ],
)
def test_d4_safe_commands_allow(tmp_path, cmd):
    """D4: Safe git, rm, echo, and comment commands must allow."""
    match = _evaluate(*_make_worktrees(tmp_path), "Bash", {"command": cmd}, branch_lookup=lambda _: "feature-branch")
    assert match is None, (cmd, match)


@pytest.mark.parametrize("cmd", ["git push --repo=origin main", "git push --repo origin main"])
def test_d4_git_push_repo_flag_triggers_destructive_command(tmp_path, cmd):
    """D4: git push with --repo=origin or --repo origin still detects protected target branch main."""
    match = _evaluate(*_make_worktrees(tmp_path), "Bash", {"command": cmd}, branch_lookup=lambda _: "feat")
    assert match is not None, cmd
    assert match.rule == "destructive_command"


# ---- D5: guardrail_check serve socket op, off fast-path, and fail-open behavior


def _guardrail_alerts(ctl):
    """Return all guardrail alerts, including resolved ones."""
    return [e for e in events_of(ctl, "user_alert") if e.get("kind") == "guardrail"]


@needs_screen
def test_d5_guardrail_check_socket_off_observe_ask_add_dirs_and_malformed(sdk, tmp_path):
    """D5: state/flotilla.sock guardrail_check handles off, observe, ask, add_dirs, and malformed inputs."""
    alpha, beta = _make_worktrees(tmp_path)
    c_name = sdk.name()
    c_sid = str(uuid.uuid4())
    c_fid = f"id-{c_name}"
    proj_dir = sdk.claude_home / "projects" / "x"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / f"{c_sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": T0,
                "sessionId": c_sid,
                "uuid": "u-c-1",
                "message": {"role": "user", "content": "hi"},
            }
        )
        + "\n"
    )
    seed_events(
        sdk,
        [
            {
                "ts": T0,
                "type": "session_new",
                "name": c_name,
                "id": c_fid,
                "kind": "sdk",
                "driver": "claude",
                "agent": "claude",
                "dir": str(alpha),
                "session_id": c_sid,
                "role": "worker",
                "repo": None,
                "branch": None,
            },
            {
                "ts": at(T0, 1),
                "type": "session_state",
                "name": c_name,
                "running": False,
                "at_shell": False,
                "attached": False,
                "status": "unknown",
                "session_id": c_sid,
                "cwd": str(alpha),
            },
            {
                "ts": at(T0, 2),
                "type": "session_hibernated",
                "session": c_fid,
                "hibernated": True,
                "reason": "idle",
                "add_dirs": [str(beta)],
            },
        ],
    )
    start(sdk)

    a_name, _a_sid = sdk_new(sdk, "--dir", str(alpha))
    b_name, _b_sid = sdk_new(sdk, "--dir", str(beta))
    board = sdk.board()
    a_id = board["sessions"][a_name]["id"]

    base = dict(op="guardrail_check", id=a_id, tool="Edit", cwd=str(alpha))
    req = dict(base, input={"file_path": str(beta / "x.py")})

    def check(request):
        """Read a successful guardrail socket reply."""
        reply = ask_serve_sock(sdk, json.dumps(request).encode())
        assert reply["code"] == 0, (request, reply)
        return json.loads(reply["message"])

    def check_mode(mode):
        """Switch modes and check the same sibling write."""
        assert post(sdk, "/api/settings", {"guardrails": mode})[0] == 200
        body = check(req)
        assert body["action"] == mode
        assert body["rule"] == "cross_worktree_write"
        assert body["reason"]
        assert body["detail"]["target_session"] == b_name

    assert check(req) == {"action": "allow"}
    assert _guardrail_alerts(sdk) == []
    check_mode("observe")
    alerts_obs = _guardrail_alerts(sdk)
    assert len(alerts_obs) == 1, alerts_obs
    ua = alerts_obs[0]
    assert ua["session"] == a_id
    assert ua["text"].startswith("[observe] ")
    assert ua["data"]["mode"] == "observe"
    assert ua["data"]["rule"] == "cross_worktree_write"
    assert ua["data"]["tool"] == "Edit"
    assert ua["data"]["target_session"] == b_name

    check_mode("ask")
    assert len(_guardrail_alerts(sdk)) == 1
    for bad_req in (dict(req, id="unknown-id"), base, dict(base, input="not-a-dict"), dict(base, input=[1, 2])):
        assert check(bad_req) == {"action": "allow"}, bad_req

    # 5. add_dirs exclusion via a resumed session with --add-dir
    r_res = cli(sdk, "resume", c_name, timeout=90)
    assert r_res.returncode == 0, (r_res.stdout, r_res.stderr)
    c_sess = sdk.wait_session(c_name, {"running": True, "status": "idle"}, timeout=15)
    assert check(dict(req, id=c_sess["id"])) == {"action": "allow"}


def test_d5_handle_check_argv_add_dirs_fallback(tmp_path, monkeypatch):
    """D5: handle_check falls back to argv_add_dirs(server.argvs.get(name, [])) when RunnerLink has no add_dirs."""
    gr = _gr()
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    alpha, beta = _make_worktrees(tmp_path)
    bid_a, _ = add_session(server, tmp_path, "alpha", running=True)
    add_session(server, tmp_path, "beta", running=True)
    server.log.board["sessions"]["alpha"]["cwd"] = str(alpha)
    server.log.board["sessions"]["alpha"]["dir"] = str(alpha)
    server.log.board["sessions"]["beta"]["cwd"] = str(beta)
    server.log.board["sessions"]["beta"]["dir"] = str(beta)
    server.log.append({"type": "setting", "key": "guardrails", "value": "ask", "ts": T0})
    server.argvs["alpha"] = ["claude", "--add-dir", str(beta)]

    code, msg = asyncio.run(
        gr.handle_check(
            server,
            {
                "op": "guardrail_check",
                "id": bid_a,
                "tool": "Edit",
                "input": {"file_path": str(beta / "x.py")},
                "cwd": str(alpha),
            },
        )
    )
    assert code == 0 and json.loads(msg) == {"action": "allow"}


def test_d5_request_guardrail_check_fails_open(tmp_path):
    """D5: request_guardrail_check fails open to {'action': 'allow'} when serve_socket is unreachable or times out."""
    gr = _gr()
    missing = tmp_path / "missing.sock"
    res_missing = asyncio.run(
        gr.request_guardrail_check(missing, "s1", "Bash", {"command": "git push --force"}, str(tmp_path), timeout=0.2)
    )
    assert res_missing == {"action": "allow"}

    # Hanging socket server that accepts and never replies
    hang_sock = tmp_path / "hang.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(hang_sock))
    srv.listen(4)
    stop_ev = threading.Event()
    conns: list[socket.socket] = []

    def accept_loop():
        srv.settimeout(0.1)
        while not stop_ev.is_set():
            try:
                c, _ = srv.accept()
                conns.append(c)
            except TimeoutError:
                continue
            except OSError:
                return

    t = threading.Thread(target=accept_loop, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        res_timeout = asyncio.run(
            gr.request_guardrail_check(
                hang_sock, "s1", "Bash", {"command": "git push --force"}, str(tmp_path), timeout=0.15
            )
        )
        elapsed = time.monotonic() - t0
        assert res_timeout == {"action": "allow"}
        assert elapsed < 2.0, elapsed
    finally:
        stop_ev.set()
        for c in conns:
            c.close()
        srv.close()
        t.join(timeout=2)


# ---- D6: Mode push from serve to runners (subscribe + live updates, zero CLI flags)


@needs_screen
def test_d6_subscribe_initial_mode_live_push_and_zero_cli_flags(sdk, tmp_path):
    """D6: Subscribe pushes initial guardrail mode with zero CLI flags, and global/per-session changes push live."""
    start(sdk)
    # Set global guardrails to observe BEFORE creating alpha
    assert post(sdk, "/api/settings", {"guardrails": "observe"})[0] == 200
    a_name, a_sid = sdk_new(sdk)
    b_name, b_sid = sdk_new(sdk)

    # Zero guardrail CLI flags passed to subprocess
    argv_a = fake_argv(sdk, a_sid)
    assert not any(
        "guardrail" in arg.lower()
        for i, arg in enumerate(argv_a)
        if i == 0 or argv_a[i - 1] != "--append-system-prompt"
    ), argv_a

    # Alpha immediately enforces observe on its first PreToolUse without reload
    out_obs = run_hook(sdk, a_sid, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git push --force"}})
    assert out_obs["outputs"] == [{}], out_obs
    assert wait_for(
        lambda: any(e.get("kind") == "guardrail" for e in events_of(sdk, "user_alert")),
        5,
        0.05,
    )

    # Override beta to off, then switch global to ask -> alpha gets ask, beta stays off
    assert post(sdk, f"/api/sessions/{b_name}/guardrail-settings", {"guardrails": "off"})[0] == 200
    assert post(sdk, "/api/settings", {"guardrails": "ask"})[0] == 200

    # Wait briefly for live push, then verify beta stays off (returns {} immediately, no question)
    quiet(4)
    out_b = run_hook(sdk, b_sid, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git push --force"}})
    assert out_b["outputs"] == [{}], out_b

    # Verify alpha now asks on PreToolUse
    fake_op(
        sdk,
        a_sid,
        {
            "op": "hook",
            "event": "PreToolUse",
            "input": {"tool_name": "Bash", "tool_input": {"command": "git push --force"}},
        },
        wait=False,
    )
    q_alert = wait_for(
        lambda: next(
            (
                e
                for e in events_of(sdk, "user_alert")
                if e.get("kind") == "question" and (e.get("data") or {}).get("kind") == "permission"
            ),
            None,
        ),
        10,
        0.05,
    )
    assert q_alert is not None
    qid = q_alert["data"]["driver_question_id"]
    qtext = q_alert["data"]["questions"][0]["question"]
    assert post(sdk, f"/api/sessions/{a_name}/questions/{qid}/answer", {"answers": {qtext: "Deny"}})[0] == 200


@needs_screen
def test_d6_set_guardrails_handled_before_runner_ready(ctl, monkeypatch):
    """D6: Runner.answer handles op=='set_guardrails' before ready.wait() and outside runner.lock."""
    install_codex_fake(ctl)
    monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    hold = ctl.out / "codex" / "hold-mcp"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.touch()
    name = ctl.name()
    r = cli(ctl, "new", name, "--driver", "codex")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert wait_for(lambda: codex_requests(ctl, "thread/start"), 10, 0.05)
    session = ctl.wait_session(name, {"driver": "codex"}, timeout=10)
    sid = session["session_id"]
    assert wait_for(lambda: runner_sock(ctl, sid).exists(), 10, 0.05)

    conn = RunnerConn(runner_sock(ctl, sid))
    try:
        # While ready is NOT set (hold-mcp), set_guardrails still replies ok immediately!
        reply = conn.request({"op": "set_guardrails", "mode": "ask"}, timeout=3.0)
        assert reply == {"type": "reply", "op": "set_guardrails", "ok": True}, reply
    finally:
        hold.unlink(missing_ok=True)
        conn.close()


def test_d6_off_mode_zero_socket_overhead_claude_and_agy(tmp_path, monkeypatch):
    """D6: When effective mode is off, Claude and Antigravity hooks return allow without opening serve_socket."""
    env = DriverEnv(tmp_path / "agy", monkeypatch)
    cfg = env.config()
    cfg.flotilla_id = "s1"
    sock_path = cfg.serve_socket
    fake_serve = FakeServe(sock_path)
    try:
        # Claude driver direct hook call in off mode
        c_drv = ClaudeDriver(lambda _: None)
        c_drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=sock_path, flotilla_id="s1")
        c_drv.client = object()
        assert c_drv.guardrails_mode == "off"
        out_c = asyncio.run(
            c_drv.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "git push --force"}}, "tu1", {})
        )
        assert out_c == {}
        assert fake_serve.requests == []

        # Antigravity driver hook in off mode
        async def run_agy():
            drv = AntigravityDriver(lambda _: None)
            await drv.start(cfg)
            try:
                acp_sid = acp_sid_of(env, cfg.session_id)
                res = await asyncio.to_thread(
                    acp_op,
                    env,
                    acp_sid,
                    {
                        "op": "pre_tool_use",
                        "tool_name": "run_command",
                        "args": {"CommandLine": "git push --force"},
                        "tool_call_id": "tc-off",
                    },
                )
                assert res["calls"] and res["calls"][-1]["parsed"] == {"decision": "allow"}, res
            finally:
                await drv.stop()

        asyncio.run(run_agy())
        assert fake_serve.requests == []
    finally:
        fake_serve.close()


# ---- D7: Claude driver (PreToolUse hook in off, observe, and ask modes)


def test_d7_claude_options_registers_pre_tool_use_except_handoff(tmp_path, monkeypatch):
    """D7: ClaudeDriver.options() registers PreToolUse matcher/hook/timeout=86400 and omits it when handoff=True."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude_bin = bin_dir / "claude"
    claude_bin.write_text("#!/bin/sh\n")
    claude_bin.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    drv = ClaudeDriver(lambda _: None)
    drv.config = SessionConfig(session_id="sid-1", cwd=str(tmp_path), serve_socket=tmp_path / "s.sock", handoff=False)
    opts = drv.options()
    pre = (opts.hooks or {}).get("PreToolUse") or []
    assert len(pre) == 1, pre
    matcher = pre[0]
    for tool in ("Bash", "Edit", "MultiEdit", "Write", "NotebookEdit", "Agent", "Task"):
        assert re.fullmatch(matcher.matcher, tool)
    for tool in ("Read", "TaskOutput", "TaskStop", "TaskCreate", "mcp__tools__Agent"):
        assert not re.fullmatch(matcher.matcher, tool)
    assert matcher.hooks == [drv.pre_tool_use]
    assert matcher.timeout == 86400

    # Omitted when handoff=True
    drv.config = SessionConfig(session_id="sid-1", cwd=str(tmp_path), serve_socket=tmp_path / "s.sock", handoff=True)
    opts_handoff = drv.options()
    assert not ((opts_handoff.hooks or {}).get("PreToolUse")), opts_handoff.hooks


def _force_push_reply(req):
    """Ask the driver to confirm a force push."""
    body = {}
    if req.get("op") == "guardrail_check":
        body = dict(
            action="ask",
            rule="destructive_command",
            reason="force push blocked by guardrail",
            detail={"command": "git push --force"},
        )
    return {"code": 0, "message": json.dumps(body)}


def _push_task(driver, tool_id):
    """Begin a Claude pre-tool-use check without awaiting its result."""
    payload = {"tool_name": "Bash", "tool_input": {"command": "git push --force"}}
    return asyncio.create_task(driver.pre_tool_use(payload, tool_id, {}))


def test_d7_claude_pre_tool_use_ask_allow_deny_errors_and_cancellation(tmp_path):
    """D7: Claude pre_tool_use emits permission question in ask mode, handles Allow/Deny/invalid/unknown, unique qids, and cancels only permission prompts."""
    sock_path = tmp_path / "serve.sock"

    fake_serve = FakeServe(sock_path, reply=_force_push_reply)
    events: list[dict] = []

    async def run():
        drv = ClaudeDriver(events.append)
        drv.config = SessionConfig(session_id="sid-1", cwd=str(tmp_path), serve_socket=sock_path, flotilla_id="s1")
        drv.client = object()
        drv.set_guardrails("ask")

        # 1. Allow via "1" and verify unique qid even when tool_use_id is None
        t1 = _push_task(drv, None)
        q1 = await _wait_async(lambda: drv.open_questions()[0] if drv.open_questions() else None)
        assert q1 is not None
        assert isinstance(q1["id"], str) and q1["id"]
        assert q1["kind"] == "permission"
        assert q1["questions"][0]["allowOther"] is False
        assert [o["label"] for o in q1["questions"][0]["options"]] == ["Allow", "Deny"]
        assert "destructive_command" in q1["questions"][0]["question"]
        assert "force push blocked by guardrail" in q1["questions"][0]["question"]

        # Unknown qid -> NoQuestion; invalid choice -> DriverError and prompt stays open
        with pytest.raises(NoQuestion):
            await drv.answer("unknown-qid", {"q": "Allow"})
        with pytest.raises(DriverError) as exc_info:
            await drv.answer(q1["id"], {q1["questions"][0]["question"]: "maybe"})
        assert not isinstance(exc_info.value, NoQuestion)
        assert len(drv.open_questions()) == 1

        await drv.answer(q1["id"], {q1["questions"][0]["question"]: "1"})
        res1 = await t1
        assert res1 == {}
        assert drv.open_questions() == []
        assert events[-1] == {"type": "question_closed", "id": q1["id"], "reason": "answered", "answer": "Allow"}

        # 2. Deny via "deny" (case-insensitive) with tool_use_id present
        t2 = _push_task(drv, "tu-dup")
        q2 = await _wait_async(lambda: drv.open_questions()[0] if drv.open_questions() else None)
        assert q2 is not None and q2.get("tool_use_id") == "tu-dup"

        # Second concurrent call with SAME tool_use_id allocates a distinct qid
        t3 = _push_task(drv, "tu-dup")
        assert await _wait_async(lambda: len(drv.open_questions()) == 2)
        q3 = next(q for q in drv.open_questions() if q["id"] != q2["id"])
        assert q3["id"] != q2["id"]

        await drv.answer(q2["id"], {q2["questions"][0]["question"]: "deny"})
        res2 = await t2
        hook_out = res2.get("hookSpecificOutput") or {}
        assert hook_out.get("hookEventName") == "PreToolUse"
        assert hook_out.get("permissionDecision") == "deny"
        assert hook_out.get("permissionDecisionReason")
        assert any(
            e == {"type": "question_closed", "id": q2["id"], "reason": "answered", "answer": "Deny"} for e in events
        )

        # 3. CancelledError inside pre_tool_use cancels q3 and emits question_closed(cancelled)
        t3.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t3
        assert drv.open_questions() == []
        assert any(e == {"type": "question_closed", "id": q3["id"], "reason": "cancelled"} for e in events)

        # 4. interrupt() cancels permission prompt BEFORE client.interrupt() while leaving AskUserQuestion untouched
        order: list[str] = []

        class StubClient:
            async def interrupt(self):
                order.append("client.interrupt")

        drv.client = StubClient()
        # Open an AskUserQuestion alongside a permission prompt
        ask_task = asyncio.create_task(
            drv.can_use_tool(
                "AskUserQuestion",
                {
                    "questions": [
                        {"question": "Which DB?", "header": "DB", "multiSelect": False, "options": [{"label": "PG"}]}
                    ]
                },
                SimpleNamespace(tool_use_id="ask-1", signal=None, suggestions=[]),
            )
        )
        await _wait_async(lambda: any(q["id"] == "ask-1" for q in drv.open_questions()))

        perm_task = _push_task(drv, "tu-int")
        await _wait_async(lambda: len(drv.open_questions()) == 2)
        perm_q = next(q for q in drv.open_questions() if q.get("kind") == "permission")

        orig_emit = drv.emit

        def tracking_emit(ev):
            if ev.get("type") == "question_closed" and ev.get("id") == perm_q["id"]:
                order.append("perm.cancelled")
            orig_emit(ev)

        drv.emit = tracking_emit
        await drv.interrupt()

        res_perm = await perm_task
        assert (res_perm.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"
        assert order == ["perm.cancelled", "client.interrupt"], order
        # AskUserQuestion is STILL open and answerable!
        assert [q["id"] for q in drv.open_questions()] == ["ask-1"]
        await drv.answer("ask-1", {"Which DB?": "PG"})
        ask_res = await ask_task
        assert getattr(ask_res, "behavior", None) == "allow"

    try:
        asyncio.run(run())
    finally:
        fake_serve.close()


def test_d7_claude_pre_tool_use_disconnect_or_client_replace_mid_check(tmp_path):
    """D7: If disconnect() or client replacement occurs while request_guardrail_check is in flight, pre_tool_use returns {} with no orphan prompt."""
    sock_path = tmp_path / "serve.sock"
    in_flight = threading.Event()
    release = threading.Event()

    def reply(req):
        if req.get("op") == "guardrail_check":
            in_flight.set()
            release.wait(timeout=5.0)
        return _force_push_reply(req)

    fake_serve = FakeServe(sock_path, reply=reply)
    events: list[dict] = []

    class StubClient:
        async def disconnect(self):
            return None

    async def run():
        drv = ClaudeDriver(events.append)
        drv.config = SessionConfig(session_id="sid-1", cwd=str(tmp_path), serve_socket=sock_path, flotilla_id="s1")
        drv.set_guardrails("ask")

        for tool_id in ("tu-disc", "tu-repl"):
            if tool_id == "tu-repl":
                in_flight.clear()
                release.clear()
                events.clear()
            drv.client = StubClient()
            task = _push_task(drv, tool_id)
            assert await asyncio.to_thread(in_flight.wait, 5.0)
            if tool_id == "tu-disc":
                await drv.disconnect()
            else:
                drv.client = StubClient()
            release.set()
            assert await task == {}
            assert drv.open_questions() == []
            assert not any(e.get("type") == "question" for e in events), events

    try:
        asyncio.run(run())
    finally:
        release.set()
        fake_serve.close()


def _claude_hook(ctl, sid, tool_id, tool, **fields):
    """Send an asynchronous PreToolUse hook to the fake SDK."""
    payload = dict(tool_name=tool, tool_input=fields)
    fake_op(ctl, sid, dict(op="hook", event="PreToolUse", tool_use_id=tool_id, input=payload), wait=False)


def _hook_outputs(ctl, sid, before, timeout=10):
    """Read the first new hook result."""
    files = wait_for(lambda: [p for p in result_files(ctl, sid) if p not in before], timeout, 0.05)
    assert files
    return json.loads(files[0].read_text())["outputs"]


@needs_screen
def test_d7_claude_e2e_hook_observe_and_ask_allow_deny(sdk, tmp_path):
    """D7: Real Claude runner + sdk_fake PreToolUse hook allows in observe, allows on Allow, and denies on Deny."""
    start(sdk)
    alpha, beta = _make_worktrees(tmp_path)
    a_name, a_sid = sdk_new(sdk, "--dir", str(alpha))
    sdk_new(sdk, "--dir", str(beta))

    # Ask mode: Deny
    assert post(sdk, "/api/settings", {"guardrails": "ask"})[0] == 200
    quiet(4)

    for choice, filename in (("Deny", "x.py"), ("Allow", "y.py")):
        before = set(result_files(sdk, a_sid))
        tool_id = f"tu-{choice.lower()}"
        _claude_hook(sdk, a_sid, tool_id, "Edit", file_path=str(beta / filename))
        _answer_on_board(sdk, a_name, _question_for(sdk, tool_id), choice)
        outputs = _hook_outputs(sdk, a_sid, before)
        if choice == "Deny":
            assert outputs[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
        else:
            assert outputs == [{}]


# ---- D8: Antigravity driver (PreToolUse plugin hook + session/request_permission enrichment)


def test_d8_antigravity_plugin_hooks_json_and_unset_env_fast_exit(tmp_path, monkeypatch):
    """D8: hooks.json contains nested PreToolUse matcher entry (timeout 6) and exits 0 with '{}' when sock env unset."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()

    async def run():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        await drv.stop()

    asyncio.run(run())

    hooks_path = _plugin_dir(env.home) / "hooks.json"
    assert hooks_path.exists()
    doc = json.loads(hooks_path.read_text())
    pre_entries = None
    for plugin_cfg in doc.values():
        if isinstance(plugin_cfg, dict) and "PreToolUse" in plugin_cfg:
            pre_entries = plugin_cfg["PreToolUse"]
            break
    assert isinstance(pre_entries, list) and len(pre_entries) == 1, doc
    entry = pre_entries[0]
    assert entry["matcher"] == ".*"
    for tool in (
        "run_command",
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "read_file",
    ):
        assert entry.get("matcher") in (None, "", "*") or re.fullmatch(entry["matcher"], tool)
    assert isinstance(entry.get("hooks"), list) and len(entry["hooks"]) == 1, entry
    hook_cmd = entry["hooks"][0]
    assert hook_cmd["type"] == "command"
    assert hook_cmd["timeout"] == 6
    assert "--pre-tool-use" in hook_cmd["command"]

    # Running command with FLOTILLA_AGY_MIDTURN_SOCK unset prints {} and exits 0
    clean_env = {k: v for k, v in os.environ.items() if k != "FLOTILLA_AGY_MIDTURN_SOCK"}
    proc = subprocess.run(
        ["/bin/sh", "-c", hook_cmd["command"]],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force"}}}),
        text=True,
        capture_output=True,
        cwd=str(hooks_path.parent),
        env=clean_env,
        timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == {}


def test_d8_antigravity_delegate_pre_tool_use_always_allows(tmp_path, monkeypatch):
    """D8: Base _AcpTransport used by AcpDelegateClient always returns {'decision': 'allow'} for PreToolUse."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_sids: list[str] = []
    client, _, _ = _make_delegate_client(env, acp_sid_out=acp_sids)

    async def run():
        del_task = asyncio.create_task(client.run_turn("delegate [tool_hold]", 20.0))
        try:
            assert await asyncio.to_thread(wait_for, lambda: len(acp_sids) == 1, 10, 0.05)
            del_acp = acp_sids[0]
            assert await asyncio.to_thread(
                wait_for, lambda: len(acp_requests(env, del_acp, "session/prompt")) == 1, 10, 0.05
            )
            res = await asyncio.to_thread(
                acp_op,
                env,
                del_acp,
                {
                    "op": "pre_tool_use",
                    "tool_name": "run_command",
                    "args": {"CommandLine": "git push --force"},
                    "tool_call_id": "tc-del",
                },
            )
            assert res["calls"] and res["calls"][-1]["parsed"] == {"decision": "allow"}, res
            await asyncio.to_thread(acp_op, env, del_acp, {"op": "release"})
            del_res = await del_task
            assert del_res["status"] == "done", del_res
        finally:
            if not del_task.done():
                del_task.cancel()
                with pytest.raises((asyncio.CancelledError, Exception)):
                    await del_task

    asyncio.run(run())


def test_d8_antigravity_pre_tool_use_observe_ask_enrichment_fifo_and_stash_clear(tmp_path, monkeypatch):
    """D8: Antigravity observe allows after check, ask returns force_ask and enriches session/request_permission (with toolCallId and FIFO fallback), respects Cwd, and clears stash on interrupt."""
    mode_box = {"mode": "observe"}
    seen_checks: list[dict] = []

    def reply(req):
        if req.get("op") == "guardrail_check":
            seen_checks.append(req)
            body = dict(
                action=mode_box["mode"],
                rule="cross_worktree_write",
                reason="writing into beta",
                detail={"target_session": "beta"},
            )
            return {"code": 0, "message": json.dumps(body)}
        return {"code": 0, "message": "{}"}

    env = DriverEnv(tmp_path / "agy", monkeypatch)
    cfg = env.config()
    cfg.flotilla_id = "s1"
    fake_serve = FakeServe(cfg.serve_socket, reply=reply)
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            async def pre(tool_id, name, args):
                """Invoke the installed ACP hook and read its response."""
                op = dict(op="pre_tool_use", tool_name=name, args=args, tool_call_id=tool_id)
                return await asyncio.to_thread(acp_op, env, acp_sid, op)

            async def permission(req_id, tool_id, name, title, args, before, choice, *, enriched, **kwargs):
                """Check the prompt prefix, answer it and consume the wire reply."""
                params = _spec_permission_params(
                    acp_sid, tool_call_id=tool_id, name=name, title=title, raw_input=args, **kwargs
                )
                op = dict(op="server_request", id=req_id, method="session/request_permission", params=params)
                request = acp_op_async(env, acp_sid, op)
                question = await _wait_async(
                    lambda: next((e for e in events[before:] if e.get("type") == "question"), None)
                )
                assert question is not None
                text = question["questions"][0]["question"]
                if enriched:
                    assert text.startswith("Guardrail (cross_worktree_write): writing into beta\n"), text
                else:
                    assert not text.startswith("Guardrail ("), text
                await drv.answer(question["id"], {text: choice})
                reply = await asyncio.to_thread(_read_reply, request)
                if enriched:
                    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": choice.lower()}

            drv.set_guardrails("observe")
            observed = await pre("tc-obs", "run_command", {"CommandLine": "rm x", "Cwd": "/tmp/wt/beta"})
            assert observed["calls"][-1]["parsed"] == {"decision": "allow"}
            assert seen_checks[-1]["cwd"] == "/tmp/wt/beta"
            assert seen_checks[-1]["tool"] == "run_command"

            mode_box["mode"] = "ask"
            drv.set_guardrails("ask")
            path = "/tmp/wt/beta/app.py"
            asked = await pre("tc-ask-1", "write_file", {"Path": path})
            assert asked["calls"][-1]["parsed"] == {"decision": "force_ask", "reason": "writing into beta"}
            await permission(
                "p1", "tc-ask-1", "write_file", path, {"Path": path}, 0, "Deny", enriched=True, kind="edit"
            )

            before = len(events)
            cmd = "rm ../beta/x"
            fifo = await pre(None, "run_command", {"CommandLine": cmd})
            assert fifo["calls"][-1]["parsed"]["decision"] == "force_ask"
            await permission("p2", None, "run_command", cmd, {"CommandLine": cmd}, before, "Allow", enriched=True)

            path = "/tmp/wt/beta/stale.py"
            await pre("tc-stale", "write_file", {"Path": path})
            await drv.interrupt()
            await permission("p3", "tc-stale", "write_file", path, {"Path": path}, len(events), "Allow", enriched=False)

            real_monotonic = time.monotonic
            offset = 0.0
            monkeypatch.setattr("flotilla.drivers.antigravity.time.monotonic", lambda: real_monotonic() + offset)
            path = "/tmp/wt/beta/ttl.py"
            await pre("tc-ttl", "write_file", {"Path": path})
            offset = 35.0
            await permission("p4", "tc-ttl", "write_file", path, {"Path": path}, len(events), "Allow", enriched=False)

            # Verify pre_tool_calls.jsonl recorded all invocations
            assert len(acp_pre_tool_calls(env, acp_sid)) >= 5
        finally:
            await drv.stop()

    try:
        asyncio.run(run())
    finally:
        fake_serve.close()


# ---- D9: Codex driver (turn/start approvalPolicy switching, approvals, CAPABILITIES["questions"])


def test_d9_codex_capabilities_and_mock():
    """D9: CodexDriver declares questions=True and frontend/dev/mock.ts sets codex.questions: true."""
    assert CodexDriver.CAPABILITIES["questions"] is True
    assert CodexDriver.capabilities()["questions"] is True
    mock_src = (FRONTEND / "dev" / "mock.ts").read_text(encoding="utf-8")
    assert re.search(r"\bcodex\s*:\s*\{[^}]*\bquestions\s*:\s*true\b", mock_src, re.S), (
        "frontend/dev/mock.ts must set codex.questions: true"
    )


def _start_codex(ctl, monkeypatch):
    """Start an isolated Codex board with the fake installed."""
    install_codex_fake(ctl)
    monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)


def _codex_pair(ctl, monkeypatch, tmp_path):
    """Start Codex sessions in neighboring worktrees."""
    _start_codex(ctl, monkeypatch)
    alpha, beta = _make_worktrees(tmp_path)
    name, sid = sdk_new(ctl, "--driver", "codex", "--dir", str(alpha))
    sibling, _ = sdk_new(ctl, "--driver", "codex", "--dir", str(beta))
    return alpha, beta, name, sibling, codex_id(ctl, sid)


def _hold_turn(ctl, name, tid, text):
    """Wait for the first held turn."""
    assert post(ctl, f"/api/sessions/{name}/send", {"text": f"{text} [hold]"})[0] == 200
    assert wait_for(lambda: len(codex_requests(ctl, "turn/start", tid)) == 1, 10, 0.05)


def _request_approval(ctl, tid, req_id, item_id, kind="commandExecution", **fields):
    """Request approval for an item on the active thread and turn."""
    params = dict(threadId="__SELF__", turnId="__TURN__", itemId=item_id, **fields)
    method = f"item/{kind}/requestApproval"
    codex_op(ctl, tid, dict(op="server_request", id=req_id, method=method, params=params))


def _assert_decision(ctl, req_id, expected, timeout=5):
    """Check the last wire reply to a particular approval request."""
    replies = wait_for(lambda: codex_client_replies(ctl, req_id=req_id), timeout, 0.05)
    assert replies and replies[-1]["result"] == {"decision": expected}, replies


def _question_for(ctl, item_id, timeout=10):
    """Wait for the question associated with the given tool use."""

    def find():
        return next(
            (
                e
                for e in events_of(ctl, "user_alert")
                if e.get("kind") == "question" and (e.get("data") or {}).get("tool_use_id") == item_id
            ),
            None,
        )

    question = wait_for(find, timeout, 0.05)
    assert question is not None
    return question


def _answer_on_board(ctl, name, question, choice):
    """Answer the first question using the driver-generated question id."""
    data = question["data"]
    path = f"/api/sessions/{name}/questions/{data['driver_question_id']}/answer"
    assert post(ctl, path, {"answers": {data["questions"][0]["question"]: choice}})[0] == 200


def _file_change(ctl, tid, item_id, path, diff, *, completed=False):
    """Notify the board that a file change started or completed."""
    changes = [dict(path=str(path), kind={"type": "update"}, diff=diff)]
    item = dict(type="fileChange", id=item_id, status="completed" if completed else "inProgress", changes=changes)
    method = "item/completed" if completed else "item/started"
    params = dict(threadId="__SELF__", turnId="__TURN__", item=item)
    codex_op(ctl, tid, dict(op="notify", method=method, params=params))


@needs_screen
def test_d9_codex_turn_start_approval_policy_switching_and_take_over(ctl, monkeypatch):
    """D9: thread/start is unchanged; turn/start switches approvalPolicy live without reload and restores on off; taken-over CLI keeps native policy in off."""
    _start_codex(ctl, monkeypatch)

    name, sid = sdk_new(ctl, "--driver", "codex")
    tid = codex_id(ctl, sid)

    [start_req] = codex_requests(ctl, "thread/start")
    assert start_req["params"].get("approvalPolicy") == "never"

    for index, (text, mode, policy) in enumerate(
        (
            ("turn 1 off", None, None),
            ("turn 2 ask", "ask", "untrusted"),
            ("turn 3 restore", "off", "never"),
            ("turn 4 plain off", None, None),
        ),
        start=1,
    ):
        if mode:
            assert post(ctl, f"/api/sessions/{name}/guardrail-settings", {"guardrails": mode})[0] == 200
            quiet(4)
        assert post(ctl, f"/api/sessions/{name}/send", {"text": text})[0] == 200
        assert wait_for(lambda: len(codex_requests(ctl, "turn/start", tid)) == index, 10, 0.05)
        params = codex_requests(ctl, "turn/start", tid)[index - 1]["params"]
        if policy is None:
            assert "approvalPolicy" not in params, params
        else:
            assert params.get("approvalPolicy") == policy, params


@needs_screen
def test_d9_codex_approvals_safe_observe_ask_file_change_cancel_and_unknown(ctl, monkeypatch, tmp_path):
    """D9: Codex approvals auto-accept safe commands, observe+accept in observe, prompt Allow/Deny in ask, handle fileChange changes & grantRoot, cancel on serverRequest/resolved & interrupt, and reply -32601 to unknown RPCs."""
    alpha, beta, a_name, _, tid = _codex_pair(ctl, monkeypatch, tmp_path)

    # 1. Unknown server requests reply -32601
    for req_id, method in (("unk-1", "item/tool/requestUserInput"), ("unk-2", "mcpServer/elicitation/request")):
        codex_op(ctl, tid, {"op": "server_request", "id": req_id, "method": method, "params": {"threadId": "__SELF__"}})
        reps = wait_for(lambda rid=req_id: codex_client_replies(ctl, req_id=rid), 5, 0.05)
        assert reps and reps[-1].get("error", {}).get("code") == -32601, reps

    # 2. Ask mode: start a held guardrail-managed turn
    assert post(ctl, "/api/settings", {"guardrails": "ask"})[0] == 200
    quiet(4)
    _hold_turn(ctl, a_name, tid, "work")
    _request_approval(ctl, tid, "req-safe", "cmd-safe", command="echo hi", cwd=str(alpha))
    _assert_decision(ctl, "req-safe", "accept")
    _request_approval(ctl, tid, "req-null", "cmd-null", command=None, cwd=None)
    _assert_decision(ctl, "req-null", "accept")

    _request_approval(ctl, tid, "req-deny", "cmd-deny", command="git push --force", cwd=str(alpha))
    question = _question_for(ctl, "cmd-deny")
    assert question["data"]["driver_question_id"] != "cmd-deny"
    _answer_on_board(ctl, a_name, question, "Deny")
    _assert_decision(ctl, "req-deny", "decline")

    _file_change(ctl, tid, "fc-beta", beta / "app.py", "+x")
    _request_approval(ctl, tid, "req-fc", "fc-beta", "fileChange")
    _answer_on_board(ctl, a_name, _question_for(ctl, "fc-beta"), "Allow")
    _assert_decision(ctl, "req-fc", "accept")

    _request_approval(ctl, tid, "req-grant", "fc-grant", "fileChange", grantRoot=str(beta))
    q_grant = _question_for(ctl, "fc-grant")
    codex_op(
        ctl,
        tid,
        {
            "op": "notify",
            "method": "serverRequest/resolved",
            "params": {"threadId": "__SELF__", "requestId": "req-grant"},
        },
    )
    assert wait_for(
        lambda: any(
            e.get("type") == "user_alert_resolved"
            and e.get("id") == q_grant["id"]
            and (e.get("resolution") or {}).get("reason") == "cancelled"
            for e in ctl.events()
        ),
        10,
        0.05,
    )

    codex_release(ctl, tid)
    assert wait_for(lambda: ctl.board()["sessions"][a_name]["status"] == "idle", 10, 0.05)


@needs_screen
def test_d9_codex_observe_mode_and_file_change_fallback_no_duplicate(ctl, monkeypatch, tmp_path):
    """D9: Codex observe logs alert + auto-accepts; item/completed(fileChange) fallback logs once when no approval arrived and does not duplicate when approval did arrive."""
    _, beta, a_name, b_name, tid = _codex_pair(ctl, monkeypatch, tmp_path)
    assert post(ctl, "/api/settings", {"guardrails": "observe"})[0] == 200
    quiet(4)
    _hold_turn(ctl, a_name, tid, "obs")
    _file_change(ctl, tid, "fc-auto-1", beta / "auto.py", "+1")
    _file_change(ctl, tid, "fc-auto-1", beta / "auto.py", "+1", completed=True)
    assert wait_for(lambda: len(_guardrail_alerts(ctl)) == 1, 10, 0.05)
    g1 = _guardrail_alerts(ctl)[0]
    assert g1["data"]["rule"] == "cross_worktree_write"
    assert g1["data"]["target_session"] == b_name

    _file_change(ctl, tid, "fc-req-2", beta / "req.py", "+2")
    _request_approval(ctl, tid, "req-fc-obs", "fc-req-2", "fileChange")
    _assert_decision(ctl, "req-fc-obs", "accept")
    _file_change(ctl, tid, "fc-req-2", beta / "req.py", "+2", completed=True)
    assert wait_for(lambda: len(_guardrail_alerts(ctl)) == 2, 10, 0.05)
    quiet(4)
    assert len(_guardrail_alerts(ctl)) == 2

    codex_release(ctl, tid)


@needs_screen
def test_d9_codex_list_form_command_approval(ctl, monkeypatch, tmp_path):
    """D9: Codex item/commandExecution/requestApproval with list-form command preserves quoting via shlex.join and triggers cross_worktree_write / destructive_command."""
    alpha, _, a_name, _, tid = _codex_pair(ctl, monkeypatch, tmp_path)
    assert post(ctl, "/api/settings", {"guardrails": "ask"})[0] == 200
    quiet(4)
    _hold_turn(ctl, a_name, tid, "list-cmd")

    for suffix, command, rule in (
        ("xwt", "rm ../beta/x", "cross_worktree_write"),
        ("dest", "git reset --hard", "destructive_command"),
    ):
        req_id, item_id = f"req-list-{suffix}", f"cmd-list-{suffix}"
        _request_approval(ctl, tid, req_id, item_id, command=["bash", "-lc", command], cwd=str(alpha))
        question = _question_for(ctl, item_id)
        text = question["data"]["questions"][0]["question"]
        assert rule in text, text
        _answer_on_board(ctl, a_name, question, "Deny")
        _assert_decision(ctl, req_id, "decline")

    cmd = ["bash", "-lc", "echo 'git reset --hard'"]
    _request_approval(ctl, tid, "req-list-safe", "cmd-list-safe", command=cmd, cwd=str(alpha))
    _assert_decision(ctl, "req-list-safe", "accept")
    codex_release(ctl, tid)
    assert wait_for(lambda: ctl.board()["sessions"][a_name]["status"] == "idle", 10, 0.05)


# ---- D10: End-to-end ask integration (board API, waiting_input, auto-reload deferral, Telegram)


@needs_screen
@pytest.mark.parametrize("drv_name", ["claude", "antigravity", "codex"])
def test_d10_e2e_ask_board_waiting_input_and_answer_all_drivers(ctl, monkeypatch, tmp_path, drv_name):
    """D10: Open guardrail ask prompt on Claude, Antigravity, and Codex creates question alert, sets waiting_input + waiting attention, and resolves via board answer."""
    _install_all_driver_fakes(ctl, monkeypatch)
    start(ctl)
    alpha, beta = _make_worktrees(tmp_path)
    assert post(ctl, "/api/settings", {"guardrails": "ask"})[0] == 200

    name, sid = sdk_new(ctl, "--driver", drv_name, "--dir", str(alpha))
    sdk_new(ctl, "--driver", "claude", "--dir", str(beta))

    if drv_name == "claude":
        _claude_hook(ctl, sid, "tu-d10", "Bash", command="git push --force")
    elif drv_name == "antigravity":
        acp_sid = acp_sid_of(ctl, sid)
        res_pre = acp_op(
            ctl,
            acp_sid,
            {
                "op": "pre_tool_use",
                "tool_name": "run_command",
                "args": {"CommandLine": "git push --force"},
                "tool_call_id": "tu-d10",
            },
        )
        assert res_pre["calls"][-1]["parsed"]["decision"] == "force_ask"
        acp_op_async(
            ctl,
            acp_sid,
            {
                "op": "server_request",
                "id": "p-d10",
                "method": "session/request_permission",
                "params": _spec_permission_params(
                    acp_sid,
                    tool_call_id="tu-d10",
                    name="run_command",
                    title="git push --force",
                    raw_input={"CommandLine": "git push --force"},
                ),
            },
        )
    else:
        tid = codex_id(ctl, sid)
        _hold_turn(ctl, name, tid, "d10")
        _request_approval(ctl, tid, "p-d10", "tu-d10", command="git push --force", cwd=str(alpha))

    # 1. Open user_alert with kind=="question", source=="driver", kind=="permission"
    q_alert = wait_for(
        lambda: next(
            (
                e
                for e in events_of(ctl, "user_alert")
                if e.get("kind") == "question"
                and (e.get("data") or {}).get("source") == "driver"
                and (e.get("data") or {}).get("kind") == "permission"
            ),
            None,
        ),
        10,
        0.05,
    )
    assert q_alert is not None
    qid = q_alert["data"]["driver_question_id"]
    qtext = q_alert["data"]["questions"][0]["question"]

    # 2. Board shows waiting_input activity and "waiting" attention
    sess_wait = ctl.wait_board(
        lambda b: (
            (b["sessions"][name].get("activity") or {}).get("phase") == "waiting_input"
            and "waiting" in (b["sessions"][name].get("attention") or [])
        ),
        timeout=10,
    )["sessions"][name]
    assert sess_wait["activity"]["phase"] == "waiting_input"
    assert "waiting" in sess_wait["attention"]

    # 3. Answer via HTTP -> resolves alert and clears waiting_input / waiting
    st, body = post(ctl, f"/api/sessions/{name}/questions/{qid}/answer", {"answers": {qtext: "Allow"}})
    assert (st, body) == (200, {"id": qid, "answered": True}), (st, body)
    assert wait_for(
        lambda: any(e.get("type") == "user_alert_resolved" and e.get("id") == q_alert["id"] for e in ctl.events()),
        10,
        0.05,
    )
    if drv_name == "codex":
        codex_release(ctl, codex_id(ctl, sid))
    sess_after = ctl.wait_board(
        lambda b: (
            "waiting" not in (b["sessions"][name].get("attention") or [])
            and (b["sessions"][name].get("activity") or {}).get("phase") != "waiting_input"
        ),
        timeout=10,
    )["sessions"][name]
    assert "waiting" not in (sess_after.get("attention") or [])


def test_d10_auto_reload_defers_while_guardrail_permission_open(tmp_path, monkeypatch):
    """D10: auto_reload.eligible returns False while a guardrail permission prompt is open and True once cleared."""
    ar_server, ar_home, ar_link, now_mono, now_epoch = _setup_eligible_server(
        tmp_path / "ar", monkeypatch, events=_stale_events(conv_id="conv-ar")
    )
    try:
        sess = ar_server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(ar_server, "w1", sess, now_mono, now_epoch) is True
        ar_link.questions = {
            "guard-1": {
                "type": "question",
                "id": "guard-1",
                "kind": "permission",
                "tool": "Bash",
                "questions": [{"question": "Guardrail (destructive_command): git push --force", "options": []}],
            }
        }
        assert auto_reload.eligible(ar_server, "w1", sess, now_mono, now_epoch) is False
        ar_link.questions = {}
        assert auto_reload.eligible(ar_server, "w1", sess, now_mono, now_epoch) is True
    finally:
        shutil.rmtree(ar_home, ignore_errors=True)


@needs_screen
@pytest.mark.parametrize("drv_name", ["claude", "codex"])
def test_d10_e2e_ask_telegram_inline_buttons_and_cleanup(tg, monkeypatch, tmp_path, drv_name):
    """Supergroup D10. D10: Guardrail ask prompt reaches Telegram with Allow/Deny inline buttons, answers on tap, and cleans up on board answer."""
    _install_all_driver_fakes(tg, monkeypatch)
    start_tg(tg)
    link(tg)
    alpha, _beta = _make_worktrees(tmp_path)
    assert post(tg, "/api/settings", {"guardrails": "ask"})[0] == 200

    name, sid = sdk_new(tg, "--driver", drv_name, "--dir", str(alpha))
    tid = codex_id(tg, sid) if drv_name == "codex" else None
    if drv_name == "codex":
        _hold_turn(tg, name, tid, "tg")

    def trigger(index, command):
        """Trigger the same approval via the selected driver."""
        tool_id = f"tu-tg-{index}"
        if drv_name == "claude":
            _claude_hook(tg, sid, tool_id, "Bash", command=command)
        else:
            _request_approval(tg, tid, f"tg-req-{index}", tool_id, command=command, cwd=str(alpha))

    # 1. Tap Deny in Telegram
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    if drv_name == "claude":
        res_before = set(result_files(tg, sid))
    trigger(1, "git push --force")

    [call] = wait_sent(tg.telegram, lambda t: "[permission]" in t and name in t, after=before_s)
    assert call["params"]["message_thread_id"] == 202
    btns = buttons(call)
    assert [lbl for lbl, _ in btns] == ["Allow", "Deny"], btns
    mid = delivered_id(tg.telegram, lambda t: "[permission]" in t and name in t, after=before_d)
    saved_card(tg, mid)

    tg.telegram.press(CHAT, mid, dict(btns)["Deny"])
    if drv_name == "claude":
        assert _hook_outputs(tg, sid, res_before, TG_WAIT)[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        _assert_decision(tg, "tg-req-1", "decline", TG_WAIT)
    assert wait_for(lambda: any("Answered: Deny" in t for t in edited_to(tg.telegram, mid)), TG_WAIT, 0.05)

    # 2. Answer on board -> cleans up (deletes) Telegram card
    before_s2 = len(tg.telegram.sent(CHAT))
    before_d2 = len(tg.telegram.delivered)
    trigger(2, "git reset --hard")
    [call2] = wait_sent(tg.telegram, lambda t: "[permission]" in t and name in t, after=before_s2)
    mid2 = delivered_id(tg.telegram, lambda t: "[permission]" in t and name in t, after=before_d2)
    saved_card(tg, mid2)

    _answer_on_board(tg, name, _question_for(tg, "tu-tg-2", TG_WAIT), "Allow")
    expected2 = call2["params"]["text"] + "\n\nAnswered on board: Allow"
    assert wait_for(lambda: expected2 in edited_to(tg.telegram, mid2), TG_WAIT, 0.05), edited_to(tg.telegram, mid2)
    edits2 = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid2]
    rm2 = edits2[-1]["params"].get("reply_markup")
    rm2 = json.loads(rm2) if isinstance(rm2, str) else rm2
    assert rm2 == {"inline_keyboard": []}, edits2[-1]["params"]
    assert [c for c in tg.telegram.of("deleteMessage") if int(c["params"].get("message_id", -1)) == mid2] == []
    if drv_name == "codex":
        codex_release(tg, tid)


# ---- D11: Observe alert visibility (API, Telegram default, and Frontend UI)


@needs_screen
def test_d11_observe_alert_api_and_telegram_default(tg, tmp_path):
    """Supergroup D10. D11: guardrail alerts appear in /api/user-alerts (+ ?after=), mark seen, default False in telegram.KINDS, and notify cleanly when enabled."""
    install_sdk_fake(tg)
    start_tg(tg)
    link(tg)
    assert tg_mod.KINDS.get("guardrail") is False

    tg_cfg = tg.get_json("/api/telegram")
    assert tg_cfg["kinds"]["guardrail"] is False

    alpha, beta = _make_worktrees(tmp_path)
    a_name, _ = sdk_new(tg, "--dir", str(alpha))
    sdk_new(tg, "--dir", str(beta))
    a_id = tg.board()["sessions"][a_name]["id"]
    assert post(tg, "/api/settings", {"guardrails": "observe"})[0] == 200

    # Trigger 1st observe alert while Telegram guardrail kind is False -> silent in Telegram, visible via API
    before_tg = len(tg.telegram.sent(CHAT))

    def observe(tool, **fields):
        """Exercise the socket with the same caller and a different tool."""
        req = dict(op="guardrail_check", id=a_id, tool=tool, input=fields, cwd=str(alpha))
        reply = ask_serve_sock(tg, json.dumps(req).encode())
        assert reply["code"] == 0 and json.loads(reply["message"])["action"] == "observe"

    observe("Edit", file_path=str(beta / "one.py"))
    tg_quiet()
    assert not any("one.py" in (c["params"].get("text") or "") for c in tg.telegram.sent(CHAT)[before_tg:])

    alerts_list = tg.get_json("/api/user-alerts")
    g_alerts = [a for a in alerts_list if a.get("kind") == "guardrail"]
    assert len(g_alerts) == 1
    first_id = g_alerts[0]["id"]
    assert g_alerts[0]["seen_ts"] is None

    # Mark seen via POST /api/user-alerts/{id}/seen
    st_seen, _ = post(tg, f"/api/user-alerts/{first_id}/seen", {})
    assert st_seen == 200
    after_seen = [a for a in tg.get_json("/api/user-alerts") if a["id"] == first_id][0]
    assert isinstance(after_seen["seen_ts"], str) and after_seen["seen_ts"]

    cursor = tg.get_json("/api/user-alerts?after=")["cursor"]

    # Enable guardrail kind in Telegram via POST /api/telegram
    set_kind(tg, "guardrail", True)
    assert tg.get_json("/api/telegram")["kinds"]["guardrail"] is True

    # Trigger 2nd observe alert -> appears in ?after=<cursor> and notifies Telegram without crashing
    before_tg2 = len(tg.telegram.sent(CHAT))
    observe("Bash", command="git push --force")
    after_cursor = tg.get_json("/api/user-alerts?" + urlencode({"after": cursor}))["items"]
    assert any(a.get("kind") == "guardrail" and a["id"] != first_id for a in after_cursor), after_cursor
    [observe] = wait_sent(
        tg.telegram,
        lambda t: any(w in t.lower() for w in ("guardrail", "observe", "git push")),
        after=before_tg2,
    )
    assert observe["params"]["message_thread_id"] == 303
    assert buttons(observe) == []


@needs_node
def test_d11_frontend_notify_kinds_toast_drawer_settings_and_actions():
    """D11: Frontend exports guardrail in USER_ALERT_KINDS/TELEGRAM_KINDS, warning GUARDRAIL toast, drawer branch, SettingsPage row, and SessionActions dialog."""
    body = r"""
const model = loadModule(MODEL);
const setting = loadModule(SECTIONS).SETTINGS_ITEMS.find(item => item.key === "guardrails");
const alert = {
  id: "ua1",
  kind: "guardrail",
  session: "alpha",
  text: "[observe] Cross-worktree write",
  data: { mode: "observe", rule: "cross_worktree_write", tool: "Edit", target_session: "beta", reason: "writing into beta", command: null },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-16T10:00:00Z",
};
console.log(JSON.stringify({
  user: Array.from(model.USER_ALERT_KINDS),
  telegram: Array.from(model.TELEGRAM_KINDS),
  title: model.ALERT_TITLES.guardrail ?? null,
  color: model.alertColor(alert) ?? null,
  setting: [setting.section, setting.label],
  titleForToast: model.alertTitle(alert),
  navigateOnly: !!model.alertSpec(alert).navigateOnly,
}));
"""
    got = _run_node(body)
    assert "guardrail" in got["user"], got
    assert "guardrail" in got["telegram"], got
    assert got["title"] == "GUARDRAIL", got
    assert got["color"] == "warning", got

    assert got["titleForToast"] == "GUARDRAIL", got
    assert got["navigateOnly"] is False, got
    toasts_src = (NOTIFY / "Toasts.tsx").read_text(encoding="utf-8")
    assert "alertSpec(" in toasts_src and "navigateOnly" in toasts_src

    drawer_src = (NOTIFY / "NotifyDrawer.tsx").read_text(encoding="utf-8")
    assert "['guardrail']: GuardrailAlertView" in drawer_src
    for field in ("rule", "mode", "tool", "target", "reason", "command"):
        assert field in drawer_src, f"NotifyDrawer.tsx missing {field}"

    # Verify SettingsPage Guardrails row & model
    settings_model = (FRONTEND / "src" / "entities" / "settings" / "model.ts").read_text(encoding="utf-8")
    assert "guardrails" in settings_model
    settings_page = (FRONTEND / "src" / "entities" / "settings" / "SettingsPage.tsx").read_text(encoding="utf-8")
    assert "Guardrails" in settings_page
    for label in ("Off", "Observe", "Ask"):
        assert label in settings_page, f"SettingsPage.tsx missing {label}"

    # Verify SessionActions & GuardrailSettingsDialog & sessions model
    sessions_dir = FRONTEND / "src" / "entities" / "sessions"
    sess_model = (sessions_dir / "model.ts").read_text(encoding="utf-8")
    assert "setGuardrailSettings" in sess_model
    assert "guardrail-settings" in sess_model
    sess_actions = (sessions_dir / "SessionActions.tsx").read_text(encoding="utf-8")
    assert "Settings…" in sess_actions
    assert "session-settings" in sess_actions
    dialog_path = sessions_dir / "SessionSettingsDialog.tsx"
    assert dialog_path.exists(), "SessionSettingsDialog.tsx must exist"
    dialog_src = dialog_path.read_text(encoding="utf-8")
    assert "guardrails" in dialog_src
    assert "useSettingsFields(" in dialog_src
    assert got["setting"] == ["safety", "Guardrails"], got
    assert "setGuardrailSettings" in dialog_src
    assert "Board default" in dialog_src


# ---- D12: Property (Hypothesis) tests


_SHELL_TOKENS = st.sampled_from(
    "git push --force -f origin main reset --hard rm -rf / ~ $HOME kill -9 pkill -f [ ( ) bash -c".split()
    + ["'", '"', "`", "\x00", ">", ">>", ">|", "&>", "2>&1", "&&", ";", "|", "\n"]
    + ["<<EOF\ngit push -f\nEOF", "../beta/x", "local.py", "echo", "env", "cd"]
)

_ARBITRARY_CMD = st.one_of(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 '\"`$|&;><()[]\\\n\x00/-~.", max_size=120),
    st.lists(_SHELL_TOKENS, min_size=1, max_size=15).map(" ".join),
    st.integers(min_value=1, max_value=10).map(lambda d: ("bash -c '" * d) + "git push --force" + ("'" * d)),
)


@given(cmd=_ARBITRARY_CMD)
def test_d12_property_arbitrary_shell_never_raises(cmd):
    """D12: Arbitrary shell strings (quotes, null bytes, heredocs, deeply nested bash -c, bad regexes) never raise and always return None or a valid GuardrailMatch."""
    gr = _gr()
    with tempfile.TemporaryDirectory(prefix="gr-prop-") as tmp:
        alpha = Path(tmp) / "alpha"
        beta = Path(tmp) / "beta"
        alpha.mkdir()
        beta.mkdir()
        res = gr.evaluate_tool_call(
            tool="Bash",
            tool_input={"command": cmd},
            cwd=str(alpha),
            caller_id="s1",
            caller_cwd=str(alpha),
            siblings=_siblings(alpha, beta),
            procs=_sample_procs(),
            home_dir=str(Path(tmp) / "home"),
            branch_lookup=lambda _p: "feat",
        )
        assert res is None or isinstance(res, gr.GuardrailMatch)
        if res is not None:
            assert res.rule in gr.GUARDRAIL_RULES
            assert isinstance(res.reason, str) and res.reason.strip()
            assert isinstance(res.detail, dict)


_SEG = st.sampled_from(["a", "b", "c", "sub", "work", "deep"])
_REL_PATH = st.lists(_SEG, min_size=1, max_size=4)


def _is_under(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


@given(
    caller_parts=st.lists(_SEG, min_size=1, max_size=2),
    sib_specs=st.lists(st.tuples(st.lists(_SEG, min_size=1, max_size=3), st.booleans()), min_size=1, max_size=4),
    target_rel=_REL_PATH,
    add_dir_rel=st.lists(_SEG, min_size=1, max_size=3),
)
def test_d12_property_exclusion_invariants(caller_parts, sib_specs, target_rel, add_dir_rel):
    """D12: Self-writes not inside a deeper running sibling, writes under explicit add_dir at least as deep as siblings, and writes inside stopped siblings never trigger cross_worktree_write."""
    gr = _gr()
    with tempfile.TemporaryDirectory(prefix="gr-tree-") as tmp:
        root = Path(tmp).resolve()
        caller_cwd = root.joinpath(*caller_parts)
        caller_cwd.mkdir(parents=True, exist_ok=True)
        siblings = [{"id": "caller", "name": "caller", "cwd": str(caller_cwd), "running": True}]
        sib_paths: list[tuple[Path, bool]] = []
        for idx, (parts, running) in enumerate(sib_specs):
            sp = root.joinpath(*parts)
            sp.mkdir(parents=True, exist_ok=True)
            siblings.append({"id": f"sib-{idx}", "name": f"sib-{idx}", "cwd": str(sp), "running": running})
            sib_paths.append((sp, running))

        # 1. Path inside caller_cwd not inside any strictly deeper running sibling -> never triggers
        self_target = caller_cwd.joinpath(*target_rel)
        deeper_running = any(
            running and sp != caller_cwd and _is_under(sp, caller_cwd) and _is_under(self_target, sp)
            for sp, running in sib_paths
        )
        if not deeper_running:
            m1 = gr.evaluate_tool_call(
                tool="Write",
                tool_input={"file_path": str(self_target)},
                cwd=str(caller_cwd),
                caller_id="caller",
                caller_cwd=str(caller_cwd),
                siblings=siblings,
            )
            assert m1 is None, (self_target, siblings, m1)

        # 2. Path inside explicit add_dir at least as deep as every matching running sibling -> never triggers
        add_dir = root.joinpath(*add_dir_rel)
        add_dir.mkdir(parents=True, exist_ok=True)
        add_target = add_dir.joinpath(*target_rel)
        matching_running = [sp for sp, running in sib_paths if running and _is_under(add_target, sp)]
        if all(len(add_dir.parts) >= len(sp.parts) for sp in matching_running):
            m2 = gr.evaluate_tool_call(
                tool="Write",
                tool_input={"file_path": str(add_target)},
                cwd=str(caller_cwd),
                caller_id="caller",
                caller_cwd=str(caller_cwd),
                caller_add_dirs=[str(add_dir)],
                siblings=siblings,
            )
            assert m2 is None, (add_target, add_dir, siblings, m2)

        # 3. Path inside a stopped sibling (and not inside any running sibling) -> never triggers
        for sp, running in sib_paths:
            if running:
                continue
            stopped_target = sp.joinpath(*target_rel)
            in_running_other = any(
                r and other != caller_cwd and _is_under(stopped_target, other) for other, r in sib_paths
            )
            if not in_running_other:
                m3 = gr.evaluate_tool_call(
                    tool="Write",
                    tool_input={"file_path": str(stopped_target)},
                    cwd=str(caller_cwd),
                    caller_id="caller",
                    caller_cwd=str(caller_cwd),
                    siblings=siblings,
                )
                assert m3 is None, (stopped_target, siblings, m3)


@given(
    own_pid=st.integers(min_value=100, max_value=5000),
    unowned_pid=st.integers(min_value=5001, max_value=10000),
    sib_pid=st.integers(min_value=10001, max_value=15000),
    sig=st.sampled_from(["", "-9", "-TERM", "-s KILL", "-0"]),
    target_kind=st.sampled_from(["own", "unowned"]),
)
def test_d12_property_kill_own_or_unowned_never_triggers(own_pid, unowned_pid, sib_pid, sig, target_kind):
    """D12: kill <pid> targeting caller's own pid or an unowned pid never triggers sibling_process_kill."""
    gr = _gr()
    procs = [
        {
            "pid": own_pid,
            "pgid": own_pid,
            "ppid": 1,
            "comm": "python3",
            "cmdline": "python3 a.py",
            "flotilla_id": "s1",
            "flotilla_name": "alpha",
        },
        {
            "pid": unowned_pid,
            "pgid": unowned_pid,
            "ppid": 1,
            "comm": "sleep",
            "cmdline": "sleep 10",
            "flotilla_id": None,
            "flotilla_name": None,
        },
        {
            "pid": sib_pid,
            "pgid": sib_pid,
            "ppid": 1,
            "comm": "python3",
            "cmdline": "python3 b.py",
            "flotilla_id": "s2",
            "flotilla_name": "beta",
        },
    ]
    pid = own_pid if target_kind == "own" else unowned_pid
    cmd = f"kill {sig} {pid}".strip() if sig else f"kill {pid}"
    match = gr.evaluate_tool_call(
        tool="Bash",
        tool_input={"command": cmd},
        cwd="/tmp/wt/alpha",
        caller_id="s1",
        caller_cwd="/tmp/wt/alpha",
        siblings=[],
        procs=procs,
    )
    assert match is None, (cmd, match)


@pytest.mark.parametrize(
    "parent_turn", ["first-off-child", "idle-child-file", "first-off-parent", "marked-child", "marked-native-policy"]
)
def test_codex_off_accepts_approval_from_eligible_runner(tmp_path, monkeypatch, parent_turn):
    """D1, D2, D3, D4: accept eligible approvals and preserve approval on a marked turn switched Off."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    startup_permissions = dict(CODEX_FULL_STARTUP_PERMISSIONS)
    if parent_turn == "marked-native-policy":
        startup_permissions["approvalPolicy"] = "on-request"
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(startup_permissions))
    config = replace(env.config(), flotilla_id="board-session")
    host = FakeServe(config.serve_socket)
    events = []

    async def scenario():
        driver = CodexDriver(events.append)
        await driver.start(config)
        try:
            thread_id = codex_id(env, config.session_id)
            driver.set_guardrails("ask")
            if parent_turn.startswith("marked-"):
                await driver.send("Ask turn [hold]", [])
                assert await _wait_async(lambda: any(e.get("type") == "delta" for e in events))
                assert codex_requests(env, "turn/start", thread_id)[-1]["params"]["approvalPolicy"] == "untrusted"
            elif parent_turn != "idle-child-file":
                events.clear()
                await driver.send("Ask turn", [])
                assert await _wait_async(
                    lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events)
                )
                assert codex_requests(env, "turn/start", thread_id)[-1]["params"]["approvalPolicy"] == "untrusted"
            driver.set_guardrails("off")
            if parent_turn.startswith("first-off"):
                events.clear()
                await driver.send("First Off turn [hold]", [])
                assert await _wait_async(lambda: any(e.get("type") == "delta" for e in events))
                assert codex_requests(env, "turn/start", thread_id)[-1]["params"]["approvalPolicy"] == "never"

            params = CODEX_CHILD_COMMAND
            method = "item/commandExecution/requestApproval"
            if parent_turn == "idle-child-file":
                method = "item/fileChange/requestApproval"
                params = {"threadId": "native-child-thread", "turnId": "native-child-turn", "itemId": "edit-1"}
            elif parent_turn == "first-off-parent":
                params = {**params, "threadId": "__SELF__", "turnId": "__TURN__"}
            _, questions = await _codex_approval(env, thread_id, events, params, method=method)
            assert questions == []
        finally:
            await driver.stop()

    try:
        asyncio.run(scenario())
    finally:
        host.close()
    assert codex_client_replies(env, req_id=71) == [{"id": 71, "result": {"decision": "accept"}}]
    assert [request for request in host.requests if request.get("op") == "guardrail_check"] == []


@pytest.mark.parametrize(
    "startup_permissions,handoff,delegate",
    [
        ({"approvalPolicy": "on-request", "sandbox": {"type": "dangerFullAccess"}}, False, False),
        ({"approvalPolicy": "never", "sandbox": {"type": "workspaceWrite", "writableRoots": []}}, False, False),
        ({"sandbox": {"type": "dangerFullAccess"}}, False, False),
        ({"approvalPolicy": "never"}, False, False),
        (CODEX_FULL_STARTUP_PERMISSIONS, True, False),
        (CODEX_FULL_STARTUP_PERMISSIONS, False, True),
    ],
    ids=["on-request", "workspace-write", "no-policy", "no-sandbox", "handoff", "delegate"],
)
def test_codex_off_keeps_native_approval_for_other_startup_permissions(
    tmp_path,
    monkeypatch,
    startup_permissions,
    handoff,
    delegate,
):
    """D4: keep native permission questions for other startup permissions, handoffs, and delegates."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(startup_permissions))
    config = replace(env.config(handoff=handoff), flotilla_id="board-session")
    events = []

    async def scenario():
        if delegate:
            delegate_session_ids = []
            driver = CodexDelegateClient(
                transcript_path=env.state / "delegate.jsonl",
                emit=events.append,
                cwd=config.cwd,
                add_dirs=[],
                role="worker",
                access="full",
                model=None,
                system_prompt=None,
                serve_socket=config.serve_socket,
                caller_id="board-session",
                run_id="delegate-run",
                on_session_id=lambda session_id, _model: delegate_session_ids.append(session_id),
            )
            await driver.start_delegate_thread()
            [thread_id] = delegate_session_ids
        else:
            driver = CodexDriver(events.append)
            await driver.start(config)
            thread_id = codex_id(env, config.session_id)
        try:
            driver.set_guardrails("off")
            replies, questions = await _codex_approval(env, thread_id, events, CODEX_CHILD_COMMAND)
            assert replies == []
            if delegate:
                questions = driver.open_questions()
            assert [event["kind"] for event in questions] == ["permission"]
        finally:
            if delegate:
                await driver.stop_run()
            else:
                await driver.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,marked", [("ask", True), ("observe", True), ("ask", False), ("observe", False)])
def test_codex_ask_and_observe_use_the_host_only_on_marked_turns(tmp_path, monkeypatch, mode, marked):
    """D5: look up marked approvals and preserve native approval on unmarked turns."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
    config = replace(env.config(), flotilla_id="board-session")
    decision = {"action": mode, "rule": "destructive_command", "reason": "requires approval"}
    host = FakeServe(config.serve_socket, reply=lambda _: {"code": 0, "message": json.dumps(decision)})
    events = []

    async def scenario():
        driver = CodexDriver(events.append)
        await driver.start(config)
        try:
            if marked:
                driver.set_guardrails(mode)
            await driver.send("Approval turn [hold]", [])
            assert await _wait_async(lambda: any(e.get("type") == "delta" for e in events))
            driver.set_guardrails(mode)
            params = {**CODEX_CHILD_COMMAND, "threadId": "__SELF__", "turnId": "__TURN__", "cwd": config.cwd}
            replies, questions = await _codex_approval(env, codex_id(env, config.session_id), events, params)
            assert [r["op"] for r in host.requests] == (["guardrail_check"] if marked else [])
            if marked and mode == "observe":
                assert replies == [{"id": 71, "result": {"decision": "accept"}}]
                assert questions == []
            else:
                assert replies == []
                [question] = questions
                prompt = question["questions"][0]["question"]
                assert prompt.startswith("Guardrail (destructive_command): requires approval") is (
                    marked and mode == "ask"
                )
        finally:
            await driver.stop()

    try:
        asyncio.run(scenario())
    finally:
        host.close()


def test_codex_off_keeps_stopping_and_other_server_requests_distinct(tmp_path, monkeypatch):
    """D6: cancel an approval while stopping and keep routing unknown and user input requests."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
    config = env.config()
    events = []

    async def scenario():
        driver = CodexDriver(events.append)
        await driver.start(config)
        try:
            driver.set_guardrails("off")
            thread_id = codex_id(env, config.session_id)
            await driver.send("User input turn [hold]", [])
            assert await _wait_async(lambda: any(e.get("type") == "delta" for e in events))
            driver.stopping = True
            replies, questions = await _codex_approval(env, thread_id, events, CODEX_CHILD_COMMAND)
            driver.stopping = False
            assert replies == [{"id": 71, "error": {"code": -32000, "message": "Cancelled"}}]
            assert questions == []

            replies, questions = await _codex_approval(
                env,
                thread_id,
                events,
                {"threadId": "__SELF__"},
                method="mcpServer/elicitation/request",
                request_id=72,
            )
            assert replies == [{"id": 72, "error": {"code": -32601, "message": "Unsupported by flotilla"}}]
            assert questions == []

            await asyncio.to_thread(
                codex_op,
                env,
                thread_id,
                {
                    "op": "server_request",
                    "id": 73,
                    "method": "item/tool/requestUserInput",
                    "params": {
                        "threadId": "__SELF__",
                        "turnId": "__TURN__",
                        "itemId": "input-1",
                        "questions": [{"id": "target", "header": "Target", "question": "Which target?", "options": []}],
                    },
                },
            )
            assert await _wait_async(lambda: [event for event in events if event.get("type") == "question"])
            assert [event["kind"] for event in events if event.get("type") == "question"] == ["question"]
            assert codex_client_replies(env, req_id=73) == []
        finally:
            await driver.stop()

    asyncio.run(scenario())


@needs_screen
def test_codex_off_idle_child_approval_does_not_alert_on_board(ctl, monkeypatch):
    """D2: accept a native child file approval on an idle board runner without a question alert."""
    install_codex_fake(ctl)
    monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    out = ctl.out / "codex"
    out.mkdir(exist_ok=True)
    (out / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
    start(ctl)
    name, sid = sdk_new(ctl, "--driver", "codex")
    thread_id = codex_id(ctl, sid)
    assert post(ctl, f"/api/sessions/{name}/guardrail-settings", {"guardrails": "off"})[0] == 200
    assert codex_requests(ctl, "turn/start", thread_id) == []
    codex_op(
        ctl,
        thread_id,
        {
            "op": "server_request",
            "id": "child-file-approval",
            "method": "item/fileChange/requestApproval",
            "params": {"threadId": "native-child-thread", "turnId": "native-child-turn", "itemId": "edit-1"},
        },
    )

    def permission_alerts():
        """Return the permission alerts raised by the board's driver listener."""
        return [
            event
            for event in events_of(ctl, "user_alert")
            if event.get("kind") == "question" and (event.get("data") or {}).get("kind") == "permission"
        ]

    wait_for(lambda: codex_client_replies(ctl, req_id="child-file-approval") or permission_alerts(), 5, 0.05)
    assert permission_alerts() == []
    assert codex_client_replies(ctl, req_id="child-file-approval") == [
        {"id": "child-file-approval", "result": {"decision": "accept"}},
    ]


def test_guardrail_check_default_timeout(monkeypatch):
    """Read the default in a fresh interpreter before any environment override takes effect."""
    monkeypatch.delenv("FLOTILLA_GUARDRAIL_CHECK_SECONDS", raising=False)
    value = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from flotilla.safety.guardrails import GUARDRAIL_CHECK_SECONDS; print(GUARDRAIL_CHECK_SECONDS)",
        ],
        text=True,
    )
    assert float(value) == 8.0


@pytest.mark.parametrize("second_timeout", [False, True])
def test_guardrail_check_retries_once(tmp_path, monkeypatch, second_timeout):
    """Give both attempts the configured timeout and retry only once."""
    gr = _gr()
    decision = {"action": "ask", "reason": "Confirm the change"}
    reply = json.dumps({"code": 0, "message": json.dumps(decision)}).encode() + b"\n"
    readers = [AsyncMock(), AsyncMock()]
    readers[0].readline.side_effect = TimeoutError
    if second_timeout:
        readers[1].readline.side_effect = TimeoutError
    else:
        readers[1].readline.return_value = reply
    writers = [Mock(drain=AsyncMock()), Mock(drain=AsyncMock())]
    connect = AsyncMock(side_effect=zip(readers, writers))
    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    timeout = Mock(wraps=asyncio.timeout)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    result = asyncio.run(
        gr.request_guardrail_check(
            tmp_path / "serve.sock",
            "s1",
            "Bash",
            {"command": "git push --force"},
            str(tmp_path),
            failure_action="unavailable",
        )
    )
    assert result == ({"action": "unavailable"} if second_timeout else decision)
    assert connect.await_count == 2
    assert [call.args for call in timeout.call_args_list] == [(gr.GUARDRAIL_CHECK_SECONDS,)] * 2
    for writer in writers:
        writer.close.assert_called_once_with()
        writer.write.assert_called_once()
    assert writers[0].write.call_args == writers[1].write.call_args
