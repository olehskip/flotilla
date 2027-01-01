"""Session control from the page and the CLI: send (C1), interrupt (C2), stop and forget (C3), rename (C4)."""

import json
import time

from board_fixtures import send_message
from conftest import needs_screen, wait_for, quiet
from ctl_fixtures import (
    cli,
    events_of,
    lines,
    new_idle,
    now_ts,
    post,
    start,
    strip_ts,
    wait_user_texts,
)
from mcp_fixtures import mcp_session
from sdk_fixtures import controls

from inproc_fixtures import inproc  # noqa: F401

NAME_RULE = "name must be 1-48 lowercase letters, digits, - or _, starting with a letter or digit"
EXT = "acme-app-081126"


def screen_gone(flotilla, n):
    flotilla.kill_runner(n)
    s = flotilla.wait_session(n, {"running": False})
    assert s and s["running"] is False, s


# ---- C1 send

def test_send_types_text_and_answers(ctl):
    """C1 as changed by round2 Q1: POST send answers 200 {"id": "u1", "state": "queued"}, and the delivery step types
    the text into the session's screen."""
    start(ctl)
    n, fake = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "hello there"}) == (200, {"id": "u1", "state": "queued"})
    assert wait_user_texts(ctl, fake["session_id"], ["hello there"], timeout=10) == ["hello there"]


def test_send_keeps_newlines(ctl):
    """C1 (and the typing ruling): newlines in the text are kept and the text arrives as one input."""
    start(ctl)
    n, fake = new_idle(ctl)
    status, _ = post(ctl, f"/api/sessions/{n}/send", {"text": "line one\nline two"})
    assert status == 200
    want = ["line one\nline two"]
    assert wait_user_texts(ctl, fake["session_id"], want) == want


def test_send_logs_user_message_event(ctl):
    """C1 with round2 Q2: the delivered send is logged as {"type": "message", "via": "user", "from": "user", "to": name,
    "text"}, full text."""
    start(ctl)
    n, _ = new_idle(ctl)
    text = "please look at\nthe parser " + "z" * 400
    assert post(ctl, f"/api/sessions/{n}/send", {"text": text})[0] == 200
    sent = wait_for(lambda: [e for e in events_of(ctl, "message") if e.get("via") == "user"], 10)
    assert [strip_ts(e) for e in sent] == [{"type": "message", "via": "user", "from": "user", "to": n, "text": text}]


def test_send_refused_not_running(ctl):
    """C1: a session whose screen ended gives 409 {"detail": "<name> is not running"}."""
    start(ctl)
    n, _ = new_idle(ctl)
    screen_gone(ctl, n)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "hi"}) == (409, {"detail": f"{n} is not running"})


def test_send_empty_text_is_409(ctl):
    """C1 as changed by round2 Q1: a text empty after trimming answers 409 {"detail": "empty text"} and types nothing."""
    start(ctl)
    n, _ = new_idle(ctl)
    got = [post(ctl, f"/api/sessions/{n}/send", {"text": t}) for t in ("", "  \n ")]
    assert got == [(409, {"detail": "empty text"})] * 2
    quiet(8)
    assert lines(ctl, f"flotilla_{n}") == []


def test_send_cross_origin_is_403(inproc):
    """C1 (Interface: every POST has the same-origin check): no Origin gives 403 and types nothing."""
    inproc.start_server()
    assert post(inproc, "/api/sessions/any/send", {"text": "hi"}, origin=None) == (403, {"detail": "cross-origin request"})
    assert events_of(inproc, "user_send") == []


# ---- C2 interrupt

def held_turn(flotilla, n, sid, text="work"):
    """A send that keeps the fake claude's turn open (busy) until released or interrupted."""
    assert post(flotilla, f"/api/sessions/{n}/send", {"text": f"{text} [hold]"})[0] == 200
    s = flotilla.wait_session(n, {"status": "busy"}, timeout=10)
    assert s and s["status"] == "busy", s


