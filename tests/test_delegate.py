"""Tests for specs/delegate.md D1-D8 & Interfaces: delegating to Antigravity as a subagent."""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from _policy_fixtures import _perm_tool_params, _record_runner_calls, _running_delegates
from acp_fake import (
    acp_config,
    acp_dir,
    acp_jsonl,
    acp_load_calls,
    acp_mode,
    acp_op,
    acp_perm_replies,
    acp_requests,
    install_acp_fake,
)
from codex_fake import install_codex_fake
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start, strip_ts
from mcp_fixtures import connect, refusal, stable_id
from night_helpers import edge, no_default_edges
from sdk_fixtures import (
    RunnerConn,
    inbox,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    wait_inbox,
)
from test_agy_wakeup import (
    _brain_dirs,
    _conv_db_path,
    _set_db_steps,
    _write_message,
    _write_subagent,
)
from test_auto_reload_serve import FAST_AUTO_RELOAD_ENV
from test_overdue_actions import _make_app
from test_r3_mcp import RawStdio
from test_reload_runner import runner_pid
from test_stale_code_serve import install_code_git
from test_starred import AUTH, add_session

from flotilla.coordination import board_alerts, sends, tool_ops
from flotilla import control
from flotilla import sdk as sdk_mod
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import background, delegate
from flotilla.log import DEFAULT_SETTINGS, EventLog, fold
from flotilla.usage.prices import cost

ASK_USER_REFUSAL = (
    "Delegates cannot call ask_user directly; return the question or blocker "
    "in your final delegate response to the parent session."
)


def _delegates():
    """Import flotilla.coordination.delegates lazily so baseline collection still runs all non-delegate tests."""
    from flotilla.coordination import delegates

    return delegates


def _perm_cmd_params(cmd: str, acp_sid: str = "acp-1", tc_id: str = "tc-1") -> dict:
    """Build a pending command permission request."""
    return _perm_tool_params("run_command", "execute", {"CommandLine": cmd}, acp_sid=acp_sid, tc_id=tc_id, title=cmd)


def _perm_mcp_params(tool_name: str, acp_sid: str = "acp-1", tc_id: str = "tc-2") -> dict:
    """Build a pending MCP permission request."""
    return _perm_tool_params(tool_name, "other", acp_sid=acp_sid, tc_id=tc_id, title=f"Run {tool_name}")


def _setup_sdk_with_agy(sdk_env, monkeypatch, **start_env):
    """Install acp_fake alongside sdk_fake and start serve."""
    install_acp_fake(sdk_env)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    start(sdk_env, **start_env)
    return sdk_env


def _delegate_meta_path(flotilla, caller_fid: str, run_id: str) -> Path:
    return flotilla.state / "delegates" / caller_fid / f"{run_id}.json"


def _delegate_transcript(flotilla, caller_fid: str, run_id: str) -> Path:
    return flotilla.state / "delegates" / caller_fid / f"{run_id}.jsonl"


def _delegate_acp_sid(flotilla, caller_fid: str, run_id: str, timeout: float = 10.0) -> str:
    p = _delegate_meta_path(flotilla, caller_fid, run_id)
    assert wait_for(p.exists, timeout, 0.05), f"missing delegate metadata {p}"
    return json.loads(p.read_text())["acp_session_id"]


def _delegate_alerts(flotilla, sid: str, run_id: str | None = None) -> list[str]:
    found = []
    for item in inbox(flotilla, sid):
        if not isinstance(item, str):
            continue
        if '<flotilla-alert kind="delegate"' in item:
            if run_id is None or f'id="{run_id}"' in item:
                found.append(item)
    return found


def _subagent_row(flotilla, session_name: str, sub_id: str) -> dict | None:
    for row in flotilla.get_json(f"/api/sessions/{session_name}/subagents"):
        if row.get("id") == sub_id:
            return row
    return None


# ---- Interfaces & D4: Pure unit tests for flotilla.coordination.delegates


def test_interface_delegate_transcript_path(tmp_path):
    """D2/Interface: delegate_transcript_path returns <state>/delegates/<caller_id>/<run_id>.jsonl."""
    mod = _delegates()
    assert mod.delegate_transcript_path(tmp_path, "sess-123", "d1") == tmp_path / "delegates" / "sess-123" / "d1.jsonl"


def test_d4_permission_decision_full_denies_unexpected_requests(tmp_path):
    """D4/Interface: in full access mode, unexpected session/request_permission requests (e.g. force_ask) are denied."""
    mod = _delegates()
    allowed, reason = mod.permission_decision("full", _perm_cmd_params("git push --force"), str(tmp_path))
    assert allowed is False
    assert isinstance(reason, str) and reason != ""


def test_d4_permission_decision_read_allowlist_and_mcp(tmp_path):
    """D7/D4: read mode allows peer tools and strict read-only commands, and denies writes/chaining/other tools."""
    mod = _delegates()
    cwd = str(tmp_path)

    for mcp_name in ("mcp_flotilla_whoami", "mcp_flotilla_tell"):
        allowed, reason = mod.permission_decision("read", _perm_mcp_params(mcp_name), cwd)
        assert (allowed, reason) == (True, None), (mcp_name, allowed, reason)

    for ok_cmd in (
        "ls -la",
        "cat README.md",
        "rg -n delegate flotilla/",
        "grep -rn foo tests/",
        "find . -maxdepth 2 -name '*.py'",
        "git log -n 5 --oneline",
        "git show HEAD",
        "git diff HEAD~1",
        "git status",
        "head -n 20 docs/api.md",
        "tail -n 10 docs/api.md",
        "wc -l flotilla/server.py",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(ok_cmd), cwd)
        assert (allowed, reason) == (True, None), (ok_cmd, allowed, reason)

    for bad_cmd in (
        "rm -rf /tmp/foo",
        "touch new.txt",
        "ls && rm -f a.py",
        "cat a.py > b.py",
        "git status; echo hi",
        "find . -delete",
        "find . -exec rm {} +",
        'python -c \'open("x", "w")\'',
        "pytest -q",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(bad_cmd), cwd)
        assert allowed is False and isinstance(reason, str) and reason != "", (bad_cmd, allowed, reason)

    bad_mcp_ok, bad_mcp_reason = mod.permission_decision("read", _perm_mcp_params("mcp_other_tool"), cwd)
    assert bad_mcp_ok is False and isinstance(bad_mcp_reason, str) and bad_mcp_reason != ""


def test_d4_permission_decision_edit_denylist_and_allowed_work(tmp_path):
    """D4/Interface: edit mode allows mcp_flotilla_* and normal dev/test/git commands, and denies dangerous commands."""
    mod = _delegates()
    cwd = tmp_path / "work"
    cwd.mkdir()
    state_dir = tmp_path / "state"
    graph_json = tmp_path / "graph.json"
    workspace_rules = tmp_path / "workspace-rules"
    protected = (str(state_dir), str(graph_json), str(workspace_rules))

    allowed_mcp, reason_mcp = mod.permission_decision(
        "edit", _perm_mcp_params("mcp_flotilla_tell"), str(cwd), protected=protected
    )
    assert (allowed_mcp, reason_mcp) == (True, None)

    for ok_cmd in (
        "pytest -q tests/test_delegate.py",
        "uv run pytest -q",
        "npm run build",
        "git status",
        "git diff",
        "git add src/a.py && git commit -m 'fix'",
        "rm -rf /tmp/scratch-build",
        f"rm -rf {cwd}/dist",
    ):
        allowed, reason = mod.permission_decision("edit", _perm_cmd_params(ok_cmd), str(cwd), protected=protected)
        assert (allowed, reason) == (True, None), (ok_cmd, allowed, reason)

    for bad_cmd in (
        "git push origin main",
        "git push --force",
        "sudo apt-get update",
        "rm -rf /etc/foo",
        "rm -rf /opt/other",
        "pkill -f python",
        "killall python3",
        "git -C /other/repo reset --hard",
        "git -C /other/repo clean -fdx",
        "git -C /other/repo checkout -- .",
        f"touch {state_dir}/flotilla.db",
        f"cp a.json {graph_json}",
        f"echo hi > {workspace_rules}/CLAUDE.md",
    ):
        allowed, reason = mod.permission_decision("edit", _perm_cmd_params(bad_cmd), str(cwd), protected=protected)
        assert allowed is False and isinstance(reason, str) and reason != "", (bad_cmd, allowed, reason)


def test_d4_permission_decision_shell_newline_comment_injection_and_quotes(tmp_path):
    """D4/Interface: shell newline + '#' comment injection is denied in read/edit, while quoted '#'/newlines succeed in read mode."""
    mod = _delegates()
    cwd = str(tmp_path)

    for access in ("read", "edit"):
        allowed, reason = mod.permission_decision(access, _perm_cmd_params("ls # note\nrm -rf /etc/foo"), cwd)
        assert allowed is False and isinstance(reason, str) and reason != "", (access, allowed, reason)

    allowed_push, reason_push = mod.permission_decision(
        "edit", _perm_cmd_params("echo ok # note\ngit push --force"), cwd
    )
    assert allowed_push is False and isinstance(reason_push, str) and reason_push != "", (allowed_push, reason_push)

    allowed_quoted, reason_quoted = mod.permission_decision("read", _perm_cmd_params('rg "a # b\nc" README.md'), cwd)
    assert (allowed_quoted, reason_quoted) == (True, None), (allowed_quoted, reason_quoted)


def test_d4_path_violation_modes(tmp_path):
    """D4/Interface: path_violation detects writes in read mode and outside-workspace writes in edit mode; allows read tools and full mode."""
    mod = _delegates()
    cwd = tmp_path / "work"
    extra = tmp_path / "extra"
    outside = tmp_path / "outside"
    cwd.mkdir()
    extra.mkdir()
    outside.mkdir()

    # full mode permits any write path
    assert (
        mod.path_violation("full", "write_file", "edit", {"TargetFile": str(outside / "a.py")}, None, str(cwd)) is None
    )

    # read mode allows read tools, rejects write_file/edit_file via raw_input or locations
    assert mod.path_violation("read", "read_file", "read", {"TargetFile": str(cwd / "a.py")}, None, str(cwd)) is None
    err_r1 = mod.path_violation("read", "write_file", "edit", {"TargetFile": str(cwd / "a.py")}, None, str(cwd))
    assert err_r1 == f"tried to write {cwd / 'a.py'} in read mode"
    err_r2 = mod.path_violation("read", "edit_file", "edit", {}, [{"path": str(cwd / "b.py")}], str(cwd))
    assert err_r2 == f"tried to write {cwd / 'b.py'} in read mode"

    # edit mode allows cwd (abs & relative) and add_dirs, rejects outside and .. traversal
    assert (
        mod.path_violation(
            "edit", "write_file", "edit", {"TargetFile": str(cwd / "src" / "a.py")}, None, str(cwd), [str(extra)]
        )
        is None
    )
    assert (
        mod.path_violation("edit", "edit_file", "edit", {"Path": "rel/file.py"}, None, str(cwd), [str(extra)]) is None
    )
    assert (
        mod.path_violation(
            "edit", "write_file", "edit", {"TargetFile": str(extra / "ok.py")}, None, str(cwd), [str(extra)]
        )
        is None
    )

    bad_path = str(outside / "secret.py")
    assert mod.path_violation("edit", "write_file", "edit", {"TargetFile": bad_path}, None, str(cwd), [str(extra)]) == (
        f"tried to write {bad_path} outside workspace"
    )
    trav = str(cwd / ".." / "outside" / "escape.py")
    err_trav = mod.path_violation("edit", "edit_file", "edit", {}, [{"path": trav}], str(cwd), [str(extra)])
    assert err_trav is not None and err_trav.startswith("tried to write ") and err_trav.endswith(" outside workspace")


# ---- D6 & D7: Event folding and replay


def test_d6_d7_log_fold_and_replay_events(tmp_path):
    """D6/D7/Interface: DEFAULT_SETTINGS['delegate_agy'] is True; setting, session_delegate_settings, delegate_start, delegate_send, and delegate_end fold cleanly and replay by timestamp."""
    assert DEFAULT_SETTINGS["delegate_agy"] is True

    log = EventLog(tmp_path / "flotilla.db")
    events = [
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-w1",
            "name": "w1",
            "screen": "flotilla_w1",
            "dir": "/work/w1",
            "session_id": "conv-1",
            "ts": "2026-12-07T10:00:00.000Z",
        },
        {
            "type": "setting",
            "key": "delegate_agy",
            "value": False,
            "ts": "2026-12-07T10:00:01.000Z",
        },
        {
            "type": "session_delegate_settings",
            "session": "id-w1",
            "delegate_agy": True,
            "ts": "2026-12-07T10:00:02.000Z",
        },
        {
            "type": "delegate_start",
            "id": "d1",
            "session": "id-w1",
            "agent": "antigravity",
            "model": "gemini-2.5-pro",
            "access": "edit",
            "cwd": "/work/w1",
            "prompt_head": "review parser",
            "ts": "2026-12-07T10:00:03.000Z",
        },
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "tokens": {"input": 40, "output": 20},
            "duration": 0.7,
            "cost_usd": 0.005,
            "answer_head": "initial review",
            "files_changed": [],
            "error": None,
            "ts": "2026-12-07T10:00:03.700Z",
        },
        {
            "type": "delegate_send",
            "id": "d1",
            "prompt_head": "also check tests",
            "ts": "2026-12-07T10:00:04.000Z",
        },
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "tokens": {"input": 100, "output": 50},
            "duration": 2.5,
            "cost_usd": 0.01,
            "answer_head": "all good",
            "files_changed": ["a.py"],
            "error": None,
            "ts": "2026-12-07T10:00:05.000Z",
        },
        {
            "type": "session_rename",
            "old": "w1",
            "new": "w1_new",
            "ts": "2026-12-07T10:00:06.000Z",
        },
    ]
    for ev in events:
        log.append(ev)

    assert log.board["settings"]["delegate_agy"] is False
    assert log.board["sessions"]["w1_new"]["delegate_agy"] is True
    assert log.board["delegates"]["d1"]["status"] == "done"
    assert log.board["delegates"]["d1"]["turns"] >= 2


# ---- D1 & D2: Tools, async/wait_seconds, transcripts, alerts


