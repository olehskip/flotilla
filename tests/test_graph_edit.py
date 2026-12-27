"""specs/graph-edit.md: the page adds and removes graph pairs through POST and DELETE /api/graph/edges; serve writes
graph.json, both ends get graph alerts, and messaging follows at once."""

import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import pytest

from conftest import ALERT_BATCH_SECONDS, needs_screen, wait_for
from ctl_fixtures import events_of, json_body, new_idle, post, start, strip_ts
from flotilla import control
from flotilla.coordination import graph
from flotilla.control import Refused, Unknown
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import mcp_session, message_lines, new_mcp, peer_block, refusal, say, stable_id
from night_helpers import minutes_ago, seed_events, shift
from test_undirected_graph import make_server

EDGES = "/api/graph/edges"
QUIET = ALERT_BATCH_SECONDS + 0.3


def write_graph(home: Path, edges) -> bytes:
    """Write graph.json as {"edges": edges}; return its bytes."""
    path = home / "graph.json"
    path.write_text(json.dumps({"edges": edges}))
    return path.read_bytes()


def graph_bytes(home: Path) -> bytes:
    return (home / "graph.json").read_bytes()


def read_graph(home: Path) -> dict:
    return json.loads((home / "graph.json").read_text())


def delete(flotilla, a, b, origin="same"):
    """DELETE /api/graph/edges?a=..&b=.. with a same-origin header by default; return (status, parsed body)."""
    headers = {}
    if origin == "same":
        headers["Origin"] = flotilla.origin
    elif origin is not None:
        headers["Origin"] = origin
    status, _, body = flotilla.request("DELETE", f"{EDGES}?{urlencode({'a': a, 'b': b})}", headers=headers)
    return status, json_body(body)


def board_of(mc, count):
    """Start serve and put `count` idle sessions on the board; return their names."""
    start(mc)
    return [new_idle(mc)[0] for _ in range(count)]


def seed_board(inproc, count):
    """Seed `count` sessions and start an in-process board; return their names."""
    t = minutes_ago(5)
    names = [inproc.name() for _ in range(count)]
    seed_events(inproc, [
        {"ts": shift(t, i), "type": "session_new", "id": uuid.uuid4().hex, "name": n,
         "agent": "claude", "screen": f"flotilla_{n}", "dir": f"/tmp/nowhere/{n}", "session_id": None}
        for i, n in enumerate(names)
    ])
    inproc.start_server()
    return names


# ---- D1

def test_post_adds_a_new_pair_and_appends_it_to_graph_json(inproc):
    """D1: POST {a, b} on [[manager, *]] answers 200 {"pair": [a, b], "added": true}; graph.json becomes
    {"edges": [[manager, *], [a, b]]}."""
    a, b = seed_board(inproc, 2)
    write_graph(inproc.home, [["manager", "*"]])
    assert post(inproc, EDGES, {"a": a, "b": b}) == (200, {"pair": [a, b], "added": True})
    assert read_graph(inproc.home) == {"edges": [["manager", "*"], [a, b]]}


# ---- D2

@pytest.mark.parametrize("order", ["same", "reverse"])
def test_post_of_an_existing_pair_in_either_order_adds_nothing(inproc, order):
    """D2: POST {a, b} when graph.json has [a, b] or [b, a] answers 200 {"pair": [a, b], "added": false} and leaves the
    file's bytes as they were."""
    a, b = seed_board(inproc, 2)
    before = write_graph(inproc.home, [[a, b]] if order == "same" else [[b, a]])
    assert post(inproc, EDGES, {"a": a, "b": b}) == (200, {"pair": [a, b], "added": False})
    assert graph_bytes(inproc.home) == before


# ---- D3

def test_delete_removes_the_pair_given_in_the_other_order(inproc):
    """D3: DELETE ?a=b&b=a on [[a, b]] answers 200 {"pair": [b, a], "removed": true}; graph.json becomes
    {"edges": []}."""
    a, b = seed_board(inproc, 2)
    write_graph(inproc.home, [[a, b]])
    assert delete(inproc, b, a) == (200, {"pair": [b, a], "removed": True})
    assert read_graph(inproc.home) == {"edges": []}


def test_delete_of_a_missing_pair_is_404(inproc):
    """D3: DELETE ?a=b&b=a on a graph without the pair in either order answers 404 graph.json has no pair b <-> a."""
    a, b, c = seed_board(inproc, 3)
    write_graph(inproc.home, [["manager", "*"], [a, c]])
    assert delete(inproc, b, a) == (404, {"detail": f"graph.json has no pair {b} <-> {a}"})


# ---- D4

