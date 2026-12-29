"""specs/switch-model-effort.md: switch the model and the effort of a running session, and keep the switch across
Reload, Stop/Resume and Safe compact.

A real flotilla serve runs real runners on the SDK fake (tests/sdk_fake.py), which writes the CLI args of each start to
argv.json and one line per start ("new" or "resume") to starts. The spec's `s1` is a Claude SDK session started with
--model opus --effort high; `g1` an Antigravity session on tests/acp_fake.py.
"""

from types import SimpleNamespace
import time

import pytest
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import events_of, held_turn, make_ctl_flotilla, now_ts, post, strip_ts
from night_helpers import shift
from sdk_fixtures import (
    controls,
    fake_argv,
    fake_op,
    install_sdk_fake,
    sdk,  # noqa: F401
    sdk_new,
    start,
    starts,
    wait_runner,
)
from test_r4_serve import value
from test_safe_clear import antigravity_session, cleared, make_w1, restore

from flotilla.drivers import DRIVERS
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import CAPABILITIES, Driver
from flotilla.drivers.claude import ClaudeDriver
from flotilla.infra.host import live_runner_pid
from flotilla.log import fold

pytestmark = needs_screen

LONG = 90
EFFORTS = ("low", "medium", "high", "xhigh", "max")


# ---- helpers

@pytest.fixture(scope="module")
def model_serve():
    """Reuse the serve for independent model/effort tests, with a new session per test."""
    f = make_ctl_flotilla()
    try:
        install_sdk_fake(f)
        start(f)
        yield f
    finally:
        f.cleanup()


@pytest.fixture
def model_sdk(model_serve):
    """Remove the test's sessions before handing the shared serve to the next case."""
    f = model_serve
    before = set(f.board()["sessions"])
    yield f
    cfg = SimpleNamespace(home=f.home, state=f.state)
    for name, row in f.board()["sessions"].items():
        if name in before:
            continue
        sid = row.get("session_id") or f._resolve_sid(name)
        if row["running"]:
            assert post(f, f"/api/sessions/{name}/stop", timeout=LONG)[0] == 200
            assert f.wait_session(name, {"running": False}, timeout=20)
        assert wait_for(
            lambda n=name, s=sid: f.runner_pid(n) is None
            and (s is None or live_runner_pid(cfg, s, allow_proc_scan=True) is None),
            20,
            0.05,
        )
        status, body = post(f, f"/api/sessions/{name}/forget")
        assert status == 200, body


def s1(f):
    """Start serve and the spec's s1: an idle Claude SDK session on opus, effort high; return (name, session id)."""
    if f.server is None:
        start(f)
    n, sid = sdk_new(f, "--model", "opus", "--effort", "high")
    assert (value(fake_argv(f, sid), "--model"), value(fake_argv(f, sid), "--effort")) == ("opus", "high")
    return n, sid


def session(f, n):
    return f.board()["sessions"][n]


def idle(f, n, sid):
    """Wait until n's runner answers and the board shows it running and idle."""
    assert wait_runner(f, sid), "the runner does not answer"
    s = f.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
    assert (s["running"], s["status"]) == (True, "idle"), s


def wait_starts(f, sid, want, timeout=30.0):
    assert wait_for(lambda: starts(f, sid) == want, timeout, 0.03), starts(f, sid)


def argv_model_effort(f, sid):
    argv = fake_argv(f, sid)
    return value(argv, "--model"), value(argv, "--effort")


def set_model(f, n, model):
    return post(f, f"/api/sessions/{n}/model", {"model": model}, timeout=LONG)


def set_effort(f, n, effort, **extra):
    return post(f, f"/api/sessions/{n}/effort", {"effort": effort, **extra}, timeout=LONG)


def reload(f, n, sid, want_starts):
    status, body = post(f, f"/api/sessions/{n}/reload", timeout=LONG)
    assert status == 200, body
    wait_starts(f, sid, want_starts)
    idle(f, n, sid)


def stop_resume(f, n, sid, want_starts):
    status, body = post(f, f"/api/sessions/{n}/stop", timeout=LONG)
    assert status == 200, body
    assert f.wait_session(n, {"running": False}, timeout=20)["running"] is False
    status, body = post(f, f"/api/sessions/{n}/resume", timeout=LONG)
    assert status == 200, body
    wait_starts(f, sid, want_starts)
    idle(f, n, sid)


