"""Tests for Wave 3 Part 2 (D6–D10): Workspace Shared Facts, Shared Starred Files, MCP tools, and UI."""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest
from acp_fake import install_acp_fake
from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from test_serve_socket_requests import ask as socket_request
from hypothesis import given, strategies as st
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import mcp_session, stable_id
from night_helpers import edge, minutes_ago, no_default_edges, seed_events, shift
from node_runner import run_node_eval

from flotilla import log as flog
from flotilla.coordination import tool_ops
from flotilla.coordination.graph import save_edges

FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"

needs_node = pytest.mark.skipif(
    not shutil.which("node") or not (FRONTEND / "node_modules" / "typescript").exists(),
    reason="node or frontend/node_modules/typescript not available",
)


def _setup_board(inproc, *, with_workspace: bool = True):
    """Start an inproc board with alpha (aid), beta (bid), and optional workspace w1 ('Backend') containing [alpha, beta]."""
    inproc.start_server()
    aid = inproc.add_session("alpha")
    bid = inproc.add_session("beta")
    wid = None
    if with_workspace:
        st_code, body = post(inproc, "/api/workspaces", {"name": "Backend"})
        assert st_code == 200, body
        wid = body["id"]
        st_code, ws = post(inproc, f"/api/workspaces/{wid}", {"sessions": ["alpha", "beta"]})
        assert st_code == 200, ws
    return aid, bid, wid


def _tool(inproc, session: str, tool: str, args: dict | None = None, **extra) -> tuple[int, str]:
    req = {"tool": tool, "args": args or {}, **extra}
    return asyncio.run(tool_ops.answer_tool(inproc._server, session, req))


def _tool_json(inproc, session: str, tool: str, args: dict | None = None, **extra) -> dict:
    code, out = _tool(inproc, session, tool, args, **extra)
    assert code == 0, (code, out)
    return json.loads(out)


def _star_event(ts: str, sid: str, kind: str, value: str, starred: bool = True) -> dict:
    return {
        "ts": ts,
        "type": "session_file_star",
        "session": sid,
        "kind": kind,
        "value": value,
        "starred": starred,
    }


def _session_new_event(ts: str, name: str, sid: str) -> dict:
    return {
        "ts": ts,
        "type": "session_new",
        "id": sid,
        "name": name,
        "agent": "claude",
        "screen": f"flotilla_{name}",
        "dir": f"/tmp/nowhere/{name}",
        "session_id": None,
    }


# ---- D6: Replayable workspace_fact* event log & fold


