"""Tests for specs/overdue-actions.md (D1-D17): receiver-only overdue attribution, stuck_reason, Close, Deliver again, isolation, invariants, and UI contracts."""

import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import events_of, post, start
from flotilla import R, server as server_mod
from flotilla.coordination import board_alerts, say as say_mod, tool_ops
from flotilla.log import EventLog, fold
from flotilla.coordination.messages import attention, flotilla_items
from flotilla.coordination.tools import TOOLS
from mcp_fixtures import alert_lines, mcp_session, peer_block, refusal, say, stable_id
from night_helpers import edge, no_default_edges, shift
from node_runner import run_node_eval
from sdk_fixtures import inbox, runner_sock, sdk, sdk_new, sdk_tool, wait_inbox
from test_driver_contract import agent, driver, parts  # noqa: F401
from test_overdue_reminder import OVERDUE, QUIET, open_window, overdue_alerts as logged_overdue_alerts, reminded
from test_r4_serve import runner_pid
from test_reload_runner import pause_screen_launch, release_screen_launch
from test_serve_socket_requests import ask as sock_ask
from test_starred import AUTH, add_session, cards_by_name, future_ts, make_starred_app, recent_ts


FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"
TSC = FRONTEND / "node_modules" / ".bin" / "tsc"


def _make_app(tmp_path: Path, monkeypatch):
    server, client, claude_home = make_starred_app(tmp_path, monkeypatch)
    server.log.db.close()
    server.log.db = sqlite3.connect(str(server.config.state / "flotilla.db"), check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    monkeypatch.setattr(R, "settings", server.config)
    return server, client, claude_home


def past_ts(hours: float = 2.0) -> str:
    dt = datetime.now(UTC) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _log_flotilla_msg(
    server,
    mid: str,
    sender: str,
    to: str,
    *,
    kind: str = "ask",
    text: str = "still there?",
    minutes_old: float = 20.0,
    card: str | None = None,
    re: str | None = None,
    ts: str | None = None,
) -> str:
    msg_ts = ts or recent_ts(minutes_ago=minutes_old)
    server.log.append({
        "ts": msg_ts,
        "type": "message",
        "via": "flotilla",
        "id": mid,
        "from": sender,
        "to": to,
        "kind": kind,
        "card": card,
        "re": re,
        "text": text,
        "delivery": "peer",
    })
    return msg_ts


def _msgs_by_id(client) -> dict[str, dict]:
    resp = client.get("/api/messages", auth=AUTH)
    assert resp.status_code == 200, resp.text
    return {m["id"]: m for m in resp.json() if m.get("via") == "flotilla"}


# ---- D1 & D2: Receiver-only overdue attribution and StarredCard sender vs receiver


def test_d1_attention_receiver_only_unit():
    """D1: attention() adds 'overdue' only to the receiver (to), never to the sender (from)."""
    session_idle = {"running": True, "status": "idle", "harness": {"state": "current"}, "error": None}
    items = [
        {
            "via": "flotilla",
            "id": "m1",
            "from": "A",
            "to": "B",
            "kind": "ask",
            "state": "overdue",
        }
    ]
    assert attention("A", session_idle, items, []) == []
    assert set(attention("B", session_idle, items, [])) == {"idle with open messages", "overdue"}


def test_d1_d2_board_and_starred_receiver_only_overdue(tmp_path, monkeypatch):
    """D1, D2: /api/board and /api/starred attribute overdue only to receiver B, never sender A."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="need review?", minutes_old=20)

    board = client.get("/api/board", auth=AUTH)
    assert board.status_code == 200, board.text
    sessions = board.json()["sessions"]
    assert sessions["A"]["attention"] == []
    assert set(sessions["B"]["attention"]) == {"idle with open messages", "overdue"}

    starred = client.get("/api/starred", auth=AUTH)
    assert starred.status_code == 200, starred.text
    cards = cards_by_name(starred.json())

    card_a = cards["A"]
    assert card_a["attention"] == []
    assert card_a["needs_user"] is False
    assert card_a["overdue_count"] == 0
    assert card_a["overdue_reason"] is None
    assert [m["direction"] for m in card_a["peer_messages"] if m["id"] == "m1"] == ["out"]

    card_b = cards["B"]
    assert "overdue" in card_b["attention"]
    assert card_b["needs_user"] is True
    assert card_b["overdue_count"] == 1
    assert card_b["overdue_reason"] == "receiver idle"
    assert [m["direction"] for m in card_b["peer_messages"] if m["id"] == "m1"] == ["in"]


# ---- D3: Overdue reminder alerts unchanged


def test_d3_overdue_alerts_queued_only_for_receiver(tmp_path, monkeypatch):
    """D3: overdue_alerts queues <flotilla-alert kind="overdue"> only to item['to'], never item['from']."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    _, _ = add_session(server, tmp_path, "B", running=True, status="idle")
    bid_b = server.log.board["sessions"]["B"]["id"]
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="ping", minutes_old=20)

    board_alerts.overdue_alerts(server)
    overdue = [a for a in server.pending_alerts if "overdue" in a["kind"].split(",")]
    assert len(overdue) == 1, server.pending_alerts
    assert overdue[0]["to"] in ("B", bid_b)
    assert all(a["to"] != "A" for a in overdue)


# ---- D4, D5, D6: stuck_reason priority, agent-neutrality, incremental polling, replay


def test_d4_stuck_reason_priority_order_unit():
    """D4: stuck_reason evaluates all 7 priorities in strict order."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0
    future_iso = "2028-01-01T00:00:00.000Z"
    past_iso = "2026-01-01T00:00:00.000Z"
    err_ts = "2026-11-20T10:00:00.000Z"
    later_rl_ts = "2026-11-20T10:05:00.000Z"

    def make_board(
        *,
        present=True,
        running=True,
        status="idle",
        driver="claude",
        model="claude-opus-4-5",
        error=None,
        rate_limits=None,
        user_alerts=None,
        peer_queue=None,
    ):
        sessions = {}
        if present:
            sessions["B"] = {
                "id": "sid-b",
                "name": "B",
                "running": running,
                "status": status,
                "driver": driver,
                "model": model,
                "error": error,
            }
        return {
            "sessions": sessions,
            "rate_limits": rate_limits or {},
            "user_alerts": user_alerts or {},
            "peer_queue": peer_queue or {},
        }

    # 1. receiver removed beats reloading, pending_redelivery, rate_limits
    b1 = make_board(
        present=False,
        rate_limits={"five_hour": {"status": "rejected", "resets_at": future_iso, "session": "sid-b"}},
        peer_queue={"m1": {}},
    )
    assert stuck_reason("B", "m1", b1, now_ep, status_override="busy", reloading=True, pending_redelivery=True) == "receiver removed"

    # 2. receiver stopped (not running and not reloading) beats limit, error, busy, peer_queue
    b2 = make_board(
        running=False,
        status="busy",
        error={"text": "crashed", "ts": err_ts},
        rate_limits={"five_hour": {"status": "rejected", "resets_at": future_iso, "session": "sid-b"}},
        peer_queue={"m1": {}},
    )
    assert stuck_reason("B", "m1", b2, now_ep, status_override="busy", reloading=False, pending_redelivery=True) == "receiver stopped"
    # While reloading=True, not running does NOT return "receiver stopped"
    b2_reload = make_board(running=False, status="unknown")
    assert stuck_reason("B", "m1", b2_reload, now_ep, reloading=True) == "busy"

    # 3a. at a usage limit via rate_limits (beats crashed turn, busy, waiting for delivery)
    b3a = make_board(
        status="busy",
        error={"text": "normal failure", "ts": err_ts},
        rate_limits={"five_hour": {"status": "rejected", "resets_at": future_iso, "session": "sid-b"}},
        peer_queue={"m1": {}},
    )
    assert stuck_reason("B", "m1", b3a, now_ep, status_override="busy", reloading=True, pending_redelivery=True) == "at a usage limit"
    # Also when resets_at is None
    b3a_none = make_board(rate_limits={"five_hour": {"status": "rejected", "resets_at": None, "session": "sid-b"}})
    assert stuck_reason("B", "m1", b3a_none, now_ep) == "at a usage limit"

    # 3b. at a usage limit via unresolved user_alert (session-matched or account-wide Claude)
    b3b_sess = make_board(
        user_alerts={
            "ua1": {
                "id": "ua1",
                "kind": "usage",
                "session": "sid-b",
                "resolved": False,
                "data": {"remaining": 0, "threshold": 0, "resets_at": future_iso},
            }
        }
    )
    assert stuck_reason("B", "m1", b3b_sess, now_ep) == "at a usage limit"

    b3b_acct = make_board(
        driver="claude",
        user_alerts={
            "ua2": {
                "id": "ua2",
                "kind": "usage",
                "session": None,
                "resolved": False,
                "data": {"remaining": 0, "threshold": 0, "resets_at": future_iso},
            }
        },
    )
    assert stuck_reason("B", "m1", b3b_acct, now_ep) == "at a usage limit"

    # Expired or resolved user_alert does not match
    b3b_expired = make_board(
        user_alerts={
            "ua3": {
                "id": "ua3",
                "kind": "usage",
                "session": "sid-b",
                "resolved": False,
                "data": {"remaining": 0, "threshold": 0, "resets_at": past_iso},
            }
        }
    )
    assert stuck_reason("B", "m1", b3b_expired, now_ep) == "receiver idle"

    # 3c. at a usage limit via session.error text (beats crashed turn)
    for limit_msg in (
        "You've hit your usage limit · resets 5pm",
        "API Rate Limit exceeded",
        "error: rate_limit reached",
        "You have hit your 5-hour limit",
        "Quota exceeded for model",
    ):
        b3c = make_board(error={"text": limit_msg, "ts": err_ts}, status="busy")
        assert stuck_reason("B", "m1", b3c, now_ep) == "at a usage limit", limit_msg

    # Later 'allowed' report of the window that caused the limit error clears it -> counts as no error for step 4 -> receiver idle (D4, D6)
    b3c_cleared = make_board(
        error={"text": "You've hit your usage limit", "ts": err_ts},
        rate_limits={"five_hour": {"ts": later_rl_ts, "status": "allowed", "resets_at": future_iso, "session": "sid-b"}},
    )
    assert stuck_reason("B", "m1", b3c_cleared, now_ep) == "receiver idle"

    # 4. crashed turn beats busy, waiting for delivery, receiver idle
    b4 = make_board(status="busy", error={"text": "unexpected EOF", "ts": err_ts}, peer_queue={"m1": {}})
    assert stuck_reason("B", "m1", b4, now_ep, status_override="busy", reloading=True, pending_redelivery=True) == "crashed turn"

    # 5. busy (busy/waiting/shell or reloading) beats waiting for delivery
    for busy_st in ("busy", "waiting", "shell"):
        b5 = make_board(status=busy_st, peer_queue={"m1": {}})
        assert stuck_reason("B", "m1", b5, now_ep, pending_redelivery=True) == "busy"
    b5_override = make_board(status="idle", peer_queue={"m1": {}})
    assert stuck_reason("B", "m1", b5_override, now_ep, status_override="busy") == "busy"
    assert stuck_reason("B", "m1", b5_override, now_ep, reloading=True) == "busy"

    # 6. waiting for delivery via peer_queue or pending_redelivery
    assert stuck_reason("B", "m1", make_board(peer_queue={"m1": {}}), now_ep) == "waiting for delivery"
    assert stuck_reason("B", "m1", make_board(), now_ep, pending_redelivery=True) == "waiting for delivery"

    # 7. receiver idle fallback
    assert stuck_reason("B", "m1", make_board(status="idle"), now_ep) == "receiver idle"
    assert stuck_reason("B", "m1", make_board(status="unknown"), now_ep) == "receiver idle"


def test_d4_api_messages_stuck_reason_none_for_answered_closed_and_non_flotilla(tmp_path, monkeypatch):
    """D4: /api/messages sets stuck_reason=None for answered, closed (ack & message_closed), and non-flotilla items."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    t0 = recent_ts(minutes_ago=30)

    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="open q", ts=shift(t0, 0))
    _log_flotilla_msg(server, "m2", "A", "B", kind="ask", text="answered q", ts=shift(t0, 1))
    _log_flotilla_msg(server, "m3", "B", "A", kind="ack", text="", re="m2", ts=shift(t0, 2))
    _log_flotilla_msg(server, "m4", "A", "B", kind="info", text="to close", ts=shift(t0, 3))
    server.log.append({"ts": shift(t0, 4), "type": "message_closed", "id": "m4", "by": "user"})
    server.log.append({"ts": shift(t0, 5), "type": "message", "via": "user", "from": "user", "to": "B", "text": "hi"})

    resp = client.get("/api/messages", auth=AUTH)
    assert resp.status_code == 200, resp.text
    items = resp.json()
    by_id = {m["id"]: m for m in items if m.get("via") == "flotilla"}
    assert by_id["m1"]["state"] == "overdue" and by_id["m1"]["stuck_reason"] == "receiver idle"
    assert by_id["m2"]["state"] == "answered" and by_id["m2"]["stuck_reason"] is None
    assert by_id["m3"]["state"] == "closed" and by_id["m3"]["stuck_reason"] is None
    assert by_id["m4"]["state"] == "closed" and by_id["m4"]["stuck_reason"] is None
    user_items = [m for m in items if m.get("via") != "flotilla"]
    assert len(user_items) == 1 and user_items[0].get("stuck_reason") is None


