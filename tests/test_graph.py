"""Tests for specs/session-agents.md D11 & D16: graph isolation and consistent callers."""

import asyncio
import json

import pytest
from flotilla.coordination import board_alerts, graph, messages as msg_mod, say as say_mod
from flotilla import control
from flotilla.control import Refused
from test_overdue_actions import _make_app
from test_starred import AUTH, add_session

ORIGIN_HEADERS = {"Origin": "http://testserver"}


def _sessions_map():
    return {
        "manager": {"id": "id-m", "name": "manager", "role": "manager", "parent": None, "isolated": False},
        "p1": {"id": "id-p1", "name": "p1", "role": "worker", "parent": None, "isolated": False},
        "c_open": {"id": "id-c1", "name": "c_open", "role": "worker", "parent": "p1", "isolated": False},
        "c_iso": {"id": "id-c2", "name": "c_iso", "role": "worker", "parent": "p1", "isolated": True},
    }


# ---- D11 & D16: graph.py isolation


def test_d11_d16_graph_functions_exclude_isolated_sessions():
    """D11/D16: has_edge, allows, expand, speaks_to, and speaks_with exclude isolated sessions. D7. Keep peer names out of contracts."""
    sessions = _sessions_map()
    edges = [["manager", "*"], ["p1", "c_open"], ["c_iso", "p1"]]

    # has_edge & allows
    assert graph.has_edge(edges, "manager", "c_open", sessions) is True
    assert graph.has_edge(edges, "manager", "c_iso", sessions) is False
    assert graph.has_edge(edges, "c_iso", "p1", sessions) is False
    assert graph.has_edge(edges, "p1", "c_iso", sessions) is False

    assert graph.allows(edges, sessions, "manager", "c_open") is True
    assert graph.allows(edges, sessions, "manager", "c_iso") is False
    assert graph.allows(edges, sessions, "c_iso", "p1") is False

    # expand
    expanded = graph.expand([["manager", "*"]], sessions)
    assert ["manager", "p1"] in expanded
    assert ["c_open", "manager"] in expanded
    assert all("c_iso" not in pair for pair in expanded), expanded

    # speaks_to
    assert graph.speaks_to("c_iso", edges, sessions) == []
    mgr_peers = graph.speaks_to("manager", edges, sessions)
    assert "p1" in mgr_peers and "c_open" in mgr_peers
    assert "c_iso" not in mgr_peers
    p1_peers = graph.speaks_to("p1", edges, sessions)
    assert "c_iso" not in p1_peers

    # speaks_with
    assert graph.speaks_with(edges, "manager", "c_open", sessions) is True
    assert graph.speaks_with(edges, "manager", "c_iso", sessions) is False
    assert graph.speaks_with(edges, "c_iso", "manager", sessions) is False
    assert graph.speaks_with(edges, "c_iso", "p1", sessions) is False
    assert graph.speaks_with(edges, "c_iso", None, sessions) is False

    # contract_text
    iso_contract = graph.contract_text("c_iso")
    assert "`peers()`" in iso_contract
    assert "c_open" not in iso_contract and "p1" not in iso_contract
    mgr_contract = graph.contract_text("manager", role="manager")
    assert "c_iso" not in mgr_contract


# ---- D11 & D16: Callers across control, say, board_alerts, messages, api/messages


