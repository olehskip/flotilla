"""Messages between sessions seen in transcripts: events (D15), /api/messages (D16, D17), /api/graph (D18)."""

import json
from types import SimpleNamespace

from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events

from board_fixtures import T0, at, incoming, send_message
from conftest import needs_screen, wait_for, quiet

pytestmark = needs_screen

EVENT_KEYS = {"ts", "type", "seen_in", "direction", "from", "to", "kind", "summary", "text", "sent"}
ITEM_KEYS = {"sent", "from", "to", "kind", "summary", "text", "seen", "via", "allowed"}  # via, allowed: night A6
EXT = "acme-app-081126"
EXT_PID = 4064136
AGENT_ID = "a044fd2d1e477355e"


class W:
    """A flotilla session started by flotilla new, with its fake claude."""

    def __init__(self, flotilla):
        self.flotilla = flotilla
        self.name = flotilla.name()
        r = flotilla.cli("new", self.name)
        assert r.returncode == 0, r.stderr
        self.screen = f"flotilla_{self.name}"
        fake = flotilla.wait_fake(self.screen)
        self.pid, self.sid = fake["pid"], fake["session_id"]
        self.reg_name = flotilla.registry(self.pid)["name"]

    def append(self, *records):
        self.flotilla.fake_append(self.screen, list(records))

    def subagent(self, aid, *records):
        path = self.flotilla.claude_home / "projects" / "x" / self.sid / "subagents" / f"agent-{aid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in records))


def start(flotilla, count):
    flotilla.start_server()
    ws = [W(flotilla) for _ in range(count)]
    for w in ws:
        flotilla.wait_session(w.name, {"running": True, "status": "idle"})
    return ws


def message_events(flotilla):
    return [e for e in flotilla.events() if e.get("type") == "message"]


def wait_events(flotilla, count, timeout=5.0):
    return wait_for(lambda: len(message_events(flotilla)) >= count and message_events(flotilla), timeout) or message_events(flotilla)


def without(d, *keys):
    return {k: v for k, v in d.items() if k not in keys}


# ---- D15

def test_message_events_resolve_flotilla_sessions(flotilla):
    """D15: an out and an in message between two flotilla sessions are logged with from/to resolved to session names, full text."""
    w1, w2 = start(flotilla, 2)
    long_text = "two findings: " + "z" * 5000
    w1.append(send_message(at(T0, 40), {"to": w2.reg_name, "summary": "review done", "message": long_text}))
    w2.append(incoming(at(T0, 41), w1.pid, w1.reg_name, long_text))
    events = wait_events(flotilla, 2)
    assert [set(e) for e in events] == [EVENT_KEYS, EVENT_KEYS]
    by_dir = {e["direction"]: e for e in events}
    assert without(by_dir["out"], "ts") == {
        "type": "message", "seen_in": w1.name, "direction": "out", "from": w1.name, "to": w2.name,
        "kind": "session", "summary": "review done", "text": long_text, "sent": at(T0, 40)}
    assert without(by_dir["in"], "ts") == {
        "type": "message", "seen_in": w2.name, "direction": "in", "from": w1.name, "to": w2.name,
        "kind": "session", "summary": None, "text": long_text, "sent": at(T0, 41)}


def test_message_events_keep_raw_names_that_do_not_resolve(flotilla):
    """D15: from_name is kept when no flotilla session has from_pid; an out to a name no registry has keeps the raw to."""
    (w1,) = start(flotilla, 1)
    w1.append(incoming(at(T0, 0), EXT_PID, EXT, "please review MR 19"),
              send_message(at(T0, 40), {"to": "nobody-here", "message": "two findings"}))
    events = wait_events(flotilla, 2)
    by_dir = {e["direction"]: e for e in events}
    assert len(events) == 2
    assert without(by_dir["in"], "ts") == {
        "type": "message", "seen_in": w1.name, "direction": "in", "from": EXT, "to": w1.name,
        "kind": "session", "summary": None, "text": "please review MR 19", "sent": at(T0, 0)}
    assert without(by_dir["out"], "ts") == {
        "type": "message", "seen_in": w1.name, "direction": "out", "from": w1.name, "to": "nobody-here",
        "kind": "session", "summary": None, "text": "two findings", "sent": at(T0, 40)}