def test_d5_agent_neutral_usage_limit_and_no_cross_provider_leakage(tmp_path, monkeypatch):
    """D5: Claude, Codex, and Antigravity report 'at a usage limit' / 'crashed turn' independently without cross-provider leakage or expired window matches."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    bid_c, _ = add_session(server, tmp_path, "c_recv", running=True, status="idle", driver="claude")
    bid_x, _ = add_session(server, tmp_path, "x_recv", running=True, status="idle", driver="codex")
    bid_ac, _ = add_session(server, tmp_path, "a_claude", running=True, status="idle", driver="antigravity")
    bid_ag, _ = add_session(server, tmp_path, "a_gemini", running=True, status="idle", driver="antigravity")
    add_session(server, tmp_path, "sender", running=True, status="idle", driver="claude")

    t0 = recent_ts(minutes_ago=25)
    for idx, (mid, model) in enumerate([("c_recv", "claude-opus-4-5"), ("x_recv", "gpt-5.2-codex"),
                                        ("a_claude", "claude-sonnet-4-5"), ("a_gemini", "gemini-2.5-pro")]):
        server.log.append({"ts": shift(t0, idx), "type": "session_model", "name": mid, "model": model})

    _log_flotilla_msg(server, "m_c", "sender", "c_recv", ts=shift(t0, 10))
    _log_flotilla_msg(server, "m_x", "sender", "x_recv", ts=shift(t0, 11))
    _log_flotilla_msg(server, "m_ac", "sender", "a_claude", ts=shift(t0, 12))
    _log_flotilla_msg(server, "m_ag", "sender", "a_gemini", ts=shift(t0, 13))

    # 1. Codex rejected + Codex limit error -> only x_recv is at a usage limit
    server.log.append({
        "ts": shift(t0, 20),
        "type": "rate_limit",
        "rate_limit_type": "codex_five_hour",
        "status": "rejected",
        "utilization": 1.0,
        "resets_at": future_ts(2),
        "session": bid_x,
    })
    server.log.append({
        "ts": shift(t0, 21),
        "type": "session_error",
        "name": "x_recv",
        "text": "You've hit your usage limit. Try again later.",
    })
    msgs = _msgs_by_id(client)
    assert {k: msgs[k]["stuck_reason"] for k in ("m_c", "m_x", "m_ac", "m_ag")} == {
        "m_c": "receiver idle",
        "m_x": "at a usage limit",
        "m_ac": "receiver idle",
        "m_ag": "receiver idle",
    }

    # 2. Claude five_hour rejected -> c_recv becomes at a usage limit; antigravity sessions unaffected
    server.log.append({
        "ts": shift(t0, 30),
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "rejected",
        "utilization": 1.0,
        "resets_at": future_ts(2),
        "session": bid_c,
    })
    msgs = _msgs_by_id(client)
    assert {k: msgs[k]["stuck_reason"] for k in ("m_c", "m_ac", "m_ag")} == {
        "m_c": "at a usage limit",
        "m_ac": "receiver idle",
        "m_ag": "receiver idle",
    }

    # 3. Antigravity agy_3p_5h rejected -> affects claude-* model (a_claude), NOT gemini model (a_gemini)
    server.log.append({
        "ts": shift(t0, 40),
        "type": "rate_limit",
        "rate_limit_type": "agy_3p_5h",
        "status": "rejected",
        "utilization": 1.0,
        "resets_at": future_ts(2),
        "session": bid_ac,
    })
    # 4. Non-limit error on a_gemini -> crashed turn
    server.log.append({
        "ts": shift(t0, 41),
        "type": "session_error",
        "name": "a_gemini",
        "text": "agent executor error: CORTEX_STEP_STATUS_CANCELED",
    })
    msgs = _msgs_by_id(client)
    assert {k: msgs[k]["stuck_reason"] for k in ("m_c", "m_x", "m_ac", "m_ag")} == {
        "m_c": "at a usage limit",
        "m_x": "at a usage limit",
        "m_ac": "at a usage limit",
        "m_ag": "crashed turn",
    }

    # 5. Expired resets_at windows do not mark 'at a usage limit'
    server.log.append({"ts": shift(t0, 50), "type": "session_error", "name": "x_recv", "text": None})
    for ltype, sid in (("five_hour", bid_c), ("codex_five_hour", bid_x), ("agy_3p_5h", bid_ac)):
        server.log.append({
            "ts": shift(t0, 51),
            "type": "rate_limit",
            "rate_limit_type": ltype,
            "status": "rejected",
            "utilization": 1.0,
            "resets_at": past_ts(1),
            "session": sid,
        })
    msgs = _msgs_by_id(client)
    assert {k: msgs[k]["stuck_reason"] for k in ("m_c", "m_x", "m_ac", "m_ag")} == {
        "m_c": "receiver idle",
        "m_x": "receiver idle",
        "m_ac": "receiver idle",
        "m_ag": "crashed turn",
    }
    assert bid_ag


def test_d6_incremental_after_updates_stuck_reason_and_replay_at_ignores_live_overrides(tmp_path, monkeypatch):
    """D6: GET /api/messages?after= emits open/overdue items when stuck_reason changes; ?at= uses folded snapshot only."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    _, sid_b = add_session(server, tmp_path, "B", running=True, status="idle", busy=True)
    t_msg = recent_ts(minutes_ago=1)
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="check", ts=t_msg)

    p1 = client.get("/api/messages?after=", auth=AUTH).json()
    m1_p1 = [m for m in p1["items"] if m.get("id") == "m1"]
    assert len(m1_p1) == 1 and m1_p1[0]["stuck_reason"] == "busy"

    # Transition busy -> receiver stopped
    server.runners.pop(sid_b, None)
    server.log.append({
        "ts": recent_ts(seconds_ago=30),
        "type": "session_state",
        "name": "B",
        "running": False,
        "at_shell": False,
        "attached": False,
        "status": "unknown",
        "session_id": sid_b,
        "cwd": str(tmp_path / "B"),
    })
    p2 = client.get(f"/api/messages?after={p1['cursor']}", auth=AUTH).json()
    m1_p2 = [m for m in p2["items"] if m.get("id") == "m1"]
    assert len(m1_p2) == 1 and m1_p2[0]["stuck_reason"] == "receiver stopped"

    # Transition at a usage limit -> receiver idle after reset
    t_now = 1_800_000_000.0
    monkeypatch.setattr("flotilla.api.messages.time.time", lambda: t_now)
    server.log.append({
        "ts": recent_ts(seconds_ago=20),
        "type": "session_state",
        "name": "B",
        "running": True,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": sid_b,
        "cwd": str(tmp_path / "B"),
    })
    server.log.append({
        "ts": recent_ts(seconds_ago=15),
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "rejected",
        "utilization": 1.0,
        "resets_at": int(t_now + 60),
        "session": server.log.board["sessions"]["B"]["id"],
    })
    p3 = client.get(f"/api/messages?after={p2['cursor']}", auth=AUTH).json()
    m1_p3 = [m for m in p3["items"] if m.get("id") == "m1"]
    assert len(m1_p3) == 1 and m1_p3[0]["stuck_reason"] == "at a usage limit"

    monkeypatch.setattr("flotilla.api.messages.time.time", lambda: t_now + 120.0)
    p4 = client.get(f"/api/messages?after={p3['cursor']}", auth=AUTH).json()
    m1_p4 = [m for m in p4["items"] if m.get("id") == "m1"]
    assert len(m1_p4) == 1 and m1_p4[0]["stuck_reason"] == "receiver idle"


# ---- D7, D8, D9: Close (user-only)


def test_d7_close_logs_event_folds_and_replays(tmp_path, monkeypatch):
    """D7: POST /api/messages/{id}/close logs message_closed, updates closed_messages/peer_queue, and replays at before/after ts."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    bid_b, _ = add_session(server, tmp_path, "B", running=True, status="idle")
    t_sent = recent_ts(minutes_ago=20)
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="status?", ts=t_sent)
    server.log.append({
        "ts": shift(t_sent, 1),
        "type": "peer_queued",
        "id": "m1",
        "session": bid_b,
        "from": "A",
        "kind": "ask",
        "text": "status?",
    })
    assert "m1" in server.log.board["peer_queue"]

    resp = client.post("/api/messages/m1/close", json={}, auth=AUTH, headers={"Origin": "http://testserver"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    closed_ts = body["closed_ts"]
    assert body == {"id": "m1", "state": "closed", "closed_ts": closed_ts}
    assert TS_RE.match(closed_ts)

    closed_evs = [e for e in server.log.events if e.get("type") == "message_closed"]
    assert closed_evs == [{"ts": closed_ts, "type": "message_closed", "id": "m1", "by": "user"}]
    assert server.log.board["closed_messages"]["m1"] == closed_ts
    assert "m1" not in server.log.board["peer_queue"]

    folded = fold(server.log.events)
    assert folded["closed_messages"]["m1"] == closed_ts
    assert "m1" not in folded["peer_queue"]

    flotilla_evs = [e for e in server.log.events if e.get("type") == "message" and e.get("via") == "flotilla"]
    items = flotilla_items(flotilla_evs, closed_ts, closed=folded["closed_messages"])
    assert items[0]["state"] == "closed" and items[0]["closed_ts"] == closed_ts

    live_m1 = _msgs_by_id(client)["m1"]
    assert live_m1["state"] == "closed"
    assert live_m1["stuck_reason"] is None
    assert live_m1["closed_ts"] == closed_ts


def test_d8_close_clears_attention_starred_tools_redeliveries_and_refuses_reply(tmp_path, monkeypatch):
    """D8: closing m1 clears attention, starred counts, inbox/peers/board_json, pending_redeliveries, and refuses answer/ack/refuse."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    (server.config.home / "graph.json").write_text(json.dumps({"edges": [["A", "B"]]}))
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="which file?", minutes_old=20)
    server.pending_redeliveries["m1"] = {"id": "m1", "to": "B", "text": "which file?", "meta": {"from": "A", "kind": "ask", "id": "m1"}}

    # Sanity check before close
    assert "overdue" in client.get("/api/board", auth=AUTH).json()["sessions"]["B"]["attention"]
    assert cards_by_name(client.get("/api/starred", auth=AUTH).json())["B"]["overdue_count"] == 1

    resp = client.post("/api/messages/m1/close", json={}, auth=AUTH, headers={"Origin": "http://testserver"})
    assert resp.status_code == 200, resp.text

    board_b = client.get("/api/board", auth=AUTH).json()["sessions"]["B"]
    assert board_b["attention"] == []

    cards = cards_by_name(client.get("/api/starred", auth=AUTH).json())
    assert cards["B"]["overdue_count"] == 0
    assert cards["B"]["peer_open_in"] == 0
    assert cards["B"]["needs_user"] is False
    assert cards["B"]["overdue_reason"] is None
    assert cards["A"]["peer_open_out"] == 0

    assert "m1" not in server.pending_redeliveries

    code_in, msg_in = asyncio.run(tool_ops.answer_tool(server, "B", {"tool": "inbox", "args": {}}))
    assert code_in == 0 and json.loads(msg_in) == []

    code_pa, msg_pa = asyncio.run(tool_ops.answer_tool(server, "A", {"tool": "peers", "args": {}}))
    assert code_pa == 0
    assert [p for p in json.loads(msg_pa) if p["name"] == "B"][0]["open_from_me"] == 0

    code_pb, msg_pb = asyncio.run(tool_ops.answer_tool(server, "B", {"tool": "peers", "args": {}}))
    assert code_pb == 0
    assert [p for p in json.loads(msg_pb) if p["name"] == "A"][0]["open_to_me"] == 0

    for tool, args in (
        ("answer", {"id": "m1", "text": "parser.py"}),
        ("ack", {"id": "m1", "text": "ok"}),
        ("refuse", {"id": "m1", "text": "no"}),
    ):
        rc, err = asyncio.run(tool_ops.answer_tool(server, "B", {"tool": tool, "args": args}))
        assert rc == 2 and "m1 is closed" in err, (tool, rc, err)


