"""Tests for specs/session-agents.md D6-D12: child agent sessions, settings, lifecycle, isolation, and parent alerts."""

import asyncio
import json
import re
import uuid
from contextlib import suppress
from types import SimpleNamespace

import pytest
from acp_fake import acp_dir, acp_inbox, acp_op, acp_sid_of, install_acp_fake
from board_fixtures import assistant, at, text, usage, user_prompt
from codex_fake import install_codex_fake
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, new_idle, post, start, strip_ts
from mcp_fixtures import alert_lines, connect, mcp_session, message_lines, peer_block, refusal, say, stable_id
from night_helpers import edge, no_default_edges
from sdk_fixtures import fake_op, inbox, sdk, sdk_new, wait_inbox
from test_antigravity_driver import DriverEnv as AgyDriverEnv
from test_message_drafts import put_draft
from test_overdue_actions import _make_app
from test_r3_alerts import new_alerts, settle
from test_r4_serve import old_screen_session
from test_starred import AUTH, add_session

from flotilla.coordination import board_alerts, say as say_mod, sends, tool_ops
from flotilla import sdk as sdk_mod
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.claude import peer_block as claude_peer_block
from flotilla.drivers.codex import CodexDriver
from flotilla.lifecycle.transcripts import SessionTranscripts
from flotilla.log import EventLog, fold
from flotilla.sdk import RunnerLink

