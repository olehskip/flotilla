"""Tests for specs/auto-continue.md D1-D15, D24, D25 and D28: the fold, limit_until, week_left, effective,
continue_plan, schedule_continue, the HTTP API, the contract line and the docs.

Unit items fold hand-written events (the example board of the spec). schedule_continue runs on a Server built on a
temp home with its own events. The API items run a real serve (sdk fixture) or a seeded one.
"""

import asyncio
import json
import math
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from conftest import REPO, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from flotilla.lifecycle import auto_continue as ac
from flotilla.control import Refused
from flotilla.log import EventLog, empty_board, fold
from flotilla.coordination.messages import LIMIT_ERROR_RE, epoch, limit_until, stuck_reason
from flotilla.server import Config, Server
from night_helpers import seed_events
from sdk_fixtures import sdk, sdk_new  # noqa: F401

ABSENT = "<key absent>"
W1 = "id-w1"
CONTINUE_TEXT_SPEC = "The usage limit that ended your last turn has reset. Continue the work from where it stopped."
LIMIT = "You've hit your 5-hour limit · resets 8:30pm (UTC)"
NOW_ISO = "2026-11-24T19:00:00Z"
NOW = epoch(NOW_ISO)
ERR_TS = "2026-11-24T18:00:05Z"

SESSION_NEW = {"type": "session_new", "kind": "sdk", "agent": "claude", "driver": "claude", "id": W1, "name": "w1",
               "screen": "flotilla_w1", "dir": "/work/w1", "session_id": "sid-w1", "ts": "2026-11-24T10:00:00.000Z"}
SESSION_STATE = {"type": "session_state", "name": "w1", "running": True, "at_shell": False, "attached": False,
                 "status": "idle", "session_id": "sid-w1", "cwd": "/work/w1", "ts": "2026-11-24T10:00:01.000Z"}
FIVE = {"type": "rate_limit", "ts": "2026-11-24T18:00:00Z", "rate_limit_type": "five_hour", "status": "rejected",
        "utilization": 1, "resets_at": "2026-11-24T20:30:00Z", "session": W1}
SEVEN = {"type": "rate_limit", "ts": "2026-11-24T18:00:00Z", "rate_limit_type": "seven_day", "status": "allowed",
         "utilization": 0.5, "resets_at": "2026-11-28T00:00:00Z", "session": W1}
ERROR = {"type": "session_error", "name": "w1", "text": LIMIT, "ts": ERR_TS}
AUTO_ON = {"type": "setting", "key": "auto_continue", "value": True, "ts": "2026-11-24T10:00:02.000Z"}
PCT_20 = {"type": "setting", "key": "continue_week_left_pct", "value": 20, "ts": "2026-11-24T10:00:03.000Z"}
EXAMPLE = [SESSION_NEW, SESSION_STATE, FIVE, SEVEN, ERROR, AUTO_ON, PCT_20]


def rate(ts, window, status, util, resets, session=W1):
    return {"type": "rate_limit", "ts": ts, "rate_limit_type": window, "status": status, "utilization": util,
            "resets_at": resets, "session": session}


def board_of(events):
    return fold([dict(e) for e in events])


def sess(board, name="w1", model="claude-opus-5-5"):
    """The session dict as Server.board passes it to the functions: the folded session with the board's model."""
    return dict(board["sessions"][name], model=model)


