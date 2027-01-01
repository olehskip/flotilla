"""Cross-driver delegate contract and permissions (specs/general-delegate.md)."""

import asyncio
import inspect
import json
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from acp_fake import acp_requests, install_acp_fake
from codex_fake import codex_op, install_codex_fake, observations, release, requests
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import SdkTools, ToolError, stable_id
from night_helpers import edge
from sdk_fixtures import (
    controls,
    fake_alive,
    fake_argv,
    fake_op,
    fdir,
    inbox,
    jsonl,
    run_hook,
    runner_request,
    sdk_new,
    starts,
)
from sdk_fixtures import sdk as _sdk
from test_alert_user import Stdio
from test_delegate import (
    ASK_USER_REFUSAL,
    _delegate_alerts,
    _delegate_meta_path,
    _delegate_transcript,
    _subagent_row,
)
from test_r3_mcp import RawStdio

from flotilla.coordination import delegates

sdk = _sdk
CONTROL_TOOLS = {"delegate", "delegate_send", "delegate_stop"}
READ_TOOLS = {"delegate_result", "delegates"}
INVALID_DRIVER = "driver must be one of claude, antigravity, codex, opencode"


def start_all(sdk, monkeypatch, **env):
    """Start serve with all three local fakes."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    install_acp_fake(sdk)
    install_codex_fake(sdk)
    start(sdk, **env)


@contextmanager
def stdio_tools(sdk, caller):
    """Run the same stdio tools that a non-Claude caller uses."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "flotilla", "mcp-tools", "--role", "worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=REPO,
        env=sdk.env(FLOTILLA_ID=stable_id(sdk, caller), FLOTILLA_NAME=caller),
    )
    sdk.procs.append(proc)
    try:
        rpc = RawStdio(proc)
        assert "result" in rpc.request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "delegate-test", "version": "1"},
            },
        )
        rpc.notify("notifications/initialized")
        yield rpc
    finally:
        proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        proc.stdout.close()


def delegate_start(tools, driver, **kwargs):
    """Call the selected driver and reject fallback to another driver."""
    run = tools.call("delegate", driver=driver, **kwargs)
    assert run["agent"] == driver, run
    return run


def terminal(tools, run_id, status):
    """Return the expected completed delegate result."""
    result = wait_for(
        lambda: result_if_status(tools, run_id, status),
        15,
        0.1,
    )
    assert result is not None, tools.call("delegate_result", id=run_id)
    return result


def result_if_status(tools, run_id, status):
    """Check the current result against the expected status."""
    result = tools.call("delegate_result", id=run_id)
    return result if result["status"] == status else None


def native_meta(sdk, caller, run_id):
    """Read the sidecar once its native conversation is established."""
    path = _delegate_meta_path(sdk, stable_id(sdk, caller), run_id)

    def metadata():
        if path.exists():
            data = json.loads(path.read_text())
            if data.get("native_session_id"):
                return data
        return None

    value = wait_for(metadata, 12, 0.05)
    assert value, f"missing native conversation in {path}"
    return value


def release_turn(sdk, driver, native_id):
    """Let the test driver's held turn complete."""
    if driver == "claude":
        assert fake_op(sdk, native_id, {"op": "release"}) == {"ok": True}
    else:
        release(sdk, native_id)


def native_prompts(sdk, driver, native_id):
    """Read prompts from the driver wire, including mid-turn steering."""
    if driver == "claude":
        return inbox(sdk, native_id)
    return [
        "".join(p["text"] for p in row["input"] if p["type"] == "text")
        for row in observations(sdk, "delivered")
        if row["thread"] == native_id
    ]


def raw_answer(sdk, caller, tool, args):
    """Call the serve tool boundary with raw values without MCP type coercion."""
    from sdk_fixtures import sdk_tool

    return sdk_tool(sdk, stable_id(sdk, caller), tool, args)