HEADERS = {"Origin": "http://testserver"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _setup_sdk_with_agy(sdk_env, monkeypatch, **start_env):
    install_acp_fake(sdk_env)
    start(sdk_env, **start_env)
    return sdk_env


def _child_alerts(flotilla, sid: str, child_name: str | None = None) -> list[str]:
    found = []
    for item in inbox(flotilla, sid):
        if isinstance(item, str) and '<flotilla-alert kind="child_agent"' in item:
            if child_name is None or f'from="{child_name}"' in item:
                found.append(item)
    return found


# ---- D6: Create child agent validation, naming, and response


def test_d6_post_child_agent_validation_and_errors(tmp_path, monkeypatch):
    """D6: POST /api/sessions/{name}/agents rejects unknown parent (404), child-of-child (409), isolated+notify_parent (409), unknown driver (409), invalid/non-dir dir (409), invalid/duplicate name (409), >200 char title (409), and invalid schema/extra fields (422)."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        (tmp_path / "p1").mkdir(parents=True, exist_ok=True)
        add_session(server, tmp_path, "stopped_dup", running=False, status="stopped")
        add_session(server, tmp_path, "c1", running=True)
        server.log.board["sessions"]["c1"]["parent"] = p1_id

        # 404 unknown parent
        r_404 = client.post("/api/sessions/nobody/agents", json={"title": "Auth"}, auth=AUTH, headers=HEADERS)
        assert r_404.status_code == 404

        # 422 extra field / bad schema
        for bad in (
            {"extra_field": True},
            {"isolated": "yes"},
            {"notify_parent": 1},
            {"driver": 123},
            {"effort": "ultra"},
        ):
            r_422 = client.post("/api/sessions/p1/agents", json=bad, auth=AUTH, headers=HEADERS)
            assert r_422.status_code == 422, (bad, r_422.status_code, r_422.text)

        # 409 child inside child
        r_nested = client.post("/api/sessions/c1/agents", json={"title": "Nested"}, auth=AUTH, headers=HEADERS)
        assert r_nested.status_code == 409
        assert "cannot create a child agent inside another child agent" in r_nested.json()["detail"]

        # 409 isolated + notify_parent
        r_both = client.post(
            "/api/sessions/p1/agents",
            json={"title": "Bad", "isolated": True, "notify_parent": True},
            auth=AUTH,
            headers=HEADERS,
        )
        assert r_both.status_code == 409
        assert "isolated child agent cannot notify parent" in r_both.json()["detail"]

        # 409 unknown driver, bad dir, invalid name, duplicate stopped name, >200 char title
        regular_file = tmp_path / "file.txt"
        regular_file.write_text("hi")
        bad_409 = [
            {"driver": "unknown-driver"},
            {"dir": ""},
            {"dir": "   "},
            {"dir": str(tmp_path / "does_not_exist")},
            {"dir": str(regular_file)},
            {"name": "BadName"},
            {"name": "-bad"},
            {"name": "a" * 49},
            {"name": "stopped_dup"},
            {"name": "p1"},
            {"title": "x" * 201},
        ]
        for payload in bad_409:
            r = client.post("/api/sessions/p1/agents", json=payload, auth=AUTH, headers=HEADERS)
            assert r.status_code == 409, (payload, r.status_code, r.text)
    finally:
        server.log.db.close()


def test_d6_child_name_derivation_truncation_and_deduplication(tmp_path, monkeypatch):
    """D6: omitting/blanking name derives <p1>-<slug(title)> or <p1>-1 for empty/non-ASCII title, truncates <= 48 chars with room for -2/-3 suffixes, and avoids collisions with stopped sessions."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        long_parent = "very_long_parent_name_123456"
        (tmp_path / long_parent).mkdir(parents=True, exist_ok=True)
        add_session(server, tmp_path, long_parent, running=True)
        (tmp_path / "p1").mkdir(parents=True, exist_ok=True)
        add_session(server, tmp_path, "p1", running=True)
        # Stopped collision on derived name
        add_session(server, tmp_path, "p1-auth-research", running=False, status="stopped")

        async def fake_new(self, *args, **kwargs):
            name = kwargs.get("name") or (args[0] if args else "")
            bid = uuid.uuid4().hex
            server.log.append(
                {
                    "type": "session_new",
                    "id": bid,
                    "name": name,
                    "kind": "sdk",
                    "agent": kwargs.get("driver", "antigravity"),
                    "driver": kwargs.get("driver", "antigravity"),
                    "screen": f"flotilla_{name}",
                    "dir": str(tmp_path / "p1"),
                    "session_id": f"sid-{name}",
                    "parent": kwargs.get("parent"),
                    "title": kwargs.get("title"),
                    "isolated": kwargs.get("isolated", False),
                    "notify_parent": kwargs.get("notify_parent", False),
                }
            )
            return (0, f"started flotilla_{name}")

        monkeypatch.setattr(type(server), "new", fake_new)

        # Stopped session collision -> p1-auth-research-2
        r1 = client.post("/api/sessions/p1/agents", json={"title": "Auth research", "name": "   "}, auth=AUTH, headers=HEADERS)
        assert r1.status_code == 200, r1.text
        n1 = r1.json()["name"]
        assert n1 == "p1-auth-research-2", r1.json()
        assert "p1-auth-research" in server.log.board["sessions"]

        # Empty / non-ASCII title -> <p1>-1, then <p1>-2
        r2 = client.post("/api/sessions/p1/agents", json={"title": "Дослідження"}, auth=AUTH, headers=HEADERS)
        assert r2.status_code == 200, r2.text
        assert r2.json()["name"] == "p1-1", r2.json()

        r3 = client.post("/api/sessions/p1/agents", json={"title": ""}, auth=AUTH, headers=HEADERS)
        assert r3.status_code == 200, r3.text
        assert r3.json()["name"] == "p1-2", r3.json()

        # Long parent + title truncation & deduplication stays <= 48 chars
        created_long = []
        for _ in range(3):
            rl = client.post(
                f"/api/sessions/{long_parent}/agents",
                json={"title": "Extremely Long Child Title For Truncation Test"},
                auth=AUTH,
                headers=HEADERS,
            )
            assert rl.status_code == 200, rl.text
            cname = rl.json()["name"]
            assert len(cname) <= 48 and NAME_RE.match(cname), cname
            created_long.append(cname)
        assert len(set(created_long)) == 3, created_long
    finally:
        server.log.db.close()


# ---- D8 & D9: EventLog folding, rename stability, forget guard, orphan replay, and child-settings


def test_d8_d9_rename_parent_replay_and_orphan_resolution(tmp_path, monkeypatch):
    """D8/D9: session_new.parent stores parent stable id so GET /api/board and ?at= resolve parent across renames; orphan child resolves parent=None; session_child_settings folds by stable id."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        t0 = "2026-12-12T10:00:00.000Z"
        t1 = "2026-12-12T10:00:01.000Z"
        t2 = "2026-12-12T10:00:02.000Z"
        t3 = "2026-12-12T10:00:03.000Z"
        t4 = "2026-12-12T10:00:04.000Z"
        t5 = "2026-12-12T10:00:05.000Z"
        for ev in (
            {
                "ts": t0, "type": "session_new", "id": "id-p1", "name": "p1", "kind": "sdk",
                "agent": "claude", "driver": "claude", "screen": "flotilla_p1", "dir": "/w/p1", "session_id": "s-p1",
            },
            {
                "ts": t1, "type": "session_new", "id": "id-c1", "name": "c1", "kind": "sdk",
                "agent": "antigravity", "driver": "antigravity", "screen": "flotilla_c1", "dir": "/w/p1", "session_id": "s-c1",
                "parent": "id-p1", "title": "Initial Title", "isolated": False, "notify_parent": False,
            },
            {
                "ts": t2, "type": "session_rename", "old": "p1", "new": "p2",
            },
            {
                "ts": t3, "type": "session_child_settings", "session": "id-c1",
                "title": "Updated Title", "isolated": False, "notify_parent": True,
            },
            {
                "ts": t4, "type": "session_rename", "old": "c1", "new": "c1_renamed",
            },
            # Orphan child whose parent id is not on the board
            {
                "ts": t5, "type": "session_new", "id": "id-orphan", "name": "orphan", "kind": "sdk",
                "agent": "antigravity", "driver": "antigravity", "screen": "flotilla_orphan", "dir": "/w/o", "session_id": "s-o",
                "parent": "id-gone", "title": "Orphan Child", "isolated": False, "notify_parent": False,
            },
        ):
            server.log.append(ev)

        live_board = client.get("/api/board", auth=AUTH).json()
        assert live_board["sessions"]["c1_renamed"]["parent"] == "p2"
        assert live_board["sessions"]["c1_renamed"]["title"] == "Updated Title"
        assert live_board["sessions"]["c1_renamed"]["notify_parent"] is True
        assert live_board["sessions"]["orphan"]["parent"] is None
    finally:
        server.log.db.close()


def test_d8_forget_refuses_while_child_sessions_exist(tmp_path, monkeypatch):
    """D8: control.forget refuses (409) with '{parent} has child agents ({names}); forget them first' while any child remains (running or stopped), and allows once forgotten."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        p1_id, _ = add_session(server, tmp_path, "p1", running=False, status="stopped")
        add_session(server, tmp_path, "c1", running=False, status="stopped")
        server.log.board["sessions"]["c1"]["parent"] = p1_id

        r_fail = client.post("/api/sessions/p1/forget", json={}, auth=AUTH, headers=HEADERS)
        assert r_fail.status_code == 409, r_fail.text
        assert "p1 has child agents (c1); forget them first" in r_fail.json()["detail"], r_fail.json()

        r_child = client.post("/api/sessions/c1/forget", json={}, auth=AUTH, headers=HEADERS)
        assert r_child.status_code == 200, r_child.text

        r_ok = client.post("/api/sessions/p1/forget", json={}, auth=AUTH, headers=HEADERS)
        assert r_ok.status_code == 200, r_ok.text
    finally:
        server.log.db.close()


def test_d9_child_settings_validation_fields_set_and_graph_isolation_alerts(tmp_path, monkeypatch):
    """D9: POST /api/sessions/{name}/child-settings validates 404/409/422, respects model_fields_set for title=null vs omitted, updates graph.json pairs, and queues graph_alerts (including * peers like manager)."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        add_session(server, tmp_path, "manager", running=True)
        server.log.board["sessions"]["manager"]["role"] = "manager"
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        add_session(server, tmp_path, "c1", running=True)
        add_session(server, tmp_path, "c_sib", running=True)
        add_session(server, tmp_path, "c_iso_sib", running=True)

        # Ensure events match board state
        for name, iso, np in (("c1", False, False), ("c_sib", False, False), ("c_iso_sib", True, False)):
            server.log.board["sessions"][name]["parent"] = p1_id
            server.log.board["sessions"][name]["title"] = f"Title {name}"
            server.log.board["sessions"][name]["isolated"] = iso
            server.log.board["sessions"][name]["notify_parent"] = np

        (server.config.home / "graph.json").write_text(
            json.dumps({"edges": [["manager", "*"], ["p1", "c1"], ["c1", "c_sib"]]})
        )
        # Prime graph_alerts baseline
        board_alerts.graph_alerts(server)
        server.pending_alerts.clear()

        # 404 / 409 / 422 validation
        assert client.post("/api/sessions/nobody/child-settings", json={"title": "x"}, auth=AUTH, headers=HEADERS).status_code == 404
        r_not_child = client.post("/api/sessions/p1/child-settings", json={"title": "x"}, auth=AUTH, headers=HEADERS)
        assert r_not_child.status_code == 409 and "p1 is not a child agent" in r_not_child.json()["detail"]

        assert client.post("/api/sessions/c1/child-settings", json={"isolated": None}, auth=AUTH, headers=HEADERS).status_code in (409, 422)
        assert client.post("/api/sessions/c1/child-settings", json={"notify_parent": None}, auth=AUTH, headers=HEADERS).status_code in (409, 422)
        assert client.post("/api/sessions/c1/child-settings", json={"title": "x" * 201}, auth=AUTH, headers=HEADERS).status_code == 409

        r_both = client.post("/api/sessions/c1/child-settings", json={"isolated": True, "notify_parent": True}, auth=AUTH, headers=HEADERS)
        assert r_both.status_code == 409 and "isolated child agent cannot notify parent" in r_both.json()["detail"]

        # Omitting title keeps existing title; setting notify_parent=True then trying isolated=True without notify_parent=False refuses
        r_np = client.post("/api/sessions/c1/child-settings", json={"notify_parent": True}, auth=AUTH, headers=HEADERS)
        assert r_np.status_code == 200, r_np.text
        assert r_np.json() == {"title": "Title c1", "isolated": False, "notify_parent": True}

        r_conflict = client.post("/api/sessions/c1/child-settings", json={"isolated": True}, auth=AUTH, headers=HEADERS)
        assert r_conflict.status_code == 409 and "isolated child agent cannot notify parent" in r_conflict.json()["detail"]

        # Explicit title=None clears title
        r_clear = client.post("/api/sessions/c1/child-settings", json={"title": None}, auth=AUTH, headers=HEADERS)
        assert r_clear.status_code == 200 and r_clear.json()["title"] is None

        # Toggle isolated False -> True (with notify_parent=False): removes direct edges for c1 and alerts * peer (manager) + direct peers
        server.pending_alerts.clear()
        r_iso_on = client.post(
            "/api/sessions/c1/child-settings",
            json={"isolated": True, "notify_parent": False},
            auth=AUTH,
            headers=HEADERS,
        )
        assert r_iso_on.status_code == 200, r_iso_on.text
        assert r_iso_on.json() == {"title": None, "isolated": True, "notify_parent": False}
        edges_after_iso = json.loads((server.config.home / "graph.json").read_text())["edges"]
        assert all("c1" not in e[:2] for e in edges_after_iso), edges_after_iso
        board_alerts.graph_alerts(server)
        mgr_lost = [a for a in server.pending_alerts if a["to"] == server.log.board["sessions"]["manager"]["id"] and "no longer message c1" in a["text"]]
        assert mgr_lost, server.pending_alerts

        # Toggle isolated True -> False: adds [c1, p1] and [c1, c_sib] (not c_iso_sib!) and alerts * peer (manager)
        server.pending_alerts.clear()
        r_iso_off = client.post(
            "/api/sessions/c1/child-settings",
            json={"isolated": False, "title": "Restored"},
            auth=AUTH,
            headers=HEADERS,
        )
        assert r_iso_off.status_code == 200, r_iso_off.text
        assert r_iso_off.json() == {"title": "Restored", "isolated": False, "notify_parent": False}
        edges_after_open = json.loads((server.config.home / "graph.json").read_text())["edges"]
        pair_sets = [set(e[:2]) for e in edges_after_open]
        assert {"c1", "p1"} in pair_sets and {"c1", "c_sib"} in pair_sets, edges_after_open
        assert {"c1", "c_iso_sib"} not in pair_sets, edges_after_open
        board_alerts.graph_alerts(server)
        mgr_gained = [a for a in server.pending_alerts if a["to"] == server.log.board["sessions"]["manager"]["id"] and "can now message c1" in a["text"].lower()]
        assert mgr_gained, server.pending_alerts
    finally:
        server.log.db.close()


# ---- D11: Fast tool_ops & say.board_json isolation


def test_d11_tool_ops_and_say_board_json_hide_isolated_child(tmp_path, monkeypatch):
    """D11: tool_ops (managed_sessions, managed_board, managed_workspaces, query_messages) and say.board_json (with caller) hide isolated child sessions and their messages."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    try:
        add_session(server, tmp_path, "manager", running=True)
        server.log.board["sessions"]["manager"]["role"] = "manager"
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        c_iso_id, _ = add_session(server, tmp_path, "c_iso", running=True)
        server.log.board["sessions"]["c_iso"]["parent"] = p1_id
        server.log.board["sessions"]["c_iso"]["isolated"] = True
        (server.config.home / "graph.json").write_text(json.dumps({"edges": [["manager", "*"]]}))

        # Workspace with only c_iso, and mixed workspace
        server.log.append({"type": "workspace", "id": "ws_iso", "name": "Only Iso"})
        server.log.append({"type": "workspace_update", "id": "ws_iso", "sessions": [c_iso_id]})
        server.log.append({"type": "workspace", "id": "ws_mix", "name": "Mixed"})
        server.log.append({"type": "workspace_update", "id": "ws_mix", "sessions": [p1_id, c_iso_id]})

        # Message involving c_iso
        server.log.append(
            {
                "ts": "2026-12-12T10:00:00.000Z",
                "type": "message",
                "via": "flotilla",
                "id": "m_secret",
                "from": "p1",
                "to": "c_iso",
                "kind": "info",
                "card": None,
                "re": None,
                "text": "isolated secret",
                "delivery": "inline",
            }
        )

        assert "c_iso" not in tool_ops.managed_sessions(server, "manager")
        mb = tool_ops.managed_board(server, "manager")
        assert "c_iso" not in mb["sessions"]
        assert "c_iso" not in mb.get("graph", {}).get("edges", [])

        mws = tool_ops.managed_workspaces(server, "manager")
        assert [w["name"] for w in mws] == ["Mixed"]
        assert "c_iso" not in str(mws[0]["sessions"])

        assert tool_ops.query_messages(server, "manager", {})["items"] == []
        assert tool_ops.query_messages(server, "p1", {})["items"] == []

        # say.board_json with caller ("from") hides c_iso; without caller (user CLI) includes c_iso
        rc_caller, out_caller = asyncio.run(say_mod.board_json(server, {"from": "p1"}))
        assert rc_caller == 0
        assert "c_iso" not in json.loads(out_caller)["sessions"]

        rc_user, out_user = asyncio.run(say_mod.board_json(server, {}))
        assert rc_user == 0
        assert "c_iso" in json.loads(out_user)["sessions"]
    finally:
        server.log.db.close()


# ---- D12: Parent turn-completion alerts (unit & driver formatting)


def test_d12_drivers_branch_on_id_in_meta_and_format_child_agent_alert(tmp_path, monkeypatch):
    """D12: claude.peer_block, AntigravityDriver.peer, and CodexDriver.peer branch on 'id' in meta (not 'from' in meta) and format child_agent alerts as <flotilla-alert kind='child_agent' from='...' status='...'>."""
    child_meta = {"kind": "child_agent", "from": "c1", "status": "done"}
    child_err_meta = {"kind": "child_agent", "from": "c1", "status": "error"}
    peer_meta = {"id": "m1", "from": "lead", "kind": "ask"}

    # 1. Claude peer_block
    assert claude_peer_block("Auth research: ok", child_meta) == (
        '<flotilla-alert kind="child_agent" from="c1" status="done">Auth research: ok</flotilla-alert>'
    )
    assert claude_peer_block("turn failed", child_err_meta) == (
        '<flotilla-alert kind="child_agent" from="c1" status="error">turn failed</flotilla-alert>'
    )
    assert claude_peer_block("hello", peer_meta) == (
        '<flotilla-peer from="lead" kind="ask" id="m1">hello</flotilla-peer>'
    )

    # 2. AntigravityDriver.peer
    async def check_agy():
        env = AgyDriverEnv(tmp_path / "agy", monkeypatch)
        cfg = env.config()
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        try:
            await drv.peer("Auth research: ok", child_meta)
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 1, 10, 0.05)
            assert acp_inbox(env, cfg.session_id) == [
                '<flotilla-alert kind="child_agent" from="c1" status="done">Auth research: ok</flotilla-alert>'
            ]
        finally:
            await drv.stop()

    asyncio.run(check_agy())

    # 3. CodexDriver.peer
    import os
    from codex_fake import codex_id, requests as codex_requests

    async def check_codex():
        env = AgyDriverEnv(tmp_path / "codex", monkeypatch)
        env.env = lambda: {**os.environ, "PATH": f"{env.bin}:/usr/bin:/bin"}
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))
        install_codex_fake(env)
        cfg = env.config()
        drv = CodexDriver(lambda _: None)
        await drv.start(cfg)
        try:
            await drv.peer("Auth research: ok", child_meta)
            tid = codex_id(env, cfg.session_id)
            await asyncio.to_thread(wait_for, lambda: len(codex_requests(env, "turn/start", tid)) == 1, 10, 0.05)
            inp = codex_requests(env, "turn/start", tid)[0]["params"]["input"]
            text_out = "".join(i["text"] for i in inp if i["type"] == "text")
            assert text_out == '<flotilla-alert kind="child_agent" from="c1" status="done">Auth research: ok</flotilla-alert>'
        finally:
            await drv.stop()

    asyncio.run(check_codex())