@needs_screen
def test_d1_d2_delegate_async_wait_seconds_transcript_and_alerts(sdk, monkeypatch):
    """D1/D2: delegate starts async or waits up to wait_seconds, writes transcript under state/delegates (not Claude), returns newest-first delegates(), and delivers <flotilla-alert kind='delegate'>."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)

    # 1. Async start (wait_seconds=0)
    r1 = tools.call("delegate", prompt="first task [hold]")
    assert r1["id"] == "d1"
    assert r1["status"] == "running"
    assert r1["access"] == "full"
    assert r1["model"] is None

    acp_sid1 = _delegate_acp_sid(sdk, fid, "d1")
    sdir1 = acp_dir(sdk, acp_sid1)
    argv1 = json.loads((sdir1 / "argv.json").read_text())
    assert "--dangerously-skip-permissions" in argv1
    assert acp_mode(sdk, acp_sid1) == "default"

    # Never writes to Claude's subagents folder
    claude_subs = list((sdk.claude_home / "projects").rglob("subagents/*.jsonl"))
    assert claude_subs == [], claude_subs
    assert _delegate_transcript(sdk, fid, "d1").exists()

    # Release d1 and verify wakeup alert + delegate_result

    acp_op(sdk, acp_sid1, {"op": "release"})
    assert wait_for(lambda: _delegate_alerts(sdk, sid, "d1"), 15, 0.1), inbox(sdk, sid)
    alert = _delegate_alerts(sdk, sid, "d1")[0]
    assert 'status="done"' in alert and "first task [hold]" in alert, alert

    res1 = tools.call("delegate_result", id="d1")
    assert res1["model"] == "gemini-2.5-pro"
    assert res1["id"] == "d1" and res1["status"] == "done"
    assert "first task [hold]" in res1["answer"]
    assert isinstance(res1["duration"], (int, float))
    assert isinstance(res1["files_changed"], list)
    assert isinstance(res1["tokens"], dict)

    # 2. Custom cwd, model, and wait_seconds finishing in time
    subdir = sdk.base / "worktree_sub"
    subdir.mkdir()
    r2 = tools.call(
        "delegate",
        prompt="second fast [usage]",
        model="gemini-2.5-flash",
        cwd=str(subdir),
        wait_seconds=15,
    )
    assert r2["id"] == "d2" and r2["status"] == "done"
    assert "ack: second fast [usage]" in r2["answer"]
    acp_sid2 = _delegate_acp_sid(sdk, fid, "d2")
    assert (acp_dir(sdk, acp_sid2) / "cwd").read_text() == str(subdir)
    set_models = [req["params"]["modelId"] for req in acp_requests(sdk, acp_sid2, "session/set_model")]
    assert set_models == ["gemini-2.5-flash"]

    # 3. wait_seconds expiring while still running returns status="running"
    r3 = tools.call("delegate", prompt="third slow [hold]", wait_seconds=1)
    assert r3["id"] == "d3" and r3["status"] == "running"

    # 4. delegates() lists newest first with required fields
    listed = tools.call("delegates", all=True)
    assert [d["id"] for d in listed] == ["d3", "d2", "d1"], listed
    for item in listed:
        assert {
            "id",
            "agent",
            "model",
            "access",
            "cwd",
            "status",
            "prompt_head",
            "started",
            "updated",
            "turns",
            "tokens",
            "duration",
        } <= set(item), item
        assert item["agent"] == "antigravity"

    # Unknown run id or another session's run id is refused
    _, _ = sdk_new(sdk, name="other")
    other_tools = connect(sdk, "other")
    assert other_tools.call("delegates") == []
    assert refusal(other_tools.call, "delegate_result", id="d1") is not None


@needs_screen
def test_d1_long_answer_alert_truncated_while_delegate_result_is_whole(sdk, monkeypatch):
    """D1, tracked-runs-ux D3: <flotilla-alert kind='delegate'> cuts long answers to ~8 KB while delegate_result returns the whole final answer."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1 = tools.call("delegate", prompt="P" * 500 + " long answer [hold]")
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    big = "X" * 12000

    acp_op(
        sdk,
        acp_sid,
        {
            "op": "emit",
            "notifications": [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": big}}],
        },
    )
    acp_op(sdk, acp_sid, {"op": "release"})

    assert wait_for(lambda: _delegate_alerts(sdk, sid, r1["id"]), 15, 0.1)
    alert = _delegate_alerts(sdk, sid, r1["id"])[0]
    assert len(alert.encode("utf-8")) <= 9500, len(alert.encode("utf-8"))
    assert "X" * 500 in alert, alert

    alert_evs = wait_for(
        lambda: [e for e in events_of(sdk, "alert") if e.get("kind") == "delegate"],
        5,
        0.1,
    )
    assert alert_evs and len(alert_evs) == 1, alert_evs
    assert len(alert_evs[0]["text"]) <= 300, len(alert_evs[0]["text"])

    res = tools.call("delegate_result", id=r1["id"])
    assert big in res["answer"], len(res["answer"])
    [compact] = tools.call("delegates")
    assert compact["id"] == r1["id"]
    assert "P" * 100 not in json.dumps(compact) and "X" * 100 not in json.dumps(compact)
    assert "prompt_head" not in compact and "answer" not in compact


# ---- D8: Flotilla tools & contract inheritance


@needs_screen
def test_d8_delegate_inherits_caller_mcp_tools_and_ask_user_and_contract(sdk, monkeypatch):
    """D7/D8: preserve caller identity and peer routing while reserving questions for the parent."""
    contract_text = (REPO / "prompts" / "contract-mcp.md").read_text()
    assert "Delegating subagents" in contract_text
    assert "delegate" in contract_text
    assert "alert" in contract_text.lower()

    _setup_sdk_with_agy(sdk, monkeypatch)
    no_default_edges(sdk)
    caller, caller_sid = sdk_new(sdk, name="caller")
    peer, peer_sid = sdk_new(sdk, name="peer")
    edge(sdk, caller, peer)
    edge(sdk, peer, caller)
    wait_inbox(sdk, caller_sid, 1)  # graph alert
    wait_inbox(sdk, peer_sid, 1)  # graph alert

    caller_fid = stable_id(sdk, caller)
    tools = connect(sdk, caller)

    # 1. whoami & tell act as caller
    r_who = tools.call("delegate", prompt="[mcp_call:whoami]", wait_seconds=15)
    assert r_who["status"] == "done"
    acp_sid = _delegate_acp_sid(sdk, caller_fid, r_who["id"])
    mcp_res = json.loads((acp_dir(sdk, acp_sid) / "mcp_result.json").read_text())
    whoami_payload = json.loads(mcp_res["call"]["result"]["content"][0]["text"])
    assert whoami_payload["name"] == caller

    meta = json.loads((acp_dir(sdk, acp_sid) / "meta.json").read_text())
    sys_append = meta["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert f"You are a delegate of {caller}; your final answer goes back to it." in sys_append
    assert "whoami()" in sys_append

    tell_args = json.dumps({"to": peer, "text": "hello from delegate", "require_ack": True})
    r_tell = tools.call("delegate", prompt=f"[mcp_call:tell] [mcp_args_json:{tell_args}[/mcp_args]", wait_seconds=15)
    assert r_tell["status"] == "done"
    assert wait_for(
        lambda: any(
            f'<flotilla-peer from="{caller}"' in str(m) and "hello from delegate" in str(m)
            for m in inbox(sdk, peer_sid)
        ),
        10,
        0.1,
    ), inbox(sdk, peer_sid)

    # A rejected delegate question must leave no card or delivery.
    ask_args = {"question": "Which port?", "options": ["80", "443"]}
    r_ask = tools.call(
        "delegate", prompt=f"[mcp_call:ask_user] [mcp_args_json:{json.dumps(ask_args)}[/mcp_args]", wait_seconds=15
    )
    assert r_ask["status"] == "done"
    ask_acp_sid = _delegate_acp_sid(sdk, caller_fid, r_ask["id"])
    result = json.loads((acp_dir(sdk, ask_acp_sid) / "mcp_result.json").read_text())["call"]["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"] == ASK_USER_REFUSAL
    assert sdk.get_json(f"/api/user-questions?session={caller}") == []
    chat = sdk.get_json(f"/api/sessions/{caller}/subagents/{r_ask['id']}/chat")
    # Unlinked tool calls have a null question ID and stay in the tool group.
    assert all((item.get("user_question") or {}).get("id") is None for item in chat["items"])
    assert events_of(sdk, "user_question") == []
    assert events_of(sdk, "user_answer") == []

    tools.call("ask_user", **ask_args)
    [question] = sdk.get_json(f"/api/user-questions?session={caller}")
    assert (question["question"], question["session_id"], question["session"]) == ("Which port?", caller_fid, caller)
    qid = question["id"]

    # Answering goes to caller, not delegate
    st_ans, body_ans = post(sdk, f"/api/user-questions/{qid}/answer", {"answer": "443"})
    assert st_ans == 200, body_ans
    assert wait_for(lambda: any("Which port?" in str(m) and "443" in str(m) for m in inbox(sdk, caller_sid)), 10, 0.1)

    # Peer message to caller arrives at caller, not delegate
    peer_tools = connect(sdk, peer)
    peer_tools.call("tell", to=caller, text="only for caller", require_ack=True)
    assert wait_for(
        lambda: any("only for caller" in str(m) for m in inbox(sdk, caller_sid)),
        10,
        0.1,
    )
    assert len(acp_requests(sdk, ask_acp_sid, "session/prompt")) == 1


# ---- D1 & D4: Resume via session/load & delegate_stop


@needs_screen
def test_d1_d4_delegate_send_resumes_via_session_load_across_restart_and_suppresses_replay(sdk, monkeypatch):
    """D7/D1/D4: delegate_send continues conversation on same runner and resumes via session/load across serve/runner restart, suppressing replayed updates and re-applying mode and model."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1 = tools.call("delegate", prompt="turn 1", model="gemini-2.5-flash", access="edit", wait_seconds=15)
    assert r1["id"] == "d1" and r1["status"] == "done"
    acp_sid = _delegate_acp_sid(sdk, fid, "d1")
    assert json.loads(_delegate_meta_path(sdk, fid, "d1").read_text()) == {
        "agent": "antigravity",
        "native_session_id": acp_sid,
        "acp_session_id": acp_sid,
        "model": "gemini-2.5-flash",
        "effort": None,
        "codebase_memory": False,
        "access": "edit",
        "cwd": json.loads(_delegate_meta_path(sdk, fid, "d1").read_text())["cwd"],
        "turns": 1,
    }

    # Same-runner follow-up
    r2 = tools.call("delegate_send", id="d1", text="turn 2", wait_seconds=15)
    assert r2["status"] == "done" and "ack: turn 2" in r2["answer"]

    # Restart serve and session runner, configure load_replay
    assert post(sdk, f"/api/sessions/{n}/stop", timeout=30)[0] == 200
    assert sdk.wait_session(n, {"running": False}, timeout=15)["running"] is False
    assert sdk.stop_server() == 0
    start(sdk)
    assert cli(sdk, "resume", n, timeout=30).returncode == 0
    sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
    tools = connect(sdk, n)

    acp_config(
        sdk,
        load_replay=[
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "REPLAYED_OLD_CHUNK"}}
        ],
    )
    r3 = tools.call("delegate_send", id="d1", text="turn 3", wait_seconds=15)
    assert r3["status"] == "done" and "ack: turn 3" in r3["answer"]
    assert "REPLAYED_OLD_CHUNK" not in r3["answer"]

    load_calls = acp_load_calls(sdk)
    assert any(c["sessionId"] == acp_sid for c in load_calls), load_calls
    assert acp_mode(sdk, acp_sid) == "accept-edits"
    set_modes = [r["params"]["modeId"] for r in acp_requests(sdk, acp_sid, "session/set_mode")]
    assert set_modes[-1] == "accept-edits"
    set_models = [r["params"]["modelId"] for r in acp_requests(sdk, acp_sid, "session/set_model")]
    assert set_models[-1] == "gemini-2.5-flash"

    transcript_text = _delegate_transcript(sdk, fid, "d1").read_text()
    assert "REPLAYED_OLD_CHUNK" not in transcript_text
    assert "turn 3" in transcript_text
    listed = {d["id"]: d for d in tools.call("delegates", all=True)}
    assert listed["d1"]["turns"] == 3


@needs_screen
def test_d1_delegate_stop_cancels_and_alerts(sdk, monkeypatch):
    """D1: delegate_stop cancels a running delegate turn, ends with status 'stopped', and delivers delegate alert."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1 = tools.call("delegate", prompt="long [hold]")
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    stopped = tools.call("delegate_stop", id="d1")
    assert stopped["id"] == "d1" and stopped["status"] == "stopped"
    assert wait_for(lambda: acp_requests(sdk, acp_sid, "session/cancel"), 10, 0.05)

    res = tools.call("delegate_result", id="d1")
    assert res["status"] == "stopped"
    assert wait_for(lambda: any('status="stopped"' in a for a in _delegate_alerts(sdk, sid, "d1")), 10, 0.1)


# ---- D4: Runtime access enforcement (read, edit, full)


@needs_screen
def test_d4_read_mode_allowlist_and_cancel_on_write(sdk, monkeypatch):
    """D4: read mode runs without --dangerously-skip-permissions in plan mode, allows mcp_flotilla_* and allowlisted commands, denies other commands, and cancels with exact error on write_file."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)

    # Allowed MCP + allowlisted command
    r_ok = tools.call("delegate", prompt="[perm_mcp:whoami]", access="read", wait_seconds=15)
    assert r_ok["status"] == "done" and "allowed" in r_ok["answer"]
    acp_sid1 = _delegate_acp_sid(sdk, fid, r_ok["id"])
    assert "--dangerously-skip-permissions" not in json.loads((acp_dir(sdk, acp_sid1) / "argv.json").read_text())
    assert acp_mode(sdk, acp_sid1) == "plan"
    meta1 = json.loads((acp_dir(sdk, acp_sid1) / "meta.json").read_text())
    assert "read" in meta1["_meta"]["antigravity"]["systemPrompt"]["append"].lower()
    assert acp_perm_replies(sdk, acp_sid1)[-1]["optionId"] == "allow"

    r_git = tools.call("delegate", prompt="[perm_cmd:git status]", access="read", wait_seconds=15)
    assert r_git["status"] == "done" and "allowed" in r_git["answer"]

    # Disallowed command -> denied
    r_deny = tools.call("delegate", prompt="[perm_cmd:rm -rf /tmp/x]", access="read", wait_seconds=15)
    assert "denied" in r_deny["answer"]
    acp_sid_deny = _delegate_acp_sid(sdk, fid, r_deny["id"])
    assert acp_perm_replies(sdk, acp_sid_deny)[-1]["optionId"] == "deny"

    # Write tool_call in read mode -> immediate session/cancel + failed with exact error
    bad_path = str(sdk.base / "evil.py")
    r_write = tools.call("delegate", prompt=f"[write_file:{bad_path}]", access="read", wait_seconds=15)
    assert r_write["status"] == "failed"
    assert r_write["error"] == f"tried to write {bad_path} in read mode"
    acp_sid_w = _delegate_acp_sid(sdk, fid, r_write["id"])
    assert acp_requests(sdk, acp_sid_w, "session/cancel")
    assert wait_for(lambda: any('status="failed"' in a for a in _delegate_alerts(sdk, sid, r_write["id"])), 10, 0.1)


@needs_screen
def test_d4_edit_mode_denylist_and_outside_write_cancel(sdk, monkeypatch):
    """D4: edit mode runs without --dangerously-skip-permissions in accept-edits mode, allows normal commands and in-workspace writes, denies denylisted commands, and cancels with exact error on write outside cwd/add_dirs."""
    n, sid, fid, tools = _caller(sdk, monkeypatch)
    work = sdk.base / "edit_work"
    work.mkdir()

    r_ok = tools.call("delegate", prompt="[perm_cmd:pytest -q]", access="edit", cwd=str(work), wait_seconds=15)
    assert r_ok["status"] == "done" and "allowed" in r_ok["answer"]
    acp_sid1 = _delegate_acp_sid(sdk, fid, r_ok["id"])
    assert "--dangerously-skip-permissions" not in json.loads((acp_dir(sdk, acp_sid1) / "argv.json").read_text())
    assert acp_mode(sdk, acp_sid1) == "accept-edits"
    assert acp_perm_replies(sdk, acp_sid1)[-1]["optionId"] == "allow"

    r_deny = tools.call(
        "delegate", prompt="[perm_cmd:git push origin main]", access="edit", cwd=str(work), wait_seconds=15
    )
    assert "denied" in r_deny["answer"]
    assert acp_perm_replies(sdk, _delegate_acp_sid(sdk, fid, r_deny["id"]))[-1]["optionId"] == "deny"

    inside = str(work / "ok.py")
    r_in = tools.call("delegate", prompt=f"[write_file:{inside}]", access="edit", cwd=str(work), wait_seconds=15)
    assert r_in["status"] == "done" and f"wrote: {inside}" in r_in["answer"]

    outside = str(sdk.base / "outside_dir" / "bad.py")
    r_out = tools.call("delegate", prompt=f"[write_outside:{outside}]", access="edit", cwd=str(work), wait_seconds=15)
    assert r_out["status"] == "failed"
    assert r_out["error"] == f"tried to write {outside} outside workspace"
    assert acp_requests(sdk, _delegate_acp_sid(sdk, fid, r_out["id"]), "session/cancel")


@needs_screen
def test_d4_full_mode_allows_outside_write_and_denies_unexpected_permission(sdk, monkeypatch):
    """D4: full mode runs with --dangerously-skip-permissions and default mode, allows outside writes, and denies unexpected session/request_permission."""
    n, _, fid, tools = _caller(sdk, monkeypatch)

    outside = str(sdk.base / "outside_full" / "ok.py")
    r1 = tools.call("delegate", prompt=f"[write_outside:{outside}]", access="full", wait_seconds=15)
    assert r1["status"] == "done" and f"wrote: {outside}" in r1["answer"]
    acp_sid1 = _delegate_acp_sid(sdk, fid, r1["id"])
    assert "--dangerously-skip-permissions" in json.loads((acp_dir(sdk, acp_sid1) / "argv.json").read_text())
    assert acp_mode(sdk, acp_sid1) == "default"

    r2 = tools.call("delegate", prompt="[perm_cmd:git push --force]", access="full", wait_seconds=15)
    assert "denied" in r2["answer"]
    assert acp_perm_replies(sdk, _delegate_acp_sid(sdk, fid, r2["id"]))[-1]["optionId"] == "deny"


# ---- D1: Limits removed & Timeout


def test_d1_delegate_limits_symbols_removed():
    """D1: flotilla.coordination.delegates removes max_per_session/max_board and flotilla.control removes check_delegate_limits."""
    from flotilla import control

    mod = _delegates()
    assert not hasattr(mod, "max_per_session")
    assert not hasattr(mod, "max_board")
    assert not hasattr(control, "check_delegate_limits")


@needs_screen
def test_d1_no_per_session_or_board_delegate_limits(sdk, monkeypatch):
    """D1: starting 4+ concurrent delegates on one session and 7+ across the board succeeds without limit refusals, even if legacy env vars are set."""
    _setup_sdk_with_agy(
        sdk,
        monkeypatch,
        FLOTILLA_DELEGATE_MAX_PER_SESSION="2",
        FLOTILLA_DELEGATE_MAX_BOARD="3",
    )
    a, _ = sdk_new(sdk, name="sess_a")
    b, _ = sdk_new(sdk, name="sess_b")
    ta, tb = connect(sdk, a), connect(sdk, b)

    a_runs = [ta.call("delegate", prompt=f"a{i} [hold]") for i in range(1, 5)]
    assert len(a_runs) == 4
    assert all(r["status"] == "running" for r in a_runs), a_runs

    b_runs = [tb.call("delegate", prompt=f"b{i} [hold]") for i in range(1, 4)]
    assert len(b_runs) == 3
    assert all(r["status"] == "running" for r in b_runs), b_runs

    for r in a_runs:
        ta.call("delegate_stop", id=r["id"])
    for r in b_runs:
        tb.call("delegate_stop", id=r["id"])


@needs_screen
def test_d5_turn_timeout_cancels_and_reports_timeout(sdk, monkeypatch):
    """D5/D6: when a delegate turn exceeds its timeout (FLOTILLA_DELEGATE_DEFAULT_TIMEOUT), it is cancelled, ends with status 'timeout', logs delegate_end, and alerts the caller."""
    n, sid, fid, tools = _caller(sdk, monkeypatch, FLOTILLA_DELEGATE_DEFAULT_TIMEOUT="1")

    r1 = tools.call("delegate", prompt="hang [hold]")
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    assert wait_for(lambda: tools.call("delegate_result", id=r1["id"])["status"] == "timeout", 15, 0.2)
    assert acp_requests(sdk, acp_sid, "session/cancel")
    end_evs = [e for e in events_of(sdk, "delegate_end") if e.get("id") == r1["id"]]
    assert len(end_evs) == 1 and end_evs[0]["status"] == "timeout", end_evs
    assert wait_for(lambda: any('status="timeout"' in a for a in _delegate_alerts(sdk, sid, r1["id"])), 10, 0.1)


# ---- D6 & D7: Settings, overrides, replay, truncation, refusals


@needs_screen
def test_d6_prompt_and_answer_head_truncation_in_events(sdk, monkeypatch):
    """D5/D6: delegate_start, delegate_send, and delegate_end events truncate prompt_head and answer_head to 300 characters."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)

    long_prompt = "P" * 450
    r1 = tools.call("delegate", prompt=long_prompt, wait_seconds=15)
    assert r1["status"] == "done"

    long_followup = "F" * 450
    r2 = tools.call("delegate_send", id=r1["id"], text=long_followup, wait_seconds=15)
    assert r2["status"] == "done"

    starts = [e for e in events_of(sdk, "delegate_start") if e["id"] == r1["id"]]
    sends = [e for e in events_of(sdk, "delegate_send") if e["id"] == r1["id"]]
    ends = [e for e in events_of(sdk, "delegate_end") if e["id"] == r1["id"]]
    assert len(starts) == 1 and len(starts[0]["prompt_head"]) <= 300
    assert len(sends) == 1 and len(sends[0]["prompt_head"]) <= 300
    assert len(ends) == 2 and all(len(e["answer_head"]) <= 300 for e in ends)


@needs_screen
def test_d7_settings_api_override_replay_and_refusals(sdk, monkeypatch):
    """D7/Interface: GET/POST /api/settings and /api/sessions/{n}/delegate-settings manage delegate_agy, validate 422/404, replay across rename/restart/?at=, refuse delegate & delegate_send with exact text while keeping delegates/delegate_result/delegate_stop and running delegates working."""
    n, _, fid, tools = _caller(sdk, monkeypatch)

    # Default True
    assert sdk.get_json("/api/settings")["delegate_agy"] is True
    assert sdk.board()["sessions"][n]["delegate_agy"] is None

    # Invalid board settings -> 422
    for bad in (1, 0, "true", None, []):
        assert post(sdk, "/api/settings", {"delegate_agy": bad})[0] == 422

    # Start a completed delegate and a running delegate before turning off
    done_run = tools.call("delegate", prompt="before off", wait_seconds=15)
    running_run = tools.call("delegate", prompt="stays running [hold]")

    # Turn off board setting; partial update preserves it
    st, body = post(sdk, "/api/settings", {"delegate_agy": False})
    assert st == 200 and body["delegate_agy"] is False
    st2, body2 = post(sdk, "/api/settings", {"auto_reload": True})
    assert st2 == 200 and body2["delegate_agy"] is False and body2["auto_reload"] is True

    # delegate & delegate_send refused with exact message
    exact_refusal = "delegating is off for this session (board Settings)"
    assert refusal(tools.call, "delegate", prompt="blocked") == exact_refusal
    assert refusal(tools.call, "delegate_send", id=done_run["id"], text="blocked") == exact_refusal

    # Running delegate still runs; delegates, delegate_result, delegate_stop still work
    assert len(tools.call("delegates")) == 2
    assert tools.call("delegate_result", id=done_run["id"])["status"] == "done"
    assert tools.call("delegate_result", id=running_run["id"])["status"] == "running"
    assert tools.call("delegate_stop", id=running_run["id"])["status"] == "stopped"

    # Per-session override validation & 404
    assert post(sdk, "/api/sessions/nobody/delegate-settings", {"delegate_agy": True})[0] == 404
    for bad_body in ({}, {"delegate_agy": 1}, {"delegate_agy": "false"}):
        assert post(sdk, f"/api/sessions/{n}/delegate-settings", bad_body)[0] == 422

    # Override True re-enables for this session even when board is False
    st_ov, body_ov = post(sdk, f"/api/sessions/{n}/delegate-settings", {"delegate_agy": True})
    assert (st_ov, body_ov) == (200, {"delegate_agy": True})
    assert sdk.board()["sessions"][n]["delegate_agy"] is True
    assert tools.call("delegate_send", id=done_run["id"], text="allowed now", wait_seconds=15)["status"] == "done"

    # Override False blocks even when board is True
    assert post(sdk, "/api/settings", {"delegate_agy": True})[0] == 200
    assert post(sdk, f"/api/sessions/{n}/delegate-settings", {"delegate_agy": False}) == (200, {"delegate_agy": False})
    assert refusal(tools.call, "delegate", prompt="blocked by override") == exact_refusal

    # Rename and restart serve
    assert cli(sdk, "rename", n, "caller_renamed").returncode == 0
    assert sdk.stop_server() == 0
    start(sdk)
    assert sdk.get_json("/api/settings")["delegate_agy"] is True
    assert sdk.board()["sessions"]["caller_renamed"]["delegate_agy"] is False
    assert [strip_ts(e) for e in events_of(sdk, "session_delegate_settings")] == [
        {"type": "session_delegate_settings", "session": fid, "delegate_agy": True},
        {"type": "session_delegate_settings", "session": fid, "delegate_agy": False},
    ]


# ---- D3: Board views (/subagents, /chat, /send, /stop, /doing, /usage, turn line, /starred, /usage-left)


@needs_screen
def test_d3_board_subagents_chat_doing_usage_turn_line_and_starred(sdk, monkeypatch):
    """D3/Interface: delegate appears on /subagents (with kind/agent/model/access/status), /subagents/{id}/chat, /subagents/{id}/send, /subagents/{id}/stop, /doing, /usage, main chat turn line (subagents/subagents_cost_usd/turn_updates), and /api/starred."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, sid = sdk_new(sdk, "--model", "claude-opus-5-5", name="caller")
    stable_id(sdk, n)
    tools = connect(sdk, n)

    # Empty subagents initially
    st_init, _, body_init = sdk.http(f"/api/sessions/{n}/subagents")
    assert (st_init, json.loads(body_init)) == (200, [])

    # Trigger a Claude turn that calls delegate (record tool_use in main transcript so turn line links it)
    from board_fixtures import assistant, text, tool_use, usage
    from ctl_fixtures import now_ts
    from sdk_fixtures import fake_op

    t_start = now_ts()
    r1 = tools.call(
        "delegate", prompt="run [tool_then_text] [usage]", model="claude-opus-4-6", access="edit", wait_seconds=15
    )
    assert r1["status"] == "done"
    d1_cost = cost(
        "claude-opus-4-6", {"input": 120, "output": 45, "cache_write_5m": 10, "cache_write_1h": 0, "cache_read": 30}
    )
    assert r1["cost_usd"] == pytest.approx(d1_cost)
    t_after = now_ts()

    # Append matching main-chat turn records containing a delegate tool call and closing prompt
    fake_op(
        sdk,
        sid,
        {
            "op": "append",
            "records": [
                {"type": "user", "timestamp": t_start, "message": {"role": "user", "content": "delegate this"}},
                assistant(
                    t_start,
                    "m1",
                    [tool_use("tu_del_1", "mcp__flotilla__delegate", {"prompt": "run [tool_then_text] [usage]"})],
                    usage(10, 20, 0, 0),
                ),
                {
                    "type": "user",
                    "timestamp": t_after,
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tu_del_1", "content": json.dumps(r1)}],
                    },
                },
                assistant(t_after, "m2", [text("finished delegating")], usage(10, 20, 0, 0)),
                {"type": "user", "timestamp": t_after, "message": {"role": "user", "content": "next"}},
            ],
        },
    )

    # /subagents lists d1 with expected delegate metadata
    row = wait_for(lambda: _subagent_row(sdk, n, "d1"), 10, 0.2)
    assert row is not None
    assert row["kind"] == "delegate"
    assert row["agent"] == "antigravity"
    assert row["model"] == "claude-opus-4-6"
    assert row["access"] == "edit"
    assert row["status"] == "done"
    assert row["state"] == "finished"
    assert row["cost_usd"] == pytest.approx(d1_cost)

    # /subagents/d1/chat has user, tool, assistant, and turn items
    sub_chat = sdk.get_json(f"/api/sessions/{n}/subagents/d1/chat?limit=1000")
    kinds = [i["kind"] for i in sub_chat["items"]]
    assert "user" in kinds and "tool" in kinds and "assistant" in kinds and "turn" in kinds, kinds

    # /usage includes d1 under subagents and adds cost to total
    usage_body = sdk.get_json(f"/api/sessions/{n}/usage")
    sub_usages = {s["id"]: s for s in usage_body["subagents"]}
    assert "d1" in sub_usages, usage_body
    assert sub_usages["d1"]["cost_usd"] == pytest.approx(d1_cost)
    assert usage_body["total"]["cost_usd"] >= d1_cost

    # Main chat turn line includes subagents & subagents_cost_usd & turn_updates
    assert wait_for(
        lambda: any(
            i.get("kind") == "turn" and i.get("subagents") == 1
            for i in sdk.get_json(f"/api/sessions/{n}/chat?limit=1000")["items"]
        ),
        10,
        0.2,
    ), sdk.get_json(f"/api/sessions/{n}/chat?limit=1000")
    main_chat = sdk.get_json(f"/api/sessions/{n}/chat?limit=1000")
    del_turn = next(i for i in main_chat["items"] if i.get("kind") == "turn" and i.get("subagents") == 1)
    assert del_turn["subagents_cost_usd"] == pytest.approx(d1_cost)
    assert any(u.get("subagents") == 1 for u in main_chat["turn_updates"]), main_chat["turn_updates"]

    # Overview /api/starred includes delegate cost
    starred = sdk.get_json("/api/starred")
    card = next(c for c in starred["cards"] if c["name"] == n)
    assert card["cost_today_usd"] >= d1_cost

    # POST /subagents/d1/send resumes ended delegate via API
    st_send, send_body = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "api followup"})
    assert st_send == 200, send_body
    assert wait_for(
        lambda: any(
            i.get("kind") == "assistant" and "ack: api followup" in i.get("text", "")
            for i in sdk.get_json(f"/api/sessions/{n}/subagents/d1/chat?limit=1000")["items"]
        ),
        15,
        0.2,
    )

    # Running delegate appears in /doing, /api/starred card['subagents'], and stops via POST .../stop
    r2 = tools.call("delegate", prompt="live work [hold]", model="claude-opus-4-6", access="read")
    assert wait_for(
        lambda: any(s["id"] == r2["id"] for s in sdk.get_json(f"/api/sessions/{n}/doing")["subagents"]), 10, 0.2
    )
    assert wait_for(
        lambda: any(
            s["id"] == r2["id"]
            for s in next(c for c in sdk.get_json("/api/starred")["cards"] if c["name"] == n)["subagents"]
        ),
        10,
        0.2,
    )
    assert post(sdk, f"/api/sessions/{n}/subagents/{r2['id']}/stop")[0] == 200
    assert wait_for(lambda: (_subagent_row(sdk, n, r2["id"]) or {}).get("status") == "stopped", 10, 0.2)
    assert wait_for(
        lambda: not any(s["id"] == r2["id"] for s in sdk.get_json(f"/api/sessions/{n}/doing")["subagents"]),
        10,
        0.2,
    )


@needs_screen
def test_d3_non_claude_callers_antigravity_and_codex_can_delegate(sdk, monkeypatch):
    """D1/D3/D8: Antigravity and Codex SDK sessions expose /subagents, offer delegate tools via flotilla mcp-tools, and show delegates on /subagents and /doing."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    install_codex_fake(sdk)
    _setup_sdk_with_agy(sdk, monkeypatch)

    agy_name, agy_sid = sdk_new(sdk, "--driver", "antigravity", name="agy_c")
    codex_name, _ = sdk_new(sdk, "--driver", "codex", name="codex_c")

    for sess_name in (agy_name, codex_name):
        st_sub, _, body_sub = sdk.http(f"/api/sessions/{sess_name}/subagents")
        assert (st_sub, json.loads(body_sub)) == (200, [])

        proc = subprocess.Popen(
            [sys.executable, "-m", "flotilla", "mcp-tools", "--role", "worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=str(REPO),
            env=sdk.env(FLOTILLA_ID=stable_id(sdk, sess_name), FLOTILLA_NAME=sess_name),
        )
        sdk.procs.append(proc)
        raw = RawStdio(proc)
        try:
            init = raw.request(
                1,
                "initialize",
                {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            )
            assert "result" in init
            raw.notify("notifications/initialized")
            listed = raw.request(2, "tools/list", {})
            tool_names = {t["name"] for t in listed["result"]["tools"]}
            assert {"delegate", "delegate_result", "delegate_send", "delegate_stop", "delegates"} <= tool_names

            call_res = raw.request(
                3, "tools/call", {"name": "delegate", "arguments": {"prompt": f"from {sess_name} [hold]"}}
            )
            assert not call_res["result"].get("isError"), call_res
            d_obj = json.loads(call_res["result"]["content"][0]["text"])
            assert d_obj["status"] == "running"
            run_id = d_obj["id"]

            assert wait_for(lambda: (_subagent_row(sdk, sess_name, run_id) or {}).get("status") == "running", 10, 0.2)
            assert wait_for(
                lambda: any(s["id"] == run_id for s in sdk.get_json(f"/api/sessions/{sess_name}/doing")["subagents"]),
                10,
                0.2,
            )

            stop_res = raw.request(4, "tools/call", {"name": "delegate_stop", "arguments": {"id": run_id}})
            assert not stop_res["result"].get("isError"), stop_res
            assert wait_for(lambda: (_subagent_row(sdk, sess_name, run_id) or {}).get("status") == "stopped", 10, 0.2)
        finally:
            proc.stdin.close()
            proc.wait(10)


@needs_screen
def test_d3_delegate_agy_quota_updates_board_usage_left(sdk, monkeypatch):
    """D3: agy quota events (agy_gemini_5h, agy_gemini_weekly, agy_individual_quota) from a delegate update /api/usage-left."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)

    acp_config(
        sdk,
        usage_response={
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {"id": "gemini-5h", "remaining_fraction": 0.4, "reset_time": "2027-12-08T12:00:00Z"},
                                {
                                    "id": "gemini-weekly",
                                    "remaining_fraction": 0.7,
                                    "reset_time": "2027-12-14T12:00:00Z",
                                },
                            ],
                        }
                    ]
                },
            },
        },
    )
    r1 = tools.call("delegate", prompt="check quota", wait_seconds=15)
    assert r1["status"] == "done"
    assert wait_for(
        lambda: (
            {"agy_gemini_5h", "agy_gemini_weekly"} <= {l["type"] for l in sdk.get_json("/api/usage-left")["limits"]}
        ),
        15,
        0.2,
    ), sdk.get_json("/api/usage-left")

    acp_config(
        sdk,
        prompt_result_error="Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h.",
    )
    r2 = tools.call("delegate", prompt="hit individual quota", wait_seconds=15)
    assert r2["status"] == "failed"
    assert wait_for(
        lambda: any(
            l["type"] == "agy_individual_quota" and l["status"] == "rejected"
            for l in sdk.get_json("/api/usage-left")["limits"]
        ),
        10,
        0.2,
    ), sdk.get_json("/api/usage-left")


# ---- D5: Reload, auto-reload, and stop integration


@needs_screen
def test_d5_running_delegate_blocks_auto_reload_and_manual_reload_and_stops_on_interrupt_or_stop(sdk, monkeypatch):
    """D5: running delegates count as reload_work, block auto-reload until done, fail manual reload without interrupt naming 'stops N running delegate(s)', and stop cleanly on reload(interrupt=True) or session stop."""
    FIRST = "1" * 40
    SECOND = "2" * 40
    install_acp_fake(sdk)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    head_file = install_code_git(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})
    start(sdk, **FAST_AUTO_RELOAD_ENV)

    n, sid = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)
    old_runner = runner_pid(sdk, sid)
    tools = connect(sdk, n)

    # Make session stale with auto_reload On
    head_file.write_text(SECOND)
    sdk.stop_server()
    start(sdk, **FAST_AUTO_RELOAD_ENV)
    sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)

    d1 = tools.call("delegate", prompt="d1 [hold]")
    d2 = tools.call("delegate", prompt="d2 [hold]")
    acp_sid1 = _delegate_acp_sid(sdk, fid, d1["id"])
    acp_sid2 = _delegate_acp_sid(sdk, fid, d2["id"])
    pid1 = int((acp_dir(sdk, acp_sid1) / "pid").read_text())
    pid2 = int((acp_dir(sdk, acp_sid2) / "pid").read_text())

    # Subscribe reports reload_work >= 2
    conn = RunnerConn(runner_sock(sdk, sid))
    try:
        sub = conn.request({"op": "subscribe"})
        assert sub["ok"] is True and sub["reload_work"] >= 2, sub
    finally:
        conn.close()

    # Auto-reload stays blocked while delegates run
    assert post(sdk, "/api/settings", {"auto_reload": True})[0] == 200
    quiet(10)
    assert runner_pid(sdk, sid) == old_runner
    assert [e for e in events_of(sdk, "session_auto_reload") if e.get("session") == fid] == []

    # Manual reload without interrupt fails naming 2 running delegates
    st2, body2 = post(sdk, f"/api/sessions/{n}/reload", {"interrupt": False})
    assert st2 == 409 and re.search(r"stops 2 running delegates?", body2.get("detail", "")), (st2, body2)

    # Stop one -> fails naming 1 running delegate
    assert tools.call("delegate_stop", id=d1["id"])["status"] == "stopped"
    st1, body1 = post(sdk, f"/api/sessions/{n}/reload", {"interrupt": False})
    assert st1 == 409 and re.search(r"stops 1 running delegate\b", body1.get("detail", "")), (st1, body1)

    # Stop d2 -> with no running delegates left, auto-reload fires
    assert tools.call("delegate_stop", id=d2["id"])["status"] == "stopped"
    assert wait_for(lambda: not Path(f"/proc/{pid1}").exists() and not Path(f"/proc/{pid2}").exists(), 10, 0.1)
    assert wait_for(
        lambda: len([e for e in events_of(sdk, "session_auto_reload") if e.get("session") == fid]) == 1,
        25,
        0.2,
    )
    assert runner_pid(sdk, sid) != old_runner
    assert post(sdk, "/api/settings", {"auto_reload": False})[0] == 200

    # Manual reload with interrupt=True stops a running delegate cleanly and reloads
    tools = connect(sdk, n)
    d3 = tools.call("delegate", prompt="d3 [hold]")
    acp_sid3 = _delegate_acp_sid(sdk, fid, d3["id"])
    pid3 = int((acp_dir(sdk, acp_sid3) / "pid").read_text())
    runner_before_int = runner_pid(sdk, sid)
    st_ok, body_ok = post(sdk, f"/api/sessions/{n}/reload", {"interrupt": True}, timeout=30)
    assert st_ok == 200, body_ok
    assert wait_for(lambda: not Path(f"/proc/{pid3}").exists(), 10, 0.1)
    assert runner_pid(sdk, sid) != runner_before_int

    # Session stop stops a running delegate cleanly
    tools = connect(sdk, n)
    d4 = tools.call("delegate", prompt="d4 [hold]")
    acp_sid4 = _delegate_acp_sid(sdk, fid, d4["id"])
    pid4 = int((acp_dir(sdk, acp_sid4) / "pid").read_text())
    assert post(sdk, f"/api/sessions/{n}/stop", timeout=30)[0] == 200
    assert sdk.wait_session(n, {"running": False}, timeout=15)["running"] is False
    assert wait_for(lambda: not Path(f"/proc/{pid4}").exists(), 10, 0.1)


@needs_screen
def test_d1_tool_use_turn_preserves_pre_tool_text_and_second_prompt_replaces_answer(sdk, monkeypatch):
    """D1: a tool-use turn (assistant text -> tool_use -> tool_result -> final assistant text) returns the full answer across tool calls, and a second prompt replaces turn 1's answer."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, sid = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)

    r1 = tools.call("delegate", prompt="[tool_then_text]", wait_seconds=15)
    assert r1["status"] == "done"
    assert "before" in r1["answer"] and "after" in r1["answer"], r1["answer"]
    assert r1["answer"].index("before") < r1["answer"].index("after"), r1["answer"]
    res1 = tools.call("delegate_result", id=r1["id"])
    assert res1["answer"] == r1["answer"]

    assert wait_for(lambda: _delegate_alerts(sdk, sid, r1["id"]), 10, 0.1)
    alert1 = _delegate_alerts(sdk, sid, r1["id"])[0]
    assert "before" in alert1 and "after" in alert1, alert1

    r2 = tools.call("delegate_send", id=r1["id"], text="second turn", wait_seconds=15)
    assert r2["status"] == "done"
    assert "ack: second turn" in r2["answer"], r2["answer"]
    assert "before" not in r2["answer"] and "after" not in r2["answer"], r2["answer"]

    res2 = tools.call("delegate_result", id=r1["id"])
    assert res2["answer"] == r2["answer"]
    assert wait_for(lambda: len(_delegate_alerts(sdk, sid, r1["id"])) == 2, 10, 0.1)
    alert2 = _delegate_alerts(sdk, sid, r1["id"])[1]
    assert "ack: second turn" in alert2 and "before" not in alert2 and "after" not in alert2, alert2


@needs_screen
def test_d4_edit_mode_detects_violation_from_followup_tool_call_update_locations(sdk, monkeypatch):
    """D4: edit mode cancels and fails when an initial write_file/edit tool_call omits paths and a follow-up tool_call_update carries out-of-workspace locations without repeating name/kind."""

    n, sid, fid, tools = _caller(sdk, monkeypatch)
    work = sdk.base / "edit_work"
    work.mkdir()

    for idx, tool_name in enumerate(("write_file", "edit_file"), start=1):
        outside = str(sdk.base / "outside_dir" / f"late_{idx}.py")
        r = tools.call("delegate", prompt=f"late path {idx} [hold]", access="edit", cwd=str(work))
        assert r["status"] == "running"
        acp_sid = _delegate_acp_sid(sdk, fid, r["id"])
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

        acp_op(
            sdk,
            acp_sid,
            {
                "op": "emit",
                "notifications": [
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc-late-{idx}",
                        "name": tool_name,
                        "title": f"Edit {idx}",
                        "kind": "edit",
                        "status": "in_progress",
                        "rawInput": {},
                    },
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": f"tc-late-{idx}",
                        "status": "in_progress",
                        "locations": [{"path": outside}],
                    },
                ],
            },
        )

        assert wait_for(lambda: tools.call("delegate_result", id=r["id"])["status"] == "failed", 10, 0.1)
        res = tools.call("delegate_result", id=r["id"])
        assert res["error"] == f"tried to write {outside} outside workspace"
        assert acp_requests(sdk, acp_sid, "session/cancel")
        assert wait_for(lambda: any('status="failed"' in a for a in _delegate_alerts(sdk, sid, r["id"])), 10, 0.1)


@needs_screen
def test_d1_d6_multiturn_duration_and_files_changed_preserved_across_turns_and_stop(sdk, monkeypatch):
    """D1/D6: duration accumulates and files_changed is preserved across multi-turn delegate_send and when a running delegate is stopped."""

    n, sid, fid, tools = _caller(sdk, monkeypatch)
    work = sdk.base / "edit_work"
    work.mkdir()
    file_a = str(work / "a.py")

    acp_config(sdk, write_wait=0.3)
    r1 = tools.call("delegate", prompt=f"[write_file:{file_a}]", access="edit", cwd=str(work), wait_seconds=15)
    assert r1["status"] == "done"
    d1 = r1["duration"]
    assert d1 >= 0.2
    assert "a.py" in r1["files_changed"]
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])

    r2 = tools.call("delegate_send", id=r1["id"], text="plain followup", wait_seconds=15)
    assert r2["status"] == "done"
    assert r2["duration"] >= d1
    assert "a.py" in r2["files_changed"]
    res2 = tools.call("delegate_result", id=r1["id"])
    assert res2["duration"] >= d1
    assert "a.py" in res2["files_changed"]

    r3 = tools.call("delegate_send", id=r1["id"], text="hold before stop [hold]")
    assert r3["status"] == "running"
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 3, 10, 0.05)

    stopped = tools.call("delegate_stop", id=r1["id"])
    assert stopped["status"] == "stopped"
    assert wait_for(lambda: any('status="stopped"' in a for a in _delegate_alerts(sdk, sid, r1["id"])), 10, 0.1)

    res3 = tools.call("delegate_result", id=r1["id"])
    assert res3["status"] == "stopped"
    assert res3["duration"] >= r2["duration"]
    assert "a.py" in res3["files_changed"]

    listed = {d["id"]: d for d in tools.call("delegates")}
    assert listed[r1["id"]]["status"] == "stopped"
    assert listed[r1["id"]]["duration"] >= r2["duration"]

    end_evs = [e for e in events_of(sdk, "delegate_end") if e["id"] == r1["id"]]
    assert len(end_evs) == 3, end_evs
    assert end_evs[-1]["status"] == "stopped"
    assert end_evs[-1]["duration"] >= r2["duration"]
    assert "a.py" in end_evs[-1]["files_changed"]


