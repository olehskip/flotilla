"""specs/mcp-messages.md D1-D7: the `messages` board tool, symmetric `speaks_with` visibility, filters, dates, pagination."""

import asyncio
import json
import re
import uuid
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from conftest import REPO, needs_screen
from flotilla import control
from flotilla.coordination.graph import allows, expand, has_edge, save_edges, speaks_to, speaks_with
from flotilla.server import Config, Server
from flotilla.coordination.tool_ops import answer_tool, query_messages
from flotilla.coordination.tools import TOOLS, tools_for
from night_helpers import edge, no_default_edges
from sdk_fixtures import call_tool, sdk, sdk_new, start, tool_text  # noqa: F401


def make_server(
    tmp_path: Path,
    sessions: list[tuple[str, str]] | None = None,
    edges: list[list[str]] | None = None,
) -> Server:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    claude_home = tmp_path / "claude"
    claude_home.mkdir(exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    server = Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )
    if edges is not None:
        save_edges(home, edges)
    for idx, (name, role) in enumerate(sessions or ()):
        server.log.append({
            "ts": f"2026-11-15T00:00:{idx:02d}.000Z",
            "type": "session_new",
            "id": uuid.uuid4().hex,
            "name": name,
            "agent": "claude",
            "screen": f"flotilla_{name}",
            "dir": str(tmp_path / name),
            "session_id": None,
            "role": role,
        })
    return server


def log_flotilla(server: Server, ts: str, mid: str, sender: str, to: str, text: str, kind: str = "info") -> None:
    server.log.append({
        "ts": ts,
        "type": "message",
        "via": "flotilla",
        "id": mid,
        "from": sender,
        "to": to,
        "kind": kind,
        "card": None,
        "re": None,
        "text": text,
        "delivery": "inline",
        "channel": "mcp",
    })


def log_user(server: Server, ts: str, to: str, text: str) -> None:
    server.log.append({
        "ts": ts,
        "type": "message",
        "via": "user",
        "from": "user",
        "to": to,
        "text": text,
    })


def log_observed(
    server: Server,
    ts: str,
    sender: str | None,
    to: str,
    text: str,
    direction: str = "out",
    seen_in: str | None = None,
) -> None:
    server.log.append({
        "ts": ts,
        "type": "message",
        "seen_in": seen_in or (sender or to),
        "direction": direction,
        "from": sender,
        "to": to,
        "kind": "session",
        "summary": None,
        "text": text,
        "sent": ts,
    })


# ---- D1: tools schema & prompt

def test_messages_tool_schema_and_roles():
    """D1: tools_for(role) includes messages for worker, verifier, and manager with expected schema and defaults."""
    for role in ("worker", "verifier", "manager"):
        by_name = {t.name: t for t in tools_for(role)}
        assert "messages" in by_name, role
        tool = by_name["messages"]
        assert tool.description
        assert tool.schema == {
            "type": "object",
            "properties": {
                "sender": {"type": ["string", "null"]},
                "receiver": {"type": ["string", "null"]},
                "since": {"type": ["string", "null"]},
                "until": {"type": ["string", "null"]},
                "limit": {"type": "integer"},
                "cursor": {"type": ["string", "null"]},
            },
            "required": [],
        }
    _, params = TOOLS["messages"]
    assert {k: default for k, (_, default) in params.items()} == {
        "sender": None,
        "receiver": None,
        "since": None,
        "until": None,
        "limit": 50,
        "cursor": None,
    }


def test_contract_mcp_documents_messages_in_one_bullet():
    """D1: prompts/contract-mcp.md documents messages(sender, receiver, since, until, limit, cursor) in one bullet."""
    text = (REPO / "prompts" / "contract-mcp.md").read_text()
    bullets = [line for line in text.splitlines() if line.startswith("* ") and re.search(r"\bmessages\s*\(", line)]
    assert len(bullets) == 1, bullets
    bullet = bullets[0]
    for param in ("sender", "receiver", "since", "until", "limit", "cursor"):
        assert param in bullet, bullet


# ---- D2: empty/default call