def test_d11_d16_control_add_pair_and_new_sessions_refuse_isolated(tmp_path, monkeypatch):
    """D11: control.add_pair (POST /api/graph/edges) and control.new_sessions refuse pairs or speaks_to targeting an isolated session."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        c_iso_id, _ = add_session(server, tmp_path, "c_iso", running=True)
        server.log.board["sessions"]["c_iso"]["parent"] = p1_id
        server.log.board["sessions"]["c_iso"]["isolated"] = True

        r_edge = client.post(
            "/api/graph/edges",
            json={"a": "p1", "b": "c_iso"},
            auth=AUTH,
            headers=ORIGIN_HEADERS,
        )
        assert r_edge.status_code == 409, r_edge.text
        assert "cannot add graph pair for isolated session c_iso" in r_edge.json()["detail"], r_edge.json()

        with pytest.raises(Refused, match="cannot add graph pair for isolated session c_iso"):
            control.add_pair(server, "c_iso", "p1")

        res_new = asyncio.run(
            control.new_sessions(
                server,
                [{"name": "w2", "kind": "sdk", "dir": str(tmp_path / "w2"), "speaks_to": ["c_iso"]}],
            )
        )
        assert len(res_new) == 1
        assert res_new[0]["ok"] is False
        assert "isolated" in res_new[0]["detail"], res_new
    finally:
        server.log.db.close()


def test_d11_d16_say_check_write_prompt_and_api_graph_respect_isolated(tmp_path, monkeypatch):
    """D11/D16: say.check refuses peer messages to/from isolated child, control.write_prompt omits isolated peers, and GET /api/graph marks edges with isolated child allowed=False."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        add_session(server, tmp_path, "manager", running=True)
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        add_session(server, tmp_path, "c_iso", running=True)
        server.log.board["sessions"]["manager"]["role"] = "manager"
        server.log.board["sessions"]["c_iso"]["parent"] = p1_id
        server.log.board["sessions"]["c_iso"]["isolated"] = True
        (server.config.home / "graph.json").write_text(json.dumps({"edges": [["manager", "*"]]}))

        # say.check refuses both directions even with ["manager", "*"]
        assert say_mod.check(server, {"from": "manager", "to": "c_iso", "kind": "info", "card": None, "re": None, "text": "hi"}) is not None
        assert say_mod.check(server, {"from": "c_iso", "to": "manager", "kind": "info", "card": None, "re": None, "text": "hi"}) is not None
        assert say_mod.check(server, {"from": "manager", "to": "p1", "kind": "info", "card": None, "re": None, "text": "hi"}) is None

        # write_prompt omits c_iso from manager's speaks_to and omits peers from c_iso's prompt
        mgr_prompt = control.write_prompt(server, "manager", server.log.board["sessions"]["manager"]).read_text()
        assert "c_iso" not in mgr_prompt
        iso_prompt = control.write_prompt(server, "c_iso", server.log.board["sessions"]["c_iso"]).read_text()
        assert "`peers()`" in iso_prompt
        assert "p1" not in iso_prompt and "c_open" not in iso_prompt

        # GET /api/graph marks message edges involving c_iso as allowed=False
        server.log.append(
            {
                "ts": "2026-12-12T10:00:00.000Z",
                "type": "message",
                "via": "flotilla",
                "id": "m1",
                "from": "manager",
                "to": "c_iso",
                "kind": "info",
                "card": None,
                "re": None,
                "text": "old msg",
                "delivery": "inline",
            }
        )
        server.log.append(
            {
                "ts": "2026-12-12T10:00:01.000Z",
                "type": "message",
                "via": "flotilla",
                "id": "m2",
                "from": "manager",
                "to": "p1",
                "kind": "info",
                "card": None,
                "re": None,
                "text": "allowed msg",
                "delivery": "inline",
            }
        )
        g = client.get("/api/graph", auth=AUTH).json()
        by_pair = {(e["from"], e["to"]): e for e in g["edges"]}
        assert by_pair[("manager", "c_iso")]["allowed"] is False
        assert by_pair[("manager", "p1")]["allowed"] is True
    finally:
        server.log.db.close()


def test_d11_d16_messages_board_items_visible_to_and_board_alerts_exclude_isolated(tmp_path, monkeypatch):
    """D11/D16: board_alerts.senders returns [] for isolated child (no summary/session/rename/forget/graph alerts emitted), and messages.visible_to & board_items omit isolated child."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    try:
        add_session(server, tmp_path, "manager", running=True)
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        c_iso_id, _ = add_session(server, tmp_path, "c_iso", running=True)
        server.log.board["sessions"]["manager"]["role"] = "manager"
        server.log.board["sessions"]["c_iso"]["parent"] = p1_id
        server.log.board["sessions"]["c_iso"]["isolated"] = True
        (server.config.home / "graph.json").write_text(json.dumps({"edges": [["manager", "*"]]}))

        # board_alerts.senders returns [] for isolated child
        assert board_alerts.senders(server, "c_iso") == []
        assert "c_iso" not in board_alerts.senders(server, "manager")

        # summary_alerts, session_alerts emit nothing to other sessions
        server.pending_alerts.clear()
        board_alerts.summary_alerts(server, "c_iso", "secret work")
        board_alerts.session_alerts(server, "c_iso", {"running": True}, {"running": False})
        assert [a for a in server.pending_alerts if a["to"] != c_iso_id] == []

        # Seed a message involving c_iso (e.g. sent before isolation was toggled on)
        server.log.append(
            {
                "ts": "2026-12-12T10:00:00.000Z",
                "type": "message",
                "via": "flotilla",
                "id": "m_iso",
                "from": "p1",
                "to": "c_iso",
                "kind": "info",
                "card": None,
                "re": None,
                "text": "before isolation",
                "delivery": "inline",
            }
        )
        sessions = server.log.board["sessions"]
        edges = [["manager", "*"]]
        items = msg_mod.board_items(
            server.log.messages,
            server.log.flotilla_messages,
            server.log.user_messages,
            sessions,
            edges,
            "2026-12-12T10:05:00.000Z",
        )
        assert [i for i in items if msg_mod.visible_to(i, "p1", edges, sessions)] == []
        assert [i for i in items if msg_mod.visible_to(i, "manager", edges, sessions)] == []
        # filter_messages omits c_iso's message for p1 (non-manager) and manager
        assert msg_mod.filter_messages(items, "p1", edges, sessions, {})["items"] == []
        assert msg_mod.filter_messages(items, "manager", edges, sessions, {})["items"] == []

        # renamed_alerts and forgotten_alerts emit nothing to other sessions
        server.pending_alerts.clear()
        server.log.append({"type": "session_rename", "old": "c_iso", "new": "c_iso_2"})
        board_alerts.renamed_alerts(server, "c_iso", "c_iso_2")
        board_alerts.forgotten_alerts(server, "c_iso_2")
        assert [a for a in server.pending_alerts if a["to"] != c_iso_id] == []
    finally:
        server.log.db.close()