def iso(e: float) -> str:
    return datetime.fromtimestamp(e, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_model(board, model, name="w1"):
    board["sessions"][name]["model"] = model
    return board


def plan_of(events, now_iso=NOW_ISO, model="claude-opus-5-5"):
    b = board_of(events)
    return ac.continue_plan(b, sess(b, model=model), epoch(now_iso))


def same_instant(a, b):
    return a is not None and b is not None and abs(epoch(a) - epoch(b)) < 1e-6


# ---- D1: board defaults and the session's new keys

def test_d1_board_defaults_and_session_new_keys():
    """D1: empty_board()['settings'] gains auto_continue False and continue_week_left_pct 0, and a session made by
    session_new has auto_continue, continue_week_left_pct and auto_continue_last all None."""
    s = empty_board()["settings"]
    assert (s.get("auto_continue", ABSENT), s.get("continue_week_left_pct", ABSENT)) == (False, 0), s
    w = board_of([SESSION_NEW])["sessions"]["w1"]
    got = tuple(w.get(k, ABSENT) for k in ("auto_continue", "continue_week_left_pct", "auto_continue_last"))
    assert got == (None, None, None), got


def test_d1_default_setting_keys_survive_with_the_existing_two():
    """D1: the two existing settings keys stay next to the new ones."""
    s = empty_board()["settings"]
    assert "auto_background_minutes" in s and "compact_context_tokens" in s, s


# ---- D2: session override and board setting

OVERRIDE = {"type": "session_continue_settings", "session": W1, "auto_continue": False,
            "continue_week_left_pct": 35, "ts": "2026-11-24T10:05:00.000Z"}
OVERRIDE_NULL = {"type": "session_continue_settings", "session": W1, "auto_continue": None,
                 "continue_week_left_pct": None, "ts": "2026-11-24T10:06:00.000Z"}


def test_d2_session_override_sets_both_keys():
    """D2: session_continue_settings sets auto_continue False and continue_week_left_pct 35 on the session id-w1."""
    w = board_of(EXAMPLE + [OVERRIDE])["sessions"]["w1"]
    assert (w.get("auto_continue", ABSENT), w.get("continue_week_left_pct", ABSENT)) == (False, 35), w


def test_d2_null_values_put_the_session_back_to_inherit():
    """D2: a later session_continue_settings with null values sets both keys back to None."""
    w = board_of(EXAMPLE + [OVERRIDE, OVERRIDE_NULL])["sessions"]["w1"]
    assert (w.get("auto_continue", ABSENT), w.get("continue_week_left_pct", ABSENT)) == (None, None), w


def test_d2_unknown_session_changes_nothing_and_raises_nothing():
    """D2: a session_continue_settings for an unknown stable id leaves the board as it was."""
    stray = dict(OVERRIDE, session="id-nobody")
    assert board_of(EXAMPLE + [stray]) == board_of(EXAMPLE)


def test_d2_override_values_stay_through_rename():
    """D2: the override keeps its values when the session is renamed."""
    rename = {"type": "session_rename", "old": "w1", "new": "w2", "ts": "2026-11-24T10:07:00.000Z"}
    w = board_of(EXAMPLE + [OVERRIDE, rename])["sessions"]["w2"]
    assert (w.get("auto_continue", ABSENT), w.get("continue_week_left_pct", ABSENT)) == (False, 35), w


def test_d2_board_setting_last_event_wins():
    """D2: setting auto_continue sets the board's value, and the last event wins."""
    off = {"type": "setting", "key": "auto_continue", "value": False, "ts": "2026-11-24T10:08:00.000Z"}
    assert board_of(EXAMPLE)["settings"]["auto_continue"] is True
    assert board_of(EXAMPLE + [off])["settings"]["auto_continue"] is False
    assert board_of(EXAMPLE + [off, AUTO_ON])["settings"]["auto_continue"] is True


# ---- D3: session_auto_continue folds into auto_continue_last

SENT = {"type": "session_auto_continue", "session": W1, "name": "w1", "error_ts": ERR_TS, "outcome": "sent",
        "reason": None, "windows": ["five_hour"], "week_left": 0.5, "ts": "2026-11-24T20:31:00Z"}
SKIPPED = {"type": "session_auto_continue", "session": W1, "name": "w1", "error_ts": ERR_TS, "outcome": "skipped",
           "reason": "weekly_low", "windows": ["five_hour"], "week_left": 0.15, "ts": "2026-11-24T20:31:00Z"}


def test_d3_sent_sets_auto_continue_last():
    """D3: a sent session_auto_continue sets auto_continue_last to its error_ts, outcome, reason and ts."""
    last = board_of(EXAMPLE + [SENT])["sessions"]["w1"].get("auto_continue_last", ABSENT)
    assert last == {"error_ts": ERR_TS, "outcome": "sent", "reason": None, "ts": "2026-11-24T20:31:00Z"}, last


def test_d3_skipped_weekly_low_folds_the_same_way():
    """D3: a skipped event with reason weekly_low sets auto_continue_last with that outcome and reason."""
    last = board_of(EXAMPLE + [SKIPPED])["sessions"]["w1"].get("auto_continue_last", ABSENT)
    assert last == {"error_ts": ERR_TS, "outcome": "skipped", "reason": "weekly_low",
                    "ts": "2026-11-24T20:31:00Z"}, last


def test_d3_replay_gives_the_same_board():
    """D3: folding the same events again gives the same board (no in-memory state is needed)."""
    assert board_of(EXAMPLE + [SENT]) == board_of(EXAMPLE + [SENT])


# ---- D4: limit_until on the example board

def test_d4_limit_until_is_the_reset_before_it_and_none_after():
    """D4: limit_until of the example board is the five_hour reset 20:30 at 19:00, and None at 20:30:01."""
    b = board_of(EXAMPLE)
    assert limit_until(sess(b), b, NOW) == epoch("2026-11-24T20:30:00Z")
    assert limit_until(sess(b), b, epoch("2026-11-24T20:30:01Z")) is None


# ---- D5: no reset known

def test_d5_error_without_any_reset_is_infinite():
    """D5: a limit error with no rate_limit event and no usage alert gives math.inf."""
    b = board_of([SESSION_NEW, SESSION_STATE, ERROR])
    assert limit_until(sess(b), b, NOW) == math.inf


def test_d5_an_allowed_report_after_the_error_clears_it():
    """D5: a five_hour report with status allowed logged after the error makes limit_until None."""
    allowed = rate("2026-11-24T18:10:00Z", "five_hour", "allowed", 0.2, "2026-11-24T20:30:00Z")
    b = board_of([SESSION_NEW, SESSION_STATE, ERROR, allowed])
    assert limit_until(sess(b), b, NOW) is None


# ---- D6: property tied to stuck_reason

WINDOW_KEYS = ["five_hour", "seven_day", "seven_day_opus", "codex_five_hour", "codex_seven_day", "agy_gemini_5h",
               "agy_gemini_weekly", "agy_3p_weekly"]
DRIVERS = ["claude", "codex", "antigravity"]
MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "gemini-3-pro", "gpt-5", None]
ERRORS = [None, LIMIT, "API Error: 500"]


@st.composite
def windows(draw):
    keys = draw(st.lists(st.sampled_from(WINDOW_KEYS), max_size=4, unique=True))
    return [{"key": k,
             "status": draw(st.sampled_from(["allowed", "allowed_warning", "rejected"])),
             "resets": draw(st.sampled_from(["past", "future", None])),
             "ts": draw(st.sampled_from(["before", "after"]))} for k in keys]


@settings(max_examples=80, deadline=None)
@given(driver=st.sampled_from(DRIVERS), model=st.sampled_from(MODELS), wins=windows(),
       error=st.sampled_from(ERRORS), alerts=st.integers(0, 1), offset=st.integers(-3 * 86400, 3 * 86400))
def test_d6_limit_until_is_none_exactly_when_stuck_reason_is_not_at_a_limit(driver, model, wins, error, alerts,
                                                                            offset):
    """D6 (property): for an idle running session with no peer queue and no redelivery, limit_until is None exactly
    when stuck_reason is not 'at a usage limit'; a non-None result is math.inf or after now."""
    now = NOW + offset
    events = [dict(SESSION_NEW, driver=driver, agent=driver), SESSION_STATE]
    for w in wins:
        ts = {"before": "2026-11-24T17:00:00Z", "after": "2026-11-24T18:30:00Z"}[w["ts"]]
        resets = {"past": iso(now - 3600), "future": iso(now + 3600), None: None}[w["resets"]]
        util = 1 if w["status"] == "rejected" else 0.5
        events.append(rate(ts, w["key"], w["status"], util, resets))
    if error is not None:
        events.append({"type": "session_error", "name": "w1", "text": error, "ts": ERR_TS})
    b = board_of(events)
    set_model(b, model)
    b["peer_queue"] = {}
    b["user_alerts"] = {}
    if alerts:
        b["user_alerts"] = {"ua1": {"id": "ua1", "kind": "usage", "session": None, "resolved": False,
                                    "data": {"remaining": 0, "threshold": 0, "resets_at": iso(now + 3600)}}}
    s = sess(b, model=model)
    lu = limit_until(s, b, now)
    stuck = stuck_reason("w1", "m1", b, now)
    assert (lu is None) == (stuck != "at a usage limit"), (lu, stuck, events, alerts)
    if lu is not None:
        assert lu == math.inf or lu > now, (lu, now)


# ---- D7: week_left

def weekly_board(*extra, driver="claude"):
    return board_of([dict(SESSION_NEW, driver=driver, agent=driver), SESSION_STATE, *extra])


