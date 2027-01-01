"""Tests for specs/auto-continue.md D16-D23: Automatic continue end to end, with a real serve, the SDK fake's limit mode
(tests/sdk_fake.py, limit.json) for Claude and the ACP fake for Antigravity.

The serve runs with FLOTILLA_CONTINUE_MARGIN_SECONDS=1 and FLOTILLA_CONTINUE_REPEAT_SECONDS=30, so a limit that resets
in a few seconds is continued within a test's time.
"""

import json
import time
from datetime import UTC, datetime

import pytest
from acp_fake import acp_config, acp_inbox, acp_requests, acp_sid_of, install_acp_fake
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import ctl, events_of, post, start, strip_ts  # noqa: F401
from flotilla.coordination.messages import epoch
from sdk_fixtures import inbox, sdk, sdk_new, starts, wait_inbox, wait_runner  # noqa: F401

pytestmark = needs_screen

LIMIT = "You've hit your 5-hour limit · resets 8:30pm (UTC)"
CONTINUE = "The usage limit that ended your last turn has reset. Continue the work from where it stopped."
ALERT_MARK = '<flotilla-alert kind="usage_reset">'
ENV = {"FLOTILLA_CONTINUE_MARGIN_SECONDS": "0.2", "FLOTILLA_CONTINUE_REPEAT_SECONDS": "30"}
SETTINGS = {"auto_continue": True, "continue_week_left_pct": 20}


# ---- helpers

def serve(f, **extra):
    start(f, **{**ENV, **extra})


def limit(f, sid, **cfg):
    """Write the fake's limit.json (tests/sdk_fake.py limit mode) for the session sid."""
    (f.out / "sdk" / sid / "limit.json").write_text(json.dumps(cfg))


def setup_w1(f, settings=SETTINGS, **cfg):
    """Serve with the limit envs and the board settings, a Claude session w1 and its limit mode."""
    serve(f)
    status, body = post(f, "/api/settings", settings)
    assert status == 200, body
    n, sid = sdk_new(f, name="w1")
    limit(f, sid, **cfg)
    return n, sid


def say(f, text, name="w1"):
    status, body = post(f, f"/api/sessions/{name}/send", {"text": text})
    assert status == 200, body


def row(f, name="w1"):
    return f.board()["sessions"][name]


def error_text(f, name="w1"):
    err = row(f, name).get("error") or {}
    return err.get("text")


def plan(f, name="w1"):
    return row(f, name).get("continue_plan")


def decisions(f):
    return [strip_ts(e) for e in events_of(f, "session_auto_continue")]


def usage_alerts(f):
    return [strip_ts(e) for e in events_of(f, "alert") if e.get("kind") == "usage_reset"]