def effort_events(f, n):
    return [strip_ts(e) for e in events_of(f, "session_effort") if e.get("name") == n]


def api_request(ts, model, effort, source="repl_main_thread"):
    """An api-request transcript record as Claude writes it (round 2 T1)."""
    return {"type": "api-request", "timestamp": ts, "querySource": source,
            "params": {"model": model, "output_config": {"effort": effort}}}


def append(f, sid, *records):
    fake_op(f, sid, {"op": "append", "records": list(records)})


# ---- D1: the model switch (exists)

def test_model_switch_reaches_the_client_logs_and_shows_at_once(model_sdk):
    """D1: POST /model {"model": "sonnet"} calls the client's set_model with sonnet, logs session_model, and the
    board's model is sonnet at once."""
    sdk = model_sdk
    n, sid = s1(sdk)
    status, body = set_model(sdk, n, "sonnet")
    assert status == 200, body
    assert wait_for(lambda: [c.get("model") for c in controls(sdk, sid, "set_model")] == ["sonnet"], 5, 0.1), \
        controls(sdk, sid, "set_model")
    assert [strip_ts(e) for e in events_of(sdk, "session_model") if e.get("name") == n] == [
        {"type": "session_model", "name": n, "model": "sonnet"}]
    assert sdk.wait_session(n, {"model": "sonnet"}, timeout=2)["model"] == "sonnet"


# ---- D2: the model switch holds across Reload

def test_model_switch_holds_across_reload(model_sdk):
    """D2: after the model switch, Reload reconnects with --model sonnet and the board still shows sonnet."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_model(sdk, n, "sonnet")[0] == 200
    reload(sdk, n, sid, ["new", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "high")
    assert session(sdk, n)["model"] == "sonnet"


def test_model_switch_after_an_earlier_reload_holds_across_the_next_reload(model_sdk):
    """D2 (after an earlier reconnect): Reload, then the model switch, then Reload again gives --model sonnet."""
    sdk = model_sdk
    n, sid = s1(sdk)
    reload(sdk, n, sid, ["new", "resume"])
    assert argv_model_effort(sdk, sid) == ("opus", "high")
    assert set_model(sdk, n, "sonnet")[0] == 200
    reload(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "high")
    assert session(sdk, n)["model"] == "sonnet"


# ---- D3: the model switch holds across Stop then Resume

def test_model_switch_holds_across_stop_and_resume(model_sdk):
    """D3: after the model switch and no turn since, Stop then POST /resume starts the runner with --model sonnet."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_model(sdk, n, "sonnet")[0] == 200
    stop_resume(sdk, n, sid, ["new", "resume"])
    assert value(fake_argv(sdk, sid), "--model") == "sonnet"
    assert session(sdk, n)["model"] == "sonnet"


# ---- D4: the effort switch on an idle session

def test_effort_switch_reconnects_resuming_with_the_new_effort(model_sdk):
    """D4: POST /effort {"effort": "low"} on an idle s1 answers {"effort": "low"}; the client reconnects resuming the
    same conversation (--resume <sid>) with --effort low; the conversation id does not change."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low") == (200, {"effort": "low"})
    wait_starts(sdk, sid, ["new", "resume"])
    argv = fake_argv(sdk, sid)
    assert (value(argv, "--resume"), value(argv, "--effort"), value(argv, "--model")) == (sid, "low", "opus")
    idle(sdk, n, sid)
    assert session(sdk, n)["session_id"] == sid


def test_effort_switch_logs_session_effort(model_sdk):
    """D4, D11b: serve logs {"type": "session_effort", "name": "s1", "effort": "low", "previous": "high"} (with ts),
    once."""
    sdk = model_sdk
    n, _ = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    assert effort_events(sdk, n) == [{"type": "session_effort", "name": n, "effort": "low", "previous": "high"}]
    (e,) = [e for e in events_of(sdk, "session_effort") if e.get("name") == n]
    assert isinstance(e.get("ts"), str) and e["ts"]


def test_effort_switch_shows_on_the_board_at_once(model_sdk):
    """D4: the board's effort for s1 is low at once after the reply."""
    sdk = model_sdk
    n, _ = s1(sdk)
    assert session(sdk, n)["effort"] == "high"
    assert set_effort(sdk, n, "low")[0] == 200
    assert sdk.wait_session(n, {"effort": "low"}, timeout=1)["effort"] == "low"


