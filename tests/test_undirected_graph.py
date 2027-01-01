"""specs/undirected-graph.md: graph.json holds pairs, and every check, list, alert and CLI command treats a pair as both
directions. Graph alerts on a running serve are in test_r3_alerts.py, /api/graph in test_night_messages_api.py."""

import json
import os
import uuid
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from conftest import needs_screen, wait_for
from ctl_fixtures import new_idle, start
from flotilla.coordination.board_alerts import senders
from flotilla.coordination import graph
from flotilla.coordination.graph import (DEFAULT_EDGES, add_speaks_to, allows, expand, has_edge, load_edges, rename_in_edges,
                            save_edges, speaks_to)
from flotilla.server import Config, Server
from mcp_fixtures import connect, mcp_session, message_lines, new_mcp, peer_block, refusal, say


def write_graph(home: Path, edges) -> Path:
    path = home / "graph.json"
    path.write_text(json.dumps({"edges": edges}))
    return path


def read_graph(home: Path) -> dict:
    return json.loads((home / "graph.json").read_text())


# ---- D1 through the board tools

@needs_screen
def test_pair_lets_both_ends_tell_and_refuses_a_third(mc):
    """D1: under {"edges": [[a, b]]} a tells b and b tells a, both delivered; c telling a is refused with
    graph.json has no edge c -> a."""
    start(mc)
    a, _, ca = mcp_session(mc)
    b, _ = new_mcp(mc)
    c, _ = new_mcp(mc)
    write_graph(mc.home, [[a, b]])
    cb, cc = connect(mc, b), connect(mc, c)
    m1 = say(ca, b, "info", "hello b")["id"]
    m2 = say(cb, a, "info", "hello a")["id"]
    assert wait_for(lambda: message_lines(mc, f"flotilla_{b}") == [peer_block(a, "info", m1, "hello b", reply_required=True)], 10, 0.1), \
        message_lines(mc, f"flotilla_{b}")
    assert wait_for(lambda: message_lines(mc, f"flotilla_{a}") == [peer_block(b, "info", m2, "hello a", reply_required=True)], 10, 0.1), \
        message_lines(mc, f"flotilla_{a}")
    assert refusal(cc.call, "tell", to=a, text="x") == f"graph.json has no edge {c} -> {a}"


# ---- D2 has_edge

def test_has_edge_is_symmetric():
    """D2: a pair counts both ways, a star pair covers any other end, and an unrelated pair does not."""
    assert has_edge([["a", "b"]], "b", "a") is True
    assert has_edge([["a", "*"]], "c", "a") is True
    assert has_edge([["a", "b"]], "a", "c") is False


# ---- D3 speaks_to

def test_speaks_to_lists_both_ends():
    """D3: speaks_to lists the other end of every pair, whichever end the name is on, with * expanded."""
    assert speaks_to("b", [["a", "b"]], ["a", "b", "c"]) == ["a"]
    assert speaks_to("c", [["manager", "*"]], ["manager", "a", "c"]) == ["manager"]
    assert speaks_to("manager", [["manager", "*"]], ["manager", "a", "c"]) == ["a", "c"]


@needs_screen
def test_whoami_and_peers_of_the_second_end_list_the_first(mc):
    """D3: under [[a, b]], b's whoami speaks_to and peers both list a."""
    start(mc)
    a, _ = new_idle(mc)
    b, _, cb = mcp_session(mc)
    write_graph(mc.home, [[a, b]])
    assert cb.call("whoami")["speaks_to"] == [a]
    assert [p["name"] for p in cb.call("peers")] == [a]


# ---- D4 normal form

def test_normalize_edges_example():
    """D4: the spec's example keeps [manager, *] and [a, b] once, in order of first appearance."""
    edges = [["manager", "*"], ["*", "manager"], ["a", "b"], ["b", "a"], ["a", "a"], ["a", "b"]]
    assert graph.normalize_edges(edges) == [["manager", "*"], ["a", "b"]]


def test_normalize_edges_keeps_star_star_and_drops_other_self_pairs():
    """D4: a self pair [x, x] is dropped, but [*, *] is kept."""
    assert graph.normalize_edges([["c", "c"], ["*", "*"], ["*", "*"], ["b", "c"]]) == [["*", "*"], ["b", "c"]]


def test_normalize_edges_keeps_first_order_of_a_pair():
    """D4: the pair keeps the order it first appeared in, even when its reverse comes later."""
    assert graph.normalize_edges([["b", "a"], ["c", "a"], ["a", "b"]]) == [["b", "a"], ["c", "a"]]


# ---- D5 migration