@needs_screen
def test_d1_d3_fast_async_turn_and_usage_without_main_transcript(sdk, monkeypatch):
    """D1/D3: a fast async delegate turn (wait_seconds=0) completes cleanly with alert delivery, and /api/sessions/{name}/usage adds subagent cost onto the priced caller session cost."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, sid = sdk_new(sdk, "--model", "claude-opus-4-6", name="caller")
    tools = connect(sdk, n)

    r1 = tools.call("delegate", prompt="quick [usage]", model="claude-opus-4-6")
    assert r1["id"] == "d1"
    assert r1["status"] in ("running", "done")

    assert wait_for(lambda: tools.call("delegate_result", id="d1")["status"] == "done", 15, 0.1)
    res = tools.call("delegate_result", id="d1")
    assert "ack: quick [usage]" in res["answer"]
    assert wait_for(lambda: len(_delegate_alerts(sdk, sid, "d1")) == 1, 10, 0.1)

    expected_cost = cost(
        "claude-opus-4-6",
        {"input": 120, "output": 45, "cache_write_5m": 10, "cache_write_1h": 0, "cache_read": 30},
    )
    assert wait_for(
        lambda: any(s["id"] == "d1" for s in sdk.get_json(f"/api/sessions/{n}/usage")["subagents"]),
        10,
        0.2,
    )
    usage_body = sdk.get_json(f"/api/sessions/{n}/usage")
    sub_usages = {s["id"]: s for s in usage_body["subagents"]}
    assert sub_usages["d1"]["cost_usd"] == pytest.approx(expected_cost)
    assert usage_body["session"]["cost_usd"] is not None
    assert usage_body["total"]["cost_usd"] == pytest.approx(usage_body["session"]["cost_usd"] + expected_cost)


def test_d3_server_merge_usage_with_part_missing_main_and_nonempty_subagents(tmp_path):
    """D3: Server.merge_usage merges 2 SessionTranscripts parts when the last part has main=None and non-empty subagents."""
    from board_fixtures import T0, fixture_f, subagent

    from flotilla.server import Config, Server
    from flotilla.lifecycle.transcripts import SessionTranscripts

    home = tmp_path / "home"
    home.mkdir()
    claude_home = tmp_path / "claude"
    proj = claude_home / "projects" / "x"
    proj.mkdir(parents=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir()
    server = Server(
        Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist)
    )
    server.log.append(
        {
            "ts": T0,
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-caller",
            "name": "caller",
            "screen": "flotilla_caller",
            "dir": str(tmp_path),
            "session_id": "s1",
        }
    )

    (proj / "s1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in fixture_f(T0, "s1")))
    (proj / "s_sub.jsonl").write_text("")
    (proj / "s_sub" / "subagents").mkdir(parents=True)
    (proj / "s_sub" / "subagents" / "agent-a1.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in subagent(T0, 200, 10, "check the tests", "sa1", "s_sub"))
    )

    p1 = SessionTranscripts(claude_home, "s1")
    p1.update(None)
    p_sub = SessionTranscripts(claude_home, "s_sub")
    p_sub.update(None)
    p2 = SessionTranscripts(claude_home, "s2")
    p2.update(None)
    p2.subagents = p_sub.subagents
    assert p1.main is not None
    assert p2.main is None and len(p2.subagents) == 1

    server.transcripts["s1"] = p1
    server.transcripts["s2"] = p2
    server.log.conversations["caller"] = ["s1", "s2"]
    server.log.session_ids["caller"] = "s2"
    server.merge_usage("caller", [p1, p2])
    merged = server.cached_usage("caller")
    assert merged["session"]["cost_usd"] == pytest.approx(0.001504)
    assert [s["id"] for s in merged["subagents"]] == ["a1"]
    assert merged["subagents"][0]["cost_usd"] == pytest.approx(0.000068)
    assert merged["total"]["cost_usd"] == pytest.approx(0.001504 + 0.000068)
    assert merged["total"]["tokens"] == {
        "input": 18,
        "output": 48,
        "cache_write_5m": 100,
        "cache_write_1h": 0,
        "cache_read": 200,
    }


# ---- Focused regressions: slow ACP startup, no nested delegation, policy edge cases, reconcile


def test_d4_delegates_cannot_delegate_permission_decision(tmp_path):
    """D7/D4: deny direct questions, delegation and tasks while preserving messaging and tracking."""
    mod = _delegates()
    cwd = str(tmp_path)

    denied_tools = (
        "mcp_flotilla_delegate",
        "mcp_flotilla_delegate_send",
        "mcp_flotilla_delegate_stop",
        "mcp_flotilla_task",
    )
    allowed_tools = (
        "mcp_flotilla_tell",
        "mcp_flotilla_track_run",
        "mcp_flotilla_whoami",
    )
    for access in ("read", "edit"):
        assert mod.permission_decision(access, _perm_mcp_params("mcp_flotilla_ask_user"), cwd) == (
            False,
            ASK_USER_REFUSAL,
        )
        for tool in denied_tools:
            allowed, reason = mod.permission_decision(access, _perm_mcp_params(tool), cwd)
            assert allowed is False and isinstance(reason, str) and reason != "", (access, tool, allowed, reason)
        for tool in allowed_tools:
            allowed, reason = mod.permission_decision(access, _perm_mcp_params(tool), cwd)
            assert (allowed, reason) == (True, None), (access, tool, allowed, reason)


@needs_screen
def test_d8_delegate_cannot_delegate_end_to_end_and_mcp_tools_list(sdk, monkeypatch):
    """D8: a full-access delegate invoking delegate via MCP is refused by serve without creating d2, its mcpServers env includes FLOTILLA_DELEGATE, and flotilla mcp-tools omits delegate tools when FLOTILLA_DELEGATE is set."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    caller, _ = sdk_new(sdk, name="caller")
    caller_fid = stable_id(sdk, caller)
    tools = connect(sdk, caller)

    nested_args = json.dumps({"prompt": "nested", "access": "full"})
    r1 = tools.call(
        "delegate",
        prompt=f"[mcp_call:delegate] [mcp_args_json:{nested_args}[/mcp_args]",
        access="full",
        wait_seconds=15,
    )
    assert r1["id"] == "d1" and r1["status"] == "done"

    acp_sid = _delegate_acp_sid(sdk, caller_fid, "d1")
    mcp_res = json.loads((acp_dir(sdk, acp_sid) / "mcp_result.json").read_text())
    assert mcp_res["call"]["result"].get("isError") is True, mcp_res

    assert [d["id"] for d in tools.call("delegates")] == ["d1"]
    assert [e["id"] for e in events_of(sdk, "delegate_start")] == ["d1"]

    mcp_servers = json.loads((acp_dir(sdk, acp_sid) / "mcp_servers.json").read_text())
    env_map = {item["name"]: item["value"] for item in mcp_servers[0]["env"]}
    assert env_map.get("FLOTILLA_DELEGATE"), env_map

    proc_env = json.loads((acp_dir(sdk, acp_sid) / "env.json").read_text())
    assert proc_env.get("FLOTILLA_DELEGATE") == "d1", proc_env

    proc = subprocess.Popen(
        [sys.executable, "-m", "flotilla", "mcp-tools", "--role", "worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=str(REPO),
        env=proc_env,
    )
    sdk.procs.append(proc)
    raw = RawStdio(proc)
    try:
        init = raw.request(
            1,
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        )
        assert "result" in init
        raw.notify("notifications/initialized")
        listed = raw.request(2, "tools/list", {})
        tool_names = {t["name"] for t in listed["result"]["tools"]}
        assert {"delegate", "delegate_send", "delegate_stop"}.isdisjoint(tool_names), tool_names
        assert {"whoami", "tell", "ask_user"} <= tool_names, tool_names
    finally:
        proc.stdin.close()
        proc.wait(10)


def test_d4_permission_decision_allowlist_denylist_edge_cases(tmp_path):
    """D4/Interface: permission_decision blocks dangerous flag/wrapper/process-group forms while allowing safe read/edit commands."""
    mod = _delegates()
    cwd = str(tmp_path)

    for cmd in (
        "rg --pre rm x .",
        "rg --pre=sh pattern",
        "rg --pre-glob=* x",
        "rg -z foo",
        "git diff --output=/tmp/x",
        "git log --output=/tmp/x",
        "git -c core.sshCommand=x log",
        "GIT_EXTERNAL_DIFF=rm git diff",
        "env GIT_EXTERNAL_DIFF=rm git diff",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=sh git log",
        "LD_PRELOAD=/tmp/x.so ls",
        "PATH=/tmp/evil ls",
        'env -S "GIT_EXTERNAL_DIFF=rm git diff"',
        "env -f /tmp/vars ls",
        "env -C /tmp/evil git status",
        "git -C /tmp/evil status",
        "git --git-dir=/tmp/evil/.git log",
        "git --work-tree=/tmp/evil diff",
        "git --paginate log",
        "git -p diff",
        "git --bare log",
        "git diff --ext-diff",
        "git show --textconv HEAD",
        "cd /etc && git log",
        "GIT_EXTERNAL_DIFF=/tmp/ls chmod 777 /",
        "GIT_EXTERNAL_DIFF=/bin/git log",
        'env -S "X=/bin/ls chmod 777 /"',
        "env X=/bin/git status",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(cmd), cwd)
        assert allowed is False and isinstance(reason, str) and reason != "", ("read deny", cmd, allowed, reason)

    for cmd in (
        "rg -n",
        "git log -n 5 --oneline",
        "git -P log -n 5 --oneline",
        "git --no-pager diff HEAD~1",
        'find . -maxdepth 2 -name "*.py"',
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(cmd), cwd)
        assert (allowed, reason) == (True, None), ("read allow", cmd, allowed, reason)

    for cmd in (
        "git -c core.sshCommand=x push",
        "nice git push",
        "xargs git push",
        'bash -lc "git push"',
        'eval "git push"',
        "kill -9 -1",
        "kill 0",
    ):
        allowed, reason = mod.permission_decision("edit", _perm_cmd_params(cmd), cwd)
        assert allowed is False and isinstance(reason, str) and reason != "", ("edit deny", cmd, allowed, reason)

    for cmd in (
        "kill -9 12345",
        "nice uv run pytest -q",
        "git -c user.name=T commit -m ok",
    ):
        allowed, reason = mod.permission_decision("edit", _perm_cmd_params(cmd), cwd)
        assert (allowed, reason) == (True, None), ("edit allow", cmd, allowed, reason)

    for access in ("read", "edit"):
        for cmd in (
            'env -S "git push"',
            'env --split-string="sudo id"',
            'env -S "rm -rf /"',
            'env -iS "git push"',
            "env -S",
            'env -S "-i git push"',
            'env --split-string="-i git push"',
            'env -S "rm" -rf /',
            'env -S "sudo id" -S "ls"',
            'env -S "-u FOO" -S "git push"',
            "env -iu PATH git push",
            "env -iC /tmp rm -rf /",
            "env -f /dev/null git push",
            "env -a foo git push",
            "env --unknown foo git push",
        ):
            allowed, reason = mod.permission_decision(access, _perm_cmd_params(cmd), cwd)
            assert allowed is False and isinstance(reason, str) and reason != "", (
                f"{access} deny",
                cmd,
                allowed,
                reason,
            )

        for cmd in (
            'env -S "ls -la"',
            'env --split-string="git status"',
            'env -S "-i ls -la"',
            "env -iu PATH ls -la",
        ):
            allowed, reason = mod.permission_decision(access, _perm_cmd_params(cmd), cwd)
            assert (allowed, reason) == (True, None), (f"{access} allow", cmd, allowed, reason)


def _install_slow_agy_wrapper(sdk, rules: list[dict]) -> Path:
    real_agy = sdk.bin / "agy-real"
    os.replace(sdk.bin / "agy", real_agy)
    rules_path = sdk.out / "agy_wrapper_rules.json"
    count_path = sdk.out / "agy_wrapper_count"
    lock_path = sdk.out / "agy_wrapper.lock"
    log_path = sdk.out / "agy_wrapper_log.jsonl"
    rules_path.write_text(json.dumps(rules))
    wrapper = f"""#!{sys.executable}
import fcntl, json, os, sys, time

REAL = {str(real_agy)!r}
RULES = {str(rules_path)!r}
COUNT = {str(count_path)!r}
LOCK = {str(lock_path)!r}
LOG = {str(log_path)!r}

args = sys.argv[1:]
if args[:2] != ["acp", "--stdio"]:
    os.execv(REAL, [REAL, *args])

os.makedirs(os.path.dirname(LOCK), exist_ok=True)
with open(LOCK, "w") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        idx = int(open(COUNT).read().strip())
    except Exception:
        idx = 0
    with open(COUNT, "w") as cf:
        cf.write(str(idx + 1))
    rules = json.loads(open(RULES).read())
    rule = rules[idx] if idx < len(rules) else {{}}
    with open(LOG, "a") as logf:
        logf.write(json.dumps({{"idx": idx, "pid": os.getpid(), "phase": "before_sleep", "ts": time.time()}}) + "\\n")

if rule.get("sleep"):
    time.sleep(float(rule["sleep"]))

with open(LOCK, "w") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    with open(LOG, "a") as logf:
        logf.write(json.dumps({{"idx": idx, "pid": os.getpid(), "phase": "after_sleep", "ts": time.time()}}) + "\\n")

if rule.get("exit"):
    sys.stderr.write(rule.get("stderr", "startup failed\\n"))
    sys.stderr.flush()
    raise SystemExit(int(rule["exit"]))

os.execv(REAL, [REAL, *args])
"""
    agy_path = sdk.bin / "agy"
    agy_path.write_text(wrapper)
    agy_path.chmod(0o755)
    return log_path


@needs_screen
@pytest.mark.serial
def test_d1_d2_slow_acp_startup_and_failure(sdk, monkeypatch):
    """D1/D2: slow ACP startup (>15s) returns status='running' immediately, keeps GET /subagents fast (<2s), allocates d2 without reusing d1, delivers alert/result on completion, and logs failed + alert on slow startup exit."""

    _setup_sdk_with_agy(sdk, monkeypatch)
    log_path = _install_slow_agy_wrapper(
        sdk,
        [
            {"sleep": 2.5},
            {"sleep": 0.2},
            {"sleep": 0.4, "exit": 1, "stderr": "agy failed to start\n"},
        ],
    )
    n, sid = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)

    t0 = time.monotonic()
    r1 = tools.call("delegate", prompt="slow startup d1")
    t_call1 = time.monotonic() - t0
    assert r1["id"] == "d1" and r1["status"] == "running", r1
    assert t_call1 < 2.0, f"delegate() blocked {t_call1:.2f}s during slow agy startup"

    assert wait_for(
        lambda: any(r["idx"] == 0 and r["phase"] == "before_sleep" for r in acp_jsonl(log_path)),
        5,
        0.05,
    )
    assert not any(r["idx"] == 0 and r["phase"] == "after_sleep" for r in acp_jsonl(log_path))

    t_sub0 = time.monotonic()
    st_sub, _, _ = sdk.http(f"/api/sessions/{n}/subagents")
    t_sub = time.monotonic() - t_sub0
    assert st_sub == 200
    assert t_sub < 2.0, f"GET /subagents took {t_sub:.2f}s while agy starting"

    t1 = time.monotonic()
    r2 = tools.call("delegate", prompt="second d2")
    t_call2 = time.monotonic() - t1
    assert r2["id"] == "d2" and r2["status"] == "running", r2
    assert t_call2 < 5.0, f"second delegate() blocked {t_call2:.2f}s"
    assert not any(r["idx"] == 0 and r["phase"] == "after_sleep" for r in acp_jsonl(log_path))

    assert wait_for(lambda: tools.call("delegate_result", id="d2")["status"] == "done", 15, 0.2)
    assert wait_for(lambda: _delegate_alerts(sdk, sid, "d1"), 30, 0.2), inbox(sdk, sid)
    alert1 = _delegate_alerts(sdk, sid, "d1")[0]
    assert 'status="done"' in alert1 and "ack: slow startup d1" in alert1, alert1
    res1 = tools.call("delegate_result", id="d1")
    assert res1["status"] == "done" and "ack: slow startup d1" in res1["answer"], res1

    r3 = tools.call("delegate", prompt="slow fail d3")
    assert r3["id"] == "d3" and r3["status"] == "running", r3
    assert wait_for(
        lambda: [e for e in events_of(sdk, "delegate_end") if e.get("id") == "d3"],
        15,
        0.1,
    )
    end3 = [e for e in events_of(sdk, "delegate_end") if e.get("id") == "d3"]
    assert len(end3) == 1 and end3[0]["status"] == "failed", end3
    assert wait_for(lambda: any('status="failed"' in a for a in _delegate_alerts(sdk, sid, "d3")), 10, 0.1)
    assert tools.call("delegate_result", id="d3")["status"] == "failed"


