"""Check actionable questions across the event log and HTTP boundary."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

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
from inproc_fixtures import inproc as inproc

from flotilla import log
from flotilla.coordination import alerts


def _alert(aid, sid, alert_kind, **data):
    """Build a session alert."""
    return dict(
        type="user_alert",
        id=aid,
        session=sid,
        kind=alert_kind,
        text="Ready?",
        data=data,
    )


def _question(qid, sid):
    """Build a durable question."""
    return dict(
        type="user_question",
        id=qid,
        session=sid,
        question="Ready?",
        options=[],
        multi=False,
    )


@pytest.fixture
def board(inproc):
    """Seed parallel requests for two distinct sessions."""
    inproc.start_server()
    for name, sid in [("a", W1), ("b", W2)]:
        inproc._server.log.append_many(
            [
                *_session_event(name, sid, role="manager"),
                _question(name, sid),
                _alert(name, sid, "question", source="flotilla", question_id=name),
                dict(
                    type="secret_request",
                    id=name,
                    session=sid,
                    name="key",
                    label="Key",
                    env_var="KEY",
                    description=None,
                    target_file=None,
                ),
                _alert("key" + name, sid, "secret_request", secret_request_id=name),
                dict(
                    type="manager_action_requested",
                    id=name,
                    alert_id="start" + name,
                    kind="session_start",
                    manager=sid,
                    manager_name=name,
                    input={"name": "worker" + name},
                ),
                _alert(
                    "start" + name,
                    sid,
                    "session_start",
                    request_id=name,
                    status="pending_approval",
                ),
                _alert("err" + name, sid, "session_error"),
            ]
        )
    return inproc


def test_forget_closes_only_own_requests(board):
    """D1. Preserve previous outcomes and the other session on live fold and replay."""
    history = board._server.log
    history.append_many(
        [
            _question("done", W1),
            dict(type="user_question_dismissed", id="done", telegram_message=None),
        ]
    )
    before = deepcopy(history.board)
    start = len(history.events)
    history.append(dict(type="session_forget", name="a"))
    assert [e["type"] for e in history.events[start:]] == ["session_forget"]
    ts = history.events[-1]["ts"]
    for state in [history.board, log.fold(history.events)]:
        assert state["questions"]["a"].get("dismissed_ts") == ts
        assert state["secret_requests"]["a"]["state"] == "declined"
        assert state["secret_requests"]["a"]["declined_ts"] == ts
        assert state["manager_actions"]["a"]["status"] == "denied"
        assert state["questions"]["done"] == before["questions"]["done"]
        for key in ("questions", "secret_requests", "manager_actions"):
            assert state[key]["b"] == before[key]["b"]
        for aid, alert in state["user_alerts"].items():
            if alert["session"] == W1:
                assert alert["resolved_ts"] == alert["seen_ts"] == ts
            else:
                assert alert == before["user_alerts"][aid]


def test_forget_cursor_returns_changed_alerts_once(board):
    """D2. Publish the entire forgotten session delta in newest first order."""
    url = "/api/user-alerts?after="
    cursor = board.get_json(url)["cursor"]
    board._server.log.append(dict(type="session_forget", name="a"))
    result = board.get_json(url + str(cursor))
    assert [
        (a["id"], a["session"], bool(a["seen_ts"]), bool(a["resolved_ts"]))
        for a in result["items"]
    ] == [(aid, None, True, True) for aid in ["erra", "starta", "keya", "a"]]
    assert board.get_json(url + str(result["cursor"]))["items"] == []


@pytest.mark.parametrize("change", ["stop", "disconnect", "replacement", "restart"])
def test_driver_prompt_expiry(board, change):
    """D3. Expire stale and legacy prompts while retaining valid and durable questions."""
    server = board._server
    history = server.log
    sid = history.board["sessions"]["a"]["session_id"]
    prompts = {
        "permission": {"id": "permission", "kind": "permission"},
        "prompt": {"id": "prompt", "kind": "question"},
    }
    history.append_many(
        [
            _alert(
                key,
                W1,
                "question",
                source="driver",
                kind=value["kind"],
                driver_question_id=key,
            )
            for key, value in prompts.items()
        ]
        + [_alert("legacy", W1, "question")]
    )
    link = SimpleNamespace(connected=True, busy=True, phase="tool", questions=prompts)
    server.runners[sid] = link
    alerts.check_alerts(server)
    assert all(
        not history.board["user_alerts"][key].get("resolved_ts") for key in prompts
    )
    cursor = board.get_json("/api/user-alerts?after=")["cursor"]
    if change == "stop":
        history.append(_session_event("a", W1, running=False)[-1])
    elif change == "disconnect":
        link.connected = False
    elif change == "replacement":
        server.runners[sid] = SimpleNamespace(
            connected=True, busy=False, phase="idle", questions={}
        )
    else:
        del server.runners[sid]
        board.stop_server()
        board.start_server()
        server = board._server
    alerts.check_alerts(server)
    rows = server.log.board["user_alerts"]
    assert {
        key for key in [*prompts, "legacy", "a"] if rows[key].get("resolved_ts")
    } == {*prompts, "legacy"}
    delta = board.get_json(f"/api/user-alerts?after={cursor}")
    assert {a["id"] for a in delta["items"] if a["resolved_ts"]} >= set(prompts)
    assert board.post_json("/api/user-questions/a/answer", {"answer": "yes"})[0] == 200


def test_bulk_dismiss_one_batch(board):
    """D6. Dismiss selected open questions once and close their routed asks without delivery."""
    server = board._server
    history = server.log
    history.append_many(
        [
            _question("closed", W1),
            dict(type="user_question_dismissed", id="closed", telegram_message=None),
            *_session_event("mgr", M1, role="manager"),
            peer_message("m1", "a", "mgr", "ask", "Ready?", _ts(5)),
            routed_question("routed", "Ready?", None, "m1", _ts(6)),
            _alert("other", W1, "question", question_id="a", source="flotilla"),
        ]
    )
    server.pending_redeliveries["m1"] = {"attempts": 1}
    url = "/api/user-questions/dismiss"
    body = {"ids": ["routed", "closed", "unknown", "a", "routed"]}
    start = len(history.events)
    with patch.object(history, "append_many", wraps=history.append_many) as batch:
        status, _, raw = board.post_json(url, body)
        assert status == 200
        assert json.loads(raw) == {"dismissed": ["routed", "a"]}
        assert batch.call_count == 1
        for selection in [body, {"ids": []}]:
            status, _, raw = board.post_json(url, selection)
            assert (status, json.loads(raw)) == (200, {"dismissed": []})
        assert batch.call_count == 1
    events = history.events[start:]
    assert [e["id"] for e in events if e["type"] == "user_question_dismissed"] == [
        "routed",
        "a",
    ]
    assert [e["id"] for e in events if e["type"] == "message_closed"] == ["m1"]
    assert "m1" not in server.pending_redeliveries
    assert not {e["type"] for e in events} & {
        "message",
        "peer_queued",
        "user_answer",
        "user_send",
    }
    assert [q["id"] for q in board.get_json("/api/user-questions?open=1")] == ["b"]
    for aid in ["a", "other"]:
        row = history.board["user_alerts"][aid]
        assert row["resolved_ts"] and row["seen_ts"]
    assert log.fold(history.events)["questions"] == history.board["questions"]


def test_bulk_dismiss_validates_ids(board):
    """D6. Reject invalid request bodies without writing events."""
    history = board._server.log
    before = len(history.events)
    for body in [{}, {"ids": "a"}, {"ids": [1]}]:
        assert board.post_json("/api/user-questions/dismiss", body)[0] == 422
    assert len(history.events) == before


def test_late_transcript_waits_for_matching_connected_prompt(tmp_path):
    """D3. A late transcript cannot revive a prompt absent from the runner."""
    from test_dead_ask_user import (
        QUESTIONS,
        ask_record,
        load_main_transcript,
        make_server,
    )

    server, _, sid = make_server(tmp_path, status="busy")
    link = SimpleNamespace(connected=False, busy=False, phase="idle", questions={})
    server.runners[sid] = link
    try:
        load_main_transcript(
            server, sid, [ask_record("2026-11-19T00:01:00.000Z", uid="ask1")]
        )
        alerts.check_alerts(server)
        alerts.check_alerts(server)
        assert not [
            e
            for e in server.log.events
            if e["type"] == "user_alert" and e["kind"] == "question"
        ]

        request = {"type": "question", "id": "ask1", "questions": QUESTIONS}
        previous = None
        for attempt in (1, 2):
            link.connected = link.busy = True
            link.phase = "tool"
            link.questions["ask1"] = request
            alerts.check_alerts(server)
            alerts.check_alerts(server)
            rows = server.log.board["user_alerts"]
            prompts = [a for a in rows.values() if a["kind"] == "question"]
            assert len(prompts) == attempt
            [prompt] = [a for a in prompts if not a.get("resolved_ts")]
            assert prompt["data"]["tool_use_id"] == "ask1"
            if previous is not None:
                assert prompt["id"] != previous["id"]
                assert rows[previous["id"]] == previous
                break

            link.connected = link.busy = False
            link.phase = "idle"
            link.questions.clear()
            alerts.check_alerts(server)
            previous = deepcopy(rows[prompt["id"]])
            assert previous["resolved_ts"] and previous["seen_ts"]
            assert previous["resolution"]["reason"] == "cancelled"
    finally:
        server.log.db.close()


def test_session_forget_closes_resource_alert_and_allows_fresh_episode(tmp_path):
    """Forgetting the top contributor closes board['resource_alerts'] so cursor polls stay empty and ongoing pressure opens a new alert."""
    import asyncio
    from flotilla import R
    from flotilla.api import alerts as api_alerts
    from flotilla.server import Config, Server
    from flotilla.telemetry.resource_alerts import ResourceMonitor

    server = Server(
        Config(
            home=tmp_path,
            claude_home=tmp_path / "claude",
            harness=None,
            port=0,
            bind="127.0.0.1",
            frontend_dist=tmp_path / "dist",
        )
    )
    try:
        sess_rows = [
            {"id": "sid_a", "name": "a", "mem_bytes": 4_000_000_000, "cpu_pct": 10.0, "jobs": []},
            {"id": "sid_b", "name": "b", "mem_bytes": 3_000_000_000, "cpu_pct": 10.0, "jobs": []},
        ]
        stats = {
            "mem_total": 8_000_000_000,
            "mem_free": 400_000_000,
            "swap_used": 0,
            "load_1": 1.0,
            "cpus": 4,
        }
        server.log.append_many([
            {
                "type": "session_new",
                "id": "sid_a",
                "name": "a",
                "agent": "claude",
                "driver": "claude",
                "kind": "sdk",
                "session_id": "conv_a",
                "dir": str(tmp_path),
                "summary": "a",
                "role": None,
            },
            {
                "type": "session_new",
                "id": "sid_b",
                "name": "b",
                "agent": "claude",
                "driver": "claude",
                "kind": "sdk",
                "session_id": "conv_b",
                "dir": str(tmp_path),
                "summary": "b",
                "role": None,
            },
            {
                "type": "user_alert",
                "id": "ua1",
                "kind": "resource",
                "session": "sid_a",
                "text": "Host memory high",
                "data": {
                    "level": "warning",
                    "host": None,
                    "reasons": ["memory"],
                    "sessions": sess_rows,
                    "stats": stats,
                },
            },
            {
                "type": "resource_alert",
                "id": "ua1",
                "host": None,
                "level": "warning",
                "sessions": sess_rows,
                "stats": stats,
                "reasons": ["memory"],
            },
        ])
        mon = ResourceMonitor(server)
        server.log.append({"type": "session_forget", "name": "a"})

        ua = server.log.board["user_alerts"]["ua1"]
        ra = server.log.board["resource_alerts"]["ua1"]
        assert ua["resolved_ts"] is not None
        assert ra["resolved_ts"] == ua["resolved_ts"]

        prev = R.flotilla
        R.flotilla = server
        try:
            cursor = str(len(server.log.events))
            res = asyncio.run(api_alerts.get_user_alerts(after=cursor))
            assert res["items"] == []
            assert res["cursor"] == cursor
        finally:
            R.flotilla = prev

        # Ongoing host pressure opens a fresh live alert instead of mutating the retired one.
        mon._publish(None, "warning", 1000.0, stats, None, {("memory", None)}, set(), ra)
        new_id = mon.open.get((None, "warning"))
        assert new_id is not None and new_id != "ua1"
        fresh = server.log.board["user_alerts"][new_id]
        assert fresh["resolved_ts"] is None and fresh["seen_ts"] is None
    finally:
        server.log.db.close()
