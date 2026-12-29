"""Check session dismissal through the MCP dispatcher and board."""

import asyncio
import json

import pytest
from _policy_fixtures import (
    M1,
    W1,
    W2,
    _session_event,
    _ts,
    peer_message,
    routed_question,
)
from _server_fixtures import _answer_tool
from ctl_fixtures import strip_ts
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from inproc_fixtures import InprocFlotilla
from telegram_fixtures import CHAT, TOKEN, TOPICS

from flotilla import log
from flotilla.api import router
from flotilla.coordination import alerts, questions
from flotilla.coordination.tools import tools_for
from flotilla.safety.telegram import Telegram


@pytest.fixture
def board(monkeypatch):
    """Seed an isolated board with an open question from a worker."""
    monkeypatch.setattr("conftest.free_port", lambda: 0)
    board = InprocFlotilla()
    try:
        board.start_server(serve_commit="a" * 40)
        history = board._server.log
        for event in [
            *_session_event("a", W1),
            *_session_event("b", W2),
            *_session_event("mgr", M1, role="manager"),
        ]:
            history.append(event)
        history.append(
            {
                "type": "user_question",
                "id": "q42",
                "session": W1,
                "question": "Deploy?",
                "options": ["Yes", "No"],
                "multi": False,
            }
        )
        for aid in ["a1", "a2"]:
            history.append(
                {
                    "type": "user_alert",
                    "id": aid,
                    "session": W1,
                    "kind": "question",
                    "text": "Deploy?",
                    "data": {
                        "source": "flotilla",
                        "question_id": "q42",
                        "options": ["Yes", "No"],
                        "multi": False,
                    },
                }
            )
        yield board
    finally:
        board.cleanup()


@pytest.mark.parametrize("role", ["worker", "manager"])
def test_dismiss_schema(role):
    """D1. Require only the ID and accept a nullable string reason."""
    schemas = {tool.name: tool.schema for tool in tools_for(role)}
    assert "dismiss_question" in schemas
    schema = schemas["dismiss_question"]
    assert schema["required"] == ["id"]
    assert schema["properties"]["id"]["type"] == "string"
    assert set(schema["properties"]["reason"]["type"]) == {"string", "null"}


@pytest.mark.parametrize("access", ["read", "edit", "full"])
def test_delegate_cannot_dismiss_parent_question(board, access):
    """D1. Refuse delegates even when the parent owns the question."""
    history = board._server.log
    history.append(
        {
            "type": "delegate_start",
            "id": "d1",
            "session": W1,
            "agent": "claude",
            "access": access,
            "cwd": str(board.home),
            "prompt_head": "Check",
        }
    )
    before = history.events.copy()
    code, _ = _answer_tool(board, "a", "dismiss_question", {"id": "q42"}, delegate="d1")
    assert code == 2
    assert history.events == before


def test_dismiss_and_replay(board):
    """D2/D3. Return the updated view and resolve every matching alert without input."""
    history = board._server.log
    [original] = questions.questions(board._server, False)
    before = len(history.events)
    code, out = _answer_tool(
        board, "a", "dismiss_question", {"id": "q42", "reason": "  Peer replied  "}
    )
    assert code == 0, out
    events = history.events[before:]
    [dismissal] = [e for e in events if e["type"] == "user_question_dismissed"]
    meta = {"dismissed_by": "session", "dismiss_reason": "Peer replied"}
    assert strip_ts(dismissal) == {
        "type": "user_question_dismissed",
        "id": "q42",
        "telegram_message": None,
        **meta,
    }
    expected = {**original, "dismissed_ts": dismissal["ts"], **meta}
    assert json.loads(out) == expected
    assert questions.questions(board._server, False) == [expected]
    assert questions.questions(board._server, True) == []
    assert not [e for e in events if e["type"] in {"user_answer", "user_send"}]
    resolved = [e for e in events if e["type"] == "user_alert_resolved"]
    assert sorted(e["id"] for e in resolved) == ["a1", "a2"]
    replay = log.fold(history.events)
    assert replay["questions"] == history.board["questions"]
    assert replay["user_alerts"] == history.board["user_alerts"]
    for event in resolved:
        assert replay["user_alerts"][event["id"]]["resolved_ts"] == event["ts"]
        data = alerts.alert_view(board._server, replay["user_alerts"][event["id"]])[
            "data"
        ]
        assert data["dismissed_ts"] == dismissal["ts"]
        assert {key: data[key] for key in meta} == meta


@pytest.mark.parametrize(
    "args",
    [{}, {"reason": None}, {"reason": " \t\n "}, {"reason": "  " + "x" * 501 + " "}],
    ids=["omitted", "null", "blank", "long"],
)
def test_dismiss_reason(board, args):
    """D4. Trim before truncation and omit absent or blank reasons."""
    code, out = _answer_tool(board, "a", "dismiss_question", {"id": "q42", **args})
    assert code == 0, out
    [event] = [
        e for e in board._server.log.events if e["type"] == "user_question_dismissed"
    ]
    if (args.get("reason") or "").strip():
        assert event["dismiss_reason"] == "x" * 500
    else:
        assert "dismiss_reason" not in event


