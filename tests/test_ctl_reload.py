"""Harness reload (C5, as round 4 D5's restart of the runner) and harness info (C6)."""

import calendar
import hashlib
import os
import time

from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import cli, events_of, new_idle, now_ts, post, start, strip_ts
from sdk_fixtures import starts

pytestmark = [needs_screen, warm_serve]

LONG = 120  # seconds: a generous bound; a reload waits up to FLOTILLA_RESTART_SECONDS for the runner


def sha1(text):
    return hashlib.sha1(text.encode()).hexdigest()


def make_stale(flotilla, n):
    flotilla.harness.write_text("rules v2\n")
    s = flotilla.wait_board(lambda b: b["sessions"][n]["harness"]["state"] == "stale")["sessions"][n]
    assert s["harness"]["state"] == "stale", s


def held_turn(flotilla, n):
    """A send that keeps the fake claude's turn open (busy) until released or interrupted."""
    assert post(flotilla, f"/api/sessions/{n}/send", {"text": "work [hold]"})[0] == 200
    s = flotilla.wait_session(n, {"status": "busy"}, timeout=10)
    assert s and s["status"] == "busy", s


def instructions(flotilla, text):
    """The transcript record of Claude loading the harness file with this text."""
    return {"type": "attachment", "timestamp": now_ts(),
            "attachment": {"type": "instructions",
                           "files": [{"path": str(flotilla.harness), "type": "User", "content": text}]}}


# ---- C5 success

def test_reload_http_stale_session_is_pending_then_current(ctl):
    """C5 ruling with D5: POST reload on a stale session answers 200 {"message": "reloaded <name>: the new harness
    loads with its next prompt"}; the runner resumes the same conversation and the harness is pending (behind, since,
    loaded as for stale) until the transcript records the new load, then current."""
    start(ctl)
    n, fake = new_idle(ctl)
    make_stale(ctl, n)
    stale = ctl.board()["sessions"][n]["harness"]
    assert post(ctl, f"/api/sessions/{n}/reload", timeout=LONG) == (
        200, {"message": f"reloaded {n}: the new harness loads with its next prompt"})
    assert wait_for(lambda: starts(ctl, fake["session_id"]) == ["new", "resume"], 20, 0.2)
    s = ctl.wait_board(lambda b: b["sessions"][n]["harness"]["state"] == "pending")["sessions"][n]
    assert s["harness"] == {**stale, "state": "pending"}, s["harness"]
    ctl.fake_append(f"flotilla_{n}", [instructions(ctl, "rules v2")])
    s = ctl.wait_board(lambda b: b["sessions"][n]["harness"]["state"] == "current")["sessions"][n]
    assert s["harness"]["state"] == "current", s["harness"]


# ---- C5 refusals

def test_reload_refused_without_yes(ctl):
    """C5: flotilla reload without --yes: refused: reload ends the session's background tasks; rerun with --yes, exit 2,
    nothing typed, no reload event. With --yes, the same session logs started then ok."""
    start(ctl)
    n, fake = new_idle(ctl)
    r = cli(ctl, "reload", n)
    assert (r.returncode, r.stderr.strip()) == (
        2, "refused: reload ends the session's background tasks; rerun with --yes")
    assert events_of(ctl, "reload") == []
    assert os.path.exists(f"/proc/{fake['pid']}")
    assert cli(ctl, "reload", n, "--yes", timeout=LONG).returncode == 0
    events = [strip_ts(e) for e in events_of(ctl, "reload")]
    assert [(e["name"], e["step"]) for e in events] == [(n, "started"), (n, "ok")], events


def test_reload_refused_inside_session(ctl):
    """C5: flotilla reload --yes with FLOTILLA_NAME set: refused: only the user runs flotilla reload, exit 2."""
    start(ctl)
    n, _ = new_idle(ctl)
    r = cli(ctl, "reload", n, "--yes", FLOTILLA_NAME="w1")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: only the user runs flotilla reload")
    assert events_of(ctl, "reload") == []


