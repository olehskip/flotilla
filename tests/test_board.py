"""The board as sessions change (D9, D13-D19)."""

import hashlib
import time

from conftest import POLL_SECONDS, needs_screen

pytestmark = needs_screen


def sha1(text):
    return hashlib.sha1(text.encode()).hexdigest()


def new_claude(flotilla, n=None):
    n = n or flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    return n, flotilla.wait_fake(f"flotilla_{n}")


def test_board_shows_new_claude_session(flotilla):
    """D9: after flotilla new, the board shows the session with all listed fields within 5 s."""
    flotilla.start_server()
    n = flotilla.name()
    r = flotilla.cli("new", n, "--prompt", "say hi")
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}")
    expected = {"agent": "claude", "dir": str(flotilla.home / "sessions" / n),
                "running": True, "status": "idle", "session_id": fake["session_id"], "kind": "sdk",
                "driver": "claude"}
    s = flotilla.wait_session(n, {**expected, "harness": {"state": "current", "behind": 0, "since": None,
                                                       "loaded": fake["loaded_ts"]}})
    assert s is not None
    assert {k: s.get(k) for k in expected} == expected
    assert s.get("screen") is None
    assert s["harness"]["state"] == "current"
    assert not {"at_shell", "attached", "attach"} & set(s), s


def test_board_started_is_session_new_ts(flotilla):
    """D9 (Interface): started is the ts of the session's session_new event."""
    flotilla.start_server()
    n, _ = new_claude(flotilla)
    s = flotilla.wait_session(n, {"running": True})
    assert s["started"] == [e["ts"] for e in flotilla.session_news() if e["name"] == n][-1]


def test_agent_exit_stops_the_session(flotilla):
    """D14 (SDK only): when Claude exits by itself, the runner and its screen end: running false, status unknown,
    session_id and dir kept for flotilla resume."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    flotilla.wait_session(n, {"running": True, "status": "idle"})
    flotilla.fake_exit(f"flotilla_{n}")
    expected = {"running": False, "status": "unknown", "session_id": fake["session_id"],
                "dir": str(flotilla.home / "sessions" / n)}
    s = flotilla.wait_session(n, expected)
    assert {k: s.get(k) for k in expected} == expected


def test_killed_runner_stays_on_board_and_name_reusable_by_new(flotilla):
    """D14 / D5: a killed runner gives running false, stays on the board, and flotilla new may reuse the name."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    flotilla.wait_session(n, {"running": True})
    flotilla.kill_runner(n)
    s = flotilla.wait_session(n, {"running": False})
    assert s is not None and s["running"] is False
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    flotilla.wait_fake(f"flotilla_{n}", not_pid=fake["pid"])
    s = flotilla.wait_session(n, {"running": True})
    assert s["running"] is True


def test_harness_rewrite_makes_session_stale(flotilla):
    """D16: rewriting the harness file makes the session stale, behind 1, since the new harness_file ts."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    flotilla.wait_session(n, {"harness": {"state": "current", "behind": 0, "since": None, "loaded": fake["loaded_ts"]}})
    flotilla.harness.write_text("rules v2\n")
    b = flotilla.wait_board(lambda b: b["sessions"].get(n, {}).get("harness", {}).get("state") == "stale")
    since = [e["ts"] for e in flotilla.events() if e.get("type") == "harness_file" and e.get("sha1") == sha1("rules v2")]
    assert len(since) == 1
    assert b["sessions"][n]["harness"] == {"state": "stale", "behind": 1, "since": since[0],
                                           "loaded": fake["loaded_ts"]}
    assert b["harness_sha"] == sha1("rules v2")


def session_diff(a: dict, b: dict) -> dict:
    """The fields that differ between two boards' sessions, as {name: {field: (a, b)}}."""
    out = {}
    for name in sorted(set(a) | set(b)):
        sa, sb = a.get(name) or {}, b.get(name) or {}
        fields = {f: (sa.get(f), sb.get(f)) for f in sorted(set(sa) | set(sb)) if sa.get(f) != sb.get(f)}
        if fields or (name in a) != (name in b):
            out[name] = fields or {"(present)": (name in a, name in b)}
    return out


def test_restart_rebuilds_board_from_log(flotilla):
    """D19: flotilla serve restarted over its log (state/flotilla.db since round2 S1) shows the same sessions as before."""
    flotilla.start_server()
    n, _ = new_claude(flotilla)
    t, _ = new_claude(flotilla)
    gone, _ = new_claude(flotilla)
    flotilla.wait_session(n, {"running": True, "status": "idle"})
    flotilla.wait_session(t, {"running": True, "status": "idle"})
    flotilla.kill_runner(gone)

    def reported(s):
        """The late fields are filled: the runner has reported to serve (not the idle-start values)."""
        return s.get("context") is not None and s.get("auto_compact_ready") is not None \
            and (s.get("flotilla_code") or {}).get("state") != "unknown" \
            and (s.get("flotilla_code") or {}).get("runner_commit") is not None
    b = flotilla.wait_board(lambda b: all(reported(b["sessions"].get(s, {})) for s in (n, t)))
    assert all(reported(b["sessions"].get(s, {})) for s in (n, t)), \
        f"the runners never reported: { {s: b['sessions'].get(s) for s in (n, t)} }"

    def settled(s):
        """gone is stopped and nothing of it comes from its dying runner any more."""
        return s.get("running") is False and s.get("status") == "unknown" \
            and s.get("context") is None and s.get("auto_compact_ready") is None
    b = flotilla.wait_board(lambda b: settled(b["sessions"].get(gone, {})))
    g = b["sessions"].get(gone, {})
    assert settled(g), "gone never settled: " + repr(
        {f: g.get(f) for f in ("running", "status", "context", "auto_compact_ready")})
    def strip_idle_timers(sessions: dict) -> dict:
        out = {}
        for name, row in sessions.items():
            copy = dict(row)
            for key in ("auto_hibernate_status", "auto_reload_status", "cold_cache_status", "cache_warmth"):
                if isinstance(copy.get(key), dict):
                    copy[key] = {k: v for k, v in copy[key].items() if k != "idle_seconds"}
            if isinstance(copy.get("cache_warmth"), dict):
                copy["cache_warmth"].pop("remaining_seconds", None)
            out[name] = copy
        return out

    # a late update (e.g. the dying runner's "claude ended" error) must land before the snapshot: take it only when two
    # boards, more than two polls apart, are equal (ignoring live idle_seconds counters)
    prev, end = strip_idle_timers(b["sessions"]), time.monotonic() + 20
    while True:
        time.sleep(2.5 * POLL_SECONDS)
        before = strip_idle_timers(flotilla.board()["sessions"])
        if before == prev:
            break
        assert time.monotonic() < end, f"the board never settled; last change: {session_diff(prev, before)}"
        prev = before
    assert flotilla.stop_server() == 0
    flotilla.start_server(password=False)
    first = flotilla.board()["sessions"]
    assert set(first) == {n, t, gone}
    keys = ("agent", "started", "kind")
    assert {k: {f: v.get(f) for f in keys} for k, v in first.items()} == \
           {k: {f: v.get(f) for f in keys} for k, v in before.items()}
    after = strip_idle_timers(flotilla.wait_board(lambda b: strip_idle_timers(b["sessions"]) == before)["sessions"])
    assert after == before, f"the restarted board differs (before, after): {session_diff(before, after)}"
