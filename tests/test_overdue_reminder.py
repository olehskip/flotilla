"""specs/overdue-reminder.md: a message between sessions that goes overdue reminds the session that owes the reply,
once, with an alert of kind overdue, and logs an overdue_reminded event.

Serve runs with FLOTILLA_OVERDUE_SECONDS = OVERDUE (a few seconds, so the line says "1 min": whole minutes, at least
1). Messages go through the board tools (mcp_fixtures), alerts are read from the logged `alert` events and from the
alert blocks the runner got, as tests/test_r3_alerts.py does.
"""

import re
import time

from conftest import needs_screen, wait_for, ALERT_BATCH_SECONDS
from ctl_fixtures import cli, events_of, lines, post, runner_up, start, strip_ts
from night_helpers import edge, no_default_edges
from mcp_fixtures import alert_lines, mcp_session, say, stable_id

pytestmark = needs_screen

OVERDUE = 0.6  # FLOTILLA_OVERDUE_SECONDS in these tests (900 s in production)
QUIET = ALERT_BATCH_SECONDS + 0.15
WAIT = OVERDUE + 10  # how long a reminder may take to show up once the message was sent


def line(mid, sender, kind, minutes=1):
    return f"{mid} from {sender} ({kind}) has waited {minutes} min for your reply"


def settle():
    time.sleep(QUIET)


def to_name(flotilla, to, names):
    """The recipient's name, whether the event names it or gives its stable id."""
    for n in names:
        if to in (n, stable_id(flotilla, n)):
            return n
    return to


def overdue_alerts(flotilla, names):
    """The logged alerts of kind overdue, as (to name, text lines) in log order."""
    return [(to_name(flotilla, a["to"], names), [line.split(": ", 1)[0] if "has waited" in line else line for line in a["text"].splitlines()])
            for a in events_of(flotilla, "alert") if "overdue" in a["kind"].split(",")]


def reminded(flotilla, names):
    """The overdue_reminded events, ts checked present and dropped, to given as a name."""
    got = []
    for e in events_of(flotilla, "overdue_reminded"):
        assert "ts" in e, e
        e = strip_ts(e)
        e["to"] = to_name(flotilla, e.get("to"), names)
        got.append(e)
    return got


def wait_overdue(flotilla, names, count=1, timeout=WAIT):
    wait_for(lambda: len(overdue_alerts(flotilla, names)) >= count, timeout, 0.03)
    time.sleep(QUIET)
    return overdue_alerts(flotilla, names)


def env(**extra):
    return {"FLOTILLA_OVERDUE_SECONDS": str(OVERDUE), **extra}


def pair(mc, **extra):
    """Serve with the short overdue time, and SDK sessions a and b with their board tools and the pair a-b; the
    graph alerts of the pair have gone out before it returns."""
    start(mc, **env(**extra))
    no_default_edges(mc)
    a, _, ca = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    edge(mc, a, b)
    wait_for(lambda: len(events_of(mc, "alert")) >= 2, 15, 0.03)
    settle()
    return a, ca, b, cb


# ---- D1, D2, D9

def test_explicit_confirmation_reminds_recipient_with_one_overdue_alert(mc):
    """D13 / D1, D3, D9-D11: exact reminder, runner, event, prompt and no repeats through restart."""
    a, ca, b, _ = pair(mc)
    mid = say(ca, b, "info", "the parser is done")["id"]
    expected = [(b, [line(mid, a, "info")])]
    assert wait_overdue(mc, [a, b]) == expected
    screen = f"flotilla_{b}"
    wait_for(lambda: alert_lines(mc, screen, "overdue"), WAIT, 0.03)
    settle()
    got = alert_lines(mc, screen, "overdue")
    assert [(ln.startswith('<flotilla-alert kind="overdue">'), line(mid, a, "info") in ln) for ln in got] == [
        (True, True)], lines(mc, screen)
    assert reminded(mc, [a, b]) == [{"type": "overdue_reminded", "to": b, "ids": [mid]}]
    assert ([to for to, _ in overdue_alerts(mc, [a, b])], alert_lines(mc, f"flotilla_{a}", "overdue")) == ([b], [])
    time.sleep(2 * OVERDUE + QUIET)
    assert (overdue_alerts(mc, [a, b]), len(alert_lines(mc, screen, "overdue"))) == (expected, 1)

    text = (mc.state / "prompts" / f"{b}.md").read_text()
    section = text.split("## What reaches you", 1)[1].split("\n## ", 1)[0]
    mentions = [ln for ln in section.split("\n") if "overdue" in ln]
    assert [(all(w in ln for w in ("answer", "ack", "refuse", "alert"))) for ln in mentions] == [True], section

    assert mc.stop_server() == 0
    start(mc, **env())
    mc.wait_session(b, {"running": True})
    time.sleep(2 * OVERDUE + QUIET)
    assert (overdue_alerts(mc, [a, b]), reminded(mc, [a, b]), len(alert_lines(mc, f"flotilla_{b}", "overdue"))) == (
        [(b, [line(mid, a, "info")])], [{"type": "overdue_reminded", "to": b, "ids": [mid]}], 1)


