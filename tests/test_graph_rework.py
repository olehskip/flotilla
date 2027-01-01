"""Tests for specs/graph-rework.md (G1, G2): GET /api/graph since filtering, open and overdue counts."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from flotilla import R
from night_helpers import flotilla_message, minutes_ago, shift
from test_starred import AUTH, add_session, make_starred_app

ORIGIN_HEADERS = {"Origin": "http://testserver"}


def _make_graph_app(tmp_path: Path, monkeypatch, edges: list[list[str]]):
    """Create an isolated Server + TestClient with thread-safe SQLite and graph.json."""
    server, client, claude_home = make_starred_app(tmp_path, monkeypatch)
    server.log.db.close()
    server.log.db = sqlite3.connect(str(server.config.state / "flotilla.db"), check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    monkeypatch.setattr(R, "settings", server.config)
    (server.config.home / "graph.json").write_text(json.dumps({"edges": edges}))
    return server, client, claude_home


def _observed_message(
    ts: str,
    sender: str,
    to: str,
    text: str = "obs",
    *,
    kind: str = "session",
    seen_in: str | None = None,
    sent: str | None = None,
):
    """Log an observed transcript message event (board D15)."""
    return {
        "ts": ts,
        "type": "message",
        "seen_in": seen_in or sender,
        "direction": "out",
        "from": sender,
        "to": to,
        "kind": kind,
        "summary": None,
        "text": text,
        "sent": sent or ts,
    }


def test_graph_edges_report_open_and_overdue_states(tmp_path, monkeypatch):
    """G2: edges carry open (open+overdue flotilla messages) and overdue (>15m unanswered/unacked); answered, acked, closed, and observed messages do not count as open/overdue, while unacked answers do."""
    server, client, _ = _make_graph_app(tmp_path, monkeypatch, [["a", "b"], ["b", "c"]])
    try:
        add_session(server, tmp_path, "a", running=True, status="idle")
        add_session(server, tmp_path, "b", running=True, status="idle")
        add_session(server, tmp_path, "c", running=True, status="idle")

        t_m5 = minutes_ago(30)
        t_m8 = minutes_ago(29)
        t_m6 = minutes_ago(28)
        t_m9 = minutes_ago(27)
        t_m1 = minutes_ago(25)
        t_m7 = minutes_ago(22)
        t_m2 = minutes_ago(20)
        t_c_a = minutes_ago(19)
        t_c_a_obs = minutes_ago(10)
        t_m3 = minutes_ago(5)
        t_m4 = minutes_ago(4)
        t_a_b_obs = minutes_ago(2)

        for ev in (
            flotilla_message(t_m5, "m5", "a", "b", "ask", "answered ask"),
            flotilla_message(t_m6, "m6", "b", "a", "answer", "here", re="m5"),
            flotilla_message(t_m1, "m1", "a", "b", "ask", "overdue ask"),
            flotilla_message(t_m7, "m7", "a", "b", "ask", "closed ask"),
            flotilla_message(t_m2, "m2", "a", "b", "info", "overdue info"),
            flotilla_message(t_m8, "m8", "b", "c", "info", "acked info"),
            flotilla_message(t_m9, "m9", "c", "b", "ack", "", re="m8"),
            flotilla_message(t_m3, "m3", "a", "b", "ask", "open ask"),
            flotilla_message(t_m4, "m4", "a", "b", "info", "open info"),
            _observed_message(t_a_b_obs, "a", "b", "observed newest"),
            flotilla_message(t_c_a, "m10", "c", "a", "ask", "disallowed overdue"),
            _observed_message(t_c_a_obs, "c", "a", "disallowed observed"),
        ):
            server.log.append(ev)

        close_resp = client.post("/api/messages/m7/close", json={}, auth=AUTH, headers=ORIGIN_HEADERS)
        assert close_resp.status_code == 200, close_resp.text

        resp = client.get("/api/graph", auth=AUTH)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 7,
                "last": t_a_b_obs,
                "open": 4,
                "overdue": 2,
                "allowed": True,
            },
            {
                "from": "b",
                "to": "a",
                "count": 1,
                "last": t_m6,
                "open": 1,
                "overdue": 1,
                "allowed": True,
            },
            {
                "from": "b",
                "to": "c",
                "count": 1,
                "last": t_m8,
                "open": 0,
                "overdue": 0,
                "allowed": True,
            },
            {
                "from": "c",
                "to": "a",
                "count": 2,
                "last": t_c_a_obs,
                "open": 1,
                "overdue": 1,
                "allowed": False,
            },
            {
                "from": "c",
                "to": "b",
                "count": 1,
                "last": t_m9,
                "open": 0,
                "overdue": 0,
                "allowed": True,
            },
        ]
    finally:
        server.log.db.close()


def test_graph_star_pair_marks_edges_allowed_with_new_fields(tmp_path, monkeypatch):
    """G1/G2: a * pair in graph.json marks message edges allowed=True while keeping open and overdue."""
    server, client, _ = _make_graph_app(tmp_path, monkeypatch, [["manager", "*"]])
    try:
        add_session(server, tmp_path, "manager", running=True, status="idle")
        add_session(server, tmp_path, "worker", running=True, status="idle")
        t1 = minutes_ago(5)
        server.log.append(flotilla_message(t1, "m1", "manager", "worker", "ask", "check this"))
        resp = client.get("/api/graph", auth=AUTH)
        assert resp.status_code == 200, resp.text
        assert resp.json()["edges"] == [
            {
                "from": "manager",
                "to": "worker",
                "count": 1,
                "last": t1,
                "open": 1,
                "overdue": 0,
                "allowed": True,
            }
        ]
    finally:
        server.log.db.close()


def test_graph_since_filters_by_sent_epoch_and_boundary(tmp_path, monkeypatch):
    """G2: ?since=<ISO> limits count and last to epoch(sent) >= epoch(since), preserves older open/overdue edges with count=0, and excludes older answered, closed, and observed messages."""
    server, client, _ = _make_graph_app(tmp_path, monkeypatch, [["a", "b"], ["b", "c"]])
    try:
        add_session(server, tmp_path, "a", running=True, status="idle")
        add_session(server, tmp_path, "b", running=True, status="idle")
        add_session(server, tmp_path, "c", running=True, status="idle")

        t_old_ans = minutes_ago(35)
        t_old_ack = minutes_ago(34)
        t_old_closed = minutes_ago(33)
        t_old_obs = minutes_ago(32)
        t0 = minutes_ago(30)
        t_ov_only = minutes_ago(20)
        t1 = minutes_ago(10)
        t2 = minutes_ago(5)
        t3 = minutes_ago(3)
        t3_event = minutes_ago(1)  # event ts is newer than sent; filtering must use sent

        server.log.append(flotilla_message(t_old_ans, "m_ans", "b", "c", "info", "old acked"))
        server.log.append(flotilla_message(t_old_ack, "m_ack", "c", "b", "ack", "", re="m_ans"))
        server.log.append(flotilla_message(t_old_closed, "m_closed", "c", "a", "ask", "old closed"))
        server.log.append(_observed_message(t_old_obs, "c", "a", "old observed"))
        server.log.append(flotilla_message(t0, "m0", "a", "b", "ask", "old overdue"))
        server.log.append(flotilla_message(t_ov_only, "m_ov_only", "a", "c", "ask", "only old overdue"))
        server.log.append(flotilla_message(t1, "m1", "a", "b", "ask", "newer open"))
        server.log.append(flotilla_message(t2, "m2", "b", "a", "info", "reply open"))
        server.log.append(_observed_message(t3_event, "a", "b", "obs", sent=t3))

        close_resp = client.post("/api/messages/m_closed/close", json={}, auth=AUTH, headers=ORIGIN_HEADERS)
        assert close_resp.status_code == 200, close_resp.text

        # Exact boundary since == t1: m1 and obs are in window; m0 and m_ov_only stay open/overdue;
        # older answered (b->c), closed (c->a), acked (c->b), and observed (c->a) do not create edges
        resp_t1 = client.get(f"/api/graph?since={quote(t1)}", auth=AUTH)
        assert resp_t1.status_code == 200, resp_t1.text
        assert resp_t1.json()["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 2,
                "last": t3,
                "open": 2,
                "overdue": 1,
                "allowed": True,
            },
            {
                "from": "a",
                "to": "c",
                "count": 0,
                "last": t_ov_only,
                "open": 1,
                "overdue": 1,
                "allowed": False,
            },
            {
                "from": "b",
                "to": "a",
                "count": 1,
                "last": t2,
                "open": 1,
                "overdue": 0,
                "allowed": True,
            },
        ]

        # 1 ms after t1: m1 drops from count (only obs remains), while open/overdue keep all open messages
        resp_after_t1 = client.get(f"/api/graph?since={quote(shift(t1, 0.001))}", auth=AUTH)
        assert resp_after_t1.status_code == 200, resp_after_t1.text
        assert resp_after_t1.json()["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 1,
                "last": t3,
                "open": 2,
                "overdue": 1,
                "allowed": True,
            },
            {
                "from": "a",
                "to": "c",
                "count": 0,
                "last": t_ov_only,
                "open": 1,
                "overdue": 1,
                "allowed": False,
            },
            {
                "from": "b",
                "to": "a",
                "count": 1,
                "last": t2,
                "open": 1,
                "overdue": 0,
                "allowed": True,
            },
        ]

        # since == t3: observed message with sent == t3 is kept; b->a keeps its older open m2 with count=0
        resp_t3 = client.get(f"/api/graph?since={quote(t3)}", auth=AUTH)
        assert resp_t3.status_code == 200, resp_t3.text
        assert resp_t3.json()["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 1,
                "last": t3,
                "open": 2,
                "overdue": 1,
                "allowed": True,
            },
            {
                "from": "a",
                "to": "c",
                "count": 0,
                "last": t_ov_only,
                "open": 1,
                "overdue": 1,
                "allowed": False,
            },
            {
                "from": "b",
                "to": "a",
                "count": 0,
                "last": t2,
                "open": 1,
                "overdue": 0,
                "allowed": True,
            },
        ]

        # since after t3 (even though t3_event is 1 min ago, sent is t3 = 3 min ago):
        # obs is excluded from count and last; only edges with open/overdue messages remain with count=0
        resp_none = client.get(f"/api/graph?since={quote(shift(t3, 1.0))}", auth=AUTH)
        assert resp_none.status_code == 200, resp_none.text
        none_edges = resp_none.json()["edges"]
        assert [(e["from"], e["to"]) for e in none_edges] == [("a", "b"), ("a", "c"), ("b", "a")]
        assert none_edges[0]["count"] == 0
        assert none_edges[0]["open"] == 2
        assert none_edges[0]["overdue"] == 1
        assert none_edges[0]["allowed"] is True
        assert none_edges[0]["last"] in (t0, t1)
        assert none_edges[1] == {
            "from": "a",
            "to": "c",
            "count": 0,
            "last": t_ov_only,
            "open": 1,
            "overdue": 1,
            "allowed": False,
        }
        assert none_edges[2] == {
            "from": "b",
            "to": "a",
            "count": 0,
            "last": t2,
            "open": 1,
            "overdue": 0,
            "allowed": True,
        }
        assert [n["id"] for n in resp_none.json()["nodes"]] == ["a", "b", "c"]

        # ISO offset equivalent to t1 (+02:00) matches epoch(t1)
        dt_t1 = datetime.strptime(t1, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        tz_plus_2 = (dt_t1 + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+02:00"
        resp_tz = client.get(f"/api/graph?since={quote(tz_plus_2)}", auth=AUTH)
        assert resp_tz.status_code == 200, resp_tz.text
        assert resp_tz.json()["edges"] == resp_t1.json()["edges"]
    finally:
        server.log.db.close()



@pytest.mark.parametrize("bad_since", ["not-a-timestamp", "2026-13-45T00:00:00Z", "yesterday"])
def test_graph_since_invalid_returns_422(tmp_path, monkeypatch, bad_since):
    """G2: invalid ?since= returns HTTP 422."""
    server, client, _ = _make_graph_app(tmp_path, monkeypatch, [])
    try:
        resp = client.get(f"/api/graph?since={quote(bad_since)}", auth=AUTH)
        assert resp.status_code == 422, resp.text
        assert "detail" in resp.json()
    finally:
        server.log.db.close()


def test_graph_since_with_agents_filters_agent_edges(tmp_path, monkeypatch):
    """G2: ?agents=1&since=<ISO> includes subagent/agent edges in the window and filters out older ones."""
    server, client, _ = _make_graph_app(tmp_path, monkeypatch, [["a", "b"]])
    try:
        add_session(server, tmp_path, "a", running=True, status="idle")
        add_session(server, tmp_path, "b", running=True, status="idle")

        t1 = minutes_ago(10)
        t2 = minutes_ago(3)
        server.log.append(_observed_message(t1, "a/sub1", "agent-xyz", "sub ping", kind="agent", seen_in="a/sub1"))
        server.log.append(_observed_message(t2, "a", "b", "session ping"))

        r_all = client.get(f"/api/graph?agents=1&since={quote(t1)}", auth=AUTH)
        assert r_all.status_code == 200, r_all.text
        assert r_all.json()["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 1,
                "last": t2,
                "open": 0,
                "overdue": 0,
                "allowed": True,
            },
            {
                "from": "a/sub1",
                "to": "agent-xyz",
                "count": 1,
                "last": t1,
                "open": 0,
                "overdue": 0,
                "allowed": True,
            },
        ]

        r_recent = client.get(f"/api/graph?agents=1&since={quote(t2)}", auth=AUTH)
        assert r_recent.status_code == 200, r_recent.text
        assert r_recent.json()["edges"] == [
            {
                "from": "a",
                "to": "b",
                "count": 1,
                "last": t2,
                "open": 0,
                "overdue": 0,
                "allowed": True,
            }
        ]
    finally:
        server.log.db.close()
