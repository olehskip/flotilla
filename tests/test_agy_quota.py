"""Tests for specs/agy-quota.md Q1-Q5: the Antigravity individual quota error, its rate_limit event, the usage
probe that must not clear it, the limit ending at its reset, and repeated errors.

Q1 and Q5 drive a real AntigravityDriver against the ACP fake. Q2 and Q5's newest-wins rule use a temp-home Server.
Q3 folds hand-written events (limit_state, limit_until, continue_plan).
"""

import asyncio
import time

import pytest
from acp_fake import acp_config
from conftest import wait_for
from flotilla.lifecycle import auto_continue as ac
from flotilla.drivers.antigravity import AntigravityDriver, agy_rate_limit_events
from flotilla.log import fold
from flotilla.coordination.messages import epoch, limit_state, limit_until
from flotilla.sdk import take_rate_limit
from flotilla.usage.usage_left import usage_left
from test_agy_usage_left import _usage_payload
from test_alert_fixes import make_server
from test_antigravity_driver import DriverEnv

HOUR = 3600
W1 = "id-w1"
QUOTA_TEXT = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in {}."

SESSION_NEW = {"type": "session_new", "kind": "sdk", "agent": "antigravity", "driver": "antigravity", "id": W1,
               "name": "w1", "screen": "flotilla_w1", "dir": "/work/w1", "session_id": "sid-w1",
               "ts": "2026-11-27T09:00:00.000Z"}
SESSION_STATE = {"type": "session_state", "name": "w1", "running": True, "at_shell": False, "attached": False,
                 "status": "idle", "session_id": "sid-w1", "cwd": "/work/w1", "ts": "2026-11-27T09:00:01.000Z"}
AUTO_ON = {"type": "setting", "key": "auto_continue", "value": True, "ts": "2026-11-27T09:00:02.000Z"}
ERR_TS = "2026-11-27T10:00:05Z"
ERROR = {"type": "session_error", "name": "w1", "text": QUOTA_TEXT.format("1h47m32s"), "ts": ERR_TS}
RESETS_1H47 = "2026-11-27T11:47:37.000Z"  # ERR_TS + 1h47m32s
NOW_ISO = "2026-11-27T10:01:00Z"
NOW = epoch(NOW_ISO)
QUOTA_EVENT = {"type": "rate_limit", "ts": ERR_TS, "rate_limit_type": "agy_individual_quota", "status": "rejected",
               "utilization": 1, "resets_at": RESETS_1H47, "session": W1}

IDLE = {"type": "status", "busy": False, "phase": "idle"}


def board_of(events):
    return fold([dict(e) for e in events])


def sess(board, model, driver="antigravity"):
    """The folded session with the model, as Server.board passes it to limit_state and continue_plan."""
    return dict(board["sessions"]["w1"], model=model, driver=driver)


def report(kind, utilization, resets_at, status="allowed"):
    """One rate_limit line as a runner sends it to serve."""
    return {"type": "rate_limit", "rate_limit_type": kind, "status": status, "utilization": utilization,
            "resets_at": resets_at}


def claude_sid(server):
    return server.log.board["sessions"]["w1"]["session_id"]


def limit_of(server, kind):
    got = {item["type"]: item for item in usage_left(server)["limits"]}
    assert kind in got, usage_left(server)
    return got[kind]


async def _turn(drv, events, env, prompt, **cfg_kw):
    """Run one prompt on the driver and return the events it emitted, up to and including idle."""
    events.clear()
    acp_config(env, **cfg_kw)
    await drv.send(prompt, [])
    ok = await asyncio.to_thread(wait_for, lambda: IDLE in events, 5.0, 0.02)
    assert ok, events
    return list(events)


def _quota_events(events):
    return [e for e in events if e.get("type") == "rate_limit" and e.get("rate_limit_type") == "agy_individual_quota"]


# ---- Q1: the turn error becomes an agy_individual_quota rate_limit event

DURATIONS = [
    ("1h47m32s", 1 * 3600 + 47 * 60 + 32),
    ("47m32s", 47 * 60 + 32),
    ("32s", 32),
    ("2h", 2 * 3600),
    ("1d2h", 86400 + 2 * 3600),
    ("1h 47m 32s", 1 * 3600 + 47 * 60 + 32),  # optional spaces between the parts
]