def test_interrupt_reaches_claude(ctl):
    """C2 for SDK sessions (round 4 D2): POST interrupt answers 200 {"message": "interrupted <name>"} and calls the
    client's interrupt; the turn ends and nothing is typed."""
    start(ctl)
    n, fake = new_idle(ctl)
    held_turn(ctl, n, fake["session_id"])
    assert post(ctl, f"/api/sessions/{n}/interrupt") == (200, {"message": f"interrupted {n}"})
    assert wait_for(lambda: controls(ctl, fake["session_id"], "interrupt"), 5, 0.1)
    s = ctl.wait_session(n, {"status": "idle"}, timeout=10)
    assert s["status"] == "idle", s
    assert lines(ctl, f"flotilla_{n}") == ["work [hold]"]


def test_interrupt_refused_not_running(ctl):
    """C2: same refusal as C1 when the screen ended."""
    start(ctl)
    n, _ = new_idle(ctl)
    screen_gone(ctl, n)
    assert post(ctl, f"/api/sessions/{n}/interrupt") == (409, {"detail": f"{n} is not running"})


# ---- C3 stop and forget

def test_stop_ends_the_session(ctl):
    """C3 for SDK sessions (round 4 D6): POST stop answers 200 {"message": "stopping <name>"}; the runner stops Claude
    and exits, and the board shows the session not running."""
    start(ctl)
    n, fake = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{n}/stop") == (200, {"message": f"stopping {n}"})
    s = ctl.wait_session(n, {"running": False}, timeout=15)
    assert s and s["running"] is False, s
    assert wait_for(lambda: ctl.runner_pid(n) is None, 15, 0.2)
    assert lines(ctl, f"flotilla_{n}") == []


def test_forget_removes_session_without_screen(inproc):
    """C3 (fast-tests D5): Forget a stopped session, remove it from the board and log session_forget."""
    inproc.start_server()
    n = inproc.name()
    inproc.add_session(n)
    assert n in inproc.board()["sessions"]
    assert post(inproc, f"/api/sessions/{n}/forget") == (200, {"message": f"forgot {n}"})
    assert n not in inproc.board()["sessions"]
    assert [strip_ts(e) for e in events_of(inproc, "session_forget")] == [{"type": "session_forget", "name": n}]