def test_d7_opus_sees_its_own_weekly_window_and_the_all_models_one():
    """D7: Claude on opus, seven_day at 0.5 and seven_day_opus at 0.9: week_left is 0.1."""
    b = weekly_board(SEVEN, rate("2026-11-24T18:00:00Z", "seven_day_opus", "allowed", 0.9, "2026-11-28T00:00:00Z"))
    assert ac.week_left(sess(b, model="claude-opus-5-5"), b, NOW) == pytest.approx(0.1, abs=1e-9)


def test_d7_sonnet_ignores_the_opus_window():
    """D7: the same windows on sonnet give 0.5, because seven_day_opus does not fit sonnet."""
    b = weekly_board(SEVEN, rate("2026-11-24T18:00:00Z", "seven_day_opus", "allowed", 0.9, "2026-11-28T00:00:00Z"))
    assert ac.week_left(sess(b, model="claude-sonnet-5-5"), b, NOW) == pytest.approx(0.5, abs=1e-9)


def test_d7_a_passed_reset_counts_as_a_full_week():
    """D7: a seven_day window at 0.95 whose resets_at (18:30) has passed counts as 1.0."""
    b = weekly_board(rate("2026-11-24T18:00:00Z", "seven_day", "allowed", 0.95, "2026-11-24T18:30:00Z"))
    assert ac.week_left(sess(b), b, NOW) == pytest.approx(1.0, abs=1e-9)


def test_d7_codex_uses_codex_seven_day_and_ignores_claude_windows():
    """D7: Codex with codex_seven_day at 0.3 gives 0.7; a Claude seven_day on the same board is ignored."""
    b = weekly_board(SEVEN, rate("2026-11-24T18:00:00Z", "codex_seven_day", "allowed", 0.3, "2026-11-28T00:00:00Z"),
                     driver="codex")
    assert ac.week_left(sess(b, model="gpt-5"), b, NOW) == pytest.approx(0.7, abs=1e-9)


def test_d7_antigravity_takes_the_window_of_its_model_group():
    """D7: Antigravity on gemini-3-pro: agy_gemini_weekly at 0.6 and agy_3p_weekly at 0.9 give 0.4."""
    b = weekly_board(rate("2026-11-24T18:00:00Z", "agy_gemini_weekly", "allowed", 0.6, "2026-11-28T00:00:00Z"),
                     rate("2026-11-24T18:00:00Z", "agy_3p_weekly", "allowed", 0.9, "2026-11-28T00:00:00Z"),
                     driver="antigravity")
    assert ac.week_left(sess(b, model="gemini-3-pro"), b, NOW) == pytest.approx(0.4, abs=1e-9)


def test_d7_antigravity_with_no_model_is_unknown():
    """D7: Antigravity with model None gives None."""
    b = weekly_board(rate("2026-11-24T18:00:00Z", "agy_gemini_weekly", "allowed", 0.6, "2026-11-28T00:00:00Z"),
                     driver="antigravity")
    assert ac.week_left(sess(b, model=None), b, NOW) is None


def test_d7_five_hour_only_is_unknown_and_five_hour_never_counts():
    """D7: Claude with only five_hour on record gives None."""
    b = weekly_board(FIVE)
    assert ac.week_left(sess(b), b, NOW) is None


@pytest.mark.parametrize("key,weekly", [
    ("seven_day", True), ("seven_day_opus", True), ("seven_day_sonnet", True), ("codex_seven_day", True),
    ("agy_gemini_weekly", True), ("agy_3p_weekly", True), ("five_hour", False), ("codex_five_hour", False),
    ("agy_gemini_5h", False),
])
def test_d7_is_weekly_names_the_weekly_keys(key, weekly):
    """D7: is_weekly is true for seven_day, seven_day_*, codex_seven_day and agy_*_weekly, and false for five-hour keys."""
    assert ac.is_weekly(key) is weekly


# ---- effective (D2, D8): the override applied to the board's settings

def test_effective_applies_the_session_override_and_inherits_otherwise():
    """effective: an override of auto_continue or pct wins; None inherits the board's setting."""
    b = board_of(EXAMPLE)
    assert ac.effective(b, sess(b)) == (True, 20)
    over = board_of(EXAMPLE + [OVERRIDE])
    assert ac.effective(over, sess(over)) == (False, 35)
    off_board = board_of([SESSION_NEW, SESSION_STATE, {"type": "setting", "key": "auto_continue", "value": False,
                                                        "ts": "2026-11-24T10:00:02.000Z"}])
    on_session = board_of([SESSION_NEW, SESSION_STATE, {"type": "session_continue_settings", "session": W1,
                                                         "auto_continue": True, "continue_week_left_pct": None,
                                                         "ts": "2026-11-24T10:00:03.000Z"}])
    assert ac.effective(off_board, sess(off_board)) == (False, 0)
    assert ac.effective(on_session, sess(on_session)) == (True, 0)


# ---- D8: continue_plan on the example board

def test_d8_waiting_before_the_due_time():
    """D8: at 19:00 the example plan is waiting, at 20:31 (limit_until plus MARGIN), with the windows and week."""
    b = board_of(EXAMPLE)
    plan = ac.continue_plan(b, sess(b), NOW)
    assert plan["state"] == "waiting", plan
    assert same_instant(plan["at"], "2026-11-24T20:31:00Z"), plan
    assert plan["windows"] == ["five_hour"], plan
    assert plan["reason"] is None, plan
    assert plan["week_left"] == pytest.approx(0.5, abs=1e-9), plan
    assert plan["week_left_pct"] == 20, plan


def test_d8_the_at_is_margin_after_the_limit_until():
    """D8: at is limit_until plus MARGIN_SECONDS (the constant of the module)."""
    b = board_of(EXAMPLE)
    plan = ac.continue_plan(b, sess(b), NOW)
    assert epoch(plan["at"]) == pytest.approx(limit_until(sess(b), b, NOW) + ac.MARGIN_SECONDS, abs=1e-6)


def test_d8_due_after_the_at():
    """D8: at 20:31:30 the same plan is due, with the same keys."""
    plan = plan_of(EXAMPLE, "2026-11-24T20:31:30Z")
    assert plan["state"] == "due", plan
    assert same_instant(plan["at"], "2026-11-24T20:31:00Z"), plan


def test_d8_off_when_the_board_is_off_and_no_override():
    """D8: board setting false and override None gives off, with the other keys as in the first case."""
    b = board_of([e for e in EXAMPLE if e is not AUTO_ON] + [dict(AUTO_ON, value=False)])
    plan = ac.continue_plan(b, sess(b), NOW)
    assert plan["state"] == "off", plan
    assert same_instant(plan["at"], "2026-11-24T20:31:00Z"), plan
    assert plan["windows"] == ["five_hour"] and plan["week_left_pct"] == 20, plan


