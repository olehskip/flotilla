"""specs/flotilla-round3.md M12: alerts for graph changes and for sessions that stop, run again, are renamed or are
forgotten; the open-messages note; batching within 5 s; no re-send after a restart; alert events and chat items.

Alerts are checked mostly through the logged `alert` events; delivery is the runner's alert block (round 4 D3).
"""

import json
import time

from conftest import needs_screen, quiet, wait_for, ALERT_BATCH_SECONDS
from ctl_fixtures import cli, events_of, lines, new_idle, post, start, strip_ts
from night_helpers import edge, no_default_edges
from mcp_fixtures import mcp_session, stable_id

pytestmark = needs_screen

QUIET = ALERT_BATCH_SECONDS + 0.15  # longer than the batching window, so the next change starts a new alert


def alerts(flotilla):
    return [strip_ts(e) for e in events_of(flotilla, "alert")]


def to_name(flotilla, alert, names):
    """The recipient's name, whether the alert names it or gives its stable id."""
    for n in names:
        if alert["to"] in (n, stable_id(flotilla, n)):
            return n
    return alert["to"]


def new_alerts(flotilla, before, names, want_count=1, timeout=15.0):
    """The alert events logged after the first `before`, as (to name, kind, sorted lines), waiting for want_count."""
    wait_for(lambda: len(alerts(flotilla)) >= before + want_count, timeout, 0.03)
    time.sleep(ALERT_BATCH_SECONDS + 0.1)
    return sorted((to_name(flotilla, a, names), a["kind"], sorted(a["text"].split("\n")))
                  for a in alerts(flotilla)[before:])


def set_summary(flotilla, n, text):
    assert post(flotilla, f"/api/sessions/{n}/summary", {"text": text})[0] == 200


def settle():
    time.sleep(QUIET)


# ---- graph pairs (undirected-graph D10: both ends of a pair get the same kind of line)

def test_edge_added_then_removed_alerts_both_ends(mc):
    """M12 with undirected-graph D10: adding the pair a-b tells a (kind graph) "You can now message b: <b's summary>"
    and b "You can now message a: <a's summary>"; removing it tells a "You can no longer message b." and b "You can no
    longer message a."."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    set_summary(mc, a, "owns the parser")
    set_summary(mc, b, "owns the lexer")
    settle()
    before = len(alerts(mc))
    edge(mc, a, b)
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can now message {b}: owns the lexer"]),
        (b, "graph", [f"You can now message {a}: owns the parser"])])
    settle()
    before = len(alerts(mc))
    r = cli(mc, "graph", "rm", a, b)
    assert r.returncode == 0, r.stderr
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can no longer message {b}."]),
        (b, "graph", [f"You can no longer message {a}."])])

    text = f"You can no longer message {b}."
    found = wait_for(lambda: [ln for ln in lines(mc, f"flotilla_{a}") if text in ln], 15, 0.2)
    assert found, lines(mc, f"flotilla_{a}")
    line = [ln for ln in lines(mc, f"flotilla_{a}") if text in ln][-1]
    assert line.startswith('<flotilla-alert kind="graph">'), line

    def items():
        return [i for i in mc.get_json(f"/api/sessions/{a}/chat")["items"]
                if i.get("kind") == "alert" and i.get("alert") == "graph"]
    wait_for(lambda: [i for i in items() if text in i["text"]], 10)
    assert [set(i) for i in items() if text in i["text"]] == [{"kind", "ts", "alert", "text"}]


def test_pair_added_without_summaries_alerts_short_lines(mc):
    """undirected-graph D10: with no summaries, adding the pair a-b tells a "You can now message b." and b "You can
    now message a."."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    settle()
    before = len(alerts(mc))
    edge(mc, a, b)
    assert new_alerts(mc, before, [a, b], want_count=2) == sorted([
        (a, "graph", [f"You can now message {b}."]),
        (b, "graph", [f"You can now message {a}."])])