def all_text(obj):
    """The decoded text of a message: a str as is, a list of blocks or a dict joined over its string leaves. json.dumps
    would escape the quotes of ALERT_MARK, so the check runs on these strings instead."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return " ".join(all_text(v) for v in obj.values())
    if isinstance(obj, list):
        return " ".join(all_text(v) for v in obj)
    return ""


def alert_prompts(items):
    return [m for m in items if ALERT_MARK in all_text(m)]


def wait_error(f, text=LIMIT, timeout=20):
    assert wait_for(lambda: error_text(f) == text, timeout, 0.1), row(f)
    return time.time()


def wait_until(t):
    """Sleep until the epoch t (no-op if it has passed)."""
    time.sleep(max(0.0, t - time.time()))


# ---- D16: the continue is delivered

def test_d16_one_limit_is_continued_once_after_the_reset(sdk):
    """D16, D10: a limit ends the turn; after the reset plus margin the fake gets one usage_reset alert with CONTINUE_TEXT,
    the plan was waiting with at about the reset plus 1 s, one session_auto_continue sent and one usage_reset alert
    are logged, the error clears, and nothing more is sent 5 s later."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.4, times=1)
    say(sdk, "go")
    t_err = wait_error(sdk)

    def reported_plan():
        """Return the plan once the usage report arrives."""
        current = plan(sdk)
        assert current, current
        return None if current["state"] == "waiting_report" else current

    p = wait_for(reported_plan, timeout=t_err + 1 + 0.2 + 3 - time.time())
    assert p and p["state"] == "waiting", p
    at = epoch(p["at"])
    assert t_err < at < t_err + 1 + 0.2 + 3, (at - t_err, p)
    msg = wait_inbox(sdk, sid, 2, timeout=(at - time.time()) + 10)[1]
    assert ALERT_MARK in msg and CONTINUE in msg and "</flotilla-alert>" in msg, msg
    assert wait_for(lambda: decisions(sdk) and usage_alerts(sdk)), decisions(sdk)
    assert [d["outcome"] for d in decisions(sdk)] == ["sent"], decisions(sdk)
    assert len(usage_alerts(sdk)) == 1, usage_alerts(sdk)
    assert wait_for(lambda: error_text(sdk) is None, 5, 0.05), row(sdk)
    items = sdk.get_json("/api/sessions/w1/chat")["items"]
    alert_at = [i for i, it in enumerate(items) if it.get("kind") == "alert" and it.get("alert") == "usage_reset"]
    reply_at = [i for i, it in enumerate(items) if it.get("kind") == "assistant" and "ack: " in str(it.get("text"))]
    assert alert_at and reply_at and alert_at[-1] < reply_at[-1], [(it.get("kind"), it.get("alert")) for it in items]
    quiet(polls=10)
    assert len(inbox(sdk, sid)) == 2, inbox(sdk, sid)


# ---- D17: a user send between the limit and the reset

def test_d17_a_user_send_before_the_reset_clears_the_error_and_nothing_is_continued(sdk):
    """D17: the user sends 'wait' after the error and before the reset; the turn clears the error, and 5 s after the
    reset plus margin there is no usage_reset alert and no session_auto_continue."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.4, times=1)
    say(sdk, "go")
    t_err = wait_error(sdk)
    say(sdk, "wait")
    assert wait_for(lambda: error_text(sdk) is None, 8, 0.05), row(sdk)
    assert wait_inbox(sdk, sid, 2, timeout=8)[-1] == "wait"
    wait_until(t_err + 1 + 0.2 + 0.8)
    quiet(polls=4)
    assert inbox(sdk, sid) == ["go", "wait"], inbox(sdk, sid)
    assert usage_alerts(sdk) == [] and decisions(sdk) == [], (usage_alerts(sdk), decisions(sdk))


# ---- D18: a low week

def test_d18_a_low_week_is_skipped_once_with_week_left_in_the_plan(sdk):
    """D18: with seven_day at 0.85, no alert is sent after the reset plus margin; exactly one skipped decision with
    reason weekly_low is logged, still one after three more polls, and the board's plan shows week_left 0.15."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.85, times=1)
    say(sdk, "go")
    wait_error(sdk)
    at = epoch(plan(sdk)["at"])
    wait_until(at + 0.4)
    assert wait_for(lambda: len(decisions(sdk)) >= 1, 5, 0.05), decisions(sdk)
    assert usage_alerts(sdk) == [] and len(inbox(sdk, sid)) == 1, inbox(sdk, sid)
    quiet(polls=3)
    got = decisions(sdk)
    assert len(got) == 1 and (got[0]["outcome"], got[0]["reason"]) == ("skipped", "weekly_low"), got
    p = plan(sdk)
    assert p["state"] == "skipped" and p["reason"] == "weekly_low", p
    assert p["week_left"] == pytest.approx(0.15, abs=0.01), p


# ---- D19: the limit is hit again by the continue turn