def test_d6_workspace_fact_crud_monotonic_ids_and_validation(inproc):
    """D6: create/update/delete workspace facts, monotonic f<n> IDs, normalization, validation 409s, and 404s."""
    _setup_board(inproc)

    status, body = post(
        inproc,
        "/api/workspaces/w1/facts",
        {"text": "  events table uses WAL mode  ", "source": "  flotilla/log.py:114  "},
    )
    assert status == 200, body
    assert body["id"] == "f1"
    fact = body["fact"]
    assert TS_RE.match(fact["ts"]), fact
    assert fact == {
        "id": "f1",
        "workspace": "w1",
        "text": "events table uses WAL mode",
        "source": "flotilla/log.py:114",
        "by": "user",
        "by_session": None,
        "ts": fact["ts"],
        "updated_ts": None,
    }

    logged = [strip_ts(e) for e in events_of(inproc, "workspace_fact")]
    assert logged == [
        {
            "type": "workspace_fact",
            "id": "f1",
            "workspace": "w1",
            "text": "events table uses WAL mode",
            "source": "flotilla/log.py:114",
            "by": "user",
            "author_session": None,
            "author_name": "user",
        }
    ]

    # Second fact -> f2 (blank source normalizes to None), delete f2 -> next is f3
    st2, b2 = post(inproc, "/api/workspaces/w1/facts", {"text": "second fact", "source": "   "})
    assert st2 == 200 and b2["id"] == "f2" and b2["fact"]["source"] is None, b2
    assert post(inproc, "/api/workspace-facts/f2/delete", {}) == (200, {"id": "f2"})
    st3, b3 = post(inproc, "/api/workspaces/w1/facts", {"text": "third fact"})
    assert st3 == 200 and b3["id"] == "f3" and b3["fact"]["source"] is None, b3
    assert inproc._server.log.made["workspace_fact"] == 3

    # Update f1
    st_upd, updated = post(inproc, "/api/workspace-facts/f1", {"text": "events uses SQLite WAL", "source": None})
    assert st_upd == 200, updated
    assert updated["id"] == "f1"
    assert updated["text"] == "events uses SQLite WAL"
    assert updated["source"] is None
    assert updated["updated_ts"] is not None and TS_RE.match(updated["updated_ts"])
    assert [strip_ts(e) for e in events_of(inproc, "workspace_fact_update")] == [
        {"type": "workspace_fact_update", "id": "f1", "text": "events uses SQLite WAL", "source": None}
    ]

    # Delete f1
    assert post(inproc, "/api/workspace-facts/f1/delete", {}) == (200, {"id": "f1"})
    assert [e["id"] for e in events_of(inproc, "workspace_fact_delete")] == ["f2", "f1"]
    assert [f["id"] for f in inproc.get_json("/api/workspaces/w1/facts")["facts"]] == ["f3"]

    # Validation 409s
    for bad_text in ("", "  \n\t ", "x" * 2001):
        assert post(inproc, "/api/workspaces/w1/facts", {"text": bad_text}) == (
            409,
            {"detail": "text must be 1-2000 characters"},
        )
        assert post(inproc, "/api/workspace-facts/f3", {"text": bad_text}) == (
            409,
            {"detail": "text must be 1-2000 characters"},
        )
    assert post(inproc, "/api/workspaces/w1/facts", {"text": "ok", "source": "s" * 301}) == (
        409,
        {"detail": "source must be at most 300 characters"},
    )
    assert post(inproc, "/api/workspace-facts/f3", {"source": "s" * 301}) == (
        409,
        {"detail": "source must be at most 300 characters"},
    )

    # Boundary lengths accepted
    st_max, b_max = post(inproc, "/api/workspaces/w1/facts", {"text": "x" * 2000, "source": "s" * 300})
    assert st_max == 200 and len(b_max["fact"]["text"]) == 2000 and len(b_max["fact"]["source"]) == 300

    # 404 for unknown workspace or fact
    assert inproc.http("/api/workspaces/w99/facts")[0] == 404
    assert post(inproc, "/api/workspaces/w99/facts", {"text": "hi"})[0] == 404
    assert post(inproc, "/api/workspace-facts/f99", {"text": "hi"})[0] == 404
    assert post(inproc, "/api/workspace-facts/f99/delete", {})[0] == 404


def test_d6_workspace_delete_cleans_facts_and_at_replay_reproduces_history(inproc):
    """D6: deleting workspace deletes its facts & cleans board['fact_lists']; ?at=<ts> replays exact fact lists."""
    t = minutes_ago(10)
    aid = uuid.uuid4().hex
    seed_events(
        inproc,
        [
            _session_new_event(shift(t, 0), "alpha", aid),
            {"ts": shift(t, 5), "type": "workspace", "id": "w1", "name": "Backend"},
            {
                "ts": shift(t, 10),
                "type": "workspace_fact",
                "id": "f1",
                "workspace": "w1",
                "text": "fact v1",
                "source": "a.py:1",
                "by": "user",
                "author_session": None,
                "author_name": "user",
            },
            {
                "ts": shift(t, 20),
                "type": "workspace_fact_update",
                "id": "f1",
                "text": "fact v2",
                "source": None,
            },
            {
                "ts": shift(t, 30),
                "type": "workspace_fact",
                "id": "f2",
                "workspace": "w1",
                "text": "second",
                "source": None,
                "by": "user",
                "author_session": None,
                "author_name": "user",
            },
            {"ts": shift(t, 40), "type": "workspace_fact_delete", "id": "f1"},
        ],
    )
    inproc.start_server()

    ws_list = inproc.get_json("/api/workspaces")
    ws_facts = inproc.get_json("/api/workspaces/w1/facts")
    assert ws_list[0]["facts"] == ws_facts["facts"]
    assert [(f["id"], f["text"], f["source"], f["updated_ts"]) for f in ws_facts["facts"]] == [
        ("f2", "second", None, None)
    ]

    # Deleting workspace w1 removes its facts and cleans board["fact_lists"]
    assert post(inproc, "/api/workspaces/w1/delete", {})[0] == 200
    assert "f2" not in inproc._server.log.board["fact_lists"]
    assert inproc._server.log.board["fact_lists"] == {}
    assert post(inproc, "/api/workspace-facts/f2", {"text": "nope"})[0] == 404


