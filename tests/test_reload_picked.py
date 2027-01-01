"""Reload picked sessions: POST /api/reload-sessions reloads a list of names one after another (spec reload-picked D1-D6)."""

import pytest
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import events_of, held_turn, new_idle, post, start
from night_helpers import seed_events
from sdk_fixtures import controls, starts

pytestmark = [needs_screen, warm_serve]

LONG = 120  # seconds: a generous bound; a reload waits up to FLOTILLA_RESTART_SECONDS for the runner


def reloaded(name):
    """The existing successful reload message, as the single reload and reload-stale give it."""
    return {"name": name, "ok": True, "message": f"reloaded {name}: the new harness loads with its next prompt"}


def reload_sessions(flotilla, names):
    return post(flotilla, "/api/reload-sessions", {"names": names}, timeout=LONG)


def reload_steps(flotilla):
    return [(e["name"], e["step"]) for e in events_of(flotilla, "reload")]


def old_screen_session(flotilla):
    """A historical screen session an older flotilla logged (session_new without kind).
    Call before start: serve imports the seeded events when it starts."""
    n = flotilla.name()
    folder = flotilla.base / "proj" / n
    folder.mkdir(parents=True)
    seed_events(flotilla, [{"ts": "2026-11-01T10:00:00.000Z", "type": "session_new", "name": n, "agent": "claude",
                            "screen": f"claude-{n}", "dir": str(folder), "session_id": None, "id": f"old-{n}",
                            "role": "worker", "repo": None, "branch": None}])
    return n


# ---- D1

def test_reload_sessions_reloads_each_idle_in_request_order(ctl):
    """D1: POST /api/reload-sessions with idle a and b gives 200 and one ok result per name in request order; each
    fake starts new then resume; the reload events are a started, a ok, b started, b ok, one after another."""
    start(ctl)
    a, fa = new_idle(ctl)
    b, fb = new_idle(ctl)
    assert reload_sessions(ctl, [a, b]) == (200, [reloaded(a), reloaded(b)])
    assert wait_for(lambda: starts(ctl, fa["session_id"]) == ["new", "resume"], 20, 0.2)
    assert wait_for(lambda: starts(ctl, fb["session_id"]) == ["new", "resume"], 20, 0.2)
    assert reload_steps(ctl) == [(a, "started"), (a, "ok"), (b, "started"), (b, "ok")]


# ---- D2

def test_reload_sessions_skips_busy_without_interrupting(ctl):
    """D2: with idle a and busy b (held turn), {"names": [b, a]} gives b ok false "b is busy; confirm to interrupt its
    turn" then a reloaded; b is not interrupted and its starts stay ["new"]."""
    start(ctl)
    a, fa = new_idle(ctl)
    b, fb = new_idle(ctl)
    held_turn(ctl, b)
    busy = {"name": b, "ok": False, "message": f"{b} is busy; confirm to interrupt its turn"}
    assert reload_sessions(ctl, [b, a]) == (200, [busy, reloaded(a)])
    assert wait_for(lambda: starts(ctl, fa["session_id"]) == ["new", "resume"], 20, 0.2)
    assert starts(ctl, fb["session_id"]) == ["new"], "the busy session was reloaded"
    assert controls(ctl, fb["session_id"], "interrupt") == [], "the busy session's turn was interrupted"
    assert ctl.wait_session(b, {"status": "busy"}, timeout=10)["status"] == "busy"


# ---- D3

def test_reload_sessions_reports_stopped_and_does_not_resume_it(ctl):
    """D3: a stopped session s (after POST stop) gives {"name": "s", "ok": false, "message": "s is not running"}; it
    is not resumed (its starts stay ["new"]); the other name is still reloaded."""
    start(ctl)
    s, fs = new_idle(ctl)
    a, fa = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{s}/stop")[0] == 200
    ctl.wait_session(s, {"running": False}, timeout=20)
    stopped = {"name": s, "ok": False, "message": f"{s} is not running"}
    assert reload_sessions(ctl, [s, a]) == (200, [stopped, reloaded(a)])
    assert wait_for(lambda: starts(ctl, fa["session_id"]) == ["new", "resume"], 20, 0.2)
    assert starts(ctl, fs["session_id"]) == ["new"], "the stopped session was resumed"


# ---- D4

def test_reload_sessions_reports_unknown_name_and_reloads_the_rest(ctl):
    """D4: an unknown name nope gives {"name": "nope", "ok": false, "message": "unknown session nope"}; the status is
    still 200 and the other name a is reloaded."""
    start(ctl)
    a, fa = new_idle(ctl)
    unknown = {"name": "nope", "ok": False, "message": "unknown session nope"}
    assert reload_sessions(ctl, ["nope", a]) == (200, [unknown, reloaded(a)])
    assert wait_for(lambda: starts(ctl, fa["session_id"]) == ["new", "resume"], 20, 0.2)


# ---- D5

def test_reload_sessions_refuses_a_screen_session(ctl):
    """D5 / D8: a historical screen (non-SDK) session x is refused (ok false) and not reloaded."""
    x = old_screen_session(ctl)
    start(ctl)
    assert ctl.wait_session(x, {"running": False, "kind": "screen"}, timeout=20)["kind"] == "screen"
    status, body = reload_sessions(ctl, [x])
    assert status == 200 and len(body) == 1 and body[0]["name"] == x and body[0]["ok"] is False, body
    assert "take it over" not in body[0].get("message", "")
    assert events_of(ctl, "reload") == [], "the screen session was reloaded"


# ---- D6

def test_reload_sessions_duplicate_name_is_reloaded_once(ctl):
    """D6: {"names": [a, a]} reloads a once and gives one result; its reload events are one started and one ok."""
    start(ctl)
    a, fa = new_idle(ctl)
    assert reload_sessions(ctl, [a, a]) == (200, [reloaded(a)])
    assert wait_for(lambda: starts(ctl, fa["session_id"]) == ["new", "resume"], 20, 0.2)
    assert reload_steps(ctl) == [(a, "started"), (a, "ok")]
    assert starts(ctl, fa["session_id"]) == ["new", "resume"], "a was reloaded more than once"


def test_reload_sessions_empty_list_gives_empty_result(ctl):
    """D6: {"names": []} gives 200 and []."""
    start(ctl)
    assert reload_sessions(ctl, []) == (200, [])


@pytest.mark.parametrize("body", [{}, {"names": ["a", 1]}], ids=["without-names", "non-string-name"])
def test_reload_sessions_bad_body_is_422(ctl, body):
    """D6: a body without names, or with a non-string in names, gives 422."""
    start(ctl)
    assert post(ctl, "/api/reload-sessions", body)[0] == 422