@pytest.mark.parametrize(
    ("caller_driver", "target"),
    [
        ("claude", "codex"),
        ("claude", "claude"),
        ("antigravity", "claude"),
        ("codex", "claude"),
    ],
)
@needs_screen
def test_driver_selection_from_all_caller_drivers(
    sdk, monkeypatch, caller_driver, target
):
    """D1: both MCP transports expose driver selection and start the chosen driver."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, "--driver", caller_driver, name="caller")
    args = {"prompt": "verify caller routing", "driver": target, "wait_seconds": 12}
    if caller_driver == "claude":
        schemas = fake_op(sdk, sid, {"op": "tools"})["result"]["tools"]
        response = SdkTools(sdk, sid).call("delegate", **args)
    else:
        with stdio_tools(sdk, caller) as rpc:
            schemas = rpc.request(2, "tools/list", {})["result"]["tools"]
            result = rpc.request(
                3, "tools/call", {"name": "delegate", "arguments": args}
            )["result"]
            assert not result.get("isError"), result
            response = json.loads(result["content"][0]["text"])
    schema = next(tool["inputSchema"] for tool in schemas if tool["name"] == "delegate")
    assert "driver" in schema["properties"]
    assert (response["agent"], response["status"], response["answer"]) == (
        target,
        "done",
        "ack: verify caller routing",
    )
    assert [row["agent"] for row in events_of(sdk, "delegate_start")] == [target]


@needs_screen
def test_invalid_driver_is_not_coerced_and_creates_no_run(sdk, monkeypatch):
    """D1: all invalid driver values yield the same refusal and no delegate event."""
    start_all(sdk, monkeypatch)
    caller, _ = sdk_new(sdk, name="caller")
    failures = [
        raw_answer(sdk, caller, "delegate", {"prompt": "validate", "driver": driver})
        for driver in ("", "unknown", 123, True)
    ]
    assert events_of(sdk, "delegate_start") == [], failures
    for response in failures:
        assert response == {"code": 2, "message": INVALID_DRIVER}


@pytest.mark.parametrize("advertised", [False, True], ids=["older", "current"])
def test_delegate_start_honors_runner_subscription_capabilities(tmp_path, advertised):
    """D1: only advertised drivers can start, and an older reply still supports ACP."""
    from test_auto_reload import (
        _FakeRunnerSocket,
        _make_server,
        _session_new,
        _session_state,
        _wait_until,
    )
    from test_live_link_connect import subscribe_reply

    from flotilla import sdk as runner_sdk
    from flotilla.coordination import tool_ops

    async def scenario():
        event = {**_session_new(), "dir": str(tmp_path)}
        status = {**_session_state(), "cwd": str(tmp_path)}
        server, home = _make_server(tmp_path, [event, status], prefix="gd-")
        sid = event["session_id"]
        reply = subscribe_reply()
        if advertised:
            reply["delegate_drivers"] = ["claude", "antigravity", "codex"]
        fake = _FakeRunnerSocket(runner_sdk.socket_path(server.config, sid), reply)
        await fake.start()
        link = runner_sdk.RunnerLink(server, sid)
        server.runners[sid] = link
        try:
            assert await _wait_until(lambda: link.connected)
            for driver in ("claude", "codex"):
                code, message = await tool_ops.call_delegate(
                    server, "w1", {"prompt": "verify launch", "driver": driver}
                )
                if advertised:
                    assert code == 0, message
                    assert json.loads(message)["agent"] == driver
                else:
                    assert code == 2 and "reload" in message.lower(), (code, message)
            starts = [req["agent"] for req in fake.ops if req["op"] == "delegate_start"]
            expected = ["claude", "codex"] if advertised else []
            assert starts == expected
            assert server.log.made["delegate_start"] == len(expected)

            code, message = await tool_ops.call_delegate(
                server, "w1", {"prompt": "use default"}
            )
            assert code == 0, message
            assert json.loads(message)["agent"] == "antigravity"
            assert [
                req["agent"] for req in fake.ops if req["op"] == "delegate_start"
            ] == [
                *expected,
                "antigravity",
            ]
            assert server.log.made["delegate_start"] == len(expected) + 1
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            await fake.close()
            shutil.rmtree(home)

    asyncio.run(scenario())


@needs_screen
def test_default_driver_and_antigravity_native_metadata(sdk, monkeypatch):
    """D1/D6/D10: omitted and null driver use ACP, preserving the ACP ID and resume."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    for args in ({}, {"driver": None}):
        run = tools.call(
            "delegate", prompt="default delegation", wait_seconds=12, **args
        )
        assert (run["agent"], run["status"]) == ("antigravity", "done"), run
        meta = json.loads(
            _delegate_meta_path(sdk, stable_id(sdk, caller), run["id"]).read_text()
        )
        assert meta.get("agent") == "antigravity", meta
        assert meta["native_session_id"] == meta["acp_session_id"]
        resumed = tools.call(
            "delegate_send", id=run["id"], text="ACP follow-up", wait_seconds=12
        )
        assert (resumed["status"], resumed["answer"]) == ("done", "ack: ACP follow-up")
        assert len(acp_requests(sdk, meta["acp_session_id"], "session/prompt")) == 2


@needs_screen
def test_delegating_setting_gates_all_drivers(sdk, monkeypatch):
    """D1/D9: the persisted delegate_agy setting gates the shared tool for every driver."""
    start_all(sdk, monkeypatch)
    caller, _ = sdk_new(sdk, name="caller")
    assert post(sdk, "/api/settings", {"delegate_agy": False})[0] == 200
    assert sdk.get_json("/api/board")["delegate_agy"] is False
    for driver in ("claude", "antigravity", "codex"):
        refused = raw_answer(
            sdk, caller, "delegate", {"prompt": "blocked", "driver": driver}
        )
        assert refused == {
            "code": 2,
            "message": "delegating is off for this session (board Settings)",
        }
    assert events_of(sdk, "delegate_start") == []


