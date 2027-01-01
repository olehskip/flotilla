"""specs/alert-user.md D1 to D23: the alert_user board tool (an agent alerts its user at once, on the board and in
Telegram), its rate limit, its refusals, the board's seen and resolve rules, the Telegram message, the driver-neutral
call, the contract text and the docs. The page items (D14) are in test_alert_user_frontend.py.

Shared setup: the ctl flotilla (`mc`), an SDK session w1 from mcp_session, the window unset (600 s) unless a test
sets FLOTILLA_ALERT_USER_SECONDS in the serve's env. "Logged" means an event read with events_of.
"""

import json
import math
import re
import subprocess
import sys
import time
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, lines, post, start, strip_ts
from flotilla.coordination import questions
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import mcp_session, refusal, stable_id
from sdk_fixtures import inbox, sdk_new
from test_cli_reach import stop_session
from test_driver_contract import DRIVERS
from test_r3_mcp import RawStdio
from test_telegram import CHAT, board_link, find_kinds, link, reply_text, start_tg, tg, wait_sent

TOOL = "alert_user"
TEXT = "Backfill finished: 4,000 ranges, 0 failed"
SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "level": {"type": "string", "enum": ["default", "urgent"]},
    },
    "required": ["text"],
}
DESCRIPTION = (
    'Alert your user at once, on the board and on their phone through Telegram, and keep working: it returns {"id"} '
    "and expects no answer. Optional level: 'default' (default; popup auto-hides after 5 active seconds) or 'urgent' "
    "(stays visible until handled, for critical blockers, data loss risk, or host/production danger). "
    "Use it only when your user asked to be alerted or in a critical situation; ask questions with ask_user."
)
WINDOW_TEXT = (
    "Use alert_user only when your user asked to be alerted or in a critical situation; put routine news in your reply"
)
ALERT_LINE = (
    '* `alert_user(text, level="default")`: alert your user at once, on the board and on their phone; no answer comes back (below).'
)
ALERT_SECTION = """## Alerting your user

* `alert_user(text, level="default")` reaches your user at once: on the board and as a Telegram notification on their phone. It expects no answer and you do not wait; keep working.
* `level="default"` (the default) auto-hides the corner popup after 5 active seconds while staying unread in the bell and Needs me; use it when your user asked to be alerted (for example "alert me when the run ends").
* `level="urgent"` keeps the corner popup visible until handled; use it only in a critical situation that needs your user as soon as possible: data loss or risk of it, something endangering the shared host or production, or a blocker that stops all your work.
* Never use it for routine progress, summaries or questions: progress goes in your reply, questions go to `ask_user`.
* Say what happened and what you need from your user in one or two sentences (at most 500 characters).
* flotilla allows 3 alerts per session in 10 minutes; a refused alert tells you when the next is allowed.
"""


# ---- helpers

def as_list(got):
    return got["items"] if isinstance(got, dict) and "items" in got else got


def alerts(flotilla):
    """The logged user_alert events of kind agent_alert, in log order."""
    return [e for e in events_of(flotilla, "user_alert") if e.get("kind") == "agent_alert"]


def logged_epoch(event):
    """The log's ts of an event as epoch seconds (an ISO string with Z, or a number)."""
    ts = event["ts"]
    if isinstance(ts, (int, float)):
        return float(ts)
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def clock(epoch):
    """HH:MM:SS UTC of an epoch rounded up to the whole second."""
    return datetime.fromtimestamp(math.ceil(epoch), UTC).strftime("%H:%M:%S")


def limit_text(when, window="10 min", n=3):
    return f"too many alerts: {n} in the last {window}; the next is allowed at {when} UTC. {WINDOW_TEXT}"


def tool_defs(flotilla, sid):
    """The board tools of an SDK session as the in-process server lists them, by name."""
    res = flotilla.sdk_op(sid, {"op": "tools"})
    return {t["name"]: t for t in res["result"]["tools"]}