def test_messages_default_call_returns_all_three_vias_newest_first(tmp_path):
    """D2: {} returns {"items", "next_cursor", "total"} with flotilla, claude, and user items newest first, limit 50."""
    server = make_server(tmp_path, [("a", "worker"), ("b", "worker")], edges=[["a", "b"]])
    log_flotilla(server, "2026-11-15T10:00:00.000Z", "m1", "a", "b", "via flotilla")
    log_observed(server, "2026-11-15T10:01:00.000Z", "b", "a", "via claude", direction="in", seen_in="a")
    log_user(server, "2026-11-15T10:02:00.000Z", "a", "via user")

    got = query_messages(server, "a", {})
    assert got["next_cursor"] is None
    assert got["total"] == 3
    assert [(i["via"], i["text"], i["sent"]) for i in got["items"]] == [
        ("user", "via user", "2026-11-15T10:02:00.000Z"),
        ("claude", "via claude", "2026-11-15T10:01:00.000Z"),
        ("flotilla", "via flotilla", "2026-11-15T10:00:00.000Z"),
    ]
    code, raw = asyncio.run(answer_tool(server, "a", {"tool": "messages", "args": {}}))
    assert code == 0 and json.loads(raw) == got


# ---- D3: symmetric speaks_with and visibility

def test_speaks_with_explicit_subagent_none_and_wildcards():
    """D3: speaks_with is symmetric, strips subagent suffix, handles None, and requires board sessions for *."""
    sessions = {"w1": {}, "w2": {}, "w3": {}}
    assert speaks_with([["w1", "*"]], "w1", None, sessions) is False
    assert speaks_with([["*", "w1"]], "w1", None, sessions) is False
    assert speaks_with([["w1", "w2"]], "w1", "w2", sessions) is True
    assert speaks_with([["w1", "w2"]], "w2", "w1", sessions) is True
    assert speaks_with([["w2", "w1"]], "w1", "w2", sessions) is True
    assert speaks_with([["w1", "w2"]], "w1", "w2/sub1", sessions) is True
    assert speaks_with([["w2", "w1"]], "w1", "w2/sub1", sessions) is True
    assert speaks_with([["w1", "w3"]], "w1", "w2/sub1", sessions) is False
    assert speaks_with([["w1", "*"]], "w1", "w2", sessions) is True
    assert speaks_with([["w1", "*"]], "w2", "w1", sessions) is True
    assert speaks_with([["w1", "*"]], "w1", "w2/sub1", sessions) is True
    assert speaks_with([["*", "w1"]], "w1", "w2", sessions) is True
    assert speaks_with([["*", "w1"]], "w2", "w1", sessions) is True
    assert speaks_with([["w1", "*"], ["*", "w1"]], "w1", "user", sessions) is False
    assert speaks_with([["w1", "*"], ["*", "w1"]], "w1", "external-peer", sessions) is False
    assert speaks_with([["w1", "*"], ["*", "w1"]], "w1", "external-peer/sub1", sessions) is False
    assert speaks_with([["w1", "*"]], "nonboard", "w1", sessions) is False
    assert speaks_with([["*", "*"]], "w1", "w2", sessions) is True
    assert speaks_with([["*", "*"]], "w1", "user", sessions) is False


NAME_ST = st.sampled_from(["a", "b", "c", "user", "ext"])
EDGE_END_ST = st.sampled_from(["a", "b", "c", "user", "ext", "*"])
EDGES_ST = st.lists(st.tuples(EDGE_END_ST, EDGE_END_ST).map(list), max_size=8)


@given(edges=EDGES_ST, a=NAME_ST, b=NAME_ST)
def test_speaks_with_symmetry_and_subagent_property(edges, a, b):
    """D3: speaks_with(edges, a, b, sessions) is always symmetric and treats b/sub like b."""
    sessions = {"a": {}, "b": {}, "c": {}}
    assert speaks_with(edges, a, b, sessions) == speaks_with(edges, b, a, sessions)
    assert speaks_with(edges, a, f"{b}/sub1", sessions) == speaks_with(edges, a, b, sessions)