def test_d8_session_override_true_turns_on_a_board_off_setting():
    """D8: board false and session true gives waiting."""
    on = {"type": "session_continue_settings", "session": W1, "auto_continue": True,
          "continue_week_left_pct": None, "ts": "2026-11-24T10:05:00.000Z"}
    b = board_of([e for e in EXAMPLE if e is not AUTO_ON] + [dict(AUTO_ON, value=False), on])
    assert ac.continue_plan(b, sess(b), NOW)["state"] == "waiting"


def test_d8_session_override_false_turns_off_a_board_on_setting():
    """D8: board true and session false gives off."""
    off = {"type": "session_continue_settings", "session": W1, "auto_continue": False,
           "continue_week_left_pct": None, "ts": "2026-11-24T10:05:00.000Z"}
    b = board_of(EXAMPLE + [off])
    assert ac.continue_plan(b, sess(b), NOW)["state"] == "off"


def test_d8_weekly_low_for_the_session_pct_skips():
    """D8: a session pct of 60 with week_left 0.5 at 20:31:30 gives skipped, weekly_low, week_left_pct 60."""
    over = {"type": "session_continue_settings", "session": W1, "auto_continue": None,
            "continue_week_left_pct": 60, "ts": "2026-11-24T10:05:00.000Z"}
    plan = plan_of(EXAMPLE + [over], "2026-11-24T20:31:30Z")
    assert plan["state"] == "skipped" and plan["reason"] == "weekly_low", plan
    assert plan["week_left"] == pytest.approx(0.5, abs=1e-9) and plan["week_left_pct"] == 60, plan


def test_d8_the_weekly_rule_is_strictly_more_than_pct():
    """D8: seven_day at exactly 0.8 (week_left 0.2) with pct 20 is skipped as weekly_low."""
    seven = rate("2026-11-24T18:00:00Z", "seven_day", "allowed", 0.8, "2026-11-28T00:00:00Z")
    plan = plan_of([e if e is not SEVEN else seven for e in EXAMPLE], "2026-11-24T20:31:30Z")
    assert plan["state"] == "skipped" and plan["reason"] == "weekly_low", plan


def test_d8_no_seven_day_is_weekly_unknown_and_pct_zero_is_due():
    """D8: no seven_day on record at 20:31:30 gives skipped, weekly_unknown; with pct 0 the same board is due."""
    no_week = [e for e in EXAMPLE if e is not SEVEN]
    plan = plan_of(no_week, "2026-11-24T20:31:30Z")
    assert plan["state"] == "skipped" and plan["reason"] == "weekly_unknown", plan
    pct0 = {"type": "setting", "key": "continue_week_left_pct", "value": 0, "ts": "2026-11-24T10:00:04.000Z"}
    assert plan_of(no_week + [pct0], "2026-11-24T20:31:30Z")["state"] == "due"


def test_d8_a_low_week_before_the_at_leaves_waiting_alone():
    """D8: before at, a low week does not change waiting; only week_left shows it."""
    low = rate("2026-11-24T18:00:00Z", "seven_day", "allowed", 0.9, "2026-11-28T00:00:00Z")
    plan = plan_of([e if e is not SEVEN else low for e in EXAMPLE], NOW_ISO)
    assert plan["state"] == "waiting", plan
    assert plan["week_left"] == pytest.approx(0.1, abs=1e-9), plan


def test_d8_an_infinite_limit_is_waiting_report():
    """D8: a limit with no known reset (D5) gives waiting_report with at None."""
    b = board_of([SESSION_NEW, SESSION_STATE, ERROR, AUTO_ON, PCT_20])
    plan = ac.continue_plan(b, sess(b), NOW)
    assert plan["state"] == "waiting_report" and plan["at"] is None, plan


def test_d8_at_uses_the_error_ts_when_the_limit_until_is_none():
    """D8: with the five_hour report allowed at 18:10:00 (limit_until None), at is the error ts plus MARGIN, so the
    plan at 18:10:30 is due with at 18:01:05."""
    allowed = rate("2026-11-24T18:10:00Z", "five_hour", "allowed", 0.2, "2026-11-24T20:30:00Z")
    events = [SESSION_NEW, SESSION_STATE, SEVEN, ERROR, AUTO_ON, PCT_20, allowed]
    plan = plan_of(events, "2026-11-24T18:10:30Z")
    assert plan["state"] == "due", plan
    assert same_instant(plan["at"], "2026-11-24T18:01:05Z"), plan


# ---- D9: no plan

@pytest.mark.parametrize("name,events", [
    ("no error", [e for e in EXAMPLE if e is not ERROR]),
    ("API Error 500", [e if e is not ERROR else dict(ERROR, text="API Error: 500") for e in EXAMPLE]),
    ("claude ended", [e if e is not ERROR else dict(ERROR, text="claude ended") for e in EXAMPLE]),
    ("screen session", [dict(SESSION_NEW, kind="screen") if e is SESSION_NEW else e for e in EXAMPLE]),
])
def test_d9_no_plan_without_a_usage_limit_error_or_for_a_screen_session(name, events):
    """D9: continue_plan is None when there is no error, a non-limit error, or the session is a screen session."""
    b = board_of(events)
    assert ac.continue_plan(b, sess(b), NOW) is None, name


# ---- D10: once per limit hit

def test_d10_a_skipped_decision_for_this_error_holds_at_any_time_and_setting():
    """D10: auto_continue_last skipped (weekly_low) for the same error ts gives skipped at any time and with Off."""
    events = EXAMPLE + [SKIPPED]
    for now_iso in ("2026-11-24T19:00:00Z", "2026-11-24T20:31:30Z", "2026-11-24T23:00:00Z"):
        plan = plan_of(events, now_iso)
        assert plan["state"] == "skipped" and plan["reason"] == "weekly_low", (now_iso, plan)
    off = [dict(AUTO_ON, value=False) if e is AUTO_ON else e for e in events]
    plan = plan_of(off, "2026-11-24T20:31:30Z")
    assert plan["state"] == "skipped" and plan["reason"] == "weekly_low", plan


def test_d10_a_sent_decision_for_this_error_gives_sent():
    """D10: auto_continue_last sent for the same error ts gives state sent."""
    assert plan_of(EXAMPLE + [SENT], "2026-11-24T20:40:00Z")["state"] == "sent"


# ---- D11: no loops