def test_unanswered_ask_reminds_recipient(mc):
    """D5/D13: unanswered ask and refusal remind the receiver, while an answer is terminal."""
    a, ca, b, cb = pair(mc)
    asked = say(ca, b, "ask", "which file?")["id"]
    expected = [(b, [line(asked, a, "ask")])]
    assert wait_overdue(mc, [a, b]) == expected

    # The answered question and its answer cannot create another reminder.
    ask = say(ca, b, "ask", "which file?")["id"]
    say(cb, kind="answer", text="parser.py", re=ask)

    ask = say(ca, b, "ask", "can you take the lexer?")["id"]
    refused = say(cb, kind="refuse", text="busy with the parser", re=ask)["id"]
    expected.append((a, [line(refused, b, "refuse")]))
    assert wait_overdue(mc, [a, b], count=len(expected)) == expected


# ---- D4

def test_messages_overdue_at_the_same_poll_go_out_in_one_alert(mc):
    """D4 (and D10): three tells to B that are all overdue at serve's first poll after a restart reach B as one alert,
    one line each, in message id order; one overdue_reminded event names the three ids in that order."""
    a, ca, b, _ = pair(mc)
    ids = [say(ca, b, "info", f"note {i}")["id"] for i in range(3)]
    sent = time.monotonic()
    assert mc.stop_server() == 0
    time.sleep(max(0.0, OVERDUE + 0.25 - (time.monotonic() - sent)))
    start(mc, **env())
    got = wait_overdue(mc, [a, b])
    assert (got, reminded(mc, [a, b])) == (
        [(b, [line(m, a, "info") for m in sorted(ids, key=lambda m: int(m[1:]))])],
        [{"type": "overdue_reminded", "to": b, "ids": sorted(ids, key=lambda m: int(m[1:]))}])


# ---- D5

def test_answer_after_the_reminder_brings_nothing_more_to_recipient(mc):
    """D5: B answers m1 after its reminder; B gets no further overdue alert."""
    a, ca, b, cb = pair(mc)
    asked = say(ca, b, "ask", "which file?")["id"]
    wait_for(lambda: [x for x in overdue_alerts(mc, [a, b]) if x[0] == b], WAIT, 0.03)
    say(cb, kind="answer", text="parser.py", re=asked)
    time.sleep(2 * OVERDUE + QUIET)
    assert ([x for x in overdue_alerts(mc, [a, b]) if x[0] == b], len(alert_lines(mc, f"flotilla_{b}", "overdue"))) == (
        [(b, [line(asked, a, "ask")])], 1)


# ---- D6

def test_reminder_waits_for_a_stopped_recipient_and_goes_out_when_it_runs(mc):
    """D6: B stopped when m1 goes overdue: no overdue alert is delivered while B is stopped; once B runs again (flotilla
    resume) it gets the reminder of m1."""
    a, ca, b, _ = pair(mc)
    mid = say(ca, b, "info", "the parser is done")["id"]
    mc.fake_exit(f"flotilla_{b}")
    mc.wait_session(b, {"running": False})
    time.sleep(OVERDUE + QUIET)
    assert overdue_alerts(mc, [a, b]) == []
    r = cli(mc, "resume", b, timeout=60)
    assert r.returncode == 0, r.stderr
    mc.wait_session(b, {"running": True})
    assert wait_overdue(mc, [a, b]) == [(b, [line(mid, a, "info")])]