def test_effort_switch_polls_running_before_releasing_reload_hold(monkeypatch):
    """Effort switch refreshes board running state while still under the reload hold."""
    import asyncio
    from flotilla import control

    session_row = {
        "id": "s-1",
        "name": "worker",
        "kind": "sdk",
        "running": True,
        "driver": "claude",
    }
    events = []
    poll_busy_states = []

    async def fake_poll():
        poll_busy_states.append(server.busy.get("worker"))
        session_row["running"] = True

    server = SimpleNamespace(
        lock=asyncio.Lock(),
        busy={},
        log=SimpleNamespace(
            board={"sessions": {"worker": session_row}},
            pending_switches={},
            append=events.append,
        ),
        wake_tasks={},
        board_status=lambda name, raw: "idle",
        settings=lambda name, raw: {"effort": "high", "model": "opus"},
        poll=fake_poll,
    )

    async def fake_runner_request(srv, sess, op, **kwargs):
        assert srv.busy.get("worker") == "reload"
        # Simulate a background poll observing the reconnect gap while CLI restarts.
        session_row["running"] = False
        return {"ok": True}

    monkeypatch.setattr(control, "runner_request", fake_runner_request)
    result = asyncio.run(control.set_effort(server, "worker", "low"))
    assert result == {"effort": "low"}
    assert session_row["running"] is True
    assert poll_busy_states == ["reload"]
    assert server.busy == {}
    assert [e["type"] for e in events] == ["session_effort"]


# ---- D5: the effort switch on a busy session

def test_effort_switch_on_busy_session_without_interrupt_is_refused(model_sdk):
    """D5: on a busy s1 without interrupt: 409 "s1 is busy; switch the effort with interrupt, or when it is idle";
    nothing changes: no reconnect, no interrupt, no session_effort, the board's effort stays high."""
    sdk = model_sdk
    n, sid = s1(sdk)
    held_turn(sdk, n)
    assert set_effort(sdk, n, "low") == (
        409, {"detail": f"{n} is busy; switch the effort with interrupt, or when it is idle"})
    quiet(8)
    assert starts(sdk, sid) == ["new"]
    assert controls(sdk, sid, "interrupt") == []
    assert effort_events(sdk, n) == []
    s = session(sdk, n)
    assert (s["effort"], s["status"]) == ("high", "busy")


def test_effort_switch_on_busy_session_with_interrupt_interrupts_then_switches(model_sdk):
    """D5: with {"effort": "low", "interrupt": true} on a busy s1 the turn is interrupted, then D4 happens: the reply
    is {"effort": "low"}, the client reconnects resuming with --effort low, session_effort is logged (D11b previous)."""
    sdk = model_sdk
    n, sid = s1(sdk)
    held_turn(sdk, n)
    assert set_effort(sdk, n, "low", interrupt=True) == (200, {"effort": "low"})
    assert controls(sdk, sid, "interrupt") != []
    wait_starts(sdk, sid, ["new", "resume"])
    assert (value(fake_argv(sdk, sid), "--resume"), value(fake_argv(sdk, sid), "--effort")) == (sid, "low")
    assert effort_events(sdk, n) == [{"type": "session_effort", "name": n, "effort": "low", "previous": "high"}]
    assert sdk.wait_session(n, {"effort": "low"}, timeout=2)["effort"] == "low"


# ---- D6: values and refusals

def test_each_valid_effort_is_accepted(model_sdk):
    """D6: each of low, medium, high, xhigh, max is accepted and echoed back."""
    sdk = model_sdk
    n, sid = s1(sdk)
    for idx, effort in enumerate(EFFORTS):
        assert set_effort(sdk, n, effort) == (200, {"effort": effort})
        wait_starts(sdk, sid, ["new"] + ["resume"] * (idx + 1))


def test_invalid_effort_is_422_and_changes_nothing(model_sdk):
    """D6: an effort other than the five values is 422 (request validation); no reconnect, no event."""
    sdk = model_sdk
    n, sid = s1(sdk)
    for effort in ("huge", "LOW", "", "minimal"):
        status, _ = set_effort(sdk, n, effort)
        assert status == 422
    assert starts(sdk, sid) == ["new"]
    assert effort_events(sdk, n) == []


def test_effort_of_unknown_session_is_404(sdk):
    """D6: POST /effort for an unknown session is 404."""
    start(sdk)
    status, _ = set_effort(sdk, "no-such-session", "low")
    assert status == 404