def test_visibility_rules_for_worker_symmetric_wildcard_and_manager(tmp_path):
    """D3: non-manager sees involved, subagent, or symmetric speaks_with messages; * never exposes external-only pairs; a manager sees what its graph pairs reach (manager-scope S2)."""
    server = make_server(
        tmp_path,
        [("a", "worker"), ("b", "worker"), ("c", "worker"), ("d", "worker"), ("mgr", "manager")],
        edges=[["a", "b"], ["c", "d"], ["a", "*"]],
    )
    # Wait: remove ["a", "*"] first test strict explicit edge, then test wildcard separately below.
    save_edges(server.config.home, [["a", "b"], ["c", "d"]])

    log_flotilla(server, "2026-11-15T10:00:00.000Z", "m1", "a", "b", "a->b")
    log_flotilla(server, "2026-11-15T10:01:00.000Z", "m2", "b", "c", "b->c")
    log_observed(server, "2026-11-15T10:02:00.000Z", "b/sub1", "d", "bsub->d", seen_in="b/sub1")
    log_observed(server, "2026-11-15T10:03:00.000Z", "a/sub1", "c", "asub->c", seen_in="a/sub1")
    log_flotilla(server, "2026-11-15T10:04:00.000Z", "m3", "c", "d", "c->d")
    log_user(server, "2026-11-15T10:05:00.000Z", "a", "user->a")
    log_user(server, "2026-11-15T10:06:00.000Z", "b", "user->b")
    log_user(server, "2026-11-15T10:07:00.000Z", "c", "user->c")

    # a speaks with b (via [a, b]) and is involved in a, a/sub1: sees m1, m2, bsub->d, asub->c, user->a, user->b; NOT m3 or user->c
    got_a = [i["text"] for i in query_messages(server, "a", {})["items"]]
    assert got_a == ["user->b", "user->a", "asub->c", "bsub->d", "b->c", "a->b"]

    # b speaks with a symmetrically (via [a, b] even without [b, a]): sees user->a and asub->c too
    got_b = [i["text"] for i in query_messages(server, "b", {})["items"]]
    assert got_b == ["user->b", "user->a", "asub->c", "bsub->d", "b->c", "a->b"]

    # c speaks with d only: sees c->d, user->c, b->c, asub->c, bsub->d; NOT a->b, user->a, user->b
    got_c = [i["text"] for i in query_messages(server, "c", {})["items"]]
    assert got_c == ["user->c", "c->d", "asub->c", "bsub->d", "b->c"]

    # Wildcard ["a", "*"]: a sees board session pairs (c->d, user->c), NOT user->ext-only
    save_edges(server.config.home, [["a", "*"]])
    log_observed(server, "2026-11-15T10:08:00.000Z", "ext1", "ext2", "ext1->ext2", seen_in="a")
    log_user(server, "2026-11-15T10:09:00.000Z", "ext2", "user->ext2")
    got_a_wild = [i["text"] for i in query_messages(server, "a", {})["items"]]
    assert "c->d" in got_a_wild and "user->c" in got_a_wild
    assert "ext1->ext2" not in got_a_wild and "user->ext2" not in got_a_wild

    # Manager (specs/manager-scope.md S2) sees what its pairs reach: with no pairs, nothing of the board
    save_edges(server.config.home, [])
    assert query_messages(server, "mgr", {})["items"] == []
    # With [mgr, *] it manages every board session, so it sees their pairs; external-only pairs stay hidden as for any *
    save_edges(server.config.home, [["mgr", "*"]])
    got_mgr = [i["text"] for i in query_messages(server, "mgr", {})["items"]]
    assert {"a->b", "b->c", "c->d", "user->a", "user->c"} <= set(got_mgr)
    assert "ext1->ext2" not in got_mgr and "user->ext2" not in got_mgr


# ---- D4: sender & receiver filters

def test_sender_receiver_filters_subagents_empty_and_none_from(tmp_path):
    """D4: sender/receiver match exact or <name>/, empty/whitespace/None means all, None from never matches sender, unauthorized omitted."""
    server = make_server(
        tmp_path,
        [("a", "worker"), ("b", "worker"), ("c", "worker"), ("d", "worker"), ("a2", "worker")],
        edges=[["a", "b"], ["a", "a2"]],
    )
    log_flotilla(server, "2026-11-15T10:00:00.000Z", "m1", "a", "b", "a->b")
    log_observed(server, "2026-11-15T10:01:00.000Z", "a/sub1", "b/sub2", "asub->bsub", seen_in="a/sub1")
    log_flotilla(server, "2026-11-15T10:02:00.000Z", "m2", "a2", "b", "a2->b")
    log_observed(server, "2026-11-15T10:03:00.000Z", None, "a", "none->a", direction="in", seen_in="a")
    log_flotilla(server, "2026-11-15T10:04:00.000Z", "m3", "c", "d", "c->d")

    assert [i["text"] for i in query_messages(server, "a", {"sender": "a"})["items"]] == ["asub->bsub", "a->b"]
    assert [i["text"] for i in query_messages(server, "a", {"receiver": "b"})["items"]] == ["a2->b", "asub->bsub", "a->b"]
    assert [i["text"] for i in query_messages(server, "a", {"sender": "a", "receiver": "b"})["items"]] == [
        "asub->bsub",
        "a->b",
    ]
    # Empty, whitespace, None leave unrestricted (so none->a is included)
    for empty in ("", "   ", "\t", None):
        got = query_messages(server, "a", {"sender": empty, "receiver": empty})
        assert [i["text"] for i in got["items"]] == ["none->a", "a2->b", "asub->bsub", "a->b"]
    # Unauthorized pair omits rather than exposes
    assert query_messages(server, "a", {"sender": "c", "receiver": "d"}) == {
        "items": [],
        "next_cursor": None,
        "total": 0,
    }