@pytest.mark.parametrize("duration,seconds", DURATIONS, ids=[d for d, _ in DURATIONS])
def test_q1_resets_in_duration_forms_give_resets_at_error_time_plus_duration(tmp_path, monkeypatch, duration, seconds):
    """Q1: a JSON-RPC turn error 'Individual quota reached ... Resets in <duration>' emits one rejected
    agy_individual_quota rate_limit with utilization 1.0 and resets_at = error time + duration, to the second."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)

    async def run():
        await drv.start(cfg)
        try:
            before = time.time()
            got = await _turn(drv, events, env, "quota", prompt_rpc_error={"code": -32000, "message": QUOTA_TEXT.format(duration)})
            return before, time.time(), got
        finally:
            await drv.stop()

    before, after, got = asyncio.run(run())
    found = _quota_events(got)
    assert len(found) == 1, got
    ev = found[0]
    assert ev["status"] == "rejected", ev
    assert ev["utilization"] == 1.0, ev
    assert isinstance(ev["resets_at"], int) and not isinstance(ev["resets_at"], bool), ev
    at = ev["resets_at"]
    assert before + seconds - 1 <= at <= after + seconds + 1, (duration, ev, before, after)


def test_q1_quota_reached_match_is_case_insensitive_and_the_turn_error_still_shows(tmp_path, monkeypatch):
    """Q1: 'INDIVIDUAL QUOTA REACHED' matches; the session_error text is still emitted as an error event."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)
    text = "INDIVIDUAL QUOTA REACHED. Please upgrade. Resets in 2h."

    async def run():
        await drv.start(cfg)
        try:
            return await _turn(drv, events, env, "upper", prompt_result_error=text)
        finally:
            await drv.stop()

    got = asyncio.run(run())
    assert len(_quota_events(got)) == 1, got
    assert [e for e in got if e.get("type") == "error" and e.get("text") == text], got


def _rate_limit_events(events):
    return [e for e in events if e.get("type") == "rate_limit"]


def _driver_turn(tmp_path, monkeypatch, prompt, text):
    """Run one turn whose JSON-RPC error message is text; return (before, after, events up to idle)."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)

    async def run():
        await drv.start(cfg)
        try:
            before = time.time()
            got = await _turn(drv, events, env, prompt, prompt_rpc_error={"code": -32000, "message": text})
            return before, time.time(), got
        finally:
            await drv.stop()

    return asyncio.run(run())


def test_q1_no_resets_in_emits_no_rate_limit_event(tmp_path, monkeypatch):
    """Q1: a quota-reached error with no 'Resets in' emits no rate_limit event at all; the session_error text is
    still emitted as an error event."""
    text = "Individual quota reached. Please upgrade your subscription to increase your limits."
    _, _, got = _driver_turn(tmp_path, monkeypatch, "no reset", text)
    assert _rate_limit_events(got) == [], got
    assert [e for e in got if e.get("type") == "error" and e.get("text") == text], got


UNREADABLE = [
    QUOTA_TEXT.format("5 minutes"),
    QUOTA_TEXT.format("1.5h"),
    QUOTA_TEXT.format("17:00").replace("Resets in", "Resets at"),
]


@pytest.mark.parametrize("text", UNREADABLE, ids=["minutes", "fraction", "clock"])
def test_q1_unreadable_reset_emits_no_limit_and_the_session_is_not_limited_after_the_error_clears(tmp_path, monkeypatch, text):
    """Q1 and Q3: 'Resets in 5 minutes', 'Resets in 1.5h' and 'Resets at 17:00' emit no rate_limit event, and once
    the session_error clears (text None) the agy session has no limit."""
    _, _, got = _driver_turn(tmp_path, monkeypatch, "unreadable", text)
    assert _rate_limit_events(got) == [], got
    assert [e for e in got if e.get("type") == "error" and e.get("text") == text], got
    err = {"type": "session_error", "name": "w1", "text": text, "ts": ERR_TS}
    clear = {"type": "session_error", "name": "w1", "text": None, "ts": "2026-11-27T10:00:30Z"}
    b = board_of([SESSION_NEW, SESSION_STATE, AUTO_ON, err, clear])
    assert limit_until(sess(b, "gemini-3-pro"), b, NOW) is None


HUGE = [("9" * 400 + "d", "400 digits"), ("3000000d", "3000000 days")]


@pytest.mark.parametrize("duration,label", HUGE, ids=["400-digits", "3000000d"])
def test_q1_duration_over_eight_days_is_capped_at_eight_days_and_nothing_raises(tmp_path, monkeypatch, duration, label):
    """Q1: a duration over 8 days ('<label>') is capped at 8 days: the session_error is still emitted, one rejected
    agy_individual_quota event at utilization 1.0 has resets_at = error time + 8 days, and nothing raises."""
    text = QUOTA_TEXT.format(duration)
    before, after, got = _driver_turn(tmp_path, monkeypatch, "huge", text)
    assert [e for e in got if e.get("type") == "error" and e.get("text") == text], got
    found = _quota_events(got)
    assert len(found) == 1, got
    ev = found[0]
    assert ev["status"] == "rejected" and ev["utilization"] == 1.0, ev
    assert isinstance(ev["resets_at"], int) and not isinstance(ev["resets_at"], bool), ev
    eight_days = 8 * 86400
    assert before + eight_days - 1 <= ev["resets_at"] <= after + eight_days + 1, (ev, before, after)


def test_q1_result_error_field_carries_the_same_quota_event(tmp_path, monkeypatch):
    """Q1: the same quota text in result.error (not a JSON-RPC error) gives the same rejected event."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)

    async def run():
        await drv.start(cfg)
        try:
            return await _turn(drv, events, env, "result", prompt_result_error=QUOTA_TEXT.format("47m32s"))
        finally:
            await drv.stop()

    got = asyncio.run(run())
    found = _quota_events(got)
    assert len(found) == 1, got
    assert found[0]["status"] == "rejected" and found[0]["utilization"] == 1.0, found[0]
    assert found[0]["resets_at"] is not None, found[0]