@needs_screen
def test_d2_reconcile_delegates_populates_answer_from_transcript_after_serve_restart(sdk, monkeypatch):
    """D1/D2: when a running delegate ends while serve is down, reconcile_delegates populates its answer from the delegate transcript in the delivered alert."""

    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1 = tools.call("delegate", prompt="finish during restart [hold]")
    assert r1["id"] == "d1" and r1["status"] == "running"
    acp_sid = _delegate_acp_sid(sdk, fid, "d1")
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    acp_op(
        sdk,
        acp_sid,
        {
            "op": "emit",
            "notifications": [
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": " ANSWER_WHILE_SERVE_DOWN"},
                }
            ],
        },
    )

    assert sdk.stop_server() == 0
    acp_op(sdk, acp_sid, {"op": "release"})

    transcript = _delegate_transcript(sdk, fid, "d1")
    assert wait_for(
        lambda: (
            transcript.exists()
            and "ANSWER_WHILE_SERVE_DOWN" in transcript.read_text()
            and " done" in transcript.read_text()
        ),
        10,
        0.1,
    )
    quiet(0.3)

    start(sdk)
    assert wait_for(lambda: _delegate_alerts(sdk, sid, "d1"), 15, 0.1), inbox(sdk, sid)
    alert = _delegate_alerts(sdk, sid, "d1")[0]
    assert 'status="done"' in alert
    assert "ANSWER_WHILE_SERVE_DOWN" in alert, alert

    end_evs = [e for e in events_of(sdk, "delegate_end") if e.get("id") == "d1"]
    assert len(end_evs) == 1 and end_evs[0]["status"] == "done", end_evs
    tools = connect(sdk, n)
    res = tools.call("delegate_result", id="d1")
    assert res["status"] == "done" and "ANSWER_WHILE_SERVE_DOWN" in res["answer"], res


# ---- Failed launches & stopped session sends


def _post_followup(client, text):
    """Send a followup through the authenticated subagent API."""
    return client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": text},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )


def _seed_finished_delegate(server, board_id: str, cwd: Path, run_id: str = "d1") -> None:
    server.log.append(
        {
            "type": "delegate_start",
            "id": run_id,
            "session": board_id,
            "agent": "antigravity",
            "model": "gemini-2.5-pro",
            "access": "edit",
            "cwd": str(cwd),
            "prompt_head": "initial task",
        }
    )
    server.log.append(
        {
            "type": "delegate_end",
            "id": run_id,
            "status": "done",
            "tokens": {"input": 10, "output": 5},
            "duration": 1.2,
            "cost_usd": 0.001,
            "files_changed": ["a.py"],
            "answer_head": "initial answer",
            "error": None,
        }
    )


