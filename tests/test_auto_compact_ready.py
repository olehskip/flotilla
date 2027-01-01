"""GET /board: each current session's auto_compact_ready (docs/api.md, GET /board).

The value is whether the connected runner can compact by itself: true when its subscribe reply says
stop_for_compact, false when a connected runner does not say so (an older runner), and null without a connected
runner (a stopped session, or a board at an earlier time with ?at=).
"""

import json
import socket

from conftest import needs_screen
from ctl_fixtures import events_of, post, start
from sdk_fixtures import runner_sock, sdk, sdk_new  # noqa: F401  (sdk is the fixture)
from test_background_tool import RunnerProxy

pytestmark = needs_screen
LONG_STOP = 60


class OlderRunner(RunnerProxy):
    """A RunnerProxy whose runner does not report stop_for_compact in its subscribe reply (a runner from before the
    feature): the key is removed from that reply on its way to serve. `stripped` counts the replies changed."""

    def __init__(self, *args, **kw):
        self.stripped = 0
        super().__init__(*args, **kw)

    def _pump(self, src, dst, lock):
        buf = b""
        while True:
            try:
                chunk = src.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = None
                if isinstance(msg, dict) and msg.get("type") == "reply" and msg.get("op") == "subscribe":
                    if msg.pop("stop_for_compact", None) is not None:
                        self.stripped += 1
                        line = json.dumps(msg).encode()
                with lock:
                    try:
                        dst.sendall(line + b"\n")
                    except OSError:
                        return
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def auto_compact_ready(f, name):
    """The auto_compact_ready of the session's row on GET /api/board."""
    return f.board()["sessions"][name]["auto_compact_ready"]


def test_connected_runner_that_reports_stop_for_compact_is_true(sdk):
    """D1: a session whose runner's subscribe reply has stop_for_compact has auto_compact_ready true on /board."""
    start(sdk)
    n, _ = sdk_new(sdk)
    s = sdk.wait_session(n, {"running": True, "auto_compact_ready": True}, timeout=20)
    assert (s["running"], s["auto_compact_ready"]) == (True, True), s
    assert auto_compact_ready(sdk, n) is True


def test_connected_older_runner_that_does_not_report_stop_for_compact_is_false(sdk):
    """D2: a connected runner whose subscribe reply lacks stop_for_compact (an older runner) gives false, not null."""
    start(sdk)
    n, sid = sdk_new(sdk)
    # Put the older-runner proxy in front of the runner's socket and restart serve, so it links through the proxy.
    assert sdk.stop_server() == 0
    path = runner_sock(sdk, sid)
    real = path.with_name(f"{sid}-real.sock")
    path.rename(real)
    proxy = OlderRunner(path, real)
    start(sdk)
    try:
        s = sdk.wait_session(n, {"running": True, "auto_compact_ready": False}, timeout=20)
        assert (s["running"], s["auto_compact_ready"]) == (True, False), s
        assert auto_compact_ready(sdk, n) is False
        assert proxy.stripped >= 1, "the proxy never saw a subscribe reply to change"
    finally:
        proxy.close()


def test_stopped_session_has_null_auto_compact_ready(sdk):
    """D3: a stopped session has no connected runner, so its auto_compact_ready on /board is null."""
    start(sdk)
    n, _ = sdk_new(sdk)
    assert sdk.wait_session(n, {"auto_compact_ready": True}, timeout=20)["auto_compact_ready"] is True
    assert post(sdk, f"/api/sessions/{n}/stop", timeout=LONG_STOP)[0] == 200
    s = sdk.wait_session(n, {"running": False}, timeout=20)
    assert (s["running"], s["auto_compact_ready"]) == (False, None), s
    assert auto_compact_ready(sdk, n) is None