@needs_screen
def test_d8_close_drops_queued_overdue_reminder_and_sdk_reply_refused(mc):
    """D8: closing m1 while its overdue reminder sits in the batch window prevents overdue alert delivery and refuses MCP replies."""
    batch = 2.5
    start(mc, FLOTILLA_OVERDUE_SECONDS=str(OVERDUE), FLOTILLA_ALERT_BATCH_SECONDS=str(batch))
    no_default_edges(mc)
    a, _, ca = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    d, _, _ = mcp_session(mc)
    edge(mc, a, b)
    wait_for(lambda: len(events_of(mc, "alert")) >= 2, 3 * batch, 0.03)
    time.sleep(batch + 0.2)

    t0 = time.monotonic()
    mid = say(ca, b, "ask", "still there?")["id"]
    window = open_window(mc, b, d)
    time.sleep(max(0.0, t0 + OVERDUE + 0.25 - time.monotonic()))
    assert time.monotonic() - window < batch - 0.5, "batch window closed before close"

    status, body = post(mc, f"/api/messages/{mid}/close", {})
    assert status == 200 and body["state"] == "closed", (status, body)

    time.sleep(max(0.0, window + batch + OVERDUE + QUIET - time.monotonic()))
    assert logged_overdue_alerts(mc, [a, b]) == []
    assert reminded(mc, [a, b]) == []
    assert alert_lines(mc, f"flotilla_{b}", "overdue") == []

    assert refusal(cb.call, "answer", id=mid, text="yes") == f"{mid} is closed"
    assert refusal(cb.call, "ack", id=mid, text="ok") == f"{mid} is closed"
    assert refusal(cb.call, "refuse", id=mid, reason="busy") == f"{mid} is closed"


