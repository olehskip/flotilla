"""specs/flotilla-round3.md U1 (POST /api/sessions/<n>/summary) and U2 (board summary).

Most sessions are seeded into the log before flotilla serve starts (no screens), each with its stable id.
"""

import threading
import time
import uuid

from conftest import needs_screen, warm_serve
from ctl_fixtures import new_idle, post, start, strip_ts
from night_helpers import events_of, minutes_ago, seed_events, shift
from test_review_fixes import slow_exit

pytestmark = [needs_screen, warm_serve]

TOO_LONG = "summary must be at most 2000 characters"


def session_new(ts, name, sid):
    return {"ts": ts, "type": "session_new", "id": sid, "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def seeded(flotilla, extra=()):
    """Seed two sessions (and extra events after them), start flotilla serve; return [(name, id)], the start ts."""
    t = minutes_ago(10)
    sessions = [(flotilla.name(), uuid.uuid4().hex) for _ in range(2)]
    seed_events(flotilla, [session_new(shift(t, i * 0.1), n, sid) for i, (n, sid) in enumerate(sessions)]
                + [e(t, sessions) for e in extra])
    flotilla.start_server()
    return sessions, t


def summary_of(flotilla, n, query=""):
    return flotilla.get_json(f"/api/board{query}")["sessions"][n].get("summary", "missing")


def set_summary(flotilla, n, text):
    return post(flotilla, f"/api/sessions/{n}/summary", {"text": text})


# ---- U1

def test_set_summary_replies_logs_and_shows(flotilla):
    """U1/U2: POST summary replies 200 {"summary": <text>}, logs {"type": "session_summary", "session": <session id>,
    "text"}, and the board shows it; a multi-line text is kept."""
    [(a, aid), _], _ = seeded(flotilla)
    text = "Owns the parser and the lexer.\n\nAsk before touching `grammar.py`."
    assert set_summary(flotilla, a, text) == (200, {"summary": text})
    assert [strip_ts(e) for e in events_of(flotilla, "session_summary")] == [
        {"type": "session_summary", "session": aid, "text": text}]
    assert summary_of(flotilla, a) == text


def test_summary_length_limit(flotilla):
    """U1: 2000 characters are accepted; 2001 give 409 summary must be at most 2000 characters, nothing logged or
    changed."""
    [(a, _), _], _ = seeded(flotilla)
    assert set_summary(flotilla, a, "x" * 2000) == (200, {"summary": "x" * 2000})
    assert set_summary(flotilla, a, "y" * 2001) == (409, {"detail": TOO_LONG})
    assert summary_of(flotilla, a) == "x" * 2000
    assert len(events_of(flotilla, "session_summary")) == 1


def test_length_counts_after_trimming(flotilla):
    """U1: the limit applies after trimming: 2000 characters with surrounding spaces and newlines are accepted."""
    [(a, _), _], _ = seeded(flotilla)
    status, body = set_summary(flotilla, a, "  \n" + "z" * 2000 + "\n  ")
    assert (status, body.get("summary", "").strip()) == (200, "z" * 2000), body


def test_empty_text_clears_summary(flotilla):
    """U1: an empty text, or one that is empty after trimming, clears the summary: reply {"summary": ""}, board ""."""
    [(a, aid), (b, _)], _ = seeded(flotilla)
    assert set_summary(flotilla, a, "something")[0] == 200
    assert set_summary(flotilla, a, "") == (200, {"summary": ""})
    assert summary_of(flotilla, a) == ""
    assert [strip_ts(e) for e in events_of(flotilla, "session_summary")][-1] == {
        "type": "session_summary", "session": aid, "text": ""}
    assert set_summary(flotilla, b, "something")[0] == 200
    assert set_summary(flotilla, b, "  \n\t ") == (200, {"summary": ""})
    assert summary_of(flotilla, b) == ""


def test_summary_unknown_session_404(flotilla):
    """U1: an unknown session gives 404, and nothing is logged."""
    seeded(flotilla)
    assert set_summary(flotilla, "nosuch", "x")[0] == 404
    assert events_of(flotilla, "session_summary") == []


def test_summary_allowed_on_running_and_stopping_sessions(ctl):
    """U1: the summary can be set in any session state: running and idle, while a stop is under way, and with no
    screen left."""
    slow_exit(ctl)
    start(ctl)
    n, _ = new_idle(ctl)
    assert set_summary(ctl, n, "running") == (200, {"summary": "running"})
    result = {}
    t = threading.Thread(target=lambda: result.update(r=post(ctl, f"/api/sessions/{n}/stop", timeout=60)))
    t.start()
    time.sleep(0.5)
    assert set_summary(ctl, n, "stopping") == (200, {"summary": "stopping"})
    t.join()
    assert result["r"] == (200, {"message": f"stopping {n}"})
    ctl.kill_runner(n)
    ctl.wait_session(n, {"running": False}, timeout=15)
    assert set_summary(ctl, n, "gone") == (200, {"summary": "gone"})
    assert ctl.wait_session(n, {"summary": "gone"})["summary"] == "gone"


# ---- U2

def test_summary_defaults_to_empty_string(flotilla):
    """U2: a session without a summary has "summary": "" on the board."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    assert (summary_of(flotilla, a), summary_of(flotilla, b)) == ("", "")


def test_new_session_summary_empty(ctl):
    """U2: a session started with flotilla new has "summary": ""."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert ctl.board()["sessions"][n].get("summary", "missing") == ""


def test_rename_keeps_summary(flotilla):
    """U2: a rename keeps the summary under the new name, and a summary set after the rename sticks too."""
    [(a, _), _], _ = seeded(flotilla)
    assert set_summary(flotilla, a, "parser owner")[0] == 200
    new_name = flotilla.name()
    assert post(flotilla, f"/api/sessions/{a}/rename", {"name": new_name})[0] == 200
    assert summary_of(flotilla, new_name) == "parser owner"
    assert set_summary(flotilla, new_name, "parser and lexer owner")[0] == 200
    assert summary_of(flotilla, new_name) == "parser and lexer owner"


def test_forget_drops_summary_and_reused_name_starts_empty(flotilla):
    """U2: a forget drops the summary; a new session reusing the name has ""."""
    [(a, _), _], _ = seeded(flotilla)
    assert set_summary(flotilla, a, "old duty")[0] == 200
    assert post(flotilla, f"/api/sessions/{a}/forget")[0] == 200
    r = flotilla.cli("new", a)
    assert r.returncode == 0, r.stderr
    s = flotilla.wait_session(a, {"running": True})
    assert s.get("summary", "missing") == "", s
