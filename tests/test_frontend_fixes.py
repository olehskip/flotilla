"""Regression tests for the frontend review fixes F1 and F3 (specs/flotilla-night.md, Rulings, "Frontend review fixes")."""

import json

from board_fixtures import at
from conftest import needs_screen
from ctl_fixtures import new_idle, now_ts, post, start

pytestmark = needs_screen


def chat(flotilla, n, query=""):
    return flotilla.get_json(f"/api/sessions/{n}/chat{query}")


def tool_use(ts, uid, command):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": f"m-{uid}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": command}}],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}}}


def tool_result(ts, uid, content):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uid, "content": content}]}}


def assistant_text(ts, mid, text):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}}}


# ---- F1

def test_f1_cursor_stops_at_tool_without_result(ctl):
    """F1: with a tool_use still without its result, chat returns from 0 and the cursor is the tool item's index;
    after its result arrives, after=<cursor> returns the tool item again with its result (from = its index) and the
    following items, and the cursor is then the item count."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [{"type": "user", "timestamp": t0, "message": {"role": "user", "content": "list"}},
                                  tool_use(at(t0, 1), "u1", "ls")])
    first = chat(ctl, n)
    # the open segment (the tool's call) is the tail item, at index 2; the cursor holds at the open tool, index 1
    assert [(i["kind"], i.get("id")) for i in first["items"]] == [("user", None), ("tool", "u1"), ("turn", None)]
    assert (first.get("from"), str(first["cursor"])) == (0, "1"), first
    ctl.fake_append(f"flotilla_{n}", [tool_result(at(t0, 2), "u1", "a.txt"), assistant_text(at(t0, 3), "c1", "done")])
    second = chat(ctl, n, f"?after={first['cursor']}")
    assert [(i["kind"], i.get("id"), i.get("result"), i.get("text")) for i in second["items"]] == [
        ("tool", "u1", "a.txt", None), ("assistant", None, None, "done"), ("turn", None, None, None)]
    assert (second.get("from"), str(second["cursor"])) == (1, "3"), second


def test_f1_from_is_index_of_first_item_with_limit(ctl):
    """F1: with limit, from is the index of items[0] in the full list."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [{"type": "user", "timestamp": at(t0, i), "message": {"role": "user", "content": f"p{i}"}}
                                  for i in range(5)])
    got = chat(ctl, n, "?limit=2")
    assert ([i["text"] for i in got["items"]], got.get("from"), str(got["cursor"])) == (["p3", "p4"], 3, "5")


# ---- F3

def edges(flotilla):
    p = flotilla.home / "graph.json"
    return {tuple(e) for e in json.loads(p.read_text())["edges"]} if p.exists() else set()


def test_f3_speaks_to_unknown_session_refused_without_edges(ctl):
    """F3: a row whose speaks_to names neither a flotilla session nor another row is refused with
    unknown session <x> in speaks_to and adds no edge; rows naming another row of the request start, with edges."""
    start(ctl)
    a, b, c, ghost = ctl.name(), ctl.name(), ctl.name(), ctl.name()
    rows = [{"name": a, "speaks_to": [ghost]}, {"name": b}, {"name": c, "speaks_to": [b]}]
    status, body = post(ctl, "/api/sessions", {"sessions": rows}, timeout=60)
    assert status == 200, body
    assert [(r["name"], r["ok"], r.get("detail")) for r in body] == [
        (a, False, f"unknown session {ghost} in speaks_to"), (b, True, None), (c, True, None)]
    got = edges(ctl)
    assert {e for e in got if ghost in e or a in e} == set()
    assert ((c, b) in got, (b, c) in got) == (True, False)  # undirected-graph D12: one pair
    assert a not in ctl.board()["sessions"]


# ---- F1 limit: open tools older than 10 minutes do not hold the cursor

def test_f1_open_tool_older_than_10_minutes_does_not_hold_cursor(ctl):
    """F1 limit: a tool item without a result whose ts is 11 minutes ago counts as done for the cursor (cursor = item
    count); one 1 minute ago, after it, holds the cursor at its index."""
    from night_helpers import minutes_ago

    start(ctl)
    n, _ = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", [
        {"type": "user", "timestamp": minutes_ago(12), "message": {"role": "user", "content": "old"}},
        tool_use(minutes_ago(11), "u1", "sleep 1000")])
    old = chat(ctl, n)
    assert [(i["kind"], i.get("id")) for i in old["items"]] == [("user", None), ("tool", "u1"), ("turn", None)]
    assert (old.get("from"), str(old["cursor"])) == (0, "2"), old
    ctl.fake_append(f"flotilla_{n}", [
        {"type": "user", "timestamp": minutes_ago(2), "message": {"role": "user", "content": "new"}},
        tool_use(minutes_ago(1), "u2", "ls")])
    young = chat(ctl, n)
    # the new prompt's take-in closes u1's turn (index 2); the open tool u2 holds the cursor at its index, 4
    assert [(i["kind"], i.get("id")) for i in young["items"]] == [
        ("user", None), ("tool", "u1"), ("turn", None), ("user", None), ("tool", "u2"), ("turn", None)]
    assert (young.get("from"), str(young["cursor"])) == (0, "4"), young


# ---- F3 for flotilla new --speaks-to

def test_f3_flotilla_new_speaks_to_unknown_session_refused(ctl):
    """F3 (CLI): flotilla new --speaks-to <unknown> prints refused: unknown session <x> in speaks-to, exits 2, and creates
    no session folder, no session and no edge."""
    from ctl_fixtures import cli, events_of

    start(ctl)
    n, ghost = ctl.name(), ctl.name()
    r = cli(ctl, "new", n, "--speaks-to", ghost)
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: unknown session {ghost} in speaks-to")
    assert not (ctl.home / "sessions" / n).exists()
    assert {e for e in edges(ctl) if n in e or ghost in e} == set()
    assert [e for e in events_of(ctl, "session_new") if e["name"] == n] == []


def test_f1_open_tool_holds_cursor_while_busy_however_old(ctl):
    """F1 limit: while the session is busy (its runner holds a turn), an open tool 11 minutes old still holds the cursor
    at its index."""
    from ctl_fixtures import held_turn
    from night_helpers import minutes_ago

    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    ctl.fake_append(f"flotilla_{n}", [
        {"type": "user", "timestamp": minutes_ago(12), "message": {"role": "user", "content": "long job"}},
        tool_use(minutes_ago(11), "u1", "run the subagent")])
    got = chat(ctl, n)
    assert [(i["kind"], i.get("id"), i.get("text")) for i in got["items"]] == [
        ("user", None, "work [hold]"), ("user", None, "long job"), ("tool", "u1", None), ("turn", None, None)]
    assert (got.get("from"), str(got["cursor"])) == (0, "2"), got