def test_d19_a_limit_hit_again_by_the_continue_turn_is_skipped_as_repeat(sdk):
    """D19: the continue turn hits the limit again at once; no second usage_reset alert is sent, and the second
    decision is skipped with reason repeat."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.4, times=2)
    say(sdk, "go")
    wait_error(sdk)
    assert wait_for(lambda: len(decisions(sdk)) >= 2, 25, 0.05), decisions(sdk)
    got = decisions(sdk)
    assert [(d["outcome"], d["reason"]) for d in got] == [("sent", None), ("skipped", "repeat")], got
    assert len(usage_alerts(sdk)) == 1, usage_alerts(sdk)
    quiet(polls=6)
    assert len(alert_prompts(inbox(sdk, sid))) == 1, inbox(sdk, sid)


# ---- D20: serve restarts

def test_d20a_a_serve_stopped_across_the_reset_sends_exactly_one_alert(sdk):
    """D20 (a): serve is stopped after the error and before the reset, and started after the reset plus margin; exactly
    one usage_reset alert is delivered."""
    _, sid = setup_w1(sdk, resets_in=2, seven_day=0.4, times=1)
    say(sdk, "go")
    t_err = wait_error(sdk)
    sdk.stop_server()
    wait_until(t_err + 2 + 0.2 + 0.5)
    serve(sdk)
    assert wait_for(lambda: len(alert_prompts(inbox(sdk, sid))) >= 1, 15, 0.05), inbox(sdk, sid)
    quiet(polls=6)
    assert len(alert_prompts(inbox(sdk, sid))) == 1, inbox(sdk, sid)
    assert [d["outcome"] for d in decisions(sdk)] == ["sent"], decisions(sdk)


def test_d20b_a_restart_while_the_continue_turn_is_open_sends_no_second_alert(sdk):
    """D20 (b): serve is restarted after a sent continue while the continue turn is still open (hold_next); after the
    restart no second alert is sent, because the fold has the sent outcome and the busy turn cleared the error."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.4, times=1, hold_next=True)
    say(sdk, "go")
    wait_error(sdk)
    assert wait_for(lambda: len(alert_prompts(inbox(sdk, sid))) >= 1, 20, 0.05), inbox(sdk, sid)
    assert wait_for(lambda: error_text(sdk) is None, 8, 0.05), row(sdk)
    sdk.stop_server()
    serve(sdk)
    assert wait_for(lambda: "w1" in sdk.board()["sessions"], 15, 0.05)
    quiet(polls=6)
    assert len(alert_prompts(inbox(sdk, sid))) == 1, inbox(sdk, sid)
    assert [d["outcome"] for d in decisions(sdk)] == ["sent"], decisions(sdk)


# ---- D21: reload

def test_d21_a_reload_before_the_reset_delivers_one_alert_to_the_new_runner(sdk):
    """D21: w1 is reloaded after the error and before the reset; after the reset plus margin the replacement runner's
    inbox gets exactly one usage_reset alert, and the whole inbox holds one."""
    _, sid = setup_w1(sdk, resets_in=4, seven_day=0.4, times=1)
    say(sdk, "go")
    t_err = wait_error(sdk)
    status, body = post(sdk, "/api/sessions/w1/reload", {"interrupt": True}, timeout=60)
    assert status == 200, body
    assert wait_for(lambda: len(starts(sdk, sid)) >= 2 and wait_runner(sdk, sid, 2), 40, 0.1), starts(sdk, sid)
    wait_until(t_err + 4 + 0.2 + 0.5)
    assert wait_for(lambda: len(alert_prompts(inbox(sdk, sid))) >= 1, 20, 0.05), inbox(sdk, sid)
    quiet(polls=6)
    assert len(alert_prompts(inbox(sdk, sid))) == 1, inbox(sdk, sid)


# ---- D22: stop and the Off setting

def test_d22a_a_stop_before_the_reset_sends_nothing_and_logs_stopped_once(sdk):
    """D22 (a): w1 is stopped before the reset; at the reset plus margin nothing is sent and one decision with reason
    stopped is logged; a later Resume sends nothing."""
    _, sid = setup_w1(sdk, resets_in=3, seven_day=0.4, times=1)
    say(sdk, "go")
    t_err = wait_error(sdk)
    status, body = post(sdk, "/api/sessions/w1/stop", timeout=60)
    assert status == 200, body
    wait_until(t_err + 3 + 0.2 + 0.5)
    assert wait_for(lambda: len(decisions(sdk)) >= 1, 10, 0.05), decisions(sdk)
    assert alert_prompts(inbox(sdk, sid)) == [] and usage_alerts(sdk) == []
    got = decisions(sdk)
    assert len(got) == 1 and (got[0]["outcome"], got[0]["reason"]) == ("skipped", "stopped"), got
    status, body = post(sdk, "/api/sessions/w1/resume", timeout=60)
    assert status == 200, body
    quiet(polls=6)
    assert alert_prompts(inbox(sdk, sid)) == [] and len(decisions(sdk)) == 1, (inbox(sdk, sid), decisions(sdk))