def test_message_events_from_subagent_transcripts(flotilla):
    """D15: a message in a subagent's transcript is logged with seen_in and from <name>/<subagent id>."""
    w1, w2 = start(flotilla, 2)
    w1.subagent("sub1", send_message(at(T0, 5), {"to": w2.reg_name, "message": "hello from the sub"}),
                send_message(at(T0, 6), {"to": AGENT_ID, "message": "check the fix", "recipient_kind": "agent"}))
    events = wait_events(flotilla, 2)
    assert [without(e, "ts") for e in events] == [
        {"type": "message", "seen_in": f"{w1.name}/sub1", "direction": "out", "from": f"{w1.name}/sub1",
         "to": w2.name, "kind": "session", "summary": None, "text": "hello from the sub", "sent": at(T0, 5)},
        {"type": "message", "seen_in": f"{w1.name}/sub1", "direction": "out", "from": f"{w1.name}/sub1",
         "to": AGENT_ID, "kind": "agent", "summary": None, "text": "check the fix", "sent": at(T0, 6)},
    ]


def test_message_events_not_logged_again_after_restart(flotilla):
    """D15: a message already logged is not logged again, neither by later polls nor after a restart."""
    w1, w2 = start(flotilla, 2)
    w1.append(send_message(at(T0, 40), {"to": w2.reg_name, "message": "two findings"}))
    w2.append(incoming(at(T0, 41), w1.pid, w1.reg_name, "two findings"))
    first = wait_events(flotilla, 2)
    assert len(first) == 2
    quiet(10)
    assert message_events(flotilla) == first
    assert flotilla.stop_server() == 0
    flotilla.start_server(password=False)
    flotilla.wait_session(w1.name, {"running": True})
    quiet(10)
    assert message_events(flotilla) == first


# ---- D16

def scenario(flotilla):
    """w1 and w2 exchange messages; one from outside flotilla; one from w1's subagent sub1 to an agent."""
    w1, w2 = start(flotilla, 2)
    w1.append(send_message(at(T0, 10), {"to": w2.reg_name, "summary": "s1", "message": "m1"}),
              send_message(at(T0, 30), {"to": "ext-x", "message": "m3"}),
              send_message(at(T0, 500), {"to": w2.reg_name, "message": "late"}))
    w2.append(incoming(at(T0, 11), w1.pid, w1.reg_name, "m1"),
              incoming(at(T0, 20), EXT_PID, EXT, "m2"),
              incoming(at(T0, 700), w1.pid, w1.reg_name, "late"))
    w1.subagent("sub1", send_message(at(T0, 40), {"to": AGENT_ID, "message": "m5", "recipient_kind": "agent"}))
    wait_events(flotilla, 7)
    wait_for(lambda: len(flotilla.get_json("/api/messages")) >= 6, 5.0)
    return w1, w2


def seed_observed(flotilla, names, messages):
    """D16 (fast-tests D5): Start the real API from already-observed transcript message events."""
    sessions = [
        {"ts": at(T0, -10 + i), "type": "session_new", "id": name, "name": name, "agent": "claude",
         "screen": f"flotilla_{name}", "dir": str(flotilla.home), "session_id": None}
        for i, name in enumerate(names)
    ]
    events = [
        {"ts": at(T0, k), "type": "message", "seen_in": sender if direction == "out" else receiver,
         "direction": direction, "from": sender, "to": receiver, "kind": kind, "summary": summary,
         "text": text, "sent": at(T0, when)}
        for k, (when, direction, sender, receiver, kind, summary, text) in enumerate(messages, 1000)
    ]
    seed_events(flotilla, sessions + events)
    flotilla.start_server()