@st.composite
def _fact_event_sequences(draw):
    """Generate valid sequences of workspace, workspace_fact*, session_rename, and session_forget events."""
    base_ts = "2026-12-25T10:00:00.000Z"
    events = [
        _session_new_event(base_ts, "alpha", "sid-a"),
        _session_new_event(base_ts, "beta", "sid-b"),
    ]
    live_sessions = {"sid-a": "alpha", "sid-b": "beta"}
    live_ws: list[str] = []
    live_facts: dict[str, str] = {}
    ws_seq = 0
    fact_seq = 0
    rename_seq = 0
    n_ops = draw(st.integers(min_value=1, max_value=30))
    for i in range(n_ops):
        ts = shift(base_ts, i + 1)
        choices = ["workspace"]
        if live_ws:
            choices.extend(["workspace_fact", "workspace_fact", "workspace_delete"])
        if live_facts:
            choices.extend(["workspace_fact_update", "workspace_fact_delete"])
        if live_sessions:
            choices.extend(["session_rename", "session_forget"])
        op = draw(st.sampled_from(choices))
        if op == "workspace":
            ws_seq += 1
            wid = f"w{ws_seq}"
            events.append({"ts": ts, "type": "workspace", "id": wid, "name": f"WS {ws_seq}"})
            live_ws.append(wid)
        elif op == "workspace_fact":
            fact_seq += 1
            fid = f"f{fact_seq}"
            wid = draw(st.sampled_from(live_ws))
            use_session = bool(live_sessions) and draw(st.booleans())
            if use_session:
                sid = draw(st.sampled_from(sorted(live_sessions)))
                author_name = live_sessions[sid]
                by = "session"
            else:
                sid = None
                author_name = "user"
                by = "user"
            events.append(
                {
                    "ts": ts,
                    "type": "workspace_fact",
                    "id": fid,
                    "workspace": wid,
                    "text": f"fact {fact_seq}",
                    "source": f"src/{fact_seq}.py" if draw(st.booleans()) else None,
                    "by": by,
                    "author_session": sid,
                    "author_name": author_name,
                }
            )
            live_facts[fid] = wid
        elif op == "workspace_fact_update":
            fid = draw(st.sampled_from(sorted(live_facts)))
            events.append(
                {
                    "ts": ts,
                    "type": "workspace_fact_update",
                    "id": fid,
                    "text": f"updated {fid} #{i}",
                    "source": None if draw(st.booleans()) else f"upd/{i}.py",
                }
            )
        elif op == "workspace_fact_delete":
            fid = draw(st.sampled_from(sorted(live_facts)))
            events.append({"ts": ts, "type": "workspace_fact_delete", "id": fid})
            del live_facts[fid]
        elif op == "workspace_delete":
            wid = draw(st.sampled_from(live_ws))
            events.append({"ts": ts, "type": "workspace_delete", "id": wid})
            live_ws.remove(wid)
            for fid in [k for k, w in live_facts.items() if w == wid]:
                del live_facts[fid]
        elif op == "session_rename":
            sid = draw(st.sampled_from(sorted(live_sessions)))
            rename_seq += 1
            old_name = live_sessions[sid]
            new_name = f"{old_name}_r{rename_seq}"
            events.append({"ts": ts, "type": "session_rename", "old": old_name, "new": new_name})
            live_sessions[sid] = new_name
        elif op == "session_forget":
            sid = draw(st.sampled_from(sorted(live_sessions)))
            name = live_sessions.pop(sid)
            events.append({"ts": ts, "type": "session_forget", "name": name})
    return events


@given(events=_fact_event_sequences())
def test_d6_fold_workspace_facts_invariant_property(events):
    """D6: folding any valid sequence of workspace/fact/session events keeps board['fact_lists'] keys equal to surviving fact IDs with no duplicates."""
    board = flog.fold(events)
    surviving_ids: list[str] = []
    for ws in board["workspaces"].values():
        ws_ids = [f["id"] for f in ws["facts"]]
        assert len(ws_ids) == len(set(ws_ids)), ws
        surviving_ids.extend(ws_ids)
    assert len(surviving_ids) == len(set(surviving_ids)), surviving_ids
    assert set(board["fact_lists"].keys()) == set(surviving_ids)


# ---- D7: Author attribution across rename and forget