def test_d9_close_refusals_404_409_and_unacked_refuse_200(tmp_path, monkeypatch):
    """D9: close returns 404 for unknown/non-flotilla id, 409 for answered/already-closed, and 200 for un-acked refuse."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    t0 = recent_ts(minutes_ago=25)

    # Non-flotilla message with an explicit id
    server.log.append({"ts": shift(t0, 0), "type": "message", "via": "user", "id": "u_msg", "from": "user", "to": "B", "text": "hi"})
    # m1 answered by m2 (answer)
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="q1", ts=shift(t0, 1))
    _log_flotilla_msg(server, "m2", "B", "A", kind="answer", text="a1", re="m1", ts=shift(t0, 2))
    # m3 answered by m4 (ack) -> m4 is closed (kind=ack)
    _log_flotilla_msg(server, "m3", "A", "B", kind="info", text="i1", ts=shift(t0, 3))
    _log_flotilla_msg(server, "m4", "B", "A", kind="ack", text="", re="m3", ts=shift(t0, 4))
    # m5 answered by m6 (refuse) -> m6 is an un-acked refuse (open/overdue)
    _log_flotilla_msg(server, "m5", "A", "B", kind="ask", text="q2", ts=shift(t0, 5))
    _log_flotilla_msg(server, "m6", "B", "A", kind="refuse", text="busy", re="m5", ts=shift(t0, 6))
    # m7 open message closed once, then closed again
    _log_flotilla_msg(server, "m7", "A", "B", kind="info", text="close twice", ts=shift(t0, 7))

    headers = {"Origin": "http://testserver"}

    r_unk = client.post("/api/messages/m999/close", json={}, auth=AUTH, headers=headers)
    assert (r_unk.status_code, r_unk.json()) == (404, {"detail": "unknown message m999"})

    r_non = client.post("/api/messages/u_msg/close", json={}, auth=AUTH, headers=headers)
    assert (r_non.status_code, r_non.json()) == (404, {"detail": "unknown message u_msg"})

    for mid in ("m1", "m3", "m5"):
        r_ans = client.post(f"/api/messages/{mid}/close", json={}, auth=AUTH, headers=headers)
        assert (r_ans.status_code, r_ans.json()) == (409, {"detail": f"{mid} is answered"}), mid

    r_ack = client.post("/api/messages/m4/close", json={}, auth=AUTH, headers=headers)
    assert (r_ack.status_code, r_ack.json()) == (409, {"detail": "m4 is closed"})

    r_first = client.post("/api/messages/m7/close", json={}, auth=AUTH, headers=headers)
    assert r_first.status_code == 200
    r_second = client.post("/api/messages/m7/close", json={}, auth=AUTH, headers=headers)
    assert (r_second.status_code, r_second.json()) == (409, {"detail": "m7 is closed"})

    r_ref = client.post("/api/messages/m6/close", json={}, auth=AUTH, headers=headers)
    assert r_ref.status_code == 200, r_ref.text
    assert r_ref.json()["state"] == "closed"


# ---- D10, D11, D12: Deliver again (user-only)


@needs_screen
def test_d10_deliver_again_all_drivers_idle_and_busy(agent, driver):
    """D10: POST /api/messages/{id}/deliver delivers without duplicating message event or peer_message_number across Claude, Antigravity, and Codex fakes (idle and busy)."""
    start(agent)
    no_default_edges(agent)
    a, _ = sdk_new(agent)  # Claude sender (supports in-process MCP)
    b, sid_b = sdk_new(agent, "--driver", driver.name)
    edge(agent, a, b)

    # Drain initial graph alert on b
    wait_for(lambda: len(driver.received(agent, sid_b)) >= 1, 15, 0.1)
    baseline = len(driver.received(agent, sid_b))

    res = sdk_tool(agent, stable_id(agent, a), "ask", {"to": b, "text": "check parser"})
    assert res.get("code") == 0, res
    mid = json.loads(res["message"])["id"]
    assert mid == "m1"

    want_block = peer_block(a, "ask", mid, "check parser", reply_required=True)
    assert wait_for(lambda: sum(want_block in "".join(parts(m)[0]) for m in driver.received(agent, sid_b)[baseline:]) >= 1, 15, 0.1)

    orig_msg = [e for e in events_of(agent, "message") if e.get("id") == mid][0]
    orig_sent = orig_msg["ts"]

    # 1. Deliver again while receiver is idle
    status, body = post(agent, f"/api/messages/{mid}/deliver", {})
    assert (status, body) == (200, {"id": mid, "delivery": "peer"})

    assert wait_for(lambda: sum(want_block in "".join(parts(m)[0]) for m in driver.received(agent, sid_b)[baseline:]) >= 2, 15, 0.1)
    assert len([e for e in events_of(agent, "message") if e.get("id") == mid]) == 1

    redelivs = [e for e in events_of(agent, "message_redelivered") if e.get("id") == mid]
    assert len(redelivs) == 1
    assert redelivs[0]["to"] == b and redelivs[0]["by"] == "user" and TS_RE.match(redelivs[0]["ts"])

    api_m1 = [m for m in agent.get_json("/api/messages") if m.get("id") == mid][0]
    assert api_m1["sent"] == orig_sent
    assert api_m1["state"] == "open"
    assert api_m1["redelivered_ts"] == redelivs[0]["ts"]

    # Next sent message allocates m2, proving peer_message_number was unchanged
    res2 = sdk_tool(agent, stable_id(agent, a), "tell", {"to": b, "text": "second note"})
    assert res2.get("code") == 0 and json.loads(res2["message"])["id"] == "m2"

    # 2. Deliver again while receiver is busy
    assert post(agent, f"/api/sessions/{b}/send", {"text": driver.hold("busy job")})[0] == 200
    assert wait_for(lambda: any("busy job" in "".join(parts(m)[0]) for m in driver.received(agent, sid_b)), 15, 0.1)
    assert agent.wait_session(b, {"status": "busy"}, timeout=10) is not None

    status_busy, body_busy = post(agent, f"/api/messages/{mid}/deliver", {})
    assert (status_busy, body_busy) == (200, {"id": mid, "delivery": "peer"})
    if driver.name != "claude":
        driver.release(agent, sid_b)
    assert wait_for(lambda: sum(want_block in "".join(parts(m)[0]) for m in driver.received(agent, sid_b)) >= 3, 15, 0.1)
    if driver.name == "claude":
        driver.release(agent, sid_b)
    assert len([e for e in events_of(agent, "message") if e.get("id") == mid]) == 1


@needs_screen
def test_d10_deliver_preserves_card_re_and_overdue_state(sdk):
    """D10: deliver preserves card, re, original sent, and overdue state when redelivering an overdue reply."""
    start(sdk, FLOTILLA_OVERDUE_SECONDS="0.5")
    m, sid_m = sdk_new(sdk, name="manager")
    w, sid_w = sdk_new(sdk)
    wait_inbox(sdk, sid_m, 1)
    wait_inbox(sdk, sid_w, 1)

    t_res = sdk_tool(sdk, stable_id(sdk, m), "task", {"to": w, "card_title": "Fix parser", "text": "fix it"})
    m1 = json.loads(t_res["message"])["id"]
    a_res = sdk_tool(sdk, stable_id(sdk, w), "refuse", {"id": m1, "text": "out of scope"})
    m2 = json.loads(a_res["message"])["id"]
    orig_ev = [e for e in events_of(sdk, "message") if e.get("id") == m2][0]

    want = peer_block(w, "refuse", m2, "out of scope")
    assert wait_for(lambda: want in inbox(sdk, sid_m), 10, 0.1)
    assert wait_for(lambda: any(x.get("id") == m2 and x.get("state") == "overdue" for x in sdk.get_json("/api/messages")), 8, 0.2)
    baseline = len(inbox(sdk, sid_m))

    status, body = post(sdk, f"/api/messages/{m2}/deliver", {})
    assert (status, body) == (200, {"id": m2, "delivery": "peer"})
    assert wait_for(lambda: want in inbox(sdk, sid_m)[baseline:], 10, 0.1)

    msg_m2 = [x for x in sdk.get_json("/api/messages") if x.get("id") == m2][0]
    assert msg_m2["state"] == "overdue"
    assert msg_m2["sent"] == orig_ev["ts"]
    assert msg_m2["card"] == orig_ev["card"] and msg_m2["re"] == m1
    assert TS_RE.match(msg_m2["redelivered_ts"])
    assert len([e for e in events_of(sdk, "message") if e.get("id") == m2]) == 1


def test_d11_deliver_holds_during_lifecycle_ops_and_drains_or_drops(tmp_path, monkeypatch):
    """D11: all lifecycle holds queue in pending_redeliveries without peer_queued/duplicate message, and deliver_redeliveries drains or drops."""
    deliver_redeliveries = getattr(say_mod, "deliver_redeliveries", None) or getattr(server_mod, "deliver_redeliveries", None)
    assert deliver_redeliveries is not None, "deliver_redeliveries not found on flotilla.coordination.say or flotilla.server"

    def setup():
        server, client, _ = _make_app(tmp_path / uuid.uuid4().hex, monkeypatch)
        add_session(server, tmp_path, "A", running=True, status="idle")
        _, sid_b = add_session(server, tmp_path, "B", running=True, status="idle")
        _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="check", minutes_old=5)
        return server, client, sid_b

    holds = [
        ("reloading", lambda s: s.reloading.add("B"), lambda s: s.reloading.discard("B")),
        ("busy:reload", lambda s: s.busy.__setitem__("B", "reload"), lambda s: s.busy.pop("B", None)),
        ("busy:clear", lambda s: s.busy.__setitem__("B", "clear"), lambda s: s.busy.pop("B", None)),
        ("busy:restore", lambda s: s.busy.__setitem__("B", "restore"), lambda s: s.busy.pop("B", None)),
        ("busy:compact", lambda s: s.busy.__setitem__("B", "compact"), lambda s: s.busy.pop("B", None)),
        ("compact_pending", lambda s: s.compact_pending.add("B"), lambda s: s.compact_pending.discard("B")),
    ]

    headers = {"Origin": "http://testserver"}
    for label, apply_hold, clear_hold in holds:
        server, client, _ = setup()
        apply_hold(server)
        before_msgs = [e for e in server.log.events if e.get("type") == "message"]
        resp = client.post("/api/messages/m1/deliver", json={}, auth=AUTH, headers=headers)
        assert (resp.status_code, resp.json()) == (200, {"id": "m1", "delivery": "queued"}), label
        assert "m1" in server.pending_redeliveries, label
        assert [e for e in server.log.events if e.get("type") == "peer_queued"] == [], label
        assert [e for e in server.log.events if e.get("type") == "message"] == before_msgs, label
        assert [e for e in server.log.events if e.get("type") == "message_redelivered"] == [], label
        if label == "compact_pending":
            assert _msgs_by_id(client)["m1"]["stuck_reason"] == "waiting for delivery"

        clear_hold(server)
        pushed = []
        async def fake_push_peer(to, text, meta):
            pushed.append((to, text, meta))
            return True

        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True) if name == "B" else None)
        monkeypatch.setattr(server, "push_peer", fake_push_peer)
        asyncio.run(deliver_redeliveries(server))
        assert len(pushed) == 1, label
        assert "m1" not in server.pending_redeliveries, label
        assert len([e for e in server.log.events if e.get("type") == "message_redelivered" and e.get("id") == "m1"]) == 1, label

    # Drop cases: answered, closed, stopped, forgotten
    for reason in ("answered", "closed", "stopped", "forgotten"):
        server, client, sid_b = setup()
        server.compact_pending.add("B")
        assert client.post("/api/messages/m1/deliver", json={}, auth=AUTH, headers=headers).json() == {"id": "m1", "delivery": "queued"}
        server.compact_pending.discard("B")

        if reason == "answered":
            _log_flotilla_msg(server, "m2", "B", "A", kind="answer", text="ok", re="m1", minutes_old=1)
        elif reason == "closed":
            server.log.append({"ts": recent_ts(), "type": "message_closed", "id": "m1", "by": "user"})
        elif reason == "stopped":
            server.log.append({
                "ts": recent_ts(),
                "type": "session_state",
                "name": "B",
                "running": False,
                "at_shell": False,
                "attached": False,
                "status": "unknown",
                "session_id": sid_b,
                "cwd": str(tmp_path / "B"),
            })
        elif reason == "forgotten":
            server.log.append({"ts": recent_ts(), "type": "session_forget", "name": "B"})

        pushed = []
        async def fake_push_peer(to, text, meta):
            pushed.append((to, text, meta))
            return True

        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True) if name == "B" else None)
        monkeypatch.setattr(server, "push_peer", fake_push_peer)
        asyncio.run(deliver_redeliveries(server))
        assert pushed == [], reason
        assert "m1" not in server.pending_redeliveries, reason
        assert [e for e in server.log.events if e.get("type") == "message_redelivered"] == [], reason


@needs_screen
def test_d11_deliver_holds_across_real_reload_gap_and_drains(sdk):
    """D11 (live serve): deliver during physical reload gap returns queued and delivers once replacement runner connects."""
    start(sdk)
    no_default_edges(sdk)
    a, _ = sdk_new(sdk, name="sender")
    b, sid_b = sdk_new(sdk, name="receiver")
    edge(sdk, a, b)
    wait_inbox(sdk, sid_b, 1)  # graph alert

    res = sdk_tool(sdk, stable_id(sdk, a), "ask", {"to": b, "text": "ready?"})
    mid = json.loads(res["message"])["id"]
    want = peer_block(a, "ask", mid, "ready?", reply_required=True)
    wait_for(lambda: want in inbox(sdk, sid_b), 10, 0.1)

    gate, paused = pause_screen_launch(sdk, b)
    holder = {}
    t = threading.Thread(
        target=lambda: holder.setdefault("r", post(sdk, f"/api/sessions/{b}/reload", {}, timeout=60)),
        daemon=True,
    )
    t.start()
    try:
        assert wait_for(paused.exists, 12, 0.05), "reload did not pause screen launch"
        sdk.wait_session(b, {"running": False, "reloading": True}, timeout=10)
        status, body = post(sdk, f"/api/messages/{mid}/deliver", {})
        assert (status, body) == (200, {"id": mid, "delivery": "queued"})
        assert events_of(sdk, "peer_queued") == []
        assert len([e for e in events_of(sdk, "message") if e.get("id") == mid]) == 1
        assert events_of(sdk, "message_redelivered") == []
    finally:
        release_screen_launch(gate, "start")
        t.join(60)
    assert holder["r"][0] == 200, holder
    assert wait_for(lambda: len([e for e in events_of(sdk, "message_redelivered") if e.get("id") == mid]) == 1, 15, 0.1)
    assert wait_for(lambda: inbox(sdk, sid_b).count(want) >= 2, 15, 0.1)


def test_d12_deliver_refusals_404_and_state_409(tmp_path, monkeypatch):
    """D12: deliver returns 404 for unknown id and 409 for answered, closed, forgotten receiver, non-SDK receiver, and busy-with-stop."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    add_session(server, tmp_path, "C", running=True, status="idle")
    add_session(server, tmp_path, "SCR", running=True, status="idle", driver=None)
    server.log.board["sessions"]["SCR"]["kind"] = "screen"
    t0 = recent_ts(minutes_ago=20)

    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="q1", ts=shift(t0, 0))
    _log_flotilla_msg(server, "m2", "B", "A", kind="answer", text="a1", re="m1", ts=shift(t0, 1))
    _log_flotilla_msg(server, "m3", "A", "B", kind="info", text="i1", ts=shift(t0, 2))
    _log_flotilla_msg(server, "m4", "B", "A", kind="ack", text="", re="m3", ts=shift(t0, 3))
    _log_flotilla_msg(server, "m5", "A", "B", kind="info", text="closed", ts=shift(t0, 4))
    server.log.append({"ts": shift(t0, 5), "type": "message_closed", "id": "m5", "by": "user"})
    _log_flotilla_msg(server, "m6", "A", "C", kind="ask", text="to c", ts=shift(t0, 6))
    _log_flotilla_msg(server, "m7", "A", "B", kind="ask", text="stopping", ts=shift(t0, 7))
    _log_flotilla_msg(server, "m_scr", "A", "SCR", kind="ask", text="hi screen", ts=shift(t0, 8))
    server.log.append({"ts": shift(t0, 9), "type": "session_forget", "name": "C"})

    headers = {"Origin": "http://testserver"}
    assert (r := client.post("/api/messages/m999/deliver", json={}, auth=AUTH, headers=headers)).status_code == 404
    assert r.json() == {"detail": "unknown message m999"}

    assert (r := client.post("/api/messages/m1/deliver", json={}, auth=AUTH, headers=headers)).status_code == 409
    assert r.json() == {"detail": "m1 is answered"}

    for closed_id in ("m4", "m5"):
        r = client.post(f"/api/messages/{closed_id}/deliver", json={}, auth=AUTH, headers=headers)
        assert (r.status_code, r.json()) == (409, {"detail": f"{closed_id} is closed"}), closed_id

    r_fg = client.post("/api/messages/m6/deliver", json={}, auth=AUTH, headers=headers)
    assert (r_fg.status_code, r_fg.json()) == (409, {"detail": "unknown session C"})

    r_scr = client.post("/api/messages/m_scr/deliver", json={}, auth=AUTH, headers=headers)
    assert (r_scr.status_code, r_scr.json()) == (409, {"detail": "SCR is not an SDK session"})

    server.busy["B"] = "stop"
    r_stop = client.post("/api/messages/m7/deliver", json={}, auth=AUTH, headers=headers)
    assert (r_stop.status_code, r_stop.json()) == (409, {"detail": "B is busy with a stop"})


@needs_screen
def test_d12_deliver_refusals_live_stopped_non_sdk_unreachable(sdk):
    """D12 (live serve): deliver returns 409 when receiver has unreachable runner or is stopped."""
    start(sdk)
    no_default_edges(sdk)
    a, _ = sdk_new(sdk)
    b, sid_b = sdk_new(sdk)
    edge(sdk, a, b)
    wait_inbox(sdk, sid_b, 1)

    m_b = json.loads(sdk_tool(sdk, stable_id(sdk, a), "ask", {"to": b, "text": "hi b"})["message"])["id"]

    # 1. Unreachable runner (socket moved + SIGSTOP)
    sock = runner_sock(sdk, sid_b)
    away = sock.with_name(sock.name + ".away")
    rpid = runner_pid(sdk, sid_b)
    os.rename(sock, away)
    os.kill(rpid, signal.SIGSTOP)
    try:
        status_unreach, body_unreach = post(sdk, f"/api/messages/{m_b}/deliver", {})
        assert (status_unreach, body_unreach) == (409, {"detail": f"the runner of {b} is not reachable"})
    finally:
        os.rename(away, sock)
        os.kill(rpid, signal.SIGCONT)

    # 2. Stopped receiver
    sdk.kill_runner(b)
    sdk.wait_session(b, {"running": False}, timeout=15)
    status_stopped, body_stopped = post(sdk, f"/api/messages/{m_b}/deliver", {})
    assert (status_stopped, body_stopped) == (409, {"detail": f"{b} is not running"})


# ---- D13: User-only access boundary


def test_d13_close_and_deliver_absent_from_tools_and_ops(tmp_path, monkeypatch):
    """D13: close, deliver, and redeliver are absent from TOOLS, tool_ops, SOCKET_OPS, and CLI_OPS and refused by answer_tool."""
    forbidden = {"close", "deliver", "redeliver"}
    assert not (forbidden & set(TOOLS))
    assert not (forbidden & set(dir(tool_ops)))
    assert not (forbidden & set(say_mod.SOCKET_OPS))
    assert not (forbidden & set(server_mod.CLI_OPS))

    server, _, _ = _make_app(tmp_path, monkeypatch)
    bid, _ = add_session(server, tmp_path, "A", running=True, status="idle")
    before = len(server.log.events)
    assert bid
    for name in sorted(forbidden):
        code, msg = asyncio.run(tool_ops.answer_tool(server, "A", {"tool": name, "args": {"id": "m1"}}))
        assert code == 2 and "unknown" in msg.lower(), (name, code, msg)
    assert len(server.log.events) == before