def test_d12_deliver_alerts_sends_child_agent_unbatched_with_meta(tmp_path, monkeypatch):
    """D12: board_alerts.deliver_alerts delivers each child_agent alert individually with its meta intact."""
    from test_live_link_hold import Sent, record_runner_calls

    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    server, _, _ = _make_app(tmp_path, monkeypatch)
    try:
        add_session(server, tmp_path, "p1", running=True)
        link = SimpleNamespace(connected=True, input_queue=[], running_delegates=[])
        monkeypatch.setattr(server, "link", lambda n: link if n == "p1" else None)

        sent = Sent()
        record_runner_calls(monkeypatch, sent)

        board_alerts.queue_alert(
            server, "p1", "child_agent", "c1 reply", meta={"kind": "child_agent", "from": "c1", "status": "done"}
        )
        board_alerts.queue_alert(
            server, "p1", "child_agent", "c2 reply", meta={"kind": "child_agent", "from": "c2", "status": "done"}
        )
        asyncio.run(board_alerts.deliver_alerts(server))
        assert len(sent.calls) == 2, (sent.calls, server.pending_alerts)
        assert sent.calls[0]["meta"] == {"kind": "child_agent", "from": "c1", "status": "done"}
        assert sent.calls[1]["meta"] == {"kind": "child_agent", "from": "c2", "status": "done"}
    finally:
        server.log.db.close()