class Stdio:
    """A `flotilla mcp-tools` process for a session (its FLOTILLA_ID and FLOTILLA_NAME), driven over stdio the way
    Antigravity and Codex drive it. Antigravity and Codex sessions call the board tools through it."""

    def __init__(self, flotilla, name, role="worker"):
        self.flotilla = flotilla
        self.process = subprocess.Popen(
            [sys.executable, "-m", "flotilla", "mcp-tools", "--role", role],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=str(REPO),
            env=flotilla.env(FLOTILLA_ID=stable_id(flotilla, name), FLOTILLA_NAME=name))
        flotilla.procs.append(self.process)
        self.raw = RawStdio(self.process)
        init = self.raw.request(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                                  "clientInfo": {"name": "claude-code", "version": "2.1.325"}})
        assert "result" in init, init
        self.raw.notify("notifications/initialized")
        self.next_id = 2

    def tools(self):
        res = self.raw.request(self.next_id, "tools/list", {})
        self.next_id += 1
        return {t["name"]: t for t in res["result"]["tools"]}

    def call(self, tool, **arguments):
        """The tools/call result as the server gave it (result dict with content and isError)."""
        res = self.raw.request(self.next_id, "tools/call", {"name": tool, "arguments": arguments})
        self.next_id += 1
        assert "result" in res, res
        return res["result"]

    def value(self, tool, **arguments):
        """The text of a successful call, parsed as JSON; raises AssertionError when the call is an error."""
        res = self.call(tool, **arguments)
        text = res["content"][0]["text"]
        assert not res.get("isError"), text
        return json.loads(text)

    def error(self, tool, **arguments):
        """The error text of a call that must fail."""
        res = self.call(tool, **arguments)
        assert res.get("isError") is True, res
        return res["content"][0]["text"]

    def close(self):
        self.process.stdin.close()
        self.process.wait(10)


def inproc_refusal(inproc, name, tool, **args):
    try:
        inproc.call_tool(name, tool, **args)
    except RuntimeError as exc:
        return str(exc)
    raise AssertionError(f"{tool}({args}) succeeded, expected refusal")


# ---- D1: the tool exists for every session, with its schema and description

@needs_screen
def test_d1_worker_and_manager_have_the_tool_with_its_schema(mc):
    """D1: tool_names() of a worker and of a manager contain alert_user; its schema and description are the spec's."""
    start(mc)
    _, worker_fake, worker = mcp_session(mc, "w1")
    _, manager_fake, manager = mcp_session(mc, "manager")
    for client, fake in ((worker, worker_fake), (manager, manager_fake)):
        assert TOOL in client.tool_names(), client.tool_names()
        definition = tool_defs(mc, fake["session_id"])[TOOL]
        assert definition.get("inputSchema") == SCHEMA, definition
        assert definition.get("description") == DESCRIPTION, definition


@needs_screen
def test_d1_stdio_server_lists_the_tool_for_worker_and_manager(mc):
    """D1: `flotilla mcp-tools` with --role worker and with --role manager lists alert_user with the same schema and
    description."""
    start(mc)
    mcp_session(mc, "w1")
    mcp_session(mc, "manager")
    for role, name in (("worker", "w1"), ("manager", "manager")):
        stdio = Stdio(mc, name, role)
        try:
            definition = stdio.tools()[TOOL]
        finally:
            stdio.close()
        assert definition.get("inputSchema") == SCHEMA, definition
        assert definition.get("description") == DESCRIPTION, definition


# ---- D2: the call returns an id and logs one user_alert

def test_d2_call_returns_id_and_logs_exactly_one_user_alert(inproc):
    """D2: alert_user(text=...) returns {"id": "ua<n>"} at once and logs one user_alert {"type", "id", "kind":
    "agent_alert", "session" (the stable id), "text", "data": {}} (plus ts)."""
    inproc.start_server()
    sid = inproc.add_session("w1")
    got = inproc.call_tool("w1", TOOL, text=TEXT)
    assert set(got) == {"id"} and re.fullmatch(r"ua\d+", got["id"]), got
    everything = events_of(inproc, "user_alert")
    assert len(everything) == 1, everything
    assert strip_ts(everything[0]) == {
        "type": "user_alert", "id": got["id"], "kind": "agent_alert", "session": sid,
        "text": TEXT, "data": {},
    }


@needs_screen
def test_d2_id_is_the_next_user_alert_id(mc):
    """D2: the id is the next user alert id: after a question alert (ask_user raises one) the next id is one more."""
    start(mc)
    _, _, client = mcp_session(mc, "w1")
    client.call("ask_user", question="Merge now or wait for review?")
    assert wait_for(lambda: [e for e in events_of(mc, "user_alert") if e.get("kind") == "question"], 10, 0.1)
    [question] = [e for e in events_of(mc, "user_alert") if e.get("kind") == "question"]
    got = client.call(TOOL, text=TEXT)
    want = "ua%d" % (int(re.fullmatch(r"ua(\d+)", question["id"]).group(1)) + 1)
    assert got == {"id": want}, (got, question)


