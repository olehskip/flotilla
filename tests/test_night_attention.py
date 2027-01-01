"""Sessions that need the user: attention on the board (specs/flotilla-night.md D3)."""

import json

from conftest import needs_screen
from ctl_fixtures import held_turn, start
from mcp_fixtures import connect, mcp_session, new_mcp, say
from sdk_fixtures import fake_op
from night_helpers import edge, flotilla_message, minutes_ago, new_session, seed_events

pytestmark = needs_screen


def attention(flotilla, name, want, timeout=5.0):
    """The session's attention as a set, polled for up to timeout s until it equals want."""
    b = flotilla.wait_board(lambda b: set(b["sessions"].get(name, {}).get("attention", ["?"])) == want, timeout)
    return set(b["sessions"].get(name, {}).get("attention", ["<no attention key>"]))


def set_status(flotilla, pid, status):
    reg = flotilla.claude_home / "sessions" / f"{pid}.json"
    data = json.loads(reg.read_text())
    data["status"] = status
    tmp = reg.with_name(f".{status}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(reg)


def test_attention_empty_when_nothing_needed(flotilla):
    """D3: a running idle session with a current harness and no messages has attention []."""
    flotilla.start_server()
    w1, _ = new_session(flotilla)
    assert flotilla.board()["sessions"][w1].get("attention") == []


def test_attention_idle_with_open_messages(mc):
    """D3 (messages sent with the MCP tools, round3 M13): an idle session with an open flotilla message to it gets idle
    with open messages; busy or answered clears it; the sender gets nothing."""
    flotilla = mc
    start(flotilla)
    w1, _, c1 = mcp_session(flotilla)
    w2, f2 = new_mcp(flotilla)
    edge(flotilla, w1, w2)
    edge(flotilla, w2, w1)
    say(c1, w2, "ask", "which file?")
    assert attention(flotilla, w2, {"idle with open messages"}) == {"idle with open messages"}
    assert flotilla.board()["sessions"][w1].get("attention") == []
    held_turn(flotilla, w2)
    assert attention(flotilla, w2, set()) == set()
    fake_op(flotilla, f2["session_id"], {"op": "release"})
    assert attention(flotilla, w2, {"idle with open messages"}) == {"idle with open messages"}
    say(connect(flotilla, w2), w1, "answer", "parser.py", re="m1")
    assert attention(flotilla, w2, set()) == set()


def test_attention_overdue_on_both_sides(flotilla):
    """D1 (overdue-actions): an overdue flotilla message gives overdue only to its recipient (plus idle with open messages); the sender has no overdue attention."""
    w1, w2 = flotilla.name(), flotilla.name()
    seed_events(flotilla, [flotilla_message(minutes_ago(20), "m1", w1, w2, "ask", "still there?")])
    flotilla.start_server()
    new_session(flotilla, w1)
    new_session(flotilla, w2)
    assert attention(flotilla, w2, {"idle with open messages", "overdue"}) == {"idle with open messages", "overdue"}
    assert attention(flotilla, w1, set()) == set()


def test_attention_stale_harness(flotilla):
    """D3: a session with a stale harness gets stale harness."""
    flotilla.start_server()
    w1, _ = new_session(flotilla)
    flotilla.harness.write_text("rules v2\n")
    assert attention(flotilla, w1, {"stale harness"}) == {"stale harness"}
