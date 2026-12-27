"""flotilla graph (specs/flotilla-night.md A1), and the message rules of A2-A5, which round3 M13 reaches only through
the board tools (`flotilla say` and `flotilla ack` are gone). Messages reach the recipient's runner as peer blocks
(round 4 D3), so A3's inline/file split and A4's at-shell and attached refusals went with typing (sdk-only DR5). Rules
a test in test_r3_mcp.py already covers are not repeated here."""

import json

from conftest import needs_screen, wait_for
from ctl_fixtures import start
from mcp_fixtures import connect, mcp_session, message_lines, new_mcp, peer_block, refusal, say
from night_helpers import DEFAULT_GRAPH, edge, events_of, flotilla_messages, no_default_edges

pytestmark = needs_screen


def graph_file(flotilla):
    return json.loads((flotilla.home / "graph.json").read_text())


# ---- A1

def test_graph_starts_with_manager_edges_and_prints_them(flotilla):
    """A1 with undirected-graph D6/D13: on first use graph.json is {"edges": [["manager", "*"]]} and flotilla graph
    prints one a <-> b line per pair."""
    flotilla.start_server()
    r = flotilla.cli("graph")
    assert (r.returncode, r.stdout) == (0, "manager <-> *\n"), r.stderr
    assert graph_file(flotilla) == DEFAULT_GRAPH


def test_graph_add_and_rm_change_the_file(flotilla):
    """A1 with undirected-graph D13: flotilla graph add appends a pair, flotilla graph rm removes one; flotilla graph
    and graph.json follow."""
    flotilla.start_server()
    a, b = flotilla.name(), flotilla.name()
    r = flotilla.cli("graph", "add", a, b)
    assert (r.returncode, r.stdout) == (0, f"added {a} <-> {b}\n"), r.stderr
    assert graph_file(flotilla) == {"edges": [["manager", "*"], [a, b]]}
    r = flotilla.cli("graph", "rm", "manager", "*")
    assert (r.returncode, r.stdout) == (0, "removed manager <-> *\n"), r.stderr
    assert graph_file(flotilla) == {"edges": [[a, b]]}
    assert flotilla.cli("graph").stdout == f"{a} <-> {b}\n"


def test_graph_changes_refused_inside_a_session(flotilla):
    """A1: flotilla graph add and rm with FLOTILLA_NAME set print the refusal, exit 2, and leave graph.json unchanged."""
    flotilla.start_server()
    assert flotilla.cli("graph").returncode == 0
    before = (flotilla.home / "graph.json").read_text()
    env = flotilla.env(FLOTILLA_NAME="w1")
    for args in (("add", "w1", "w2"), ("rm", "manager", "*")):
        r = flotilla.cli("graph", *args, env=env)
        assert (r.returncode, r.stderr.strip()) == (2, "refused: only the user changes the graph"), args
    assert (flotilla.home / "graph.json").read_text() == before


# ---- A2-A5 through the MCP tools

def sender_and_recipient(flotilla):
    """w1 may message w2 and w2 may message w1 (one pair), both SDK sessions with the board tools."""
    no_default_edges(flotilla)
    w1, _, c1 = mcp_session(flotilla)
    w2, _ = new_mcp(flotilla)
    edge(flotilla, w1, w2)
    return w1, c1, w2


def delivered(flotilla, n, count, timeout=5.0):
    """The peer blocks session n got, waiting for at least count."""
    wait_for(lambda: len(message_lines(flotilla, f"flotilla_{n}")) >= count, timeout, 0.1)
    return message_lines(flotilla, f"flotilla_{n}")


def test_task_and_ack_with_card_and_re(mc):
    """A2/A5: a task reaches its owner as a peer block; an ack of a task carries the task's card and re in the log;
    ids count up."""
    start(mc)
    w, _ = new_mcp(mc)
    _, _, manager = mcp_session(mc, "manager")
    sent = manager.call("task", to=w, card_title="Fix the parser", text="please fix the parser")
    card = mc.get_json("/api/cards")[0]["id"]
    assert delivered(mc, w, 1) == [peer_block("manager", "task", sent["id"], "please fix the parser")]
    cw = connect(mc, w)
    got = cw.call("ack", id=sent["id"], text="on it")
    assert delivered(mc, "manager", 1) == [peer_block(w, "ack", got["id"], "on it")]
    assert [(e["id"], e["kind"], e["card"], e["re"]) for e in flotilla_messages(mc)] == [
        (sent["id"], "task", card, None), (got["id"], "ack", card, sent["id"])]


def test_refuses_recipient_whose_screen_is_gone(mc):
    """A4: a recipient whose screen was killed: empty text still wins, then <to> is not running; logged, nothing
    sent."""
    start(mc)
    w1, c1, w2 = sender_and_recipient(mc)
    mc.kill_runner(w2)
    mc.wait_session(w2, {"running": False})
    assert refusal(c1.call, "tell", to=w2, text="") == "empty text"
    assert refusal(c1.call, "tell", to=w2, text="hello") == f"{w2} is not running"
    assert events_of(mc, "refused")[-1]["reason"] == f"{w2} is not running"
    assert flotilla_messages(mc) == []


def test_say_helper_maps_kinds_to_tools(mc):
    """A2: info, ask, answer, ack and refuse messages through the MCP tools are logged with their kinds and re."""
    start(mc)
    w1, c1, w2 = sender_and_recipient(mc)
    c2 = connect(mc, w2)
    say(c1, w2, "ask", "which file?")          # m1
    say(c2, w1, "answer", "parser.py", re="m1")  # m2
    say(c1, w2, "info", "thanks")              # m3
    say(c2, w1, "ack", re="m3")                # m4
    assert [(e["id"], e["from"], e["kind"], e["re"]) for e in flotilla_messages(mc)] == [
        ("m1", w1, "ask", None), ("m2", w2, "answer", "m1"), ("m3", w1, "info", None), ("m4", w2, "ack", "m3")]