def test_load_edges_migrates_the_live_graph(tmp_path):
    """D5: load_edges returns the normal form of today's live graph.json and rewrites the file as {"edges": ...}."""
    live = [["manager", "*"], ["*", "manager"], ["agy-test-flotilla2", "agy-test-flotilla"],
            ["agy-test-flotilla", "agy-test-flotilla2"], ["implementer", "agy_flotilla"],
            ["agy_flotilla", "implementer"]]
    want = [["manager", "*"], ["agy-test-flotilla2", "agy-test-flotilla"], ["implementer", "agy_flotilla"]]
    write_graph(tmp_path, live)
    assert load_edges(tmp_path) == want
    assert read_graph(tmp_path) == {"edges": want}


def test_load_edges_rewrites_by_replacing_the_file(tmp_path):
    """D5: a file that is not in normal form is rewritten by an atomic replace (a new file takes its place)."""
    path = write_graph(tmp_path, [["a", "b"], ["b", "a"]])
    before = path.stat().st_ino
    assert load_edges(tmp_path) == [["a", "b"]]
    assert (read_graph(tmp_path), path.stat().st_ino != before) == ({"edges": [["a", "b"]]}, True)


def test_load_edges_leaves_a_normal_file_alone(tmp_path):
    """D5: a file already in normal form is not rewritten: its mtime and its bytes are unchanged."""
    path = write_graph(tmp_path, [["manager", "*"], ["a", "b"]])
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    text = path.read_text()
    assert load_edges(tmp_path) == [["manager", "*"], ["a", "b"]]
    assert (path.stat().st_mtime_ns, path.read_text()) == (1_000_000_000_000_000_000, text)


# ---- D6 default

def test_default_graph_is_the_manager_with_everyone(tmp_path):
    """D6: DEFAULT_EDGES is [[manager, *]], and a home without graph.json gets it on the first load_edges."""
    assert DEFAULT_EDGES == [["manager", "*"]]
    assert load_edges(tmp_path) == [["manager", "*"]]
    assert read_graph(tmp_path) == {"edges": [["manager", "*"]]}


# ---- D7 save_edges

def test_save_edges_writes_the_normal_form(tmp_path):
    """D7: save_edges(home, [[a, b], [b, a]]) leaves {"edges": [[a, b]]}."""
    save_edges(tmp_path, [["a", "b"], ["b", "a"]])
    assert read_graph(tmp_path) == {"edges": [["a", "b"]]}


# ---- D8 expand

def test_expand_gives_sorted_unordered_pairs():
    """D8: each pair once, the two names sorted within the pair, the pairs sorted."""
    assert expand([["b", "a"], ["manager", "*"]], ["manager", "a", "b"]) == [["a", "b"], ["a", "manager"],
                                                                           ["b", "manager"]]


def test_expand_lists_a_pair_given_both_ways_once():
    """D8: [a, b] and [b, a] together expand to one pair."""
    assert expand([["a", "b"], ["b", "a"]], ["a", "b", "c"]) == [["a", "b"]]


# ---- D9 allows

def test_allows_is_symmetric():
    """D9: allows([[a, b]], {a, b}, b, a) is True; a session outside every pair is still not allowed."""
    assert allows([["a", "b"]], {"a", "b"}, "b", "a") is True
    assert allows([["a", "b"]], {"a", "b", "c"}, "c", "a") is False


# ---- D11 senders

def make_server(tmp_path: Path, names: list[str], edges) -> Server:
    """A Server over its own home (not started), with these sessions on the board and this graph.json."""
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "claude").mkdir()
    (tmp_path / "dist").mkdir()
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    server = Server(Config(home=home, claude_home=tmp_path / "claude", harness=harness, port=0, bind="127.0.0.1",
                           frontend_dist=tmp_path / "dist"))
    write_graph(home, edges)
    for i, name in enumerate(names):
        server.log.append({"ts": f"2026-11-15T00:00:{i:02d}.000Z", "type": "session_new", "id": uuid.uuid4().hex,
                           "name": name, "agent": "claude", "screen": f"flotilla_{name}",
                           "dir": str(tmp_path / name), "session_id": None, "role": "worker"})
    return server


def test_senders_are_both_ends_of_a_pair(tmp_path):
    """D11: under [[a, b]], senders(server, a) is [b] and senders(server, b) is [a]."""
    server = make_server(tmp_path, ["a", "b", "c"], [["a", "b"]])
    assert (list(senders(server, "a")), list(senders(server, "b"))) == (["b"], ["a"])


# ---- D12 add_speaks_to

def test_add_speaks_to_adds_one_pair_per_other(tmp_path):
    """D12: add_speaks_to(home, a, [b, c]) on [[b, a]] leaves [[b, a], [a, c]]."""
    write_graph(tmp_path, [["b", "a"]])
    add_speaks_to(tmp_path, "a", ["b", "c"])
    assert read_graph(tmp_path) == {"edges": [["b", "a"], ["a", "c"]]}