# ---- D3: the alert is listed by GET /api/user-alerts

def test_d3_user_alerts_lists_the_alert_unseen_and_unresolved(inproc):
    """D3: GET /api/user-alerts lists the alert with kind agent_alert, session w1, the same text, data {}, seen_ts and
    resolved_ts null."""
    inproc.start_server()
    inproc.add_session("w1")
    ua = inproc.call_tool("w1", TOOL, text=TEXT)["id"]
    [item] = [a for a in as_list(inproc.get_json("/api/user-alerts")) if a.get("id") == ua]
    assert (item["kind"], item["session"], item["text"], item["data"], item["seen_ts"], item["resolved_ts"]) == (
        "agent_alert", "w1", TEXT, {}, None, None), item


def test_alert_user_levels_default_urgent_and_invalid(inproc):
    """alert_user accepts level='default' (data={}) and level='urgent' (data={'level': 'urgent'}) and refuses invalid values."""
    inproc.start_server()
    sid = inproc.add_session("w1")
    default_id = inproc.call_tool("w1", TOOL, text="Run finished", level="default")["id"]
    urgent_id = inproc.call_tool("w1", TOOL, text="Disk full", level="urgent")["id"]
    with pytest.raises(Exception, match="level must be 'default' or 'urgent'"):
        inproc.call_tool("w1", TOOL, text="Bad level", level="critical")
    by_id = {a["id"]: a for a in as_list(inproc.get_json("/api/user-alerts"))}
    assert by_id[default_id]["data"] == {}
    assert by_id[urgent_id]["data"] == {"level": "urgent"}
    logged = {e["id"]: e for e in events_of(inproc, "user_alert") if e["kind"] == "agent_alert"}
    assert logged[default_id]["session"] == sid and logged[default_id]["data"] == {}
    assert logged[urgent_id]["session"] == sid and logged[urgent_id]["data"] == {"level": "urgent"}


# ---- D4: nothing reaches any session, and the call does not wait for Telegram

@needs_screen
def test_d4_nothing_is_queued_or_sent_to_any_session(mc):
    """D4: after the call no send is queued for w1 or another session, no alert event is logged, and w1's and w2's
    runners get no message from it."""
    start(mc)
    _, w1_fake, w1 = mcp_session(mc, "w1")
    _, w2_fake, _ = mcp_session(mc, "w2")
    before = (inbox(mc, w1_fake["session_id"]), inbox(mc, w2_fake["session_id"]), lines(mc, "flotilla_w1"))
    w1.call(TOOL, text=TEXT)
    quiet(8)
    assert len(alerts(mc)) == 1
    assert mc.get_json("/api/sessions/w1/queue") == []
    assert mc.get_json("/api/sessions/w2/queue") == []
    assert events_of(mc, "alert") == []
    after = (inbox(mc, w1_fake["session_id"]), inbox(mc, w2_fake["session_id"]), lines(mc, "flotilla_w1"))
    assert after == before, (before, after)


@needs_screen
def test_d4_call_returns_under_2s_with_a_slow_telegram(tg):
    """D4: with Telegram linked and the fake API answering each sendMessage in 5 s, the call still returns in under
    2 s."""
    start_tg(tg)
    link(tg)
    tg.telegram.send_delay = 5.0
    _, _, client = mcp_session(tg, "w1")
    started = time.monotonic()
    got = client.call(TOOL, text="Slow telegram")
    took = time.monotonic() - started
    assert set(got) == {"id"}, got
    assert took < 2.0, took


# ---- D5: the text is normalized as sends are

def test_d5_text_is_normalized_like_sends(inproc):
    """D5: alert_user(text="  Disk 97% full\\n\\x07on the host  ") logs the text "Disk 97% full\\non the host"."""
    inproc.start_server()
    inproc.add_session("w1")
    inproc.call_tool("w1", TOOL, text="  Disk 97% full\n\x07on the host  ")
    [event] = alerts(inproc)
    assert event["text"] == "Disk 97% full\non the host", event