def test_q1_error_without_quota_reached_emits_no_quota_event(tmp_path, monkeypatch):
    """Q1: a turn error that does not say 'quota reached' (here 'quota exceeded' with a Resets in) emits no
    agy_individual_quota event."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)

    async def run():
        await drv.start(cfg)
        try:
            return await _turn(drv, events, env, "other", prompt_rpc_error={"code": -32000, "message": "quota exceeded. Resets in 2h"})
        finally:
            await drv.stop()

    got = asyncio.run(run())
    assert _quota_events(got) == [], got


# ---- Q2: a later /usage probe does not clear the quota event

def test_q2_usage_probe_does_not_clear_the_quota_limit(tmp_path):
    """Q2: after a /usage probe reports agy_gemini_5h (the other window), agy_individual_quota is still rejected
    at 1.0 with its reset time."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    reset = int(time.time()) + HOUR
    take_rate_limit(server, report("agy_individual_quota", 1.0, reset, "rejected"), sid)
    probe = agy_rate_limit_events(_usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.95}]))
    assert any(e["rate_limit_type"] == "agy_gemini_5h" for e in probe), probe
    for ev in probe:
        take_rate_limit(server, ev, sid)
    got = limit_of(server, "agy_individual_quota")
    assert got["status"] == "rejected" and got["utilization"] == 1.0, got
    assert epoch(got["resets_at"]) == reset, got


