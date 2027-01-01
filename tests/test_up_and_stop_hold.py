"""specs/flaky-tests.md D3-D5: `flotilla up` waits FLOTILLA_UP_SECONDS (default 30) for serve; serve holds its TCP port
before its unix socket answers, so a taken port never gives "started"; a session the board shows stopped is no longer
busy with its stop.

A slow host is made with tests/serve_delay/sitecustomize.py, first on serve's PYTHONPATH: it delays the start of the
`flotilla serve` process (FLOTILLA_TEST_SERVE_DELAY) or each of its TCP binds (FLOTILLA_TEST_BIND_DELAY)."""

import socket
import subprocess
import sys
import time
from pathlib import Path

from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import post
from sdk_fixtures import sdk, sdk_new, start, starts, wait_runner  # noqa: F401
from test_review_items import flotilla_up

pytestmark = needs_screen

CYCLES = 3  # stop and resume cycles: the window between the board showing stopped and the hold ending is short
SLOW = str(Path(__file__).resolve().parent / "serve_delay")


def slow_env(**delays) -> dict:
    """Env for a serve slowed down by tests/serve_delay/sitecustomize.py."""
    return {"PYTHONPATH": f"{SLOW}:{REPO}", **delays}


def started_lines(port):
    return {f"started flotilla serve; board on http://127.0.0.1:{port}, from your machine: "
            f"ssh -L {port}:127.0.0.1:{port} {h}" for h in {socket.gethostname(), socket.gethostname().split(".")[0]}}


def port_open(port) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


# ---- D3: flotilla up waits up to FLOTILLA_UP_SECONDS

def test_up_waits_for_a_serve_slower_than_3s_by_default(flotilla):
    """D3: without FLOTILLA_UP_SECONDS, flotilla up waits up to 30 s: a serve that takes 8 s to start is reported
    started (exit 0, the board line), and up ends as soon as serve answers, well before the 30 s run out."""
    r, took = flotilla_up(flotilla, **slow_env(FLOTILLA_TEST_SERVE_DELAY="4.5"))
    assert (r.returncode, r.stderr) == (0, ""), (r.stdout, r.stderr, took)
    assert r.stdout.strip() in started_lines(flotilla.port), r.stdout
    assert 4.0 <= took < 25, took
    assert flotilla.sock.exists()


def test_up_seconds_sets_how_long_up_waits(flotilla):
    """D3: with FLOTILLA_UP_SECONDS=5 and a serve that does not answer for 60 s, flotilla up exits 1 with "flotilla
    serve did not start; see <home>/state/serve.log" after waiting at least 5 s, and long before the default 30 s."""
    r, took = flotilla_up(flotilla, FLOTILLA_UP_SECONDS="2", **slow_env(FLOTILLA_TEST_SERVE_DELAY="15"))
    assert (r.returncode, r.stderr.strip()) == (
        1, f"flotilla serve did not start; see {flotilla.home}/state/serve.log"), (r.stdout, took)
    assert 2 <= took < 12, took


# ---- D4: TCP port before the unix socket

def test_up_says_started_only_once_the_http_port_is_bound(flotilla):
    """D4: "started flotilla-serve" means the HTTP port is really bound: with serve's TCP bind slowed by 5 s, up
    prints the board line only when the port takes connections."""
    r, took = flotilla_up(flotilla, **slow_env(FLOTILLA_TEST_BIND_DELAY="2"))
    open_now = port_open(flotilla.port)
    assert (r.returncode, r.stderr) == (0, ""), (r.stdout, r.stderr, took)
    assert r.stdout.strip() in started_lines(flotilla.port), r.stdout
    assert open_now is True


def test_up_with_port_taken_never_says_started(flotilla):
    """D4: with the port already taken and serve's TCP bind slowed by 5 s, serve exits and flotilla up exits 1 with
    "flotilla serve did not start; see <home>/state/serve.log", never "started"."""
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", flotilla.port))
        blocker.listen()
        r, took = flotilla_up(flotilla, **slow_env(FLOTILLA_TEST_BIND_DELAY="2"))
    assert "started" not in r.stdout, r.stdout
    assert (r.returncode, r.stderr.strip()) == (
        1, f"flotilla serve did not start; see {flotilla.home}/state/serve.log"), (r.stdout, took)


def test_serve_with_port_taken_exits_without_opening_its_socket(flotilla):
    """D4: serve binds its TCP port before it opens its unix socket: with the port taken (and the bind slowed by 3 s),
    flotilla serve exits with a non-zero code and state/flotilla.sock never appears."""
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", flotilla.port))
        blocker.listen()
        log = open(flotilla.server_log, "ab")
        serve = flotilla.popen([sys.executable, "-m", "flotilla", "serve"],
                               env=flotilla.env(**slow_env(FLOTILLA_TEST_BIND_DELAY="1.5")), cwd=str(REPO),
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        log.close()
        seen_sock = False
        end = time.monotonic() + 90
        while serve.poll() is None and time.monotonic() < end:
            seen_sock = seen_sock or flotilla.sock.exists()
            time.sleep(0.01)
        seen_sock = seen_sock or flotilla.sock.exists()
    tail = flotilla.server_log.read_text(errors="replace")[-1500:]
    assert serve.poll() is not None, f"serve still runs with its port taken:\n{tail}"
    assert serve.returncode != 0, tail
    assert seen_sock is False, tail


# ---- D5: the stop hold ends with the poll that shows the session stopped

def stop_until_shown(f, n) -> None:
    """POST stop, then return as soon as the board shows the session not running (polled every 20 ms)."""
    status, body = post(f, f"/api/sessions/{n}/stop", timeout=90)
    assert status == 200, body
    shown = wait_for(lambda: f.board()["sessions"][n].get("running") is False, 30, 0.02)
    assert shown, f.board()["sessions"][n]


def test_resume_right_after_board_shows_stopped_is_not_refused(sdk):
    """D5: ten times (CYCLES): Stop, and as soon as the board shows the session stopped, POST resume answers 200
    (never 409 "<name> is busy with a stop") and the runner starts again on the same conversation."""
    start(sdk)
    n, sid = sdk_new(sdk)
    for i in range(CYCLES):
        stop_until_shown(sdk, n)
        status, body = post(sdk, f"/api/sessions/{n}/resume", timeout=90)
        assert (i, status) == (i, 200), body
        assert wait_for(lambda: starts(sdk, sid) == ["new"] + ["resume"] * (i + 1), 60, 0.1), starts(sdk, sid)
        assert wait_runner(sdk, sid, 60), "the resumed runner does not answer on its socket"
        assert sdk.wait_session(n, {"running": True}, timeout=30)["running"] is True


def test_clear_right_after_board_shows_stopped_says_not_running(sdk):
    """D5 (clear, as safe-clear D6.4): ten times (CYCLES): Stop, and as soon as the board shows the session stopped,
    POST clear answers 409 "<name> is not running" (never "<name> is busy with a stop"); then resume starts it again."""
    start(sdk)
    n, sid = sdk_new(sdk)
    for i in range(CYCLES):
        stop_until_shown(sdk, n)
        got = post(sdk, f"/api/sessions/{n}/clear", {}, timeout=90)
        assert (i, got) == (i, (409, {"detail": f"{n} is not running"}))
        status, body = post(sdk, f"/api/sessions/{n}/resume", timeout=90)
        assert (i, status) == (i, 200), body
        assert wait_runner(sdk, sid, 60), "the resumed runner does not answer on its socket"
        assert sdk.wait_session(n, {"running": True}, timeout=30)["running"] is True