def test_reload_refused_busy_without_interrupt(ctl):
    """C5 with D5: a busy session is reloaded only when the page confirms to interrupt its turn: without it, 409
    "<name> is busy; confirm to interrupt its turn" (and CLI exit 2); a stopped session is also refused."""
    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    busy = f"{n} is busy; confirm to interrupt its turn"
    assert post(ctl, f"/api/sessions/{n}/reload") == (409, {"detail": busy})
    r = cli(ctl, "reload", n, "--yes")
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: {busy}")
    assert events_of(ctl, "reload") == []

    stopped, _ = new_idle(ctl)
    ctl.kill_runner(stopped)
    ctl.wait_session(stopped, {"running": False})
    assert post(ctl, f"/api/sessions/{stopped}/reload") == (409, {"detail": f"{stopped} is not running"})


# ---- C5 reload-stale

def test_reload_stale_reloads_only_idle_stale_sessions(ctl):
    """C5 (and ruling): POST /api/reload-stale reloads the idle, running stale session and skips a current one and a
    busy stale one: [{"name", "ok": true, "message"}]."""
    start(ctl)
    stale, stale_fake = new_idle(ctl)
    busy, busy_fake = new_idle(ctl)
    ctl.harness.write_text("rules v2\n")
    ctl.wait_board(lambda b: all(b["sessions"][x]["harness"]["state"] == "stale" for x in (stale, busy)))
    held_turn(ctl, busy)
    current, _ = new_idle(ctl)
    ctl.wait_board(lambda b: b["sessions"][current]["harness"]["state"] == "current")
    status, body = post(ctl, "/api/reload-stale", timeout=LONG)
    assert (status, body) == (200, [{"name": stale, "ok": True,
                                      "message": f"reloaded {stale}: the new harness loads with its next prompt"}])
    assert wait_for(lambda: starts(ctl, stale_fake["session_id"]) == ["new", "resume"], 20, 0.2)
    assert starts(ctl, busy_fake["session_id"]) == ["new"]
    assert ctl.board()["sessions"][busy]["harness"]["state"] == "stale"


# ---- C6

def ts_of(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def test_harness_info_first_version(ctl):
    """C6: GET /api/harness gives path, sha1, the file's mtime as a UTC ts, the one logged version, and zero counts."""
    t = calendar.timegm((2026, 11, 15, 1, 2, 3))
    os.utime(ctl.harness, (t, t))
    start(ctl)
    files = wait_for(lambda: events_of(ctl, "harness_file"), 5)
    assert len(files) == 1
    assert ctl.get_json("/api/harness") == {
        "path": str(ctl.harness), "sha1": sha1("rules v1"), "changed": "2026-11-15T01:02:03.000Z",
        "versions": [{"ts": files[0]["ts"], "sha1": sha1("rules v1")}],
        "sessions": {"current": 0, "stale": 0, "unknown": 0}}


def test_harness_info_versions_newest_first_and_counts(ctl):
    """C6: after a rewrite, versions are the harness_file events newest first, changed follows the mtime, sha1 the
    new text; sessions counts one current and one stale; the board keeps harness_sha."""
    start(ctl)
    stale, _ = new_idle(ctl)
    updated = ctl.harness.with_name(ctl.harness.name + ".tmp")
    updated.write_text("rules v2\n")
    t = calendar.timegm((2026, 11, 15, 4, 5, 6))
    os.utime(updated, (t, t))
    updated.replace(ctl.harness)
    ctl.wait_board(lambda b: b["sessions"][stale]["harness"]["state"] == "stale")
    current, _ = new_idle(ctl)
    ctl.wait_board(lambda b: b["sessions"][current]["harness"]["state"] == "current")
    files = events_of(ctl, "harness_file")
    info = ctl.get_json("/api/harness")
    assert info == {
        "path": str(ctl.harness), "sha1": sha1("rules v2"), "changed": "2026-11-15T04:05:06.000Z",
        "versions": [{"ts": e["ts"], "sha1": e["sha1"]} for e in reversed(files)],
        "sessions": {"current": 1, "stale": 1, "unknown": 0}}
    assert [v["sha1"] for v in info["versions"]] == [sha1("rules v2"), sha1("rules v1")]
    assert ctl.board()["harness_sha"] == sha1("rules v2")