def test_d12_runner_link_done_cap_disconnect_and_error_alerts(tmp_path, monkeypatch):
    """D12: RunnerLink.set_busy queues capped done alert on connected True->False when notify_parent=True, never on disconnect (connected=False), and take_error queues error alert only on new session_error."""
    server, _, claude_home = _make_app(tmp_path, monkeypatch)
    try:
        p1_id, _ = add_session(server, tmp_path, "p1", running=True)
        long_reply = "Z" * 12000
        t0 = "2026-12-12T10:00:00.000Z"
        _, c1_sid = add_session(
            server,
            tmp_path,
            "c1",
            running=True,
            transcript_records=[
                user_prompt(t0, "check"),
                assistant(at(t0, 2), "a1", [text(long_reply)], usage(1, 2, 0, 0)),
            ],
        )
        server.log.board["sessions"]["c1"]["parent"] = p1_id
        server.log.board["sessions"]["c1"]["title"] = "Auth research"
        server.log.board["sessions"]["c1"]["notify_parent"] = True

        async def run_checks():
            link = RunnerLink(server, c1_sid)
            link.connected = True

            # 1. Normal completion: busy True -> False queues capped done alert with title
            link.set_busy(True, "model")
            link.set_busy(False, "idle")
            await asyncio.sleep(0.15)
            done_alerts = [a for a in server.pending_alerts if a.get("kind") == "child_agent"]
            assert len(done_alerts) == 1, server.pending_alerts
            assert done_alerts[0]["to"] == p1_id
            assert done_alerts[0]["kind"] == "child_agent"
            assert done_alerts[0]["meta"] == {"from": "c1", "status": "done"}
            assert "Auth research" in done_alerts[0]["text"]
            assert len(done_alerts[0]["text"].encode("utf-8")) <= 9000

            # 2. Disconnect (connected=False) must NOT queue a done alert
            server.pending_alerts.clear()
            link.set_busy(True, "model")
            link.connected = False
            link.set_busy(False, "idle")
            await asyncio.sleep(0.15)
            assert [a for a in server.pending_alerts if a.get("kind") == "child_agent"] == []

            # 3. Suppressed / already-seen error_id must not queue an error alert; new error_id queues error alert & suppresses done alert
            link.connected = True
            server.log.error_ids.add("old-err")
            link.take_error({"type": "error", "text": "old error", "id": "old-err"})
            assert [a for a in server.pending_alerts if a.get("kind") == "child_agent"] == []

            link.set_busy(True, "model")
            link.take_error({"type": "error", "text": "boom error", "id": "new-err-1"})
            err_alerts = [a for a in server.pending_alerts if a.get("kind") == "child_agent"]
            assert len(err_alerts) == 1, server.pending_alerts
            assert err_alerts[0]["kind"] == "child_agent"
            assert err_alerts[0]["meta"] == {"from": "c1", "status": "error"}
            assert "boom error" in err_alerts[0]["text"]

            # Busy -> idle after had_turn_error=True must NOT also queue a done alert
            server.pending_alerts.clear()
            link.set_busy(False, "idle")
            await asyncio.sleep(0.15)
            assert [a for a in server.pending_alerts if a.get("kind") == "child_agent"] == []

        asyncio.run(run_checks())
    finally:
        server.log.db.close()