# ---- D6: empty text is refused

def test_d6_empty_text_is_refused_and_not_logged(inproc):
    """D6: text "" and text "  \\n\\t " each fail with the tool error "empty alert text"; no user_alert is logged."""
    inproc.start_server()
    inproc.add_session("w1")
    assert inproc_refusal(inproc, "w1", TOOL, text="") == "empty alert text"
    assert inproc_refusal(inproc, "w1", TOOL, text="  \n\t ") == "empty alert text"
    assert events_of(inproc, "user_alert") == []


# ---- D7: the 500 character cap after normalizing

def test_d7_500_characters_accepted_501_refused_and_normalized_500_accepted(inproc):
    """D7: 500 x is accepted; 501 x fails with "alert text is 501 characters; the limit is 500" and logs nothing;
    "  " + 500 x + "  " is accepted (500 after normalizing)."""
    inproc.start_server()
    inproc.add_session("w1")
    assert set(inproc.call_tool("w1", TOOL, text="x" * 500)) == {"id"}
    assert inproc_refusal(inproc, "w1", TOOL, text="x" * 501) == "alert text is 501 characters; the limit is 500"
    assert set(inproc.call_tool("w1", TOOL, text="  " + "x" * 500 + "  ")) == {"id"}
    assert [len(e["text"]) for e in alerts(inproc)] == [500, 500]


# ---- D8: 3 per session per window, the fourth is refused with the time

def test_d8_fourth_alert_in_the_window_is_refused_with_the_next_time(inproc):
    """D8: four calls in a row: the first 3 return ids; the 4th fails with the exact text whose HH:MM:SS is the a1
    alert's ts plus 600 s, rounded up, in UTC; no 4th user_alert and no refused event."""
    inproc.start_server()
    inproc.add_session("w1")
    for text in ("a1", "a2", "a3"):
        assert re.fullmatch(r"ua\d+", inproc.call_tool("w1", TOOL, text=text)["id"])
    error = inproc_refusal(inproc, "w1", TOOL, text="a4")
    [first, *_] = alerts(inproc)
    assert error == limit_text(clock(logged_epoch(first) + 600)), error
    assert [e["text"] for e in alerts(inproc)] == ["a1", "a2", "a3"]
    assert events_of(inproc, "refused") == []


# ---- D9: the window slides; a refusal does not count

def test_d9_window_slides_and_a_refusal_does_not_count(inproc, monkeypatch):
    """D9: with FLOTILLA_ALERT_USER_SECONDS=3, three accepted alerts, then a 4th at once is refused with "... 3 in the
    last 3 s; ..."; once more than 3 s have passed since the first, the next call is accepted."""
    monkeypatch.setattr(questions, "ALERT_WINDOW_SECONDS", 3.0)
    inproc.start_server()
    inproc.add_session("w1")
    for text in ("b1", "b2", "b3"):
        inproc.call_tool("w1", TOOL, text=text)
    error = inproc_refusal(inproc, "w1", TOOL, text="b4")
    assert error and re.fullmatch(
        r"too many alerts: 3 in the last 3 s; the next is allowed at \d\d:\d\d:\d\d UTC\. " + re.escape(WINDOW_TEXT),
        error), error
    first = logged_epoch(alerts(inproc)[0])
    time.sleep(max(0.0, first + 3.1 - time.time()))
    got = inproc.call_tool("w1", TOOL, text="b5")
    assert set(got) == {"id"}, got
    assert [e["text"] for e in alerts(inproc)] == ["b1", "b2", "b3", "b5"]
    assert events_of(inproc, "refused") == []


# ---- D10: per session, by the stable id

def test_d10_limit_is_per_session_and_follows_the_stable_id_through_a_rename(inproc):
    """D10: while w1 is limited, w2's call is accepted; after w1 is renamed to w1b (same stable id), its next call in
    the window is still refused."""
    inproc.start_server()
    sid1 = inproc.add_session("w1")
    inproc.add_session("w2")
    for text in ("c1", "c2", "c3"):
        inproc.call_tool("w1", TOOL, text=text)
    assert inproc_refusal(inproc, "w1", TOOL, text="c4") is not None
    assert set(inproc.call_tool("w2", TOOL, text="other session")) == {"id"}
    assert post(inproc, "/api/sessions/w1/rename", {"name": "w1b"})[0] == 200
    error = inproc_refusal(inproc, "w1b", TOOL, text="c5")
    assert error and error.startswith("too many alerts: 3 in the last 10 min; the next is allowed at "), error
    assert [e["session"] for e in alerts(inproc)].count(sid1) == 3