@pytest.mark.parametrize(
    ("via", "reply", "expected_err"),
    [
        ("mcp", {"ok": False, "error": "runner is stopping"}, "runner is stopping"),
        ("mcp", None, "is not reachable"),
        ("api", {"ok": False, "error": "runner is stopping"}, "runner is stopping"),
        ("api", None, "runner not reachable"),
    ],
)
def test_d1_d6_failed_delegate_send_logs_delegate_send_failed_preserves_state_and_no_alert(
    tmp_path, monkeypatch, via, reply, expected_err
):
    """D1/D6: a failed delegate_send/subagent_send launch logs delegate_send_failed, preserves done/turns/answer_head/error across replay, and sends no <flotilla-alert>."""

    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    fake_link = SimpleNamespace(connected=True, input_queue=[], running_delegates=[])
    monkeypatch.setattr(server, "link", lambda n: fake_link if n == "caller" else None)

    _seed_finished_delegate(server, board_id, caller_dir, "d1")
    before_row = dict(server.log.board["delegates"]["d1"])
    assert before_row["status"] == "done"
    assert before_row["turns"] == 1
    assert before_row["answer_head"] == "initial answer"
    assert before_row["error"] is None

    calls = _record_runner_calls(monkeypatch, reply, sdk_mod, tool_ops, control, sends)

    if via == "mcp":
        rc, msg = asyncio.run(
            tool_ops.answer_tool(server, "caller", {"tool": "delegate_send", "args": {"id": "d1", "text": "followup"}})
        )
        assert rc == 2 and expected_err in msg, (rc, msg)
    else:
        resp = _post_followup(client, "followup")
        assert resp.status_code == 409, resp.text
        assert expected_err in resp.json()["detail"], resp.json()

    assert [c["op"] for c in calls] == ["delegate_send"]
    failed_evs = [e for e in server.log.events if e["type"] == "delegate_send_failed"]
    assert len(failed_evs) == 1 and failed_evs[0]["id"] == "d1", failed_evs

    for row in (server.log.board["delegates"]["d1"], fold(server.log.events)["delegates"]["d1"]):
        assert row["status"] == "done"
        assert row["state"] == "done"
        assert row["turns"] == 1
        assert row["answer_head"] == "initial answer"
        assert row["prompt_head"] == "initial task"
        assert row["error"] is None

    assert fake_link.running_delegates == []
    assert server.pending_alerts == []
    assert [e for e in server.log.events if e["type"] == "alert"] == []
    asyncio.run(board_alerts.deliver_alerts(server))
    assert len(calls) == 1


def test_d1_subagent_send_refuses_stopped_session_up_front(tmp_path, monkeypatch):
    """D1/D6: POST /api/sessions/{name}/subagents/d1/send refuses a stopped caller with 409 up front without logging delegate_send/delegate_end."""

    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=False, status="stopped")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _seed_finished_delegate(server, board_id, caller_dir, "d1")

    calls = _record_runner_calls(monkeypatch, {"ok": True}, sdk_mod, tool_ops, control)

    resp = _post_followup(client, "followup")
    assert resp.status_code == 409, resp.text
    assert "is not running" in resp.json()["detail"], resp.json()
    assert calls == []
    assert [e for e in server.log.events if e["type"] in ("delegate_send", "delegate_send_failed")] == []
    assert len([e for e in server.log.events if e["type"] == "delegate_end"]) == 1
    assert server.log.board["delegates"]["d1"]["status"] == "done"
    assert fold(server.log.events)["delegates"]["d1"]["status"] == "done"


@pytest.mark.parametrize(
    ("reply", "expected_err"),
    [
        (None, "is not reachable"),
        ({"ok": False, "error": "runner is stopping"}, "runner is stopping"),
    ],
)
def test_d1_failed_delegate_start_refuses_marks_failed_without_alert(tmp_path, monkeypatch, reply, expected_err):
    """D1: when delegate() fails in runner_call, it returns a refusal, marks d1 failed, and queues no <flotilla-alert>."""

    server, _, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    fake_link = SimpleNamespace(connected=True, input_queue=[], running_delegates=[])
    monkeypatch.setattr(server, "link", lambda n: fake_link if n == "caller" else None)

    calls = _record_runner_calls(monkeypatch, reply, sdk_mod, tool_ops, sends)

    rc, msg = asyncio.run(
        tool_ops.answer_tool(server, "caller", {"tool": "delegate", "args": {"prompt": "start work"}})
    )
    assert rc == 2 and expected_err in msg, (rc, msg)
    assert [c["op"] for c in calls] == ["delegate_start"]

    for row in (server.log.board["delegates"]["d1"], fold(server.log.events)["delegates"]["d1"]):
        assert row["status"] == "failed"
        assert expected_err in (row.get("error") or ""), row

    assert fake_link.running_delegates == []
    assert server.pending_alerts == []
    assert [e for e in server.log.events if e["type"] == "alert"] == []
    asyncio.run(board_alerts.deliver_alerts(server))
    assert len(calls) == 1


# ---- specs/delegate-empty.md: read-anywhere, safe read-mode pipelines, async wakeups, empty-answer guard


def _prompt_texts_for(flotilla, acp_sid: str) -> list[str]:
    texts = []
    for req in acp_requests(flotilla, acp_sid, "session/prompt"):
        prompt = req["params"].get("prompt") or []
        texts.append("".join(b.get("text", "") for b in prompt if isinstance(b, dict) and b.get("type") == "text"))
    return texts


def _delegate_jsonl_records(flotilla, caller_fid: str, run_id: str) -> list[dict]:
    p = _delegate_transcript(flotilla, caller_fid, run_id)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def test_ac1_permission_decision_read_tools_outside_cwd_all_modes(tmp_path):
    """AC1: permission_decision allows non-MCP, non-execute read/search tools outside cwd in read, edit, and full modes, while denying write_file/edit_file/edit in read and run_command in full."""
    mod = _delegates()
    cwd = tmp_path / "work"
    outside = tmp_path / "outside"
    cwd.mkdir()
    outside.mkdir()
    outside_file = str(outside / "secret.py")

    read_tools = (
        ("read_file", "read"),
        ("view_file", "read"),
        ("view_file_outline", "read"),
        ("view_code_item", "read"),
        ("view_content_chunk", "read"),
        ("list_dir", "read"),
        ("find_by_name", "search"),
        ("grep_search", "search"),
    )
    for access in ("read", "edit", "full"):
        for tool_name, kind in read_tools:
            for tool_kind in (kind, "other"):
                params = _perm_tool_params(
                    tool_name,
                    tool_kind,
                    raw_input={"TargetFile": outside_file, "AbsolutePath": outside_file, "SearchPath": str(outside)},
                    locations=[{"path": outside_file}],
                )
                allowed, reason = mod.permission_decision(access, params, str(cwd))
                assert (allowed, reason) == (True, None), (access, tool_name, tool_kind, allowed, reason)

        for custom_tool, custom_kind in (("custom_reader", "read"), ("code_search", "search")):
            params = _perm_tool_params(
                custom_tool,
                custom_kind,
                raw_input={"Path": outside_file},
                locations=[{"path": outside_file}],
            )
            allowed, reason = mod.permission_decision(access, params, str(cwd))
            assert (allowed, reason) == (True, None), (access, custom_tool, custom_kind, allowed, reason)

    for write_tool, write_kind in (
        ("write_file", "edit"),
        ("write_file", "read"),
        ("edit_file", "edit"),
        ("edit_file", "search"),
        ("replace_file_content", "edit"),
    ):
        allowed, reason = mod.permission_decision(
            "read",
            _perm_tool_params(write_tool, write_kind, raw_input={"TargetFile": str(cwd / "a.py")}),
            str(cwd),
        )
        assert allowed is False and isinstance(reason, str) and reason != "", (write_tool, write_kind, allowed, reason)

    for cmd_kind in ("execute", "read"):
        allowed, reason = mod.permission_decision(
            "full",
            {
                "sessionId": "acp-1",
                "toolCall": {
                    "toolCallId": "tc-cmd",
                    "name": "run_command",
                    "title": "git push --force",
                    "kind": cmd_kind,
                    "status": "pending",
                    "rawInput": {"CommandLine": "git push --force"},
                },
                "options": [],
            },
            str(cwd),
        )
        assert allowed is False and isinstance(reason, str) and reason != "", (cmd_kind, allowed, reason)

    allowed_mcp, reason_mcp = mod.permission_decision("read", _perm_mcp_params("mcp_other_tool"), str(cwd))
    assert allowed_mcp is False and isinstance(reason_mcp, str) and reason_mcp != ""


def test_ac2_permission_decision_read_mode_benign_redirects_and_filters(tmp_path):
    """AC2: read mode allows benign /dev/null and fd redirects and safe sort/uniq/cut/tr/basename/dirname/pwd pipelines, and denies unsafe flags/redirects/2nd-arg uniq."""
    mod = _delegates()
    cwd = str(tmp_path)

    for ok_cmd in (
        "find . -name '*.py' | sort",
        "find . -maxdepth 2 -type f | sort -u -r -k 1,1 -t :",
        "grep -rn foo flotilla/ 2>/dev/null | head -150",
        "rg -n delegate flotilla/ 2>&1 | head -n 20",
        "ls -la >/dev/null",
        "ls -la 1>/dev/null",
        "ls -la 2>/dev/null",
        "ls -la &>/dev/null",
        "ls -la >|/dev/null",
        "ls -la >>/dev/null",
        "ls -la 1>>/dev/null",
        "ls -la 2>>/dev/null",
        "ls -la 1>&2",
        "ls -la >&2",
        "ls -la >&1",
        "ls -la > /dev/null",
        "ls -la >> /dev/null",
        "ls -la >| /dev/null",
        "sort -n -r -u -k1,1 -t: data.txt",
        "uniq -c -i -u -d data.txt",
        "uniq in.txt 2>/dev/null",
        "uniq in.txt 2>&1",
        "cat data.txt | uniq -c",
        "cut -d : -f 1,3 data.txt",
        "cut -c -5 data.txt",
        "cut -b 1-5 data.txt",
        "tr 'a-z' 'A-Z'",
        r"tr -d '\r'",
        "basename /a/b/c.py .py",
        "dirname /a/b/c.py",
        "pwd",
        "pwd -P",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(ok_cmd), cwd)
        assert (allowed, reason) == (True, None), (ok_cmd, allowed, reason)

    for bad_cmd in (
        "sort -o out.txt data.txt",
        "sort --output=out.txt data.txt",
        "sort --output out.txt data.txt",
        "sort -T /tmp/sort data.txt",
        "sort --temporary-directory=/tmp/sort data.txt",
        "sort --compress-program=sh data.txt",
        "sort --files0-from=list.txt",
        "uniq a.txt b.txt",
        "grep foo . 2>/tmp/err",
        "grep foo . 2 > /tmp/err",
        "ls > out.txt",
        "ls 1> out.txt",
        "ls &> out.txt",
        "ls >> out.txt",
        "ls >| out.txt",
        "ls 2>&3",
        "ls >/dev/null/evil",
        "ls -la & > /dev/null",
        "uniq in.txt 2 >/dev/null",
        "uniq in.txt 2 >&1",
        "ls -la &",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(bad_cmd), cwd)
        assert allowed is False and isinstance(reason, str) and reason != "", (bad_cmd, allowed, reason)


def test_ac2_permission_decision_read_mode_uniq_skip_fields(tmp_path):
    """AC2: read mode allows uniq -f/-f<N> skip-fields option because -f takes a field count rather than acting as a boolean flag."""
    mod = _delegates()
    cwd = str(tmp_path)

    for ok_cmd in (
        "uniq -f 2 input.txt",
        "uniq -f2 input.txt",
    ):
        allowed, reason = mod.permission_decision("read", _perm_cmd_params(ok_cmd), cwd)
        assert (allowed, reason) == (True, None), (ok_cmd, allowed, reason)


def test_ac2_permission_decision_read_mode_xargs_uniq_rejected(tmp_path):
    """AC2: read mode rejects xargs uniq because xargs may supply a second positional filename (output file) to uniq."""
    mod = _delegates()
    cwd = str(tmp_path)

    allowed, reason = mod.permission_decision(
        "read",
        _perm_cmd_params("find . -maxdepth 1 -name '*.txt' | sort | xargs uniq"),
        cwd,
    )
    assert allowed is False and isinstance(reason, str) and reason != "", (allowed, reason)


def test_ac3_ac4_interface_antigravity_delegate_wake_constants():
    """D7/AC3/AC4: Antigravity defines SUBAGENT_WAKE_PROMPT, OOB_WAKE_PROMPT, COMMAND_FINISHED_WAKE_PROMPT, EMPTY_ANSWER_WAKE_PROMPT (not claiming no earlier reply existed), DB_POLL_SECONDS=2, STUCK_STEP_SECONDS=120, CHILD_WAIT_SECONDS=600 with FLOTILLA_AGY_* env overrides, and AcpDelegateClient.__init__ omits agy_home."""
    import inspect

    for val in (
        background.SUBAGENT_WAKE_PROMPT,
        background.OOB_WAKE_PROMPT,
        delegate.COMMAND_FINISHED_WAKE_PROMPT,
        delegate.EMPTY_ANSWER_WAKE_PROMPT,
    ):
        assert isinstance(val, str) and val.strip() != "", val

    assert delegate.COMMAND_FINISHED_WAKE_PROMPT == "The command has finished. Give your final answer."

    empty_prompt = delegate.EMPTY_ANSWER_WAKE_PROMPT.lower()
    assert "no answer was produced yet" in empty_prompt, delegate.EMPTY_ANSWER_WAKE_PROMPT
    assert "last turn" not in empty_prompt, delegate.EMPTY_ANSWER_WAKE_PROMPT

    assert antigravity.DB_POLL_SECONDS == 2
    assert antigravity.STUCK_STEP_SECONDS == 120
    assert antigravity.CHILD_WAIT_SECONDS == 600

    sig = inspect.signature(antigravity.AcpDelegateClient.__init__)
    assert "agy_home" not in sig.parameters

    child_env = dict(os.environ)
    child_env["FLOTILLA_AGY_DB_POLL_SECONDS"] = "0.75"
    child_env["FLOTILLA_AGY_STUCK_STEP_SECONDS"] = "12.5"
    child_env["FLOTILLA_AGY_CHILD_WAIT_SECONDS"] = "45.5"
    child_env["PYTHONPATH"] = str(REPO)
    r = subprocess.run(
        [
            sys.executable,
            "-c",
            "from flotilla.drivers import antigravity; "
            "print(antigravity.DB_POLL_SECONDS, antigravity.STUCK_STEP_SECONDS, antigravity.CHILD_WAIT_SECONDS)",
        ],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=10,
    )
    assert r.returncode == 0, r.stderr
    assert [float(x) for x in r.stdout.strip().split()] == [0.75, 12.5, 45.5]


@needs_screen
def test_ac1_delegate_read_file_outside_cwd_in_read_and_edit_modes(sdk, monkeypatch):
    """AC1: end-to-end delegate allows read_file permission requests outside cwd in both read and edit modes."""
    n, _, fid, tools = _caller(sdk, monkeypatch)

    work = sdk.base / "work_dir"
    outside_dir = sdk.base / "outside_read"
    work.mkdir()
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("hello\n")

    for access in ("read", "edit"):
        r = tools.call("delegate", prompt=f"[perm_read:{outside_file}]", access=access, cwd=str(work), wait_seconds=15)
        assert r["status"] == "done" and "allowed" in r["answer"], (access, r)
        acp_sid = _delegate_acp_sid(sdk, fid, r["id"])
        replies = acp_perm_replies(sdk, acp_sid)
        assert replies and replies[-1]["optionId"] == "allow" and replies[-1]["allowed"] is True, (access, replies)


def _caller(sdk, monkeypatch, *, config=None, **env):
    """Start an ACP-enabled caller and connect its tools after configuring the fake."""
    _setup_sdk_with_agy(sdk, monkeypatch, **env)
    if config:
        acp_config(sdk, **config)
    name, sid = sdk_new(sdk, name="caller")
    return name, sid, stable_id(sdk, name), connect(sdk, name)


def _wake_caller(sdk, monkeypatch, *, poll="0.05", stuck=None, child_wait=None, timeout=None, **config):
    """Create an isolated conversation DB root for wakeup scenarios."""
    home = sdk.base / "agy_home"
    home.mkdir()
    env = {"FLOTILLA_AGY_HOME": str(home), "FLOTILLA_AGY_DB_POLL_SECONDS": poll}
    if stuck is not None:
        env["FLOTILLA_AGY_STUCK_STEP_SECONDS"] = stuck
    if child_wait is not None:
        env["FLOTILLA_AGY_CHILD_WAIT_SECONDS"] = child_wait
    if timeout is not None:
        env["FLOTILLA_DELEGATE_DEFAULT_TIMEOUT"] = timeout
    _, sid, fid, tools = _caller(sdk, monkeypatch, config=config, **env)
    return home, sid, fid, tools


def _held_turn(sdk, tools, fid, prompt, **kwargs):
    """Wait for a running delegate to reach the fake's held first prompt."""
    run = tools.call("delegate", prompt=prompt, **kwargs)
    assert run["status"] == "running", run
    acp_sid = _delegate_acp_sid(sdk, fid, run["id"])
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)
    return run, acp_sid


def _emit_step(sdk, home, acp_sid, text, status=1):
    """Seed the step, then stream the initial assistant answer."""
    db = _conv_db_path(home, acp_sid)
    _set_db_steps(db, [] if status is None else [(1, status)])
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    acp_op(sdk, acp_sid, {"op": "emit", "notifications": [update]})
    return db


def _child_turn(sdk, tools, fid, home, prompt, answer, timeout=15.0, status=1):
    """Hold the turn with a live command child until the test releases it."""
    run, acp_sid = _held_turn(sdk, tools, fid, prompt)
    db = _emit_step(sdk, home, acp_sid, answer, status)
    spawned = acp_op(sdk, acp_sid, {"op": "spawn_child", "timeout": timeout})
    assert spawned.get("ok") is True and isinstance(spawned.get("pid"), int)
    return run, acp_sid, db, spawned["pid"]


def _finish_child(sdk, acp_sid, pid, db, steps):
    """Commit step changes on child exit and check the fake's response."""
    finished = acp_op(sdk, acp_sid, {"op": "finish_child", "pid": pid, "db_path": str(db), "on_exit_db_steps": steps})
    assert finished.get("ok") is True, finished


def _wait_for_end(tools, run, timeout=15):
    """Wait for a terminal state before inspecting results or measuring elapsed time."""
    assert wait_for(
        lambda: tools.call("delegate_result", id=run["id"])["status"] in ("done", "failed", "timeout", "stopped"),
        timeout,
        0.05,
    )


def _idle_subagent(msg_dir, undel_dir):
    """Notify the parent that sub-1 is idle."""
    _write_message(
        msg_dir,
        undel_dir,
        "idle-sub-1",
        priority="MESSAGE_PRIORITY_HIGH",
        sender="system",
        content="Subagent sub-1 has gone idle and finished.",
    )


_PROMPT_USAGE = {
    "inputTokens": 120,
    "outputTokens": 45,
    "cachedReadTokens": 30,
    "cachedWriteTokens": 10,
    "thoughtTokens": 5,
    "totalTokens": 210,
}
_TWO_PROMPTS = {"input": 240, "output": 90, "cache_read": 60, "cache_write": 20, "thought": 10, "total": 420}