# ---- D13 flotilla graph

@needs_screen
def test_graph_prints_one_line_per_pair(flotilla):
    """D13: flotilla graph prints a <-> b per pair; the default graph prints manager <-> *."""
    flotilla.start_server()
    r = flotilla.cli("graph")
    assert (r.returncode, r.stdout) == (0, "manager <-> *\n"), r.stderr
    write_graph(flotilla.home, [["manager", "*"], ["a", "b"]])
    r = flotilla.cli("graph")
    assert (r.returncode, r.stdout) == (0, "manager <-> *\na <-> b\n"), r.stderr


@needs_screen
def test_graph_add_of_an_existing_pair_in_the_other_order_changes_nothing(flotilla):
    """D13: flotilla graph add b a on [[a, b]] prints added b <-> a and leaves the file unchanged."""
    flotilla.start_server()
    write_graph(flotilla.home, [["a", "b"]])
    r = flotilla.cli("graph", "add", "b", "a")
    assert (r.returncode, r.stdout) == (0, "added b <-> a\n"), r.stderr
    assert read_graph(flotilla.home) == {"edges": [["a", "b"]]}


@needs_screen
def test_graph_add_of_a_new_pair_appends_it(flotilla):
    """D13: flotilla graph add b a on a graph without the pair appends [b, a] and prints added b <-> a."""
    flotilla.start_server()
    write_graph(flotilla.home, [["manager", "*"]])
    r = flotilla.cli("graph", "add", "b", "a")
    assert (r.returncode, r.stdout) == (0, "added b <-> a\n"), r.stderr
    assert read_graph(flotilla.home) == {"edges": [["manager", "*"], ["b", "a"]]}


@needs_screen
def test_graph_rm_removes_the_pair_given_in_the_other_order(flotilla):
    """D13: flotilla graph rm b a on [[a, b]] removes the pair and prints removed b <-> a."""
    flotilla.start_server()
    write_graph(flotilla.home, [["manager", "*"], ["a", "b"]])
    r = flotilla.cli("graph", "rm", "b", "a")
    assert (r.returncode, r.stdout) == (0, "removed b <-> a\n"), r.stderr
    assert read_graph(flotilla.home) == {"edges": [["manager", "*"]]}


@needs_screen
def test_graph_rm_of_a_missing_pair_fails(flotilla):
    """D13: flotilla graph rm b a on a graph without the pair in either order prints graph.json has no edge b <-> a to
    stderr and exits 1, leaving the file as it was."""
    flotilla.start_server()
    write_graph(flotilla.home, [["manager", "*"], ["a", "c"]])
    r = flotilla.cli("graph", "rm", "b", "a")
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "graph.json has no edge b <-> a\n")
    assert read_graph(flotilla.home) == {"edges": [["manager", "*"], ["a", "c"]]}


@needs_screen
def test_graph_changes_still_refused_inside_a_session(flotilla):
    """D13: with FLOTILLA_NAME set, flotilla graph add and rm are refused: only the user changes the graph."""
    flotilla.start_server()
    write_graph(flotilla.home, [["manager", "*"], ["a", "b"]])
    env = flotilla.env(FLOTILLA_NAME="a")
    got = [flotilla.cli("graph", *args, env=env) for args in (("add", "a", "c"), ("rm", "b", "a"))]
    assert [(r.returncode, r.stderr.strip()) for r in got] == [(2, "refused: only the user changes the graph")] * 2
    assert read_graph(flotilla.home) == {"edges": [["manager", "*"], ["a", "b"]]}


# ---- D14 rename_in_edges

def test_rename_in_edges_renames_then_normalizes(tmp_path):
    """D14: rename_in_edges(home, a, z) on [[a, b], [z, b]] leaves [[z, b]]."""
    write_graph(tmp_path, [["a", "b"], ["z", "b"]])
    rename_in_edges(tmp_path, "a", "z")
    assert read_graph(tmp_path) == {"edges": [["z", "b"]]}


# ---- D17 property

NAMES = ("a", "b", "c")
END = st.sampled_from(["a", "b", "c", "*"])
EDGES = st.lists(st.tuples(END, END).map(list), max_size=8)


@given(edges=EDGES)
def test_normal_form_is_idempotent_and_keeps_who_may_talk(edges):
    """D17: normalize_edges is idempotent, and for distinct sessions x, y the normal form allows x and y to talk, in
    both directions, exactly when the original edges had an edge either way."""
    normal = graph.normalize_edges(edges)
    assert graph.normalize_edges(normal) == normal
    for x in NAMES:
        for y in NAMES:
            if x == y:
                continue
            either = has_edge(edges, x, y) or has_edge(edges, y, x)
            assert (has_edge(normal, x, y), has_edge(normal, y, x)) == (either, either), (x, y)