# ---- D11: the count survives a serve restart

def test_d11_count_survives_a_serve_restart(inproc):
    """D11: three accepted alerts, serve restarted, the session's next call within the window is refused with D8's
    text."""
    inproc.start_server()
    inproc.add_session("w1")
    for text in ("d1", "d2", "d3"):
        inproc.call_tool("w1", TOOL, text=text)
    assert inproc.stop_server() == 0
    inproc.start_server()
    error = inproc_refusal(inproc, "w1", TOOL, text="d4")
    assert error and error.startswith("too many alerts: 3 in the last 10 min; the next is allowed at "), error


# ---- D12: the pure limit function

@given(data=st.data())
def test_d12_limit_until_gives_the_moment_one_more_slot_frees(data):
    """D12: alert_limit_until(previous, now, window, limit) is None exactly when fewer than limit of previous are in the
    window; otherwise it is the window start of the limit-th most recent one plus window, and it is later than now."""
    now = data.draw(st.floats(min_value=1e6, max_value=2e6, allow_nan=False, allow_infinity=False))
    window = data.draw(st.floats(min_value=0.001, max_value=3600.0, allow_nan=False, allow_infinity=False))
    limit = data.draw(st.integers(min_value=1, max_value=5))
    previous = data.draw(st.lists(
        st.floats(min_value=now - 2 * window, max_value=now, allow_nan=False, allow_infinity=False),
        max_size=10).map(sorted))
    inside = [t for t in previous if now - t < window]
    got = questions.alert_limit_until(previous, now, window, limit)
    if len(inside) < limit:
        assert got is None, (previous, now, window, limit, got)
    else:
        assert got == inside[len(inside) - limit] + window, (previous, now, window, limit, got)
        assert got > now, (previous, now, window, limit, got)


@given(data=st.data())
def test_d12_accepted_calls_never_exceed_the_limit_in_any_window(data):
    """D12: replaying any sequence of call times through alert_limit_until and keeping only the accepted ones never
    gives more than limit accepted times in any window."""
    window = data.draw(st.floats(min_value=0.001, max_value=50.0, allow_nan=False, allow_infinity=False))
    limit = data.draw(st.integers(min_value=1, max_value=5))
    calls = sorted(data.draw(st.lists(
        st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False), max_size=30)))
    accepted = []
    for t in calls:
        if questions.alert_limit_until(list(accepted), t, window, limit) is None:
            accepted.append(t)
    for end in accepted:
        in_window = [t for t in accepted if t <= end and end - t < window]
        assert len(in_window) <= limit, (accepted, window, limit)


# ---- D13: seen like other user alerts; nothing resolves an agent_alert

def test_d13_post_seen_marks_one_alert_seen(inproc):
    """D13: POST /api/user-alerts/<id>/seen sets its seen_ts and leaves the other alert unseen."""
    inproc.start_server()
    inproc.add_session("w1")
    a = inproc.call_tool("w1", TOOL, text="e1")["id"]
    b = inproc.call_tool("w1", TOOL, text="e2")["id"]
    status, _, _ = inproc.post_json(f"/api/user-alerts/{a}/seen", {})
    assert status == 200
    items = {i["id"]: i for i in as_list(inproc.get_json("/api/user-alerts"))}
    assert isinstance(items[a]["seen_ts"], str) and items[a]["seen_ts"], items[a]
    assert items[b]["seen_ts"] is None, items[b]


def test_d13_post_all_seen_marks_the_agent_alert_seen(inproc):
    """D13: POST /api/user-alerts/seen marks it seen together with the others."""
    inproc.start_server()
    inproc.add_session("w1")
    ua = inproc.call_tool("w1", TOOL, text="f1")["id"]
    status, _, raw = inproc.post_json("/api/user-alerts/seen", {})
    body = json.loads(raw)
    assert status == 200 and body["count"] >= 1, body
    [item] = [i for i in as_list(inproc.get_json("/api/user-alerts")) if i["id"] == ua]
    assert item["seen_ts"], item