@needs_screen
@pytest.mark.parametrize(
    "prompt,source,expected_wake",
    [
        ("bg command [hold]", "command", delegate.COMMAND_FINISHED_WAKE_PROMPT),
        ("bg command [hold]", "oob", background.OOB_WAKE_PROMPT),
        ("spawn subagent [hold]", "subagent", background.SUBAGENT_WAKE_PROMPT),
        ("subagent + bg [hold]", "both", background.SUBAGENT_WAKE_PROMPT),
    ],
)
def test_ac3_delegate_waits_for_active_work_and_uses_matching_wake(sdk, monkeypatch, prompt, source, expected_wake):
    """AC3: Wait for the active step, preferring subagent and OOB wakeups over generic command completion."""
    agy_home, sid, fid, tools = _wake_caller(sdk, monkeypatch, prompt_usage=_PROMPT_USAGE)
    r, acp_sid = _held_turn(sdk, tools, fid, prompt)
    subagent_only = source == "subagent"
    if not subagent_only:
        active_db = _conv_db_path(agy_home, acp_sid)
        _set_db_steps(active_db, [(1, 1)])
    if source == "oob":
        msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
        _write_message(
            msg_dir,
            undel_dir,
            "m-bg-1",
            priority="MESSAGE_PRIORITY_HIGH",
            sender=f"{acp_sid}/task-1",
            content="Background command finished.",
        )
    if source in ("subagent", "both"):
        msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
        sub_db = _conv_db_path(agy_home, "sub-1")
        _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
        if subagent_only:
            active_db = sub_db
            _set_db_steps(sub_db, [(1, 1)])
        else:
            _set_db_steps(sub_db, [(1, 3)])
            _idle_subagent(msg_dir, undel_dir)

    acp_op(sdk, acp_sid, {"op": "release"})
    time.sleep(0.25)
    assert tools.call("delegate_result", id=r["id"])["status"] == "running"
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 1
    _set_db_steps(active_db, [(1, 3)])
    if subagent_only:
        _idle_subagent(msg_dir, undel_dir)
    assert wait_for(lambda: tools.call("delegate_result", id=r["id"])["status"] == "done", 15, 0.1)
    assert _prompt_texts_for(sdk, acp_sid) == [prompt, expected_wake]
    res = tools.call("delegate_result", id=r["id"])
    assert res["answer"] == f"ack: {expected_wake}"
    assert res["tokens"] == _TWO_PROMPTS
    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    assert any(rec.get("type") == "user" and expected_wake in json.dumps(rec) for rec in recs), recs
    assert wait_for(
        lambda: any('status="done"' in a and expected_wake in a for a in _delegate_alerts(sdk, sid, r["id"])), 10, 0.1
    )


@needs_screen
def test_ac4_delegate_empty_answer_once_wakes_and_succeeds(sdk, monkeypatch):
    """AC4: when ACP returns empty assistant text once, delegate wakes once with EMPTY_ANSWER_WAKE_PROMPT and succeeds done with retry's answer and summed tokens."""
    _, _, fid, tools = _wake_caller(sdk, monkeypatch, empty_prompts=1, prompt_usage=_PROMPT_USAGE)

    r = tools.call("delegate", prompt="produce answer", wait_seconds=15)
    assert r["status"] == "done", r
    assert r["answer"] == f"ack: {delegate.EMPTY_ANSWER_WAKE_PROMPT}", r
    assert r["tokens"] == _TWO_PROMPTS

    acp_sid = _delegate_acp_sid(sdk, fid, r["id"])
    prompts = _prompt_texts_for(sdk, acp_sid)
    assert prompts == ["produce answer", delegate.EMPTY_ANSWER_WAKE_PROMPT]

    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    assert any(rec.get("type") == "user" and delegate.EMPTY_ANSWER_WAKE_PROMPT in json.dumps(rec) for rec in recs), recs


@needs_screen
def test_ac4_delegate_empty_answer_twice_fails_no_answer(sdk, monkeypatch):
    """AC4: when ACP returns empty assistant text twice, delegate fails with status='failed' and error='no answer' after one retry."""
    _, sid, fid, tools = _wake_caller(sdk, monkeypatch, empty_prompts=2)

    r = tools.call("delegate", prompt="always empty", wait_seconds=15)
    assert r["status"] == "failed", r
    assert r["error"] == "no answer", r

    acp_sid = _delegate_acp_sid(sdk, fid, r["id"])
    prompts = _prompt_texts_for(sdk, acp_sid)
    assert prompts == ["always empty", delegate.EMPTY_ANSWER_WAKE_PROMPT]

    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "failed" and res["error"] == "no answer", res
    assert wait_for(lambda: any('status="failed"' in a for a in _delegate_alerts(sdk, sid, r["id"])), 10, 0.1)


@needs_screen
def test_ac3_ac4_delegate_preserves_initial_answer_when_async_wake_returns_empty(sdk, monkeypatch):
    """AC3/AC4: when initial session/prompt returns a non-empty answer while an active DB step is running and the async wake prompt returns empty, delegate finishes done with the initial answer, no empty-answer retry, internalWake=True on the wake record, and matching delegate_transcript_answer."""

    agy_home, sid, fid, tools = _wake_caller(sdk, monkeypatch, prompt_replies={"2": ""}, prompt_usage=_PROMPT_USAGE)

    r, acp_sid = _held_turn(sdk, tools, fid, "bg work [hold_bare]")

    conv_db = _emit_step(sdk, agy_home, acp_sid, "REPORT: the real answer")

    acp_op(sdk, acp_sid, {"op": "release"})
    time.sleep(0.15)
    assert tools.call("delegate_result", id=r["id"])["status"] == "running"
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 1

    _set_db_steps(conv_db, [(1, 3)])
    _wait_for_end(tools, r, 15)

    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "done", res
    assert res["answer"] == "REPORT: the real answer", res
    assert res.get("error") is None, res
    assert res["tokens"] == _TWO_PROMPTS

    prompts = _prompt_texts_for(sdk, acp_sid)
    assert prompts == ["bg work [hold_bare]", delegate.COMMAND_FINISHED_WAKE_PROMPT]

    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    wake_users = [rec for rec in recs if rec.get("type") == "user" and rec.get("internalWake") is True]
    assert len(wake_users) == 1, recs
    assert delegate.COMMAND_FINISHED_WAKE_PROMPT in json.dumps(wake_users[0])

    assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: the real answer"
    assert wait_for(
        lambda: any(
            'status="done"' in a and "REPORT: the real answer" in a for a in _delegate_alerts(sdk, sid, r["id"])
        ),
        10,
        0.1,
    )


@needs_screen
def test_ac3_delegate_wake_nonempty_overrides_earlier_answer(sdk, monkeypatch):
    """AC3: when initial session/prompt returns 'preliminary' while an active DB step runs and the async wake returns 'REPORT: final', delegate finishes done with 'REPORT: final' and matching delegate_transcript_answer."""

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, prompt_replies={"2": "REPORT: final"})

    r, acp_sid = _held_turn(sdk, tools, fid, "bg override [hold_bare]")

    conv_db = _emit_step(sdk, agy_home, acp_sid, "preliminary")

    acp_op(sdk, acp_sid, {"op": "release"})
    time.sleep(0.15)
    assert tools.call("delegate_result", id=r["id"])["status"] == "running"

    _set_db_steps(conv_db, [(1, 3)])
    _wait_for_end(tools, r, 15)

    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "done", res
    assert res["answer"] == "REPORT: final", res
    assert _prompt_texts_for(sdk, acp_sid) == ["bg override [hold_bare]", delegate.COMMAND_FINISHED_WAKE_PROMPT]
    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    wake_users = [rec for rec in recs if rec.get("type") == "user" and rec.get("internalWake") is True]
    assert len(wake_users) == 1, recs
    assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: final"


@needs_screen
@pytest.mark.parametrize("retry_reply", ["REPORT: recovered", ""])
def test_ac4_delegate_all_empty_across_async_wake_retries_once(sdk, monkeypatch, retry_reply):
    """AC4: when both initial session/prompt and async wake return empty, EMPTY_ANSWER_WAKE_PROMPT is sent once; non-empty retry yields done and empty retry fails with 'no answer'."""

    agy_home, sid, fid, tools = _wake_caller(sdk, monkeypatch, prompt_replies={"2": "", "3": retry_reply})

    r, acp_sid = _held_turn(sdk, tools, fid, "all empty [hold_bare]")

    conv_db = _conv_db_path(agy_home, acp_sid)
    _set_db_steps(conv_db, [(1, 1)])
    acp_op(sdk, acp_sid, {"op": "release"})
    time.sleep(0.15)
    assert tools.call("delegate_result", id=r["id"])["status"] == "running"

    _set_db_steps(conv_db, [(1, 3)])
    _wait_for_end(tools, r, 15)

    prompts = _prompt_texts_for(sdk, acp_sid)
    assert prompts == [
        "all empty [hold_bare]",
        delegate.COMMAND_FINISHED_WAKE_PROMPT,
        delegate.EMPTY_ANSWER_WAKE_PROMPT,
    ]
    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    wake_users = [rec for rec in recs if rec.get("type") == "user" and rec.get("internalWake") is True]
    assert len(wake_users) == 2, recs

    res = tools.call("delegate_result", id=r["id"])
    if retry_reply:
        assert res["status"] == "done", res
        assert res["answer"] == "REPORT: recovered", res
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: recovered"
    else:
        assert res["status"] == "failed", res
        assert res["error"] == "no answer", res
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == ""
        assert wait_for(lambda: any('status="failed"' in a for a in _delegate_alerts(sdk, sid, r["id"])), 10, 0.1)


@needs_screen
@pytest.mark.parametrize("mode", ["same_runner", "after_restart"])
def test_ac3_delegate_ignores_preexisting_active_steps_on_resume(sdk, monkeypatch, mode):
    """AC3: stale status=1/2 steps already in conversations/<acp_sid>.db before delegate_send starts (same runner or after serve/runner restart via session/load) are ignored so the resumed turn finishes immediately with done."""

    agy_home = sdk.base / "agy_home"
    agy_home.mkdir()
    env_vars = dict(
        FLOTILLA_AGY_HOME=str(agy_home),
        FLOTILLA_AGY_DB_POLL_SECONDS="0.05",
        FLOTILLA_AGY_STUCK_STEP_SECONDS="30",
        FLOTILLA_DELEGATE_DEFAULT_TIMEOUT="4",
    )
    n, _, fid, tools = _caller(sdk, monkeypatch, **env_vars)

    r1 = tools.call("delegate", prompt="turn 1", wait_seconds=15)
    assert r1["status"] == "done", r1
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    conv_db = _conv_db_path(agy_home, acp_sid)

    if mode == "after_restart":
        assert post(sdk, f"/api/sessions/{n}/stop", timeout=30)[0] == 200
        assert sdk.wait_session(n, {"running": False}, timeout=15)["running"] is False
        assert sdk.stop_server() == 0
        start(sdk, **env_vars)
        assert cli(sdk, "resume", n, timeout=30).returncode == 0
        sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
        tools = connect(sdk, n)

    acp_config(sdk, prompt_replies={"1": "REPORT: resumed"})

    _set_db_steps(conv_db, [(1, 1), (2, 2)])

    r2 = tools.call("delegate_send", id=r1["id"], text="resume turn", wait_seconds=15)
    assert r2["status"] == "done", r2
    assert r2["answer"] == "REPORT: resumed", r2
    res = tools.call("delegate_result", id=r1["id"])
    assert res["status"] == "done" and res["answer"] == "REPORT: resumed", res
    assert _prompt_texts_for(sdk, acp_sid) == ["turn 1", "resume turn"]


@needs_screen
@pytest.mark.parametrize(
    ("step_status", "stuck_seconds", "poll_seconds"),
    [
        (1, "0.25", "0.05"),
        (2, "10", "0.02"),
    ],
)
def test_ac3_delegate_stuck_step_in_current_turn_finishes_done_without_timeout(
    sdk, monkeypatch, step_status, stuck_seconds, poll_seconds
):
    """AC3: when the current turn opens a status=1/2 step in conversations/<acp_sid>.db and returns a non-empty answer with no live non-mcp-tools command child under agy, delegate stops waiting after the quiet bound and finishes done instead of timing out."""

    agy_home, sid, fid, tools = _wake_caller(sdk, monkeypatch, poll=poll_seconds, stuck=stuck_seconds, timeout="3")

    r, acp_sid = _held_turn(sdk, tools, fid, "stuck step [hold_bare]")

    _emit_step(sdk, agy_home, acp_sid, "REPORT: step stuck", step_status)

    acp_op(sdk, acp_sid, {"op": "release"})

    _wait_for_end(tools, r, 10)
    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "done", res
    assert res["answer"] == "REPORT: step stuck", res
    assert res.get("error") is None, res
    assert _prompt_texts_for(sdk, acp_sid) == ["stuck step [hold_bare]"]
    assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: step stuck"
    assert wait_for(
        lambda: any('status="done"' in a and "REPORT: step stuck" in a for a in _delegate_alerts(sdk, sid, r["id"])),
        10,
        0.1,
    )


