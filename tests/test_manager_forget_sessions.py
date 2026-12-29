"""Tests for manager_forget_sessions policy and forget_session MCP tool."""

import asyncio
import json

import pytest
from _server_fixtures import seed_session
from ctl_fixtures import post
from inproc_fixtures import InprocFlotilla

from flotilla import control, log
from flotilla.coordination import alert_types, manager_actions, tool_ops, tools
from flotilla.coordination.graph import save_edges
from flotilla.log import fold

REPO_PROMPTS = log.Path(__file__).resolve().parent.parent / "prompts"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """In-process server with a manager and managed/unmanaged targets."""
    monkeypatch.setattr("conftest.free_port", lambda: 0)
    client = InprocFlotilla()
    client.start_server()
    server = client._server

    boss_dir = tmp_path / "boss"
    stopped_dir = tmp_path / "stopped"
    running_dir = tmp_path / "running"
    screen_dir = tmp_path / "screen"
    unmanaged_dir = tmp_path / "unmanaged"
    for folder in (boss_dir, stopped_dir, running_dir, screen_dir, unmanaged_dir):
        folder.mkdir()
        (folder / "keep.txt").write_text("do not delete", encoding="utf-8")

    seed_session(
        server,
        "boss",
        boss_dir,
        "conv-boss",
        driver="claude",
        kind="sdk",
        role="manager",
        running=True,
        sid="id-boss",
    )
    seed_session(
        server,
        "stopped-worker",
        stopped_dir,
        "conv-stopped",
        driver="claude",
        kind="sdk",
        role="worker",
        running=False,
        sid="id-stopped",
    )
    seed_session(
        server,
        "running-worker",
        running_dir,
        "conv-running",
        driver="claude",
        kind="sdk",
        role="worker",
        running=True,
        sid="id-running",
    )
    seed_session(
        server,
        "stopped-screen",
        screen_dir,
        None,
        driver="claude",
        kind="screen",
        role="worker",
        running=False,
        sid="id-screen",
    )
    seed_session(
        server,
        "unmanaged-worker",
        unmanaged_dir,
        "conv-unmanaged",
        driver="claude",
        kind="sdk",
        role="worker",
        running=False,
        sid="id-unmanaged",
    )
    save_edges(
        server.config.home,
        [
            ["boss", "stopped-worker"],
            ["boss", "running-worker"],
            ["boss", "stopped-screen"],
            {"pair": ["boss", "unmanaged-worker"], "manages": False},
        ],
    )
    try:
        yield (
            client,
            server,
            {
                "boss": boss_dir,
                "stopped-worker": stopped_dir,
                "running-worker": running_dir,
                "stopped-screen": screen_dir,
                "unmanaged-worker": unmanaged_dir,
            },
        )
    finally:
        client.cleanup()


def _call_tool(
    server, caller: str, tool_name: str, args: dict, *, delegate: str | None = None
):
    req = {"tool": tool_name, "args": args}
    if delegate is not None:
        req["delegate"] = delegate
    return asyncio.run(tool_ops.answer_tool(server, caller, req))


def _decide_and_wait(server, request_id: str, decision: str):
    async def _run():
        receipt = await manager_actions.decide(server, request_id, decision)
        if task := server.manager_action_tasks.get(request_id):
            await task
        return receipt

    return asyncio.run(_run())


def test_board_setting_defaults_validation_and_replay(env):
    """Board manager_forget_sessions defaults to off, updates independently, and replays."""
    client, server, _ = env
    settings = client.get_json("/api/settings")
    assert settings["manager_forget_sessions"] == "off"

    status, body = post(client, "/api/settings", {"manager_forget_sessions": "ask"})
    assert status == 200, body
    assert body["manager_forget_sessions"] == "ask"
    assert body["manager_control_sessions"] == "off"

    # Partial update of another setting preserves manager_forget_sessions
    status2, body2 = post(client, "/api/settings", {"manager_control_sessions": "on"})
    assert status2 == 200, body2
    assert body2["manager_forget_sessions"] == "ask"
    assert body2["manager_control_sessions"] == "on"

    # Invalid value rejected
    status_bad, _ = post(client, "/api/settings", {"manager_forget_sessions": "always"})
    assert status_bad == 422

    # Replay reproduces settings exactly
    replayed = fold(server.log.events)
    assert replayed["settings"]["manager_forget_sessions"] == "ask"
    assert replayed["settings"]["manager_control_sessions"] == "on"