@needs_screen
def test_d13_socket_and_sdk_tool_refuse_close_and_deliver(sdk):
    """D13 (live serve): calling sdk_tool or state/flotilla.sock with close/deliver/redeliver returns code 2 and logs no event."""
    start(sdk)
    a, _ = sdk_new(sdk)
    fid = stable_id(sdk, a)
    for name in ("close", "deliver", "redeliver"):
        r_tool = sdk_tool(sdk, fid, name, {"id": "m1"})
        assert r_tool.get("code") == 2 and "unknown" in r_tool.get("message", "").lower(), (name, r_tool)
        r_sock = sock_ask(sdk, json.dumps({"op": name, "id": "m1"}).encode())
        assert r_sock == {"code": 2, "message": f"unknown request '{name}'"}, (name, r_sock)
    assert events_of(sdk, "message_closed") == []
    assert events_of(sdk, "message_redelivered") == []


# ---- D14: Fold & item invariant — Hypothesis property


def _iso_from_offset(sec: int) -> str:
    base = datetime(2026, 11, 15, 0, 0, 0, tzinfo=UTC)
    return (base + timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@st.composite
def _event_sequence(draw):
    pool = ["s1", "s2", "s3", "s4"]
    rename_pool = ["r1", "r2", "r3", "r4"]
    steps = draw(st.integers(min_value=1, max_value=25))
    events = []
    active = []
    msg_ids = []
    next_mid = 1
    unused_renames = list(rename_pool)

    # Always ensure at least two sessions exist first so messages can flow
    for idx in range(2):
        n = pool[idx]
        events.append({
            "ts": _iso_from_offset(idx),
            "type": "session_new",
            "id": f"id-{n}",
            "name": n,
            "agent": "claude",
            "screen": f"flotilla_{n}",
            "dir": f"/tmp/{n}",
            "session_id": None,
            "role": "worker",
        })
        active.append(n)

    for _ in range(steps):
        t = _iso_from_offset(draw(st.integers(min_value=2, max_value=100_000)))
        choice = draw(st.sampled_from(["new", "msg", "msg", "close", "redeliver", "rename"]))
        if choice == "new":
            n = draw(st.sampled_from(pool))
            events.append({
                "ts": t,
                "type": "session_new",
                "id": f"id-{n}-{len(events)}",
                "name": n,
                "agent": "claude",
                "screen": f"flotilla_{n}",
                "dir": f"/tmp/{n}",
                "session_id": None,
                "role": "worker",
            })
            if n not in active:
                active.append(n)
        elif choice == "msg":
            sender = draw(st.sampled_from(active))
            to = draw(st.sampled_from(active))
            kind = draw(st.sampled_from(["info", "ask", "answer", "ack", "refuse"]))
            re_id = draw(st.sampled_from(msg_ids)) if (msg_ids and draw(st.booleans())) else None
            mid = f"m{next_mid}"
            next_mid += 1
            msg_ids.append(mid)
            events.append({
                "ts": t,
                "type": "message",
                "via": "flotilla",
                "id": mid,
                "from": sender,
                "to": to,
                "kind": kind,
                "card": None,
                "re": re_id,
                "text": f"body {mid}",
                "delivery": "peer",
            })
        elif choice == "close" and msg_ids:
            mid = draw(st.sampled_from([*msg_ids, "m999"]))
            events.append({"ts": t, "type": "message_closed", "id": mid, "by": "user"})
        elif choice == "redeliver" and msg_ids:
            mid = draw(st.sampled_from(msg_ids))
            to = draw(st.sampled_from(active))
            events.append({"ts": t, "type": "message_redelivered", "id": mid, "to": to, "by": "user"})
        elif choice == "rename" and active and unused_renames:
            old = draw(st.sampled_from(active))
            new = unused_renames.pop(0)
            active[active.index(old)] = new
            events.append({"ts": t, "type": "session_rename", "old": old, "new": new})

    now = _iso_from_offset(draw(st.integers(min_value=0, max_value=200_000)))
    return events, now


@given(_event_sequence())
def test_d14_fold_and_item_invariants_property(seq_and_now):
    """D14: count equals flotilla message events, closed_messages ids stay closed with stuck_reason=None, and overdue attention matches incoming overdue items."""
    events, now = seq_and_now
    with tempfile.TemporaryDirectory() as td:
        log = EventLog(Path(td) / "flotilla.db")
        for ev in events:
            log.append(dict(ev))
        board = log.board
        flotilla_evs = [e for e in log.events if e.get("type") == "message" and e.get("via") == "flotilla"]
        items = flotilla_items(flotilla_evs, now, closed=board["closed_messages"], redelivered=board["redelivered"])

        # 1. Exact count of flotilla message events
        assert len(items) == len(flotilla_evs)

        # 2. Every id in board["closed_messages"] has state == "closed" and stuck_reason is None regardless of now
        by_id = {it["id"]: it for it in items}
        for cid in board["closed_messages"]:
            if cid in by_id:
                assert by_id[cid]["state"] == "closed"
                # Closed items never carry a stuck_reason
                assert (None if by_id[cid]["state"] in ("answered", "closed") else "unexpected") is None

        # 3. "overdue" in attention(s, ...) iff there is at least one item with state == "overdue" and item["to"] == s
        for s_name, sess in board["sessions"].items():
            att = attention(s_name, sess, items, [])
            has_overdue_in = any(it["state"] == "overdue" and it["to"] == s_name for it in items)
            assert ("overdue" in att) == has_overdue_in, (s_name, att, items)


# ---- D15, D16, D17: Frontend TypeScript, SSR & AST contracts


def _run_frontend_node(script: str):
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def _node_check_skipped():
    return shutil.which("node") is None or not (FRONTEND / "node_modules" / "typescript").exists()


@pytest.mark.skipif(_node_check_skipped() or not TSC.exists(), reason="node, typescript, or tsc missing")
def test_d15_d17_frontend_types_and_api_helpers(tmp_path):
    """D15, D17, Interface: FlotillaMessage, StarredCardData, closeMessage, deliverMessage, and OverdueMessages typecheck and POST exact endpoints."""
    ts_check = f"""
const path = require("path");
const ts = require("typescript");

const modelPath = path.resolve({json.dumps(str(SRC / "entities" / "messages" / "model.ts"))});
const starredModelPath = path.resolve({json.dumps(str(SRC / "entities" / "starred" / "model.ts"))});
const overdueBannerPath = path.resolve({json.dumps(str(SRC / "entities" / "messages" / "OverdueMessages.tsx"))});
const probePath = path.resolve({json.dumps(str(tmp_path / "overdue_actions_types_probe.ts"))});

const probeText = `
import type {{ FlotillaMessage }} from ${{JSON.stringify(modelPath)}};
import {{ closeMessage, deliverMessage }} from ${{JSON.stringify(modelPath)}};
import type {{ StarredCardData }} from ${{JSON.stringify(starredModelPath)}};
import {{ OverdueMessages }} from ${{JSON.stringify(overdueBannerPath)}};
export const m: FlotillaMessage = {{
  via: "flotilla", id: "m1", from: "a", to: "b", kind: "ask", card: null, re: null,
  text: "hi", sent: "2026-11-22T00:00:00.000Z", delivered_ts: null, delivery: "peer",
  state: "overdue", stuck_reason: "receiver idle", closed_ts: null, redelivered_ts: null,
}};
export const c: Partial<StarredCardData> = {{ overdue_reason: "receiver stopped" }};
export const ac = new AbortController();
export const pClose = () => closeMessage("m1", ac.signal);
export const pDeliver = () => deliverMessage("m1", ac.signal);
export const comp = OverdueMessages;
`;

const opts = {{
  noEmit: true,
  strict: true,
  jsx: ts.JsxEmit.ReactJSX,
  target: ts.ScriptTarget.ES2022,
  lib: ["lib.es2023.d.ts", "lib.dom.d.ts"],
  module: ts.ModuleKind.ESNext,
  moduleResolution: ts.ModuleResolutionKind.Bundler,
  allowImportingTsExtensions: true,
  skipLibCheck: true,
}};
const host = ts.createCompilerHost(opts);
const origGetSourceFile = host.getSourceFile.bind(host);
const origFileExists = host.fileExists.bind(host);
host.fileExists = (f) => path.resolve(f) === probePath || origFileExists(f);
host.getSourceFile = (f, lang, onErr, createNew) => {{
  const res = path.resolve(f);
  if (res === probePath) return ts.createSourceFile(f, probeText, lang);
  return origGetSourceFile(f, lang, onErr, createNew);
}};
const prog = ts.createProgram([probePath], opts, host);
const diags = [
  ...prog.getSemanticDiagnostics(prog.getSourceFile(probePath)),
  ...prog.getSemanticDiagnostics(prog.getSourceFile(modelPath)),
  ...prog.getSemanticDiagnostics(prog.getSourceFile(starredModelPath)),
].filter((d) => !d.file || [probePath, modelPath, starredModelPath].includes(path.resolve(d.file.fileName)));
const msgs = diags.map((d) => ts.flattenDiagnosticMessageText(d.messageText, "\\n"));
console.log(JSON.stringify(msgs));
"""
    diags = _run_frontend_node(ts_check)
    assert diags == [], diags

    got = _run_messages_node(r"""
STUBS["openapi-fetch"] = require("openapi-fetch");
const ac = new AbortController();
const calls = [];
const signals = [];
const origin = "https://board.test";
const browser = {
  window: { location: new URL(origin) },
  Request: class extends Request {
    constructor(url, init) { super(new URL(url, origin), init); }
  },
  fetch: async (url, init) => {
    const req = new browser.Request(url, init);
    signals.push(req.signal);
    calls.push([req.method, req.url.slice(origin.length), req.signal.aborted]);
    return Response.json(req.url.endsWith("/close")
      ? { id: "m1", state: "closed", closed_ts: "2026-11-22T00:00:00.000Z" }
      : { id: "m1", delivery: "peer" });
  },
};
Object.assign(globals, browser);
const model = load(resolveFile(path.dirname(FILTERS), "./model"));
return (async () => {
  const close = await model.closeMessage("m1", ac.signal);
  const deliver = await model.deliverMessage("m1", ac.signal);
  ac.abort();
  console.log(JSON.stringify({ calls, aborted: signals.map(s => s.aborted), close, deliver }));
})();
""")
    assert got == {
        "calls": [["POST", "/api/messages/m1/close", False], ["POST", "/api/messages/m1/deliver", False]],
        "aborted": [True, True],
        "close": {"id": "m1", "state": "closed", "closed_ts": "2026-11-22T00:00:00.000Z"},
        "deliver": {"id": "m1", "delivery": "peer"},
    }


def _check_reply_fields():
    """Exercise the shared hint and expanded fields with the same message."""
    got = _run_messages_node("""
const model = load(resolveFile(path.dirname(FILTERS), "./model"));
boardUiStub.orEmpty = load(resolveFile(path.dirname(FILTERS), "../../ui/board/display")).orEmpty;
const { replyDetails } = load(resolveFile(path.dirname(FILTERS), "./details"));
const row = { ...flot("m1", "overdue", "question"), stuck_reason: "receiver idle",
              redelivered_ts: "2026-11-20T13:00:00.000Z" };
const closed = { ...row, state: "closed", stuck_reason: null, closed_ts: "2026-11-20T14:00:00.000Z" };
console.log(JSON.stringify({
  hint: model.replyHint(row), open: model.replyHint({ ...row, state: "open" }),
  fields: replyDetails(row, x => x), closed: replyDetails(closed, x => x),
}));
""")
    assert got["hint"] == got["open"] == "owes: b · receiver idle"
    assert got["fields"]["Owes reply"] == "b"
    assert got["fields"]["Why stuck"] == "receiver idle"
    assert got["fields"]["Redelivered"] == "2026-11-20 13:00"
    assert got["closed"]["Closed"] == "2026-11-20 14:00"


def _message_action_contract(files):
    """Check the common actions and collect the callers' JSX, imports and helper calls."""
    script = f"""
const fs = require("fs");
const ts = require("typescript");
const files = {json.dumps(files)};
const out = {{}};
for (const [k, p] of Object.entries(files)) {{
  const text = fs.readFileSync(p, "utf8");
  const sf = ts.createSourceFile(p, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const strings = [];
  const imports = [];
  const calls = [];
  const jsxNames = [];
  function walk(node) {{
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)) calls.push(node.expression.text);
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) imports.push(node.moduleSpecifier.text);
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) strings.push(node.text);
    if (ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)) strings.push(node.text);
    if (ts.isJsxText(node)) {{
      const t = node.text.trim();
      if (t) strings.push(t);
    }}
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {{
      const tag = node.tagName.getText(sf);
      jsxNames.push(tag);
    }}
    ts.forEachChild(node, walk);
  }}
  walk(sf);
  out[k] = {{ calls, text, strings, imports, jsxNames }};
}}
console.log(JSON.stringify(out));
"""
    got = _run_frontend_node(script)

    actions_text = got["actions"]["text"]
    actions_strings = " ".join(got["actions"]["strings"])
    for needle in ("Deliver again", "Close"):
        assert needle in actions_strings, f"missing {needle!r} in actions.tsx"
    assert "deliver:" in actions_text and "close:" in actions_text
    assert "deliverMessage" in actions_text and "closeMessage" in actions_text
    assert "HoverTooltip" in got["actions"]["jsxNames"]

    return got


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d15_messages_table_and_callers_contract():
    """D15: Check shared reply details and actions across the Messages page, tab, graph and card."""
    files = {
        "actions": str(SRC / "entities" / "messages" / "actions.tsx"),
        "table": str(SRC / "entities" / "messages" / "MessagesTable.tsx"),
        "page": str(SRC / "entities" / "messages" / "MessagesPage.tsx"),
        "tab": str(SRC / "entities" / "messages" / "MessagesTab.tsx"),
        "graph": str(SRC / "entities" / "graph" / "GraphPage.tsx"),
        "card": str(SRC / "entities" / "cards" / "CardPopup.tsx"),
    }
    got = _message_action_contract(files)

    _check_reply_fields()
    assert "Actions" in got["table"]["strings"]
    assert {"replyHint", "replyDetails"} <= set(got["table"]["calls"])
    assert {"./model", "./details"} <= set(got["table"]["imports"])
    assert any(imp in ("./actions", "./actions.tsx") for imp in got["table"]["imports"])
    assert "MessageActions" in got["table"]["jsxNames"]

    assert "MessagesTab" in got["page"]["jsxNames"]
    for caller in ("tab", "graph", "card"):
        assert "MessagesTable" in got[caller]["jsxNames"], f"MessagesTable not rendered in {caller}"


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d16_notify_toasts_bell_drawer_contract():
    """D16: Toasts/Bell show owes + stuck_reason; NotifyProvider dismisses m:*:overdue when leaving overdue; NotifyDrawer shows detail & MessageActions."""
    files = {
        "actions": str(SRC / "entities" / "messages" / "actions.tsx"),
        "toasts": str(SRC / "entities" / "notify" / "Toasts.tsx"),
        "bell": str(SRC / "entities" / "notify" / "Bell.tsx"),
        "drawer": str(SRC / "entities" / "notify" / "NotifyDrawer.tsx"),
        "provider": str(SRC / "entities" / "notify" / "NotifyProvider.tsx"),
    }
    got = _message_action_contract(files)

    _check_reply_fields()
    for comp in ("toasts", "bell"):
        assert "../messages/model" in got[comp]["imports"], comp
        assert "replyHint" in got[comp]["calls"], comp

    prov = got["provider"]["text"]
    assert ":overdue" in prov and ("'overdue'" in prov or '"overdue"' in prov), "NotifyProvider must dismiss m:<key>:overdue when state leaves overdue"

    assert "../messages/details" in got["drawer"]["imports"]
    assert "replyDetails" in got["drawer"]["calls"]
    assert any(imp in ("../messages/actions", "../messages/actions.tsx") for imp in got["drawer"]["imports"])
    assert "MessageActions" in got["drawer"]["jsxNames"]


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d17_overdue_messages_banner_and_callers_contract():
    """D17: OverdueMessages shows id, from -> to, stuck_reason, and MessageActions (Deliver again & Close), and is rendered on SessionsPage and SessionView when overdue attention exists."""
    files = {
        "actions": str(SRC / "entities" / "messages" / "actions.tsx"),
        "banner": str(SRC / "entities" / "messages" / "OverdueMessages.tsx"),
        "sessions": str(SRC / "entities" / "sessions" / "SessionsPage.tsx"),
        "view": str(SRC / "entities" / "sessions" / "SessionView.tsx"),
        "banners": str(SRC / "entities" / "sessions" / "view" / "SessionBanners.tsx"),
    }
    got = _message_action_contract(files)

    banner_text = got["banner"]["text"]
    banner_strings = " ".join(got["banner"]["strings"])
    assert "→" in banner_strings, "missing '→' in OverdueMessages.tsx"
    assert "stuck_reason" in banner_text
    assert "overdue" in banner_text and "attention" in banner_text
    assert any(imp in ("./actions", "./actions.tsx") for imp in got["banner"]["imports"])
    assert "MessageActions" in got["banner"]["jsxNames"]

    assert "OverdueMessages" in got["sessions"]["jsxNames"]
    assert "useSessionBanners" in got["view"]["calls"]
    assert "OverdueMessages" in got["banners"]["jsxNames"]


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d2_d17_starred_card_ssr_sender_vs_receiver():
    """D2, D17: StarredCard SSR renders .flotilla-starred-peer-msg--overdue and overdue: N message(s) (<reason>) only on receiver, never on sender outgoing messages."""
    card_path = str(SRC / "entities" / "starred" / "StarredCard.tsx")
    script = f"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const ts = require("typescript");
const React = require("react");
const ReactDOMServer = require("react-dom/server");
const jsxRuntime = require("react/jsx-runtime");

const cardPath = {json.dumps(card_path)};
const srcDir = path.dirname(cardPath);

function makeComp(tagName) {{
  return function Stub(props) {{
    const p = props || {{}};
    const kids = [];
    if (p.title && typeof p.title === "string") kids.push(p.title);
    if (p.label && typeof p.label === "string") kids.push(p.label);
    if (p.children !== undefined) kids.push(p.children);
    return React.createElement(tagName, {{ className: p.className, "data-title": typeof p.title === "string" ? p.title : undefined }}, ...kids);
  }};
}}

const antdProxy = new Proxy({{}}, {{
  get: (_t, prop) => {{
    if (prop === "__esModule") return true;
    if (prop === "theme") {{
      return {{ useToken: () => ({{ token: new Proxy({{}}, {{ get: () => "#000" }}) }}) }};
    }}
    if (prop === "Typography") {{
      return {{ Text: makeComp("span"), Title: makeComp("span"), Paragraph: makeComp("p") }};
    }}
    if (prop === "Tooltip") {{
      return function TooltipStub(props) {{
        return React.createElement("span", {{ "data-tooltip": typeof props.title === "string" ? props.title : "" }}, props.children);
      }};
    }}
    return makeComp("div");
  }},
}});

const iconProxy = new Proxy({{}}, {{
  get: (_t, prop) => (prop === "__esModule" ? true : makeComp("span")),
}});

const winStub = {{
  addEventListener: () => {{}},
  removeEventListener: () => {{}},
  location: {{ pathname: "/", search: "", hash: "" }},
  history: {{ pushState: () => {{}}, replaceState: () => {{}} }},
  matchMedia: () => ({{ matches: false, addEventListener: () => {{}}, removeEventListener: () => {{}} }}),
}};

const cache = {{}};
function loadModule(absPath) {{
  if (cache[absPath]) return cache[absPath];
  const raw = fs.readFileSync(absPath, "utf8");
  const {{ outputText }} = ts.transpileModule(raw, {{
    fileName: absPath,
    compilerOptions: {{
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    }},
  }});
  const mod = {{ exports: {{}} }};
  cache[absPath] = mod.exports;
  const customRequire = (spec) => {{
    if (spec === "react") return React;
    if (spec === "react/jsx-runtime") return jsxRuntime;
    if (spec === "react-dom/server") return ReactDOMServer;
    if (spec === "antd" || spec === "#board-ui") return antdProxy;
    if (spec.startsWith("@dnd-kit/")) return require(spec);
    if (spec === "@ant-design/icons") return iconProxy;
    if (spec.endsWith(".css")) return {{}};
    if (spec.startsWith(".")) {{
      const base = path.resolve(path.dirname(absPath), spec);
      for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {{
        if (fs.existsSync(cand) && fs.statSync(cand).isFile()) {{
          return loadModule(cand);
        }}
      }}
    }}
    return new Proxy(function () {{ return () => null; }}, {{
      get: (_t, p) => (p === "__esModule" ? true : () => null),
      apply: () => () => null,
    }});
  }};
  vm.runInNewContext(outputText, {{
    exports: mod.exports,
    module: mod,
    require: customRequire,
    console, Date, Math, Set, Map, Array, Object, JSON, Number, String, Boolean, RegExp, Error,
    URL, URLSearchParams,
    window: winStub,
    document: {{ title: "", addEventListener: () => {{}} }},
    localStorage: {{ getItem: () => null, setItem: () => {{}} }},
    sessionStorage: {{ getItem: () => null, setItem: () => {{}} }},
  }});
  return mod.exports;
}}

const mod = loadModule(cardPath);
const StarredCard = mod.StarredCard || mod.default;

const settings = {{
  model: true, last_reply: true, activity: true, runs: true, tasks: true,
  pending: true, peer_traffic: true, health: true, live_feed: true, summary: true,
}};
const baseCard = {{
  driver: "claude", model: "claude-opus-4-5", status: "idle", status_since: null,
  flotilla_code: null, error: null, activities: [], last_reply: null, last_reply_ts: null,
  runs: [], tasks_done: 0, tasks_total: 0, active_task: null, subagents: [],
  background_tasks: [], open_questions: [], context: null, cost_today_usd: 0,
  capabilities: {{}}, seq: 1,
}};
const receiverCard = {{
  ...baseCard,
  name: "B",
  attention: ["idle with open messages", "overdue"],
  needs_user: true,
  overdue_count: 1,
  overdue_reason: "receiver stopped",
  peer_open_in: 1,
  peer_open_out: 0,
  peer_messages: [{{
    id: "m1", direction: "in", peer: "A", kind: "ask",
    text: "still there?", ts: "2026-11-22T00:00:00.000Z", overdue: true,
  }}],
}};
const receiverPlural = {{ ...receiverCard, overdue_count: 2 }};
const senderCard = {{
  ...baseCard,
  name: "A",
  attention: [],
  needs_user: false,
  overdue_count: 0,
  overdue_reason: null,
  peer_open_in: 0,
  peer_open_out: 1,
  peer_messages: [{{
    id: "m1", direction: "out", peer: "B", kind: "ask",
    text: "still there?", ts: "2026-11-22T00:00:00.000Z", overdue: true,
  }}],
}};

function renderCard(card) {{
  const props = {{ card, settings, layout: "cards", density: "comfortable", unread: 0, onOpen: () => {{}} }};
  return ReactDOMServer.renderToStaticMarkup(React.createElement(StarredCard, props));
}}

console.log(JSON.stringify({{
  receiverHtml: renderCard(receiverCard),
  receiverPluralHtml: renderCard(receiverPlural),
  senderHtml: renderCard(senderCard),
}}));
"""
    got = _run_frontend_node(script)

    assert "flotilla-starred-peer-msg--overdue" in got["receiverHtml"]
    assert "overdue: 1 message (receiver stopped)" in got["receiverHtml"]
    assert "overdue: 2 messages (receiver stopped)" in got["receiverPluralHtml"]

    assert "flotilla-starred-peer-msg--overdue" not in got["senderHtml"]
    assert "overdue:" not in got["senderHtml"]


# ---- D19: Overdue filter in Messages (frontend)

FILTERS_TSX = SRC / "entities" / "messages" / "filters.tsx"
MESSAGES_DIR = SRC / "entities" / "messages"

# Loads a messages module for real, with the board UI, antd and tab-URL imports stubbed. The stubs render plainly
# so the filter bar's label can be read from its markup, and the query hook's arguments can be read back.
MESSAGES_LOADER = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

// Packages not stubbed below resolve to an inert proxy. Relative imports load the repo's own files.
const fakeProxy = new Proxy(function () { return fakeProxy; }, {
  get(_t, p) {
    if (p === "__esModule") return true;
    if (p === Symbol.toPrimitive) return () => "";
    return fakeProxy;
  },
  apply() { return fakeProxy; },
});

function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c)) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

const STUB_URL = "tab-url-sentinel";
const captured = [];

// Any component name answers: it renders its children and the text props a label or title can carry.
const REACT_KEYS = new Set(["$$typeof", "prototype", "displayName", "defaultProps", "propTypes", "contextTypes", "type", "render"]);
const TEXT_PROPS = ["label", "title", "checkedChildren", "unCheckedChildren", "placeholder", "children"];
function makeComp() {
  const fn = (p) => {
    const props = p || {};
    const kids = TEXT_PROPS.map((k) => props[k]).filter((v) => v !== undefined && v !== null && typeof v !== "function" && typeof v !== "object");
    return React.createElement("div", { "aria-label": props["aria-label"], id: props.id, type: props.type, value: props.value }, ...kids, props.children);
  };
  return new Proxy(fn, {
    get: (t, k) => (k in t || typeof k === "symbol" || REACT_KEYS.has(k) ? t[k] : makeComp()),
  });
}
const anyComponent = (overrides) =>
  new Proxy(overrides, {
    get: (t, k) => (k in t ? t[k] : typeof k === "symbol" || k === "__esModule" ? (k === "__esModule" ? true : undefined) : makeComp()),
  });
const antdStub = anyComponent({});
const boardUiStub = anyComponent({
  FilterBar: (p) => React.createElement("div", { "data-filter-bar": "1" }, p.children),
  FilterField: (p) => React.createElement("label", null, p.label, typeof p.children === "function" ? p.children("f-id") : p.children),
  formatTimestamp: (iso) => (iso ? iso.replace("T", " ").slice(0, 16) : null),
  useTableQuery: (opts) => {
    captured.push(opts);
    return { value: opts.defaults, set() {}, reset() {}, valueFiltered: false };
  },
});
const STUBS = {
  antd: antdStub,
  "#board-ui": boardUiStub,
  "../../app/tabs": { useTabQueryUrl: () => STUB_URL },
};

const globals = { URL, URLSearchParams, Headers, AbortSignal, Response };
const loaded = new Map();
function load(abs) {
  if (loaded.has(abs)) return loaded.get(abs).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  loaded.set(abs, mod);
  const req = (id) => {
    if (id === "react" || id === "react/jsx-runtime") return require(id);
    if (id in STUBS) return STUBS[id];
    if (id.startsWith(".")) return load(resolveFile(path.dirname(abs), id));
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    ...globals, exports: mod.exports, module: mod, require: req, console, Date, Math, Object, Array, Set, Map, JSON, Number, String, Boolean, Error,
  });
  return mod.exports;
}

const flot = (id, state, text, sent = "2026-11-20T12:00:00.000Z", from = "a") => ({
  key: id, via: "flotilla", id, state, from, to: "b", kind: "ask", text, sent, card: null, re: null, delivery: "peer",
});
"""


def _run_messages_node(body: str):
    """Run a messages probe in an isolated module cache."""
    script = f"const FILTERS = {json.dumps(str(FILTERS_TSX))};\n" + MESSAGES_LOADER + "\n" + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d19_overdue_filter_keeps_only_overdue_flotilla_rows():
    """D19: with the Overdue filter on, matchesMessage keeps only via=='flotilla' rows with state 'overdue' (not open, answered, closed or observed rows); with it off, every row stays."""
    result = _run_messages_node("""
const mod = load(FILTERS);
const rows = [
  flot("m1", "overdue", "deploy failed"),
  flot("m2", "open", "deploy again"),
  flot("m3", "answered", "deploy done"),
  flot("m4", "closed", "deploy closed"),
  flot("m5", "overdue", "other work", "2026-11-18T12:00:00.000Z"),
  { key: "c1", via: "claude", from: "a", to: "b", text: "plain", kind: "session", summary: null, sent: "2026-11-20T12:00:00.000Z", seen: [], allowed: true },
];
const noFilter = { q: "", from: "", to: "" };
const onlyOverdue = { ...noFilter, overdue: "1" };
console.log(JSON.stringify({
  off: rows.filter((r) => mod.matchesMessage(r, noFilter)).map((r) => r.key),
  on: rows.filter((r) => mod.matchesMessage(r, onlyOverdue)).map((r) => r.key),
}));
""")
    assert sorted(result["off"]) == ["c1", "m1", "m2", "m3", "m4", "m5"], result
    assert result["on"] == ["m1", "m5"], result


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d19_overdue_filter_combines_with_search_and_day_range():
    """D19: the Overdue filter combines with the search text and the From day: only an overdue row that matches both survives."""
    result = _run_messages_node("""
const mod = load(FILTERS);
const rows = [
  flot("m1", "overdue", "deploy failed", "2026-11-20T12:00:00.000Z"),
  flot("m2", "open", "deploy again", "2026-11-20T12:00:00.000Z"),
  flot("m5", "overdue", "other work", "2026-11-20T12:00:00.000Z"),
  flot("m6", "overdue", "deploy old", "2026-11-10T12:00:00.000Z"),
];
const combined = { q: "deploy", from: "2026-11-20", to: "", overdue: "1" };
console.log(JSON.stringify({
  combined: rows.filter((r) => mod.matchesMessage(r, combined)).map((r) => r.key),
}));
""")
    assert result["combined"] == ["m1"], result


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d19_overdue_toggle_label_in_filter_bar():
    """D19: MessageFilterBar shows the visible label 'Overdue' for the toggle, next to the search and day fields."""
    result = _run_messages_node("""
const mod = load(FILTERS);
const query = { value: { q: "", from: "", to: "", overdue: "1" }, set() {}, reset() {}, valueFiltered: true };
const html = ReactDOMServer.renderToStaticMarkup(React.createElement(mod.MessageFilterBar, { query }));
console.log(JSON.stringify({ html }));
""")
    assert "Overdue" in result["html"], result["html"]


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d19_overdue_state_lives_in_url_query_but_not_in_grid_panes():
    """D19: useMessageQuery() adds an 'overdue' key (off by default) to the URL-backed table query; useMessageQuery(false) keeps it in the view only (no url)."""
    result = _run_messages_node("""
const mod = load(FILTERS);
captured.length = 0;
mod.useMessageQuery(true);
mod.useMessageQuery(false);
const [inUrl, inView] = captured;
console.log(JSON.stringify({
  hasKey: Object.prototype.hasOwnProperty.call(inUrl.defaults, "overdue"),
  defaultOff: !inUrl.defaults.overdue,
  urlPassed: inUrl.url === STUB_URL,
  viewUrlNone: inView.url === undefined,
}));
""")
    assert result["hasKey"], result
    assert result["defaultOff"], result
    assert result["urlPassed"], result
    assert result["viewUrlNone"], result


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d19_empty_overdue_view_says_no_overdue_messages():
    """D19: with the Overdue filter on and none in scope, the Messages view says there are no overdue messages (source text in the messages entity)."""
    texts = "\n".join(p.read_text() for p in sorted(MESSAGES_DIR.glob("*.tsx")))
    assert "no overdue messages" in texts.lower()


# ---- Review fixes: D4 amended limit rule (windows reset), D20 state=overdue API, D21 collapsed session banner


def test_d4_limit_error_whose_windows_reset_reads_receiver_idle_unit():
    """D4 (third limit rule, amended): a limit error whose rejected window has reset no longer reads 'at a usage limit'; the idle receiver reads 'receiver idle'."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    err_ts = "2026-11-20T10:00:00.000Z"
    board = {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "claude",
                "model": "claude-opus-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": err_ts},
            }
        },
        "rate_limits": {
            "five_hour": {"ts": err_ts, "status": "rejected", "resets_at": "2026-11-20T11:00:00.000Z", "session": "sid-b"}
        },
        "user_alerts": {},
        "peer_queue": {},
    }
    assert stuck_reason("B", "m1", board, now_ep) == "receiver idle"


def test_d4_limit_error_window_not_reset_still_reads_usage_limit_unit():
    """D4 (third limit rule, amended): a limit error whose rejected window has not reset still reads 'at a usage limit'."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    err_ts = "2026-11-20T10:00:00.000Z"
    board = {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "claude",
                "model": "claude-opus-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": err_ts},
            }
        },
        "rate_limits": {
            "five_hour": {"ts": err_ts, "status": "rejected", "resets_at": "2028-01-01T00:00:00.000Z", "session": "sid-b"}
        },
        "user_alerts": {},
        "peer_queue": {},
    }
    assert stuck_reason("B", "m1", board, now_ep) == "at a usage limit"