def test_effort_of_stopped_session_is_409_not_running(model_sdk):
    """D6: a session that is not running: 409 "s1 is not running"."""
    sdk = model_sdk
    n, _ = s1(sdk)
    assert post(sdk, f"/api/sessions/{n}/stop", timeout=LONG)[0] == 200
    assert sdk.wait_session(n, {"running": False}, timeout=20)["running"] is False
    assert set_effort(sdk, n, "low") == (409, {"detail": f"{n} is not running"})
    assert effort_events(sdk, n) == []


# ---- D7: the effort switch holds across Reload and Stop/Resume

def test_effort_switch_holds_across_reload(model_sdk):
    """D7 (as D2): after the effort switch, Reload reconnects with --effort low and the board still shows low."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    reload(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("opus", "low")
    assert session(sdk, n)["effort"] == "low"


def test_effort_switch_after_an_earlier_reload_holds_across_the_next_reload(model_sdk):
    """D7 (as D2, after an earlier reconnect): Reload, then the effort switch, then Reload again gives --effort low."""
    sdk = model_sdk
    n, sid = s1(sdk)
    reload(sdk, n, sid, ["new", "resume"])
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume", "resume"])
    idle(sdk, n, sid)
    reload(sdk, n, sid, ["new", "resume", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("opus", "low")


def test_effort_switch_holds_across_stop_and_resume(model_sdk):
    """D7 (as D3): after the effort switch and no turn since, Stop then POST /resume starts with --effort low."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert value(fake_argv(sdk, sid), "--effort") == "low"
    assert session(sdk, n)["effort"] == "low"


def test_model_and_effort_switches_both_hold_across_reload(model_sdk):
    """D2, D7: a model switch then an effort switch (which reconnects) both hold: the effort reconnect already has
    --model sonnet, and so has the next Reload, with --effort low."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_model(sdk, n, "sonnet")[0] == 200
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "low")
    idle(sdk, n, sid)
    reload(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "low")


# ---- D8: Safe compact and restore carry the switches

def test_safe_clear_carries_switched_model_and_effort(sdk):
    """D8: w1 (sonnet, high) switched to haiku and low, then Safe compact: the new conversation starts with --model
    haiku --effort low."""
    w = make_w1(sdk)
    assert set_model(sdk, w.name, "haiku")[0] == 200
    assert set_effort(sdk, w.name, "low")[0] == 200
    idle(sdk, w.name, w.s1)
    s2 = cleared(w)
    wait_starts(sdk, s2, ["new"])
    assert argv_model_effort(sdk, s2) == ("haiku", "low")


def test_restore_carries_switched_model_and_effort(sdk):
    """D8: w1 cleared once, then switched to haiku and low, then v1 restored: the restored conversation is resumed
    with --model haiku --effort low."""
    w = make_w1(sdk)
    s2 = cleared(w)
    idle(sdk, w.name, s2)
    assert set_model(sdk, w.name, "haiku")[0] == 200
    assert set_effort(sdk, w.name, "low")[0] == 200
    idle(sdk, w.name, s2)
    status, body = restore(sdk, w.name, "v1")
    assert status == 200, body
    s = sdk.wait_board(lambda b: b["sessions"][w.name]["session_id"] not in (s2, w.s1), timeout=15)["sessions"][w.name]
    r = s["session_id"]
    wait_starts(sdk, r, ["resume"])
    assert argv_model_effort(sdk, r) == ("haiku", "low")


# ---- D9: settings() honours the switches against the transcript's API requests

def test_effort_switch_newer_than_api_request_wins_on_board_and_resume(model_sdk):
    """D9: with a main-thread API request (claude-opus-5-5, xhigh) before the effort switch to low, the board shows
    low and Stop/Resume starts with --effort low (the model still from the API request)."""
    sdk = model_sdk
    n, sid = s1(sdk)
    append(sdk, sid, api_request(now_ts(), "claude-opus-5-5", "xhigh"))
    assert sdk.wait_session(n, {"effort": "xhigh"}, timeout=10)["effort"] == "xhigh"
    time.sleep(0.05)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    s = sdk.wait_session(n, {"effort": "low"}, timeout=2)
    assert (s["model"], s["effort"]) == ("claude-opus-5-5", "low")
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("claude-opus-5-5", "low")


def test_api_request_after_effort_switch_wins_on_board_and_resume(model_sdk):
    """D9: a main-thread API request (claude-sonnet-5, medium) after the effort switch wins: the board shows medium and
    Stop/Resume starts with --model claude-sonnet-5 --effort medium."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    time.sleep(0.05)
    append(sdk, sid, api_request(now_ts(), "claude-sonnet-5", "medium"))
    s = sdk.wait_session(n, {"effort": "medium"}, timeout=10)
    assert (s["model"], s["effort"]) == ("claude-sonnet-5", "medium")
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("claude-sonnet-5", "medium")