def test_forget_refused_while_running(ctl):
    """C3 / D5: forget of a session with a live runner answers 409 "<name> is still running"."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{n}/forget") == (409, {"detail": f"{n} is still running"})
    assert n in ctl.board()["sessions"]
    assert events_of(ctl, "session_forget") == []


def test_forgotten_session_stays_gone_after_restart(ctl):
    """C3: the forget is an event, so a restarted flotilla serve rebuilds the board without the session (flotilla-mvp D19)."""
    start(ctl)
    n, _ = new_idle(ctl)
    screen_gone(ctl, n)
    assert post(ctl, f"/api/sessions/{n}/forget")[0] == 200
    ctl.stop_server()
    start(ctl)
    quiet(5)
    assert n not in ctl.board()["sessions"]


# ---- C4 rename

def renamed(flotilla, old, new_name):
    b = flotilla.wait_board(lambda b: new_name in b["sessions"] and old not in b["sessions"])
    assert new_name in b["sessions"] and old not in b["sessions"], sorted(b["sessions"])
    return b["sessions"][new_name]


def test_rename_cli_renames_board_entry_and_keeps_runner(ctl):
    """C4 / D5: flotilla rename old new exits 0; the board has new and not old; the runner stays alive;
    the event session_rename {old, new} is logged."""
    start(ctl)
    old, _ = new_idle(ctl)
    old_rpid = ctl.runner_pid(old)
    assert old_rpid is not None
    new_name = ctl.name()
    r = cli(ctl, "rename", old, new_name)
    assert r.returncode == 0, r.stderr
    s = renamed(ctl, old, new_name)
    assert s["running"] is True
    assert ctl.runner_pid(new_name) == old_rpid
    assert [strip_ts(e) for e in events_of(ctl, "session_rename")] == [
        {"type": "session_rename", "old": old, "new": new_name}]


def test_rename_keeps_the_session(ctl):
    """C4: after rename the entry keeps session_id and started, follows the agent (status busy), and send reaches the
    same agent; nothing is typed for the rename (sdk-only DR5)."""
    start(ctl)
    old, fake = new_idle(ctl)
    before = ctl.board()["sessions"][old]
    new_name = ctl.name()
    assert cli(ctl, "rename", old, new_name).returncode == 0
    s = renamed(ctl, old, new_name)
    assert (s["session_id"], s["started"], s["agent"]) == (fake["session_id"], before["started"], "claude")
    assert post(ctl, f"/api/sessions/{new_name}/send", {"text": "still you"})[0] == 200
    assert wait_user_texts(ctl, fake["session_id"], ["still you"], timeout=10) == ["still you"]
    held_turn(ctl, new_name, fake["session_id"], "busy now")


def test_rename_http(ctl):
    """C4 / D5: POST /api/sessions/{old}/rename {"name": new} answers 200 {"message": "renamed <old> to
    <new>"} and renames entry without stopping the runner."""
    start(ctl)
    old, _ = new_idle(ctl)
    old_rpid = ctl.runner_pid(old)
    new_name = ctl.name()
    assert post(ctl, f"/api/sessions/{old}/rename", {"name": new_name}) == (
        200, {"message": f"renamed {old} to {new_name}"})
    s = renamed(ctl, old, new_name)
    assert s["running"] is True
    assert ctl.runner_pid(new_name) == old_rpid


def test_rename_rewrites_graph_edges(ctl):
    """C4 with undirected-graph D14: graph.json pairs naming old are rewritten to new, then put in normal form (a
    pair given both ways is kept once, in its first order); other pairs stay."""
    start(ctl)
    old, _ = new_idle(ctl)
    other = ctl.name()
    graph = ctl.home / "graph.json"
    graph.write_text(json.dumps({"edges": [["manager", "*"], ["*", "manager"], [old, other], [other, old]]}))
    new_name = ctl.name()
    assert cli(ctl, "rename", old, new_name).returncode == 0
    renamed(ctl, old, new_name)
    assert json.loads(graph.read_text()) == {"edges": [["manager", "*"], [new_name, other]]}


def test_rename_observed_messages_point_to_new_name(ctl):
    """C4: a message seen before the rename shows the session under its new name in /api/messages."""
    start(ctl)
    old, fake = new_idle(ctl)
    ctl.fake_append(f"flotilla_{old}", [send_message(now_ts(), {"to": EXT, "summary": "s", "message": "hello ext"},
                                                 sid=fake["session_id"])])
    assert wait_for(lambda: [i["from"] for i in ctl.get_json("/api/messages")] == [old], 5)
    new_name = ctl.name()
    assert cli(ctl, "rename", old, new_name).returncode == 0
    renamed(ctl, old, new_name)
    items = ctl.get_json("/api/messages")
    assert [(i["from"], i["to"], i["text"]) for i in items] == [(new_name, EXT, "hello ext")]


def test_rename_card_owner_and_by_follow(mc):
    """C4 (and Rulings) with round3 M3/M13: a card the manager's task tool assigned to the session and a card the
    session added show the new name as owner and by."""
    start(mc)
    _, _, manager = mcp_session(mc, "manager")
    b, _ = new_idle(mc)
    manager.call("task", to=b, card_title="parser", text="do the parser")
    assert wait_for(lambda: [c["owner"] for c in mc.get_json("/api/cards")] == [b], 5)
    r = cli(mc, "card", "add", "lexer", FLOTILLA_NAME=b)
    assert r.returncode == 0, r.stderr
    c2 = r.stdout.strip()
    new_name = mc.name()
    assert cli(mc, "rename", b, new_name).returncode == 0
    renamed(mc, b, new_name)
    got = {c["id"]: (c["owner"], c["by"]) for c in mc.get_json("/api/cards")}
    c1 = next(k for k in got if k != c2)
    assert (got[c1][0], got[c2]) == (new_name, (None, new_name)), got


def test_forget_keeps_names_in_messages(ctl):
    """C4 Rulings: session_forget removes only the board entry; a message seen in that session keeps its name."""
    start(ctl)
    n, fake = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", [send_message(now_ts(), {"to": EXT, "summary": "s", "message": "bye"},
                                               sid=fake["session_id"])])
    assert wait_for(lambda: [i["from"] for i in ctl.get_json("/api/messages")] == [n], 5)
    screen_gone(ctl, n)
    assert post(ctl, f"/api/sessions/{n}/forget")[0] == 200
    ctl.wait_board(lambda b: n not in b["sessions"])
    assert [(i["from"], i["to"], i["text"]) for i in ctl.get_json("/api/messages")] == [(n, EXT, "bye")]


