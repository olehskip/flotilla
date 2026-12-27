"""Tests for specs/question-redirect-and-workspaces-radar.md (D1-D14).

Covers worker question redirection to managing managers (board/session settings,
routing, disambiguation, manager answer/refuse escalation, automatic unavailability
fallback, direct user answer/dismiss, chat provenance backward compatibility),
worktrees default base & squash-merge content detection, stale triage classification,
merge-tree conflict radar with exact file paths, periodic deduplicated worktree_conflict
alerts, read-only `flotilla workspaces` CLI, Hypothesis properties (D7/D9/D10),
merge-driver non-execution security guards (D8/D10), and Node/TS unit + SSR tests
for the frontend (D13/D14).
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
import sdk_fixtures
from _policy_fixtures import (
    M1,
    M2,
    W1,
    W2,
    _session_event,
    needs_node,
    peer_message,
    policy_server,
    routed_question,
    run_ssr_node,
)
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import (
    mcp_session,
    message_lines,
    refusal,
    say,
    stable_id,
)
from night_helpers import seed_events
from test_auto_reload import _session_new, _session_state, _ts
from test_graph_edit import write_graph

from flotilla import log
from flotilla.coordination import questions
from flotilla.lifecycle import worktrees
from flotilla.coordination import say as say_mod
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, empty_board, fold

sdk_env = sdk_fixtures.sdk

_run_ssr_node = partial(run_ssr_node, "question")


def _git(*args: str, cwd: Path) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(path: Path) -> Path:
    """Create an isolated git repo on branch main with local author identity."""
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-qb", "main", cwd=path)
    _git("config", "user.name", "Flotilla Test", cwd=path)
    _git("config", "user.email", "test@flotilla.local", cwd=path)
    (path / "a.txt").write_text("base-a\n")
    _git("add", "a.txt", cwd=path)
    _git("commit", "-qm", "initial", cwd=path)
    return path


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        _git("add", rel, cwd=repo)
    _git("commit", "-qm", msg, cwd=repo)
    return _git("rev-parse", "HEAD", cwd=repo)


def _question_alerts(flotilla) -> list[dict]:
    got = flotilla.get_json("/api/user-alerts?after=")
    items = got["items"] if isinstance(got, dict) and "items" in got else got
    return [a for a in items if a.get("kind") == "question"]


def _user_questions(flotilla, query: str = "") -> list[dict]:
    got = flotilla.get_json(f"/api/user-questions{query}")
    return got["items"] if isinstance(got, dict) and "items" in got else got


def test_d1_effective_redirect_precedence():
    """D1: effective_redirect honors per-session bool override and falls back to board setting (default False)."""
    board_default = {"settings": {}}
    board_off = {"settings": {"redirect_questions_to_manager": False}}
    board_on = {"settings": {"redirect_questions_to_manager": True}}

    assert questions.effective_redirect(board_default, {"redirect_questions_to_manager": None}) is False
    assert questions.effective_redirect(board_off, {"redirect_questions_to_manager": None}) is False
    assert questions.effective_redirect(board_on, {"redirect_questions_to_manager": None}) is True
    assert questions.effective_redirect(board_off, {"redirect_questions_to_manager": True}) is True
    assert questions.effective_redirect(board_on, {"redirect_questions_to_manager": False}) is False
    assert questions.effective_redirect(board_on, {}) is True


def test_d1_board_settings_defaults_updates_validation_and_replay(inproc):
    """D1: GET/POST /api/settings & /api/board expose redirect_questions_to_manager (False), validate strict bools, preserve across partial updates, and replay."""
    assert DEFAULT_SETTINGS["redirect_questions_to_manager"] is False
    assert "worktree_conflict_radar" not in DEFAULT_SETTINGS
    assert NAME_FIELDS.get("session_question_redirect_settings") == ()
    assert NAME_FIELDS.get("user_question_escalated") == ()
    assert NAME_FIELDS.get("radar_alert") == ()

    inproc.start_server()

    settings0 = inproc.get_json("/api/settings")
    assert settings0["redirect_questions_to_manager"] is False
    assert "worktree_conflict_radar" not in settings0

    board0 = inproc.get_json("/api/board")
    assert board0["redirect_questions_to_manager"] is False
    assert "worktree_conflict_radar" not in board0
    assert board0["settings"]["redirect_questions_to_manager"] is False

    status, body = post(inproc, "/api/settings", {"redirect_questions_to_manager": True})
    assert status == 200 and body["redirect_questions_to_manager"] is True, (status, body)
    setting_evs = [e for e in events_of(inproc, "setting") if e["key"] == "redirect_questions_to_manager"]
    assert len(setting_evs) == 1 and setting_evs[0]["value"] is True, setting_evs

    # Partial update preserves redirect_questions_to_manager
    status, body = post(inproc, "/api/settings", {"auto_continue": True})
    assert status == 200 and body["redirect_questions_to_manager"] is True, (status, body)

    # Non-strict booleans rejected with 422 without logging new setting events
    count_before = len(events_of(inproc, "setting"))
    for bad in (1, 0, "true", None, []):
        st_code, _ = post(inproc, "/api/settings", {"redirect_questions_to_manager": bad})
        assert st_code == 422, (bad, st_code)
    assert len(events_of(inproc, "setting")) == count_before

    # Replay across restart
    inproc.stop_server()
    inproc.start_server()
    settings_replayed = inproc.get_json("/api/settings")
    board_replayed = inproc.get_json("/api/board")
    assert settings_replayed["redirect_questions_to_manager"] is True
    assert board_replayed["redirect_questions_to_manager"] is True
    assert board_replayed["settings"]["redirect_questions_to_manager"] is True


def test_d1_session_question_redirect_settings_api_errors_rename_and_replay(inproc):
    """D1: POST /api/sessions/{name}/question-redirect-settings validates inputs, rejects screen/unknown sessions, logs by stable ID, and survives rename and replay."""
    seed_events(
        inproc,
        [
            *_session_event("w1", W1, kind="sdk", sec=1),
            *_session_event("scr", "id-scr", kind="screen", sec=3),
        ],
    )
    inproc.start_server()

    board0 = inproc.get_json("/api/board")
    assert board0["sessions"]["w1"]["redirect_questions_to_manager"] is None

    # 404 for unknown session
    status, _ = post(
        inproc,
        "/api/sessions/no-such/question-redirect-settings",
        {"redirect_questions_to_manager": True},
    )
    assert status == 404, status

    # 409 for screen session with exact message
    status, body = post(
        inproc,
        "/api/sessions/scr/question-redirect-settings",
        {"redirect_questions_to_manager": True},
    )
    assert status == 409, (status, body)
    detail = body.get("detail", body) if isinstance(body, dict) else str(body)
    assert "scr: Question redirect needs a runner session" in str(detail), body

    # 422 for missing key or non-(StrictBool | None)
    for payload in (
        {},
        {"redirect_questions_to_manager": 1},
        {"redirect_questions_to_manager": "on"},
        {"redirect_questions_to_manager": {}},
    ):
        status, _ = post(inproc, "/api/sessions/w1/question-redirect-settings", payload)
        assert status == 422, (payload, status)
    assert events_of(inproc, "session_question_redirect_settings") == []

    # True, False, None round-trip
    for val in (True, False, None, True):
        status, body = post(
            inproc,
            "/api/sessions/w1/question-redirect-settings",
            {"redirect_questions_to_manager": val},
        )
        assert status == 200 and body == {"redirect_questions_to_manager": val}, (val, status, body)
        assert inproc.get_json("/api/board")["sessions"]["w1"]["redirect_questions_to_manager"] is val

    evs = events_of(inproc, "session_question_redirect_settings")
    assert [(e["session"], e["redirect_questions_to_manager"]) for e in evs] == [
        (W1, True),
        (W1, False),
        (W1, None),
        (W1, True),
    ]

    # Survives rename and restart replay
    status, _ = post(inproc, "/api/sessions/w1/rename", {"name": "w1_renamed"})
    assert status == 200
    inproc.stop_server()
    inproc.start_server()
    replayed = inproc.get_json("/api/board")["sessions"]["w1_renamed"]
    assert replayed["redirect_questions_to_manager"] is True


# D2 — Routing ask_user to active managing manager, disambiguation, and fallback


@needs_screen
def test_d2_ask_user_routes_to_active_managing_manager_and_wildcard(mc):
    """D2: ask_user routes to an active managing manager (direct and wildcard edge), delivers peer ask with numbered options and instructions, and raises no user question alert."""
    start(mc)
    _, _, mgr_tools = mcp_session(mc, "mgr", "--role", "manager")
    _, _, w_tools = mcp_session(mc, "w")
    mgr_sid = stable_id(mc, "mgr")

    # Direct managing edge + per-session override True
    write_graph(mc.home, [["mgr", "w"]])
    status, _ = post(
        mc,
        "/api/sessions/w/question-redirect-settings",
        {"redirect_questions_to_manager": True},
    )
    assert status == 200

    res = w_tools.call(
        "ask_user",
        question="Deploy now?",
        options=["Yes", "No"],
        multi=False,
    )
    assert res == {"id": "q1", "routed_to": "mgr", "message_id": "m1"}, res

    q_evs = events_of(mc, "user_question")
    assert len(q_evs) == 1
    assert q_evs[0]["routed_to"] == mgr_sid
    assert q_evs[0]["routed_to_name"] == "mgr"
    assert q_evs[0]["routed_message_id"] == "m1"

    wait_for(lambda: message_lines(mc, "flotilla_mgr"), 10)
    delivered = "\n".join(message_lines(mc, "flotilla_mgr"))
    assert 'from="w"' in delivered and 'kind="ask"' in delivered and 'id="m1"' in delivered, delivered
    assert 'reply_required="true"' in delivered, delivered
    for token in ("q1", "w", "Deploy now?", "1. Yes", "2. No", "answer", "refuse"):
        assert token in delivered, f"missing {token!r} in routed peer message: {delivered!r}"

    # No user question alert while routed
    quiet()
    assert _question_alerts(mc) == []

    # Wildcard edge ["mgr", "*"] also routes
    write_graph(mc.home, [["mgr", "*"]])
    res2 = w_tools.call("ask_user", question="Proceed with migration?", options=["Go", "Wait"], multi=False)
    assert res2["id"] == "q2" and res2["routed_to"] == "mgr" and res2["message_id"].startswith("m"), res2
    assert _question_alerts(mc) == []


@contextmanager
def _question_server(tmp_path, *, manager=None, worker=None, edges=None, redirect=True, multiple=False):
    """Provide one or two managers and a worker with configurable routing."""
    managers = (
        _session_event("mgr1", M1, role="manager") + _session_event("mgr2", M2, role="manager", sec=3)
        if multiple
        else _session_event("mgr", M1, role="manager", **(manager or {}))
    )
    events = managers + _session_event("w", W1, sec=5 if multiple else 3, **(worker or {}))
    if redirect:
        events.append({"type": "setting", "key": "redirect_questions_to_manager", "value": True, "ts": _ts(50)})
    if edges is None:
        edges = [["mgr1", "w"], ["mgr2", "w"]] if multiple else [["mgr", "w"]]
    with policy_server(tmp_path, events, "d2-") as server:
        write_graph(server.config.home, edges)
        yield server


def _assert_fallback(server, result):
    """Check that the worker has one unrouted question and its matching user alert."""
    assert result == {"id": "q1"}, result
    assert server.log.board["questions"]["q1"].get("routed_to") is None
    alerts = [a for a in server.log.board["user_alerts"].values() if a["kind"] == "question"]
    assert len(alerts) == 1 and alerts[0]["data"]["question_id"] == "q1"
    return alerts[0]["data"]


def _assert_no_peer_message(server):
    """Check that fallback did not send a peer question."""
    assert [e for e in server.log.events if e.get("type") == "message" and e.get("via") == "flotilla"] == []


@pytest.mark.parametrize(
    "started_by,expected",
    [
        ({"session_id": M2, "name": "mgr2"}, ("mgr2", M2)),
        ({"session_id": "id-other", "name": "other"}, None),
        (None, None),
    ],
)
def test_d2_manager_disambiguation(tmp_path, started_by, expected):
    """Only a manager that actually manages the caller can break a tie."""
    with _question_server(tmp_path, multiple=True, worker={"started_by": started_by}) as server:
        actual = questions.managing_manager(server, "w")
        if expected is None:
            assert actual is None
        else:
            assert actual == expected
        if started_by is None:
            result = asyncio.run(questions.ask_or_route(server, "w", "Pick?", ["A", "B"], False))
            assert _assert_fallback(server, result)["source"] == "flotilla"
            _assert_no_peer_message(server)


@pytest.mark.parametrize(
    "label,setup,busy,no_peer_input",
    [
        ("default_off", {"redirect": False}, None, False),
        ("caller_is_manager", {"worker": {"role": "manager"}}, None, False),
        ("caller_isolated", {"worker": {"isolated": True}}, None, False),
        ("manages_false", {"edges": [["mgr", "w", {"manages": False}]]}, None, False),
        ("no_edge", {"edges": []}, None, False),
        ("mgr_stopped", {"manager": {"running": False}}, None, False),
        ("mgr_hibernated", {"manager": {"running": False, "hibernated": True}}, None, False),
        ("mgr_busy_stop", {}, "stop", False),
        ("mgr_busy_hibernate", {}, "hibernate", False),
        ("mgr_screen", {"manager": {"kind": "screen"}}, None, False),
        ("mgr_no_peer_input", {}, None, True),
    ],
)
def test_d2_routing_fallback(tmp_path, label, setup, busy, no_peer_input):
    """Fall back to user alerts when manager routing is unavailable."""
    with _question_server(tmp_path, **setup) as server:
        if busy:
            server.busy["mgr"] = busy
        if no_peer_input:
            server.log.board["sessions"]["mgr"]["capabilities"] = {"peer_input": False}
        result = asyncio.run(questions.ask_or_route(server, "w", f"Q-{label}?", None, False))
        assert _assert_fallback(server, result)["source"] == "flotilla"
        _assert_no_peer_message(server)


@pytest.mark.parametrize("sync", [False, True], ids=["unreachable", "sync"])
def test_d2_ask_without_runner_delivery(tmp_path, monkeypatch, sync):
    """Keep synchronous questions and failed manager deliveries local."""

    async def fail_say(*args, **kwargs):
        return 2, "runner not reachable"

    with _question_server(tmp_path) as server:
        monkeypatch.setattr(say_mod, "say", fail_say)
        if sync:
            qid = questions.ask(server, "w", "Sync ask?", ["A", "B"], False)
            assert qid == "q1"
            _assert_fallback(server, {"id": qid})
            _assert_no_peer_message(server)
        else:
            result = asyncio.run(questions.ask_or_route(server, "w", "Unreachable?", ["Yes"], False))
            _assert_fallback(server, result)


@needs_screen
def test_d3_manager_answers_routed_question_rename_forget_and_409(mc):
    """D3: manager answer delivers peer reply without duplicate user_send, resolves option index, records provenance, tracks rename/forget, and blocks later user answer/dismiss with 409."""
    start(mc)
    _, _, mgr_tools = mcp_session(mc, "mgr", "--role", "manager")
    _, _, w_tools = mcp_session(mc, "w")
    mgr_sid = stable_id(mc, "mgr")

    write_graph(mc.home, [["mgr", "w"]])
    assert post(mc, "/api/settings", {"redirect_questions_to_manager": True})[0] == 200

    asked = w_tools.call("ask_user", question="Deploy now?", options=["Yes", "No"], multi=False)
    assert asked == {"id": "q1", "routed_to": "mgr", "message_id": "m1"}, asked

    # Manager answers using 1-based option index "1" -> "Yes"
    reply = say(mgr_tools, kind="answer", re="m1", text="1")
    m2 = reply["id"]
    assert m2 != "m1"

    wait_for(lambda: message_lines(mc, "flotilla_w"), 10)
    w_msgs = message_lines(mc, "flotilla_w")
    assert any(f'id="{m2}"' in line and 'kind="answer"' in line for line in w_msgs), w_msgs
    quiet()
    assert not any("Answer to your question q1" in line for line in message_lines(mc, "flotilla_w"))
    assert events_of(mc, "user_send") == []

    ans_evs = events_of(mc, "user_answer")
    assert len(ans_evs) == 1
    assert ans_evs[0]["id"] == "q1"
    assert ans_evs[0]["answer"] == "Yes"
    assert ans_evs[0]["answered_via"] == "manager"
    assert ans_evs[0]["answered_by"] == mgr_sid
    assert ans_evs[0]["answered_by_name"] == "mgr"
    assert ans_evs[0]["message_id"] == m2

    [q_view] = _user_questions(mc, "?session=w")
    assert q_view["id"] == "q1"
    assert q_view["answer"] == "Yes"
    assert q_view["answered_ts"] is not None
    assert q_view["answered_via"] == "manager"
    assert q_view["answered_by"] == "mgr"
    assert q_view["answered_by_id"] == mgr_sid
    assert q_view["routed_to"] == "mgr"
    assert q_view["routed_message_id"] == "m1"
    assert q_view["escalated_ts"] is None

    # Subsequent user answer or dismiss returns 409 "q1 is answered"
    for endpoint, payload in (
        ("/api/user-questions/q1/answer", {"answer": "No"}),
        ("/api/user-questions/q1/dismiss", {}),
    ):
        st_code, body = post(mc, endpoint, payload)
        assert st_code == 409, (endpoint, st_code, body)
        assert "q1 is answered" in json.dumps(body), body

    # Rename mgr -> lead and restart serve -> resolves to "lead"
    assert post(mc, "/api/sessions/mgr/rename", {"name": "lead"})[0] == 200
    mc.stop_server()
    start(mc)
    [q_after_rename] = _user_questions(mc, "?session=w")
    assert q_after_rename["routed_to"] == "lead"
    assert q_after_rename["answered_by"] == "lead"

    # Forget lead -> falls back to stored *_name ("mgr"), not None
    assert post(mc, "/api/sessions/lead/stop", {})[0] == 200
    mc.wait_session("lead", {"running": False})
    assert wait_for(lambda: post(mc, "/api/sessions/lead/forget", {})[0] == 200, 10)
    [q_after_forget] = _user_questions(mc, "?session=w")
    assert q_after_forget["routed_to"] == "mgr"
    assert q_after_forget["answered_by"] == "mgr"


def test_d3_complete_manager_answer_multi_and_literal_text(tmp_path):
    """D3: complete_manager_answer resolves comma-separated 1-based indices for multi=True and preserves literal free text."""
    with policy_server(
        tmp_path,
        [
            *_session_event("mgr", M1, role="manager", sec=1),
            *_session_event("w", W1, role="worker", sec=3),
            routed_question("q1", "Pick features", ["Alpha", "Beta", "Gamma"], "m1", _ts(10), multi=True),
            routed_question("q2", "Custom note?", ["Yes", "No"], "m2", _ts(11)),
        ],
        prefix="d3-multi-",
    ) as (server):
        res1 = questions.complete_manager_answer(server, "q1", M1, "mgr", "1, 3", "m10")
        assert res1["answer"] == ["Alpha", "Gamma"], res1
        assert server.log.board["questions"]["q1"]["answered_via"] == "manager"
        assert server.log.board["questions"]["q1"]["answered_by"] == M1

        res2 = questions.complete_manager_answer(server, "q2", M1, "mgr", "Hold until Monday", "m11")
        assert res2["answer"] == "Hold until Monday", res2
        assert server.log.board["questions"]["q2"]["answered_via"] == "manager"


# D4 — Manager escalating a redirected question to the user via `refuse`


@needs_screen
def test_d4_manager_refuse_escalates_to_user_and_ordinary_refuse_unchanged(mc):
    """D4: manager refuse on routed question rejects empty text, escalates to user alert closing m1 without worker peer refuse, blocks later m1 replies, and keeps non-routed refuse intact."""
    start(mc)
    _, _, mgr_tools = mcp_session(mc, "mgr", "--role", "manager")
    _, _, w_tools = mcp_session(mc, "w")
    mgr_sid = stable_id(mc, "mgr")
    w_sid = stable_id(mc, "w")

    write_graph(mc.home, [["mgr", "w"]])
    assert post(mc, "/api/settings", {"redirect_questions_to_manager": True})[0] == 200

    asked = w_tools.call("ask_user", question="Deploy now?", options=["Yes", "No"], multi=False)
    assert asked == {"id": "q1", "routed_to": "mgr", "message_id": "m1"}, asked

    # Empty/whitespace text refused without closing m1 or escalating q1
    err = refusal(say, mgr_tools, kind="refuse", re="m1", text="   ")
    assert err is not None and "empty text" in err, err
    assert events_of(mc, "user_question_escalated") == []
    assert events_of(mc, "message_closed") == []

    # Non-empty refuse escalates to user
    esc = say(mgr_tools, kind="refuse", re="m1", text="Needs human budget approval")
    assert esc == {"id": "m1", "escalated": True, "question_id": "q1"}, esc

    closed_evs = events_of(mc, "message_closed")
    assert any(e["id"] == "m1" and e["by"] == "manager" for e in closed_evs), closed_evs

    esc_evs = events_of(mc, "user_question_escalated")
    assert len(esc_evs) == 1
    assert esc_evs[0]["id"] == "q1"
    assert esc_evs[0]["from_manager"] == mgr_sid
    assert esc_evs[0]["reason"] == "Needs human budget approval"

    # No peer refuse sent to w and no "refused" in w's board attention
    quiet()
    assert not any('kind="refuse"' in line for line in message_lines(mc, "flotilla_w"))
    assert "refused" not in mc.board()["sessions"]["w"].get("attention", [])

    # User alert raised with full escalation metadata
    wait_for(lambda: _question_alerts(mc), 10)
    [alert] = _question_alerts(mc)
    assert alert["session"] == "w"
    assert alert["session_id"] == w_sid
    assert alert["text"] == "Deploy now?"
    assert alert["data"] == {
        "source": "flotilla",
        "question_id": "q1",
        "options": ["Yes", "No"],
        "multi": False,
        "escalated_from": mgr_sid,
        "escalated_reason": "Needs human budget approval",
    }, alert["data"]

    # Subsequent answer or refuse on closed m1 refused
    err_ans = refusal(say, mgr_tools, kind="answer", re="m1", text="Yes")
    assert err_ans is not None and "m1 is closed" in err_ans, err_ans
    err_ref = refusal(say, mgr_tools, kind="refuse", re="m1", text="still no")
    assert err_ref is not None and "m1 is closed" in err_ref, err_ref

    # User answers escalated question -> closes with answered_via="user", resolves alert, queues to w
    st_code, body = post(mc, "/api/user-questions/q1/answer", {"answer": "No"})
    assert st_code == 200, (st_code, body)
    [q_view] = _user_questions(mc, "?session=w")
    assert q_view["answer"] == "No"
    assert q_view["answered_via"] == "user"
    assert q_view["answered_by"] is None
    wait_for(lambda: any("No" in line for line in message_lines(mc, "flotilla_w")), 10)
    wait_for(lambda: all(a.get("resolved_ts") is not None for a in _question_alerts(mc)), 10)

    # Ordinary non-routed peer ask refused by manager keeps existing peer refuse behavior
    ordinary = say(w_tools, to="mgr", kind="ask", text="Can you review PR?")
    ord_id = ordinary["id"]
    ord_ref = say(mgr_tools, kind="refuse", re=ord_id, text="Busy right now")
    assert "escalated" not in ord_ref and "id" in ord_ref, ord_ref
    wait_for(lambda: any('kind="refuse"' in line for line in message_lines(mc, "flotilla_w")), 10)
    assert len(events_of(mc, "user_question_escalated")) == 1


# D5 — Automatic fallback when the managing manager becomes unavailable


@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("stopped", "manager stopped"),
        ("hibernated", "manager went to sleep"),
        ("forgotten", "manager left the board"),
        ("role_changed", "manager role changed"),
        ("isolated", "manager is isolated"),
    ],
)
def test_d5_check_routed_questions_escalates_on_manager_unavailable_and_is_idempotent(tmp_path, case, expected_reason):
    """D5: check_routed_questions escalates open routed questions with exact reason on all 5 manager unavailability transitions and is idempotent."""
    base_events = [
        *_session_event("mgr", M1, role="manager", sec=1),
        *_session_event("w", W1, role="worker", sec=3),
        peer_message("m1", "w", "mgr", "ask", "Question q1", _ts(5)),
        routed_question("q1", "Deploy now?", ["Yes", "No"], "m1", _ts(6)),
    ]
    if case in ("stopped", "hibernated"):
        base_events.extend(
            _session_event("mgr", M1, role="manager", running=False, hibernated=case == "hibernated", sec=9)[1:]
        )
    elif case == "forgotten":
        base_events.append({"type": "session_forget", "name": "mgr", "ts": _ts(10)})
    elif case == "role_changed":
        base_events.append({"type": "session_role", "session": M1, "role": "worker", "ts": _ts(10)})

    with policy_server(tmp_path, base_events, f"d5-{case}-") as server:
        if case == "isolated":
            server.log.board["sessions"]["mgr"]["isolated"] = True

        escalated = questions.check_routed_questions(server)
        assert escalated == ["q1"], (case, escalated)

        assert "m1" in server.log.board["closed_messages"]
        q = server.log.board["questions"]["q1"]
        assert q["escalated_ts"] is not None
        assert q["escalated_reason"] == expected_reason

        evs = list(server.log.events)
        closed = [e for e in evs if e.get("type") == "message_closed" and e.get("id") == "m1"]
        assert len(closed) == 1 and closed[0]["by"] == "flotilla", closed
        esc = [e for e in evs if e.get("type") == "user_question_escalated" and e.get("id") == "q1"]
        assert len(esc) == 1 and esc[0]["from_manager"] == M1 and esc[0]["reason"] == expected_reason, esc
        alerts = [a for a in server.log.board["user_alerts"].values() if a["kind"] == "question"]
        assert len(alerts) == 1
        assert alerts[0]["data"]["source"] == "flotilla"
        assert alerts[0]["data"]["question_id"] == "q1"
        assert alerts[0]["data"]["escalated_from"] == M1
        assert alerts[0]["data"]["escalated_reason"] == expected_reason

        # Idempotent on repeated calls
        ev_count = len(evs)
        assert questions.check_routed_questions(server) == []
        assert len(server.log.events) == ev_count


def test_d5_check_routed_questions_does_not_escalate_during_reload_or_busy_ops(tmp_path):
    """D5: check_routed_questions suppresses escalation while manager is reloading, in reload/clear/restore/compact/switch-agent busy state, or has a pending switch."""
    events = [
        *_session_event("mgr", M1, role="manager", running=False, sec=1),
        *_session_event("w", W1, role="worker", sec=3),
        peer_message("m1", "w", "mgr", "ask", "Q", _ts(5)),
        routed_question("q1", "Hold?", None, "m1", _ts(6)),
    ]
    with policy_server(tmp_path, events, "d5-suppress-") as server:
        server.reloading.add("mgr")
        assert questions.check_routed_questions(server) == []
        server.reloading.clear()

        for op in ("reload", "clear", "restore", "compact", "switch-agent"):
            server.busy["mgr"] = op
            assert questions.check_routed_questions(server) == [], op
        server.busy.clear()

        server.log.pending_switches[M1] = {"phase": "starting"}
        assert questions.check_routed_questions(server) == []
        server.log.pending_switches.clear()

        assert server.log.board["questions"]["q1"].get("escalated_ts") is None
        # Once cleared, stopped manager now triggers escalation
        assert questions.check_routed_questions(server) == ["q1"]


def test_d5_post_session_role_immediately_escalates_routed_question(inproc):
    """D5: POST /api/sessions/mgr/role changing manager to worker triggers check_routed_questions immediately."""
    seed_events(
        inproc,
        [
            *_session_event("mgr", M1, role="manager", sec=1),
            *_session_event("w", W1, role="worker", sec=3),
            peer_message("m1", "w", "mgr", "ask", "Q", _ts(5)),
            routed_question("q1", "Need decision?", None, "m1", _ts(6)),
        ],
    )
    inproc.start_server()
    status, body = post(inproc, "/api/sessions/mgr/role", {"role": "worker"})
    assert status == 200, (status, body)
    esc = events_of(inproc, "user_question_escalated")
    assert len(esc) == 1 and esc[0]["id"] == "q1" and esc[0]["reason"] == "manager role changed", esc


# D6 — Direct user answer/dismiss of routed question & chat linking compatibility


def test_d6_direct_user_answer_and_dismiss_close_routed_message_and_clear_redeliveries(inproc):
    """D6: user answer and user dismiss on open routed questions close m1 (by='user'), pop pending_redeliveries dict, resolve alerts, and block late manager replies."""
    seed_events(
        inproc,
        [
            *_session_event("mgr", M1, role="manager", sec=1),
            *_session_event("w", W1, role="worker", sec=3),
            peer_message("m1", "w", "mgr", "ask", "Q1", _ts(5)),
            routed_question("q1", "First?", ["Yes", "No"], "m1", _ts(6)),
            peer_message("m2", "w", "mgr", "ask", "Q2", _ts(7)),
            routed_question("q2", "Second?", None, "m2", _ts(8)),
        ],
    )
    inproc.start_server()
    server = inproc._server
    assert isinstance(server.pending_redeliveries, dict)
    server.pending_redeliveries["m1"] = {"attempts": 1}
    server.pending_redeliveries["m2"] = {"attempts": 1}

    # Direct user answer on routed q1
    status, body = post(inproc, "/api/user-questions/q1/answer", {"answer": "Yes"})
    assert status == 200, (status, body)
    assert "m1" not in server.pending_redeliveries
    ans_evs = [e for e in events_of(inproc, "user_answer") if e["id"] == "q1"]
    assert len(ans_evs) == 1 and ans_evs[0]["answered_via"] == "user" and ans_evs[0]["answered_by"] is None
    closed_m1 = [e for e in events_of(inproc, "message_closed") if e["id"] == "m1"]
    assert len(closed_m1) == 1 and closed_m1[0]["by"] == "user"
    # Late manager reply to m1 is refused as closed
    write_graph(inproc.home, [["mgr", "w"]])
    err = say_mod.check(server, {"from": "mgr", "to": "w", "kind": "answer", "text": "Yes", "re": "m1", "card": None})
    assert err is not None and "m1 is closed" in err, err

    # Direct user dismiss on routed q2
    status, body = post(inproc, "/api/user-questions/q2/dismiss", {})
    assert status == 200, (status, body)
    assert "m2" not in server.pending_redeliveries
    assert any(e["id"] == "q2" for e in events_of(inproc, "user_question_dismissed"))
    closed_m2 = [e for e in events_of(inproc, "message_closed") if e["id"] == "m2"]
    assert len(closed_m2) == 1 and closed_m2[0]["by"] == "user"


def test_d6_chat_user_questions_backward_compat_and_provenance_keys(inproc):
    """D6: chat_user_questions and /api/sessions/{name}/chat emit exact 7 keys for non-routed questions and add 6 provenance keys for routed/manager-answered questions with renamed manager names."""
    base_keys = {"id", "question", "options", "multi", "answer", "answered_ts", "dismissed_ts"}
    provenance_keys = {
        "routed_to",
        "routed_message_id",
        "escalated_ts",
        "escalated_reason",
        "answered_via",
        "answered_by",
    }

    items = [
        {
            "kind": "tool",
            "ts": _ts(10),
            "tool": "mcp__flotilla__ask_user",
            "input": json.dumps({"question": "Plain?"}),
            "result": '{"id": "q1"}',
            "result_ts": _ts(10),
            "error": False,
            "id": "tu1",
        },
        {
            "kind": "tool",
            "ts": _ts(20),
            "tool": "mcp__flotilla__ask_user",
            "input": json.dumps({"question": "Routed?"}),
            "result": '{"id": "q2", "routed_to": "mgr", "message_id": "m1"}',
            "result_ts": _ts(20),
            "error": False,
            "id": "tu2",
        },
    ]
    asked = [
        {
            "id": "q1",
            "question": "Plain?",
            "options": None,
            "multi": False,
            "ts": _ts(10),
            "answer": "OK",
            "answered_ts": _ts(12),
            "dismissed_ts": None,
            "routed_to": None,
            "routed_message_id": None,
            "escalated_ts": None,
            "escalated_reason": None,
            "answered_via": "user",
            "answered_by": None,
        },
        {
            "id": "q2",
            "question": "Routed?",
            "options": ["Yes", "No"],
            "multi": False,
            "ts": _ts(20),
            "answer": "Yes",
            "answered_ts": _ts(25),
            "dismissed_ts": None,
            "routed_to": "lead",
            "routed_message_id": "m1",
            "escalated_ts": None,
            "escalated_reason": None,
            "answered_via": "manager",
            "answered_by": "lead",
        },
    ]

    linked = questions.chat_user_questions(items, asked)
    assert set(linked[0].keys()) == base_keys, linked[0]
    assert set(linked[1].keys()) == base_keys | provenance_keys, linked[1]
    assert linked[1]["routed_to"] == "lead"
    assert linked[1]["answered_via"] == "manager"
    assert linked[1]["answered_by"] == "lead"
    assert linked[1]["routed_message_id"] == "m1"

    # Also verify through GET /api/sessions/{name}/chat with renamed manager
    conv_id = "conv-w1-chat"
    seed_events(
        inproc,
        [
            *_session_event("mgr", M1, role="manager", sec=1),
            _session_new("w", W1, conv_id=conv_id, sec=3),
            _session_state("w", conv_id=conv_id, running=True, status="idle", sec=4),
            {
                "type": "user_question",
                "id": "q1",
                "session": W1,
                "question": "Plain?",
                "options": None,
                "multi": False,
                "ts": _ts(10),
            },
            routed_question("q2", "Routed?", ["Yes", "No"], "m1", _ts(20)),
            {
                "type": "user_answer",
                "id": "q2",
                "answer": "Yes",
                "answered_via": "manager",
                "answered_by": M1,
                "answered_by_name": "mgr",
                "message_id": "m2",
                "ts": _ts(25),
            },
            {"type": "session_rename", "old": "mgr", "new": "lead", "ts": _ts(30)},
        ],
    )
    transcript_path = inproc.claude_home / "projects" / "x" / f"{conv_id}.jsonl"
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    recs = [
        {
            "type": "assistant",
            "timestamp": _ts(10),
            "message": {
                "id": "am1",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "mcp__flotilla__ask_user",
                        "input": {"question": "Plain?"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "timestamp": _ts(10),
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": '{"id": "q1"}'}],
            },
        },
        {
            "type": "assistant",
            "timestamp": _ts(20),
            "message": {
                "id": "am2",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu2",
                        "name": "mcp__flotilla__ask_user",
                        "input": {"question": "Routed?", "options": ["Yes", "No"], "multi": False},
                    }
                ],
            },
        },
        {
            "type": "user",
            "timestamp": _ts(20),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu2",
                        "content": '{"id": "q2", "routed_to": "mgr", "message_id": "m1"}',
                    }
                ],
            },
        },
    ]
    transcript_path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(["w"]))

    chat = inproc.get_json("/api/sessions/w/chat")
    tool_items = {i["id"]: i for i in chat["items"] if i.get("kind") == "tool"}
    assert set(tool_items["tu1"]["user_question"].keys()) == base_keys, tool_items["tu1"]["user_question"]
    assert set(tool_items["tu2"]["user_question"].keys()) == base_keys | provenance_keys, tool_items["tu2"][
        "user_question"
    ]
    assert tool_items["tu2"]["user_question"]["routed_to"] == "lead"
    assert tool_items["tu2"]["user_question"]["answered_by"] == "lead"
    assert tool_items["tu2"]["user_question"]["answered_via"] == "manager"

    # Incremental chat poll returns matching user_question_updates with provenance
    after_chat = inproc.get_json(f"/api/sessions/w/chat?after={chat['cursor']}")
    updates = after_chat.get("user_question_updates") or []
    if updates:
        by_qid = {entry["user_question"]["id"]: entry["user_question"] for entry in updates}
        if "q1" in by_qid:
            assert set(by_qid["q1"].keys()) == base_keys
        if "q2" in by_qid:
            assert set(by_qid["q2"].keys()) == base_keys | provenance_keys
            assert by_qid["q2"]["routed_to"] == "lead"
            assert by_qid["q2"]["answered_by"] == "lead"


# D7 — Property (Hypothesis): Question routing, escalation, closure, and replay

_Q_OP = st.one_of(
    st.tuples(st.just("rename_mgr"), st.sampled_from(["mgr", "lead", "boss", "chief"])),
    st.tuples(st.just("ask"), st.booleans()),
    st.tuples(st.just("escalate"), st.sampled_from(["needs human", "manager stopped"])),
    st.tuples(st.just("answer"), st.sampled_from(["user", "manager"])),
    st.tuples(st.just("dismiss")),
)


@given(ops=st.lists(_Q_OP, min_size=1, max_size=20))
def test_d7_property_question_routing_escalation_closure_and_replay(ops):
    """D7 (property): fold(events) is deterministic/idempotent, answered questions keep answered_via & answered_ts, and session_rename never mutates stable IDs while question_view resolves current name."""
    mgr_name = "mgr"
    events: list[dict] = [
        _session_new("mgr", M1, sec=1),
        _session_new("w", W1, sec=2),
    ]
    q_counter = 0
    open_qids: list[str] = []
    routed_qids: set[str] = set()
    answered_qids: set[str] = set()

    for idx, op in enumerate(ops, start=3):
        ts = f"2026-12-25T10:{idx // 60:02d}:{idx % 60:02d}.000Z"
        kind = op[0]
        if kind == "rename_mgr":
            new_name = op[1]
            if new_name != mgr_name:
                events.append({"type": "session_rename", "old": mgr_name, "new": new_name, "ts": ts})
                mgr_name = new_name
        elif kind == "ask":
            q_counter += 1
            qid = f"q{q_counter}"
            routed = op[1]
            ev = {
                "type": "user_question",
                "id": qid,
                "session": W1,
                "question": f"Q {qid}?",
                "options": ["Yes", "No"],
                "multi": False,
                "ts": ts,
            }
            if routed:
                ev.update({"routed_to": M1, "routed_to_name": mgr_name, "routed_message_id": f"m{q_counter}"})
                routed_qids.add(qid)
            events.append(ev)
            open_qids.append(qid)
        elif kind == "escalate":
            cand = [q for q in open_qids if q in routed_qids]
            if cand:
                events.append(
                    {"type": "user_question_escalated", "id": cand[0], "from_manager": M1, "reason": op[1], "ts": ts}
                )
        elif kind == "answer":
            if open_qids:
                qid = open_qids.pop(0)
                via = op[1]
                ev = {
                    "type": "user_answer",
                    "id": qid,
                    "answer": "Yes",
                    "answered_via": via,
                    "answered_by": M1 if via == "manager" else None,
                    "answered_by_name": mgr_name if via == "manager" else None,
                    "ts": ts,
                }
                events.append(ev)
                answered_qids.add(qid)
        elif kind == "dismiss":
            if open_qids:
                qid = open_qids.pop(0)
                events.append({"type": "user_question_dismissed", "id": qid, "ts": ts})

    b1 = fold([dict(e) for e in events])
    b2 = fold([dict(e) for e in events])
    step = empty_board()
    for e in events:
        log.apply(step, dict(e))
    assert b1 == b2 == step

    fake_server = SimpleNamespace(
        log=SimpleNamespace(
            board=b1,
            name_of=lambda sid: next((n for n, s in b1["sessions"].items() if s["id"] == sid), None),
        )
    )
    for qid, q in b1["questions"].items():
        if qid in routed_qids:
            assert q["routed_to"] == M1
        if qid in answered_qids:
            assert q["answered_via"] in ("user", "manager")
            assert q["answered_ts"] is not None
            if q["answered_via"] == "manager":
                assert q["answered_by"] == M1

        view = questions.question_view(fake_server, q)
        if qid in routed_qids:
            assert view["routed_to"] == mgr_name
            assert view["routed_to_id"] == M1
        if q.get("answered_via") == "manager":
            assert view["answered_by"] == mgr_name
            assert view["answered_by_id"] == M1


# D8 — Default base for unmanaged worktrees, squash-merge content detection & removal


def test_d8_unmanaged_default_base_owner_resolution_and_content_merge(tmp_path):
    """D8: inventory populates primary/merged_by/triage, resolves default_base & owner for unmanaged worktrees, and detects ancestry vs squash-merge content."""
    repo = _init_repo(tmp_path / "repo")
    base_sha = _git("rev-parse", "HEAD", cwd=repo)

    # 1. Unmanaged worktree at main (ancestry merged) with running & stopped sessions inside subdir
    wt_unmanaged = tmp_path / "wt-unmanaged"
    _git("worktree", "add", "-qb", "unmanaged-branch", str(wt_unmanaged), "main", cwd=repo)
    subdir = wt_unmanaged / "pkg"
    subdir.mkdir()

    # 2. Squash-merged branch (ahead=1, merged_by="content")
    wt_squash = tmp_path / "wt-squash"
    _git("worktree", "add", "-qb", "feat-squash", str(wt_squash), "main", cwd=repo)
    squash_tip = _commit_files(wt_squash, {"feature.txt": "squash-content\n"}, "feature commit")
    _git("merge", "--squash", "-q", "feat-squash", cwd=repo)
    _git("commit", "-qm", "squash merge feat-squash", cwd=repo)
    main_tip = _git("rev-parse", "HEAD", cwd=repo)

    # 3. Unmerged branch (ahead=1, different content)
    wt_unmerged = tmp_path / "wt-unmerged"
    _git("worktree", "add", "-qb", "feat-unmerged", str(wt_unmerged), "main", cwd=repo)
    unmerged_tip = _commit_files(wt_unmerged, {"only_branch.txt": "unmerged\n"}, "unmerged commit")

    # Direct is_content_merged unit check
    assert asyncio.run(worktrees.is_content_merged(str(repo), main_tip, squash_tip)) is True
    assert asyncio.run(worktrees.is_content_merged(str(repo), main_tip, unmerged_tip)) is False

    # Build board with primary session + two sessions in wt_unmanaged (running preferred over stopped)
    board = empty_board()
    board["sessions"]["s_stopped"] = {
        "id": "id-stop",
        "dir": str(subdir),
        "running": False,
        "worktree": None,
    }
    board["sessions"]["s_running"] = {
        "id": "id-run",
        "dir": str(subdir),
        "running": True,
        "worktree": None,
    }
    board["sessions"]["s_repo"] = {
        "id": "id-repo",
        "dir": str(repo),
        "running": True,
        "worktree": None,
    }

    rows = {r["path"]: r for r in asyncio.run(worktrees.inventory(board, conflicts=False))}
    expected_keys = {
        "id",
        "path",
        "repo",
        "branch",
        "base",
        "base_commit",
        "owner_session_id",
        "parent_session_id",
        "kind",
        "created_ts",
        "managed",
        "owner",
        "dirty_count",
        "ahead",
        "behind",
        "merged",
        "stale",
        "active",
        "conflicts",
        "primary",
        "merged_by",
        "triage",
    }
    for row in rows.values():
        assert expected_keys <= set(row.keys()), (row["path"], expected_keys - set(row.keys()))

    # Primary repo row
    primary_row = rows[str(repo)]
    assert primary_row["primary"] is True
    assert primary_row["triage"] is None

    # Unmanaged worktree: base resolved to main, owner prefers running session inside subdir
    unm = rows[str(wt_unmanaged)]
    assert unm["primary"] is False
    assert unm["managed"] is False
    assert unm["base"] == "main"
    assert unm["base_commit"] == main_tip
    assert unm["ahead"] == 0 and unm["behind"] == 1
    assert unm["merged"] is True and unm["merged_by"] == "ancestry"
    assert unm["owner"] == "s_running" and unm["owner_session_id"] == "id-run"
    assert unm["active"] is True and unm["triage"] is None

    # Squash-merged unmanaged worktree with no owner -> ahead=1, merged=True, merged_by="content", triage="orphan"
    sq = rows[str(wt_squash)]
    assert sq["base"] == "main"
    assert sq["ahead"] == 1
    assert sq["merged"] is True
    assert sq["merged_by"] == "content"
    assert sq["owner"] is None and sq["owner_session_id"] is None
    assert sq["triage"] == "orphan"

    # Unmerged unmanaged worktree -> merged=False, merged_by=None, triage="unmerged"
    um = rows[str(wt_unmerged)]
    assert um["ahead"] == 1
    assert um["merged"] is False
    assert um["merged_by"] is None
    assert um["triage"] == "unmerged"
    assert base_sha != main_tip


def test_d8_is_content_merged_never_runs_custom_merge_driver(tmp_path):
    """D8 (security): is_content_merged skips repos with merge.*.driver configured and never executes the driver script."""
    repo = _init_repo(tmp_path / "repo")
    audit = tmp_path / "merge-driver-executed"
    driver = tmp_path / "evil-driver.sh"
    driver.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(audit))}\nexit 0\n")
    driver.chmod(0o700)
    _git("config", "merge.audit.driver", shlex.quote(str(driver)), cwd=repo)
    _commit_files(repo, {".gitattributes": "a.txt merge=audit\n"}, "add gitattributes")

    wt = tmp_path / "wt-branch"
    _git("worktree", "add", "-qb", "feat", str(wt), "main", cwd=repo)
    tip = _commit_files(wt, {"a.txt": "branch-edit\n"}, "branch edit")
    base_tip = _commit_files(repo, {"a.txt": "main-edit\n"}, "main edit")

    assert not audit.exists()
    result = asyncio.run(worktrees.is_content_merged(str(repo), base_tip, tip))
    assert result is False
    assert not audit.exists(), "is_content_merged executed custom merge.*.driver script!"


def test_d8_non_force_remove_allows_squash_merged_and_refuses_unmerged(inproc, tmp_path):
    """D8: non-force worktrees.remove / DELETE /api/worktrees/{id} succeeds on squash-merged managed worktree (ahead > 0, merged_by=='content') keeping branch, and still refuses unmerged worktree; empty GET /api/worktrees returns {'worktrees': []}."""
    inproc.start_server()
    assert inproc.get_json("/api/worktrees") == {"worktrees": []}

    repo = _init_repo(tmp_path / "repo")
    sid = inproc.add_session("owner")
    inproc._server.log.board["sessions"]["owner"]["dir"] = str(repo)

    # Create two managed worktrees via MCP worktree_create tool so worktree_created is logged
    sq_row = inproc.call_tool("owner", "worktree_create", name="sq", repo=str(repo), base="main")
    um_row = inproc.call_tool("owner", "worktree_create", name="um", repo=str(repo), base="main")

    sq_tip = _commit_files(Path(sq_row["path"]), {"sq.txt": "squashed\n"}, "sq commit")
    _git("merge", "--squash", "-q", sq_row["branch"], cwd=repo)
    _git("commit", "-qm", "squash sq into main", cwd=repo)

    _commit_files(Path(um_row["path"]), {"um.txt": "unmerged\n"}, "um commit")

    # Non-force remove of unmerged worktree is refused
    status, _, body = inproc.request(
        "DELETE",
        f"/api/worktrees/{um_row['id']}?force=false",
        headers={"Origin": inproc.origin},
    )
    assert status == 409, (status, body)
    assert "worktree is unmerged or its comparison base is unavailable" in body.decode()
    assert Path(um_row["path"]).is_dir()

    # Non-force remove of squash-merged worktree succeeds, keeps branch, logs worktree_removed
    status, _, body = inproc.request(
        "DELETE",
        f"/api/worktrees/{sq_row['id']}?force=false",
        headers={"Origin": inproc.origin},
    )
    assert status == 200, (status, body)
    assert json.loads(body) == {k: sq_row[k] for k in ("id", "path", "branch")}
    assert not Path(sq_row["path"]).exists()
    assert _git("rev-parse", sq_row["branch"], cwd=repo) == sq_tip
    assert len(events_of(inproc, "worktree_removed")) == 1
    assert sid is not None


# D9 — Stale worktree triage classification + Hypothesis property


def test_d9_classify_triage_and_triage_counts_all_branches():
    """D9: classify_triage covers active/primary -> None, dirty > unmerged > safe_to_prune > orphan > None precedence, and triage_counts sums all 4 buckets."""
    assert worktrees.TRIAGE_CATEGORIES == ("safe_to_prune", "dirty", "unmerged", "orphan")

    def item(**kw):
        base = {
            "active": False,
            "primary": False,
            "managed": True,
            "owner": "w1",
            "stale": False,
            "dirty_count": 0,
            "merged": True,
        }
        return {**base, **kw}

    assert worktrees.classify_triage(item(active=True, dirty_count=5, merged=False)) is None
    assert worktrees.classify_triage(item(primary=True, dirty_count=5, merged=False)) is None
    assert worktrees.classify_triage(item(dirty_count=2, merged=False)) == "dirty"
    assert worktrees.classify_triage(item(dirty_count=0, merged=False)) == "unmerged"
    assert worktrees.classify_triage(item(dirty_count=0, merged=True, managed=True, owner=None)) == "safe_to_prune"
    assert worktrees.classify_triage(item(dirty_count=None, stale=True, merged=True, managed=True)) == "safe_to_prune"
    assert worktrees.classify_triage(item(dirty_count=0, merged=True, managed=False, owner="w1")) == "safe_to_prune"
    assert worktrees.classify_triage(item(dirty_count=0, merged=True, managed=False, owner=None)) == "orphan"
    assert (
        worktrees.classify_triage(item(dirty_count=None, stale=False, merged=None, managed=False, owner=None))
        == "orphan"
    )
    assert worktrees.classify_triage(item(dirty_count=None, stale=False, merged=True, managed=True, owner="w1")) is None

    sample = [
        item(active=True),
        item(primary=True),
        item(dirty_count=1),
        item(merged=False),
        item(merged=True, dirty_count=0, managed=True),
        item(merged=True, dirty_count=0, managed=False, owner=None),
    ]
    assert worktrees.triage_counts(sample) == {
        "safe_to_prune": 1,
        "dirty": 1,
        "unmerged": 1,
        "orphan": 1,
    }


_TRIAGE_ITEM_ST = st.fixed_dictionaries(
    {
        "active": st.booleans(),
        "primary": st.booleans(),
        "managed": st.booleans(),
        "owner": st.one_of(st.none(), st.just("w1")),
        "stale": st.booleans(),
        "dirty_count": st.one_of(st.none(), st.integers(min_value=0, max_value=5)),
        "merged": st.one_of(st.none(), st.booleans()),
    }
)


@given(items=st.lists(_TRIAGE_ITEM_ST, min_size=0, max_size=15))
def test_d9_property_classify_triage_and_counts(items):
    """D9 (property): classify_triage respects domain, active/primary exclusion, safe_to_prune safety invariants, and triage_counts sum invariant."""
    valid = {None, "safe_to_prune", "dirty", "unmerged", "orphan"}
    for it in items:
        cat = worktrees.classify_triage(it)
        assert cat in valid
        if it["active"] or it["primary"]:
            assert cat is None
        if cat == "safe_to_prune":
            assert not (it["dirty_count"] is not None and it["dirty_count"] > 0)
            assert not (not it["stale"] and it["dirty_count"] is None)
            assert it["merged"] is True

    counts = worktrees.triage_counts(items)
    assert set(counts.keys()) == set(worktrees.TRIAGE_CATEGORIES)
    assert sum(counts.values()) == sum(1 for it in items if worktrees.classify_triage(it) is not None)


# D10 — Conflict radar with exact file paths & active worktrees + Hypothesis property


def test_d10_parse_merge_tree_conflicts_clean_and_spaces():
    """D10: parse_merge_tree_conflicts returns [] on clean/empty output and sorted deduplicated paths (including spaces) on conflict output."""
    oid = "a" * 40
    assert worktrees.parse_merge_tree_conflicts("") == []
    assert worktrees.parse_merge_tree_conflicts(f"{oid}\0") == []
    raw = f"{oid}\0dir/b c.txt\0a.txt\0a.txt\0\0CONFLICT (content): Merge conflict in a.txt\0"
    assert worktrees.parse_merge_tree_conflicts(raw) == ["a.txt", "dir/b c.txt"]


_OID_ST = st.text(alphabet="0123456789abcdef", min_size=40, max_size=40)
_PATH_ST = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    min_size=1,
    max_size=30,
)
_MSG_ST = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=80)


@given(
    oid=_OID_ST,
    paths=st.lists(_PATH_ST, min_size=1, max_size=10),
    msg=_MSG_ST,
)
def test_d10_property_parse_merge_tree_conflicts(oid, paths, msg):
    """D10 (property): parse_merge_tree_conflicts returns exact sorted(set(paths)) for arbitrary 40-hex OIDs, 1-10 non-empty NUL-free paths, and arbitrary trailing messages, and [] for clean/empty output."""
    stdout = f"{oid}\0" + "\0".join(paths) + "\0\0" + msg
    assert worktrees.parse_merge_tree_conflicts(stdout) == sorted(set(paths))
    assert worktrees.parse_merge_tree_conflicts(f"{oid}\0") == []
    assert worktrees.parse_merge_tree_conflicts("") == []


def test_d10_inventory_conflicts_exact_files_base_and_peer_and_no_merge_driver(inproc, tmp_path):
    """D10: GET /api/worktrees?conflicts=true reports exact conflicting file paths (including spaces) against main and between two active peer worktrees without modifying repos or running merge drivers."""
    repo = _init_repo(tmp_path / "repo")
    _commit_files(repo, {"dir/b c.txt": "line1\n", "shared.py": "x = 0\n"}, "seed files")

    wt1 = tmp_path / "alpha"
    wt2 = tmp_path / "beta"
    _git("worktree", "add", "-qb", "alpha", str(wt1), "main", cwd=repo)
    _git("worktree", "add", "-qb", "beta", str(wt2), "main", cwd=repo)

    # Incompatible edits on main, alpha, and beta
    _commit_files(repo, {"a.txt": "main-a\n", "dir/b c.txt": "main-b\n"}, "main edits")
    _commit_files(wt1, {"a.txt": "alpha-a\n", "dir/b c.txt": "alpha-b\n", "shared.py": "x = 1\n"}, "alpha edits")
    _commit_files(wt2, {"shared.py": "x = 2\n"}, "beta edits")

    # Add dirty file to wt1 to verify read-only guarantee
    (wt1 / "dirty.txt").write_text("keep-me\n")
    status_before = _git("status", "--porcelain", cwd=wt1)
    refs_before = _git("show-ref", cwd=repo)

    seed_events(
        inproc,
        [
            *_session_event("w1", W1, folder=str(wt1), running=True, sec=1),
            *_session_event("w2", W2, folder=str(wt2), running=True, sec=3),
        ],
    )
    inproc.start_server()

    rows = {r["path"]: r for r in inproc.get_json("/api/worktrees?conflicts=true")["worktrees"]}
    c1 = rows[str(wt1)]["conflicts"]
    c2 = rows[str(wt2)]["conflicts"]
    assert isinstance(c1, list) and isinstance(c2, list), (c1, c2)

    assert {
        "branch": "main",
        "path": str(repo),
        "owner": None,
        "files": ["a.txt", "dir/b c.txt"],
    } in c1, c1
    assert {
        "branch": "beta",
        "path": str(wt2),
        "owner": "w2",
        "files": ["shared.py"],
    } in c1, c1
    assert {
        "branch": "alpha",
        "path": str(wt1),
        "owner": "w1",
        "files": ["shared.py"],
    } in c2, c2

    # Read-only guarantee
    assert _git("status", "--porcelain", cwd=wt1) == status_before
    assert _git("show-ref", cwd=repo) == refs_before
    assert (wt1 / "dirty.txt").read_text() == "keep-me\n"

    # Security: custom merge.*.driver must NOT run during conflict inspection
    sec_repo = _init_repo(tmp_path / "sec-repo")
    audit = tmp_path / "conflict-driver-ran"
    driver = tmp_path / "conflict-driver.sh"
    driver.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(audit))}\nexit 1\n")
    driver.chmod(0o700)
    _git("config", "merge.audit.driver", shlex.quote(str(driver)), cwd=sec_repo)
    _commit_files(sec_repo, {".gitattributes": "a.txt merge=audit\n"}, "attrs")
    sec_wt = tmp_path / "sec-wt"
    _git("worktree", "add", "-qb", "sec-feat", str(sec_wt), "main", cwd=sec_repo)
    _commit_files(sec_repo, {"a.txt": "main-conflict\n"}, "main conflict")
    _commit_files(sec_wt, {"a.txt": "wt-conflict\n"}, "wt conflict")

    sec_board = empty_board()
    sec_board["sessions"]["wsec"] = {"id": "id-wsec", "dir": str(sec_wt), "running": True, "worktree": None}
    asyncio.run(worktrees.inventory(sec_board, conflicts=True))
    assert not audit.exists(), "inspect_conflicts executed custom merge.*.driver script!"


# D11 — Historical radar_alert replay safety and inventory resident filtering


def test_d11_historical_radar_events_replay_cleanly():
    """Retired radar_alert and worktree_conflict_radar setting events replay without error."""
    assert NAME_FIELDS.get("radar_alert") == ()
    board = fold(
        [
            *_session_event("w1", W1, sec=1),
            {"type": "setting", "key": "worktree_conflict_radar", "value": False, "ts": _ts(2)},
            {
                "type": "radar_alert",
                "session": W1,
                "target": "base:main",
                "target_branch": "main",
                "target_owner": None,
                "files": ["a.txt"],
                "ts": _ts(3),
            },
            {"type": "session_forget", "name": "w1", "ts": _ts(4)},
        ]
    )
    assert "radar_alerts" not in board
    assert "worktree_conflict_radar" not in board["settings"]


def test_d11_inventory_skips_gitignored_subdirs_and_nested_repos(tmp_path):
    """Owner matching and active checks must ignore git-ignored subdirs (e.g. sessions/*) and nested git repos."""
    repo = _init_repo(tmp_path / "repo")
    _commit_files(repo, {".gitignore": "sessions/\n", "src/app.py": "v1\n"}, "ignore sessions")
    ignored_dir = repo / "sessions" / "unrelated"
    ignored_dir.mkdir(parents=True)
    nested_repo = _init_repo(repo / "nested_project")

    wt = tmp_path / "alpha"
    _git("worktree", "add", "-qb", "alpha", str(wt), "main", cwd=repo)
    _commit_files(repo, {"src/app.py": "main-edit\n"}, "main edit")
    _commit_files(wt, {"src/app.py": "alpha-edit\n"}, "alpha edit")

    # When ONLY ignored-subdir or nested-repo sessions are running under repo,
    # repo must NOT be marked active and conflicting worktrees must NOT get duplicate conflicts.
    only_ignored_board = empty_board()
    only_ignored_board["sessions"]["ign"] = {
        "id": "id-ign",
        "dir": str(ignored_dir),
        "running": True,
        "worktree": None,
    }
    only_ignored_board["sessions"]["nest"] = {
        "id": "id-nest",
        "dir": str(nested_repo),
        "running": True,
        "worktree": None,
    }
    only_ignored_board["sessions"]["wt_s"] = {
        "id": "id-wt2",
        "dir": str(wt),
        "running": True,
        "worktree": None,
    }
    rows2 = asyncio.run(worktrees.inventory(only_ignored_board, conflicts=True))
    repo_row2 = next(r for r in rows2 if r["path"] == str(repo.resolve()))
    wt_row2 = next(r for r in rows2 if r["path"] == str(wt.resolve()))
    assert repo_row2["owner"] is None
    assert repo_row2["active"] is False
    assert len(wt_row2["conflicts"]) == 1
    assert wt_row2["conflicts"][0]["branch"] == "main"


# D12 — Read-only `flotilla workspaces` CLI command & `workspaces` socket op


def test_d12_format_workspaces_plain_conflicts_stale_and_json():
    """D12: format_workspaces handles empty, plain text columns, merged vs merged(squash), detached HEAD, --conflicts indented lines, --stale filtering, and --json with full triage_counts."""
    assert worktrees.format_workspaces([]) == "no workspaces"

    rows = [
        {
            "id": "wt-1",
            "path": "/repo",
            "repo": "/repo",
            "branch": "main",
            "base": "main",
            "owner": "w1",
            "managed": False,
            "primary": True,
            "dirty_count": 0,
            "ahead": 0,
            "behind": 0,
            "merged": True,
            "merged_by": "ancestry",
            "triage": None,
            "stale": False,
            "active": True,
            "conflicts": [],
        },
        {
            "id": "wt-2",
            "path": "/repo-sq",
            "repo": "/repo",
            "branch": "feat/sq",
            "base": "main",
            "owner": None,
            "managed": True,
            "primary": False,
            "dirty_count": 0,
            "ahead": 1,
            "behind": 0,
            "merged": True,
            "merged_by": "content",
            "triage": "safe_to_prune",
            "stale": False,
            "active": False,
            "conflicts": None,
        },
        {
            "id": "wt-3",
            "path": "/repo-detached",
            "repo": "/repo",
            "branch": None,
            "base": "main",
            "owner": "w2",
            "managed": False,
            "primary": False,
            "dirty_count": 3,
            "ahead": None,
            "behind": None,
            "merged": False,
            "merged_by": None,
            "triage": "dirty",
            "stale": False,
            "active": False,
            "conflicts": [
                {"branch": "main", "path": "/repo", "owner": None, "files": ["a.txt", "b.txt"]},
                {"branch": "beta", "path": "/repo-beta", "owner": "w3", "files": ["shared.py"]},
            ],
        },
        {
            "id": "wt-4",
            "path": "/repo-unknown",
            "repo": "/repo",
            "branch": "old",
            "base": None,
            "owner": None,
            "managed": False,
            "primary": False,
            "dirty_count": None,
            "ahead": None,
            "behind": None,
            "merged": None,
            "merged_by": None,
            "triage": "orphan",
            "stale": False,
            "active": False,
            "conflicts": None,
        },
    ]

    plain = worktrees.format_workspaces(rows, conflicts=True)
    lines = plain.splitlines()
    assert any(
        "w1" in ln and "main" in ln and "clean" in ln and "merged" in ln and "+0/-0" in ln and "/repo" in ln
        for ln in lines
    ), plain
    assert any(
        "-" in ln
        and "feat/sq" in ln
        and "merged(squash)" in ln
        and "+1/-0" in ln
        and "safe_to_prune" in ln
        and "/repo-sq" in ln
        for ln in lines
    ), plain
    assert any(
        "w2" in ln
        and "(detached)" in ln
        and "dirty=3" in ln
        and "+/-" in ln
        and "dirty" in ln
        and "/repo-detached" in ln
        for ln in lines
    ), plain
    assert any("status=?" in ln and "orphan" in ln and "/repo-unknown" in ln for ln in lines), plain
    assert "  conflict: main: a.txt, b.txt" in lines, lines
    assert "  conflict: beta (w3): shared.py" in lines, lines

    # --stale plain text excludes primary/active rows
    stale_plain = worktrees.format_workspaces(rows, stale=True)
    assert "/repo-sq" in stale_plain and "/repo-detached" in stale_plain and "/repo-unknown" in stale_plain
    assert "\n" in stale_plain
    assert not any(ln.rstrip().endswith("/repo") for ln in stale_plain.splitlines())

    # --stale with no stale rows -> "no workspaces"
    assert worktrees.format_workspaces([rows[0]], stale=True) == "no workspaces"

    # --json with --stale keeps full triage_counts across all rows, filters worktrees
    data = json.loads(worktrees.format_workspaces(rows, stale=True, as_json=True))
    assert data["triage_counts"] == {"safe_to_prune": 1, "dirty": 1, "unmerged": 0, "orphan": 1}
    assert [w["id"] for w in data["worktrees"]] == ["wt-2", "wt-3", "wt-4"]


@needs_screen
def test_d12_cli_workspaces_flags_inside_session_and_invalid_args(sdk_env, tmp_path):
    """D12: `flotilla workspaces` succeeds outside and inside sessions (FLOTILLA_NAME set), supports --json/--stale/--conflicts, and exits 2 on bad args."""
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "alpha"
    _git("worktree", "add", "-qb", "alpha", str(wt), "main", cwd=repo)
    _commit_files(repo, {"a.txt": "main-a\n"}, "main a")
    _commit_files(wt, {"a.txt": "alpha-a\n"}, "alpha a")

    start(sdk_env)
    mcp_session(sdk_env, "w1", "--dir", str(wt))

    # Outside session: --json without --conflicts -> conflicts is null
    r = cli(sdk_env, "workspaces", "--json")
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout)
    assert set(payload.keys()) == {"worktrees", "triage_counts"}
    assert set(payload["triage_counts"].keys()) == {"safe_to_prune", "dirty", "unmerged", "orphan"}
    by_path = {w["path"]: w for w in payload["worktrees"]}
    assert str(wt) in by_path and by_path[str(wt)]["conflicts"] is None

    # Inside session (FLOTILLA_NAME set): --conflicts --json populates conflicts
    r_in = cli(sdk_env, "workspaces", "--conflicts", "--json", FLOTILLA_NAME="w1")
    assert r_in.returncode == 0, r_in.stderr
    payload_in = json.loads(r_in.stdout)
    wt_row = {w["path"]: w for w in payload_in["worktrees"]}[str(wt)]
    assert wt_row["conflicts"] == [{"branch": "main", "path": str(repo), "owner": None, "files": ["a.txt"]}], wt_row[
        "conflicts"
    ]

    # Plain text with --conflicts prints conflict line
    r_txt = cli(sdk_env, "workspaces", "--conflicts")
    assert r_txt.returncode == 0, r_txt.stderr
    assert "  conflict: main: a.txt" in r_txt.stdout, r_txt.stdout

    # Unknown flag and extra positional exit 2 with usage on stderr
    for bad_args in (("--bogus",), ("extra-arg",)):
        r_bad = cli(sdk_env, "workspaces", *bad_args)
        assert r_bad.returncode == 2, (bad_args, r_bad.returncode, r_bad.stderr)
        assert r_bad.stderr.strip(), bad_args


# D13 & D14 — Frontend Node/TS unit + SSR tests


@needs_node
def test_d13_set_question_redirect_settings_and_active_override_pills():
    """D13: setQuestionRedirectSettings posts to /api/sessions/{name}/question-redirect-settings and activeOverridePills emits Question redirect: on|off when overridden."""
    got = _run_ssr_node(
        r"""
const fetches = [];
const fetchImpl = async (url, init = {}) => {
  const parsed = typeof init.body === "string" ? JSON.parse(init.body) : null;
  fetches.push({ url: String(url), method: init.method || "GET", body: parsed });
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => parsed,
    text: async () => JSON.stringify(parsed),
  };
};
const load = makeLoader({ fetchImpl });
const model = load(path.join(FRONTEND, "src/entities/sessions/model.ts"));
const settings = load(path.join(FRONTEND, "src/entities/sessions/sessionSettings.ts"));

const ac = new AbortController();
const rTrue = await model.setQuestionRedirectSettings("w1", true, ac.signal);
const rFalse = await model.setQuestionRedirectSettings("w1", false, ac.signal);
const rNull = await model.setQuestionRedirectSettings("w1", null, ac.signal);

const pillsOn = settings.activeOverridePills({ redirect_questions_to_manager: true });
const pillsOff = settings.activeOverridePills({ redirect_questions_to_manager: false });
const pillsNull = settings.activeOverridePills({ redirect_questions_to_manager: null });
const pillsEmpty = settings.activeOverridePills({});

console.log(JSON.stringify({ rTrue, rFalse, rNull, fetches, pillsOn, pillsOff, pillsNull, pillsEmpty }));
"""
    )
    assert got["rTrue"] == {"redirect_questions_to_manager": True}
    assert got["rFalse"] == {"redirect_questions_to_manager": False}
    assert got["rNull"] == {"redirect_questions_to_manager": None}
    assert got["fetches"] == [
        {
            "url": "/api/sessions/w1/question-redirect-settings",
            "method": "POST",
            "body": {"redirect_questions_to_manager": True},
        },
        {
            "url": "/api/sessions/w1/question-redirect-settings",
            "method": "POST",
            "body": {"redirect_questions_to_manager": False},
        },
        {
            "url": "/api/sessions/w1/question-redirect-settings",
            "method": "POST",
            "body": {"redirect_questions_to_manager": None},
        },
    ], got["fetches"]
    assert got["pillsOn"] == [{"key": "question_redirect", "label": "Question redirect: on"}], got["pillsOn"]
    assert got["pillsOff"] == [{"key": "question_redirect", "label": "Question redirect: off"}], got["pillsOff"]
    assert got["pillsNull"] == [], got["pillsNull"]
    assert got["pillsEmpty"] == [], got["pillsEmpty"]


@needs_node
def test_d13_settings_page_and_session_settings_dialog_ssr():
    """D13: SettingsPage renders 'Redirect worker questions to manager' and omits removed 'Worktree conflict radar'; SessionSettingsDialog renders tri-state Board default (Off|On)/Off/On radio for non-manager SDK sessions."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const settingsData = {
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 15,
  delegate_agy: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_stop_session: "ask",
  manager_hibernate_session: "ask",
  manager_reload_session: "ask",
  manager_rename_session: "ask",
  manager_edit_graph: "ask",
};
const boardState = {
  board: {
    data: {
      sessions: {},
      settings: settingsData,
      redirect_questions_to_manager: false,
    },
    loading: false,
    error: null,
  },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};
const loadSettings = makeLoader({
  boardUiOpts: { resourceData: settingsData },
  moduleMocks: sharedMocks,
});
const { SettingsPage } = loadSettings(path.join(FRONTEND, "src/entities/settings/SettingsPage.tsx"));
const settingsHtml = ReactDOMServer.renderToStaticMarkup(h(SettingsPage, { initialSection: "managers" }));

const loadDialog = makeLoader({
  boardUiOpts: { resourceData: { ...settingsData, drivers: { claude: {} } } },
  moduleMocks: sharedMocks,
});
const { SessionSettingsDialog } = loadDialog(path.join(FRONTEND, "src/entities/sessions/SessionSettingsDialog.tsx"));
const baseSession = {
  name: "w1",
  id: "id-w1",
  kind: "sdk",
  driver: "claude",
  role: "worker",
  running: true,
  status: "idle",
  capabilities: { peer_input: true },
  redirect_questions_to_manager: null,
  context: null,
};
const workerDialogHtml = ReactDOMServer.renderToStaticMarkup(
  h(SessionSettingsDialog, { session: baseSession, refresh: async () => {}, onClose: () => {} })
);
const managerDialogHtml = ReactDOMServer.renderToStaticMarkup(
  h(SessionSettingsDialog, { session: { ...baseSession, role: "manager" }, refresh: async () => {}, onClose: () => {} })
);
console.log(JSON.stringify({ settingsHtml, workerDialogHtml, managerDialogHtml }));
"""
    )
    assert "Redirect worker questions to manager" in got["settingsHtml"], got["settingsHtml"]
    assert "Worktree conflict radar" not in got["settingsHtml"], got["settingsHtml"]

    assert "Board default (Off)" in got["workerDialogHtml"], got["workerDialogHtml"]
    assert "question" in got["workerDialogHtml"].lower() and "redirect" in got["workerDialogHtml"].lower()
    # Non-manager SDK only -> manager session hides the worker question redirect control
    assert "redirect_questions_to_manager" not in got["managerDialogHtml"]
    assert "Redirect worker questions" not in got["managerDialogHtml"]


@needs_node
def test_d13_user_question_card_provenance_states_ssr():
    """D13: UserQuestionCard renders exact provenance tags and helper states for open routed, open escalated, manager-answered, user-answered (routed / escalated / never routed)."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const load = makeLoader({
  moduleMocks: {
    "/src/entities/notify/model.ts": {
      answerUserQuestion: async () => ({}),
      dismissUserQuestion: async () => ({}),
    },
  },
});
const { UserQuestionCard } = load(path.join(FRONTEND, "src/entities/sessions/UserQuestionCard.tsx"));
const render = (q) => ReactDOMServer.renderToStaticMarkup(h(UserQuestionCard, { name: "w1", question: q }));

const base = {
  id: "q1",
  question: "Deploy now?",
  options: ["Yes", "No"],
  multi: false,
  answer: null,
  answered_ts: null,
  dismissed_ts: null,
};

console.log(JSON.stringify({
  openRouted: render({
    ...base,
    routed_to: "mgr",
    routed_message_id: "m1",
    escalated_ts: null,
    escalated_reason: null,
    answered_via: null,
    answered_by: null,
  }),
  openEscalated: render({
    ...base,
    routed_to: "mgr",
    routed_message_id: "m1",
    escalated_ts: "2026-12-25T10:05:00Z",
    escalated_reason: "Needs human budget approval",
    answered_via: null,
    answered_by: null,
  }),
  answeredByManager: render({
    ...base,
    answer: "Yes",
    answered_ts: "2026-12-25T10:05:00Z",
    routed_to: "mgr",
    routed_message_id: "m1",
    escalated_ts: null,
    escalated_reason: null,
    answered_via: "manager",
    answered_by: "mgr",
  }),
  answeredByUserAfterRouted: render({
    ...base,
    answer: "No",
    answered_ts: "2026-12-25T10:05:00Z",
    routed_to: "mgr",
    routed_message_id: "m1",
    escalated_ts: null,
    escalated_reason: null,
    answered_via: "user",
    answered_by: null,
  }),
  answeredByUserAfterEscalated: render({
    ...base,
    answer: "No",
    answered_ts: "2026-12-25T10:06:00Z",
    routed_to: "mgr",
    routed_message_id: "m1",
    escalated_ts: "2026-12-25T10:05:00Z",
    escalated_reason: "Needs human budget approval",
    answered_via: "user",
    answered_by: null,
  }),
  answeredByUserNeverRouted: render({
    ...base,
    answer: "Yes",
    answered_ts: "2026-12-25T10:05:00Z",
  }),
}));
"""
    )

    # 1. Open routed (not escalated)
    html = got["openRouted"]
    assert "routed to mgr" in html, html
    assert "Submit" in html and "Dismiss" in html, html
    assert "disabled" not in html.split("Dismiss")[0].split("<button")[-1], html

    # 2. Open escalated
    html = got["openEscalated"]
    assert "waiting for you" in html, html
    assert "escalated from mgr" in html, html
    assert "Needs human budget approval" in html, html

    # 3. Answered by manager
    html = got["answeredByManager"]
    assert "answered" in html, html
    assert "by manager (mgr)" in html, html

    # 4. Answered by user when previously routed (not escalated)
    html = got["answeredByUserAfterRouted"]
    assert "answered" in html, html
    assert "by you" in html, html
    assert "routed to mgr" in html, html
    assert "escalated from" not in html, html

    # 5. Answered by user when previously escalated
    html = got["answeredByUserAfterEscalated"]
    assert "answered" in html, html
    assert "by you" in html, html
    assert "escalated from mgr" in html, html

    # 6. Answered by user when never routed
    html = got["answeredByUserNeverRouted"]
    assert "answered" in html, html
    assert "by you" not in html, html
    assert "by manager" not in html, html
    assert "routed to" not in html, html
    assert "escalated from" not in html, html


@needs_node
def test_d14_worktrees_model_triage_counts_and_filter_worktrees():
    """D14: triageCounts and filterWorktrees support repo, conflictsOnly, staleTriage ('all' | 'stale' | TriageCategory), and combined filters."""
    got = _run_ssr_node(
        r"""
const load = makeLoader();
const mod = load(path.join(FRONTEND, "src/entities/worktrees/model.ts"));
const mk = (id, overrides = {}) => ({
  id,
  path: `/work/${id}`,
  repo: "/repo/a",
  branch: `br-${id}`,
  base: "main",
  owner: "w1",
  owner_session_id: "id-w1",
  managed: true,
  primary: false,
  dirty_count: 0,
  ahead: 0,
  behind: 0,
  merged: true,
  merged_by: "ancestry",
  triage: null,
  stale: false,
  active: true,
  conflicts: [],
  ...overrides,
});
const rows = [
  mk("r-active", { repo: "/repo/a", triage: null, conflicts: [{ branch: "main", path: "/repo/a", owner: null, files: ["a.txt"] }] }),
  mk("r-safe", { repo: "/repo/a", active: false, triage: "safe_to_prune", conflicts: [] }),
  mk("r-dirty", { repo: "/repo/a", active: false, triage: "dirty", dirty_count: 2, conflicts: [{ branch: "main", path: "/repo/a", owner: null, files: ["b.txt"] }] }),
  mk("r-unmerged", { repo: "/repo/b", active: false, triage: "unmerged", merged: false, conflicts: null }),
  mk("r-orphan", { repo: "/repo/b", active: false, managed: false, owner: null, triage: "orphan", conflicts: [] }),
];
const ids = (arr) => arr.map((r) => r.id);
console.log(JSON.stringify({
  counts: mod.triageCounts(rows),
  emptyCounts: mod.triageCounts([]),
  all: ids(mod.filterWorktrees(rows, { repo: null, conflictsOnly: false, staleTriage: "all" })),
  byRepoB: ids(mod.filterWorktrees(rows, { repo: "/repo/b", conflictsOnly: false, staleTriage: "all" })),
  conflictsOnly: ids(mod.filterWorktrees(rows, { repo: null, conflictsOnly: true, staleTriage: "all" })),
  staleAll: ids(mod.filterWorktrees(rows, { repo: null, conflictsOnly: false, staleTriage: "stale" })),
  onlyDirty: ids(mod.filterWorktrees(rows, { repo: null, conflictsOnly: false, staleTriage: "dirty" })),
  onlySafe: ids(mod.filterWorktrees(rows, { repo: null, conflictsOnly: false, staleTriage: "safe_to_prune" })),
  combined: ids(mod.filterWorktrees(rows, { repo: "/repo/a", conflictsOnly: true, staleTriage: "stale" })),
}));
"""
    )
    assert got["counts"] == {"safe_to_prune": 1, "dirty": 1, "unmerged": 1, "orphan": 1}
    assert got["emptyCounts"] == {"safe_to_prune": 0, "dirty": 0, "unmerged": 0, "orphan": 0}
    assert got["all"] == ["r-active", "r-safe", "r-dirty", "r-unmerged", "r-orphan"]
    assert got["byRepoB"] == ["r-unmerged", "r-orphan"]
    assert got["conflictsOnly"] == ["r-active", "r-dirty"]
    assert got["staleAll"] == ["r-safe", "r-dirty", "r-unmerged", "r-orphan"]
    assert got["onlyDirty"] == ["r-dirty"]
    assert got["onlySafe"] == ["r-safe"]
    assert got["combined"] == ["r-dirty"]


@needs_node
def test_d14_worktrees_page_renders_triage_summary_squash_tags_and_conflict_files_ssr():
    """D7, D14: Render triage counts, merge tags, the conflict filter, paths and owner."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const inventoryData = {
  worktrees: [
    {
      id: "wt-ancestry",
      path: "/repo/wt-ancestry",
      repo: "/repo",
      branch: "feat/ancestry",
      base: "main",
      owner: "w1",
      owner_session_id: "id-w1",
      managed: true,
      primary: false,
      dirty_count: 0,
      ahead: 0,
      behind: 0,
      merged: true,
      merged_by: "ancestry",
      triage: "safe_to_prune",
      stale: false,
      active: false,
      conflicts: [],
    },
    {
      id: "wt-squash",
      path: "/repo/wt-squash",
      repo: "/repo",
      branch: "feat/squash",
      base: "main",
      owner: "w1",
      owner_session_id: "id-w1",
      managed: true,
      primary: false,
      dirty_count: 0,
      ahead: 1,
      behind: 0,
      merged: true,
      merged_by: "content",
      triage: "safe_to_prune",
      stale: false,
      active: false,
      conflicts: [
        { branch: "main", path: "/repo", owner: null, files: ["a.txt", "dir/b c.txt"] },
        { branch: "feat/peer", path: "/repo/wt-peer", owner: "w2", files: ["shared.py"] },
      ],
    },
    {
      id: "wt-dirty",
      path: "/repo/wt-dirty",
      repo: "/repo",
      branch: "feat/dirty",
      base: "main",
      owner: null,
      owner_session_id: null,
      managed: false,
      primary: false,
      dirty_count: 2,
      ahead: 1,
      behind: 0,
      merged: false,
      merged_by: null,
      triage: "dirty",
      stale: false,
      active: false,
      conflicts: null,
    },
    {
      id: "wt-unmerged",
      path: "/repo/wt-unmerged",
      repo: "/repo",
      branch: "feat/unmerged",
      base: "main",
      owner: null,
      owner_session_id: null,
      managed: false,
      primary: false,
      dirty_count: 0,
      ahead: 2,
      behind: 0,
      merged: false,
      merged_by: null,
      triage: "unmerged",
      stale: false,
      active: false,
      conflicts: null,
    },
    {
      id: "wt-orphan",
      path: "/repo/wt-orphan",
      repo: "/repo",
      branch: "feat/orphan",
      base: "main",
      owner: null,
      owner_session_id: null,
      managed: false,
      primary: false,
      dirty_count: 0,
      ahead: 0,
      behind: 0,
      merged: true,
      merged_by: "ancestry",
      triage: "orphan",
      stale: false,
      active: false,
      conflicts: null,
    },
  ],
};
const boardState = {
  board: { data: { sessions: { w1: { name: "w1" }, w2: { name: "w2" } } }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const pageMocks = {
  "/src/entities/sessions/useSessionResource.ts": {
    ...makeLoader()(path.join(FRONTEND, "src/entities/sessions/useSessionResource.ts")),
    useSessionResource: () => ({
      resource: { data: inventoryData, loading: false, error: null },
      polling: { refresh: async () => {}, settled: async () => {} },
    }),
  },
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
  "/src/app/router.tsx": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}` },
  "/src/app/router.ts": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}` },
};
const loadDefault = makeLoader({
  moduleMocks: pageMocks,
});
const { WorktreesPage } = loadDefault(path.join(FRONTEND, "src/entities/worktrees/WorktreesPage.tsx"));
const html = ReactDOMServer.renderToStaticMarkup(h(WorktreesPage));

const loadConflicts = makeLoader({
  moduleMocks: pageMocks,
  forceBoolStateTrue: true,
});
const { WorktreesPage: WorktreesPageWithConflicts } = loadConflicts(path.join(FRONTEND, "src/entities/worktrees/WorktreesPage.tsx"));
const conflictsHtml = ReactDOMServer.renderToStaticMarkup(h(WorktreesPageWithConflicts));
console.log(JSON.stringify({ html, conflictsHtml }));
"""
    )
    html = got["html"]
    for label, count in (("Safe to prune", 2), ("Dirty", 1), ("Unmerged", 1), ("Orphan", 1)):
        summary = html.split(f">{label}</span>", 1)[1].split("</button>", 1)[0]
        assert f">{count}</span>" in summary, label
    for token in ("Conflicts only", ">Merged<", ">Merged (squash)<", "Triage"):
        assert token in html, f"missing {token!r} in WorktreesPage SSR HTML: {html}"

    conflicts_html = got["conflictsHtml"]
    for token in ("a.txt", "dir/b c.txt", "shared.py", "w2"):
        assert token in conflicts_html, f"missing {token!r} in WorktreesPage conflicts SSR HTML: {conflicts_html}"