def test_dismiss_routed_question(board):
    """D5. Close the outstanding ask and cancel redelivery without a reply."""
    server = board._server
    server.log.append(peer_message("m1", "a", "mgr", "ask", "Ready?", _ts(5)))
    server.log.append(routed_question("q43", "Ready?", None, "m1", _ts(6)))
    server.pending_redeliveries["m1"] = {"attempts": 1}
    before = len(server.log.events)
    code, out = _answer_tool(board, "a", "dismiss_question", {"id": "q43"})
    assert code == 0, out
    events = server.log.events[before:]
    assert [(e["id"], e["by"]) for e in events if e["type"] == "message_closed"] == [
        ("m1", "session")
    ]
    assert "m1" not in server.pending_redeliveries
    assert not [
        e
        for e in events
        if e["type"] in {"message", "peer_queued", "user_answer", "user_send"}
    ]


@pytest.mark.parametrize(
    "caller,qid,close",
    [
        ("a", "", None),
        ("a", "q999", None),
        ("b", "q42", None),
        ("a", "q42", "answer"),
        ("a", "q42", "dismiss"),
    ],
)
def test_refuse_invalid_dismissal(board, caller, qid, close):
    """D6. Reject invalid IDs, other owners and closed questions without changes."""
    if close == "answer":
        questions.answer(board._server, "q42", "Yes")
    elif close == "dismiss":
        questions.dismiss(board._server, "q42")
    history = board._server.log
    before = history.events.copy()
    code, _ = _answer_tool(board, caller, "dismiss_question", {"id": qid})
    assert code == 2
    assert history.events == before


@pytest.mark.parametrize("source", ["session", "telegram", "http"])
def test_dismiss_card(board, monkeypatch, source):
    """D7. Reconcile the saved card and preserve user dismissal provenance."""
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", TOKEN)
    server = board._server
    bot = Telegram(server)
    bot.state["linked"] = {"chat_id": CHAT, "user_id": 42}
    bot.state["topics"] = TOPICS.copy()
    [original] = questions.questions(board._server, False)
    bot.notify(next(e for e in server.log.events if e["type"] == "user_alert"))
    [card] = bot.queue
    bot._finish_send(card, {"message_id": 123})
    origin = {"chat_id": CHAT, "message_id": 123}
    if source == "session":
        code, out = _answer_tool(board, "a", "dismiss_question", {"id": "q42"})
        assert code == 0, out
    elif source == "telegram":
        view = questions.dismiss(server, "q42", telegram_message=origin)
    else:

        async def dismiss_http():
            """Exercise the user route without opening a socket."""
            app = FastAPI()
            app.include_router(router, prefix="/api")
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=board.origin
            ) as client:
                response = await client.post("/api/user-questions/q42/dismiss", json={})
                assert response.status_code == 200
                return response.json()

        view = asyncio.run(dismiss_http())
    [event] = [e for e in server.log.events if e["type"] == "user_question_dismissed"]
    if source != "session":
        assert view == {**original, "dismissed_ts": event["ts"]}
        assert strip_ts(event) == {
            "type": "user_question_dismissed",
            "id": "q42",
            "telegram_message": origin if source == "telegram" else None,
        }
    bot.notify(event)
    deletes = [item for item in bot.queue if item["method"] == "deleteMessage"]
    [delete_item] = deletes
    assert delete_item["params"] == {"chat_id": CHAT, "message_id": 123}
    bot._fallback_cleanup(delete_item, permanent=True)
    edits = [
        item["params"] for item in bot.queue if item["method"] == "editMessageText"
    ]
    [edit] = edits
    assert edit["message_id"] == 123
    assert edit["chat_id"] == CHAT
    assert edit["reply_markup"] == {"inline_keyboard": []}
    if source == "session":
        assert edit["text"] == card["params"]["text"] + "\n\nDismissed by session"
    else:
        ending = "Dismissed" if source == "telegram" else "Dismissed on board"
        assert edit["text"] == card["params"]["text"] + "\n\n" + ending


def test_dismiss_question_holds_server_lock_and_hides_other_session_closed_state(
    board,
):
    """dismiss_question serializes under server.lock and checks ownership before closed state."""
    from flotilla.coordination.tool_ops import answer_tool

    server = board._server
    questions.answer(server, "q42", "Yes")

    # Session b must not learn whether session a's question was answered or dismissed.
    code, out = asyncio.run(
        answer_tool(
            server,
            "b",
            {"tool": "dismiss_question", "args": {"id": "q42", "reason": None}},
        )
    )
    assert code == 2
    assert out == "you can only dismiss your own questions"

    # dismiss_question must wait while server.lock is held.
    qid2 = questions.ask(server, "a", "Lock check?", None, False)

    async def check_lock():
        async with server.lock:
            task = asyncio.create_task(
                answer_tool(
                    server,
                    "a",
                    {"tool": "dismiss_question", "args": {"id": qid2, "reason": None}},
                )
            )
            await asyncio.sleep(0.05)
            assert not task.done(), "dismiss_question bypassed server.lock"
        return await task

    code2, out2 = asyncio.run(check_lock())
    assert code2 == 0, out2
    assert json.loads(out2)["dismissed_by"] == "session"