@needs_screen
def test_d13_agent_alert_survives_stop_and_closes_on_forget(mc):
    """D1. Keep agent alerts open until their session is forgotten."""
    start(mc)
    _, _, client = mcp_session(mc, "w1")
    ua = client.call(TOOL, text="g1")["id"]

    def listed():
        [item] = [i for i in as_list(mc.get_json("/api/user-alerts")) if i["id"] == ua]
        return item

    for _ in range(5):
        assert listed()["resolved_ts"] is None
        time.sleep(0.3)
    stop_session(mc, "w1")
    assert listed()["resolved_ts"] is None
    assert cli(mc, "forget", "w1", "--yes").returncode == 0
    forgotten = listed()
    assert forgotten["session"] is None
    assert forgotten["resolved_ts"] == forgotten["seen_ts"] == events_of(mc, "session_forget")[-1]["ts"]


# ---- D15 to D19: Telegram

@needs_screen
def test_d15_one_send_with_the_exact_text(tg):
    """D2, Supergroup D11, alert-user D15: alert_user makes one sendMessage to CHAT in the Agent alerts topic (505)
    with text "[agent_alert] w1\\n<text>\\n<link>", and no reply_markup or disable_notification."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, "w1")
    client.call(TOOL, text=TEXT)
    [msg] = wait_sent(tg.telegram, lambda t: TEXT in t)
    assert msg["params"]["chat_id"] in (CHAT, str(CHAT)), msg["params"]
    assert msg["params"]["message_thread_id"] == 505
    assert msg["params"]["text"] == f"[agent_alert] w1\n{TEXT}\n{board_link(tg, 'w1')}", msg["params"]
    assert "reply_markup" not in msg["params"] and "disable_notification" not in msg["params"], msg["params"]


@needs_screen
def test_d15_urgent_level_includes_urgent_in_telegram_heading(tg):
    """Urgent agent_alert uses [agent_alert: urgent] heading in Telegram."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, "w1")
    client.call(TOOL, text="Urgent outage", level="urgent")
    [msg] = wait_sent(tg.telegram, lambda t: "Urgent outage" in t)
    assert msg["params"]["message_thread_id"] == 505
    assert msg["params"]["text"] == f"[agent_alert: urgent] w1\nUrgent outage\n{board_link(tg, 'w1')}", msg["params"]