@needs_screen
def test_claude_delegate_records_tools_usage_and_caller_identity(sdk, monkeypatch):
    """D7/D2/D5/D13, tracked-runs-ux D4: Claude configuration, normalized transcript, identity, saved launch settings and anti-recursion."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    peer, peer_sid = sdk_new(sdk, name="peer")
    edge(sdk, caller, peer)
    tools = SdkTools(sdk, sid)
    work = sdk.base / "checked-out"
    work.mkdir()
    run = delegate_start(
        tools,
        "claude",
        prompt="inspect [hold]",
        model="claude-sonnet-5-5",
        cwd=str(work),
        access="full",
    )
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, "claude", native), 10, 0.05)
    called = SdkTools(sdk, native)
    assert called.call("whoami")["name"] == caller
    names = set(called.tool_names())
    assert CONTROL_TOOLS.isdisjoint(names)
    assert READ_TOOLS <= names
    assert called.call("runs") == tools.call("runs") == []
    for tool in ("runs", "delegates"):
        direct = raw_answer(sdk, caller, tool, {})
        assert direct["code"] == 0
        assert [row["id"] for row in json.loads(direct["message"])] == [row["id"] for row in called.call(tool)]
    [delegated] = called.call("delegates")
    assert delegated["id"] == run_id and "prompt_head" not in delegated
    called.call("tell", to=peer, text="Delegated identity", require_ack=True)
    assert wait_for(
        lambda: any(
            'from="caller"' in str(line) and "Delegated identity" in str(line)
            for line in inbox(sdk, peer_sid)
        ),
        10,
        0.1,
    )
    with pytest.raises(ToolError) as denied:
        called.call("ask_user", question="Choose the release label", options=["A", "B"])
    assert str(denied.value) == ASK_USER_REFUSAL
    assert sdk.get_json(f"/api/user-questions?session={caller}") == []
    for session in (sid, native):
        assert not any("Choose the release label" in str(line) for line in inbox(sdk, session))
    tools.call("ask_user", question="Choose the release label", options=["A", "B"])
    questions = sdk.get_json(f"/api/user-questions?session={caller}")
    asked = next(q for q in questions if q["question"] == "Choose the release label")
    assert asked["session_id"] == stable_id(sdk, caller)
    assert (
        post(sdk, f"/api/user-questions/{asked['id']}/answer", {"answer": "A"})[0]
        == 200
    )
    assert wait_for(
        lambda: any(
            "Choose the release label" in str(line) for line in inbox(sdk, sid)
        ),
        10,
        0.1,
    )
    assert not any(
        "Choose the release label" in str(line) for line in inbox(sdk, native)
    )
    for tool in sorted(CONTROL_TOOLS):
        args = (
            {"prompt": "recurse"}
            if tool == "delegate"
            else {"id": run_id, "text": "recurse"}
        )
        refusal = called.call_raw(tool, args)
        assert refusal.get("error") or refusal.get("result", {}).get("isError"), refusal
    assert [row["id"] for row in events_of(sdk, "delegate_start")] == [run_id]

    argv = fake_argv(sdk, native)
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    setting_sources = (
        argv[argv.index("--setting-sources") + 1]
        if "--setting-sources" in argv
        else next(
            (
                flag.removeprefix("--setting-sources=")
                for flag in argv
                if flag.startswith("--setting-sources=")
            ),
            None,
        )
    )
    assert setting_sources == "user,project,local"
    permission = fake_op(sdk, native, {"op": "permit", "tool_name": "AskUserQuestion"})
    assert permission["response"]["behavior"] == "deny"
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert (fdir(sdk, native) / "cwd").read_text() == str(work)
    env = json.loads((fdir(sdk, native) / "env.json").read_text())
    assert (env["FLOTILLA_DELEGATE"], env.get("STY", "")) == (run_id, "")
    assert env["FLOTILLA_NAME"] == caller
    assert native != sid
    assert sdk.board()["sessions"][caller]["session_id"] == sid

    path = str(work / "sample.txt")
    for tool_id, parent in (
        ("t-edit-1", None),
        ("t-edit-2", None),
        ("t-child", "outer-agent"),
    ):
        result = fake_op(
            sdk,
            native,
            {
                "op": "tool",
                "tool_use_id": tool_id,
                "name": "Write",
                "input": {
                    "file_path": path if parent is None else str(work / "child.txt")
                },
                "parent_tool_use_id": parent,
            },
        )
        assert result["ok"] is True
        assert (
            fake_op(
                sdk,
                native,
                {"op": "tool_end", "tool_use_id": tool_id, "output": f"out-{tool_id}"},
            )["ok"]
            is True
        )
    release_turn(sdk, "claude", native)
    final = terminal(tools, run_id, "done")
    assert final["answer"] == "done"
    assert final["files_changed"] == ["sample.txt"]
    assert final["tokens"]["total"] > 0
    assert isinstance(final["cost_usd"], (int, float))
    assert final["context"]["used"] > 0
    assert wait_for(lambda: _delegate_alerts(sdk, sid, run_id), 10, 0.1)
    assert 'status="done"' in _delegate_alerts(sdk, sid, run_id)[0]

    records = jsonl(_delegate_transcript(sdk, stable_id(sdk, caller), run_id))
    assistants = [r["message"] for r in records if r["type"] == "assistant"]
    assert any(
        msg.get("id") and msg.get("model") == "claude-sonnet-5-5" and msg.get("usage")
        for msg in assistants
    )
    tool_uses = [
        block["id"]
        for message in assistants
        for block in message.get("content", [])
        if block["type"] == "tool_use"
    ]
    assert tool_uses == ["t-edit-1", "t-edit-2"]
    assert native_meta(sdk, caller, run_id) == {
        "agent": "claude",
        "native_session_id": native,
        "acp_session_id": None,
        "model": "claude-sonnet-5-5",
        "effort": None,
        "codebase_memory": False,
        "access": "full",
        "cwd": str(work),
        "turns": 1,
    }


@needs_screen
def test_claude_delegate_reports_native_context_for_unpriced_model(sdk):
    """D2: report Claude's native context even when its model has no known cost."""
    start(sdk)
    _, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    run = delegate_start(
        tools, "claude", prompt="inspect", model="claude-custom-unpriced"
    )
    final = terminal(tools, run["id"], "done")

    assert final["context"] == {"used": 43210, "window": 200000, "pct": 21.6}
    assert final["cost_usd"] is None