def test_reminder_for_a_forgotten_recipient_is_dropped(mc):
    """D6: B stopped when m1 goes overdue and is then forgotten: its reminder is dropped (no overdue alert or
    overdue_reminded event for it), while C, told at the same time and running, is reminded."""
    a, ca, b, _ = pair(mc)
    c, _, _ = mcp_session(mc)
    edge(mc, a, c)
    settle()
    to_b = say(ca, b, "info", "the parser is done")["id"]
    to_c = say(ca, c, "info", "the lexer is done")["id"]
    mc.kill_runner(b)
    mc.wait_session(b, {"running": False})
    time.sleep(OVERDUE + 0.4)
    assert post(mc, f"/api/sessions/{b}/forget")[0] == 200
    wait_for(lambda: overdue_alerts(mc, [a, b, c]), WAIT, 0.03)
    time.sleep(OVERDUE + QUIET)
    assert (overdue_alerts(mc, [a, b, c]), reminded(mc, [a, b, c])) == (
        [(c, [line(to_c, a, "info")])], [{"type": "overdue_reminded", "to": c, "ids": [to_c]}]), to_b


# ---- D7

def test_message_older_than_the_remind_limit_is_not_reminded(mc):
    """D7 (FLOTILLA_OVERDUE_REMIND_MAX_SECONDS set to 6 s for the test, 24 h in production): m1 is overdue while serve
    is down and over 6 s old when serve polls again, so it is never reminded; m2, sent after the restart, is reminded
    at 4 s."""
    limit = 1.5
    a, ca, b, _ = pair(mc, FLOTILLA_OVERDUE_REMIND_MAX_SECONDS=str(limit))
    old = say(ca, b, "info", "the parser is done")["id"]
    sent = time.monotonic()
    assert mc.stop_server() == 0
    time.sleep(max(0.0, limit + 0.3 - (time.monotonic() - sent)))
    start(mc, **env(FLOTILLA_OVERDUE_REMIND_MAX_SECONDS=str(limit)))
    mc.wait_session(b, {"running": True})
    new = say(ca, b, "info", "the lexer is done")["id"]
    assert wait_overdue(mc, [a, b]) == [(b, [line(new, a, "info")])], old


# ---- D8

def test_user_messages_and_acks_are_never_reminded(mc):
    """D8: a message from the user to B and an ack B sends A stay unanswered past the overdue time and are not
    reminded (to anyone); an unanswered tell to B in the same run is."""
    a, ca, b, cb = pair(mc)
    assert post(mc, f"/api/sessions/{b}/send", {"text": "how is it going?"})[0] == 200
    told = say(ca, b, "info", "the parser is done")["id"]
    say(cb, kind="ack", text="thanks", re=told)
    open_one = say(ca, b, "info", "the lexer is done")["id"]
    wait_for(lambda: overdue_alerts(mc, [a, b]), WAIT, 0.03)
    time.sleep(OVERDUE + QUIET)
    assert overdue_alerts(mc, [a, b]) == [(b, [line(open_one, a, "info")])]
    first_alert = (b, [line(open_one, a, "info")])

    told = say(ca, b, "info", "the parser is done")["id"]
    asked = say(ca, b, "ask", "which file?")["id"]
    say(cb, kind="ack", text="thanks", re=told)
    say(cb, kind="answer", text="parser.py", re=asked)
    open_one = say(ca, b, "info", "the lexer is done")["id"]
    wait_for(lambda: len([x for x in overdue_alerts(mc, [a, b]) if x[0] == b]) >= 2, WAIT, 0.03)
    time.sleep(OVERDUE + QUIET)
    assert [x for x in overdue_alerts(mc, [a, b]) if x[0] == b] == [first_alert, (b, [line(open_one, a, "info")])]


# ---- D5a, D1 batching: a reminder queued behind B's batch window
#
# Serve runs with FLOTILLA_ALERT_BATCH_SECONDS = BATCH. B gets a graph alert (the pair b-d added) before A's
# messages turn overdue, so B's next alert waits for the batch window: the reminder is queued once the messages turn
# overdue (OVERDUE s) and delivered only at the window's end (about BATCH s), which leaves time to reply in between.

BATCH = 2.5


def batched(mc, extra_sessions=1, batch=BATCH, **extra):
    """Serve with the batch window batch (default BATCH); sessions a, b (pair a-b) and extra_sessions more, none
    paired yet; every session quiet for longer than the window when it returns. Returns (a, ca, b, cb, [others])."""
    start(mc, **env(FLOTILLA_ALERT_BATCH_SECONDS=str(batch), **extra))
    no_default_edges(mc)
    a, _, ca = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    others = [mcp_session(mc)[0] for _ in range(extra_sessions)]
    edge(mc, a, b)
    wait_for(lambda: len(events_of(mc, "alert")) >= 2, 3 * batch, 0.03)
    time.sleep(batch + 0.2)
    return a, ca, b, cb, others


