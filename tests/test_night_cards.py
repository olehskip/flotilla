"""Cards and the manager's board (specs/flotilla-night.md B1-B3)."""

import json

from conftest import REPO, needs_screen, wait_for, warm_serve
from ctl_fixtures import start
from mcp_fixtures import connect, mcp_session, new_mcp
from night_helpers import card_add, events_of, flotilla_message, minutes_ago, seed_events, shift, without

pytestmark = [needs_screen, warm_serve]


def card_list(flotilla):
    r = flotilla.cli("card", "list")
    assert r.returncode == 0, r.stderr
    return r.stdout.splitlines()


def cards(flotilla):
    return flotilla.get_json("/api/cards")


def card(flotilla, cid):
    return next(c for c in cards(flotilla) if c["id"] == cid)


def state_owner(flotilla, cid, want):
    """(state, owner) of card cid, polled for up to 5 s until it equals want."""
    got = None

    def ok():
        nonlocal got
        got = (card(flotilla, cid)["state"], card(flotilla, cid)["owner"])
        return got == want
    wait_for(ok, 5.0)
    return got


# ---- B1

def test_card_add_prints_ids_and_logs_cards(flotilla):
    """B1 (+ Ruling: --spec made absolute against the caller's folder, here the repo): flotilla card add prints c1, c2 in log order and logs card events; by is FLOTILLA_NAME or user."""
    flotilla.start_server()
    assert card_add(flotilla, "Fix the parser", "--spec", "specs/parser.md") == "c1"
    assert card_add(flotilla, "Write the docs", sender="w1") == "c2"
    assert [without(e, "ts") for e in events_of(flotilla, "card")] == [
        {"type": "card", "id": "c1", "title": "Fix the parser", "spec": str(REPO / "specs" / "parser.md"), "by": "user"},
        {"type": "card", "id": "c2", "title": "Write the docs", "spec": None, "by": "w1"}]


def test_card_list_lines(flotilla):
    """B1: flotilla card list prints <id> <state> <owner> <title> lines, - for no owner."""
    flotilla.start_server()
    card_add(flotilla, "Fix the parser")
    card_add(flotilla, "Write the docs")
    assert card_list(flotilla) == ["c1 open - Fix the parser", "c2 open - Write the docs"]


def test_post_cards_adds_a_card_by_user(flotilla):
    """B1: POST /api/cards {"title", "spec"?} answers 200 {"id": "c1"} and logs a card by user."""
    flotilla.start_server()
    status, _, body = flotilla.post_json("/api/cards", {"title": "From the page"})
    assert (status, json.loads(body)) == (200, {"id": "c1"})
    status, _, body = flotilla.post_json("/api/cards", {"title": "With a spec", "spec": "specs/x.md"})
    assert (status, json.loads(body)) == (200, {"id": "c2"})
    assert [without(e, "ts") for e in events_of(flotilla, "card")] == [
        {"type": "card", "id": "c1", "title": "From the page", "spec": None, "by": "user"},
        {"type": "card", "id": "c2", "title": "With a spec", "spec": "specs/x.md", "by": "user"}]


def test_post_cards_cross_origin_refused(flotilla):
    """B1 / Interface: POST /api/cards without an Origin answers 403 cross-origin request and adds no card."""
    flotilla.start_server()
    status, _, body = flotilla.post_json("/api/cards", {"title": "x"}, origin=None)
    assert (status, json.loads(body)) == (403, {"detail": "cross-origin request"})
    assert events_of(flotilla, "card") == []


def test_get_cards_new_card(flotilla):
    """B2 (+ Ruling: CLI --spec stored absolute): GET /api/cards lists a new card open, owner none, no messages."""
    flotilla.start_server()
    card_add(flotilla, "Fix the parser", "--spec", "specs/parser.md")
    assert cards(flotilla) == [{"id": "c1", "title": "Fix the parser", "spec": str(REPO / "specs" / "parser.md"), "by": "user",
                            "state": "open", "owner": None, "messages": []}]


# ---- B2 card states driven by messages (round3 M13: messages come through the MCP tools; the fold is checked on a
# seeded log, which also covers the kinds blocked, status and done that the MCP tools do not send)