def test_pair_rewritten_in_other_order_alerts_nothing(mc):
    """D13 / undirected-graph D10: reversing or duplicating a pair alerts nothing; later real changes alert only themselves."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    c, _ = new_idle(mc)
    edge(mc, a, b)
    settle()
    before = len(alerts(mc))
    (mc.home / "graph.json").write_text(json.dumps({"edges": [[b, a]]}))
    settle()
    edge(mc, a, c)
    assert new_alerts(mc, before, [a, b, c], want_count=2) == sorted([
        (a, "graph", [f"You can now message {c}."]),
        (c, "graph", [f"You can now message {a}."])])
    # Restore the original pair, wait for the two real removal alerts, then check
    # the second no-op rewrite before introducing the distinct b-c edge.
    settle()
    before = len(alerts(mc))
    r = cli(mc, "graph", "rm", a, c)
    assert r.returncode == 0, r.stderr
    assert new_alerts(mc, before, [a, b, c], want_count=2) == sorted([
        (a, "graph", [f"You can no longer message {c}."]),
        (c, "graph", [f"You can no longer message {a}."])])
    settle()
    before = len(alerts(mc))
    (mc.home / "graph.json").write_text(json.dumps({"edges": [[a, b]]}))
    settle()
    assert len(alerts(mc)) == before
    (mc.home / "graph.json").write_text(json.dumps({"edges": [[a, b], [b, a]]}))
    settle()
    edge(mc, b, c)
    assert new_alerts(mc, before, [a, b, c], want_count=2) == sorted([
        (b, "graph", [f"You can now message {c}."]),
        (c, "graph", [f"You can now message {b}."])])


def test_star_edge_covers_every_session_in_one_batched_alert(mc):
    """M12 with undirected-graph D10: adding the pair a-* counts for every session it covers (not a itself): a gets
    one alert with one line per session, joined within 5 s; each covered session gets "You can now message a: <a's
    summary>"."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    c, _ = new_idle(mc)
    set_summary(mc, a, "the lead")
    set_summary(mc, b, "owns the lexer")
    set_summary(mc, c, "owns CI")
    settle()
    before = len(alerts(mc))
    edge(mc, a, "*")
    got = new_alerts(mc, before, [a, b, c], want_count=3)
    assert got == sorted([
        (a, "graph", sorted([f"You can now message {b}: owns the lexer", f"You can now message {c}: owns CI"])),
        (b, "graph", [f"You can now message {a}: the lead"]),
        (c, "graph", [f"You can now message {a}: the lead"])])


def test_changes_within_5s_join_into_one_alert(mc):
    """M12 with undirected-graph D10: a pair removed and another added within 5 s reach their shared end as one alert
    with both lines; each other end gets its own line (b has no summary).

    The two changes are two CLI calls a few polls apart, so serve sees each one on its own. They join because a got an
    alert just before (the a-b pair added), so a's next alert waits for the batch window, which this test sets to the
    spec's 5 s plus a margin for slow CLI calls under load (two CLI calls on a host at load 100+ can take 10 s). (Started from a quiet a, the first change would go out after
    one poll, and the test would depend on both CLI calls landing within one poll.)"""
    batch = 2.5
    start(mc, FLOTILLA_ALERT_BATCH_SECONDS=str(batch))
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    c, _ = new_idle(mc)
    set_summary(mc, a, "the lead")
    set_summary(mc, c, "owns CI")
    edge(mc, a, b)
    added = f"You can now message {b}."
    assert wait_for(lambda: any(to_name(mc, e, [a]) == a and added in e["text"].split("\n") for e in alerts(mc)),
                    3 * batch, 0.05), "a never got the alert of the a-b pair"
    sent = time.monotonic()  # a's batch window runs from (just before) here
    before = len(alerts(mc))
    assert cli(mc, "graph", "rm", a, b).returncode == 0
    quiet(polls=3)  # serve sees the removal on its own
    edge(mc, a, c)
    assert time.monotonic() - sent < batch - 0.6, "the changes took too long to fall in a's batch window"
    assert new_alerts(mc, before, [a, b, c], want_count=3) == sorted([
        (a, "graph", sorted([f"You can no longer message {b}.", f"You can now message {c}: owns CI"])),
        (b, "graph", [f"You can no longer message {a}."]),
        (c, "graph", [f"You can now message {a}: the lead"])])


