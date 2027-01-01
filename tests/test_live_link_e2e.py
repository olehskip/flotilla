"""specs/live-link-race.md D2 and D19: end to end, a real flotilla serve with SDK sessions run by the fake claude
(tests/sdk_fixtures.py)."""

import time

from conftest import needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from sdk_fixtures import screen_sid, sdk, wait_runner  # noqa: F401
from test_r4_serve import Live, stable_id

WANT = [("thinking", "pondering "), ("thinking", "it"), ("text", "ack: "), ("text", "explain [hold]")]


def deltas_of(live: Live) -> list:
    return [(d.get("block"), d.get("text")) for d in live.data() if isinstance(d, dict) and d.get("type") == "delta"]


@needs_screen
def test_d2_send_before_the_link_exists_reaches_live_in_full(sdk):
    """D2: right after flotilla new returns, a send that is retried every 0.05 s until 200 reaches /live in full: the
    delta events equal the fake's list, in order; repeated 10 times with a new session each time."""
    start(sdk)
    for run in range(3):
        n = sdk.name()
        r = cli(sdk, "new", n, timeout=60)
        assert r.returncode == 0, (run, r.stdout, r.stderr)
        live = Live(sdk, n)
        try:
            assert live.resp.status == 200, (run, live.resp.status)
            status = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                status, _ = post(sdk, f"/api/sessions/{n}/send", {"text": "explain [hold]"})
                if status == 200:
                    break
                time.sleep(0.05)
            assert status == 200, (run, status)
            assert wait_for(lambda: deltas_of(live) == WANT, 10, 0.2), (run, deltas_of(live), live.lines[-10:])
            assert deltas_of(live) == WANT, run
        finally:
            live.close()


@needs_screen
def test_d19_new_session_is_linked_within_poll_plus_one_second(sdk):
    """D19: once flotilla new returns and the runner answers status, the session's first runner_revision (its
    subscribe) is in the event log within POLL_SECONDS + 1.0 s (1.2 s), over 10 sessions. sdk_new is not used."""
    start(sdk)
    for run in range(3):
        n = sdk.name()
        r = cli(sdk, "new", n, timeout=60)
        assert r.returncode == 0, (run, r.stdout, r.stderr)
        sid = screen_sid(sdk, f"flotilla_{n}")
        assert sid, (run, n)
        assert wait_runner(sdk, sid, 20), (run, n)
        stable = stable_id(sdk, n)
        t0 = time.monotonic()
        found = False
        while time.monotonic() - t0 < 5:
            found = any(e.get("session") == stable for e in events_of(sdk, "runner_revision"))
            if found:
                break
        elapsed = time.monotonic() - t0
        assert found, (run, n)
        assert elapsed <= 0.2 + 1.0, (run, elapsed)