@needs_screen
def test_ac3_delegate_session_close_stdout_eof_preserves_clean_finish(sdk, monkeypatch):
    """AC3: when session/close closes stdout and exits the ACP subprocess immediately after a completed turn, delegate still finishes done with the turn answer and error=None rather than 'antigravity ended'."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    acp_config(
        sdk,
        prompt_replies={"1": "REPORT: clean finish"},
        close_on_session_close=True,
    )
    n, sid = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)
    tools = connect(sdk, n)

    res = tools.call("delegate", prompt="clean finish turn", wait_seconds=15)
    assert res["status"] == "done", res
    assert res.get("error") is None, res
    assert res["answer"] == "REPORT: clean finish", res

    acp_sid = _delegate_acp_sid(sdk, fid, res["id"])
    assert acp_requests(sdk, acp_sid, "session/close"), acp_requests(sdk, acp_sid)
    assert _delegates().delegate_transcript_answer(sdk.state, fid, res["id"]) == "REPORT: clean finish"
    assert wait_for(
        lambda: any(
            'status="done"' in a and "REPORT: clean finish" in a for a in _delegate_alerts(sdk, sid, res["id"])
        ),
        10,
        0.1,
    )


@needs_screen
def test_ac3_delegate_stuck_step_with_oob_message_still_delivers_oob_wake(sdk, monkeypatch):
    """AC3: when a DB step stays stuck after a non-empty initial turn and an OOB high-priority message arrives in brain/<acp_sid>/.system_generated/messages, expiring the quiet bound still delivers OOB_WAKE_PROMPT."""

    agy_home, sid, fid, tools = _wake_caller(
        sdk, monkeypatch, stuck="0.4", timeout="5", prompt_replies={"2": "REPORT: after oob wake"}
    )

    r, acp_sid = _held_turn(sdk, tools, fid, "stuck step oob [hold_bare]")

    _emit_step(sdk, agy_home, acp_sid, "REPORT: preliminary")

    acp_op(sdk, acp_sid, {"op": "release"})
    time.sleep(0.1)

    msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
    _write_message(
        msg_dir,
        undel_dir,
        "m-oob-stuck-1",
        priority="MESSAGE_PRIORITY_HIGH",
        sender=f"{acp_sid}/task-1",
        content="Background command finished while step was stuck.",
    )

    _wait_for_end(tools, r, 15)
    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "done", res
    assert res.get("error") is None, res
    assert res["answer"] == "REPORT: after oob wake", res
    assert _prompt_texts_for(sdk, acp_sid) == ["stuck step oob [hold_bare]", background.OOB_WAKE_PROMPT]

    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    wake_users = [rec for rec in recs if rec.get("type") == "user" and rec.get("internalWake") is True]
    assert len(wake_users) == 1, recs
    assert background.OOB_WAKE_PROMPT in json.dumps(wake_users[0])

    assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: after oob wake"
    assert wait_for(
        lambda: any(
            'status="done"' in a and "REPORT: after oob wake" in a for a in _delegate_alerts(sdk, sid, r["id"])
        ),
        10,
        0.1,
    )


@needs_screen
@pytest.mark.parametrize("clear_step", [True, False])
def test_ac3_delegate_long_running_background_command_outlasts_stuck_bound_and_wakes(sdk, monkeypatch, clear_step):
    """AC3: while a live non-mcp-tools child runs under agy longer than STUCK_STEP_SECONDS with quiet DB mtime, delegate keeps waiting and wakes with COMMAND_FINISHED_WAKE_PROMPT after the child exits (whether the DB step completes on exit or stays status=1)."""

    agy_home, sid, fid, tools = _wake_caller(
        sdk,
        monkeypatch,
        stuck="0.25",
        child_wait="10",
        timeout="10",
        prompt_replies={"2": "FINAL: all green"},
        prompt_usage=_PROMPT_USAGE,
    )

    initial_prompt = "run long background suite [hold_bare]"
    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, initial_prompt, "Started suite in background"
    )

    acp_op(sdk, acp_sid, {"op": "release"})

    # Past STUCK_STEP_SECONDS (0.25s) and DB_POLL_SECONDS*16 (0.8s) while child is still alive with no DB writes.
    time.sleep(0.85)
    mid = tools.call("delegate_result", id=r["id"])
    assert mid["status"] == "running", mid
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 1

    finish_op: dict = {"op": "finish_child", "pid": child_pid}
    if clear_step:
        finish_op["db_path"] = str(conv_db)
        finish_op["on_exit_db_steps"] = [[1, 3]]
    finished = acp_op(sdk, acp_sid, finish_op)
    assert finished.get("ok") is True and finished.get("returncode") == 0, finished

    _wait_for_end(tools, r, 15)
    res = tools.call("delegate_result", id=r["id"])
    assert res["status"] == "done", res
    assert res.get("error") is None, res
    assert res["answer"] == "FINAL: all green", res
    assert res["tokens"] == _TWO_PROMPTS
    assert _prompt_texts_for(sdk, acp_sid) == [initial_prompt, delegate.COMMAND_FINISHED_WAKE_PROMPT]

    recs = _delegate_jsonl_records(sdk, fid, r["id"])
    wake_users = [rec for rec in recs if rec.get("type") == "user" and rec.get("internalWake") is True]
    assert len(wake_users) == 1, recs
    assert delegate.COMMAND_FINISHED_WAKE_PROMPT in json.dumps(wake_users[0])

    assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "FINAL: all green"
    assert wait_for(
        lambda: any('status="done"' in a and "FINAL: all green" in a for a in _delegate_alerts(sdk, sid, r["id"])),
        10,
        0.1,
    )


def _terminate_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


@needs_screen
def test_ac3_delegate_live_child_without_active_step_does_not_block(sdk, monkeypatch):
    """AC3: a live non-mcp-tools child under agy with no active DB step of this turn (steps=[]) does not block; delegate finishes done immediately with its answer."""

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, stuck="0.25", child_wait="5", timeout="2.5")

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk,
        tools,
        fid,
        agy_home,
        "child without active step [hold_bare]",
        "REPORT: child ignored without step",
        status=None,
    )

    try:
        acp_op(sdk, acp_sid, {"op": "release"})
        _wait_for_end(tools, r, 10)
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "done", res
        assert res["answer"] == "REPORT: child ignored without step", res
        assert _prompt_texts_for(sdk, acp_sid) == ["child without active step [hold_bare]"]
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "REPORT: child ignored without step"
    finally:
        _terminate_pid(child_pid)


@needs_screen
@pytest.mark.serial
def test_ac3_delegate_forever_child_wakes_at_child_wait_and_finishes_done(sdk, monkeypatch):
    """AC3: with active DB step (1, 1) and a live child, delegate waits past STUCK_STEP_SECONDS, wakes at CHILD_WAIT_SECONDS with detach guidance, and when the reply makes tool calls (stopping the command) and the command exits, that reply is the final done answer with no extra wake."""

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, stuck="0.15", child_wait="0.35", timeout="10")

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "start dev server [hold_bare]", "Server up on :8000", timeout=20.0
    )

    try:
        acp_config(
            sdk,
            prompt_replies={
                "2": "Waiting times dropped 20%; server stopped",
            },
            prompt_updates={
                "2": [
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-stop-srv",
                        "name": "run_command",
                        "title": "Stop server",
                        "kind": "execute",
                        "status": "in_progress",
                        "rawInput": {"CommandLine": "kill $PID"},
                    },
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-stop-srv",
                        "status": "completed",
                        "rawOutput": "stopped\n",
                    },
                ],
            },
            prompt_prefix_delay=0.4,
        )
        t0 = time.monotonic()
        acp_op(sdk, acp_sid, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 2, 10, 0.02)
        _finish_child(sdk, acp_sid, child_pid, conv_db, [(1, 3)])
        _wait_for_end(tools, r, 15)
        elapsed = time.monotonic() - t0
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "done", res
        assert res["answer"] == "Waiting times dropped 20%; server stopped", res
        assert 0.3 <= elapsed < 6.0, elapsed

        prompts = _prompt_texts_for(sdk, acp_sid)
        assert len(prompts) == 2, prompts
        assert (
            "Command" in prompts[1]
            and "stop the command if you don't need it" in prompts[1]
            and "still waiting" in prompts[1]
        ), prompts[1]
        assert "restart it detached" in prompts[1] and "setsid nohup" in prompts[1], prompts[1]
        assert "WAITING" not in prompts[1], prompts[1]
        assert (
            _delegates().delegate_transcript_answer(sdk.state, fid, r["id"])
            == "Waiting times dropped 20%; server stopped"
        )
    finally:
        _terminate_pid(child_pid)


@needs_screen
@pytest.mark.serial
def test_ac3_delegate_forever_keeps_waiting_until_turn_timeout_keeping_answer(sdk, monkeypatch):
    """D7/AC3: while active step and live child remain after child_wait wakes, delegate keeps waiting across CHILD_WAIT_SECONDS caps regardless of reply text until turn timeout, preserving pre-wake answer with latest status note appended."""

    agy_home, _, fid, tools = _wake_caller(
        sdk,
        monkeypatch,
        child_wait="0.15",
        timeout="5",
        prompt_replies={str(turn): "Still waiting" for turn in range(2, 36)},
    )

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "forever build [hold_bare]", "Started build"
    )

    try:
        acp_op(sdk, acp_sid, {"op": "release"})
        _wait_for_end(tools, r, 10)
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "timeout", res
        expected = "Started build\n\n[Latest status: Still waiting]"
        assert res["answer"] == expected, res

        prompts = _prompt_texts_for(sdk, acp_sid)
        assert len(prompts) >= 3, prompts
        assert all(
            "Command" in p and "stop the command if you don't need it" in p and "still waiting" in p
            for p in prompts[1:]
        ), prompts
        assert all("WAITING" not in p for p in prompts[1:]), prompts
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == expected
    finally:
        _terminate_pid(child_pid)


@needs_screen
def test_ac3_delegate_stop_while_waiting_preserves_answer_and_status_note(sdk, monkeypatch):
    """AC3: stopping a delegate while waiting after a child_wait status reply returns stopped with pre-wake answer and latest status note appended."""

    agy_home, _, fid, tools = _wake_caller(
        sdk,
        monkeypatch,
        child_wait="0.3",
        timeout="10",
        prompt_replies={"2": "I’m waiting for the tests", "3": "I’m waiting for the tests"},
    )

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "forever build [hold_bare]", "Started build"
    )

    try:
        acp_op(sdk, acp_sid, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 2, 10, 0.02)
        time.sleep(0.15)
        tools.call("delegate_stop", id=r["id"])
        _wait_for_end(tools, r, 10)
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "stopped", res
        expected = "Started build\n\n[Latest status: I’m waiting for the tests]"
        assert res["answer"] == expected, res
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == expected
    finally:
        _terminate_pid(child_pid)


@needs_screen
@pytest.mark.serial
@pytest.mark.parametrize(
    "wake_reply,expected_answer", [("FINAL: command output", "FINAL: command output"), ("", "Server starting")]
)
def test_ac3_delegate_forever_finished_step_during_child_wait_still_finishes_done(
    sdk, monkeypatch, wake_reply, expected_answer
):
    """AC3: if the child exits and another step (2, 3) completes alongside (1, 3) mid-child_wait reply with no tool calls, the child_wait reply stays a status note and delegate sends one COMMAND_FINISHED_WAKE_PROMPT whose non-empty reply becomes the final done answer, while an empty wake reply drops the status note and keeps the pre-wake answer."""

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, stuck="0.15", child_wait="0.3", timeout="10")

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "start dev server [hold_bare]", "Server starting", timeout=20.0
    )

    try:
        acp_config(
            sdk,
            prompt_replies={
                "2": "Still waiting for command",
                "3": wake_reply,
            },
            prompt_prefix_updates=[{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ""}}],
            prompt_prefix_delay=0.4,
        )
        t0 = time.monotonic()
        acp_op(sdk, acp_sid, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 2, 10, 0.02)
        _finish_child(sdk, acp_sid, child_pid, conv_db, [(1, 3), (2, 3)])
        _wait_for_end(tools, r, 10)
        elapsed = time.monotonic() - t0
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "done", res
        assert res["answer"] == expected_answer, res
        assert "Still waiting for command" not in res["answer"], res
        assert elapsed < 4.0, elapsed

        prompts = _prompt_texts_for(sdk, acp_sid)
        assert len(prompts) == 3, prompts
        assert (
            "Command" in prompts[1]
            and "stop the command if you don't need it" in prompts[1]
            and "still waiting" in prompts[1]
        ), prompts[1]
        assert delegate.COMMAND_FINISHED_WAKE_PROMPT in prompts[2], prompts[2]
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == expected_answer
    finally:
        _terminate_pid(child_pid)


@needs_screen
def test_ac3_delegate_child_wait_then_command_exits_wakes_oob_and_replaces_status_note(sdk, monkeypatch):
    """AC3: _child_wait_prompt formats large waits in integer min without WAITING; when child stays alive across child_wait (recording status note) and exits during the next wait cap, delegate wakes with COMMAND_FINISHED_WAKE_PROMPT and replaces pre-wake answer and status note with the final answer."""

    prompt_msg = delegate._child_wait_prompt("cmd", 6000)
    assert "100 min" in prompt_msg and "1e+02" not in prompt_msg, prompt_msg
    assert "stop the command if you don't need it" in prompt_msg and "still waiting" in prompt_msg, prompt_msg
    assert "WAITING" not in prompt_msg, prompt_msg

    agy_home, _, fid, tools = _wake_caller(
        sdk,
        monkeypatch,
        stuck="0.15",
        child_wait="0.6",
        timeout="10",
        prompt_replies={
            "2": "Still running pytest (40/100)",
            "3": "FINAL: 100 passed",
        },
    )

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "long pytest run [hold_bare]", "Started pytest", timeout=20.0
    )

    try:
        acp_op(sdk, acp_sid, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 2, 10, 0.02)
        time.sleep(0.2)
        _finish_child(sdk, acp_sid, child_pid, conv_db, [(1, 3)])
        _wait_for_end(tools, r, 10)
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "done", res
        assert res["answer"] == "FINAL: 100 passed", res

        prompts = _prompt_texts_for(sdk, acp_sid)
        assert len(prompts) == 3, prompts
        assert (
            "Command" in prompts[1]
            and "stop the command if you don't need it" in prompts[1]
            and "still waiting" in prompts[1]
        ), prompts[1]
        assert delegate.COMMAND_FINISHED_WAKE_PROMPT in prompts[2], prompts[2]
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "FINAL: 100 passed"
    finally:
        _terminate_pid(child_pid)


@needs_screen
@pytest.mark.serial
def test_ac3_delegate_child_wait_status_note_clearing_and_transcript_parity(sdk, monkeypatch):
    """D7/AC3: child_wait status note clears when a new active step supersedes it or a later child_wait finishes empty done, and is preserved if ACP exits unexpectedly."""

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, stuck="10", child_wait="0.2", timeout="5")

    def _start_waiting_delegate(prompt_text):
        return _child_turn(sdk, tools, fid, agy_home, prompt_text, "Initial answer")

    # 1a: old command stopped + new active step & internal subagent running -> child_wait reply updates status note while keeping pre-wake answer
    acp_config(sdk)
    r1, sid1, db1, pid1 = _start_waiting_delegate("step 2 timeout [hold_bare]")
    try:
        step_ready = sdk.base / "step-2-ready"
        acp_config(
            sdk,
            prompt_replies={"2": "Still waiting", "3": "Stopped old command, running step 2"},
            prompt_prefix_updates=[{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ""}}],
            prompt_gates={"3": str(step_ready)},
        )
        acp_op(sdk, sid1, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, sid1) / "inbox.jsonl")) >= 3, 10, 0.02)
        _finish_child(sdk, sid1, pid1, db1, [(1, 3), (2, 1)])
        _, _, sub_dir1, _ = _brain_dirs(agy_home, sid1)
        _write_subagent(sub_dir1, "sub-2", "SUBAGENT_STATE_ALIVE")
        _set_db_steps(_conv_db_path(agy_home, "sub-2"), [(1, 1)])
        step_ready.touch()
        _wait_for_end(tools, r1, 15)
        res1 = tools.call("delegate_result", id=r1["id"])
        assert res1["status"] == "timeout", res1
        expected1 = "Initial answer\n\n[Latest status: Stopped old command, running step 2]"
        assert res1["answer"] == expected1, res1
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r1["id"]) == expected1
    finally:
        _terminate_pid(pid1)

    # 1b: later child_wait (command exited) returns "" and subsequent COMMAND_FINISHED_WAKE_PROMPT returns "" -> drops status note, returns pre-wake answer
    acp_config(sdk)
    r2, sid2, db2, pid2 = _start_waiting_delegate("empty final wake [hold_bare]")
    try:
        child_done = sdk.base / "child-done"
        acp_config(
            sdk,
            prompt_replies={"2": "Still waiting", "3": "", "4": ""},
            prompt_prefix_updates=[{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ""}}],
            prompt_gates={"3": str(child_done)},
        )
        acp_op(sdk, sid2, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, sid2) / "inbox.jsonl")) >= 3, 10, 0.02)
        _finish_child(sdk, sid2, pid2, db2, [(1, 3)])
        child_done.touch()
        _wait_for_end(tools, r2, 10)
        res2 = tools.call("delegate_result", id=r2["id"])
        assert res2["status"] == "done", res2
        assert res2["answer"] == "Initial answer", res2
        prompts2 = _prompt_texts_for(sdk, sid2)
        assert len(prompts2) == 4, prompts2
        assert delegate.COMMAND_FINISHED_WAKE_PROMPT in prompts2[3], prompts2
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r2["id"]) == "Initial answer"
    finally:
        _terminate_pid(pid2)

    # 2: ACP exits unexpectedly while waiting after recording status note -> preserves pre-wake answer + status note
    acp_config(sdk, prompt_replies={"2": "Still waiting"})
    r3, sid3, _db3, pid3 = _start_waiting_delegate("unexpected exit [hold_bare]")
    try:
        acp_op(sdk, sid3, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, sid3) / "inbox.jsonl")) >= 2, 10, 0.02)
        time.sleep(0.15)
        acp_op(sdk, sid3, {"op": "exit", "code": 1})
        _wait_for_end(tools, r3, 10)
        res3 = tools.call("delegate_result", id=r3["id"])
        assert res3["status"] == "failed", res3
        expected3 = "Initial answer\n\n[Latest status: Still waiting]"
        assert res3["answer"] == expected3, res3
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r3["id"]) == expected3
    finally:
        _terminate_pid(pid3)


@needs_screen
@pytest.mark.serial
def test_ac3_delegate_detached_process_does_not_block_completion(sdk, monkeypatch):
    """AC3: _child_wait_prompt instructs detached restart, and a reparented detached process outside the ACP tree does not block completion once the child_wait reply makes tool calls and the turn's step finishes."""
    import os
    import subprocess
    import sys

    prompt_msg = delegate._child_wait_prompt("cmd", 600)
    assert "restart it detached" in prompt_msg and "setsid nohup" in prompt_msg, prompt_msg

    agy_home, _, fid, tools = _wake_caller(sdk, monkeypatch, stuck="0.15", child_wait="0.3", timeout="10")

    r, acp_sid, conv_db, child_pid = _child_turn(
        sdk, tools, fid, agy_home, "start detached server [hold_bare]", "Starting server", timeout=20.0
    )

    detached_pid = None
    try:
        acp_config(
            sdk,
            prompt_replies={
                "2": "Detached server running",
            },
            prompt_updates={
                "2": [
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-detach-srv",
                        "name": "run_command",
                        "title": "Restart detached",
                        "kind": "execute",
                        "status": "in_progress",
                        "rawInput": {"CommandLine": "setsid nohup server &"},
                    },
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-detach-srv",
                        "status": "completed",
                        "rawOutput": "started\n",
                    },
                ],
            },
            prompt_prefix_delay=0.4,
        )
        t0 = time.monotonic()
        acp_op(sdk, acp_sid, {"op": "release"})
        assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 2, 10, 0.02)

        pid_file = sdk.base / "detached.pid"
        detached_code = (
            "import os, pathlib, select, sys\n"
            "pid = os.fork()\n"
            "if pid > 0:\n"
            "    pathlib.Path(sys.argv[1]).write_text(str(pid))\n"
            "    os._exit(0)\n"
            "select.select([], [], [], float(sys.argv[2]))\n"
        )
        subprocess.run(
            [sys.executable, "-c", detached_code, str(pid_file), "20.0"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            check=True,
        )
        detached_pid = int(pid_file.read_text().strip())
        os.kill(detached_pid, 0)

        _finish_child(sdk, acp_sid, child_pid, conv_db, [(1, 3), (2, 3)])
        _wait_for_end(tools, r, 10)
        elapsed = time.monotonic() - t0
        res = tools.call("delegate_result", id=r["id"])
        assert res["status"] == "done", res
        assert res["answer"] == "Detached server running", res
        assert elapsed < 4.0, elapsed

        os.kill(detached_pid, 0)
        stat_text = open(f"/proc/{detached_pid}/stat").read()
        assert stat_text.rsplit(")", 1)[1].split()[0] not in ("Z", "X"), stat_text

        prompts = _prompt_texts_for(sdk, acp_sid)
        assert len(prompts) == 2, prompts
        assert "restart it detached" in prompts[1] and "setsid nohup" in prompts[1], prompts[1]
        assert _delegates().delegate_transcript_answer(sdk.state, fid, r["id"]) == "Detached server running"
    finally:
        _terminate_pid(child_pid)
        if detached_pid is not None:
            _terminate_pid(detached_pid)


# ---- D4 & D5: Queued delegate_send while running & race-safe turn_seq


def test_d4_d5_call_delegate_send_while_running_queues_with_turn_seq_and_preserves_waiter(tmp_path, monkeypatch):
    """D4/D5: call_delegate_send while running does NOT raise 'is still running', preserves server.delegate_waiters, increments turn_seq before runner_call, and passes turn_seq."""

    server, _, _ = _make_app(tmp_path, monkeypatch)
    _, _, existing_waiter = _running_delegates(server, tmp_path, monkeypatch, ["d1"], prompt="turn 1")

    observed: list[tuple[dict, int | None]] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        observed.append((dict(request), srv.delegate_turn_seqs.get("d1")))
        return {"ok": True, "queued": True, "turn_seq": request.get("turn_seq")}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    rc, msg = asyncio.run(
        tool_ops.answer_tool(
            server,
            "caller",
            {"tool": "delegate_send", "args": {"id": "d1", "text": "also check B", "wait_seconds": 0}},
        )
    )
    assert rc == 0, msg
    assert len(observed) == 1
    req, seq_during_call = observed[0]
    assert req["op"] == "delegate_send"
    assert req.get("turn_seq") == 2, req
    assert seq_during_call == 2
    assert server.delegate_waiters["d1"] is existing_waiter
    assert [e for e in server.log.events if e["type"] == "delegate_send"]


def test_d5_turn_seq_stale_delegate_end_ignored_and_synthetic_accepted(tmp_path, monkeypatch):
    """D5: take_delegate_end ignores stale delegate_end (turn_seq < current), accepts matching turn_seq and synthetic ends without turn_seq, and clears delegate_turn_seqs."""

    server, _, _ = _make_app(tmp_path, monkeypatch)
    sid, _, w1 = _running_delegates(server, tmp_path, monkeypatch, ["d1", "d2"], seq=2)

    # Stale turn_seq=1 must be ignored
    sdk_mod.take_delegate_end(
        server,
        sid,
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "turn_seq": 1,
            "tokens": {"input": 5, "output": 5},
            "duration": 0.5,
            "files_changed": [],
            "answer_head": "stale turn 1",
            "error": None,
        },
    )
    assert server.log.board["delegates"]["d1"]["status"] == "running"
    assert not w1.is_set()
    assert server.delegate_turn_seqs.get("d1") == 2

    # Up-to-date turn_seq=2 is accepted and clears turn_seq
    sdk_mod.take_delegate_end(
        server,
        sid,
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "turn_seq": 2,
            "turns_added": 2,
            "tokens": {"input": 10, "output": 10},
            "duration": 1.2,
            "files_changed": ["a.py"],
            "answer_head": "final turn 2",
            "error": None,
        },
    )
    assert server.log.board["delegates"]["d1"]["status"] == "done"
    assert w1.is_set()
    assert "d1" not in server.delegate_turn_seqs

    # Synthetic delegate_end without turn_seq is accepted and clears turn_seq
    w2 = asyncio.Event()
    server.delegate_waiters["d2"] = w2
    server.delegate_turn_seqs["d2"] = 3
    sdk_mod.take_delegate_end(
        server,
        sid,
        {
            "type": "delegate_end",
            "id": "d2",
            "status": "stopped",
            "duration": 0.3,
            "error": None,
        },
    )
    assert server.log.board["delegates"]["d2"]["status"] == "stopped"
    assert w2.is_set()
    assert "d2" not in server.delegate_turn_seqs


def test_d5_failed_queued_delegate_send_restores_turn_seq_and_keeps_running(tmp_path, monkeypatch):
    """D5: when a queued delegate_send fails runner_call while turn 1 is still running, turn_seq is restored and running_delegates / delegate_waiters / running status are kept intact."""

    server, client, _ = _make_app(tmp_path, monkeypatch)
    _, fake_link, waiter = _running_delegates(server, tmp_path, monkeypatch, ["d1"], prompt="running task")

    async def fail_runner_call(srv, session, request, *args, **kwargs):
        return {"ok": False, "error": "runner busy error"}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fail_runner_call)

    rc, msg = asyncio.run(
        tool_ops.answer_tool(
            server,
            "caller",
            {"tool": "delegate_send", "args": {"id": "d1", "text": "followup 1", "wait_seconds": 0}},
        )
    )
    assert rc == 2 and "runner busy error" in msg, (rc, msg)
    assert server.delegate_turn_seqs.get("d1") == 1
    assert "d1" in fake_link.running_delegates
    assert server.delegate_waiters.get("d1") is waiter
    assert server.log.board["delegates"]["d1"]["status"] == "running"

    r_api = _post_followup(client, "followup 2")
    assert r_api.status_code == 409
    assert server.delegate_turn_seqs.get("d1") == 1
    assert "d1" in fake_link.running_delegates
    assert server.delegate_waiters.get("d1") is waiter
    assert server.log.board["delegates"]["d1"]["status"] == "running"