def open_window(mc, b, d):
    """Add the pair b-d and wait until B got its graph alert; B's batch window starts about then (monotonic time)."""
    edge(mc, b, d)
    text = f"You can now message {d}"
    assert wait_for(lambda: [ln for ln in alert_lines(mc, f"flotilla_{b}", "graph") if text in ln], 15, 0.03), \
        lines(mc, f"flotilla_{b}")
    return time.monotonic()


def sleep_until(t):
    time.sleep(max(0.0, t - time.monotonic()))


def to_b(alerts_, b):
    return [x for x in alerts_ if x[0] == b]


def test_lines_of_messages_replied_to_before_delivery_are_dropped(mc):
    """D5a: four messages to B turn overdue and their reminder is queued behind B's batch window; before it is
    delivered B acks the tell, answers one ask and refuses the other. The delivered alert holds only the line of the
    fourth message, and overdue_reminded names only it."""
    a, ca, b, cb, (d,) = batched(mc)
    window = open_window(mc, b, d)
    t0 = time.monotonic()
    told = say(ca, b, "info", "the parser is done")["id"]
    asked = say(ca, b, "ask", "which file?")["id"]
    asked2 = say(ca, b, "ask", "can you take the lexer?")["id"]
    keep = say(ca, b, "info", "the lexer is done")["id"]
    sleep_until(t0 + OVERDUE + 0.2)
    assert (time.monotonic() - window < BATCH - 0.5, to_b(overdue_alerts(mc, [a, b]), b)) == (True, []), \
        "the reminder went out before the replies could be sent"
    say(cb, kind="ack", text="thanks", re=told)
    say(cb, kind="answer", text="parser.py", re=asked)
    say(cb, kind="refuse", text="busy", re=asked2)
    wait_for(lambda: to_b(overdue_alerts(mc, [a, b]), b), WAIT + BATCH, 0.03)
    time.sleep(QUIET)
    assert (to_b(overdue_alerts(mc, [a, b]), b), [e for e in reminded(mc, [a, b]) if e["to"] == b]) == (
        [(b, [line(keep, a, "info")])], [{"type": "overdue_reminded", "to": b, "ids": [keep]}])


def test_queued_reminder_with_no_line_left_is_not_delivered_or_logged(mc):
    """D5a: B's only overdue message is acked while its reminder waits in B's batch window: at delivery no line is
    left, so B's runner gets no overdue block and neither an overdue alert nor an overdue_reminded event is logged."""
    a, ca, b, cb, (d,) = batched(mc)
    window = open_window(mc, b, d)
    t0 = time.monotonic()
    told = say(ca, b, "info", "the parser is done")["id"]
    sleep_until(t0 + OVERDUE + 0.2)
    assert time.monotonic() - window < BATCH - 0.5, "the window closed before the ack could be sent"
    say(cb, kind="ack", text="thanks", re=told)
    sleep_until(window + BATCH + OVERDUE + QUIET)
    assert (overdue_alerts(mc, [a, b]), reminded(mc, [a, b]), alert_lines(mc, f"flotilla_{b}", "overdue")) == (
        [], [], [])


def test_queued_reminder_past_the_age_limit_at_delivery_is_dropped(mc):
    """D5a with D7: B's reminder is young enough to queue but expires before B's batch window ends.
    C's message is sent at the same time and gets its reminder without waiting for B's window."""
    batch = 2.5
    limit = 1.2
    a, ca, b, _, (c, d) = batched(mc, extra_sessions=2, batch=batch, FLOTILLA_OVERDUE_REMIND_MAX_SECONDS=str(limit))
    edge(mc, a, c)
    assert wait_for(lambda: len([e for e in events_of(mc, "alert") if e.get("kind") == "graph"]) >= 4, 20, 0.03)
    time.sleep(batch + 0.2)
    window = open_window(mc, b, d)
    old = say(ca, b, "info", "the parser is done")["id"]
    to_c = say(ca, c, "info", "the lexer is done")["id"]
    sleep_until(window + batch + OVERDUE + QUIET)
    assert (overdue_alerts(mc, [a, b, c]), reminded(mc, [a, b, c])) == (
        [(c, [line(to_c, a, "info")])], [{"type": "overdue_reminded", "to": c, "ids": [to_c]}]), old