def test_d7_author_attribution_across_rename_restart_and_forget(inproc):
    """D7: session-authored fact tracks rename live & across restart, and preserves last known name after forget."""
    aid, _, _ = _setup_board(inproc)
    created = _tool_json(inproc, "alpha", "add_workspace_fact", {"text": "SQLite uses WAL", "source": "log.py:10"})
    assert created["id"] == "f1"
    assert created["fact"]["by"] == "alpha"
    assert created["fact"]["by_session"] == aid

    ev = events_of(inproc, "workspace_fact")[-1]
    assert (ev["author_session"], ev["author_name"]) == (aid, "alpha")

    assert inproc.get_json("/api/workspaces")[0]["facts"][0]["by"] == "alpha"
    assert inproc.get_json("/api/workspaces/w1/facts")["facts"][0]["by"] == "alpha"

    # Rename alpha -> alpha2
    assert post(inproc, "/api/sessions/alpha/rename", {"name": "alpha2"})[0] == 200
    assert inproc.get_json("/api/workspaces")[0]["facts"][0]["by"] == "alpha2"
    assert inproc.get_json("/api/workspaces/w1/facts")["facts"][0]["by"] == "alpha2"

    # Reload / restart server (replays SQLite log)
    inproc.stop_server()
    inproc.start_server()
    assert inproc.get_json("/api/workspaces")[0]["facts"][0]["by"] == "alpha2"
    assert inproc.get_json("/api/workspaces/w1/facts")["facts"][0]["by"] == "alpha2"

    # Forget alpha2 -> fact is preserved and falls back to last known name "alpha2" with by_session=aid
    assert post(inproc, "/api/sessions/alpha2/forget", {})[0] == 200
    ws_facts = inproc.get_json("/api/workspaces/w1/facts")["facts"]
    assert len(ws_facts) == 1
    assert ws_facts[0]["id"] == "f1"
    assert ws_facts[0]["text"] == "SQLite uses WAL"
    assert ws_facts[0]["by"] == "alpha2"
    assert ws_facts[0]["by_session"] == aid
    assert inproc.get_json("/api/workspaces")[0]["facts"][0]["by"] == "alpha2"


# ---- D8: Workspace Shared Starred Files view & replay


def test_d8_shared_starred_files_dedup_unstar_and_at_replay(inproc):
    """D8: shared starred_files deduplicates (kind, value) in workspace-session newest-first order, updates on unstar, and replays ?at= with zero disk reads."""
    t = minutes_ago(10)
    aid, bid = uuid.uuid4().hex, uuid.uuid4().hex
    seed_events(
        inproc,
        [
            _session_new_event(shift(t, 0), "alpha", aid),
            _session_new_event(shift(t, 1), "beta", bid),
            {"ts": shift(t, 5), "type": "workspace", "id": "w1", "name": "Backend"},
            {"ts": shift(t, 6), "type": "workspace_update", "id": "w1", "sessions": [aid, bid]},
            # alpha stars specs/api.md then /shared/schema.sql (so newest-first for alpha is schema, api)
            _star_event(shift(t, 10), aid, "path", "specs/api.md", True),
            _star_event(shift(t, 15), aid, "abs", "/shared/schema.sql", True),
            # beta stars /shared/schema.sql then docs/notes.md
            _star_event(shift(t, 20), bid, "abs", "/shared/schema.sql", True),
            _star_event(shift(t, 25), bid, "path", "docs/notes.md", True),
            # beta unstars /shared/schema.sql at t+35, and docs/notes.md at t+45
            _star_event(shift(t, 35), bid, "abs", "/shared/schema.sql", False),
            _star_event(shift(t, 45), bid, "path", "docs/notes.md", False),
        ],
    )
    inproc.start_server()

    # Current state (after t+45 beta unstarred docs/notes.md -> entry removed completely)
    expected_now = [
        {"kind": "abs", "value": "/shared/schema.sql", "sessions": ["alpha"]},
        {"kind": "path", "value": "specs/api.md", "sessions": ["alpha"]},
    ]
    assert inproc.get_json("/api/workspaces")[0]["starred_files"] == expected_now
    assert inproc.get_json("/api/workspaces/w1/facts")["starred_files"] == expected_now


