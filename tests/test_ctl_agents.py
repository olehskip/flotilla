"""Agents (C8), the chat endpoint (C9) and live activity on the board (C12)."""

from board_fixtures import at
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import (
    chat_records,
    expected_chat,
    held_turn,
    json_body,
    new_idle,
    now_ts,
    post,
    start,
    without_input,
)

pytestmark = [needs_screen, warm_serve]

TOKENS = {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7, "reasoning_output_tokens": 3,
          "total_tokens": 107}


def chat(flotilla, n, query=""):
    return flotilla.get_json(f"/api/sessions/{n}/chat{query}")


# ---- C9 chat

def test_chat_of_claude_session(ctl):
    """C9: GET chat gives the transcript's items oldest first and a string cursor."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", chat_records(t0))
    got = chat(ctl, n)
    assert without_input(got["items"]) == expected_chat(t0, served=True)
    assert isinstance(got["cursor"], str)


def test_chat_shows_lines_typed_with_send(ctl):
    """C9 with C1: a line sent from the page shows as a user item, the fake's answer as an assistant item."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "ping"})[0] == 200
    wait_for(lambda: len(chat(ctl, n)["items"]) >= 2, 5)
    items = chat(ctl, n)["items"]
    assert [(i["kind"], i.get("text")) for i in items if i["kind"] != "turn"] == [
        ("user", "ping"), ("assistant", "ack: ping")]
    assert items[-1]["kind"] == "turn" and items[-1]["calls"] == 1, items


def test_chat_limit_gives_last_items(ctl):
    """C9: limit=n gives the last n items, oldest first."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", chat_records(t0))
    # the last 3 closed items, then the open turn item the page adds at its end (turn-cost D12)
    assert without_input(chat(ctl, n, "?limit=3")["items"]) == expected_chat(t0, served=True)[-4:]


def test_chat_default_limit_is_200(ctl):
    """C9: without limit, the last 200 items."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    recs = [{"type": "user", "timestamp": at(t0, i), "message": {"role": "user", "content": f"p{i}"}}
            for i in range(250)]
    ctl.fake_append(f"flotilla_{n}", recs)
    items = chat(ctl, n)["items"]
    assert [i["text"] for i in items] == [f"p{i}" for i in range(50, 250)]


def test_chat_limit_above_1000_is_1000(ctl):
    """C9 Rulings: limit above 1000 gives the last 1000 items."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    recs = [{"type": "user", "timestamp": at(t0, i), "message": {"role": "user", "content": f"p{i}"}}
            for i in range(1100)]
    ctl.fake_append(f"flotilla_{n}", recs)
    items = chat(ctl, n, "?limit=5000")["items"]
    assert [i["text"] for i in items] == [f"p{i}" for i in range(100, 1100)]


def test_chat_after_cursor_gives_only_new_items(ctl):
    """C9: after=<cursor of an earlier answer> gives only the items added since."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", chat_records(t0)[:2])
    cursor = chat(ctl, n)["cursor"]
    t1 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [{"type": "user", "timestamp": t1, "message": {"role": "user", "content": "next"}}])
    got = chat(ctl, n, f"?after={cursor}")
    # the cursor stays on the open turn's index (spec D13): the closed turn takes it and is sent again, then the prompt
    closed = {"kind": "turn", "ts": at(t0, 5), "calls": 1, "cost_usd": 2.4e-05, "context": 1, "tokens": 2, "context_added": 2, "open": False}
    assert got["items"] == [closed, {"kind": "user", "ts": t1, "text": "next"}]
    assert chat(ctl, n, f"?after={got['cursor']}")["items"] == []


def test_chat_unknown_session_404(ctl):
    """C9 (and Rulings): an unknown session answers 404 {"detail": "unknown session nosuch"}."""
    start(ctl)
    status, _, body = ctl.http("/api/sessions/nosuch/chat")
    assert (status, json_body(body)) == (404, {"detail": "unknown session nosuch"})