@needs_screen
def test_d15_a_500_character_text_is_sent_whole(tg):
    """D15: a 500-character text is sent whole, not cut."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, "w1")
    text = "y" * 500
    client.call(TOOL, text=text)
    [msg] = wait_sent(tg.telegram, lambda t: "yyyy" in t)
    assert msg["params"]["text"] == f"[agent_alert] w1\n{text}\n{board_link(tg, 'w1')}"


@needs_screen
def test_d16_kind_is_on_by_default_and_a_switch_off_is_accepted(tg):
    """D16: GET /api/telegram gives kinds.agent_alert true; POST {"kinds": {"agent_alert": false}} answers 200; the
    next alert is still accepted and logged but sends nothing."""
    start_tg(tg)
    link(tg)
    assert find_kinds(tg.get_json("/api/telegram"))["agent_alert"] is True
    status, body = post(tg, "/api/telegram", {"kinds": {"agent_alert": False}})
    assert status == 200, body
    _, _, client = mcp_session(tg, "w1")
    client.call(TOOL, text="Switched off alert")
    quiet(8)
    assert [e["text"] for e in alerts(tg)] == ["Switched off alert"]
    assert [c for c in tg.telegram.sent(CHAT) if "Switched off alert" in c["params"].get("text", "")] == []


@needs_screen
def test_d16_telegram_json_from_before_the_change_gets_agent_alert_on(tg):
    """D16: a state/telegram.json written before this change (its kinds lack agent_alert) still gives agent_alert true,
    and the alert is sent after a restart."""
    start_tg(tg)
    link(tg)
    path = tg.state / "telegram.json"
    data = json.loads(path.read_text())
    settings = find_kinds(data)
    if settings is None:
        data["kinds"] = {"question": True, "long_tool": True, "usage": True, "messages": False}
    else:
        settings.pop("agent_alert", None)
    path.write_text(json.dumps(data))
    assert tg.stop_server() == 0
    start_tg(tg)
    assert find_kinds(tg.get_json("/api/telegram"))["agent_alert"] is True
    _, _, client = mcp_session(tg, "w1")
    client.call(TOOL, text="Old settings file")
    assert wait_sent(tg.telegram, lambda t: "Old settings file" in t)


@needs_screen
def test_d17_muted_telegram_sends_no_agent_alert(tg):
    """D17: while Telegram is muted (/mute 1h from the linked chat) an agent_alert is logged but not sent."""
    start_tg(tg)
    link(tg)
    tg.telegram.message(CHAT, "/mute 1h")
    wait_for(lambda: tg.get_json("/api/telegram").get("muted_until"), 5, 0.03)
    _, _, client = mcp_session(tg, "w1")
    client.call(TOOL, text="Muted alert")
    quiet(8)
    assert [e["text"] for e in alerts(tg)] == ["Muted alert"]
    assert [c for c in tg.telegram.sent(CHAT) if "Muted alert" in c["params"].get("text", "")] == []


@needs_screen
@pytest.mark.parametrize("case", ["no_token", "not_linked"])
def test_d18_without_token_or_linked_chat_the_alert_is_logged_and_no_api_call_is_made(tg, case):
    """Supergroup D1. D18: without a token, or with no linked chat, alert_user is accepted and logged as in D2; no sendMessage is
    made, and without a token no Bot API call at all."""
    start_tg(tg, token=case == "not_linked")
    _, _, client = mcp_session(tg, "w1")
    settings = tg.get_json("/api/telegram")
    assert settings["linked"] is None and settings["pending"] == []
    assert tg.telegram.of("createForumTopic") == []
    before = len(tg.telegram.calls)
    got = client.call(TOOL, text="Unlinked alert")
    assert set(got) == {"id"}, got
    quiet(8)
    assert [e["text"] for e in alerts(tg)] == ["Unlinked alert"]
    assert tg.telegram.sent() == []
    if case == "no_token":
        assert tg.telegram.calls == [], tg.telegram.calls
    else:
        assert [c["method"] for c in tg.telegram.calls[before:] if c["method"] != "getUpdates"] == [], (
            tg.telegram.calls[before:])


@needs_screen
def test_d19_alerts_command_lists_the_unseen_agent_alert_until_seen(tg):
    """D19: /alerts lists an unseen agent_alert, and no longer lists it once it is seen."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, "w1")
    ua = client.call(TOOL, text="Needs a look")["id"]
    assert "w1" in reply_text(tg, "/alerts")
    status, _, _ = tg.post_json(f"/api/user-alerts/{ua}/seen", {})
    assert status == 200
    assert "w1" not in reply_text(tg, "/alerts")


# ---- D20: the same call from Antigravity and Codex sessions

@pytest.fixture(params=["antigravity", "codex"])
def other_driver_board(ctl, request, monkeypatch):
    """The ctl flotilla with the fake of the driver installed (as test_driver_contract's agent fixture does)."""
    driver = DRIVERS[request.param]
    if driver.name == "codex":
        monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    driver.install(ctl)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)
    return ctl, driver


@needs_screen
def test_d20_same_call_from_antigravity_or_codex_logs_the_same_user_alert(other_driver_board):
    """D20: the call from an Antigravity or a Codex session returns {"id"} and logs the same user_alert as D2 with that
    session's stable id; the refusals (D6 to D8) have the same texts; the tool is listed."""
    board, driver = other_driver_board
    sdk_new(board, "--driver", driver.name, name="w1")
    tools = Stdio(board, "w1")
    try:
        assert TOOL in tools.tools()
        got = tools.value(TOOL, text=TEXT)
        assert set(got) == {"id"} and re.fullmatch(r"ua\d+", got["id"]), got
        [event] = alerts(board)
        assert strip_ts(event) == {"type": "user_alert", "id": got["id"], "kind": "agent_alert",
                                   "session": stable_id(board, "w1"), "text": TEXT, "data": {}}
        assert tools.error(TOOL, text="") == "empty alert text"
        assert tools.error(TOOL, text="x" * 501) == "alert text is 501 characters; the limit is 500"
        assert set(tools.value(TOOL, text="second")) == {"id"}
        assert set(tools.value(TOOL, text="third")) == {"id"}
        error = tools.error(TOOL, text="fourth")
        assert error.startswith("too many alerts: 3 in the last 10 min; the next is allowed at "), error
        assert len(alerts(board)) == 3
    finally:
        tools.close()