@pytest.mark.parametrize("access", ["read", "edit"])
@needs_screen
def test_claude_hooks_and_permission_callback_apply_same_policy(
    sdk, monkeypatch, access
):
    """D3: both Claude SDK enforcement paths allow reads and apply the edit boundary."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    work = sdk.base / "checked-out"
    work.mkdir()
    run = delegate_start(
        tools, "claude", prompt="permissions [hold]", access=access, cwd=str(work)
    )
    native = native_meta(sdk, caller, run["id"])["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, "claude", native), 10, 0.05)
    argv = fake_argv(sdk, native)
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert any(
        init.get("hooks", {}).get("PreToolUse")
        for init in controls(sdk, native, "initialize")
    )
    matrix = [
        ("Read", {"file_path": "../unrelated.txt"}, True),
        ("ToolSearch", {"query": "select:mcp__flotilla__delegate_result"}, True),
        ("mcp__flotilla__delegate", {}, False),
        ("AskUserQuestion", {}, False),
        ("Write", {"file_path": str(work / "inside.txt")}, access == "edit"),
        ("NotebookEdit", {"notebook_path": str(sdk.state / "host.ipynb")}, False),
        ("Write", {}, False),
    ]
    for name, tool_input, allow in matrix:
        permitted = fake_op(
            sdk,
            native,
            {"op": "permit", "tool_name": name, "input": tool_input},
            timeout=8,
        )
        assert permitted["response"]["behavior"] == ("allow" if allow else "deny"), (
            permitted
        )
        hook = run_hook(
            sdk, native, "PreToolUse", {"tool_name": name, "tool_input": tool_input}
        )
        assert hook["outputs"], hook
        if allow:
            assert hook["outputs"] == [{}], hook
        else:
            assert all(
                item["hookSpecificOutput"]["permissionDecision"] == "deny"
                and item["hookSpecificOutput"]["permissionDecisionReason"]
                for item in hook["outputs"]
            ), hook
    tools.call("delegate_stop", id=run["id"])


@pytest.mark.parametrize(
    ("mode", "sandbox", "policy"),
    [
        ("read", "read-only", "readOnly"),
        ("edit", "workspace-write", "workspaceWrite"),
        ("full", "danger-full-access", "dangerFullAccess"),
    ],
)
@needs_screen
def test_codex_sandboxes_and_native_identity(sdk, monkeypatch, mode, sandbox, policy):
    """D4/D5: Codex sets native sandboxing, waits for MCP, preserves caller identity."""
    start_all(sdk, monkeypatch)
    work = sdk.base / "checkout"
    work.mkdir()
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    run = delegate_start(
        tools,
        "codex",
        prompt="check flotilla identity",
        model="gpt-6.2-sol",
        access=mode,
        cwd=str(work),
        wait_seconds=12,
    )
    assert (run["status"], run["answer"]) == ("done", "ack: check flotilla identity"), (
        run
    )
    native = native_meta(sdk, caller, run["id"])["native_session_id"]
    thread = requests(sdk, "thread/start")[0]["params"]
    assert (thread["approvalPolicy"], thread["sandbox"], thread["cwd"]) == (
        "never",
        sandbox,
        str(work),
    )
    assert f"delegate of {caller}" in thread["developerInstructions"]
    assert requests(sdk, "thread/name/set", native)
    turn = requests(sdk, "turn/start", native)[0]["params"]
    assert turn["summary"] == "detailed"
    assert turn["sandboxPolicy"]["type"] == policy
    if mode == "edit":
        assert turn["sandboxPolicy"]["writableRoots"] == [str(work)]
    identity = observations(sdk, "mcp")[0]
    assert identity["whoami"]["name"] == caller
    assert CONTROL_TOOLS.isdisjoint(identity["tools"])
    assert READ_TOOLS <= set(identity["tools"])
    assert native_meta(sdk, caller, run["id"])["acp_session_id"] is None


@needs_screen
def test_codex_normalized_tools_and_per_turn_usage(sdk, monkeypatch):
    """D4: native item pairs, changed files, and cache-inclusive counters survive resume."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    run = delegate_start(
        tools,
        "codex",
        prompt="show tool and reasoning events",
        model="gpt-6.2-sol",
        wait_seconds=12,
    )
    assert (run["status"], run["files_changed"]) == ("done", ["example.txt"])
    native = native_meta(sdk, caller, run["id"])["native_session_id"]
    path = _delegate_transcript(sdk, stable_id(sdk, caller), run["id"])
    content = [
        block
        for line in jsonl(path)
        for block in line.get("message", {}).get("content", [])
        if isinstance(block, dict)
    ]
    started = {c["id"] for c in content if c["type"] == "tool_use"}
    terminal_ids = {c["tool_use_id"] for c in content if c["type"] == "tool_result"}
    assert started == terminal_ids == {"command-1", "patch-1", "mcp-1"}
    assert any(
        c["type"] == "thinking" and "parity summary" in c["thinking"] for c in content
    )
    tools.call("delegate_send", id=run["id"], text="measure usage", wait_seconds=12)
    complete = tools.call(
        "delegate_send", id=run["id"], text="measure usage again", wait_seconds=12
    )
    assert complete["status"] == "done"
    assert complete["answer"] == "ack: measure usage again"
    assert complete["tokens"] == {
        "input": 300,
        "output": 40,
        "cache_read": 900,
        "cache_write": 0,
        "total": 1240,
    }
    assert complete["context"]["used"] > 0
    assert len(requests(sdk, "thread/resume", native)) == 2