def session_new(ts, name):
    return {"ts": ts, "type": "session_new", "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def card_event(ts, cid, title, by="user"):
    return {"ts": ts, "type": "card", "id": cid, "title": title, "spec": None, "by": by}


def seeded_card(flotilla, steps):
    """w1 and w2, card c1, then the messages steps(w1, w2, w3) (ts one second apart); start flotilla serve."""
    w1, w2, w3 = flotilla.name(), flotilla.name(), flotilla.name()
    t = minutes_ago(5)
    events = [session_new(t, w1), session_new(t, w2), session_new(t, w3),
              card_event(shift(t, 1), "c1", "Fix the parser")]
    msgs = steps(w1, w2, w3)
    for k, (mid, sender, to, kind, text, re) in enumerate(msgs):
        events.append(flotilla_message(shift(t, 2 + k), mid, sender, to, kind, text, card="c1", re=re))
    seed_events(flotilla, events)
    flotilla.start_server()
    return (w1, w2, w3), t


def test_card_follows_task_ack_blocked_status_done(flotilla):
    """B2: task -> assigned (owner the recipient); the owner's ack -> doing, blocked -> blocked, status -> doing,
    done -> done."""
    (w1, w2, _), _ = seeded_card(flotilla, lambda w1, w2, w3: [
        ("m1", w1, w2, "task", "fix it", None), ("m2", w2, w1, "ack", "on it", "m1"),
        ("m3", w2, w1, "blocked", "need the token", None), ("m4", w2, w1, "status", "unblocked, going on", None),
        ("m5", w2, w1, "done", "fixed in MR 3", None)])
    assert cards(flotilla) == [{"id": "c1", "title": "Fix the parser", "spec": None, "by": "user", "state": "done",
                                "owner": w2, "messages": ["m1", "m2", "m3", "m4", "m5"]}]
    assert card_list(flotilla) == [f"c1 done {w2} Fix the parser"]


def test_refused_task_reopens_card(flotilla):
    """B2: a refuse of the task sets the card back to open with no owner."""
    seeded_card(flotilla, lambda w1, w2, w3: [("m1", w1, w2, "task", "fix it", None),
                                             ("m2", w2, w1, "refuse", "not my area", "m1")])
    assert state_owner(flotilla, "c1", ("open", None)) == ("open", None)
    assert card(flotilla, "c1")["messages"] == ["m1", "m2"]
    assert card_list(flotilla) == ["c1 open - Fix the parser"]


def test_status_from_someone_else_does_not_move_card(flotilla):
    """B2: only the owner's ack/status move an assigned card to doing; a status from another session leaves it
    assigned."""
    (w1, w2, _), _ = seeded_card(flotilla, lambda w1, w2, w3: [("m1", w1, w2, "task", "fix it", None),
                                                               ("m2", w3, w1, "status", "looking too", None)])
    assert state_owner(flotilla, "c1", ("assigned", w2)) == ("assigned", w2)


def test_task_and_ack_through_mcp_move_card_to_doing(mc):
    """B2 with round3 M3/M13: the manager's task tool creates the card and assigns it; the recipient's ack through its
    MCP tool moves it to doing."""
    start(mc)
    w, _ = new_mcp(mc)
    _, _, manager = mcp_session(mc, "manager")
    sent = manager.call("task", to=w, card_title="Fix the parser", text="fix it")
    cid = cards(mc)[0]["id"]
    assert state_owner(mc, cid, ("assigned", w)) == ("assigned", w)
    connect(mc, w).call("ack", id=sent["id"], text="on it")
    assert state_owner(mc, cid, ("doing", w)) == ("doing", w)


def test_cards_in_id_order(flotilla):
    """B2: GET /api/cards is in id order."""
    flotilla.start_server()
    for title in ("one", "two", "three"):
        card_add(flotilla, title)
    assert [(c["id"], c["title"]) for c in cards(flotilla)] == [("c1", "one"), ("c2", "two"), ("c3", "three")]


# ---- B3

def test_flotilla_board_prints_json_inside_a_session(flotilla):
    """B3: flotilla board inside a session prints the board as JSON with sessions, cards and the open messages."""
    (w1, w2, _), _ = seeded_card(flotilla, lambda w1, w2, w3: [("m1", w1, w2, "task", "fix it", None)])
    r = flotilla.cli("board", env=flotilla.env(FLOTILLA_NAME=w1))
    assert r.returncode == 0, r.stderr
    board = json.loads(r.stdout)
    assert {"sessions", "cards"} <= set(board), sorted(board)
    sessions = board["sessions"]
    names = set(sessions) if isinstance(sessions, dict) else {s.get("name") for s in sessions}
    assert {w1, w2} <= names
    card_ids = set(board["cards"]) if isinstance(board["cards"], dict) else {c.get("id") for c in board["cards"]}
    assert card_ids == {"c1"}
    rest = json.dumps({k: v for k, v in board.items() if k not in ("sessions", "cards")})
    assert '"m1"' in rest, sorted(board)