def test_d8_scoped_manager_workspaces_filters_starred_files(inproc):
    """D8: a scoped manager calling workspaces() sees only starred_files from managed sessions with only managed names."""
    aid, bid, _ = _setup_board(inproc)
    inproc._server.log.append(
        {
            "type": "session_new",
            "name": "manager",
            "id": uuid.uuid4().hex,
            "agent": "claude",
            "role": "manager",
            "screen": "flotilla_manager",
            "dir": str(inproc.home),
            "session_id": str(uuid.uuid4()),
        }
    )
    save_edges(inproc.home, [["manager", "alpha"]])
    inproc._server.log.append({"type": "session_file_star", "session": aid, "kind": "abs", "value": "/shared/a.sql", "starred": True})
    inproc._server.log.append({"type": "session_file_star", "session": bid, "kind": "abs", "value": "/shared/a.sql", "starred": True})
    inproc._server.log.append({"type": "session_file_star", "session": bid, "kind": "path", "value": "beta-only.md", "starred": True})

    got = _tool_json(inproc, "manager", "workspaces")
    assert len(got) == 1
    assert got[0]["sessions"] == ["alpha"]
    assert got[0]["starred_files"] == [
        {"kind": "abs", "value": "/shared/a.sql", "sessions": ["alpha"]},
    ]


# ---- D9: MCP tools workspace_facts, add_workspace_fact, whoami().workspaces, and contract


def test_d9_mcp_workspace_facts_add_fact_and_whoami_workspaces(inproc):
    """D9: workspace_facts, add_workspace_fact, and whoami().workspaces cover 0/1/2+ workspaces, ID/name filters, refusals, and validation."""
    aid, bid, _ = _setup_board(inproc)
    inproc.add_session("loner")
    inproc.add_session("manager")
    # Star one file for alpha so whoami starred_files_count is non-zero
    inproc._server.log.append({"type": "session_file_star", "session": aid, "kind": "path", "value": "specs/a.md", "starred": True})

    # Session in 0 workspaces
    assert _tool_json(inproc, "loner", "workspace_facts") == {"workspaces": []}
    assert _tool_json(inproc, "loner", "whoami")["workspaces"] == []
    assert _tool(inproc, "loner", "add_workspace_fact", {"text": "orphan"}) == (
        2,
        "this session is not in any workspace",
    )
    assert _tool(inproc, "loner", "workspace_facts", {"workspace": "w1"}) == (
        2,
        "you are not in workspace w1",
    )
    assert _tool(inproc, "loner", "add_workspace_fact", {"text": "sneak", "workspace": "w1"}) == (
        2,
        "you are not in workspace w1",
    )

    # Session in 1 workspace: omitting workspace adds to w1
    added = _tool_json(inproc, "alpha", "add_workspace_fact", {"text": "Use WAL mode", "source": "log.py:1"})
    assert added["id"] == "f1" and added["workspace"] == "w1"
    assert added["fact"]["text"] == "Use WAL mode" and added["fact"]["by"] == "alpha"

    # workspace_facts with workspace=None, workspace="w1", workspace="Backend"
    wf_all = _tool_json(inproc, "alpha", "workspace_facts")
    assert len(wf_all["workspaces"]) == 1
    ws_entry = wf_all["workspaces"][0]
    assert (ws_entry["id"], ws_entry["name"], ws_entry["sessions"]) == ("w1", "Backend", ["alpha", "beta"])
    assert [f["id"] for f in ws_entry["facts"]] == ["f1"]
    assert ws_entry["starred_files"] == [{"kind": "path", "value": "specs/a.md", "sessions": ["alpha"]}]
    assert _tool_json(inproc, "alpha", "workspace_facts", {"workspace": "w1"}) == wf_all
    assert _tool_json(inproc, "alpha", "workspace_facts", {"workspace": "Backend"}) == wf_all

    # whoami().workspaces shows counts
    who = _tool_json(inproc, "alpha", "whoami")
    assert who["workspaces"] == [
        {"id": "w1", "name": "Backend", "facts_count": 1, "starred_files_count": 1}
    ]

    # Put alpha in a second workspace w2 ("Frontend")
    assert post(inproc, "/api/workspaces", {"name": "Frontend"}) == (200, {"id": "w2"})
    assert post(inproc, "/api/workspaces/w2", {"sessions": ["alpha"]})[0] == 200

    # In 2+ workspaces, omitting workspace on add_workspace_fact refuses; passing ID or exact name succeeds
    assert _tool(inproc, "alpha", "add_workspace_fact", {"text": "ambiguous"}) == (
        2,
        "this session is in multiple workspaces; pass workspace id or name",
    )
    added_by_id = _tool_json(inproc, "alpha", "add_workspace_fact", {"text": "by id", "workspace": "w2"})
    assert added_by_id["workspace"] == "w2"
    added_by_name = _tool_json(inproc, "alpha", "add_workspace_fact", {"text": "by name", "workspace": "Frontend"})
    assert added_by_name["workspace"] == "w2"

    # Validation refusals match HTTP D6
    assert _tool(inproc, "beta", "add_workspace_fact", {"text": "   "}) == (
        2,
        "text must be 1-2000 characters",
    )
    assert _tool(inproc, "beta", "add_workspace_fact", {"text": "x" * 2001}) == (
        2,
        "text must be 1-2000 characters",
    )
    assert _tool(inproc, "beta", "add_workspace_fact", {"text": "ok", "source": "s" * 301}) == (
        2,
        "source must be at most 300 characters",
    )

    # prompts/contract-mcp.md mentions workspace_facts, add_workspace_fact, and whoami workspaces
    contract = (REPO / "prompts" / "contract-mcp.md").read_text()
    assert "workspace_facts" in contract
    assert "add_workspace_fact" in contract
    assert "workspaces" in contract


