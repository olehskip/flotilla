"""Read state follows user actions across notification entry points."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_manager_guardrails
from _server_fixtures import seed_session
from inproc_fixtures import InprocFlotilla
from test_approval_redirect_and_guardrails_fixes import _perm_question
from test_auto_continue import ERROR, SESSION_NEW, W1, continue_server

from flotilla import R, control
from flotilla.coordination import alerts, manager_actions, questions
from flotilla.coordination.graph import save_edges
from flotilla.lifecycle.auto_continue import allow_auto_continue
from flotilla.log import fold
from flotilla.safety import secret_requests
from flotilla.safety.telegram import Telegram
from flotilla.telemetry import provider_incidents
from flotilla.telemetry.alarm_base import AlertLifecycle

manager_board = test_manager_guardrails.manager_board


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Use TestClient without reserving an unused TCP port."""
    monkeypatch.setattr("conftest.free_port", lambda: 0)
    monkeypatch.setenv(
        "FLOTILLA_PROVIDER_INCIDENT_SCOPES",
        json.dumps(
            {
                "primary": {
                    "members": {"id-worker": "claude"},
                    "shared_window": "five_hour",
                },
            }
        ),
    )
    client = InprocFlotilla()
    try:
        client.start_server()
        server = client._server
        seed_session(
            server,
            "worker",
            tmp_path,
            "conv-worker",
            driver="claude",
            kind="sdk",
            running=True,
            sid="id-worker",
        )
        questions.alert(server, "worker", "Unrelated")
        yield client
    finally:
        client.cleanup()


def assert_read_once(server, alert_id):
    """D9. Check event identity, original timestamp, public view and replay."""
    events = server.log.events
    seen = [e for e in events if e["type"] == "user_alert_seen"]
    assert [e["id"] for e in seen] == [alert_id]
    replay = fold(events)["user_alerts"]
    assert replay == server.log.board["user_alerts"]
    assert {k: a["seen_ts"] for k, a in replay.items() if a.get("seen_ts")} == {
        alert_id: seen[0]["ts"]
    }
    assert alerts.alert_view(server, replay[alert_id])["seen_ts"] == seen[0]["ts"]


@pytest.mark.parametrize("decision", ["allow", "deny"])
@pytest.mark.parametrize(
    "tool,policy,args",
    [
        (
            "start_session",
            "manager_start_session",
            {"name": "new-worker", "summary": "Check changes."},
        ),
        (
            "set_pair",
            "manager_edit_peers",
            {"a": "worker", "b": "peer", "action": "add"},
        ),
        (
            "set_session_guardrails",
            "manager_control_sessions",
            {"name": "worker", "mode": "ask"},
        ),
    ],
)
def test_decision_reads_and_resolves_only_the_request(
    manager_board, decision, tool, policy, args
):
    """D1/D3. Allow and deny each manager action independently of its execution."""
    server, _ = manager_board
    save_edges(server.config.home, [["boss", "worker"], ["boss", "peer"]])
    server.log.append({"type": "setting", "key": policy, "value": "ask"})
    questions.alert(server, "worker", "Unrelated")

    async def decide():
        """Make a user decision and await any scheduled execution."""
        result = await manager_actions.request(server, "id-boss", tool, args)
        request_id = result["request_id"]
        await manager_actions.decide(server, request_id, decision)
        if task := server.manager_action_tasks.get(request_id):
            await task
        return server.log.board["manager_actions"][request_id]["alert_id"]

    alert_id = asyncio.run(decide())
    assert server.log.board["user_alerts"][alert_id]["resolved_ts"]
    assert_read_once(server, alert_id)


@pytest.mark.parametrize(
    "action,body", [("answer", {"answer": "Yes"}), ("dismiss", {})]
)
@pytest.mark.parametrize("already_seen", [False, True])
def test_question_action_reads_once(board, action, body, already_seen):
    """D2/D4/D9. Acting via Questions after opening the drawer preserves the first read."""
    server = board._server
    qid = questions.ask(server, "worker", "Continue?", ["Yes", "No"], False)
    alert_id = next(reversed(server.log.board["user_alerts"]))
    if already_seen:
        assert board.post_json(f"/api/user-alerts/{alert_id}/seen", {})[0] == 200
    assert board.post_json(f"/api/user-questions/{qid}/{action}", body)[0] == 200
    assert server.log.board["user_alerts"][alert_id]["resolved_ts"]
    assert_read_once(server, alert_id)


@pytest.mark.parametrize(
    "kind,answer",
    [("permission", "Allow"), ("permission", "Deny"), ("question", "Allow")],
)
def test_driver_answer_reads_alert(board, monkeypatch, kind, answer):
    """D4. User answers to driver questions and permissions mark the alert read."""
    server = board._server
    prompt = _perm_question("call", question="Proceed?", kind=kind)
    server.runners["id-worker"] = SimpleNamespace(
        connected=True, busy=True, phase="tool", questions={"call": prompt}
    )
    alerts.ensure_driver_question_alert(server, "id-worker", prompt)
    alert_id = next(reversed(server.log.board["user_alerts"]))
    monkeypatch.setattr(control, "runner_call", AsyncMock(return_value={"ok": True}))
    asyncio.run(control.answer_question(server, "worker", "call", {"Proceed?": answer}))
    assert_read_once(server, alert_id)