def test_d5_subagents_send_while_running_queues_with_send_id_and_composer_helper(tmp_path, monkeypatch):
    """D5: POST /subagents/{id}/send on a running delegate queues via mid-turn hook (expect_running=True, unique 's<n>' send_ids, preserving delegate_waiters), on an idle delegate sends turn_seq + 'd-<id>-<seq>', and AgentsTab enables sending to a running delegate with Antigravity queue helper text."""

    server, client, _ = _make_app(tmp_path, monkeypatch)
    _, fake_link, waiter = _running_delegates(server, tmp_path, monkeypatch, ["d1"], prompt="running task")

    calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        calls.append(dict(request))
        if request.get("expect_running"):
            return {"ok": True, "queued": True, "id": "d1", "status": "running"}
        return {"ok": True, "queued": False, "id": "d1", "status": "running", "turn_seq": request.get("turn_seq")}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    queued_ids = []
    for text in ("ui followup 1", "ui followup 2"):
        response = _post_followup(client, text)
        assert response.status_code == 200, response.text
        body = response.json()
        assert calls[-1]["op"] == "delegate_send"
        assert calls[-1].get("expect_running") is True
        assert str(calls[-1].get("send_id", "")).startswith("s"), calls[-1]
        assert body["id"] == calls[-1]["send_id"]
        assert body["id"] not in queued_ids
        queued_ids.append(body["id"])
        assert body["via"] == "hook"
        assert body["state"] == "queued"
        assert body["sent_ts"] is None
        assert server.delegate_waiters["d1"] is waiter

    # Idle follow-up after delegate_end uses turn_seq + f"d-d1-{next_seq}"
    server.log.append(
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "turns_added": 1,
            "tokens": {},
            "duration": 0.5,
            "answer_head": "done",
            "files_changed": [],
            "error": None,
        }
    )
    fake_link.running_delegates.clear()

    r3 = _post_followup(client, "ui idle followup")
    assert r3.status_code == 200, r3.text
    b3 = r3.json()
    assert calls[-1]["op"] == "delegate_send"
    assert not calls[-1].get("expect_running")
    seq = calls[-1]["turn_seq"]
    assert isinstance(seq, int) and seq >= 1, calls[-1]
    assert calls[-1]["send_id"] == f"d-d1-{seq}", calls[-1]
    assert b3["id"] == f"d-d1-{seq}"
    assert b3["via"] == "hook"
    assert b3["state"] == "sent"
    assert b3["sent_ts"] is not None

    # AgentsTab AgentComposer allows sending to a running delegate with shared queue help
    agents_tab_src = (REPO / "frontend" / "src" / "entities" / "sessions" / "AgentsTab.tsx").read_text(encoding="utf-8")
    assert "Queued for this delegate" in agents_tab_src


@needs_screen
def test_d4_delegate_send_while_running_queues_and_returns_turn2_answer(sdk, monkeypatch):
    """D4: calling delegate_send(wait_seconds=60) while turn 1 is still running queues turn 2, executes in the same ACP session without emitting an early delegate_end, returns turn 2's answer, and delivers one alert with turn 2's answer."""
    import concurrent.futures

    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1, acp_sid = _held_turn(sdk, tools, fid, "turn 1 [hold]", wait_seconds=0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            tools.call,
            "delegate_send",
            id=r1["id"],
            text="also check B",
            wait_seconds=60,
        )
        # Allow delegate_send RPC to reach the runner and queue turn 2 while turn 1 is held
        quiet(0.6)
        assert [e for e in events_of(sdk, "delegate_end") if e.get("id") == r1["id"]] == []

        acp_op(sdk, acp_sid, {"op": "release"})
        r2 = fut.result(timeout=20)

    assert r2["status"] == "done", r2
    assert "ack: also check B" in r2["answer"], r2
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 2
    assert len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) == 2

    assert wait_for(lambda: len(_delegate_alerts(sdk, sid, r1["id"])) == 1, 10, 0.1)
    quiet(0.5)
    alerts = _delegate_alerts(sdk, sid, r1["id"])
    assert len(alerts) == 1, alerts
    assert 'status="done"' in alerts[0] and "ack: also check B" in alerts[0], alerts[0]


@needs_screen
def test_d4_delegate_send_multiple_followups_fifo_and_accumulates_metrics(sdk, monkeypatch):
    """D4: multiple follow-ups queued while running execute in FIFO order and accumulate turns, tokens, duration, and files_changed across the entire batch."""

    n, sid, fid, tools = _caller(sdk, monkeypatch)
    work = sdk.base / "batch_work"
    work.mkdir()
    f1 = str(work / "one.py")
    f2 = str(work / "two.py")

    acp_config(sdk, write_wait=0.2)
    r1 = tools.call("delegate", prompt="fifo first [usage] [hold]", access="edit", cwd=str(work), wait_seconds=0)
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    q2 = tools.call("delegate_send", id=r1["id"], text=f"[write_file:{f1}] [usage]", wait_seconds=0)
    q3 = tools.call("delegate_send", id=r1["id"], text=f"[write_file:{f2}] [usage]", wait_seconds=0)
    assert q2["status"] == "running" and q3["status"] == "running"

    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: tools.call("delegate_result", id=r1["id"])["status"] == "done", 20, 0.1)

    prompts = _prompt_texts_for(sdk, acp_sid)
    assert len(prompts) == 3, prompts
    assert "fifo first" in prompts[0]
    assert f"write_file:{f1}" in prompts[1]
    assert f"write_file:{f2}" in prompts[2]

    res = tools.call("delegate_result", id=r1["id"])
    assert f"wrote: {f2}" in res["answer"]
    assert "one.py" in res["files_changed"] and "two.py" in res["files_changed"], res["files_changed"]
    assert res["duration"] >= 0.4, res["duration"]

    listed = {d["id"]: d for d in tools.call("delegates", all=True)}
    assert listed[r1["id"]]["turns"] == 3, listed[r1["id"]]
    # [usage] in acp_fake emits usage per turn; 3 turns must accumulate > 1 turn's tokens
    assert listed[r1["id"]]["tokens"]["output"] > 0
    assert listed[r1["id"]]["tokens"]["input"] > 0

    end_evs = [e for e in events_of(sdk, "delegate_end") if e.get("id") == r1["id"]]
    assert len(end_evs) == 1, end_evs
    assert end_evs[0].get("turns_added") == 3, end_evs[0]


@needs_screen
def test_d5_delegate_stop_clears_queued_followups(sdk, monkeypatch):
    """D5: calling delegate_stop while follow-ups are queued clears the queued follow-ups, cancels the active turn, and ends with status='stopped'."""

    n, sid, fid, tools = _caller(sdk, monkeypatch)

    r1 = tools.call("delegate", prompt="turn 1 [hold]", wait_seconds=0)
    acp_sid = _delegate_acp_sid(sdk, fid, r1["id"])
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    tools.call("delegate_send", id=r1["id"], text="never execute this followup", wait_seconds=0)
    stopped = tools.call("delegate_stop", id=r1["id"])
    assert stopped["status"] == "stopped"
    assert wait_for(lambda: tools.call("delegate_result", id=r1["id"])["status"] == "stopped", 10, 0.1)
    quiet(0.5)
    assert len(_prompt_texts_for(sdk, acp_sid)) == 1
    assert wait_for(lambda: any('status="stopped"' in a for a in _delegate_alerts(sdk, sid, r1["id"])), 10, 0.1)


@needs_screen
def test_d5_failed_and_timeout_turn1_clear_queued_followups(sdk, monkeypatch):
    """D5: if turn 1 ends with failed or timeout while follow-ups are queued, queued follow-ups are cleared and not executed."""

    n, _, fid, tools = _caller(sdk, monkeypatch, FLOTILLA_DELEGATE_DEFAULT_TIMEOUT="2")

    # 1. Timeout clears queued follow-up
    r_to = tools.call("delegate", prompt="timeout turn 1 [hold]", wait_seconds=0)
    acp_sid_to = _delegate_acp_sid(sdk, fid, r_to["id"])
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid_to) / "inbox.jsonl")) >= 1, 10, 0.05)
    tools.call("delegate_send", id=r_to["id"], text="must not run after timeout", wait_seconds=0)
    assert wait_for(lambda: tools.call("delegate_result", id=r_to["id"])["status"] == "timeout", 15, 0.1)
    quiet(0.4)
    assert len(_prompt_texts_for(sdk, acp_sid_to)) == 1

    # 2. Failed turn (write in read mode) clears queued follow-up
    r_fail = tools.call("delegate", prompt="fail turn 1 [hold]", access="read", wait_seconds=0)
    acp_sid_fail = _delegate_acp_sid(sdk, fid, r_fail["id"])
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid_fail) / "inbox.jsonl")) >= 1, 10, 0.05)
    tools.call("delegate_send", id=r_fail["id"], text="must not run after fail", wait_seconds=0)
    bad_path = str(sdk.base / "illegal.py")
    acp_op(
        sdk,
        acp_sid_fail,
        {
            "op": "emit",
            "notifications": [
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-bad",
                    "name": "write_file",
                    "title": "Write illegal",
                    "kind": "edit",
                    "status": "in_progress",
                    "rawInput": {"TargetFile": bad_path},
                }
            ],
        },
    )
    assert wait_for(lambda: tools.call("delegate_result", id=r_fail["id"])["status"] == "failed", 10, 0.1)
    quiet(0.4)
    assert len(_prompt_texts_for(sdk, acp_sid_fail)) == 1


def test_d5_stale_delegate_end_deltas_preserved_and_fail_delegate_launch_recovers(tmp_path, monkeypatch):
    """D5: take_delegate_end buffers stale turn_seq=1 deltas until turn_seq=2 arrives, and fail_delegate_launch folds buffered stale delegate_end ('failed' or 'done') instead of leaving the delegate running."""

    server, _, _ = _make_app(tmp_path, monkeypatch)
    try:
        sid, _, w1 = _running_delegates(server, tmp_path, monkeypatch, ["d1", "d2", "d3"], seq=2)

        accepted_stale = sdk_mod.take_delegate_end(
            server,
            sid,
            {
                "type": "delegate_end",
                "id": "d1",
                "status": "done",
                "turn_seq": 1,
                "turns_added": 1,
                "turn_tokens": {"input": 12, "output": 8},
                "turn_duration": 1.25,
                "turn_files_changed": ["a.py", "shared.py"],
                "answer_head": "turn 1 done",
                "error": None,
            },
        )
        assert accepted_stale is False
        assert not w1.is_set()
        assert server.log.board["delegates"]["d1"]["status"] == "running"
        assert [a for a in server.pending_alerts if a.get("meta", {}).get("id") == "d1"] == []

        accepted_final = sdk_mod.take_delegate_end(
            server,
            sid,
            {
                "type": "delegate_end",
                "id": "d1",
                "status": "done",
                "turn_seq": 2,
                "turns_added": 1,
                "turn_tokens": {"input": 20, "output": 10},
                "turn_duration": 0.75,
                "turn_files_changed": ["shared.py", "b.py"],
                "answer_head": "turn 2 done",
                "error": None,
            },
        )
        assert accepted_final is True
        assert w1.is_set()
        assert "d1" not in server.delegate_turn_seqs
        assert len([a for a in server.pending_alerts if a.get("meta", {}).get("id") == "d1"]) == 1
        for board in (server.log.board, fold(server.log.events)):
            d1 = board["delegates"]["d1"]
            assert d1["status"] == "done"
            assert d1["turns"] == 2
            assert d1["tokens"] == {"input": 32, "output": 18}
            assert d1["duration"] == pytest.approx(2.0)
            assert d1["files_changed"] == ["a.py", "shared.py", "b.py"]
            assert d1["answer_head"] == "turn 2 done"

        # 2. fail_delegate_launch folds a buffered stale "failed" delegate_end (turn_seq == prev_turn_seq)
        w2 = asyncio.Event()
        server.delegate_waiters["d2"] = w2
        server.delegate_turn_seqs["d2"] = 1
        prev_state = sdk_mod.delegate_send_snapshot(server.log.board["delegates"]["d2"])
        server.delegate_turn_seqs["d2"] = 2
        server.log.append({"type": "delegate_send", "id": "d2", "prompt_head": "followup"})

        assert (
            sdk_mod.take_delegate_end(
                server,
                sid,
                {
                    "type": "delegate_end",
                    "id": "d2",
                    "status": "failed",
                    "turn_seq": 1,
                    "turns_added": 1,
                    "turn_tokens": {"input": 7, "output": 3},
                    "turn_duration": 0.4,
                    "turn_files_changed": ["c.py"],
                    "error": "turn 1 boom",
                },
            )
            is False
        )
        assert server.log.board["delegates"]["d2"]["status"] == "running"
        assert not w2.is_set()

        sdk_mod.fail_delegate_launch(
            server,
            "caller",
            server.log.board["sessions"]["caller"],
            "d2",
            "runner busy",
            prev_state=prev_state,
            prev_turn_seq=1,
        )
        assert w2.is_set()
        assert "d2" not in server.delegate_turn_seqs
        assert "d2" not in server.delegate_stale_deltas
        d2_alerts = [a for a in server.pending_alerts if a.get("meta", {}).get("id") == "d2"]
        assert len(d2_alerts) == 1 and d2_alerts[0]["meta"]["status"] == "failed"
        for board in (server.log.board, fold(server.log.events)):
            d2 = board["delegates"]["d2"]
            assert d2["status"] == "failed"
            assert d2["error"] == "turn 1 boom"
            assert d2["turns"] == 1
            assert d2["tokens"] == {"input": 7, "output": 3}
            assert d2["duration"] == pytest.approx(0.4)
            assert d2["files_changed"] == ["c.py"]

        # 3. Failed delegate_send via tool_ops after buffered stale "done" delegate_end folds it cleanly
        w3 = asyncio.Event()
        server.delegate_waiters["d3"] = w3
        server.delegate_turn_seqs["d3"] = 1

        async def fail_with_buffered_done(srv, session, request, *args, **kwargs):
            sdk_mod.take_delegate_end(
                srv,
                sid,
                {
                    "type": "delegate_end",
                    "id": "d3",
                    "status": "done",
                    "turn_seq": 1,
                    "turns_added": 1,
                    "turn_tokens": {"input": 5, "output": 4},
                    "turn_duration": 0.6,
                    "turn_files_changed": ["d.py"],
                    "answer_head": "turn 1 finished",
                    "error": None,
                },
            )
            return {"ok": False, "error": "runner busy"}

        for mod in (sdk_mod, control, sends, tool_ops):
            monkeypatch.setattr(mod, "runner_call", fail_with_buffered_done)

        rc, msg = asyncio.run(
            tool_ops.answer_tool(
                server,
                "caller",
                {"tool": "delegate_send", "args": {"id": "d3", "text": "followup", "wait_seconds": 0}},
            )
        )
        assert rc == 2 and "runner busy" in msg, (rc, msg)
        assert w3.is_set()
        assert "d3" not in server.delegate_turn_seqs
        assert "d3" not in server.delegate_stale_deltas
        d3_alerts = [a for a in server.pending_alerts if a.get("meta", {}).get("id") == "d3"]
        assert len(d3_alerts) == 1 and d3_alerts[0]["meta"]["status"] == "done"
        for board in (server.log.board, fold(server.log.events)):
            d3 = board["delegates"]["d3"]
            assert d3["status"] == "done"
            assert d3["turns"] == 1
            assert d3["tokens"] == {"input": 5, "output": 4}
            assert d3["duration"] == pytest.approx(0.6)
            assert d3["files_changed"] == ["d.py"]
            assert d3["answer_head"] == "turn 1 finished"
    finally:
        server.log.db.close()


def _launch_caller(tmp_path, monkeypatch):
    """Create an isolated caller with a connected runner and no delegate metadata."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    (tmp_path / "caller").mkdir()
    _, sid = add_session(server, tmp_path, "caller", context={})
    return server, sid


def _launch_ends(server):
    """Return all terminal events in publication order."""
    return [e for e in server.log.events if e["type"] == "delegate_end"]


def test_reconcile_during_launch(tmp_path, monkeypatch):
    """D1, D2, D4. Protect only the pending launch until acknowledgement."""
    server, sid = _launch_caller(tmp_path, monkeypatch)

    async def acknowledge(*args, **kwargs):
        """Report an empty subscription before acknowledging each launch."""
        sdk_mod.reconcile_delegates(server, sid, [])
        return {"ok": True}

    async def launch():
        """Launch a delegate through the controlled runner."""
        await control.start_delegate(server, "caller", prompt="inspect", call_runner=acknowledge)

    asyncio.run(launch())
    assert server.log.board["delegates"]["d1"]["status"] == "running"
    assert _launch_ends(server) == []
    asyncio.run(launch())
    assert [(e["id"], e["status"]) for e in _launch_ends(server)] == [("d1", "stopped")]
    assert server.log.board["delegates"]["d2"]["status"] == "running"
    sdk_mod.take_delegate_end(
        server, sid, {"type": "delegate_end", "id": "d2", "status": "done", "answer_head": "ok", "turn_seq": 1}
    )
    assert [(e["id"], e["status"], e.get("answer_head")) for e in _launch_ends(server)[1:]] == [
        ("d2", "done", "ok")
    ]


def test_reconcile_after_serve_restart(tmp_path, monkeypatch):
    """D2. Stop a running orphan once on a fresh serve."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    sid, _, _ = _running_delegates(server, tmp_path, monkeypatch, ["d1"])
    fresh = type(server)(server.config)
    sdk_mod.reconcile_delegates(fresh, sid, [])
    sdk_mod.reconcile_delegates(fresh, sid, [])
    assert [(e["id"], e["status"]) for e in _launch_ends(fresh)] == [("d1", "stopped")]


def test_reconcile_after_launch_cancellation(tmp_path, monkeypatch):
    """D4. Let the next empty snapshot stop an unacknowledged cancelled launch."""
    server, sid = _launch_caller(tmp_path, monkeypatch)

    async def cancel(*args, **kwargs):
        """Cancel the start while its runner response is pending."""
        asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
        await asyncio.Future()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control.start_delegate(server, "caller", prompt="inspect", call_runner=cancel))
    assert _launch_ends(server) == []
    sdk_mod.reconcile_delegates(server, sid, [])
    assert [(e["id"], e["status"]) for e in _launch_ends(server)] == [("d1", "stopped")]


@pytest.mark.parametrize("worktree, accepted", [(False, False), (True, False), (True, True)])
def test_reconcile_before_launch_reply(tmp_path, monkeypatch, worktree, accepted):
    """D3, D5. Keep the worktree on success and roll back on an explicit refusal."""
    from test_ctl_new import git

    server, sid = _launch_caller(tmp_path, monkeypatch)
    repo = tmp_path / "caller"
    if worktree:
        git("init", "-q", "-b", "main", cwd=repo)
        git("commit", "--allow-empty", "-m", "initial", cwd=repo)

    async def reply(*args, **kwargs):
        """Reconcile while the runner is handling the start request."""
        sdk_mod.reconcile_delegates(server, sid, [])
        if worktree:
            assert server.log.board["delegates"]["d1"]["status"] == "running"
        return {"ok": True} if accepted else {"ok": False, "error": "refused"}

    launch = control.start_delegate(server, "caller", prompt="inspect", worktree=worktree, call_runner=reply)
    if accepted:
        asyncio.run(launch)
        assert _launch_ends(server) == []
        row = server.log.board["delegates"]["d1"]
        assert row["status"] == "running"
        assert Path(row["cwd"]) != repo
        assert git("branch", "--show-current", cwd=row["cwd"]) == row["worktree"]["branch"]
    else:
        with pytest.raises(control.Refused, match="^refused$"):
            asyncio.run(launch)
        assert [(e["id"], e["status"], e["error"]) for e in _launch_ends(server)] == [("d1", "failed", "refused")]
        if worktree:
            assert git("branch", "--format=%(refname:short)", cwd=repo) == "main"
            trees = git("worktree", "list", "--porcelain", cwd=repo).splitlines()
            assert [line for line in trees if line.startswith("worktree ")] == [f"worktree {repo}"]
            assert not list((server.config.home / "worktrees").glob("*"))