def test_q2_quota_limit_reads_allowed_after_its_reset_passes(tmp_path):
    """Q2: a rejected agy_individual_quota whose resets_at passes reads as no longer limiting (0.0, allowed),
    as other windows do after their reset."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    reset = int(time.time()) + 2
    take_rate_limit(server, report("agy_individual_quota", 1.0, reset, "rejected"), sid)
    before = limit_of(server, "agy_individual_quota")
    assert before["status"] == "rejected" and before["utilization"] == 1.0, before
    time.sleep(3)
    after = limit_of(server, "agy_individual_quota")
    assert after["utilization"] == 0.0 and after["status"] == "allowed", after


# ---- Q3: limit_state ends an Antigravity session's limit at resets_at

def test_q3_antigravity_quota_error_ends_at_resets_at(tmp_path):
    """Q3: limit_state of an agy session with the quota error and agy_individual_quota rejected: the limit ends at
    resets_at, the window is a cause, and at resets_at it is over."""
    b = board_of([SESSION_NEW, SESSION_STATE, AUTO_ON, ERROR, QUOTA_EVENT])
    until, windows = limit_state(sess(b, "gemini-3-pro"), b, NOW)
    assert until == epoch(RESETS_1H47), (until, windows)
    assert "agy_individual_quota" in windows, windows
    assert limit_until(sess(b, "gemini-3-pro"), b, epoch(RESETS_1H47) - 1) == epoch(RESETS_1H47)
    assert limit_until(sess(b, "gemini-3-pro"), b, epoch(RESETS_1H47) + 1) is None


def test_q3_claude_session_ignores_the_agy_quota_window(tmp_path):
    """Q3: the same error and agy_individual_quota event on a Claude session: the window does not apply, so the
    limit does not end at the agy reset."""
    claude_new = dict(SESSION_NEW, kind="sdk", agent="claude", driver="claude", session_id="sid-w1")
    board_quota = {k: v for k, v in QUOTA_EVENT.items() if k != "session"}  # not attributed to a session
    b = board_of([claude_new, SESSION_STATE, AUTO_ON, ERROR, board_quota])
    until, windows = limit_state(sess(b, "claude-opus-5-5", driver="claude"), b, NOW)
    assert until != epoch(RESETS_1H47), (until, windows)
    assert "agy_individual_quota" not in windows, windows


def test_q3_automatic_continue_plans_at_the_quota_reset_plus_margin(tmp_path):
    """Q3: continue_plan for the agy session is waiting, with windows naming agy_individual_quota, and its at is
    resets_at plus the continue margin, so Automatic continue can resume it."""
    b = board_of([SESSION_NEW, SESSION_STATE, AUTO_ON, ERROR, QUOTA_EVENT])
    plan = ac.continue_plan(b, sess(b, "gemini-3-pro"), NOW)
    assert plan is not None, "no continue plan for a quota error with a reset"
    assert "agy_individual_quota" in plan["windows"], plan
    assert plan["at"] is not None, plan
    assert epoch(plan["at"]) == pytest.approx(epoch(RESETS_1H47) + ac.MARGIN_SECONDS, abs=1), plan


# ---- Q5: repeated identical errors

def test_q5_two_identical_errors_emit_two_events_and_the_reset_moves_at_most_60s(tmp_path, monkeypatch):
    """Q5: two identical quota errors 12 s apart give one rate_limit event each, and the second resets_at is at most
    60 s later than the first."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)
    rpc = {"code": -32000, "message": QUOTA_TEXT.format("1h47m32s")}

    async def run():
        await drv.start(cfg)
        try:
            first = await _turn(drv, events, env, "try 1", prompt_rpc_error=rpc)
            await asyncio.sleep(12)
            second = await _turn(drv, events, env, "try 2", prompt_rpc_error=rpc)
            return first, second
        finally:
            await drv.stop()

    first, second = asyncio.run(run())
    e1, e2 = _quota_events(first), _quota_events(second)
    assert len(e1) == 1 and len(e2) == 1, (first, second)
    assert all(isinstance(e["resets_at"], int) and not isinstance(e["resets_at"], bool) for e in e1 + e2), (e1, e2)
    r1, r2 = e1[0]["resets_at"], e2[0]["resets_at"]
    assert r2 <= r1 + 60, (e1[0], e2[0])


def test_q5_newest_quota_report_is_the_one_in_force(tmp_path):
    """Q5: with two agy_individual_quota reports a few seconds apart, the newest one's resets_at is the one shown."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    r1 = int(time.time()) + HOUR
    r2 = r1 + 4
    take_rate_limit(server, report("agy_individual_quota", 1.0, r1, "rejected"), sid)
    take_rate_limit(server, report("agy_individual_quota", 1.0, r2, "rejected"), sid)
    got = limit_of(server, "agy_individual_quota")
    assert epoch(got["resets_at"]) == r2, got
    assert got["status"] == "rejected" and got["utilization"] == 1.0, got