REPEAT_ERROR = {"type": "session_error", "name": "w1", "text": LIMIT, "ts": "2026-11-24T20:33:00Z"}
REPEAT_ERROR_LATE = {"type": "session_error", "name": "w1", "text": LIMIT, "ts": "2026-11-24T20:45:00Z"}
FIVE_LATER = rate("2026-11-24T20:44:00Z", "five_hour", "rejected", 1, "2026-11-24T21:30:00Z")
SENT_20_31 = dict(SENT, ts="2026-11-24T20:31:00Z")
SKIPPED_20_31 = dict(SKIPPED, ts="2026-11-24T20:31:00Z")


def test_d11_a_limit_hit_within_the_repeat_window_after_a_sent_continue_is_skipped_repeat():
    """D11: sent at 20:31:00 and a new limit error at 20:33:00 (under REPEAT_SECONDS) give skipped, repeat."""
    events = [e for e in EXAMPLE if e is not ERROR] + [SENT_20_31, REPEAT_ERROR]
    plan = plan_of(events, "2026-11-24T20:34:00Z")
    assert plan["state"] == "skipped" and plan["reason"] == "repeat", plan


def test_d11_after_the_repeat_window_the_windows_decide():
    """D11: the same sent continue and a new error at 20:45:00 give waiting or due as the windows say."""
    events = [e for e in EXAMPLE if e is not ERROR] + [SENT_20_31, REPEAT_ERROR_LATE, FIVE_LATER]
    plan = plan_of(events, "2026-11-24T20:46:00Z")
    assert plan["state"] == "waiting", plan
    assert same_instant(plan["at"], "2026-11-24T21:31:00Z"), plan


def test_d11_the_repeat_rule_does_not_apply_after_a_skipped_decision():
    """D11: when the last outcome was skipped, a new error 2 minutes later is planned as the windows say."""
    events = [e for e in EXAMPLE if e is not ERROR] + [SKIPPED_20_31, REPEAT_ERROR, FIVE_LATER]
    plan = plan_of(events, "2026-11-24T20:34:00Z")
    assert plan["state"] == "waiting" and plan["reason"] is None, plan


# ---- D12: schedule_continue on a Server

def live_events(now):
    """The example board logged with times shifted so that its plan is due now (D12)."""
    def t(s):
        return iso(now + s)
    return [
        dict(SESSION_NEW, ts=t(-3600)),
        dict(SESSION_STATE, ts=t(-3600)),
        rate(t(-150), "five_hour", "rejected", 1, t(-60)),
        rate(t(-150), "seven_day", "allowed", 0.5, t(3 * 86400)),
        {"type": "session_error", "name": "w1", "text": LIMIT, "ts": t(-120)},
        {"type": "setting", "key": "auto_continue", "value": True, "ts": t(-3600)},
        {"type": "setting", "key": "continue_week_left_pct", "value": 20, "ts": t(-3600)},
    ]


def continue_server(tmp_path, events):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    server = Server(Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1",
                           frontend_dist=dist))
    for e in events:
        server.log.append(dict(e))
    return server


class Recorder:
    """A push_peer stand-in: records each call and answers ok."""

    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    async def __call__(self, name, text, meta):
        self.calls.append((name, text, meta))
        return self.ok


def run_schedule(server, calls=1, settle=0.5):
    """Call schedule_continue `calls` times inside a running loop, letting each task run."""
    async def main():
        for _ in range(calls):
            ac.schedule_continue(server)
            await asyncio.sleep(settle)
    asyncio.run(main())


def logged(server, kind):
    return [strip_ts(e) for e in server.log.events if e.get("type") == kind]


def alerts_logged(server):
    return logged(server, "alert")


def decided(server):
    return logged(server, "session_auto_continue")


def expected_alert():
    return {"type": "alert", "to": "w1", "kind": "usage_reset", "text": CONTINUE_TEXT_SPEC, "delivery": "peer"}


def test_d12_one_call_sends_once_and_logs_the_alert_and_the_decision(tmp_path, monkeypatch):
    """D12: a due plan calls push_peer once with CONTINUE_TEXT and kind usage_reset, logs the alert and a sent
    decision with the error's ts, windows five_hour and week_left 0.5; a second call sends nothing."""
    now = time.time()
    server = continue_server(tmp_path, live_events(now))
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    run_schedule(server, calls=1)
    assert rec.calls == [("w1", CONTINUE_TEXT_SPEC, {"kind": "usage_reset"})], rec.calls
    assert alerts_logged(server) == [expected_alert()], alerts_logged(server)
    d = decided(server)
    assert len(d) == 1 and (d[0]["outcome"], d[0]["error_ts"], d[0]["windows"]) == (
        "sent", iso(now - 120), ["five_hour"]), d
    assert d[0]["week_left"] == pytest.approx(0.5, abs=1e-9), d
    run_schedule(server, calls=1)
    assert len(rec.calls) == 1 and len(decided(server)) == 1


BLOCKERS = [
    ("reloading", lambda s: s.reloading.add("w1"), lambda s: s.reloading.discard("w1")),
    ("busy", lambda s: s.busy.__setitem__("w1", "reload"), lambda s: s.busy.pop("w1", None)),
    ("compact_pending", lambda s: s.compact_pending.add("w1"), lambda s: s.compact_pending.discard("w1")),
    ("continue_pending", lambda s: setattr(s, "continue_pending", {"w1"}),
     lambda s: setattr(s, "continue_pending", set())),
    ("pending_alert", lambda s: s.pending_alerts.append({"to": W1, "kind": "x", "text": "t", "ids": [],
                                                         "since": time.monotonic()}),
     lambda s: s.pending_alerts.clear()),
]


@pytest.mark.parametrize("name,block,unblock", BLOCKERS, ids=[b[0] for b in BLOCKERS])
def test_d12_a_blocking_state_sends_nothing_until_it_clears(tmp_path, monkeypatch, name, block, unblock):
    """D12: while w1 is reloading, busy, compact pending, continue pending or has a pending alert, nothing is sent
    or logged; once the condition is gone the next call sends once."""
    now = time.time()
    server = continue_server(tmp_path, live_events(now))
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    block(server)
    run_schedule(server, calls=2)
    assert rec.calls == [] and alerts_logged(server) == [] and decided(server) == [], (name, decided(server))
    unblock(server)
    run_schedule(server, calls=1)
    assert len(rec.calls) == 1 and alerts_logged(server) == [expected_alert()], name


def test_d12_a_queued_send_to_w1_holds_the_continue(tmp_path, monkeypatch):
    """D12: an item in w1's send queue in state queued holds the continue; once it is sent the next call sends."""
    now = time.time()
    server = continue_server(tmp_path, live_events(now))
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    server.log.append({"type": "user_send", "id": "q1", "to": W1, "text": "hi", "ts": iso(now - 30)})
    run_schedule(server, calls=1)
    assert rec.calls == [] and decided(server) == [], decided(server)
    server.log.append({"type": "user_send_state", "id": "q1", "state": "sent", "ts": iso(now - 10)})
    run_schedule(server, calls=1)
    assert len(rec.calls) == 1, rec.calls


