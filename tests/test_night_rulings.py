"""Rulings of specs/flotilla-night.md: user messages on /api/messages (A6 ruling), session_rename and session_forget in the fold (C4 ruling).

The logs are seeded before flotilla serve starts, so the server folds them as it does after a restart (flotilla-mvp D19).
"""

import pytest
from conftest import needs_screen
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import flotilla_items, flotilla_message, minutes_ago, seed_events, shift


@pytest.fixture
def flotilla(inproc):
    return inproc

pytestmark = needs_screen


def session_new(ts, name):
    return {"ts": ts, "type": "session_new", "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def card(ts, cid, title, by):
    return {"ts": ts, "type": "card", "id": cid, "title": title, "spec": None, "by": by}


def card_ids(cards):
    return set(cards) if isinstance(cards, dict) else {c["id"] for c in cards}


def test_user_messages_listed_with_via_user_and_not_graph_edges(flotilla):
    """A6 ruling: a message the user sent from the page is in /api/messages with via user, from user; /api/graph has no edge for it."""
    w = flotilla.name()
    t = minutes_ago(3)
    seed_events(flotilla, [session_new(t, w),
                       {"ts": shift(t, 1), "type": "message", "via": "user", "from": "user", "to": w,
                        "text": "please look at MR 4"}])
    flotilla.start_server()
    items = [i for i in flotilla.get_json("/api/messages") if i.get("via") == "user"]
    assert [(i["via"], i["from"], i["to"], i["text"]) for i in items] == [("user", "user", w, "please look at MR 4")]
    assert flotilla.get_json("/api/graph")["edges"] == []


def renamed_log(flotilla):
    """a starts, a card by a is assigned to a, x and a exchange messages, a is renamed b, then b answers x."""
    a, b, x = flotilla.name(), flotilla.name(), flotilla.name()
    t = minutes_ago(10)
    events = [
        session_new(t, a),
        session_new(shift(t, 1), x),
        card(shift(t, 2), "c1", "Fix the parser", a),
        flotilla_message(shift(t, 3), "m1", x, a, "task", "fix it", card="c1"),
        flotilla_message(shift(t, 4), "m2", a, x, "ack", "", card="c1", re="m1"),
        flotilla_message(shift(t, 5), "m3", x, a, "ask", "which file?"),
        {"ts": shift(t, 6), "type": "session_rename", "old": a, "new": b},
        flotilla_message(shift(t, 7), "m4", b, x, "answer", "parser.py", re="m3"),
    ]
    seed_events(flotilla, events)
    flotilla.start_server()
    return a, b, x


def test_rename_moves_board_entry(flotilla):
    """C4 (+ ruling): after session_rename the board has the session under its new name only, its flotilla_<old> screen as flotilla_<new>."""
    a, b, x = renamed_log(flotilla)
    sessions = flotilla.board()["sessions"]
    assert (a in sessions, b in sessions, x in sessions) == (False, True, True)
    assert sessions[b]["screen"] == f"flotilla_{b}"


def test_rename_keeps_adopted_screen_name(flotilla):
    """C4: a screen session of an older flotilla (adopted, its own screen name), renamed, keeps its screen name."""
    a, b = flotilla.name(), flotilla.name()
    t = minutes_ago(5)
    seed_events(flotilla, [{**session_new(t, a), "screen": f"claude-{a}"},
                       {"ts": shift(t, 1), "type": "session_rename", "old": a, "new": b}])
    flotilla.start_server()
    sessions = flotilla.board()["sessions"]
    assert (a in sessions, sessions.get(b, {}).get("screen")) == (False, f"claude-{a}")


def test_rename_applies_to_logged_messages_and_reply_state(flotilla):
    """C4 ruling: messages logged before the rename show the new name in from/to, and a reply under the new name answers them."""
    a, b, x = renamed_log(flotilla)
    items = flotilla_items(flotilla.get_json("/api/messages"))
    assert {mid: (i["from"], i["to"], i["state"]) for mid, i in items.items()} == {
        "m1": (x, b, "answered"), "m2": (b, x, "closed"), "m3": (x, b, "answered"), "m4": (b, x, "open")}


def test_rename_applies_to_cards(flotilla):
    """C4 ruling: a card made by and owned by the renamed session shows the new name in by and owner."""
    a, b, x = renamed_log(flotilla)
    (c1,) = flotilla.get_json("/api/cards")
    assert (c1["id"], c1["by"], c1["owner"], c1["state"]) == ("c1", b, b, "doing")



def test_forget_removes_only_the_board_entry(flotilla):
    """C4 ruling: session_forget removes the board entry; messages and cards keep the forgotten name."""
    a, x = flotilla.name(), flotilla.name()
    t = minutes_ago(10)
    seed_events(flotilla, [
        session_new(t, a),
        session_new(shift(t, 1), x),
        card(shift(t, 2), "c1", "Fix the parser", a),
        flotilla_message(shift(t, 3), "m1", x, a, "task", "fix it", card="c1"),
        {"ts": shift(t, 4), "type": "session_forget", "name": a},
    ])
    flotilla.start_server()
    sessions = flotilla.board()["sessions"]
    assert (a in sessions, x in sessions) == (False, True)
    items = flotilla_items(flotilla.get_json("/api/messages"))
    assert (items["m1"]["from"], items["m1"]["to"]) == (x, a)
    (c1,) = flotilla.get_json("/api/cards")
    assert (c1["by"], c1["owner"], c1["state"]) == (a, a, "assigned")