def test_cancelled_prompt_reads_alert_once(board):
    """D8. Cancellation resolves the prompt and marks its alert seen."""
    server = board._server
    alerts.ensure_driver_question_alert(server, "id-worker", _perm_question("call"))
    alert_id = next(reversed(server.log.board["user_alerts"]))
    alerts.resolve_driver_question_alert(server, "id-worker", "call", reason="cancelled")
    [resolution] = [
        e for e in server.log.events if e["type"] == "user_alert_resolved"
    ]
    assert resolution["id"] == alert_id
    assert server.log.board["user_alerts"][alert_id]["resolved_ts"] == resolution["ts"]
    assert_read_once(server, alert_id)


@pytest.mark.parametrize("reason,via", [("expired", None), ("answered", "manager")])
def test_nonuser_resolution_keeps_alert_unread(board, reason, via):
    """D8. Expiry and manager answers resolve without reading."""
    server = board._server
    alerts.ensure_driver_question_alert(server, "id-worker", _perm_question("call"))
    alert_id = next(reversed(server.log.board["user_alerts"]))
    alerts.resolve_driver_question_alert(
        server, "id-worker", "call", reason=reason, answered_via=via
    )
    alert = server.log.board["user_alerts"][alert_id]
    assert alert["resolved_ts"]
    assert not alert.get("seen_ts")
    assert not any(e["type"] == "user_alert_seen" for e in server.log.events)


@pytest.mark.parametrize(
    "action,body", [("provide", {"value": "example"}), ("decline", {})]
)
def test_secret_action_reads_alert(board, action, body):
    """D5. Providing or declining a secret through its API reads its alert."""
    server = board._server
    request = secret_requests.request_secret(server, "worker", "demo", "Demo")
    alert_id = next(reversed(server.log.board["user_alerts"]))
    assert (
        board.post_json(f"/api/secret-requests/{request['id']}/{action}", body)[0]
        == 200
    )
    assert_read_once(server, alert_id)


def test_manual_recovery_reads_alert_once(board):
    """D6/D9. Repeating a confirmed recovery reads the alert once."""
    server = board._server
    provider_incidents.observe_failure(server, "primary", "account_hold")
    alert_id = next(reversed(server.log.board["user_alerts"]))
    for _ in range(2):
        assert (
            board.post_json(
                "/api/provider-incidents/pi1/recover",
                {"confirmed": True, "hold_generation": 1},
            )[0]
            == 200
        )
    assert_read_once(server, alert_id)


def test_block_reads_only_matching_intruder(board, monkeypatch):
    """D7/D9. Blocking a different or already blocked ID emits no spare reads."""
    server = board._server
    monkeypatch.setattr(R, "telegram", Telegram(server))
    for uid in (11, 22):
        R.telegram.intruder(
            {"id": uid, "first_name": "Guest"},
            {"id": uid, "type": "private"},
            {"text": "Hi"},
            None,
        )
    alert_id = next(reversed(server.log.board["user_alerts"]))
    for uid in (33, 22, 22):
        assert board.post_json("/api/telegram/block", {"user_id": uid})[0] == 200
    assert_read_once(server, alert_id)


@pytest.mark.parametrize("reason", ["reset", "allowed"])
def test_automatic_recovery_keeps_alert_unread(board, reason):
    """D6/D8. Quota resets and automatic allowance changes are not user decisions."""
    server = board._server
    provider_incidents.observe_failure(
        server, "primary", "quota", "five_hour", "2099-01-01T00:00:00Z"
    )
    incident = provider_incidents.active_incident(server, "primary")
    provider_incidents.recover(server, incident, reason)
    assert incident["status"] == "recovering"
    assert not any(e["type"] == "user_alert_seen" for e in server.log.events)


def test_allow_auto_continue_reads_only_current_error(tmp_path):
    """D12. Reject stale shortcuts and read only this session's matching error."""
    server = continue_server(tmp_path, [SESSION_NEW, ERROR])
    try:
        session = server.log.board["sessions"]["w1"]
        stamp = session["error"]["ts"]
        stale = SESSION_NEW["ts"]
        errors = AlertLifecycle(server, "session_error")
        errors.trigger(W1, ERROR["text"], {"error_ts": stale})
        errors.trigger("id-other", ERROR["text"], {"error_ts": stamp})
        current = errors.trigger(W1, ERROR["text"], {"error_ts": stamp})
        with pytest.raises(control.Refused):
            allow_auto_continue(server, "w1", stale)
        assert not any(e["type"] == "user_alert_seen" for e in server.log.events)
        allow_auto_continue(server, "w1", stamp)
        assert session["auto_continue"] is True
        assert_read_once(server, current)
    finally:
        server.log.db.close()