def test_per_manager_override_validation_stable_id_and_replay(env):
    """Per-manager override rejects workers, keys by stable ID, and survives rename + replay."""
    client, server, _ = env
    assert log.NAME_FIELDS["session_manager_forget_sessions_settings"] == ()

    # Worker rejected
    status_w, body_w = post(
        client,
        "/api/sessions/stopped-worker/manager-forget-sessions-settings",
        {"manager_forget_sessions": "on"},
    )
    assert status_w == 409, body_w

    # Invalid mode rejected
    status_bad, _ = post(
        client,
        "/api/sessions/boss/manager-forget-sessions-settings",
        {"manager_forget_sessions": "yes"},
    )
    assert status_bad == 422

    # Manager override applied and logged by stable ID
    status_ok, body_ok = post(
        client,
        "/api/sessions/boss/manager-forget-sessions-settings",
        {"manager_forget_sessions": "on"},
    )
    assert status_ok == 200, body_ok
    assert body_ok == {"manager_forget_sessions": "on"}
    logged = [
        e
        for e in server.log.events
        if e["type"] == "session_manager_forget_sessions_settings"
    ]
    assert len(logged) == 1
    assert logged[0]["session"] == "id-boss"
    assert logged[0]["manager_forget_sessions"] == "on"

    # Survives rename + replay
    server.log.append({"type": "session_rename", "old": "boss", "new": "chief"})
    replayed = fold(server.log.events)
    assert replayed["sessions"]["chief"]["manager_forget_sessions"] == "on"

    # Clearing to null restores inheritance
    status_clear, body_clear = post(
        client,
        "/api/sessions/chief/manager-forget-sessions-settings",
        {"manager_forget_sessions": None},
    )
    assert status_clear == 200, body_clear
    assert body_clear == {"manager_forget_sessions": None}
    assert (
        fold(server.log.events)["sessions"]["chief"]["manager_forget_sessions"] is None
    )


def test_tool_exposure_role_and_delegate_refusals(env):
    """forget_session is manager-only, hidden from workers and delegates, and rejects extra args."""
    _, server, _ = env
    assert "forget_session" in tools.tool_names_for("manager")
    assert "forget_session" not in tools.tool_names_for("worker")
    assert "forget_session" not in tools.tool_names_for("manager", delegate_id="d1")
    assert "forget_session" in tools.MANAGER_ACTION_TOOLS
    assert "forget_session" not in tools.SESSION_CONTROL_TOOLS

    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "on"}
    )

    code, msg = _call_tool(
        server, "running-worker", "forget_session", {"name": "stopped-worker"}
    )
    assert code == 2
    assert "manager only" in msg

    server.log.append(
        {
            "type": "delegate_start",
            "id": "d1",
            "session": "id-boss",
            "agent": "antigravity",
            "driver": "antigravity",
            "model": "m",
            "access": "full",
            "cwd": "/tmp",
            "prompt": "p",
        }
    )
    code, msg = _call_tool(
        server, "boss", "forget_session", {"name": "stopped-worker"}, delegate="d1"
    )
    assert code == 2
    assert msg == "delegates cannot forget sessions"

    code, msg = _call_tool(
        server, "boss", "forget_session", {"name": "stopped-worker", "force": True}
    )
    assert code == 2
    assert "invalid forget_session arguments" in msg


def test_policy_independence_and_precedence(env):
    """manager_forget_sessions is independent of manager_control_sessions and honors per-manager overrides."""
    _, server, _ = env

    # manager_control_sessions=on does NOT enable forget_session
    server.log.append(
        {"type": "setting", "key": "manager_control_sessions", "value": "on"}
    )
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 2
    assert msg == "manager session forgetting is disabled"

    # Board=on, per-manager override=off refuses
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "on"}
    )
    server.log.append(
        {
            "type": "session_manager_forget_sessions_settings",
            "session": "id-boss",
            "manager_forget_sessions": "off",
        }
    )
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 2
    assert msg == "manager session forgetting is disabled"

    # Board=off, per-manager override=ask requests approval
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "off"}
    )
    server.log.append(
        {
            "type": "session_manager_forget_sessions_settings",
            "session": "id-boss",
            "manager_forget_sessions": "ask",
        }
    )
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 0
    payload = json.loads(msg)
    assert payload["status"] == "pending_approval"
    assert payload["action"] == "forget_session"
    assert payload["name"] == "stopped-worker"