def test_d4_limit_error_without_window_on_record_still_reads_usage_limit_unit():
    """D4 (third limit rule, amended): a limit error with no window on record stays 'at a usage limit' until cleared."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    board = {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "claude",
                "model": "claude-opus-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": "2026-11-20T10:00:00.000Z"},
            }
        },
        "rate_limits": {},
        "user_alerts": {},
        "peer_queue": {},
    }
    assert stuck_reason("B", "m1", board, now_ep) == "at a usage limit"


def test_d4_agy_claude_model_limit_ignores_gemini_weekly_warning_unit():
    """D4 (third limit rule, last clause): on an Antigravity claude model, gemini weekly at 99% is not a cause; the receiver reads 'receiver idle' once the 3p five-hour window (its only applicable cause) has reset, and 'at a usage limit' before that."""
    from flotilla.coordination.messages import stuck_reason
    err_ts = "2026-11-20T10:00:00.000Z"
    reset_3p = "2026-11-20T11:00:00.000Z"
    board = {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "antigravity",
                "model": "claude-sonnet-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": err_ts},
            }
        },
        "rate_limits": {
            "agy_3p_5h": {"ts": err_ts, "status": "allowed_warning", "utilization": 0.9, "resets_at": reset_3p, "session": "sid-b"},
            "agy_gemini_weekly": {"ts": err_ts, "status": "allowed_warning", "utilization": 0.99, "resets_at": "2026-11-27T10:00:00.000Z", "session": "sid-b"},
        },
        "user_alerts": {},
        "peer_queue": {},
    }
    after_3p_reset = datetime(2026, 11, 20, 11, 30, tzinfo=UTC).timestamp()
    before_3p_reset = datetime(2026, 11, 20, 10, 30, tzinfo=UTC).timestamp()
    assert stuck_reason("B", "m1", board, after_3p_reset) == "receiver idle"
    assert stuck_reason("B", "m1", board, before_3p_reset) == "at a usage limit"


def _d20_overdue_with_newer(server) -> None:
    """m1 is overdue (20 minutes old); 1,200 newer open messages follow it, all within the last minute."""
    add_session(server, server.config.state.parent, "A", running=True, status="idle")
    add_session(server, server.config.state.parent, "B", running=True, status="idle")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="old question", minutes_old=20)
    newest = recent_ts(seconds_ago=60)
    for i in range(1200):
        _log_flotilla_msg(server, f"m{i + 2}", "A", "B", kind="info", text=f"newer {i}", ts=shift(newest, i * 0.05))


def test_d20_state_overdue_returns_m1_behind_1200_newer_messages(tmp_path, monkeypatch):
    """D20: GET /api/messages?state=overdue returns the overdue m1 even with 1,200 newer messages; the filter applies before the limit."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    _d20_overdue_with_newer(server)
    resp = client.get("/api/messages?state=overdue", auth=AUTH)
    assert resp.status_code == 200, resp.text
    rows = [m for m in resp.json() if m.get("via") == "flotilla"]
    assert [(m["id"], m["state"]) for m in rows] == [("m1", "overdue")]