def test_overdue_alert_batched_with_a_graph_alert_is_one_block_with_both_kinds(mc):
    """D1 (the existing alert path, batching): B's reminder of m1 and a graph alert (the pair b-e added) queued in the
    same batch window reach B as one alert block whose kind lists graph and overdue and which holds both lines."""
    a, ca, b, _, (d, e) = batched(mc, extra_sessions=2)
    window = open_window(mc, b, d)
    t0 = time.monotonic()
    mid = say(ca, b, "info", "the parser is done")["id"]
    sleep_until(t0 + OVERDUE + 0.2)
    edge(mc, b, e)
    assert time.monotonic() - window < BATCH - 0.5, "the graph change came after the batch window"
    screen = f"flotilla_{b}"
    wait_for(lambda: alert_lines(mc, screen, "overdue"), WAIT + BATCH, 0.03)
    time.sleep(QUIET)
    got = [(set(re.match(r'<flotilla-alert kind="([^"]*)"', ln).group(1).split(",")),
            line(mid, a, "info") in ln, f"You can now message {e}" in ln) for ln in alert_lines(mc, screen, "overdue")]
    assert got == [({"graph", "overdue"}, True, True)], lines(mc, screen)


# ---- renamed recipient (coordinator's request; D1 with a rename)

def test_reminder_goes_to_the_recipient_under_its_new_name(mc):
    """D1, D10 with a rename: B renamed to B2 after A's tell m1 still gets the reminder of m1 (in its runner); the
    overdue alert and the overdue_reminded event name B2 (or its stable id), not the old name."""
    a, ca, b, _ = pair(mc)
    sid, b_id = mc.sdk_sid(f"flotilla_{b}"), stable_id(mc, b)
    mid = say(ca, b, "info", "the parser is done")["id"]
    b2 = mc.name()
    assert post(mc, f"/api/sessions/{b}/rename", {"name": b2})[0] == 200
    wait_for(lambda: reminded(mc, [a]), WAIT, 0.2)
    time.sleep(QUIET)
    got = [(to if to != b_id else b2, text) for to, text in overdue_alerts(mc, [a])]
    logged = [{**e, "to": e["to"] if e["to"] != b_id else b2} for e in reminded(mc, [a])]
    blocks = [t for t in (mc.as_text(m) for m in mc.sdk_inbox(sid))
              if t.startswith('<flotilla-alert kind="overdue">') and line(mid, a, "info") in t]
    assert (got, logged, len(blocks)) == (
        [(b2, [line(mid, a, "info")])], [{"type": "overdue_reminded", "to": b2, "ids": [mid]}], 1)


# ---- D6a

def test_new_session_under_a_forgotten_name_is_not_reminded_of_older_messages(mc):
    """D6a (FLOTILLA_OVERDUE_SECONDS = 10 s here, so m1 turns overdue after the new B started): A tells B m1; B is
    stopped and forgotten, and a new session is made under the name B. The new B is never reminded of m1; it is
    reminded of m2, which A sends it after it started."""
    overdue = 5
    a, ca, b, _ = pair(mc, FLOTILLA_OVERDUE_SECONDS=str(overdue))
    old_pid = mc.wait_fake(f"flotilla_{b}")["pid"]
    old = say(ca, b, "info", "the parser is done")["id"]
    t0 = time.monotonic()
    mc.kill_runner(b)
    mc.wait_session(b, {"running": False})
    assert post(mc, f"/api/sessions/{b}/forget")[0] == 200
    r = cli(mc, "new", b, timeout=60)
    assert r.returncode == 0, r.stderr
    fake = mc.wait_fake(f"flotilla_{b}", timeout=20, not_pid=old_pid)
    assert runner_up(mc, fake["session_id"]), f"the new {b} has no runner"
    assert mc.wait_session(b, {"running": True, "status": "idle"}), b
    cli(mc, "graph", "add", a, b)
    assert time.monotonic() - t0 < overdue - 1, "the new session took too long to start"
    new = say(ca, b, "info", "the lexer is done")["id"]
    wait_for(lambda: overdue_alerts(mc, [a, b]), overdue + 15, 0.2)
    time.sleep(QUIET)
    assert overdue_alerts(mc, [a, b]) == [(b, [line(new, a, "info")])], old