@pytest.mark.parametrize("field", ["sender", "receiver"])
@pytest.mark.parametrize("bad", [123, True, ["a"], {"a": 1}])
def test_non_string_sender_or_receiver_refuses(tmp_path, field, bad):
    """D4: non-string, non-null sender or receiver refuses with control.Refused (answer_tool code 2)."""
    server = make_server(tmp_path, [("a", "worker")], edges=[])
    with pytest.raises(control.Refused):
        query_messages(server, "a", {field: bad})
    code, msg = asyncio.run(answer_tool(server, "a", {"tool": "messages", "args": {field: bad}}))
    assert code == 2 and msg


# ---- D5: since & until date filtering

def test_since_and_until_iso_naive_and_date_only(tmp_path):
    """D5: since/until accept ISO timestamps, naive UTC timestamps, and date-only YYYY-MM-DD (inclusive until day)."""
    server = make_server(tmp_path, [("a", "worker"), ("b", "worker")], edges=[["a", "b"]])
    stamps = [
        ("2026-11-14T23:59:59.999Z", "before-day"),
        ("2026-11-15T00:00:00.000Z", "start-day"),
        ("2026-11-15T12:30:00.000Z", "mid-day"),
        ("2026-11-15T23:59:59.999Z", "end-day"),
        ("2026-11-16T00:00:00.000Z", "next-day"),
    ]
    for idx, (ts, label) in enumerate(stamps, 1):
        log_flotilla(server, ts, f"m{idx}", "a", "b", label)

    # Date-only range: 2026-11-15 covers 00:00:00.000Z .. 23:59:59.999Z, excludes 2026-11-16T00:00:00.000Z
    got_day = [i["text"] for i in query_messages(server, "a", {"since": "2026-11-15", "until": "2026-11-15"})["items"]]
    assert got_day == ["end-day", "mid-day", "start-day"]

    # Full ISO inclusive bounds + naive UTC timestamp
    got_iso = [
        i["text"]
        for i in query_messages(
            server,
            "a",
            {"since": "2026-11-15T00:00:00Z", "until": "2026-11-15T12:30:00"},
        )["items"]
    ]
    assert got_iso == ["mid-day", "start-day"]

    # Empty / whitespace / None means unbounded
    assert query_messages(server, "a", {"since": "  ", "until": ""})["total"] == 5


@pytest.mark.parametrize("field,prefix", [("since", "invalid since:"), ("until", "invalid until:")])
@pytest.mark.parametrize("bad", [123, True, "not-a-date", "2026-13-45", "2026-11-15T25:00:00Z"])
def test_invalid_since_or_until_refuses(tmp_path, field, prefix, bad):
    """D5: non-string or invalid since/until refuses with invalid since/until message."""
    server = make_server(tmp_path, [("a", "worker")], edges=[])
    with pytest.raises(control.Refused, match=rf"^{re.escape(prefix)}"):
        query_messages(server, "a", {field: bad})
    code, msg = asyncio.run(answer_tool(server, "a", {"tool": "messages", "args": {field: bad}}))
    assert code == 2 and msg.startswith(prefix)


# ---- D6: pagination limit & cursor