def test_rename_refused_invalid_name(ctl):
    """C4: an invalid new name is refused with the flotilla-mvp D6 message: CLI exit 2, HTTP 409; nothing renamed."""
    start(ctl)
    old, _ = new_idle(ctl)
    r = cli(ctl, "rename", old, "W_1")
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: {NAME_RULE}")
    assert post(ctl, f"/api/sessions/{old}/rename", {"name": "W_1"}) == (409, {"detail": NAME_RULE})
    assert old in ctl.board()["sessions"]
    assert events_of(ctl, "session_rename") == []


def test_rename_refused_taken_name(ctl):
    """C4 (and Rulings): a new name held by another session: refused: the name <new> is taken, exit 2; HTTP 409 with
    that detail; nothing renamed."""
    start(ctl)
    old, _ = new_idle(ctl)
    other, _ = new_idle(ctl)
    r = cli(ctl, "rename", old, other)
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: the name {other} is taken")
    assert post(ctl, f"/api/sessions/{old}/rename", {"name": other}) == (
        409, {"detail": f"the name {other} is taken"})
    b = ctl.board()["sessions"]
    assert old in b and other in b
    assert events_of(ctl, "session_rename") == []


def test_rename_refused_inside_session(ctl):
    """C4: flotilla rename with FLOTILLA_NAME set prints refused: only the user renames sessions, exit 2."""
    start(ctl)
    old, _ = new_idle(ctl)
    r = cli(ctl, "rename", old, ctl.name(), FLOTILLA_NAME="w1")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: only the user renames sessions")
    assert events_of(ctl, "session_rename") == []


# ---- Rulings: unknown session on /api/sessions/{name}/... routes

UNKNOWN_ROUTES = [("POST", "send", {"text": "hi"}), ("POST", "interrupt", {}), ("POST", "stop", {}),
                  ("POST", "forget", {}), ("POST", "rename", {"name": "x1"}), ("POST", "reload", {}),
                  ("GET", "chat", None)]


def test_unknown_session_is_404_on_every_session_route(inproc):
    """Rulings (C1-C5, C9): an unknown session on any /api/sessions/{name}/... route answers 404
    {"detail": "unknown session <name>"}."""
    inproc.start_server()
    got = {}
    for method, route, body in UNKNOWN_ROUTES:
        if method == "POST":
            got[route] = post(inproc, f"/api/sessions/nosuch/{route}", body)
        else:
            status, _, raw = inproc.http(f"/api/sessions/nosuch/{route}")
            got[route] = (status, json.loads(raw) if raw.startswith(b"{") else raw[:100])
    want = {route: (404, {"detail": "unknown session nosuch"}) for _, route, _ in UNKNOWN_ROUTES}
    assert got == want