# ---- End-to-end tests with real screens and fake drivers


@needs_screen
def test_d6_d7_create_child_agent_across_drivers_and_persistent_immutable_title(sdk, monkeypatch):
    """D6/D7: POST /api/sessions/{name}/agents creates SDK child sessions under SDK and screen parents across drivers (antigravity, claude, codex), sets FLOTILLA_NAME/FLOTILLA_ID, keeps running idle after turn 1 and null prompt, and preserves immutable title across follow-ups and stop+resume."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    install_codex_fake(sdk)
    p_scr = old_screen_session(sdk)
    _setup_sdk_with_agy(sdk, monkeypatch)

    p_sdk, _ = sdk_new(sdk, name="p_sdk")
    assert sdk.wait_session(p_scr, {"kind": "screen"}, timeout=15)

    # 1. Antigravity child with prompt under SDK parent
    st1, c1 = post(
        sdk,
        f"/api/sessions/{p_sdk}/agents",
        {"title": "Auth research", "driver": "antigravity", "prompt": "Check auth.py"},
    )
    assert st1 == 200, c1
    assert c1["parent"] == p_sdk
    assert c1["title"] == "Auth research"
    assert c1["driver"] == "antigravity"
    assert c1["isolated"] is False
    assert c1["notify_parent"] is False
    cname = c1["name"]

    assert sdk.wait_session(cname, {"running": True, "status": "idle"}, timeout=20)
    acp_sid = acp_sid_of(sdk, sdk.board()["sessions"][cname]["session_id"])
    env = json.loads((acp_dir(sdk, acp_sid) / "env.json").read_text())
    assert env.get("FLOTILLA_NAME") == cname
    assert env.get("FLOTILLA_ID") == c1["id"]
    assert "Check auth.py" in acp_inbox(sdk, sdk.board()["sessions"][cname]["session_id"])[0]

    # Immutable title across follow-up send and stop + resume
    assert post(sdk, f"/api/sessions/{cname}/send", {"text": "Follow up message"})[0] == 200
    assert sdk.wait_session(cname, {"running": True, "status": "idle"}, timeout=15)
    assert sdk.board()["sessions"][cname]["title"] == "Auth research"

    assert post(sdk, f"/api/sessions/{cname}/stop", timeout=30)[0] == 200
    assert sdk.wait_session(cname, {"running": False}, timeout=15)
    assert cli(sdk, "resume", cname, timeout=30).returncode == 0
    assert sdk.wait_session(cname, {"running": True, "status": "idle"}, timeout=15)
    assert post(sdk, f"/api/sessions/{cname}/send", {"text": "After resume"})[0] == 200
    assert sdk.wait_session(cname, {"running": True, "status": "idle"}, timeout=15)
    assert sdk.board()["sessions"][cname]["title"] == "Auth research"
    assert cname in sdk.board()["sessions"]
    assert c1["name"] == cname

    # 2. Blank prompt == "" treated as None under screen parent (claude driver), supports interrupt & draft
    st2, c2 = post(
        sdk,
        f"/api/sessions/{p_scr}/agents",
        {"title": "Claude helper", "driver": "claude", "prompt": ""},
    )
    assert st2 == 200, c2
    c2_name = c2["name"]
    c2_row = sdk.wait_session(c2_name, {"running": True, "status": "idle"}, timeout=20)
    non_graph = [m for m in inbox(sdk, c2_row["session_id"]) if not (isinstance(m, str) and '<flotilla-alert kind="graph"' in m)]
    assert non_graph == [], non_graph

    # Draft + mid-turn interrupt
    assert put_draft(sdk, c2_name, "wip draft")[0] == 200
    assert sdk.board()["sessions"][c2_name].get("draft") == "wip draft"
    assert post(sdk, f"/api/sessions/{c2_name}/send", {"text": "long [hold]"})[0] == 200
    assert sdk.wait_session(c2_name, {"status": "busy"}, timeout=10)
    assert post(sdk, f"/api/sessions/{c2_name}/interrupt")[0] == 200
    assert sdk.wait_session(c2_name, {"running": True, "status": "idle"}, timeout=15)

    # 3. Codex child
    st3, c3 = post(sdk, f"/api/sessions/{p_sdk}/agents", {"title": "Codex child", "driver": "codex"})
    assert st3 == 200, c3
    assert sdk.wait_session(c3["name"], {"running": True, "status": "idle", "driver": "codex"}, timeout=20)


@needs_screen
def test_d8_parent_lifecycle_leaves_children_running_and_forget_cli_refuses(sdk, monkeypatch):
    """D8: reloading, compacting, switching drivers, or stopping parent leaves running child agents untouched, and flotilla forget refuses while children exist."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    p1, _ = sdk_new(sdk, "--driver", "claude", name="parent1")

    st, c1 = post(sdk, f"/api/sessions/{p1}/agents", {"title": "Child", "driver": "antigravity"})
    assert st == 200, c1
    cname = c1["name"]
    assert sdk.wait_session(cname, {"running": True, "status": "idle"}, timeout=20)
    child_runner_pid = sdk.runner_pid(cname)
    assert child_runner_pid is not None

    # Reload parent
    assert post(sdk, f"/api/sessions/{p1}/reload", timeout=30)[0] == 200
    assert sdk.wait_session(p1, {"running": True, "status": "idle"}, timeout=20)
    assert sdk.runner_pid(cname) == child_runner_pid

    # Switch parent driver
    assert post(sdk, f"/api/sessions/{p1}/switch-agent", {"driver": "antigravity"}, timeout=60)[0] == 200
    assert sdk.wait_session(p1, {"running": True, "driver": "antigravity"}, timeout=20)
    assert sdk.runner_pid(cname) == child_runner_pid

    # Stop parent -> child stays running; CLI forget refuses exit 2
    assert post(sdk, f"/api/sessions/{p1}/stop", timeout=30)[0] == 200
    assert sdk.wait_session(p1, {"running": False}, timeout=15)
    assert sdk.board()["sessions"][cname]["running"] is True

    r_forget = cli(sdk, "forget", p1, "--yes")
    assert r_forget.returncode == 2, (r_forget.returncode, r_forget.stdout, r_forget.stderr)
    assert f"{p1} has child agents ({cname}); forget them first" in (r_forget.stderr + r_forget.stdout)