def test_pagination_stepping_default_clamping_and_empty_cursor(tmp_path):
    """D6: pagination steps through static log without gaps/duplicates, defaults to 50, clamps limit to 1..200."""
    server = make_server(tmp_path, [("a", "worker"), ("b", "worker")], edges=[["a", "b"]])
    for i in range(205):
        minute, sec = divmod(i, 60)
        log_flotilla(server, f"2026-11-15T10:{minute:02d}:{sec:02d}.000Z", f"m{i + 1}", "a", "b", f"msg-{i}")

    # Default limit 50
    first_default = query_messages(server, "a", {})
    assert (len(first_default["items"]), first_default["total"], first_default["next_cursor"]) == (50, 205, "50")

    # Clamped upper bound 200
    clamped_hi = query_messages(server, "a", {"limit": 500})
    assert (len(clamped_hi["items"]), clamped_hi["total"], clamped_hi["next_cursor"]) == (200, 205, "200")

    # Clamped lower bound 1
    for lo in (0, -10):
        clamped_lo = query_messages(server, "a", {"limit": lo})
        assert (len(clamped_lo["items"]), clamped_lo["total"], clamped_lo["next_cursor"]) == (1, 205, "1")

    # Step through full filtered slice with limit=4 (13 items -> 4, 4, 4, 1)
    collected = []
    cursor = "  "
    pages = []
    while True:
        page = query_messages(
            server,
            "a",
            {"since": "2026-11-15T10:00:00Z", "until": "2026-11-15T10:00:12Z", "limit": 4, "cursor": cursor},
        )
        assert page["total"] == 13
        pages.append((len(page["items"]), page["next_cursor"]))
        collected.extend(i["text"] for i in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == [(4, "4"), (4, "8"), (4, "12"), (1, None)]
    assert collected == [f"msg-{i}" for i in range(12, -1, -1)]

    # Cursor past end returns empty items and next_cursor None
    past = query_messages(server, "a", {"cursor": "999"})
    assert past == {"items": [], "next_cursor": None, "total": 205}


@pytest.mark.parametrize("bad", [True, False, "10", 1.5, [1]])
def test_invalid_limit_refuses(tmp_path, bad):
    """D6: bool or non-int limit refuses with invalid limit."""
    server = make_server(tmp_path, [("a", "worker")], edges=[])
    with pytest.raises(control.Refused, match=r"^invalid limit:"):
        query_messages(server, "a", {"limit": bad})


@pytest.mark.parametrize("bad", [10, False, "-1", "+5", "abc", "1.5", "٥"])
def test_invalid_cursor_refuses(tmp_path, bad):
    """D6: non-string, negative, or non-ASCII-digit cursor refuses with invalid cursor."""
    server = make_server(tmp_path, [("a", "worker")], edges=[])
    with pytest.raises(control.Refused, match=r"^invalid cursor:"):
        query_messages(server, "a", {"cursor": bad})


# ---- D7: the graph callers, symmetric since specs/undirected-graph.md D2, D3, D8, D9

def test_graph_callers_symmetric_like_speaks_with():
    """D7 with undirected-graph D2/D3/D8/D9: has_edge, allows, speaks_to and expand treat a pair as both directions,
    as speaks_with does."""
    edges = [["a", "b"], ["c", "*"]]
    sessions = {"a": {}, "b": {}, "c": {}, "d": {}}
    assert has_edge(edges, "a", "b") is True
    assert has_edge(edges, "b", "a") is True
    assert has_edge(edges, "a", "d") is False
    assert allows(edges, sessions, "a", "b") is True
    assert allows(edges, sessions, "b", "a") is True
    assert allows(edges, sessions, "c", "d") is True
    assert allows(edges, sessions, "d", "c") is True
    assert allows(edges, sessions, "d", "a") is False
    assert speaks_to("a", edges, sessions) == ["b", "c"]
    assert speaks_to("b", edges, sessions) == ["a", "c"]
    assert speaks_to("c", edges, sessions) == ["a", "b", "d"]
    assert speaks_to("d", edges, sessions) == ["c"]
    assert expand([["a", "b"]], ["a", "b", "c"]) == [["a", "b"]]
    assert speaks_with(edges, "b", "a", sessions) is True
    assert speaks_with(edges, "d", "c", sessions) is True


# ---- End-to-end through SDK runner + flotilla serve

@needs_screen
def test_messages_tool_end_to_end_via_sdk_runner(sdk):
    """D1-D6: an SDK session calls messages through flotilla serve and sees authorized messages or refusal."""
    start(sdk)
    no_default_edges(sdk)
    a, sid_a = sdk_new(sdk)
    b, _ = sdk_new(sdk)
    c, _ = sdk_new(sdk)
    edge(sdk, a, b)

    is_err, text = tool_text(call_tool(sdk, sid_a, "tell", {"to": b, "text": "hello from a"}))
    assert not is_err, text
    is_err, text = tool_text(call_tool(sdk, sid_a, "messages", {"sender": a, "limit": 10}))
    assert not is_err, text
    body = json.loads(text)
    assert body["total"] == 1 and body["next_cursor"] is None
    assert [(i["from"], i["to"], i["text"]) for i in body["items"]] == [(a, b, "hello from a")]

    # c has no edge to or from a/b: sees nothing
    _, sid_c = sdk_new(sdk)
    is_err, text = tool_text(call_tool(sdk, sid_c, "messages", {"sender": a}))
    assert not is_err and json.loads(text) == {"items": [], "next_cursor": None, "total": 0}

    # invalid cursor reaches query_messages and surfaces as tool error
    is_err, err = tool_text(call_tool(sdk, sid_a, "messages", {"cursor": "bad"}))
    assert is_err and "invalid cursor:" in err