# ---- C12 activity

def activity(flotilla, n, pred, timeout=5.0):
    b = flotilla.wait_board(lambda b: pred(b["sessions"].get(n, {}).get("activity")), timeout)
    act = b["sessions"].get(n, {}).get("activity")
    assert act is not None, f"no activity for {n} on the board: {b['sessions'].get(n)}"
    return act


def tool_use(ts, uid, command):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": f"m-{uid}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": command}}],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}}}


def text_record(ts, mid, t):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "text", "text": t}],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0}}}


def tool_result(ts, uid):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uid, "content": "ok"}]}}


def test_activity_open_tool_call(ctl):
    """C12: the newest tool_use without a result gives kind tool, the tool name, a one-line input of at most 120
    characters and since = its ts."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    command = "echo start\n" + "x" * 300
    ctl.fake_append(f"flotilla_{n}", [tool_use(t0, "u1", command)])
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "tool")
    assert (a["kind"], a["tool"], a["since"]) == ("tool", "Bash", t0), a
    assert "\n" not in a["input"] and 0 < len(a["input"]) <= 120 and "echo start" in a["input"], a


def test_activity_text_while_busy(ctl):
    """C12: no open tool call and status busy: kind text with the first 120 characters of the newest assistant text."""
    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    t0 = now_ts()
    long_text = "thinking out loud " + "w" * 200
    ctl.fake_append(f"flotilla_{n}", [tool_use(t0, "u1", "ls"), tool_result(at(t0, 1), "u1"),
                                  text_record(at(t0, 2), "older", "older text"),
                                  text_record(at(t0, 3), "newer", long_text)])
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "text")
    assert (a["kind"], a["input"]) == ("text", long_text[:120]), a


def test_activity_idle_since_last_record(ctl):
    """C12: no open tool call and not busy: kind idle with since = the last record's ts."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [tool_use(t0, "u1", "ls"), tool_result(at(t0, 1), "u1"),
                                  text_record(at(t0, 2), "done", "done")])
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "idle" and a.get("since") == at(t0, 2))
    assert (a["kind"], a["since"]) == ("idle", at(t0, 2)), a


def test_activity_tool_ends_when_result_arrives(ctl):
    """C12: once the tool_result is written, the session is no longer shown in that tool (idle since the result)."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [tool_use(t0, "u1", "sleep 9")])
    assert activity(ctl, n, lambda a: bool(a) and a.get("kind") == "tool")["kind"] == "tool"
    ctl.fake_append(f"flotilla_{n}", [tool_result(at(t0, 9), "u1")])
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "idle")
    assert (a["kind"], a["since"]) == ("idle", at(t0, 9)), a


def test_activity_of_stopped_session_is_idle(ctl):
    """C12 (docs/behaviour.md Sessions: a stopped session is idle, whatever its last turn left open): a session busy
    with an open tool call, once stopped from the board, shows activity kind idle, no tool, since = its last record's
    ts, and phase idle; GET /api/sessions/<name>/doing gives the same activity."""
    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [text_record(t0, "m0", "on it"), tool_use(at(t0, 1), "u1", "sleep 99")])
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "tool")
    assert a["kind"] == "tool", a
    assert post(ctl, f"/api/sessions/{n}/stop") == (200, {"message": f"stopping {n}"})
    s = ctl.wait_session(n, {"running": False}, timeout=15)
    assert s and s["running"] is False, s
    a = activity(ctl, n, lambda a: bool(a) and a.get("kind") == "idle")
    assert (a["kind"], a.get("tool"), a["since"]) == ("idle", None, at(t0, 1)), a
    assert a.get("phase", "idle") == "idle", a
    d = ctl.get_json(f"/api/sessions/{n}/doing")["activity"]
    assert (d["kind"], d.get("tool"), d["since"], d.get("phase", "idle")) == ("idle", None, at(t0, 1), "idle"), d