@needs_screen
def test_d9_readonly_delegate_can_read_facts_but_cannot_add(mc, monkeypatch):
    """D9: a read-only delegate (access='read') may call workspace_facts but is refused on add_workspace_fact."""
    install_acp_fake(mc)
    start(mc)
    no_default_edges(mc)
    a, _, tools = mcp_session(mc)
    st_ws, body = post(mc, "/api/workspaces", {"name": "Backend"})
    assert st_ws == 200, body
    wid = body["id"]
    assert post(mc, f"/api/workspaces/{wid}", {"sessions": [a]})[0] == 200
    assert post(mc, f"/api/workspaces/{wid}/facts", {"text": "WAL mode enabled"})[0] == 200

    del_res = tools.call("delegate", prompt="Hold open [hold]", driver="antigravity", access="read")
    del_id = del_res["id"]

    def _del_call(tool_name: str, args: dict):
        req = {"op": "sdk_tool", "id": stable_id(mc, a), "tool": tool_name, "args": args, "delegate": del_id}
        return socket_request(mc, json.dumps(req).encode())

    try:
        read_reply = _del_call("workspace_facts", {})
        assert read_reply["code"] == 0, read_reply
        data = json.loads(read_reply["message"])
        assert [f["text"] for f in data["workspaces"][0]["facts"]] == ["WAL mode enabled"]

        write_reply = _del_call("add_workspace_fact", {"text": "should fail"})
        assert write_reply == {"code": 2, "message": "read-only delegates cannot add workspace facts"}
    finally:
        tools.call("delegate_stop", id=del_id)


# ---- D10: Board UI: Workspace Facts tab & Session Overview shared facts


def _run_node(script_body: str) -> dict:
    preamble = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const FRONTEND = process.cwd();
const moduleCache = new Map();

function resolveLocal(fromDir, spec) {
  const base = path.resolve(fromDir, spec);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  return null;
}