@pytest.mark.parametrize("driver", ["claude", "codex"])
@needs_screen
def test_followups_run_fifo_and_resume_native_conversation_after_restart(
    sdk, monkeypatch, driver
):
    """D6: FIFO sends finish once and a restarted runner resumes the same native ID."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    run = delegate_start(tools, driver, prompt="turn one [hold]", access="edit")
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(
        lambda: native_prompts(sdk, driver, native) == ["turn one [hold]"], 10, 0.05
    )
    for prompt in ("turn two", "turn three"):
        queued = tools.call("delegate_send", id=run_id, text=prompt)
        assert queued["status"] == "running", queued
    assert events_of(sdk, "delegate_end") == []
    release_turn(sdk, driver, native)
    final = terminal(tools, run_id, "done")
    assert final["answer"] == "ack: turn three"
    assert native_prompts(sdk, driver, native) == [
        "turn one [hold]",
        "turn two",
        "turn three",
    ]
    end = events_of(sdk, "delegate_end")
    assert [(e["id"], e["turns"]) for e in end] == [(run_id, 3)]
    assert post(sdk, f"/api/sessions/{caller}/stop", timeout=30)[0] == 200
    assert sdk.wait_session(caller, {"running": False}, timeout=15)["running"] is False
    assert sdk.stop_server() == 0
    start(sdk)
    assert cli(sdk, "resume", caller, timeout=30).returncode == 0
    assert sdk.wait_session(caller, {"running": True, "status": "idle"}, timeout=15)
    tools = SdkTools(sdk, sid)
    resumed = tools.call(
        "delegate_send", id=run_id, text="after restart", wait_seconds=12
    )
    assert (
        resumed["agent"],
        resumed["status"],
        resumed["answer"],
        resumed["access"],
    ) == (driver, "done", "ack: after restart", "edit")
    meta = native_meta(sdk, caller, run_id)
    assert (meta["native_session_id"], meta["turns"]) == (native, 4)
    if driver == "claude":
        assert starts(sdk, native)[-1] == "resume"
    else:
        assert (
            requests(sdk, "thread/resume", native)[-1]["params"]["sandbox"]
            == "workspace-write"
        )


@pytest.mark.parametrize("driver", ["claude", "codex"])
@needs_screen
def test_board_send_reaches_running_delegate_without_releasing_held_turn(
    sdk, monkeypatch, driver
):
    """D7/D8: a live delegate gets user input and the board records actual delivery."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    model = "claude-sonnet-5-5" if driver == "claude" else "gpt-6.2-sol"
    run = delegate_start(tools, driver, prompt="review [hold]", model=model)
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, driver, native), 10, 0.05)
    endpoint = f"/api/sessions/{caller}/subagents/{run_id}/send"
    response, accepted = post(sdk, endpoint, {"text": "check the changelog"})
    assert response == 200, accepted
    assert wait_for(
        lambda: (
            native_prompts(sdk, driver, native)
            == ["review [hold]", "check the changelog"]
        ),
        10,
        0.05,
    ), native_prompts(sdk, driver, native)
    assert wait_for(
        lambda: any(
            item["id"] == accepted["id"] and item["state"] == "sent"
            for item in (_subagent_row(sdk, caller, run_id) or {}).get("sends", [])
        ),
        10,
        0.05,
    ), _subagent_row(sdk, caller, run_id)
    row = _subagent_row(sdk, caller, run_id)
    assert (row["agent"], row["status"], row["access"]) == (driver, "running", "full")
    assert row["type"] == f"{driver} · {model}"
    running = runner_request(sdk, sid, {"op": "subscribe"})
    assert run_id in running["running_delegates"], running
    assert running["reload_work"] >= 1, running
    code, refused = post(sdk, f"/api/sessions/{caller}/reload", {"interrupt": False})
    assert code == 409 and "stops 1 running delegate" in refused["detail"], refused
    code, refused = post(
        sdk, f"/api/sessions/{caller}/switch-agent", {"driver": "antigravity"}
    )
    assert (
        code == 409
        and "wait for running delegates before switching agent" in refused["detail"]
    ), refused
    assert events_of(sdk, "delegate_end") == []
    tools.call("delegate_stop", id=run_id)
    assert terminal(tools, run_id, "stopped")["error"] is None