def test_d22b_the_board_setting_off_sends_nothing_and_on_later_sends_within_polls(sdk):
    """D22 (b): with auto_continue false nothing is sent and nothing is logged, even past the reset; setting it true
    while the error is on the board sends the alert soon after (within 2 polls of 0.2 s; checked with a 3 s bound)."""
    _, sid = setup_w1(sdk, resets_in=1, seven_day=0.4, times=1, settings={"auto_continue": False})
    say(sdk, "go")
    t_err = wait_error(sdk)
    wait_until(t_err + 1 + 0.2 + 0.5)
    quiet(polls=5)
    assert alert_prompts(inbox(sdk, sid)) == [] and decisions(sdk) == [], (inbox(sdk, sid), decisions(sdk))
    status, body = post(sdk, "/api/settings", {"auto_continue": True})
    assert status == 200, body
    assert wait_for(lambda: len(alert_prompts(inbox(sdk, sid))) >= 1, 3, 0.05), inbox(sdk, sid)


# ---- D23: Antigravity, end to end

def agy_usage(reset_epoch):
    """/usage payloads: the first gives gemini-5h with no fraction left until the reset (an ISO string, as the real agy
    sends it) and the weekly bucket at 0.7; the later ones give gemini-5h full, with the weekly bucket still there."""
    reset_iso = datetime.fromtimestamp(reset_epoch, UTC).isoformat()
    week = {"id": "agy_gemini_weekly", "remaining_fraction": 0.7, "reset_time": None}

    def groups(five):
        return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "default", "buckets": [five, week]}]}}}
    first = groups({"id": "gemini-5h", "remaining_fraction": 0, "reset_time": reset_iso})
    later = groups({"id": "gemini-5h", "remaining_fraction": 1, "reset_time": None})
    return [first, later, later, later, later]


@pytest.fixture
def agy(ctl):
    """The conftest flotilla with the ACP fake as bin/agy and the continue envs on serve."""
    install_acp_fake(ctl)
    agy_home = ctl.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    serve(ctl, FLOTILLA_AGY_HOME=str(agy_home))
    return ctl


def test_d23_an_antigravity_quota_error_is_continued_after_the_reset(agy):
    """D23: an Antigravity session's first send fails with a quota error; within 15 s after the reset plus margin the
    fake receives one more prompt holding the usage_reset alert, and one sent decision is logged."""
    post(agy, "/api/settings", SETTINGS)
    n, sid = sdk_new(agy, "--driver", "antigravity", name="w1")
    acp_sid = acp_sid_of(agy, sid)
    reset = time.time() + 3
    acp_config(agy, prompt_rpc_error={"code": -32000, "message": "quota exceeded"}, usage_sequence=agy_usage(reset))
    say(agy, "go")
    assert wait_for(lambda: error_text(agy) is not None and "quota" in error_text(agy), 20, 0.1), row(agy)
    acp_config(agy, usage_sequence=agy_usage(reset))
    p = plan(agy)
    at = epoch(p["at"]) if p and p.get("at") else reset + 1
    assert wait_for(lambda: len(alert_prompts(acp_inbox(agy, sid))) >= 1, max(0.0, at - time.time()) + 15, 0.2), (
        acp_inbox(agy, sid), decisions(agy))
    prompts = acp_requests(agy, acp_sid, "session/prompt")
    assert len([p for p in prompts if ALERT_MARK in all_text(p.get("params"))]) == 1, prompts
    assert [d["outcome"] for d in decisions(agy)] == ["sent"], decisions(agy)
