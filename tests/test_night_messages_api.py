"""flotilla messages and observed ones on /api/messages and /api/graph (specs/flotilla-night.md A6, A8)."""

import json

from board_fixtures import T0, at, incoming, send_message
from conftest import needs_screen
from ctl_fixtures import new_idle, start
from mcp_fixtures import mcp_session, say
from night_helpers import (edge, flotilla_items, flotilla_message, minutes_ago, new_session, no_default_edges,
                           seed_events, shift, wait_get)

pytestmark = needs_screen

EXT = "acme-app-081126"
EXT_PID = 4064136


def pair(flotilla):
    w1, f1 = new_session(flotilla)
    w2, f2 = new_session(flotilla)
    edge(flotilla, w1, w2)
    edge(flotilla, w2, w1)
    return (w1, f1), (w2, f2)


def subset(item, keys):
    return {k: item.get(k) for k in keys}


FLOTILLA_KEYS = ("via", "id", "from", "to", "kind", "card", "re", "text", "state")


# ---- A6

def test_flotilla_messages_on_api_with_reply_state(mc):
    """A6 (messages sent with the MCP tools, round3 M13): /api/messages items for flotilla messages carry via flotilla,
    id, kind, card, re and state (answered, closed, open)."""
    flotilla = mc
    start(flotilla)
    no_default_edges(flotilla)
    w1, _, c1 = mcp_session(flotilla)
    w2, _, c2 = mcp_session(flotilla)
    edge(flotilla, w1, w2)
    edge(flotilla, w2, w1)
    say(c1, w2, "info", "build is green")       # m1, then acked
    say(c2, w1, "ack", re="m1")                  # m2
    say(c1, w2, "ask", "which file?")            # m3, unanswered
    items = wait_get(flotilla, "/api/messages", lambda xs: len(flotilla_items(xs)) >= 3)
    got = {mid: subset(i, FLOTILLA_KEYS) for mid, i in flotilla_items(items).items()}
    assert got == {
        "m1": {"via": "flotilla", "id": "m1", "from": w1, "to": w2, "kind": "info", "card": None, "re": None,
               "text": "build is green", "state": "answered"},
        "m2": {"via": "flotilla", "id": "m2", "from": w2, "to": w1, "kind": "ack", "card": None, "re": "m1",
               "text": "", "state": "closed"},
        "m3": {"via": "flotilla", "id": "m3", "from": w1, "to": w2, "kind": "ask", "card": None, "re": None,
               "text": "which file?", "state": "open"},
    }


def test_flotilla_messages_overdue_from_log(flotilla):
    """A6: messages older than 15 minutes in the log: unanswered ones overdue, an answered one answered, its ack closed."""
    a, b = flotilla.name(), flotilla.name()
    seed_events(flotilla, [
        flotilla_message(minutes_ago(30), "m1", a, b, "info", "old news"),
        flotilla_message(minutes_ago(29), "m2", b, a, "ack", "", re="m1"),
        flotilla_message(minutes_ago(20), "m3", a, b, "ask", "still there?"),
        flotilla_message(minutes_ago(5), "m4", a, b, "ask", "recent"),
    ])
    flotilla.start_server()
    states = {mid: i["state"] for mid, i in flotilla_items(flotilla.get_json("/api/messages")).items()}
    assert states == {"m1": "answered", "m2": "closed", "m3": "overdue", "m4": "open"}


