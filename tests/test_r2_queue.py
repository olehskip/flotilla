"""specs/flotilla-round2.md Q1-Q4: the queue of the user's sends, its delivery through the runner and the queue API.

Items of old logs typed into screens (states typing and failed) stay readable (sdk-only DR5)."""

import json
import uuid

from conftest import needs_screen, wait_for
from ctl_fixtures import (
    events_of,
    held_turn,
    lines,
    new_idle,
    post,
    start,
    strip_ts,
)
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import minutes_ago, seed_events, shift

pytestmark = needs_screen

ITEM_KEYS = {"id", "text", "state", "ts", "sent_ts", "reason"}
NOT_SEEN = "not seen in the transcript"

def queue(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/queue")


def states(flotilla, n):
    return [(i["id"], i["state"]) for i in queue(flotilla, n)]


def wait_states(flotilla, n, want, timeout=10.0):
    wait_for(lambda: states(flotilla, n) == want, timeout, 0.2)
    return states(flotilla, n)


def stable_id(flotilla, n):
    ids = [e.get("id") for e in events_of(flotilla, "session_new") if e["name"] == n]
    assert len(ids) == 1 and ids[0], ids
    return ids[0]


def send(flotilla, n, text):
    return post(flotilla, f"/api/sessions/{n}/send", {"text": text})


# ---- Q1 the send

def test_send_replies_queued_ids_and_logs_user_send(ctl):
    """Q1: each send replies 200 {"id": "u1"|"u2", "state": "queued"} and logs {"type": "user_send", "id",
    "to": <session id>, "text"}."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert [send(ctl, n, "first"), send(ctl, n, "second")] == [
        (200, {"id": "u1", "state": "queued"}), (200, {"id": "u2", "state": "queued"})]
    sid = stable_id(ctl, n)
    assert [strip_ts(e) for e in events_of(ctl, "user_send")] == [
        {"type": "user_send", "id": "u1", "to": sid, "text": "first"},
        {"type": "user_send", "id": "u2", "to": sid, "text": "second"}]


def test_send_refused_unknown_and_empty(ctl):
    """Q1: an unknown session gives 404, a text empty after trimming 409 empty text; neither logs user_send."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert send(ctl, "nosuch", "hi") == (404, {"detail": "unknown session nosuch"})
    assert send(ctl, n, " \n\t ") == (409, {"detail": "empty text"})
    assert events_of(ctl, "user_send") == []


def test_send_refused_not_running(ctl):
    """Q1: a session whose Claude exited or whose screen ended is refused with <name> is not running, and nothing
    is queued."""
    start(ctl)
    a, _ = new_idle(ctl)
    b, _ = new_idle(ctl)
    ctl.fake_exit(f"flotilla_{a}")
    ctl.wait_session(a, {"running": False})
    ctl.kill_runner(b)
    ctl.wait_session(b, {"running": False})
    assert (send(ctl, a, "hi"), send(ctl, b, "hi")) == (
        (409, {"detail": f"{a} is not running"}), (409, {"detail": f"{b} is not running"}))
    assert (queue(ctl, a), queue(ctl, b), events_of(ctl, "user_send")) == ([], [], [])


# ---- Q2 delivery

def test_queue_delivers_in_order_and_items_become_sent(ctl):
    """Q2/Q3/Q4: three sends in a row reach claude in order; each item ends sent with sent_ts and no reason, and the
    queue items have exactly the Q4 fields."""
    start(ctl)
    n, _ = new_idle(ctl)
    for t in ("one", "two", "three"):
        assert send(ctl, n, t)[0] == 200
    assert wait_for(lambda: lines(ctl, f"flotilla_{n}") == ["one", "two", "three"], 20, 0.2), lines(ctl, f"flotilla_{n}")
    assert wait_states(ctl, n, [("u1", "sent"), ("u2", "sent"), ("u3", "sent")]) == [
        ("u1", "sent"), ("u2", "sent"), ("u3", "sent")]
    items = queue(ctl, n)
    assert [set(i) for i in items] == [ITEM_KEYS] * 3
    assert [(i["text"], i["reason"], isinstance(i["sent_ts"], str), i["sent_ts"] >= i["ts"]) for i in items] == [
        ("one", None, True, True), ("two", None, True, True), ("three", None, True, True)]


def test_delivery_logs_states_and_user_message(ctl):
    """Q2: an item the runner took logs user_send_state sent and the usual message via user event."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert send(ctl, n, "hello")[0] == 200
    wait_states(ctl, n, [("u1", "sent")])
    assert [(e["id"], e["state"]) for e in events_of(ctl, "user_send_state")] == [("u1", "sent")]
    assert [strip_ts(e) for e in events_of(ctl, "message") if e.get("via") == "user"] == [
        {"type": "message", "via": "user", "from": "user", "to": n, "text": "hello"}]


def test_busy_session_still_gets_delivery(ctl):
    """Q2: being busy does not block delivery: the runner takes the text in mid-turn."""
    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    assert send(ctl, n, "while you work") == (200, {"id": "u2", "state": "queued"})
    assert wait_for(lambda: lines(ctl, f"flotilla_{n}") == ["work [hold]", "while you work"], 10, 0.2)
    assert wait_states(ctl, n, [("u1", "sent"), ("u2", "sent")]) == [("u1", "sent"), ("u2", "sent")]


# ---- Q3 confirmation for claude

# ---- Q4 the queue API, folded from the log

def session_new(ts, name, sid):
    return {"ts": ts, "type": "session_new", "id": sid, "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def seeded_queue(flotilla, items):
    """Seed a session (no screen, so nothing is delivered) and the given queue events; start the server."""
    n, sid = flotilla.name(), uuid.uuid4().hex
    t = minutes_ago(10)
    events = [session_new(t, n, sid)]
    for i, e in enumerate(items(sid)):
        events.append({"ts": shift(t, 1 + i), **e})
    seed_events(flotilla, events)
    flotilla.start_server()
    return n, t


def test_queue_lists_last_50_oldest_first(inproc):
    """Q4: GET queue gives the last 50 items, oldest first, with their fields; the queue is folded from the log."""
    n, t = seeded_queue(inproc, lambda sid: [{"type": "user_send", "id": f"u{i}", "to": sid, "text": f"t{i}"}
                                            for i in range(1, 56)])
    assert queue(inproc, n) == [{"id": f"u{i}", "text": f"t{i}", "state": "queued", "ts": shift(t, i),
                                 "sent_ts": None, "reason": None} for i in range(6, 56)]


def three_states(sid):
    return [{"type": "user_send", "id": "u1", "to": sid, "text": "queued one"},
            {"type": "user_send", "id": "u2", "to": sid, "text": "failed one"},
            {"type": "user_send", "id": "u3", "to": sid, "text": "sent one"},
            {"type": "user_send_state", "id": "u2", "state": "typing"},
            {"type": "user_send_state", "id": "u2", "state": "failed", "reason": NOT_SEEN},
            {"type": "user_send_state", "id": "u3", "state": "typing"},
            {"type": "user_send_state", "id": "u3", "state": "sent"}]


def test_queue_states_folded_from_log(inproc):
    """Q4: states and reasons come from the folded user_send_state events, so they survive a restart."""
    n, t = seeded_queue(inproc, three_states)
    assert [(i["id"], i["state"], i["reason"]) for i in queue(inproc, n)] == [
        ("u1", "queued", None), ("u2", "failed", NOT_SEEN), ("u3", "sent", None)]
    assert queue(inproc, n)[2]["sent_ts"] == shift(t, 7)


def test_cancel_queued(inproc):
    """Q4: cancel of a queued item answers 200 and makes it cancelled; a failed item of an old log stays failed (409)."""
    n, _ = seeded_queue(inproc, three_states)
    assert post(inproc, f"/api/sessions/{n}/queue/u1/cancel", {})[0] == 200
    assert post(inproc, f"/api/sessions/{n}/queue/u2/cancel", {}) == (409, {"detail": "u2 is failed"})
    assert states(inproc, n) == [("u1", "cancelled"), ("u2", "failed"), ("u3", "sent")]


def test_cancel_other_states_refused(inproc):
    """Q4: cancel of a sent or an already cancelled item gives 409 <id> is <state>."""
    n, _ = seeded_queue(inproc, three_states)
    assert post(inproc, f"/api/sessions/{n}/queue/u1/cancel", {})[0] == 200
    assert post(inproc, f"/api/sessions/{n}/queue/u3/cancel", {}) == (409, {"detail": "u3 is sent"})
    assert post(inproc, f"/api/sessions/{n}/queue/u1/cancel", {}) == (409, {"detail": "u1 is cancelled"})


def test_retry_is_gone(inproc):
    """Q4 (sdk-only DR5): sends through the runner do not fail, so there is no retry: the route gives 422 and the
    failed item of an old log stays failed."""
    n, _ = seeded_queue(inproc, three_states)
    assert post(inproc, f"/api/sessions/{n}/queue/u2/retry", {})[0] == 422
    assert dict(states(inproc, n)) == {"u1": "queued", "u2": "failed", "u3": "sent"}


def test_cancel_survives_restart(inproc):
    """Q4: a cancel is folded from the log: after a restart the item is still cancelled."""
    n, _ = seeded_queue(inproc, three_states)
    assert post(inproc, f"/api/sessions/{n}/queue/u1/cancel", {})[0] == 200
    assert inproc.stop_server() == 0
    inproc.start_server(password=False)
    assert states(inproc, n) == [("u1", "cancelled"), ("u2", "failed"), ("u3", "sent")]


def test_rename_keeps_queue(inproc):
    """Q4: a renamed session's queue keeps its items, under the new name."""
    n, _ = seeded_queue(inproc, three_states)
    before = queue(inproc, n)
    new_name = inproc.name()
    assert post(inproc, f"/api/sessions/{n}/rename", {"name": new_name})[0] == 200
    assert queue(inproc, new_name) == before


def test_queue_routes_unknown_session_404(inproc):
    """Q4 with the night ruling on /api/sessions/{name}/... routes: an unknown session gives 404 unknown session <name>."""
    seeded_queue(inproc, lambda sid: [])
    status, _, body = inproc.http("/api/sessions/nosuch/queue")
    assert (status, json.loads(body)) == (404, {"detail": "unknown session nosuch"})
    assert post(inproc, "/api/sessions/nosuch/queue/u1/cancel", {}) == (404, {"detail": "unknown session nosuch"})


def test_live_queue_survives_restart(ctl):
    """Q4: a delivered item is still listed as sent after a server restart."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert send(ctl, n, "remember me")[0] == 200
    wait_states(ctl, n, [("u1", "sent")])
    before = queue(ctl, n)
    assert ctl.stop_server() == 0
    start(ctl)
    assert queue(ctl, n) == before