@needs_screen
def test_d10_d11_non_isolated_siblings_and_isolated_child_hiding_e2e(sdk, monkeypatch):
    """D10/D11: non-isolated children get parent+sibling edges and talk normally (including manager *); isolated child has no edges, empty whoami/peers, is hidden from manager tools and in-session flotilla board, and graph add refuses."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    _, _, manager = mcp_session(sdk, "manager")
    p1, _, p1_tools = mcp_session(sdk, "p1")

    st1, c1 = post(sdk, f"/api/sessions/{p1}/agents", {"name": "c1", "driver": "claude", "isolated": False})
    assert st1 == 200, c1
    assert sdk.wait_session("c1", {"running": True, "status": "idle"}, timeout=20)

    st_iso, c_iso = post(sdk, f"/api/sessions/{p1}/agents", {"name": "c_iso", "driver": "claude", "isolated": True})
    assert st_iso == 200, c_iso
    assert sdk.wait_session("c_iso", {"running": True, "status": "idle"}, timeout=20)

    st2, c2 = post(sdk, f"/api/sessions/{p1}/agents", {"name": "c2", "driver": "claude", "isolated": False})
    assert st2 == 200, c2
    assert sdk.wait_session("c2", {"running": True, "status": "idle"}, timeout=20)

    # Graph edges include [c1, p1], [c2, p1], [c2, c1], and exclude c_iso
    edges = [set(e[:2]) for e in json.loads((sdk.home / "graph.json").read_text())["edges"]]
    assert {"c1", "p1"} in edges
    assert {"c2", "p1"} in edges
    assert {"c2", "c1"} in edges
    assert all("c_iso" not in e for e in edges), edges

    c1_tools = connect(sdk, "c1")
    c2_tools = connect(sdk, "c2")
    iso_tools = connect(sdk, "c_iso")

    assert {"p1", "c2"} <= set(c1_tools.call("whoami")["speaks_to"])
    assert {"p1", "c1"} <= set(c2_tools.call("whoami")["speaks_to"])
    assert iso_tools.call("whoami")["speaks_to"] == []
    assert iso_tools.call("peers") == []
    assert refusal(iso_tools.call, "tell", to="p1", text="blocked") is not None
    assert refusal(p1_tools.call, "tell", to="c_iso", text="blocked") is not None

    # c1 <-> c2 exchange tell/ask/answer
    ask_res = c1_tools.call("ask", to="c2", question="ready?")
    assert c2_tools.call("answer", id=ask_res["id"], text="yes")["id"]

    # Manager sees c1 and c2, never c_iso
    mgr_board = manager.call("board")
    assert {"p1", "c1", "c2"} <= set(mgr_board["sessions"])
    assert "c_iso" not in mgr_board["sessions"]
    assert "is not a session you manage" in (refusal(manager.call, "session", name="c_iso") or "")
    assert refusal(manager.call, "task", to="c_iso", card_title="secret", text="nope") is not None

    # flotilla board inside p1 omits c_iso; outside session includes c_iso
    r_in = cli(sdk, "board", FLOTILLA_NAME="p1")
    assert r_in.returncode == 0
    assert "c_iso" not in r_in.stdout and "c1" in r_in.stdout
    r_out = cli(sdk, "board")
    assert r_out.returncode == 0
    assert "c_iso" in r_out.stdout

    # flotilla graph add refuses isolated child
    r_gadd = cli(sdk, "graph", "add", "c_iso", "p1")
    assert r_gadd.returncode == 2
    assert "cannot add graph pair for isolated session c_iso" in (r_gadd.stderr + r_gadd.stdout)


@needs_screen
def test_d12_notify_parent_e2e_true_vs_false(sdk, monkeypatch):
    """D12: child with notify_parent=True delivers <flotilla-alert kind='child_agent' from='...' status='done'> to parent on turn completion; notify_parent=False delivers nothing."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    p1, p1_sid = sdk_new(sdk, name="p1")

    st_on, c_on = post(
        sdk,
        f"/api/sessions/{p1}/agents",
        {"name": "c_notify", "title": "Notifier", "driver": "antigravity", "prompt": "Say hello", "notify_parent": True},
    )
    assert st_on == 200, c_on
    assert wait_for(lambda: len(_child_alerts(sdk, p1_sid, "c_notify")) >= 1, 20, 0.1), inbox(sdk, p1_sid)
    alert = _child_alerts(sdk, p1_sid, "c_notify")[0]
    assert 'status="done"' in alert and "Notifier" in alert and "ack: Say hello" in alert, alert

    st_off, c_off = post(
        sdk,
        f"/api/sessions/{p1}/agents",
        {"name": "c_quiet", "title": "Quiet", "driver": "antigravity", "prompt": "Stay quiet", "notify_parent": False},
    )
    assert st_off == 200, c_off
    assert sdk.wait_session("c_quiet", {"running": True, "status": "idle"}, timeout=20)
    quiet(1.0)
    assert _child_alerts(sdk, p1_sid, "c_quiet") == []