def test_api_request_after_model_switch_wins_on_resume(model_sdk):
    """D9 (model, as today on the board): a main-thread API request after the model switch wins for Stop/Resume too."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_model(sdk, n, "sonnet")[0] == 200
    time.sleep(0.05)
    append(sdk, sid, api_request(now_ts(), "claude-haiku-5", "high"))
    assert sdk.wait_session(n, {"model": "claude-haiku-5"}, timeout=10)["model"] == "claude-haiku-5"
    stop_resume(sdk, n, sid, ["new", "resume"])
    assert argv_model_effort(sdk, sid) == ("claude-haiku-5", "high")


def test_api_request_of_other_query_source_after_switch_does_not_win(model_sdk):
    """D9: only a main-thread API request counts; a subagent's (querySource agent:custom) after the switch leaves
    the switched effort."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    time.sleep(0.05)
    append(sdk, sid, api_request(now_ts(), "claude-haiku-5", "max", source="agent:custom"))
    quiet(8)
    assert session(sdk, n)["effort"] == "low"


# ---- D10: the set_effort capability

def test_set_effort_is_a_capability_key():
    """D10: set_effort is in drivers/base.py's capability list."""
    assert "set_effort" in CAPABILITIES


def test_set_effort_capability_per_driver():
    """D10: Claude declares set_effort true, Antigravity false."""
    assert (ClaudeDriver.capabilities()["set_effort"], AntigravityDriver.capabilities()["set_effort"]) == (True, False)


def test_every_registered_driver_lists_set_effort():
    """D10: capabilities() of every registered driver lists set_effort as a bool."""
    assert DRIVERS, "no drivers registered"
    got = {name: cls.capabilities().get("set_effort", "missing") for name, cls in DRIVERS.items()}
    assert all(isinstance(v, bool) for v in got.values()), got


def test_base_default_set_effort_is_false():
    """D10: a driver that declares no capabilities gets set_effort false (the base default)."""
    class Bare(Driver):
        CAPABILITIES = {}

    assert Bare.capabilities()["set_effort"] is False


def test_effort_of_antigravity_session_is_refused(sdk):
    """D10: POST /effort on an Antigravity g1 is 409 "the antigravity driver cannot switch effort"; no event."""
    g, _ = antigravity_session(sdk)
    assert set_effort(sdk, g, "low") == (409, {"detail": "the antigravity driver cannot switch effort"})
    assert effort_events(sdk, g) == []


def test_board_carries_set_effort_capability(sdk):
    """D10: the board's capabilities of a Claude session say set_effort true, of an Antigravity one false."""
    n, _ = s1(sdk)
    g, _ = antigravity_session(sdk)
    b = sdk.board()["sessions"]
    assert (b[n]["capabilities"].get("set_effort"), b[g]["capabilities"].get("set_effort")) == (True, False)


# ---- D11: replay

def session_new(name, ts):
    return {"type": "session_new", "ts": ts, "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": "/w", "session_id": "sid-1"}


def test_fold_session_effort_into_effort_switch():
    """D11: session_effort folds into the session's effort_switch {"effort", "ts"}; None before any; the last wins."""
    t0, t1, t2 = "2026-11-16T10:00:00.000Z", "2026-11-16T10:00:05.000Z", "2026-11-16T10:00:09.000Z"
    before = fold([session_new("a", t0)])
    assert before["sessions"]["a"]["effort_switch"] is None
    one = fold([session_new("a", t0), {"type": "session_effort", "ts": t1, "name": "a", "effort": "low"}])
    assert one["sessions"]["a"]["effort_switch"] == {"effort": "low", "ts": t1}
    two = fold([session_new("a", t0), {"type": "session_effort", "ts": t1, "name": "a", "effort": "low"},
                {"type": "session_effort", "ts": t2, "name": "a", "effort": "max"}])
    assert two["sessions"]["a"]["effort_switch"] == {"effort": "max", "ts": t2}