def test_observed_messages_carry_via_claude_and_allowed(flotilla):
    """A6/A8 with undirected-graph D9: observed Claude messages carry via claude and allowed: true with a graph.json
    pair (in either direction), false without, true for unresolved names."""
    flotilla.start_server()
    no_default_edges(flotilla)
    w1, f1 = new_session(flotilla)
    w2, f2 = new_session(flotilla)
    w3, _ = new_session(flotilla)
    edge(flotilla, w1, w2)
    reg1, reg2 = flotilla.registry(f1["pid"])["name"], flotilla.registry(f2["pid"])["name"]
    flotilla.fake_append(f"flotilla_{w1}", [send_message(at(T0, 10), {"to": reg2, "message": "allowed one"})])
    flotilla.fake_append(f"flotilla_{w2}", [send_message(at(T0, 20), {"to": reg1, "message": "allowed back"}),
                                    incoming(at(T0, 30), EXT_PID, EXT, "from outside")])
    flotilla.fake_append(f"flotilla_{w3}", [send_message(at(T0, 40), {"to": reg1, "message": "not allowed"})])
    items = wait_get(flotilla, "/api/messages", lambda xs: len(xs) >= 4)
    got = sorted((i["text"], i["from"], i["to"], i.get("via"), i.get("allowed")) for i in items)
    assert got == [("allowed back", w2, w1, "claude", True),
                   ("allowed one", w1, w2, "claude", True),
                   ("from outside", EXT, w2, "claude", True),
                   ("not allowed", w3, w1, "claude", False)]


# ---- A8

def test_graph_flags_disallowed_edges_and_counts_flotilla_messages(mc):
    """A8 (the flotilla message sent with the MCP tool tell, round3 M13) with undirected-graph D9: /api/graph counts
    flotilla messages with observed ones, keeps observed edges directed with counts per direction, allows b -> a
    under the pair [a, b], flags an observed edge outside graph.json allowed false, and lists each allowed pair once,
    sorted within the pair."""
    flotilla = mc
    start(flotilla)
    no_default_edges(flotilla)
    w1, f1, c1 = mcp_session(flotilla)
    w2, f2 = new_idle(flotilla)
    w3, _ = new_idle(flotilla)
    edge(flotilla, w1, w2)
    reg1, reg2 = flotilla.registry(f1["pid"])["name"], flotilla.registry(f2["pid"])["name"]
    say(c1, w2, "info", "via flotilla")
    flotilla_ts = [e["ts"] for e in flotilla.events() if e.get("type") == "message" and e.get("via") == "flotilla"][0]
    flotilla.fake_append(f"flotilla_{w1}", [send_message(at(T0, 10), {"to": reg2, "message": "observed"})])
    flotilla.fake_append(f"flotilla_{w2}", [send_message(at(T0, 20), {"to": reg1, "message": "back, inside the pair"})])
    flotilla.fake_append(f"flotilla_{w3}", [send_message(at(T0, 30), {"to": reg1, "message": "outside the graph"})])
    g = wait_get(flotilla, "/api/graph", lambda g: len(g.get("edges", [])) >= 3 and g["edges"][0].get("count") == 2)
    last_w1_w2 = max(flotilla_ts, at(T0, 10))
    assert g["edges"] == [{"from": w1, "to": w2, "count": 2, "last": last_w1_w2,
                           "open": 1, "overdue": 0, "allowed": True},
                          {"from": w2, "to": w1, "count": 1, "last": at(T0, 20),
                           "open": 0, "overdue": 0, "allowed": True},
                          {"from": w3, "to": w1, "count": 1, "last": at(T0, 30),
                           "open": 0, "overdue": 0, "allowed": False}]
    assert g.get("graph") == [sorted([w1, w2])]
    assert g["nodes"] == sorted([{"id": w, "flotilla": True, "running": True} for w in (w1, w2, w3)],
                                key=lambda n: n["id"])


def test_graph_lists_a_pair_given_both_ways_once(mc):
    """undirected-graph D9: graph.json [[b, a], [a, b]] gives the graph field one pair, as expand gives it."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    (mc.home / "graph.json").write_text(json.dumps({"edges": [[b, a], [a, b]]}))
    assert wait_get(mc, "/api/graph", lambda g: g.get("graph") == [sorted([a, b])]).get("graph") == [sorted([a, b])]


def test_graph_expands_star_to_flotilla_session_names(flotilla):
    """A8 with undirected-graph D6/D9: graph lists the default pair [manager, *] with * expanded to concrete flotilla
    session names, each pair once and sorted within the pair."""
    flotilla.start_server()
    new_session(flotilla, "manager")
    w1, _ = new_session(flotilla)
    g = flotilla.get_json("/api/graph")
    assert g.get("graph") == [sorted(["manager", w1])], sorted(g)