def test_post_of_a_self_pair_is_refused(inproc):
    """D4: POST {a, a} answers 409 a pair needs two different sessions and leaves graph.json unchanged."""
    a, _ = seed_board(inproc, 2)
    before = write_graph(inproc.home, [["manager", "*"]])
    assert post(inproc, EDGES, {"a": a, "b": a}) == (409, {"detail": "a pair needs two different sessions"})
    assert graph_bytes(inproc.home) == before


@pytest.mark.parametrize("side", ["a", "b"])
def test_post_with_a_name_not_on_the_board_is_refused(inproc, side):
    """D4: a name that is neither * nor a session on the board, on either side, answers 409 unknown session zz and
    leaves graph.json unchanged."""
    a, _ = seed_board(inproc, 2)
    before = write_graph(inproc.home, [["manager", "*"]])
    body = {"a": "zz", "b": a} if side == "a" else {"a": a, "b": "zz"}
    assert post(inproc, EDGES, body) == (409, {"detail": "unknown session zz"})
    assert graph_bytes(inproc.home) == before


@pytest.mark.parametrize("star_first", [False, True])
def test_post_allows_star_on_either_side(inproc, star_first):
    """D4: * is allowed on either side: POST {a, *} or {*, a} answers 200 added true and appends the pair as given."""
    a, _ = seed_board(inproc, 2)
    write_graph(inproc.home, [])
    pair = ["*", a] if star_first else [a, "*"]
    assert post(inproc, EDGES, {"a": pair[0], "b": pair[1]}) == (200, {"pair": pair, "added": True})
    assert read_graph(inproc.home) == {"edges": [pair]}


def test_post_of_star_with_star_is_not_a_self_pair_refusal(inproc):
    """D4: the self-pair refusal is for a equal to b "and not *": POST {*, *} answers 200 added true."""
    seed_board(inproc, 1)
    write_graph(inproc.home, [])
    assert post(inproc, EDGES, {"a": "*", "b": "*"}) == (200, {"pair": ["*", "*"], "added": True})
    assert read_graph(inproc.home) == {"edges": [["*", "*"]]}


@pytest.mark.parametrize("missing", ["a", "b"])
def test_post_without_a_or_b_is_422(inproc, missing):
    """D4: a body without a or without b answers 422 and leaves graph.json unchanged."""
    a, b = seed_board(inproc, 2)
    before = write_graph(inproc.home, [["manager", "*"]])
    body = {"a": a, "b": b}
    del body[missing]
    assert post(inproc, EDGES, body)[0] == 422
    assert graph_bytes(inproc.home) == before


# ---- D5

def alerts(flotilla):
    return [strip_ts(e) for e in events_of(flotilla, "alert")]


def new_alerts(flotilla, before, names, want_count, timeout=15.0):
    """The alert events after the first `before`, as sorted (to name, kind, sorted lines), waiting for want_count."""
    wait_for(lambda: len(alerts(flotilla)) >= before + want_count, timeout, 0.2)
    time.sleep(1)
    ids = {stable_id(flotilla, n): n for n in names}
    return sorted((ids.get(e["to"], e["to"]), e["kind"], sorted(e["text"].split("\n")))
                  for e in alerts(flotilla)[before:])


def set_summary(flotilla, n, text):
    assert post(flotilla, f"/api/sessions/{n}/summary", {"text": text})[0] == 200


@needs_screen
def test_pair_added_and_removed_on_the_page_alerts_both_ends(mc):
    """D5: after POST {a, b} a gets "You can now message b: <b's summary>" and b the same about a (kind graph); after
    DELETE both get "You can no longer message ...."."""
    a, b = board_of(mc, 2)
    write_graph(mc.home, [])
    set_summary(mc, a, "owns the parser")
    set_summary(mc, b, "owns the lexer")
    time.sleep(QUIET)
    before = len(alerts(mc))
    assert post(mc, EDGES, {"a": a, "b": b})[0] == 200
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can now message {b}: owns the lexer"]),
        (b, "graph", [f"You can now message {a}: owns the parser"])])
    time.sleep(QUIET)
    before = len(alerts(mc))
    assert delete(mc, a, b)[0] == 200
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can no longer message {b}."]),
        (b, "graph", [f"You can no longer message {a}."])])


@needs_screen
def test_pair_added_on_the_page_without_summaries_alerts_short_lines(mc):
    """D5: with no summaries, POST {a, b} tells a "You can now message b." and b "You can now message a."."""
    a, b = board_of(mc, 2)
    write_graph(mc.home, [])
    time.sleep(QUIET)
    before = len(alerts(mc))
    assert post(mc, EDGES, {"a": a, "b": b})[0] == 200
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can now message {b}."]),
        (b, "graph", [f"You can now message {a}."])])