# ---- D11b: session_effort carries previous; the board as of at uses it

def test_session_effort_event_carries_previous_effort(model_sdk):
    """D11b: s1 switched from high to low logs session_effort with "previous": "high" (the effort the board showed
    just before the switch)."""
    sdk = model_sdk
    n, _ = s1(sdk)
    assert session(sdk, n)["effort"] == "high"
    assert set_effort(sdk, n, "low")[0] == 200
    (e,) = [e for e in events_of(sdk, "session_effort") if e.get("name") == n]
    assert (e.get("effort"), e.get("previous")) == ("low", "high"), e


def test_second_switch_carries_the_first_switch_as_previous(model_sdk):
    """D11b: after high -> low -> max the second event's previous is low."""
    sdk = model_sdk
    n, sid = s1(sdk)
    assert set_effort(sdk, n, "low")[0] == 200
    wait_starts(sdk, sid, ["new", "resume"])
    idle(sdk, n, sid)
    assert set_effort(sdk, n, "max")[0] == 200
    evs = [e for e in events_of(sdk, "session_effort") if e.get("name") == n]
    assert [(e.get("effort"), e.get("previous")) for e in evs] == [("low", "high"), ("max", "low")], evs
    t1, t2 = evs[0]["ts"], evs[1]["ts"]
    assert t1 < t2


# ---- D9 (ruling): SDK sessions write their own thread's API requests with querySource "sdk"

def switch_both(f, n, sid, model, effort, want_starts):
    """Switch the model, then the effort (which reconnects); wait until the session is idle again."""
    assert set_model(f, n, model)[0] == 200
    assert set_effort(f, n, effort)[0] == 200
    wait_starts(f, sid, want_starts)
    idle(f, n, sid)


def test_sdk_api_request_after_the_switches_wins(model_sdk):
    """D9 (ruling, querySource "sdk" is the session's own thread): after switching to sonnet and low, an api-request
    with querySource "sdk" (claude-haiku-5, medium) wins on the board and for Stop/Resume."""
    sdk = model_sdk
    n, sid = s1(sdk)
    switch_both(sdk, n, sid, "sonnet", "low", ["new", "resume"])
    time.sleep(0.05)
    append(sdk, sid, api_request(now_ts(), "claude-haiku-5", "medium", source="sdk"))
    s = sdk.wait_session(n, {"model": "claude-haiku-5", "effort": "medium"}, timeout=10)
    assert (s["model"], s["effort"]) == ("claude-haiku-5", "medium")
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("claude-haiku-5", "medium")


def test_sdk_api_request_before_the_switches_loses(model_sdk):
    """D9 (ruling): an api-request with querySource "sdk" (claude-opus-5-5, xhigh) before switching to sonnet and low
    shows until the switches, then loses to them on the board and for Stop/Resume."""
    sdk = model_sdk
    n, sid = s1(sdk)
    append(sdk, sid, api_request(now_ts(), "claude-opus-5-5", "xhigh", source="sdk"))
    s = sdk.wait_session(n, {"model": "claude-opus-5-5", "effort": "xhigh"}, timeout=10)
    assert (s["model"], s["effort"]) == ("claude-opus-5-5", "xhigh")
    time.sleep(0.05)
    switch_both(sdk, n, sid, "sonnet", "low", ["new", "resume"])
    s = sdk.wait_session(n, {"model": "sonnet", "effort": "low"}, timeout=2)
    assert (s["model"], s["effort"]) == ("sonnet", "low")
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "low")


def test_other_query_sources_after_the_switches_are_ignored(model_sdk):
    """D8 / D9 (ruling): every non-main querySource leaves the switched board and resume settings unchanged."""
    sdk = model_sdk
    n, sid = s1(sdk)
    switch_both(sdk, n, sid, "sonnet", "low", ["new", "resume"])
    for source in ("compact", "agent:custom", "side_question", "SDK", ""):
        time.sleep(0.05)
        append(sdk, sid, api_request(now_ts(), "claude-haiku-5", "max", source=source))
        quiet(8)
        s = session(sdk, n)
        assert (s["model"], s["effort"]) == ("sonnet", "low"), source
    stop_resume(sdk, n, sid, ["new", "resume", "resume"])
    assert argv_model_effort(sdk, sid) == ("sonnet", "low")