@needs_screen
def test_claude_board_send_returns_second_sdk_turn_answer(sdk, monkeypatch):
    """D7: a board send queued by Claude Code finishes with its own turn's answer."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    first, follow_up = "review [hold] [queue-next]", "check the changelog"
    run = delegate_start(tools, "claude", prompt=first)
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, "claude", native) == [first], 10)

    status, send = post(
        sdk, f"/api/sessions/{caller}/subagents/{run_id}/send", {"text": follow_up}
    )
    assert status == 200, send
    queued = fdir(sdk, native) / "queued-user"
    assert wait_for(queued.exists, 10), native_prompts(sdk, "claude", native)
    assert queued.read_text() == follow_up
    assert events_of(sdk, "delegate_end") == []

    release_turn(sdk, "claude", native)
    answer = f"ack: {follow_up}"
    assert terminal(tools, run_id, "done")["answer"] == answer
    row = _subagent_row(sdk, caller, run_id)
    assert [(item["id"], item["state"]) for item in row["sends"]] == [
        (send["id"], "sent")
    ]
    assert [(e["id"], e["answer_head"]) for e in events_of(sdk, "delegate_end")] == [
        (run_id, answer)
    ]


@needs_screen
def test_claude_result_only_answer_is_returned_in_full(sdk, monkeypatch):
    """D2: a Claude answer present only in the SDK result survives the event preview."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    prompt = "give a detailed report [hold]"
    run = delegate_start(tools, "claude", prompt=prompt)
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, "claude", native) == [prompt], 10)

    answer = "The review found no issues.\n" * 40 + "End of report."
    assert fake_op(sdk, native, {"op": "release", "result_only": answer}) == {
        "ok": True
    }
    assert terminal(tools, run_id, "done")["answer"] == answer


@pytest.mark.parametrize(
    ("driver", "model"),
    [("claude", "claude-opus-5-5"), ("codex", "codex-test")],
    ids=["claude", "codex"],
)
@needs_screen
def test_running_delegate_reports_effective_default_model(
    sdk, monkeypatch, request, driver, model
):
    """D8: Report the target's native model on the board and both MCP tools across drivers."""
    start_all(sdk, monkeypatch)
    caller, _ = sdk_new(sdk, "--driver", "antigravity", name="caller")
    tools = Stdio(sdk, caller)
    request.addfinalizer(tools.close)
    prompt = "investigate [hold]"
    run = tools.value("delegate", driver=driver, prompt=prompt)
    assert run["agent"] == driver
    assert [event["model"] for event in events_of(sdk, "delegate_start")] == [None]
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, driver, native) == [prompt], 10)

    def live_rows():
        """Read the same delegate from all three public interfaces."""
        rows = {
            "board": _subagent_row(sdk, caller, run_id),
            "delegates": next(
                row for row in tools.value("delegates", all=True) if row["id"] == run_id
            ),
            "delegate_result": tools.value("delegate_result", id=run_id),
        }
        return {
            surface: tuple(row.get(key) for key in ("status", "agent", "model", "type"))
            for surface, row in rows.items()
        }

    expected = dict.fromkeys(
        ("board", "delegates", "delegate_result"),
        ("running", driver, model, f"{driver} · {model}"),
    )
    wait_for(lambda: live_rows() == expected, 5)
    assert live_rows() == expected