def test_scope_and_preconditions_refused_before_approval(env, monkeypatch, tmp_path):
    """Unmanaged, self, running, draining runner, busy, and parent targets are refused before approval."""
    _, server, _ = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "ask"}
    )

    # Unknown session
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "ghost"})
    assert code == 2 and "unknown session ghost" in msg

    # Self
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "boss"})
    assert code == 2 and "not a session you manage" in msg

    # Unmanaged peer (manages: False)
    code, msg = _call_tool(
        server, "boss", "forget_session", {"name": "unmanaged-worker"}
    )
    assert code == 2 and "not a session you manage" in msg

    # Running managed session
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "running-worker"})
    assert code == 2 and "still running" in msg

    # Busy managed session
    server.busy["stopped-worker"] = "reload"
    try:
        code, msg = _call_tool(
            server, "boss", "forget_session", {"name": "stopped-worker"}
        )
        assert code == 2 and "busy with a reload" in msg
    finally:
        server.busy.pop("stopped-worker", None)

    # Stopped session with alive/draining runner
    async def _alive(*_args, **_kwargs):
        return True

    monkeypatch.setattr("flotilla.lifecycle.snapshots.runner_alive_or_draining", _alive)
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 2 and "still running" in msg

    async def _dead(*_args, **_kwargs):
        return False

    monkeypatch.setattr("flotilla.lifecycle.snapshots.runner_alive_or_draining", _dead)

    # Session with child agent
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    seed_session(
        server,
        "child-agent",
        child_dir,
        "conv-child",
        driver="claude",
        kind="sdk",
        role="worker",
        running=False,
        sid="id-child",
    )
    server.log.board["sessions"]["child-agent"]["parent"] = "id-stopped"
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 2 and "has child agents (child-agent); forget them first" in msg
    server.log.board["sessions"]["child-agent"].pop("parent", None)

    # None of those refusals created any approval card
    assert server.log.board["manager_actions"] == {}


def test_on_mode_forgets_sdk_and_screen_sessions_preserving_files_and_audit(env):
    """On mode forgets stopped SDK and screen sessions, keeps disk files, and logs audit events."""
    _, server, dirs = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "on"}
    )

    # SDK stopped session
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 0, msg
    payload = json.loads(msg)
    assert payload == {
        "status": "applied",
        "action": "forget_session",
        "name": "stopped-worker",
        "message": "forgot stopped-worker",
    }
    assert "stopped-worker" not in server.log.board["sessions"]
    assert (dirs["stopped-worker"] / "keep.txt").read_text(
        encoding="utf-8"
    ) == "do not delete"

    # Screen stopped session
    code2, msg2 = _call_tool(
        server, "boss", "forget_session", {"name": "stopped-screen"}
    )
    assert code2 == 0, msg2
    assert json.loads(msg2)["status"] == "applied"
    assert "stopped-screen" not in server.log.board["sessions"]
    assert (dirs["stopped-screen"] / "keep.txt").read_text(
        encoding="utf-8"
    ) == "do not delete"

    audits = [e for e in server.log.events if e["type"] == "manager_session_control"]
    assert [
        (a["tool"], a["target"], a["target_name"], a["mode"], a["status"])
        for a in audits
    ] == [
        ("forget_session", "id-stopped", "stopped-worker", "on", "applied"),
        ("forget_session", "id-screen", "stopped-screen", "on", "applied"),
    ]