# ---- sessions stopping, running again, renamed, forgotten

def test_stop_alerts_senders_and_notes_open_messages(mc):
    """M12: when B's agent exits, every session the graph lets message B gets kind session "B stopped; messages to it
    are refused until it runs again."; a sender with an open message to B also gets "Your open messages to B (<ids>)
    may not be answered."; a session without an edge to B gets nothing."""
    start(mc)
    no_default_edges(mc)
    a, _, ca = mcp_session(mc)
    b, _ = new_idle(mc)
    c, _ = new_idle(mc)
    d, _ = new_idle(mc)
    edge(mc, a, b)
    edge(mc, c, b)
    assert ca.call("ask", to=b, question="which file?")["id"] == "m1"   # open
    settle()
    before = len(alerts(mc))
    mc.fake_exit(f"flotilla_{b}")
    mc.wait_session(b, {"running": False})
    stopped = f"{b} stopped; messages to it are refused until it runs again."
    got = new_alerts(mc, before, [a, b, c, d], want_count=2)
    assert got == sorted([(a, "session", sorted([stopped, f"Your open messages to {b} (m1) may not be answered."])),
                          (c, "session", [stopped])])


def test_screen_ending_counts_as_stopped(mc):
    """M12: B's screen ending is a stop too."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    settle()
    before = len(alerts(mc))
    mc.kill_runner(b)
    mc.wait_session(b, {"running": False})
    assert new_alerts(mc, before, [a, b]) == [
        (a, "session", [f"{b} stopped; messages to it are refused until it runs again."])]


def test_running_again_alerts_senders(mc):
    """M12: B started again (flotilla resume) alerts the senders "B is running again."."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    wait_for(lambda: len(alerts(mc)) >= 2, 15, 0.2)  # the edge's alerts go first
    mc.fake_exit(f"flotilla_{b}")
    mc.wait_session(b, {"running": False})
    settle()
    before = len(alerts(mc))
    r = cli(mc, "resume", b, timeout=60)
    assert r.returncode == 0, r.stderr
    mc.wait_session(b, {"running": True})
    assert new_alerts(mc, before, [a, b]) == [(a, "session", [f"{b} is running again."])]


def test_new_session_start_alerts_nothing(mc):
    """M12: a session starting for the first time is not "running again" (its runner comes up before Claude does), so
    the sessions that may message it get no alert."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b = mc.name()
    edge(mc, a, b)
    settle()
    before = len(alerts(mc))
    new_idle(mc, name=b)
    settle()
    assert [x for x in alerts(mc)[before:] if "running again" in x["text"]] == []


def test_rename_alerts_senders(mc):
    """M12: B renamed to C alerts the senders "B is now called C."."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    settle()
    before = len(alerts(mc))
    c = mc.name()
    assert post(mc, f"/api/sessions/{b}/rename", {"name": c})[0] == 200
    assert new_alerts(mc, before, [a, c]) == [(a, "session", [f"{b} is now called {c}."])]


def test_forget_alerts_senders(mc):
    """M12: B forgotten alerts the senders "B was removed from the board."."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    mc.kill_runner(b)
    mc.wait_session(b, {"running": False})
    settle()
    before = len(alerts(mc))
    assert post(mc, f"/api/sessions/{b}/forget")[0] == 200
    assert new_alerts(mc, before, [a, b]) == [(a, "session", [f"{b} was removed from the board."])]


# ---- delivery, chat items, restart

def test_restart_sends_no_alert_again(mc):
    """M12: alerts are found from the log and sent once: after a server restart no alert is logged or typed again."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    mc.fake_exit(f"flotilla_{b}")
    mc.wait_session(b, {"running": False})
    wait_for(lambda: [x for x in alerts(mc) if x["kind"] == "session"], 15)
    settle()
    before_alerts, before_lines = alerts(mc), lines(mc, f"flotilla_{a}")
    assert mc.stop_server() == 0
    start(mc)
    mc.wait_session(a, {"running": True})
    time.sleep(QUIET + 0.6)
    assert (alerts(mc), lines(mc, f"flotilla_{a}")) == (before_alerts, before_lines)