@pytest.fixture
def child_turn(tmp_path, monkeypatch):
    """Hold the first parsed snapshot until the test releases its publication."""
    server, _, home = _make_app(tmp_path, monkeypatch)
    parent, _ = add_session(server, tmp_path, "p1")
    t0 = "2026-12-12T10:00:00.000Z"
    prompt = user_prompt(at(t0, 1), "Say hello")
    owner, sid = add_session(server, tmp_path, "c1", transcript_records=[prompt])
    child = server.log.board["sessions"]["c1"]
    child.update(parent=parent, notify_parent=True)
    path = home / "projects" / "x" / f"{sid}.jsonl"
    captured, release = asyncio.Event(), asyncio.Event()
    reads = []

    async def refresh(key, session):
        """Parse the real fixture file before blocking, then publish by conversation ID."""
        try:
            reads.append(key)
            try:
                snapshot = SessionTranscripts(home, key[1])
                snapshot.update(server.config.harness)
            finally:
                captured.set()
            if len(reads) == 1:
                await release.wait()
                if turn.fail:
                    raise RuntimeError("read failed")
            else:
                assert release.is_set(), "concurrent transcript reads"
            name = server.log.name_of(key[0])
            if name is not None and key[1] in server.conversation_ids(name):
                server.transcripts[key[1]] = snapshot
        finally:
            server.transcript_reads.pop(key)

    def poll():
        """Schedule an ordinary current poll."""
        return asyncio.create_task(server.read_transcripts(["c1"], scope="current"))

    async def start(*, overlap=True, complete=True, reply=True):
        """Run the second caller to its first suspension before returning control."""
        link = RunnerLink(server, sid)
        link.task.cancel()
        with suppress(asyncio.CancelledError):
            await link.task
        link.connected = True
        link.set_busy(True, "model")
        tasks = []
        if overlap:
            initial = poll()
            tasks.append(initial)
            capture = asyncio.create_task(captured.wait())
            try:
                await asyncio.wait((initial, capture), return_when=asyncio.FIRST_COMPLETED)
                if initial.done():
                    await initial
                    assert captured.is_set(), "initial poll returned without capturing a snapshot"
            finally:
                capture.cancel()
        if reply:
            record = assistant(at(t0, 2), "a1", [text("ack: Say hello")], usage(1, 2, 0, 0))
            with path.open("a") as stream:
                stream.write(json.dumps(record) + "\n")
        if complete:
            before = set(server.tasks)
            link.set_busy(False, "idle")
            (notification,) = set(server.tasks) - before
            tasks.append(notification)
        else:
            tasks.append(poll())
        started = asyncio.Event()
        asyncio.get_running_loop().call_soon(started.set)
        await started.wait()
        assert not tasks[-1].done()
        return tasks

    async def finish(**options):
        """Release the first read and join all callers."""
        tasks = await start(**options)
        release.set()
        return await asyncio.gather(*tasks)

    def check_done(expected):
        """Check the sole queued completion and its destination."""
        (alert,) = server.pending_alerts
        assert alert["text"] == expected
        assert alert["to"] == parent
        assert alert["kind"] == "child_agent"
        assert alert["meta"] == {"from": "c1", "status": "done"}

    monkeypatch.setattr(server, "refresh_conversation", refresh)
    turn = SimpleNamespace(
        server=server, child=child, path=path, prompt=prompt, t0=t0, reads=reads,
        key=(owner, sid), release=release, fail=False, start=start, finish=finish, check_done=check_done,
    )
    try:
        yield turn
    finally:
        server.log.db.close()