def test_ask_mode_allow_and_deny_lifecycle(env):
    """Ask mode creates a session_control approval card; deny preserves target and allow forgets it."""
    _, server, dirs = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "ask"}
    )

    # First request: Deny
    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 0, msg
    req1 = json.loads(msg)["request_id"]
    alert1 = server.log.board["user_alerts"][
        server.log.board["manager_actions"][req1]["alert_id"]
    ]
    assert alert1["kind"] == "session_control"
    assert alert1["data"]["tool"] == "forget_session"
    assert alert1["data"]["name"] == "stopped-worker"
    lines, fields = alert_types._control("boss", alert1["data"])
    assert lines == [
        "[session_control] boss",
        "Action: forget_session",
        "Target: stopped-worker",
    ]
    assert all(v is None for v in fields.values())

    _decide_and_wait(server, req1, "deny")
    assert server.log.board["manager_actions"][req1]["status"] == "denied"
    assert server.log.board["user_alerts"][alert1["id"]].get("resolved_ts") is not None
    assert "stopped-worker" in server.log.board["sessions"]

    # Second request: Allow
    code2, msg2 = _call_tool(
        server, "boss", "forget_session", {"name": "stopped-worker"}
    )
    assert code2 == 0, msg2
    req2 = json.loads(msg2)["request_id"]
    _decide_and_wait(server, req2, "allow")

    row2 = server.log.board["manager_actions"][req2]
    assert row2["status"] == "applied"
    assert row2["target_name"] == "stopped-worker"
    assert "stopped-worker" not in server.log.board["sessions"]
    assert (dirs["stopped-worker"] / "keep.txt").exists()

    audits = [e for e in server.log.events if e["type"] == "manager_session_control"]
    assert len(audits) == 1
    assert audits[0]["tool"] == "forget_session"
    assert audits[0]["mode"] == "ask"
    assert audits[0]["request_id"] == req2
    assert audits[0]["status"] == "applied"


def test_ask_mode_rechecks_policy_state_scope_and_identity_on_allow(env, tmp_path):
    """Ask approval rechecks policy, running state, stable ID after rename/reuse, and managed scope."""
    _, server, _ = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "ask"}
    )

    # 1) Policy disabled before Allow -> fails cleanly
    req_off = json.loads(
        _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})[1]
    )["request_id"]
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "off"}
    )
    _decide_and_wait(server, req_off, "allow")
    row_off = server.log.board["manager_actions"][req_off]
    assert row_off["status"] == "failed"
    assert "manager session forgetting is disabled" in row_off["detail"]
    assert "stopped-worker" in server.log.board["sessions"]

    # 2) Target starts running before Allow -> fails cleanly
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "ask"}
    )
    req_run = json.loads(
        _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})[1]
    )["request_id"]
    server.log.board["sessions"]["stopped-worker"]["running"] = True
    _decide_and_wait(server, req_run, "allow")
    row_run = server.log.board["manager_actions"][req_run]
    assert row_run["status"] == "failed"
    assert "still running" in row_run["detail"]
    assert "stopped-worker" in server.log.board["sessions"]
    server.log.board["sessions"]["stopped-worker"]["running"] = False

    # 3) Target loses managed authority before Allow -> fails cleanly
    req_scope = json.loads(
        _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})[1]
    )["request_id"]
    save_edges(
        server.config.home,
        [
            {"pair": ["boss", "stopped-worker"], "manages": False},
            ["boss", "stopped-screen"],
        ],
    )
    _decide_and_wait(server, req_scope, "allow")
    row_scope = server.log.board["manager_actions"][req_scope]
    assert row_scope["status"] == "failed"
    assert "not a session you manage" in row_scope["detail"]
    assert "stopped-worker" in server.log.board["sessions"]

    # Restore edge and test rename before Allow -> forgets renamed target by stable ID
    save_edges(
        server.config.home,
        [["boss", "stopped-worker"], ["boss", "stopped-screen"]],
    )
    req_ren = json.loads(
        _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})[1]
    )["request_id"]
    server.log.append(
        {"type": "session_rename", "old": "stopped-worker", "new": "renamed-worker"}
    )
    save_edges(
        server.config.home,
        [["boss", "renamed-worker"], ["boss", "stopped-screen"]],
    )
    _decide_and_wait(server, req_ren, "allow")
    row_ren = server.log.board["manager_actions"][req_ren]
    assert row_ren["status"] == "applied"
    assert row_ren["target_name"] == "renamed-worker"
    assert "renamed-worker" not in server.log.board["sessions"]

    # 4) Target forgotten and name reused by a new session before Allow -> refuses without touching new session
    req_reuse = json.loads(
        _call_tool(server, "boss", "forget_session", {"name": "stopped-screen"})[1]
    )["request_id"]
    server.log.append({"type": "session_forget", "name": "stopped-screen"})
    reused_dir = tmp_path / "reused"
    reused_dir.mkdir()
    seed_session(
        server,
        "stopped-screen",
        reused_dir,
        "conv-reused",
        driver="claude",
        kind="sdk",
        role="worker",
        running=False,
        sid="id-reused",
    )
    _decide_and_wait(server, req_reuse, "allow")
    row_reuse = server.log.board["manager_actions"][req_reuse]
    assert row_reuse["status"] == "failed"
    assert "no longer on the board" in row_reuse["detail"]
    assert server.log.board["sessions"]["stopped-screen"]["id"] == "id-reused"