def test_d12_push_peer_false_logs_nothing_and_the_next_call_tries_again(tmp_path, monkeypatch):
    """D12: push_peer returning False logs nothing; the next call tries again and sends."""
    now = time.time()
    server = continue_server(tmp_path, live_events(now))
    rec = Recorder(ok=False)
    monkeypatch.setattr(server, "push_peer", rec)
    run_schedule(server, calls=1)
    assert len(rec.calls) == 1 and alerts_logged(server) == [] and decided(server) == []
    rec.ok = True
    run_schedule(server, calls=1)
    assert len(rec.calls) == 2 and alerts_logged(server) == [expected_alert()]


@pytest.mark.parametrize("state", ["missing", "not_connected"])
def test_d12_a_missing_or_unconnected_link_sends_nothing(tmp_path, monkeypatch, state):
    """D12: with the link missing or not connected, the real push_peer does not send, and nothing is logged."""
    now = time.time()
    server = continue_server(tmp_path, live_events(now))
    if state == "missing":
        monkeypatch.setattr(server, "link", lambda name: None)
    else:
        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=False, questions={},
                                                                         background_tasks=[], running_subagents=[], running_delegates=[]))
    run_schedule(server, calls=1)
    assert alerts_logged(server) == [] and decided(server) == [], (state, decided(server))


def test_d12_a_stopped_session_logs_stopped_once_and_sends_nothing(tmp_path, monkeypatch):
    """D12: a session that is not running, and not reloading or busy, is logged once as skipped, stopped; no send."""
    now = time.time()
    events = [dict(e, running=False, ts=iso(now - 30)) if e.get("type") == "session_state" else e
              for e in live_events(now)]
    server = continue_server(tmp_path, events)
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    run_schedule(server, calls=2)
    assert rec.calls == [], rec.calls
    d = decided(server)
    assert len(d) == 1 and (d[0]["outcome"], d[0]["reason"]) == ("skipped", "stopped"), d


def test_d12_a_weekly_skip_is_logged_once_with_its_reason(tmp_path, monkeypatch):
    """D12: a skipped plan the fold does not hold yet (weekly_low) is logged once; later calls log nothing."""
    now = time.time()
    events = [e if not (e.get("type") == "rate_limit" and e.get("rate_limit_type") == "seven_day")
              else rate(iso(now - 150), "seven_day", "allowed", 0.85, iso(now + 3 * 86400)) for e in live_events(now)]
    server = continue_server(tmp_path, events)
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    run_schedule(server, calls=3)
    assert rec.calls == []
    d = decided(server)
    assert len(d) == 1 and (d[0]["outcome"], d[0]["reason"]) == ("skipped", "weekly_low"), d


@pytest.mark.parametrize("name", ["off", "waiting", "waiting_report", "none"])
def test_d12_off_waiting_report_and_no_plan_log_nothing(tmp_path, monkeypatch, name):
    """D12: plans off, waiting, waiting_report and None log nothing and send nothing."""
    now = time.time()
    base = live_events(now)
    if name == "off":
        events = [dict(e, value=False) if e.get("key") == "auto_continue" else e for e in base]
    elif name == "waiting":
        events = [e if not (e.get("type") == "rate_limit" and e.get("rate_limit_type") == "five_hour")
                  else rate(iso(now - 150), "five_hour", "rejected", 1, iso(now + 3600)) for e in base]
    elif name == "waiting_report":
        events = [e for e in base if not (e.get("type") == "rate_limit")]
    else:
        events = [e for e in base if e.get("type") != "session_error"]
    server = continue_server(tmp_path, events)
    rec = Recorder()
    monkeypatch.setattr(server, "push_peer", rec)
    run_schedule(server, calls=2)
    assert rec.calls == [] and decided(server) == [] and alerts_logged(server) == [], name


# ---- D13 to D15: the HTTP API (a real serve)

def test_d13_settings_accept_the_two_values_and_log_two_setting_events(sdk):
    """D13: POST /api/settings with auto_continue true and continue_week_left_pct 35 answers both values, GET
    returns them too, and two setting events are logged."""
    start(sdk)
    status, body = post(sdk, "/api/settings", {"auto_continue": True, "continue_week_left_pct": 35})
    assert status == 200, body
    assert (body.get("auto_continue"), body.get("continue_week_left_pct")) == (True, 35), body
    got = sdk.get_json("/api/settings")
    assert (got.get("auto_continue"), got.get("continue_week_left_pct")) == (True, 35), got
    keys = [e.get("key") for e in events_of(sdk, "setting")]
    assert keys.count("auto_continue") == 1 and keys.count("continue_week_left_pct") == 1, keys


@pytest.mark.parametrize("bad", [{"continue_week_left_pct": 100}, {"continue_week_left_pct": -1},
                                 {"continue_week_left_pct": 2.5}, {"continue_week_left_pct": "20"},
                                 {"auto_continue": "yes"}, {"auto_continue": 1}])
def test_d13_invalid_setting_values_give_422_and_log_nothing(sdk, bad):
    """D13: out-of-range or wrong-typed values give 422 and log no setting event."""
    start(sdk)
    before = len(events_of(sdk, "setting"))
    status, _ = post(sdk, "/api/settings", bad)
    assert status == 422, (bad, status)
    assert len(events_of(sdk, "setting")) == before, bad


def test_d14_session_continue_settings_logs_and_answers_the_same_body(sdk):
    """D14: POST continue-settings with auto_continue false and pct null answers 200 with that body and logs
    session_continue_settings for w1's stable id."""
    start(sdk)
    _, sid = sdk_new(sdk, name="w1")
    stable = sdk.board()["sessions"]["w1"]["id"]
    status, body = post(sdk, "/api/sessions/w1/continue-settings",
                        {"auto_continue": False, "continue_week_left_pct": None})
    assert status == 200, body
    assert (body.get("auto_continue"), body.get("continue_week_left_pct", "x")) == (False, None), body
    got = [strip_ts(e) for e in events_of(sdk, "session_continue_settings")]
    assert got == [{"type": "session_continue_settings", "session": stable, "auto_continue": False,
                    "continue_week_left_pct": None}], got


