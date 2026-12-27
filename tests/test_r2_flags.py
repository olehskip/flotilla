"""specs/flotilla-round2.md F1 (POST /api/sessions/<name>/flags) and F2 (board flags)."""

import threading
import time
import uuid

import pytest
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, events_of, new_idle, post, start, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import minutes_ago, seed_events, shift
from test_review_fixes import slow_exit

pytestmark = needs_screen

FLAG_RULE = "flag must match [a-z0-9][a-z0-9_-]{0,23}"
LONG = 200


def flags_of(flotilla, n):
    return flotilla.board()["sessions"][n].get("flags", "missing")


def wait_flags(flotilla, n, want, timeout=5.0):
    s = flotilla.wait_session(n, {"flags": want}, timeout)
    return (s or {}).get("flags", "missing")


def seed_idle(inproc):
    """Seed one idle session and start an in-process server; return its name."""
    n = inproc.name()
    seed_events(inproc, [session_new(minutes_ago(5), n)])
    inproc.start_server()
    return n


# ---- F1

def test_set_flags_replies_deduplicated_in_given_order(inproc):
    """F1: POST flags ["review", "blocked", "review", "p1"] replies 200 {"flags": ["review", "blocked", "p1"]}."""
    n = seed_idle(inproc)
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": ["review", "blocked", "review", "p1"]}) == (
        200, {"flags": ["review", "blocked", "p1"]})


def test_set_flags_logs_session_flags(inproc):
    """F1: setting flags logs {"type": "session_flags", "name", "flags"} with the deduplicated list."""
    n = seed_idle(inproc)
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": ["b", "a", "b"]})[0] == 200
    assert [strip_ts(e) for e in events_of(inproc, "session_flags")] == [
        {"type": "session_flags", "name": n, "flags": ["b", "a"]}]


def test_flag_boundaries_accepted(inproc):
    """F1: a 24-character flag, a flag with _ and -, a flag starting with a digit, and 8 flags are accepted."""
    n = seed_idle(inproc)
    flags = ["a" * 24, "a_b-1", "9x", "f4", "f5", "f6", "f7", "f8"]
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": flags}) == (200, {"flags": flags})


def test_bad_flags_refused(inproc):
    """F1: each flag outside [a-z0-9][a-z0-9_-]{0,23} gives 409 {"detail": <the flag rule>}; flags stay as they were
    and nothing is logged."""
    n = seed_idle(inproc)
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": ["keep"]})[0] == 200
    bad = ["Review", "_x", "-x", "", "a" * 25, "a b", "ünï"]
    got = {b: post(inproc, f"/api/sessions/{n}/flags", {"flags": ["ok", b]}) for b in bad}
    assert got == {b: (409, {"detail": FLAG_RULE}) for b in bad}
    assert flags_of(inproc, n) == ["keep"]
    assert len(events_of(inproc, "session_flags")) == 1


def test_more_than_8_flags_refused(inproc):
    """F1: 9 distinct flags give 409 {"detail": "at most 8 flags"}; nothing is set or logged."""
    n = seed_idle(inproc)
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": [f"f{i}" for i in range(9)]}) == (
        409, {"detail": "at most 8 flags"})
    assert flags_of(inproc, n) == []
    assert events_of(inproc, "session_flags") == []


def test_flags_unknown_session_like_rename(inproc):
    """F1: an unknown session gets the same reply as rename gives for an unknown session."""
    inproc.start_server()
    rename = post(inproc, "/api/sessions/nosuch/rename", {"name": "x1"})
    assert rename == (404, {"detail": "unknown session nosuch"})
    assert post(inproc, "/api/sessions/nosuch/flags", {"flags": ["a"]}) == rename


def test_empty_list_clears_flags(inproc):
    """F1: [] clears the flags: reply {"flags": []}, the board shows []."""
    n = seed_idle(inproc)
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": ["x"]}) == (200, {"flags": ["x"]})
    assert flags_of(inproc, n) == ["x"]
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": []}) == (200, {"flags": []})
    assert flags_of(inproc, n) == []


def test_flags_allowed_during_reload(ctl):
    """F1: while a reload of the session runs, setting its flags answers 200."""
    slow_exit(ctl)
    start(ctl)
    n, _ = new_idle(ctl)
    result = {}
    t = threading.Thread(target=lambda: result.update(r=post(ctl, f"/api/sessions/{n}/reload", timeout=LONG)))
    t.start()
    assert wait_for(lambda: [e for e in events_of(ctl, "reload") if e.get("step") == "started"], 5, 0.05)
    got = post(ctl, f"/api/sessions/{n}/flags", {"flags": ["reloading"]})
    during = [e["step"] for e in events_of(ctl, "reload")]
    t.join()
    assert (got, during) == ((200, {"flags": ["reloading"]}), ["started"])


def test_flags_allowed_during_stop(ctl):
    """F1: while a stop of the session is under way, setting its flags answers 200."""
    slow_exit(ctl)
    start(ctl)
    n, _ = new_idle(ctl)
    result = {}
    t = threading.Thread(target=lambda: result.update(r=post(ctl, f"/api/sessions/{n}/stop", timeout=LONG)))
    t.start()
    time.sleep(0.5)
    got = post(ctl, f"/api/sessions/{n}/flags", {"flags": ["stopping"]})
    t.join()
    assert (got, result["r"]) == ((200, {"flags": ["stopping"]}), (200, {"message": f"stopping {n}"}))


def test_flags_allowed_for_session_without_screen(ctl):
    """F1: a session whose screen ended can have its flags set."""
    start(ctl)
    n, _ = new_idle(ctl)
    ctl.kill_runner(n)
    ctl.wait_session(n, {"running": False})
    assert post(ctl, f"/api/sessions/{n}/flags", {"flags": ["done"]}) == (200, {"flags": ["done"]})
    assert wait_flags(ctl, n, ["done"]) == ["done"]


# ---- F2

def test_board_flags_default_empty_then_set(inproc):
    """F2: a new session has "flags": [] on the board; after a set, the board shows the set list."""
    n = seed_idle(inproc)
    assert flags_of(inproc, n) == []
    assert post(inproc, f"/api/sessions/{n}/flags", {"flags": ["p1", "review"]})[0] == 200
    assert flags_of(inproc, n) == ["p1", "review"]


def test_rename_keeps_flags(ctl):
    """F2: a rename keeps the flags under the new name."""
    start(ctl)
    old, _ = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{old}/flags", {"flags": ["keep", "me"]})[0] == 200
    new_name = ctl.name()
    assert cli(ctl, "rename", old, new_name).returncode == 0
    b = ctl.wait_board(lambda b: new_name in b["sessions"])
    assert (old in b["sessions"], b["sessions"].get(new_name, {}).get("flags")) == (False, ["keep", "me"])


def test_forget_drops_flags_and_reused_name_starts_empty(ctl):
    """F2: a forget drops the flags; a new session reusing the forgotten name starts with []."""
    start(ctl)
    n, first = new_idle(ctl)
    assert post(ctl, f"/api/sessions/{n}/flags", {"flags": ["old"]})[0] == 200
    ctl.kill_runner(n)
    ctl.wait_session(n, {"running": False})
    assert post(ctl, f"/api/sessions/{n}/forget")[0] == 200
    ctl.wait_board(lambda b: n not in b["sessions"])
    r = cli(ctl, "new", n)
    assert r.returncode == 0, r.stderr
    ctl.wait_fake(f"flotilla_{n}", not_pid=first["pid"])
    s = ctl.wait_session(n, {"running": True})
    assert s.get("flags") == [], s


def session_new(ts, name):
    return {"ts": ts, "type": "session_new", "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}
