"""Check guardrail authority through manager requests and approval execution."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from _server_fixtures import seed_session
from test_codebase_memory import _make_scratch_server

from flotilla import control
from flotilla.coordination import manager_actions
from flotilla.coordination.graph import save_edges


@pytest.fixture
def manager_board(tmp_path, monkeypatch):
    """Use a real isolated board and replace only runner startup and readiness."""
    server = _make_scratch_server(tmp_path)
    for name in ("boss", "worker", "peer"):
        seed_session(
            server,
            name,
            tmp_path,
            f"conv-{name}",
            driver="claude",
            kind="sdk",
            running=False,
            role="manager" if name == "boss" else "worker",
            sid=f"id-{name}",
        )
    save_edges(server.config.home, [["boss", "worker"], ["boss", "peer", {"manages": False}]])
    for key in ("manager_control_sessions", "manager_start_session"):
        server.log.append({"type": "setting", "key": key, "value": "on"})
    spawn = Mock(return_value=Mock(pid=12345, poll=lambda: 0))
    monkeypatch.setattr(control, "spawn_detached", spawn)
    monkeypatch.setattr(server, "await_worktree_runner", AsyncMock())
    yield server, spawn
    server.log.db.close()


@pytest.fixture(params=["set_session_guardrails", "start_session"])
def action(request):
    """Prepare equivalent requests for an existing worker and a new one."""
    if request.param == "start_session":
        return request.param, {"name": "new-worker", "summary": "Check the change."}, "guardrails"
    return request.param, {"name": "worker"}, "mode"


@pytest.mark.parametrize(
    "manager_mode,requested,allowed",
    [
        ("off", "off", True),
        ("off", "observe", True),
        ("off", "ask", True),
        ("observe", "off", False),
        ("observe", "observe", True),
        ("observe", "ask", True),
        ("ask", "off", False),
        ("ask", "observe", False),
        ("ask", "ask", True),
    ],
)
def test_manager_guardrail_authority(manager_board, action, manager_mode, requested, allowed):
    """Require the worker's explicit mode to be at least as strict as the manager's."""
    server, spawn = manager_board
    tool, args, field = action
    server.log.append({"type": "session_guardrail_settings", "session": "id-boss", "guardrails": manager_mode})
    sessions = server.log.board["sessions"]
    request = manager_actions.request(server, "id-boss", tool, {**args, field: requested})
    if not allowed:
        with pytest.raises(control.Refused, match="guardrails cannot be more permissive"):
            asyncio.run(request)
        spawn.assert_not_called()
        assert "new-worker" not in sessions
        assert sessions["worker"]["guardrails"] is None
        return

    result = asyncio.run(request)
    assert result["status"] == ("started" if tool == "start_session" else "applied")
    assert result["guardrails"] == sessions[args["name"]]["guardrails"] == requested
    if tool == "start_session":
        spawn.assert_called_once()
        assert spawn.call_args.kwargs["env"]["FLOTILLA_GUARDRAILS"] == requested


@pytest.mark.parametrize("target", ["boss", "peer"])
def test_manager_cannot_set_own_or_unmanaged_guardrails(manager_board, target):
    """Refuse even a tightening request outside managed worker scope."""
    server, _ = manager_board
    with pytest.raises(control.Refused, match=f"{target} is not a session you manage"):
        asyncio.run(
            manager_actions.request(server, "id-boss", "set_session_guardrails", {"name": target, "mode": "ask"})
        )
    assert server.log.board["sessions"][target]["guardrails"] is None


def test_manager_guardrails_rechecked_after_approval(manager_board, action):
    """Reject stale authority when the inherited mode tightens while awaiting approval."""
    server, spawn = manager_board
    tool, args, field = action
    policy = "manager_start_session" if tool == "start_session" else "manager_control_sessions"
    server.log.append({"type": "setting", "key": policy, "value": "ask"})

    async def approve():
        """Allow the pending request and wait for its scheduled execution."""
        result = await manager_actions.request(server, "id-boss", tool, {**args, field: "observe"})
        assert result["status"] == "pending_approval"
        request_id = result["request_id"]
        server.log.append({"type": "setting", "key": "guardrails", "value": "ask"})
        await manager_actions.decide(server, request_id, "allow")
        await server.manager_action_tasks[request_id]
        return server.log.board["manager_actions"][request_id]

    outcome = asyncio.run(approve())
    assert outcome["status"] == "failed"
    assert "guardrails cannot be more permissive" in outcome["detail"]
    spawn.assert_not_called()
    assert "new-worker" not in server.log.board["sessions"]
    assert server.log.board["sessions"]["worker"]["guardrails"] is None