def test_d14_other_valid_bodies_answer_200(sdk):
    """D14: {auto_continue null, pct 0} answers 200."""
    start(sdk)
    sdk_new(sdk, name="w1")
    status, body = post(sdk, "/api/sessions/w1/continue-settings", {"auto_continue": None,
                                                                   "continue_week_left_pct": 0})
    assert status == 200, body


def test_d14_unknown_session_is_404(sdk):
    """D14: an unknown session gives 404."""
    start(sdk)
    status, _ = post(sdk, "/api/sessions/nobody/continue-settings", {"auto_continue": None,
                                                                     "continue_week_left_pct": None})
    assert status == 404


def test_d14_screen_session_is_409_with_the_detail(sdk):
    """D14: a screen session s1 gives 409 with detail 's1: Automatic continue needs a runner session'."""
    seed_events(sdk, [dict(SESSION_NEW, kind="screen", name="s1", id="id-s1", screen="flotilla_s1",
                           session_id=None, ts="2026-11-24T10:00:00.000Z")])
    start(sdk)
    status, body = post(sdk, "/api/sessions/s1/continue-settings", {"auto_continue": None,
                                                                    "continue_week_left_pct": None})
    assert status == 409, body
    assert "s1: Automatic continue needs a runner session" in json.dumps(body), body


@pytest.mark.parametrize("bad", [{"auto_continue": None}, {"auto_continue": None, "continue_week_left_pct": 100},
                                 {"auto_continue": "on", "continue_week_left_pct": None}])
def test_d14_missing_or_invalid_keys_are_422(sdk, bad):
    """D14: a missing key, pct 100, or auto_continue 'on' gives 422."""
    start(sdk)
    sdk_new(sdk, name="w1")
    status, _ = post(sdk, "/api/sessions/w1/continue-settings", bad)
    assert status == 422, bad


def test_d15_board_entries_carry_the_four_keys_and_a_plan(sdk):
    """D15: each session in GET /api/board has auto_continue, continue_week_left_pct, auto_continue_last and
    continue_plan; a session with a limit error has a plan dict with a state."""
    now = time.time()
    events = [dict(e, running=False) if e.get("type") == "session_state" else e for e in live_events(now)]
    seed_events(sdk, events)
    start(sdk)
    row = wait_for(lambda: sdk.board()["sessions"].get("w1"), 15, 0.3)
    assert row, sdk.board()
    keys = {k: row.get(k, ABSENT) for k in ("auto_continue", "continue_week_left_pct", "auto_continue_last",
                                             "continue_plan")}
    assert ABSENT not in keys.values(), keys
    plan = row["continue_plan"]
    assert isinstance(plan, dict) and plan.get("state") in ("waiting", "due", "skipped", "sent", "waiting_report"), plan


# ---- D24: the contract line and the constants

def test_d24_contract_has_the_usage_reset_line_after_the_overdue_line():
    """D24: prompts/contract-mcp.md lists the usage_reset block after the overdue line, with the spec's wording."""
    lines = (REPO / "prompts" / "contract-mcp.md").read_text().splitlines()
    want = ('* `<flotilla-alert kind="usage_reset">`: a usage limit ended your last turn and has reset since; '
            "flotilla's Automatic continue sends this so you carry on with the work you were doing. No reply needed.")
    overdue = next(i for i, line in enumerate(lines) if line.startswith('* `<flotilla-alert kind="overdue">`'))
    assert want in lines, [line for line in lines if "usage_reset" in line]
    assert lines.index(want) > overdue


def test_d24_continue_text_and_alert_kind_are_the_spec_values():
    """D24: CONTINUE_TEXT is the spec's sentence and ALERT_KIND is usage_reset."""
    assert ac.CONTINUE_TEXT == CONTINUE_TEXT_SPEC
    assert ac.ALERT_KIND == "usage_reset"


# ---- D25: the docs

def test_d25_behaviour_doc_states_the_automatic_continue_rules():
    """D25: docs/behaviour.md has the Sessions bullet's exception and an Automatic continue bullet with Off by default."""
    text = (REPO / "docs" / "behaviour.md").read_text()
    assert "never auto-continued, except a usage-limit error by Automatic continue" in text
    bullet = [line for line in text.splitlines() if "Automatic continue" in line and line.lstrip().startswith("-")]
    assert bullet and any("Off" in line for line in bullet), bullet


def test_d25_api_doc_names_the_routes_events_and_env_variables():
    """D25: docs/api.md documents the settings keys, the continue-settings route, the two events and the two env
    variables."""
    text = (REPO / "docs" / "api.md").read_text()
    for needle in ("continue_week_left_pct", "/continue-settings", "session_continue_settings",
                   "session_auto_continue", "FLOTILLA_CONTINUE_MARGIN_SECONDS", "FLOTILLA_CONTINUE_REPEAT_SECONDS"):
        assert needle in text, needle


def test_d25_design_and_decisions_docs_mention_automatic_continue():
    """D25: docs/design.md has a paragraph on Automatic continue, and docs/decisions.md says why it is an alert."""
    assert "Automatic continue" in (REPO / "docs" / "design.md").read_text()
    decisions = (REPO / "docs" / "decisions.md").read_text()
    assert "Automatic continue" in decisions and "alert" in decisions


# ---- D28: callers

def test_poll_schedules_compact_continue_reload_then_hibernate(tmp_path, monkeypatch):
    """Check the order of the lifecycle actions dispatched by a poll."""
    server = continue_server(tmp_path, [])
    server.files.polled = True
    calls = []
    for path in (
        "flotilla.lifecycle.snapshots.schedule_compact",
        "flotilla.server.schedule_continue",
        "flotilla.server.schedule_auto_reload",
        "flotilla.server.schedule_auto_hibernate",
    ):
        monkeypatch.setattr(path, lambda srv, action=path.split(".")[-1]: calls.append((action, srv)))
    asyncio.run(server.poll())
    assert calls == [(f"schedule_{name}", server) for name in ("compact", "continue", "auto_reload", "auto_hibernate")]


def test_d28_fold_of_a_log_without_the_new_events_only_adds_the_default_keys():
    """Preserve unrelated settings and apply both continue defaults to older logs."""
    settings = board_of([SESSION_NEW, SESSION_STATE, ERROR, FIVE])["settings"]
    expected = {
        "auto_continue": False,
        "continue_week_left_pct": 0,
        "auto_background_minutes": 0,
        "compact_context_tokens": 0,
        "auto_reload": False,
        "auto_hibernate": False,
        "auto_hibernate_minutes": 240,
        "new_message_alert": False,
        "new_message_alert_minutes": 5,
        "delegate_agy": True,
        "native_spawn": "allow",
        "guardrails": "off",
        "codebase_memory": True,
        "rtk_filter": False,
        "resource_mode": "alert",
        "resource_warn_mem_pct": 15,
        "resource_warn_swap_gib": 8,
        "resource_warn_load": 1.5,
        "resource_warn_rss_pct": 25,
        "resource_warn_cpu_pct": 50,
        "resource_critical_mem_pct": 5,
        "resource_critical_swap_gib": 32,
        "resource_critical_load": 4,
        "resource_auto_stop": False,
    }
    assert {key: settings[key] for key in expected} == expected