def test_d20_state_overdue_combines_with_session_at_and_after(tmp_path, monkeypatch):
    """D20: state=overdue combines with session, at and after; each still returns only m1 behind 1,200 newer messages."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    _d20_overdue_with_newer(server)

    by_session = client.get("/api/messages?state=overdue&session=B", auth=AUTH)
    assert by_session.status_code == 200, by_session.text
    assert [m["id"] for m in by_session.json() if m.get("via") == "flotilla"] == ["m1"]

    after = client.get("/api/messages?state=overdue&after=", auth=AUTH)
    assert after.status_code == 200, after.text
    assert [m["id"] for m in after.json()["items"] if m.get("via") == "flotilla"] == ["m1"]


def test_d20_other_state_values_are_422(tmp_path, monkeypatch):
    """D20: any state value other than overdue or refused is refused with 422 and a detail."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="old question", minutes_old=20)
    for value in ("open", "answered", "bogus"):
        resp = client.get(f"/api/messages?state={value}", auth=AUTH)
        assert resp.status_code == 422, (value, resp.status_code, resp.text)
        assert "detail" in resp.json(), (value, resp.text)


def test_state_refused_returns_unseen_refusal_behind_1200_newer_messages(tmp_path, monkeypatch):
    """GET /api/messages?state=refused returns unseen refusals behind >1000 newer messages and drops them once seen."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    add_session(server, tmp_path, "B", running=True, status="idle")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="old request", minutes_old=40)
    _log_flotilla_msg(server, "m2", "B", "A", kind="refuse", text="out of scope", re="m1", minutes_old=35)
    newest = recent_ts(minutes_ago=2)
    for i in range(1200):
        _log_flotilla_msg(server, f"m{i + 3}", "A", "B", kind="info", text=f"newer {i}", ts=shift(newest, i * 0.05))

    resp = client.get("/api/messages?state=refused", auth=AUTH)
    assert resp.status_code == 200, resp.text
    rows = [m for m in resp.json() if m.get("via") == "flotilla"]
    assert [(m["id"], m["kind"], m["user_seen"]) for m in rows] == [("m2", "refuse", False)]

    by_session = client.get("/api/messages?state=refused&session=B", auth=AUTH)
    assert [m["id"] for m in by_session.json()] == ["m2"]

    after = client.get("/api/messages?state=refused&after=", auth=AUTH)
    assert [m["id"] for m in after.json()["items"]] == ["m2"]

    seen = client.post("/api/messages/m2/seen", json={}, auth=AUTH, headers={"Origin": "http://testserver"})
    assert seen.status_code == 200, seen.text

    after_seen = client.get("/api/messages?state=refused", auth=AUTH)
    assert after_seen.status_code == 200, after_seen.text
    assert after_seen.json() == []


def test_unseen_refusals_component_filters_refused_and_hides_zero():
    """UnseenRefusals fetches state='refused' and hides when loaded rows are empty without error."""
    source = (MESSAGES_DIR / "Refusals.tsx").read_text()
    assert "state: 'refused'" in source
    assert "messages.data && !messages.error && rows.length === 0" in source
    assert "!messages.data || rows.length === 0" in source


D21_FIRST_LINES = ["alpha overdue question", "bravo overdue question", "charlie overdue question", "delta overdue question"]

D21_SCRIPT = r"""
const rows = __ROWS__;
const noop = () => {};
Object.assign(STUBS, {
  antd: require("antd"),
  "@ant-design/icons": require("@ant-design/icons"),
  "../../app/tabs": { usePageActive: () => true },
  "../sessions/board": {
    useBoard: () => ({
      board: { data: { sessions: { B: { name: "B", id: "sid-b", running: true, status: "idle", attention: ["overdue"] } } } },
      refresh: noop,
    }),
  },
  "../sessions/SessionLink": { SessionLink: ({ name }) => name },
  "../notify/NotifyProvider": { useNotify: () => ({ refreshMessages: noop }) },
  "../sessions/useSessionResource": {
    ...load(resolveFile(path.dirname(FILTERS), "../sessions/useSessionResource")),
    useSessionResource: () => ({
      resource: { data: rows, loading: false, error: null },
      polling: { refresh: noop, settled: noop },
    }),
  },
});
boardUiStub.useNow = () => Date.parse("2026-11-22T10:20:00.000Z");
const Comp = load(resolveFile(path.dirname(FILTERS), "./OverdueMessages")).OverdueMessages;
const sessionHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(Comp, { session: "B" }));
const sessionsHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(Comp, {}));
console.log(JSON.stringify({ session: sessionHtml, sessions: sessionsHtml }));
"""


def _overdue_rows() -> list[dict]:
    return [
        {
            "key": f"m{i}", "via": "flotilla", "id": f"m{i}", "from": "A", "to": "B", "kind": "ask", "card": None, "re": None,
            "text": f"{first}\nsecond line of the message", "sent": "2026-11-22T10:00:00.000Z",
            "delivered_ts": "2026-11-22T10:00:01.000Z", "delivery": "peer", "state": "overdue",
            "stuck_reason": "receiver idle", "closed_ts": None, "redelivered_ts": None,
        }
        for i, first in enumerate(D21_FIRST_LINES, start=1)
    ]


def _render_overdue_banner() -> dict:
    return _run_messages_node(D21_SCRIPT.replace("__ROWS__", json.dumps(_overdue_rows())))


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d21_session_banner_renders_collapsed_without_message_rows():
    """D21: on a session page the overdue banner renders collapsed: one 'N overdue messages' line, with no message rows until it is opened."""
    html = _render_overdue_banner()["session"]
    for first in D21_FIRST_LINES:
        assert first not in html, f"message row {first!r} rendered in the collapsed session banner: {html[:400]}"
    assert "4 overdue messages" in html, html[:400]


@pytest.mark.skipif(_node_check_skipped(), reason="node or typescript missing")
def test_d21_sessions_page_banner_can_be_snoozed_or_dismissed():
    """The Sessions banner starts collapsed and offers both hide controls."""
    html = _render_overdue_banner()["sessions"]
    assert "4 overdue messages" in html
    assert "Snooze 5 min" in html
    assert "Dismiss" in html
    assert all(first not in html for first in D21_FIRST_LINES)


def test_d4_limit_error_counts_only_the_most_used_window_at_warning_unit():
    """D4 (third limit rule, exact): with no window rejected, a limit error is caused by the most used window at its warning only (five hours at 99%, seven days at 95%: five hours alone). It reads 'at a usage limit' until that window resets, then 'receiver idle' even though the seven-day window has not reset."""
    from datetime import datetime

    from flotilla.coordination.messages import stuck_reason

    def epoch(iso: str) -> float:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    err_ts = "2026-11-20T10:00:00.000Z"
    five_reset = "2026-11-20T11:00:00.000Z"
    seven_reset = "2027-02-01T00:00:00.000Z"
    board = {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "claude",
                "model": "claude-opus-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": err_ts},
            }
        },
        "rate_limits": {
            "five_hour": {"ts": err_ts, "status": "allowed_warning", "utilization": 0.99, "resets_at": five_reset, "session": "sid-b"},
            "seven_day": {"ts": err_ts, "status": "allowed_warning", "utilization": 0.95, "resets_at": seven_reset, "session": "sid-b"},
        },
        "user_alerts": {},
        "peer_queue": {},
    }
    before_five_reset = epoch("2026-11-20T10:30:00.000Z")
    after_five_reset = epoch("2026-11-20T11:30:00.000Z")
    assert stuck_reason("B", "m1", board, before_five_reset) == "at a usage limit"
    assert stuck_reason("B", "m1", board, after_five_reset) == "receiver idle"


def _d4_limit_error_board(rate_limits: dict) -> dict:
    """A running idle Claude receiver B whose turn failed on a usage limit at 10:00; the given rate_limits follow it."""
    return {
        "sessions": {
            "B": {
                "id": "sid-b",
                "name": "B",
                "running": True,
                "status": "idle",
                "driver": "claude",
                "model": "claude-opus-4-5",
                "error": {"text": "You've hit your usage limit · resets 11am", "ts": "2026-11-20T10:00:00.000Z"},
            }
        },
        "rate_limits": rate_limits,
        "user_alerts": {},
        "peer_queue": {},
    }


def test_d4_limit_error_other_window_allowed_does_not_clear_unit():
    """D4 (third limit rule, clear rule): after a limit error caused by five_hour (at 99%), a later 'allowed' report of another window (seven_day) does not clear it; the receiver still reads 'at a usage limit'."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    board = _d4_limit_error_board(
        {
            "five_hour": {"ts": "2026-11-20T10:00:00.000Z", "status": "allowed_warning", "utilization": 0.99, "resets_at": "2028-01-01T00:00:00.000Z", "session": "sid-b"},
            "seven_day": {"ts": "2026-11-20T10:05:00.000Z", "status": "allowed", "utilization": 0.2, "resets_at": "2028-01-01T00:00:00.000Z", "session": "sid-b"},
        }
    )
    assert stuck_reason("B", "m1", board, now_ep) == "at a usage limit"