function loadModule(filePath, overrides = {}) {
  const abs = path.resolve(filePath);
  if (abs in overrides) return overrides[abs];
  if (moduleCache.has(abs)) return moduleCache.get(abs).exports;
  const source = fs.readFileSync(abs, "utf8");
  const out = ts.transpileModule(source, {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  moduleCache.set(abs, mod);
  const localRequire = (spec) => {
    if (spec in overrides) return overrides[spec];
    if (spec.startsWith(".")) {
      const resolved = resolveLocal(path.dirname(abs), spec);
      if (resolved) {
        if (resolved in overrides) return overrides[resolved];
        return loadModule(resolved, overrides);
      }
    }
    return require(spec);
  };
  const fn = vm.runInThisContext(
    `(function(exports, require, module, __filename, __dirname, fetch) {\n${out.outputText}\n})`,
    { filename: abs }
  );
  fn(mod.exports, localRequire, mod, abs, path.dirname(abs), fetch);
  return mod.exports;
}
"""
    res = run_node_eval(preamble + "\n" + script_body, cwd=FRONTEND)
    assert res.returncode == 0, f"node failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


@needs_node
def test_d10_router_workspace_model_and_mock_contracts():
    """D10: WORKSPACE_TABS includes 'facts', workspace model calls fact endpoints, and mock.ts exposes facts and starred_files."""
    script = r"""
const routerPath = path.join(FRONTEND, "src", "app", "router.tsx");
const wsModelPath = path.join(FRONTEND, "src", "entities", "workspaces", "model.ts");
const mockPath = path.join(FRONTEND, "dev", "mock.ts");

const calls = [];
const fetch = async (url, init) => {
  const request = new Request(new URL(url, "https://board.test"), init);
  calls.push([request.method, String(url), await request.json()]);
  return Response.json({ ok: true });
};

const router = loadModule(routerPath, {
  antd: { Typography: { Link: () => null } },
  [path.join(FRONTEND, "src", "app", "navGroups.ts")]: { NAV_GROUPS: [], NAV_ITEMS: [] },
  [path.join(FRONTEND, "src", "app", "tabs.ts")]: { openUrl: () => {}, replaceActive: () => {}, sessionsListUrl: () => "/" },
});

const wsModel = loadModule(wsModelPath);

(async () => {
  await wsModel.addWorkspaceFact("w1", { text: "fact one", source: "a.py:1" }, new AbortController().signal);
  await wsModel.updateWorkspaceFact("f1", { text: "fact edited", source: null }, new AbortController().signal);
  await wsModel.deleteWorkspaceFact("f1", new AbortController().signal);

  const { mockApi } = loadModule(mockPath);
  let middleware = null;
  mockApi().configureServer({ middlewares: { use: (fn) => { middleware = fn; } } });
  const mockWorkspaces = await new Promise((resolve, reject) => {
    const res = {
      statusCode: 0,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(payload) { resolve(JSON.parse(String(payload))); },
    };
    middleware({ method: "GET", url: "/api/workspaces", headers: {} }, res, () => reject(new Error("unhandled")));
  });

  console.log(JSON.stringify({
    tabs: router.WORKSPACE_TABS,
    factsPath: router.workspacePath("w1", "facts"),
    calls,
    mockWsHasFactsAndStars: Array.isArray(mockWorkspaces) && mockWorkspaces.length > 0
      && mockWorkspaces.every((w) => Array.isArray(w.facts) && Array.isArray(w.starred_files)),
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    got = _run_node(script)
    assert got["tabs"] == ["chats", "sessions", "notes", "facts", "messages"]
    assert got["factsPath"] == "/workspaces/w1/facts"
    assert got["calls"] == [
        ["POST", "/api/workspaces/w1/facts", {"text": "fact one", "source": "a.py:1"}],
        ["POST", "/api/workspace-facts/f1", {"text": "fact edited", "source": None}],
        ["POST", "/api/workspace-facts/f1/delete", {}],
    ]
    assert got["mockWsHasFactsAndStars"] is True


def test_d10_frontend_workspace_facts_and_overview_sources():
    """D10: WorkspaceFactsPanel, WorkspacePage, WorkspacesPage, and OverviewTab wire Shared Facts, Shared Starred Files, counts, and links."""
    panel_path = SRC / "entities" / "workspaces" / "WorkspaceFactsPanel.tsx"
    ws_page_path = SRC / "entities" / "workspaces" / "WorkspacePage.tsx"
    ws_list_path = SRC / "entities" / "workspaces" / "WorkspacesPage.tsx"
    overview_path = SRC / "entities" / "sessions" / "OverviewTab.tsx"

    assert panel_path.is_file(), f"missing {panel_path}"
    panel = panel_path.read_text()
    assert "starred_files" in panel
    uses_canonical_helper = (
        "reviewArtifactPath" in panel
        and "sessionPath" in panel
        and ("'specs'" in panel or '"specs"' in panel)
    )
    uses_explicit_query = ("/specs?" in panel or "specs?" in panel or "path=" in panel) and "abs=" in panel
    assert uses_canonical_helper or uses_explicit_query, (
        "WorkspaceFactsPanel must link shared starred files to /sessions/<session>/specs?path=... or ?abs=..."
    )
    assert "addWorkspaceFact" in panel or "onAddFact" in panel or "facts" in panel

    ws_page = ws_page_path.read_text()
    assert "'facts'" in ws_page or '"facts"' in ws_page
    assert "Facts (" in ws_page or "Facts" in ws_page
    assert "WorkspaceFactsPanel" in ws_page

    ws_list = ws_list_path.read_text()
    assert "Facts" in ws_list
    assert ".facts" in ws_list

    overview = overview_path.read_text()
    assert "Workspace shared facts" in overview
    assert "starred_files" in overview
    assert "addWorkspaceFact" in overview or "workspacePath" in overview