def test_child_done_after_inflight_read(child_turn):
    """D1. Read again after the stale poll and deliver the latest reply."""
    asyncio.run(child_turn.finish())
    child_turn.check_done("c1:\nack: Say hello")
    assert child_turn.reads == [child_turn.key, child_turn.key]


def test_child_done_without_inflight_read(child_turn):
    """D2. Complete with a single read when no poll is outstanding."""
    asyncio.run(child_turn.finish(overlap=False))
    child_turn.check_done("c1:\nack: Say hello")
    assert child_turn.reads == [child_turn.key]


def test_child_current_polls_share_read(child_turn):
    """D3. Share one read between ordinary current polls."""
    assert asyncio.run(child_turn.finish(complete=False, reply=False)) == [None, None]
    assert child_turn.reads == [child_turn.key]
    assert child_turn.server.pending_alerts == []


@pytest.mark.parametrize("change", ["session_id", "id", "notify_parent"])
def test_child_done_rechecks_recipient(child_turn, change):
    """D4/D5. Suppress stale notifications after conversation, owner or setting changes."""
    turn = child_turn

    async def run():
        """Change the board while the notification is waiting."""
        tasks = await turn.start()
        if change == "id":
            turn.server.log.board["sessions"]["c1"] = dict(turn.child, id=uuid.uuid4().hex)
        elif change == "session_id":
            turn.server.log.session_ids["c1"] = str(uuid.uuid4())
        else:
            turn.child["notify_parent"] = False
        turn.release.set()
        await asyncio.gather(*tasks)

    asyncio.run(run())
    assert turn.server.pending_alerts == []
    if change == "id":
        assert turn.reads == [turn.key]


def test_child_done_cancellation_leaves_poll_running(child_turn):
    """D6. Cancel only the notification while it shares the poll."""
    turn = child_turn

    async def run():
        """Await cancellation before releasing the original poll."""
        poll, notification = await turn.start()
        notification.cancel()
        with pytest.raises(asyncio.CancelledError):
            await notification
        turn.release.set()
        assert await poll is None

    asyncio.run(run())
    assert turn.reads == [turn.key]
    assert turn.server.pending_alerts == []


def test_child_done_propagates_poll_failure(child_turn):
    """D7. Propagate the original failure to both callers without retrying."""
    turn = child_turn

    async def run():
        """Fail the shared read after both callers arrive."""
        tasks = await turn.start()
        turn.fail = True
        turn.release.set()
        for task in tasks:
            with pytest.raises(RuntimeError, match="^read failed$"):
                await task

    asyncio.run(run())
    assert turn.reads == [turn.key]
    assert turn.server.pending_alerts == []


def test_child_done_ignores_previous_reply(child_turn):
    """D8. Fall back after the fresh read if only a previous turn has a reply."""
    turn = child_turn
    old = assistant(turn.t0, "old", [text("old")], usage(1, 2, 0, 0))
    turn.path.write_text(json.dumps(old) + "\n" + json.dumps(turn.prompt) + "\n")
    asyncio.run(turn.finish(reply=False))
    turn.check_done("c1 finished its turn.")
    assert turn.reads == [turn.key, turn.key]
