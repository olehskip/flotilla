"""flotilla forget <name> --yes (docs/api.md, CLI table): removes a stopped session from the board, as the page's
Forget does (control.forget). Refused without --yes (rerun with --yes), inside a session (FLOTILLA_NAME set: only the
user runs flotilla forget), and while the session runs or is busy (the page's Forget refusals). Over serve's socket it
is the op {"op": "forget", "name": ...}."""

import json

from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import cli, events_of, held_turn, new_idle, post, start, strip_ts
from test_serve_socket_requests import ask

pytestmark = [needs_screen, warm_serve]


def stopped(flotilla):
    """A session started with flotilla new and stopped from the page (not running, its screen ended); return its
    name."""
    n, _ = new_idle(flotilla)
    assert post(flotilla, f"/api/sessions/{n}/stop")[0] == 200
    s = flotilla.wait_session(n, {"running": False}, timeout=20)
    assert s and s["running"] is False, s
    assert wait_for(lambda: flotilla.runner_pid(n) is None, 20, 0.2)
    return n


def page_refusal(flotilla, n):
    """The page's Forget refusal for n: POST forget must answer 409; return its detail."""
    status, body = post(flotilla, f"/api/sessions/{n}/forget")
    assert status == 409, (status, body)
    return body["detail"]


# ---- success

def test_forget_yes_removes_stopped_session_from_board(flotilla):
    """forget: flotilla forget <n> --yes on a stopped session exits 0 and the board no longer lists it."""
    start(flotilla)
    n = stopped(flotilla)
    r = cli(flotilla, "forget", n, "--yes")
    assert r.returncode == 0, r.stderr
    b = flotilla.wait_board(lambda b: n not in b["sessions"])
    assert n not in b["sessions"]


def test_forget_yes_logs_session_forget_as_page_does(flotilla):
    """forget: as the page's Forget, the CLI forget logs exactly one {"type": "session_forget", "name": n}."""
    start(flotilla)
    n = stopped(flotilla)
    assert cli(flotilla, "forget", n, "--yes").returncode == 0
    assert [strip_ts(e) for e in events_of(flotilla, "session_forget")] == [{"type": "session_forget", "name": n}]


def test_forget_keeps_other_sessions(flotilla):
    """forget: only the named session leaves the board; another stopped session stays."""
    start(flotilla)
    n = stopped(flotilla)
    other = stopped(flotilla)
    assert cli(flotilla, "forget", n, "--yes").returncode == 0
    b = flotilla.wait_board(lambda b: n not in b["sessions"])
    assert (n in b["sessions"], other in b["sessions"]) == (False, True)


# ---- refusals

def test_forget_without_yes_is_refused(flotilla):
    """forget refusal: without --yes it exits non-zero, says to rerun with --yes, and the session stays."""
    start(flotilla)
    n = stopped(flotilla)
    r = cli(flotilla, "forget", n)
    assert r.returncode != 0, r.stdout
    assert "rerun with --yes" in r.stderr, r.stderr
    assert n in flotilla.board()["sessions"]
    assert events_of(flotilla, "session_forget") == []


def test_forget_inside_a_session_is_refused(flotilla):
    """forget refusal: with FLOTILLA_NAME set (inside a session), --yes is refused with "only the user runs flotilla
    forget", exit non-zero, and the session stays."""
    start(flotilla)
    n = stopped(flotilla)
    r = cli(flotilla, "forget", n, "--yes", FLOTILLA_NAME="w1")
    assert r.returncode != 0, r.stdout
    assert "only the user runs flotilla forget" in r.stderr, r.stderr
    assert n in flotilla.board()["sessions"]
    assert events_of(flotilla, "session_forget") == []


def test_forget_running_session_is_refused_as_page(flotilla):
    """forget refusal: on a running idle session the CLI is refused (exit non-zero) with the page's Forget refusal,
    and the session stays."""
    start(flotilla)
    n, _ = new_idle(flotilla)
    detail = page_refusal(flotilla, n)
    r = cli(flotilla, "forget", n, "--yes")
    assert r.returncode != 0, r.stdout
    assert detail in r.stderr, r.stderr
    assert n in flotilla.board()["sessions"]
    assert events_of(flotilla, "session_forget") == []


def test_forget_busy_session_is_refused_as_page(flotilla):
    """forget refusal: on a busy session the CLI is refused (exit non-zero) with the page's Forget refusal, and the
    session stays."""
    start(flotilla)
    n, _ = new_idle(flotilla)
    held_turn(flotilla, n)
    detail = page_refusal(flotilla, n)
    r = cli(flotilla, "forget", n, "--yes")
    assert r.returncode != 0, r.stdout
    assert detail in r.stderr, r.stderr
    assert n in flotilla.board()["sessions"]
    assert events_of(flotilla, "session_forget") == []


# ---- the socket op

def test_socket_forget_op_removes_stopped_session(flotilla):
    """socket op: {"op": "forget", "name": n} on a stopped session answers code 0 and removes it from the board."""
    start(flotilla)
    n = stopped(flotilla)
    reply = ask(flotilla, json.dumps({"op": "forget", "name": n}).encode(), timeout=30)
    assert isinstance(reply, dict) and reply.get("code") == 0, reply
    b = flotilla.wait_board(lambda b: n not in b["sessions"])
    assert n not in b["sessions"]
    assert [strip_ts(e) for e in events_of(flotilla, "session_forget")] == [{"type": "session_forget", "name": n}]


def test_socket_forget_op_refuses_running_session(flotilla):
    """socket op: {"op": "forget", "name": n} on a running session answers a non-zero code with the page's refusal in
    its message; the session stays."""
    start(flotilla)
    n, _ = new_idle(flotilla)
    detail = page_refusal(flotilla, n)
    reply = ask(flotilla, json.dumps({"op": "forget", "name": n}).encode(), timeout=30)
    assert isinstance(reply, dict) and reply.get("code") not in (0, None), reply
    assert detail in reply.get("message", ""), reply
    assert n in flotilla.board()["sessions"]
    assert events_of(flotilla, "session_forget") == []