def expected_items(w1, w2):
    """Newest first; in-only items have kind session and summary null (Rulings, D15/D16).

    night A6: observed items carry via claude and allowed; the default graph.json has no edge w1 -> w2, so those are
    not allowed; an item with a name that is not a flotilla session is allowed."""
    obs = {"via": "claude"}
    return [
        {"sent": at(T0, 700), "from": w1.name, "to": w2.name, "kind": "session", "summary": None, "text": "late",
         "seen": ["in"], **obs, "allowed": False},
        {"sent": at(T0, 500), "from": w1.name, "to": w2.name, "kind": "session", "summary": None, "text": "late",
         "seen": ["out"], **obs, "allowed": False},
        {"sent": at(T0, 40), "from": f"{w1.name}/sub1", "to": AGENT_ID, "kind": "agent", "summary": None,
         "text": "m5", "seen": ["out"], **obs, "allowed": True},
        {"sent": at(T0, 30), "from": w1.name, "to": "ext-x", "kind": "session", "summary": None, "text": "m3",
         "seen": ["out"], **obs, "allowed": True},
        {"sent": at(T0, 20), "from": EXT, "to": w2.name, "kind": "session", "summary": None, "text": "m2",
         "seen": ["in"], **obs, "allowed": True},
        {"sent": at(T0, 10), "from": w1.name, "to": w2.name, "kind": "session", "summary": "s1", "text": "m1",
         "seen": ["out", "in"], **obs, "allowed": False},
    ]


def test_messages_newest_first_and_merged_across_sides(flotilla):
    """D16: /api/messages lists items newest first; an out and its in within 60 s are one item with seen [out, in]."""
    w1, w2 = scenario(flotilla)
    items = flotilla.get_json("/api/messages")
    assert [set(i) for i in items] == [ITEM_KEYS] * len(items)
    assert items == expected_items(w1, w2)


def test_messages_filtered_by_session_and_limited(inproc):
    """D16 (fast-tests D5): Session filters include subagents, and limit caps the count."""
    w1, w2 = SimpleNamespace(name="w1"), SimpleNamespace(name="w2")
    seed_observed(inproc, [w1.name, w2.name], [
        (10, "out", w1.name, w2.name, "session", "s1", "m1"),
        (11, "in", w1.name, w2.name, "session", None, "m1"),
        (20, "in", EXT, w2.name, "session", None, "m2"),
        (30, "out", w1.name, "ext-x", "session", None, "m3"),
        (40, "out", f"{w1.name}/sub1", AGENT_ID, "agent", None, "m5"),
        (500, "out", w1.name, w2.name, "session", None, "late"),
        (700, "in", w1.name, w2.name, "session", None, "late"),
    ])
    want = expected_items(w1, w2)
    assert inproc.get_json(f"/api/messages?session={w2.name}") == [want[i] for i in (0, 1, 4, 5)]
    assert inproc.get_json(f"/api/messages?session={w1.name}") == [want[i] for i in (0, 1, 2, 3, 5)]
    assert inproc.get_json("/api/messages?limit=2") == want[:2]
    assert inproc.get_json(f"/api/messages?session={w1.name}&limit=3") == [want[i] for i in (0, 1, 2)]


def test_messages_limit_above_1000_is_1000(inproc):
    """D16 (+ Rulings, fast-tests D5): Limit defaults to 200, and limit=5000 behaves as limit=1000."""
    seed_observed(inproc, ["w1"], [
        (k, "out", "w1", "ext-x", "session", None, f"n{k}") for k in range(1005)
    ])
    texts = lambda q: [i["text"] for i in inproc.get_json(f"/api/messages{q}")]  # noqa: E731
    newest = [f"n{k}" for k in range(1004, -1, -1)]
    assert texts("") == newest[:200]
    assert texts("?limit=1000") == newest[:1000]
    assert texts("?limit=5000") == newest[:1000]


# ---- D17