# ---- D6

@needs_screen
def test_tell_follows_the_pair_at_once(mc):
    """D6: right after POST {a, b} a tell from a to b is delivered; right after DELETE it is refused with graph.json has
    no edge a -> b."""
    start(mc)
    a, _, ca = mcp_session(mc)
    b, _ = new_mcp(mc)
    write_graph(mc.home, [])
    assert post(mc, EDGES, {"a": a, "b": b}) == (200, {"pair": [a, b], "added": True})
    mid = say(ca, b, "info", "hello b")["id"]
    assert wait_for(lambda: message_lines(mc, f"flotilla_{b}") == [peer_block(a, "info", mid, "hello b", reply_required=True)], 10, 0.1), \
        message_lines(mc, f"flotilla_{b}")
    assert delete(mc, a, b) == (200, {"pair": [a, b], "removed": True})
    assert refusal(ca.call, "tell", to=b, text="again") == f"graph.json has no edge {a} -> {b}"


# ---- D7

FOREIGN = ["http://evil.example", None]


@pytest.mark.parametrize("origin", FOREIGN, ids=["foreign", "none"])
def test_post_cross_origin_is_403(inproc, origin):
    """D7: a POST with a foreign Origin (or none) answers 403 cross-origin request and leaves graph.json unchanged."""
    a, b = seed_board(inproc, 2)
    before = write_graph(inproc.home, [["manager", "*"]])
    assert post(inproc, EDGES, {"a": a, "b": b}, origin=origin) == (403, {"detail": "cross-origin request"})
    assert graph_bytes(inproc.home) == before


@pytest.mark.parametrize("origin", FOREIGN, ids=["foreign", "none"])
def test_delete_cross_origin_is_403(inproc, origin):
    """D7: a DELETE with a foreign Origin (or none) answers 403 cross-origin request and leaves graph.json unchanged."""
    a, b = seed_board(inproc, 2)
    before = write_graph(inproc.home, [[a, b]])
    assert delete(inproc, a, b, origin=origin) == (403, {"detail": "cross-origin request"})
    assert graph_bytes(inproc.home) == before


# ---- Interface: add_pair / remove_pair

def pair_function(name):
    """add_pair or remove_pair, from flotilla/coordination/graph.py or flotilla/control.py (the spec allows either)."""
    fn = getattr(graph, name, None) or getattr(control, name, None)
    assert fn is not None, f"{name} is in neither flotilla.coordination.graph nor flotilla.control"
    return fn


def test_add_pair_returns_whether_it_added(tmp_path):
    """D1/D2 (Interface add_pair): on [[b, a]], add_pair(a, c) is True and appends [a, c]; add_pair(a, b) is False and
    changes nothing."""
    server = make_server(tmp_path, ["a", "b", "c"], [["b", "a"]])
    add_pair = pair_function("add_pair")
    assert add_pair(server, "a", "c") is True
    assert read_graph(tmp_path / "home") == {"edges": [["b", "a"], ["a", "c"]]}
    assert add_pair(server, "a", "b") is False
    assert read_graph(tmp_path / "home") == {"edges": [["b", "a"], ["a", "c"]]}


def test_add_pair_refuses_a_self_pair_and_an_unknown_name(tmp_path):
    """D4 (Interface add_pair raises Refused): a self pair and a name not on the board are refused with the D4 texts."""
    server = make_server(tmp_path, ["a", "b"], [["manager", "*"]])
    add_pair = pair_function("add_pair")
    with pytest.raises(Refused) as same:
        add_pair(server, "a", "a")
    with pytest.raises(Refused) as unknown:
        add_pair(server, "a", "zz")
    assert (str(same.value), str(unknown.value)) == ("a pair needs two different sessions", "unknown session zz")
    assert read_graph(tmp_path / "home") == {"edges": [["manager", "*"]]}


def test_remove_pair_removes_either_order_and_raises_unknown_when_missing(tmp_path):
    """D3 (Interface remove_pair raises Unknown for the 404): remove_pair(b, a) on [[a, b]] leaves {"edges": []}; again
    it raises Unknown graph.json has no pair b <-> a."""
    server = make_server(tmp_path, ["a", "b"], [["a", "b"]])
    remove_pair = pair_function("remove_pair")
    assert remove_pair(server, "b", "a") is None
    assert read_graph(tmp_path / "home") == {"edges": []}
    with pytest.raises(Unknown) as missing:
        remove_pair(server, "b", "a")
    assert str(missing.value) == "graph.json has no pair b <-> a"