def test_prompts_document_forget_session():
    """manager.md and contract-mcp.md document forget_session and manager_forget_sessions."""
    contract = (REPO_PROMPTS / "contract-mcp.md").read_text(encoding="utf-8")
    manager = (REPO_PROMPTS / "manager.md").read_text(encoding="utf-8")
    assert "forget_session" in contract
    assert "forget_session" in manager
    assert "manager_forget_sessions" in manager


@pytest.mark.parametrize("mode", ["on", "ask"])
def test_forget_pins_stable_session_id_across_lock_release(env, monkeypatch, mode):
    """Queued renames during runner_alive_or_draining cannot redirect forget_session to another session."""
    _, server, _ = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": mode}
    )

    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = 0

    async def _slow_check(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if (mode == "on" and calls == 1) or (mode == "ask" and calls == 2):
            entered.set()
            await gate.wait()
        return False

    monkeypatch.setattr(
        "flotilla.lifecycle.snapshots.runner_alive_or_draining", _slow_check
    )

    async def _scenario():
        async def _swap_names():
            await entered.wait()
            ren1 = asyncio.create_task(
                control.rename(server, "stopped-worker", "stopped-worker-renamed")
            )
            await asyncio.sleep(0)
            ren2 = asyncio.create_task(
                control.rename(server, "unmanaged-worker", "stopped-worker")
            )
            await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(ren1, ren2)

        if mode == "on":
            swap = asyncio.create_task(_swap_names())
            code, msg = await tool_ops.answer_tool(
                server,
                "boss",
                {"tool": "forget_session", "args": {"name": "stopped-worker"}},
            )
            await swap
            assert code == 2
            assert "no longer on the board" in msg
        else:
            code, msg = await tool_ops.answer_tool(
                server,
                "boss",
                {"tool": "forget_session", "args": {"name": "stopped-worker"}},
            )
            assert code == 0, msg
            req_id = json.loads(msg)["request_id"]
            swap = asyncio.create_task(_swap_names())
            await manager_actions.decide(server, req_id, "allow")
            await server.manager_action_tasks[req_id]
            await swap
            row = server.log.board["manager_actions"][req_id]
            assert row["status"] == "failed"
            assert "no longer on the board" in row["detail"]

        # Unmanaged session must NOT have been forgotten; original target remains intact too
        sessions = server.log.board["sessions"]
        assert sessions["stopped-worker"]["id"] == "id-unmanaged"
        assert sessions["stopped-worker-renamed"]["id"] == "id-stopped"
        audits = [
            e for e in server.log.events if e["type"] == "manager_session_control"
        ]
        assert len(audits) == 1
        assert audits[0]["status"] == "failed"
        assert audits[0]["target"] == "id-stopped"

    asyncio.run(_scenario())


def test_forget_rechecks_managed_scope_after_async_runner_check(env, monkeypatch):
    """Revoking manages authority while runner_alive_or_draining yields aborts forget_session."""
    _, server, _ = env
    server.log.append(
        {"type": "setting", "key": "manager_forget_sessions", "value": "on"}
    )

    async def _revoke_mid_check(*_args, **_kwargs):
        control.set_pair_manages(server, "boss", "stopped-worker", False)
        return False

    monkeypatch.setattr(
        "flotilla.lifecycle.snapshots.runner_alive_or_draining", _revoke_mid_check
    )

    code, msg = _call_tool(server, "boss", "forget_session", {"name": "stopped-worker"})
    assert code == 2
    assert "not a session you manage" in msg
    assert "stopped-worker" in server.log.board["sessions"]