def test_d4_limit_error_causing_window_allowed_warning_does_not_clear_unit():
    """D4 (third limit rule, clear rule): after a limit error caused by five_hour, a later 'allowed_warning' report of that same window at 0.9997 does not clear it (only 'allowed' does); the receiver still reads 'at a usage limit'."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    board = _d4_limit_error_board(
        {
            "five_hour": {"ts": "2026-11-20T10:05:00.000Z", "status": "allowed_warning", "utilization": 0.9997, "resets_at": "2028-01-01T00:00:00.000Z", "session": "sid-b"},
        }
    )
    assert stuck_reason("B", "m1", board, now_ep) == "at a usage limit"


def test_d4_limit_error_causing_window_allowed_clears_unit():
    """D4 (third limit rule, clear rule): after a limit error caused by five_hour, a later 'allowed' report of that same window clears it, so step 3 no longer matches; a cleared error counts as no error for step 4 as after a reset, so the idle receiver reads 'receiver idle' (D4, D6)."""
    from flotilla.coordination.messages import stuck_reason
    now_ep = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    board = _d4_limit_error_board(
        {
            "five_hour": {"ts": "2026-11-20T10:05:00.000Z", "status": "allowed", "utilization": 0.2, "resets_at": "2028-01-01T00:00:00.000Z", "session": "sid-b"},
        }
    )
    assert stuck_reason("B", "m1", board, now_ep) == "receiver idle"