# ---- D21: an sdk_tool request from an unknown id

def test_d21_unknown_flotilla_id_is_refused_and_logs_nothing(inproc):
    """D21: sdk_tool with an id that is not an SDK session answers code 2 "not a flotilla session" and logs nothing."""
    inproc.start_server()
    res = inproc.call_sdk_tool("nope", TOOL, {"text": "x"})
    assert (res.get("code"), res.get("message")) == (2, "not a flotilla session"), res
    assert events_of(inproc, "user_alert") == []


# ---- D22: the contract text

def test_d22_contract_has_the_tool_line_after_ask_user_and_the_section_after_asking():
    """D22: List alert_user after ask_user and document alerts after questions."""
    text = (REPO / "prompts" / "contract-mcp.md").read_text(encoding="utf-8")
    tools = text.split("## The tools\n", 1)[1].split("\n## ", 1)[0].splitlines()
    ask = next(i for i, line in enumerate(tools) if line.startswith("* `ask_user("))
    assert ALERT_LINE in tools[ask + 1:]
    after_asking = text.split("## Asking your user", 1)[1]
    assert ALERT_SECTION in after_asking


@needs_screen
def test_d22_a_new_session_prompt_has_both_texts(mc):
    """D22: a new session's state/prompts/<name>.md contains the tool line and the section."""
    start(mc)
    mcp_session(mc, "w1")
    prompt = (mc.state / "prompts" / "w1.md").read_text(encoding="utf-8")
    assert ALERT_LINE in prompt
    assert ALERT_SECTION in prompt


# ---- D23: the docs name the tool and the setting

def _bullet(lines_, start_text):
    i = next(i for i, line in enumerate(lines_) if line.startswith(start_text))
    block = [lines_[i]]
    for line in lines_[i + 1:]:
        if line.startswith("- "):
            break
        block.append(line)
    return "\n".join(block)


def test_d23_behaviour_user_alerts_and_alerting_the_user():
    """D23: docs/behaviour.md's User alerts gains "a session alerts the user with alert_user", and a bullet Alerting
    the user states the rules (no answer, no wait, when, 500 characters, 3 per 10 minutes per session, Telegram at once).
    The wording of the rules is the author's; the test checks the facts named in the spec."""
    ls = (REPO / "docs" / "behaviour.md").read_text(encoding="utf-8").splitlines()
    assert "a session alerts the user with alert_user" in _bullet(ls, "- **User alerts:**")
    rules = _bullet(ls, "- **Alerting the user")
    for fact in ("alert_user", "500", "10 min", "3", "Telegram", "answer", "wait"):
        assert fact in rules, (fact, rules)


def test_d23_api_user_alert_row_and_settings_row():
    """D23: docs/api.md's user_alert row lists agent_alert among its kinds; the Settings table has
    FLOTILLA_ALERT_USER_SECONDS with 600."""
    ls = (REPO / "docs" / "api.md").read_text(encoding="utf-8").splitlines()
    rows = [line for line in ls if "`user_alert`" in line]
    assert rows and any("agent_alert" in line for line in rows), rows
    settings = [line for line in ls if "`FLOTILLA_ALERT_USER_SECONDS`" in line]
    assert settings and "600" in settings[0], settings


def test_d23_design_names_the_tool_and_the_kind_and_telegram_sending():
    """D23: docs/design.md names alert_user and agent_alert, and the Telegram Sending bullet names agent_alert."""
    ls = (REPO / "docs" / "design.md").read_text(encoding="utf-8").splitlines()
    text = "\n".join(ls)
    assert "alert_user" in text and "agent_alert" in text
    sending = [line for line in ls if "**Sending:**" in line]
    assert sending and "agent_alert" in sending[0], sending


def test_d23_decisions_has_a_row_about_the_alert_user_limit():
    """D23: docs/decisions.md has a row about the alert_user rate limit: it names alert_user and states 3 alerts
    in 10 minutes. The check does not depend on other rows or on a commit."""
    rows = [line for line in (REPO / "docs" / "decisions.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("| ")]
    limit = [line for line in rows if "alert_user" in line and "3 alerts" in line and "10 min" in line]
    assert limit, [line for line in rows if "alert_user" in line]