def test_d9_precondition_limit_regex_matches_the_example_text_only():
    """D9 (precondition for D6 and D9): LIMIT_ERROR_RE matches the example limit text and not the API 500 text."""
    assert LIMIT_ERROR_RE.search(LIMIT)
    assert not LIMIT_ERROR_RE.search("API Error: 500")


@pytest.mark.parametrize("weekly", [None, dict(SEVEN, utilization=1)])
def test_allow_continue_default_plan_ignores_missing_or_exhausted_week(weekly):
    """D2: A due nonweekly error uses the implicit 0% weekly threshold."""
    events = [SESSION_NEW, SESSION_STATE, FIVE, ERROR, AUTO_ON]
    if weekly is not None:
        events.append(weekly)
    plan = plan_of(events, "2026-11-24T20:31:30Z")
    assert (plan["state"], plan["week_left_pct"], plan["windows"]) == (
        "due", 0, ["five_hour"],
    ), plan


def seed_shortcut(flotilla, *, over=None, screen=False, error=LIMIT, on=None):
    """Seed a stable Board session and optionally its current limit and saved settings."""
    now = time.time()
    at = iso(now - 120)
    session = dict(SESSION_NEW, name="worker", ts=iso(now - 600))
    if screen:
        session["kind"] = "screen"
    events = [
        session,
        rate(iso(now - 200), "five_hour", "rejected", 1, iso(now + 3600)),
    ]
    if error is not None:
        events.append(dict(ERROR, name="worker", ts=at, text=error))
    if over is not None:
        events += [dict(PCT_20, ts=iso(now - 500)), dict(OVERRIDE, ts=iso(now - 490))]
    if on is not None:
        events.append(dict(AUTO_ON, ts=iso(now - 480), value=on))
    seed_events(flotilla, events)
    start(flotilla)
    return at


@pytest.mark.parametrize("weekly", [None, 35])
def test_allow_continue_sets_only_on_and_is_idempotent(sdk, weekly):
    """D1/D4: The shortcut preserves null or custom weekly override, including on repeat."""
    at = seed_shortcut(sdk, over=weekly)
    name = "worker"
    before = sdk.board()["sessions"][name]
    settings = sdk.get_json("/api/settings")
    assert (settings["auto_continue"], settings["continue_week_left_pct"]) == (
        False, 20 if weekly is not None else 0,
    )
    assert before["continue_plan"]["state"] == "off"
    prior = events_of(sdk, "session_continue_settings")
    path = f"/api/sessions/{name}/allow-auto-continue"
    expected = {"auto_continue": True, "continue_week_left_pct": weekly}
    assert post(sdk, path, {"error_ts": at}) == (200, expected)
    assert post(sdk, path, {"error_ts": at}) == (200, expected)
    after = sdk.board()["sessions"][name]
    assert (after["auto_continue"], after["continue_week_left_pct"]) == (True, weekly)
    assert after["continue_plan"]["state"] == "waiting", after
    assert after["error"] == before["error"]
    assert sdk.get_json("/api/settings") == settings
    assert [strip_ts(e) for e in events_of(sdk, "session_continue_settings")[len(prior):]] == [
        {"type": "session_continue_settings", "session": W1, **expected},
    ]
    assert events_of(sdk, "user_send") == []


@pytest.mark.parametrize("case", ["screen", "crash", "cleared", "changed", "inherited-on"])
def test_allow_continue_revalidates_the_current_limit(sdk, case):
    """D5: Only the current eligible non-screen usage error can enable the override."""
    at = seed_shortcut(
        sdk, screen=case == "screen",
        error={"crash": "API 500", "cleared": None}.get(case, LIMIT),
        on=True if case == "inherited-on" else None,
    )
    if case == "changed":
        at = iso(epoch(at) - 60)
    assert post(sdk, "/api/sessions/worker/allow-auto-continue", {"error_ts": at}) == (
        409, {"detail": "worker: this usage-limit error is no longer eligible for Automatic continue"},
    )
    assert events_of(sdk, "session_continue_settings") == []


def test_allow_continue_checks_request_shape_and_unknown_session(sdk):
    """D5: The shortcut validates timestamps, request origin and existing session identity."""
    at = seed_shortcut(sdk)
    path = "/api/sessions/worker/allow-auto-continue"
    for bad in ({}, {"error_ts": None}, {"error_ts": 1}, {"error_ts": "now"}):
        assert post(sdk, path, bad)[0] == 422, bad
    assert post(sdk, "/api/sessions/nobody/allow-auto-continue", {"error_ts": at}) == (
        404, {"detail": "unknown session nobody"},
    )
    assert sdk.post_json(path, {"error_ts": at}, origin="https://elsewhere.invalid")[0] == 403
    assert events_of(sdk, "session_continue_settings") == []


def test_allow_continue_refuses_replaced_error_when_clock_sample_repeats(tmp_path, monkeypatch):
    """D5: A replacement limit error invalidates the old shortcut even in the same clock tick."""
    monkeypatch.setattr("flotilla.log.now_ts", lambda: "2026-11-27T00:00:00.000Z")
    log = EventLog(tmp_path / "events.sqlite3")
    server = SimpleNamespace(log=log, settings=lambda *_: {"model": "claude-opus-4-6"})
    try:
        log.append(dict(SESSION_NEW, name="worker"))
        log.append({"type": "session_error", "name": "worker", "text": LIMIT, "error_id": "first"})
        session = log.board["sessions"]["worker"]
        previous_stamp = session["error"]["ts"]
        replacement = "You've hit your 7-day limit"
        log.append({"type": "session_error", "name": "worker", "text": replacement, "error_id": "second"})
        assert session["error"]["text"] == replacement
        prior_events = log.events.copy()

        shortcut = getattr(ac, "allow_auto_continue", None)
        assert callable(shortcut), "the Automatic continue shortcut must be available"
        with pytest.raises(
            Refused, match=r"^worker: this usage-limit error is no longer eligible for Automatic continue$",
        ):
            shortcut(server, "worker", previous_stamp)
        assert log.events == prior_events
        assert session["auto_continue"] is None
    finally:
        log.db.close()