def test_message_between_two_board_sessions_within_5s(flotilla):
    """D17 (+ night A6 via/allowed): G's record 4 sent by w1 to w2's registry name and its enqueue in w2 give one item within 5 s."""
    w1, w2 = start(flotilla, 2)
    w1.append(send_message(at(T0, 40), {"to": w2.reg_name, "summary": "review done", "message": "two findings"}))
    w2.append(incoming(at(T0, 41), w1.pid, w1.reg_name, "two findings"))
    want = [{"sent": at(T0, 40), "from": w1.name, "to": w2.name, "kind": "session", "summary": "review done",
             "text": "two findings", "seen": ["out", "in"], "via": "claude", "allowed": False}]
    items = None

    def ok():
        nonlocal items
        items = flotilla.get_json("/api/messages")
        return items == want
    wait_for(ok, 5.0)
    assert items == want


# ---- D18

def test_graph_without_agents(flotilla):
    """D18 (+ night A8 allowed on edges): /api/graph (agents=0 by default) has every flotilla session as a node, outside names via edges, edges counted per pair."""
    w1, w2 = scenario(flotilla)
    w3 = W(flotilla)
    flotilla.fake_exit(w3.screen)
    flotilla.wait_session(w3.name, {"running": False})
    want = {
        "nodes": sorted([{"id": w1.name, "flotilla": True, "running": True},
                         {"id": w2.name, "flotilla": True, "running": True},
                         {"id": w3.name, "flotilla": True, "running": False},
                         {"id": EXT, "flotilla": False, "running": None},
                         {"id": "ext-x", "flotilla": False, "running": None}], key=lambda n: n["id"]),
        "edges": [{"from": EXT, "to": w2.name, "count": 1, "last": at(T0, 20),
                   "open": 0, "overdue": 0, "allowed": True},
                  {"from": w1.name, "to": "ext-x", "count": 1, "last": at(T0, 30),
                   "open": 0, "overdue": 0, "allowed": True},
                  {"from": w1.name, "to": w2.name, "count": 3, "last": at(T0, 700),
                   "open": 0, "overdue": 0, "allowed": False}],
    }
    assert without(flotilla.get_json("/api/graph"), "graph") == want
    assert without(flotilla.get_json("/api/graph?agents=0"), "graph") == want


def test_graph_with_agents(flotilla):
    """D18 (+ Rulings, + night A8 allowed, + graph-rework G2): agents=1 adds agent-kind items and subagent senders; subagent and non-flotilla nodes have flotilla false, running null."""
    w1, w2 = scenario(flotilla)
    g = flotilla.get_json("/api/graph?agents=1")
    assert g["edges"] == [{"from": EXT, "to": w2.name, "count": 1, "last": at(T0, 20),
                           "open": 0, "overdue": 0, "allowed": True},
                          {"from": w1.name, "to": "ext-x", "count": 1, "last": at(T0, 30),
                           "open": 0, "overdue": 0, "allowed": True},
                          {"from": w1.name, "to": w2.name, "count": 3, "last": at(T0, 700),
                           "open": 0, "overdue": 0, "allowed": False},
                          {"from": f"{w1.name}/sub1", "to": AGENT_ID, "count": 1, "last": at(T0, 40),
                           "open": 0, "overdue": 0, "allowed": True}]
    assert [n["id"] for n in g["nodes"]] == sorted([w1.name, w2.name, EXT, "ext-x", f"{w1.name}/sub1", AGENT_ID])
    flotilla_ids = {w1.name, w2.name}
    assert g["nodes"] == [{"id": i, "flotilla": i in flotilla_ids, "running": True if i in flotilla_ids else None}
                          for i in sorted([w1.name, w2.name, EXT, "ext-x", f"{w1.name}/sub1", AGENT_ID])]


def test_graph_lists_flotilla_sessions_without_messages(flotilla):
    """D18: every flotilla session is a node even with no messages; no edges then."""
    w1, w2 = start(flotilla, 2)
    assert without(flotilla.get_json("/api/graph"), "graph") == {
        "nodes": [{"id": w1.name, "flotilla": True, "running": True}, {"id": w2.name, "flotilla": True, "running": True}],
        "edges": []}