@needs_screen
def test_codex_board_send_falls_back_to_next_turn_when_steer_is_unavailable(
    sdk, monkeypatch
):
    """D7: a non-steerable Codex turn accepts the board input as the next turn."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    first, follow_up = "review [hold] [non-steerable]", "check fallback"
    run = delegate_start(tools, "codex", prompt=first)
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, "codex", native) == [first], 10, 0.05)
    response, accepted = post(
        sdk, f"/api/sessions/{caller}/subagents/{run_id}/send", {"text": follow_up}
    )
    assert response == 200 and accepted["state"] == "queued", accepted
    assert wait_for(lambda: requests(sdk, "turn/steer", native), 10, 0.05)
    assert native_prompts(sdk, "codex", native) == [first]
    assert events_of(sdk, "delegate_end") == []
    release_turn(sdk, "codex", native)
    assert terminal(tools, run_id, "done")["answer"] == f"ack: {follow_up}"
    assert native_prompts(sdk, "codex", native) == [first, follow_up]
    assert wait_for(
        lambda: any(
            row["id"] == accepted["id"] and row["state"] == "sent"
            for row in (_subagent_row(sdk, caller, run_id) or {}).get("sends", [])
        ),
        10,
        0.05,
    ), _subagent_row(sdk, caller, run_id)
    assert len(events_of(sdk, "delegate_end")) == 1


@pytest.mark.parametrize("driver", ["claude", "codex"])
@pytest.mark.parametrize("ending", ["failure", "timeout"])
@needs_screen
def test_delegate_failure_and_timeout_clear_followups(sdk, monkeypatch, driver, ending):
    """D2/D4/D6: native failures and timeout finish once, cancel queued work and alert."""
    start_all(
        sdk,
        monkeypatch,
        FLOTILLA_DELEGATE_DEFAULT_TIMEOUT="6" if ending == "timeout" else "15",
    )
    caller, sid = sdk_new(sdk, name="caller")
    tools = SdkTools(sdk, sid)
    run = delegate_start(tools, driver, prompt="work [hold]")
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    assert wait_for(lambda: native_prompts(sdk, driver, native), 5, 0.05)
    assert (
        tools.call("delegate_send", id=run_id, text="queued but canceled")["status"]
        == "running"
    )
    if ending == "failure":
        if driver == "claude":
            fake_op(sdk, native, {"op": "exit"}, wait=False)
        else:
            codex_op(
                sdk,
                native,
                {"op": "fail_turn", "error": {"message": "fixture failure"}},
            )
    status = "failed" if ending == "failure" else "timeout"
    final = terminal(tools, run_id, status)
    assert final["error"]
    if ending == "timeout":
        assert final["error"].startswith("timed out after ") and final[
            "error"
        ].endswith(" min")
    assert native_prompts(sdk, driver, native) == ["work [hold]"]
    assert wait_for(lambda: _delegate_alerts(sdk, sid, run_id), 10, 0.1)
    assert f'status="{status}"' in _delegate_alerts(sdk, sid, run_id)[0]
    if driver == "claude":
        assert wait_for(lambda: not fake_alive(sdk, native), 4, 0.05)


def make_manager(root):
    """Build delegate persistence with no driver process."""
    return delegates.DelegateManager(
        state_dir=root,
        caller_id="caller-id",
        caller_name="caller",
        role="worker",
        default_cwd="/workspace",
        add_dirs=[],
        protected_paths=(),
        contract_prompt=None,
        emit=lambda event: None,
    )


@given(
    driver=st.sampled_from(["claude", "antigravity", "codex"]),
    access=st.sampled_from(["read", "edit", "full"]),
    model=st.one_of(st.none(), st.text(max_size=20)),
    cwd=st.text(max_size=24),
    native=st.one_of(st.none(), st.text(max_size=24)),
    turns=st.integers(min_value=0, max_value=200),
)
def test_delegate_sidecar_round_trip(driver, access, model, cwd, native, turns):
    """D11: persisted settings and IDs round-trip regardless of backend."""
    assert (
        "native_session_id" in inspect.signature(delegates._ManagedDelegate).parameters
    )
    with tempfile.TemporaryDirectory() as temp:
        state = Path(temp)
        run = delegates._ManagedDelegate(
            id="d1",
            agent=driver,
            access=access,
            model=model,
            cwd=cwd,
            native_session_id=native,
            acp_session_id=native if driver == "antigravity" else None,
            turns=turns,
        )
        make_manager(state)._persist(run)
        restored = make_manager(state)._load_or_restore("d1")
        assert restored is not None
        assert (
            restored.agent,
            restored.access,
            restored.model,
            restored.cwd,
            restored.native_session_id,
            restored.turns,
        ) == (driver, access, model, cwd, native, turns)
        assert restored.acp_session_id == (native if driver == "antigravity" else None)


def test_legacy_sidecar_restores_antigravity_native_id(tmp_path):
    """D6/D10: the legacy ACP-only sidecar restores the same conversation."""
    path = delegates.delegate_meta_path(tmp_path, "caller-id", "d1")
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "acp_session_id": "old-acp-id",
                "access": "edit",
                "cwd": "/workspace",
                "model": "gemini-2.5-pro",
                "turns": 4,
            }
        )
    )
    run = make_manager(tmp_path)._load_or_restore("d1")
    assert run is not None
    assert (
        run.agent,
        getattr(run, "native_session_id", None),
        run.acp_session_id,
        run.turns,
    ) == ("antigravity", "old-acp-id", "old-acp-id", 4)


TOOL_EDITS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]
MCP_CONTROL = [f"mcp__flotilla__{tool}" for tool in sorted(CONTROL_TOOLS)]


@given(
    access=st.sampled_from(["read", "edit"]),
    tool=st.sampled_from(TOOL_EDITS + MCP_CONTROL),
    field=st.sampled_from(["file_path", "notebook_path", "path"]),
    target=st.sampled_from(
        [
            None,
            "",
            "/outside/x",
            "/workspace/state/x",
            "/workspace/graph.json",
            "~nonexistent_general_delegate_test/file",
            "/workspace/invalid\x00name",
        ]
    ),
)
def test_claude_permission_policy_rejects_bad_edit_targets_without_raising(
    access, tool, field, target
):
    """D3/D11: disallow recursive controls, invalid or protected paths, and read-mode writes."""
    decide = getattr(delegates, "claude_permission_decision", None)
    assert callable(decide), "Claude's permission policy must be available"
    allowed, reason = decide(
        access,
        tool,
        {} if target is None else {field: target},
        "/workspace",
        ["/extra"],
        ("/workspace/state", "/workspace/graph.json"),
    )
    assert allowed is False
    assert isinstance(reason, str) and reason


def test_claude_permission_policy_handles_allowed_roots_and_shell_commands(tmp_path):
    """D3: edit allows scoped work while read admits safe inspection and no shell writes."""
    cwd, extra = tmp_path / "workspace", tmp_path / "additional"
    cwd.mkdir()
    extra.mkdir()
    decide = getattr(delegates, "claude_permission_decision", None)
    assert callable(decide), "Claude's permission policy must be available"
    check = [
        ("read", "LS", {}, True),
        ("read", "ToolSearch", {"query": "delegate_result"}, True),
        ("read", "mcp__flotilla__delegate_result", {"id": "d1"}, True),
        ("read", "Bash", {"command": "git status --short"}, True),
        ("read", "Bash", {"command": "cat README.md > changed.txt"}, False),
        ("read", "Bash", {"command": "ls $(pwd)"}, False),
        ("edit", "NotebookEdit", {"notebook_path": str(extra / "inside.ipynb")}, True),
        ("edit", "Write", {"file_path": "inside.txt"}, True),
        ("edit", "Bash", {"command": "git push"}, False),
        ("edit", "Bash", {"command": "sudo echo x"}, False),
        ("edit", "Bash", {"command": "pkill example"}, False),
    ]
    for access, tool, tool_input, want in check:
        allowed, reason = decide(access, tool, tool_input, str(cwd), [str(extra)])
        assert allowed is want, (access, tool, tool_input, reason)


def test_prompt_and_board_use_general_delegate_language():
    """D7/D9: settings, composer and contract describe the common delegate interface."""
    frontend = REPO / "frontend" / "src" / "entities"
    settings = (frontend / "settings" / "SettingsPage.tsx").read_text()
    dialog = (frontend / "sessions" / "SessionSettingsDialog.tsx").read_text()
    agents = (frontend / "sessions" / "AgentsTab.tsx").read_text()
    prompt = (REPO / "prompts" / "contract-mcp.md").read_text()
    assert "post(api.setDelegateSettings, draft.delegate_agy)" in dialog
    assert "sessionLabels[prop] ?? labels[prop]" in dialog and "'aria-label': label" in dialog
    assert re.search(
        r"delegate_agy:\s*\[\s*'Delegating subagents',",
        (frontend / "settings" / "settingsSections.ts").read_text(),
    )
    assert "delegate_agy: ['delegating']" in settings and "'aria-label': labels[field]" in settings
    assert "changes[field] ? 'enabled' : 'disabled'" in settings
    assert "Finished: your message continues this delegate run directly." in agents
    assert (
        "Queued for this delegate: reaches it during this turn when possible, or as its next turn."
        in agents
    )
    assert "agent === 'antigravity'" in agents and "flatRate={flatRate}" in agents
    assert "## Delegating subagents" in prompt
    section = prompt.split("## Delegating subagents", 1)[1]
    assert all(
        term in section
        for term in ("driver", "claude", "antigravity", "codex", "timeout_minutes")
    )
