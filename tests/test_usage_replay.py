"""specs/usage-replay.md R1-R5: a session's replayed rate limit never overwrites the current window.

take_rate_limit(server, line, session_id, replay=False). Subscribe replies pass replay=True.
R1 a replay for a window the board has no reading of is taken as now.
R2 a replay whose resets_at is more than STALE_RESET_SECONDS later than the board's reading is taken as now.
R3a an agreeing replay (would not be logged) sets server.rate_limit_checked only.
R3b a same-window replay that is a point or more higher, or has a worse status, is taken as now.
R3 every other replay is ignored: nothing logged, server.rate_limit_checked untouched.
R4 live reports (replay=False) behave as before.
R5 the rules hold for every driver's window names.
"""

import pytest
from flotilla.coordination.messages import epoch
from flotilla.sdk import take_rate_limit
from test_alert_fixes import make_server

T0 = 1_900_000_000  # a window end well in the future: only the order of reports matters here
DAY = 86400


def report(kind, utilization, resets_at, status="allowed"):
    """One rate_limit line as a runner sends it to serve."""
    return {
        "type": "rate_limit",
        "rate_limit_type": kind,
        "status": status,
        "utilization": utilization,
        "resets_at": resets_at,
    }


def claude_sid(server):
    return server.log.board["sessions"]["w1"]["session_id"]


def logged(server, kind):
    return [e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == kind]


def stored(server, kind):
    return server.log.board["rate_limits"][kind]


def replay(server, line, sid):
    return take_rate_limit(server, line, sid, replay=True)


def seed(server, sid, kind, utilization, resets_at, status="allowed"):
    """A live report that gives the board its reading of `kind`."""
    take_rate_limit(server, report(kind, utilization, resets_at, status), sid)


# ---- R1: no reading yet, so a replay is taken as now


def test_r1_replay_for_window_with_no_board_reading_is_taken(tmp_path):
    """R1: a replay of five_hour, which the board has no reading of, is logged, becomes the board's reading and
    counts as a check of the window."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    assert "five_hour" not in server.log.board["rate_limits"]
    replay(server, report("five_hour", 0.36, T0), sid)
    assert len(logged(server, "five_hour")) == 1
    assert stored(server, "five_hour")["utilization"] == 0.36
    assert epoch(stored(server, "five_hour")["resets_at"]) == T0
    assert server.rate_limit_checked.get("five_hour") is not None


def test_r1_replay_with_no_reset_time_is_taken_when_board_has_no_reading(tmp_path):
    """R1: a replay for a window the board has no reading of is taken even when its resets_at is None (nothing to
    compare against)."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    replay(server, report("seven_day", 0.25, None, "allowed_warning"), sid)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day")["utilization"] == 0.25
    assert stored(server, "seven_day")["status"] == "allowed_warning"


# ---- R2: a newer window than the board's reading is taken as now


def test_r2_replay_of_a_newer_window_is_taken(tmp_path):
    """R2: a replay of seven_day whose resets_at is a day later than the board's reading is logged and replaces it,
    even with a lower utilization."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    replay(server, report("seven_day", 0.02, T0 + DAY), sid)
    assert len(logged(server, "seven_day")) == 2
    assert stored(server, "seven_day")["utilization"] == 0.02
    assert epoch(stored(server, "seven_day")["resets_at"]) == T0 + DAY


def test_r2_replay_just_over_the_slack_later_is_taken(tmp_path):
    """R2: `more than STALE_RESET_SECONDS later` (60 s): a replay 61 s later than the board's reading is taken."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "five_hour", 0.36, T0)
    replay(server, report("five_hour", 0.05, T0 + 61), sid)
    assert len(logged(server, "five_hour")) == 2
    assert stored(server, "five_hour")["utilization"] == 0.05
    assert epoch(stored(server, "five_hour")["resets_at"]) == T0 + 61


# ---- R3: every other replay is ignored altogether


@pytest.mark.parametrize("utilization, status", [(0.12, "allowed"), (0.27, "allowed")])
def test_r3_replay_of_same_window_with_lower_utilization_is_ignored(tmp_path, utilization, status):
    """R3: a replay with the same resets_at, a lower utilization and no worse status is ignored: nothing is logged,
    the board keeps its reading, and server.rate_limit_checked is not touched."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    board_before = dict(stored(server, "seven_day"))
    checked_before = dict(server.rate_limit_checked)
    n_before = len(logged(server, "seven_day"))
    replay(server, report("seven_day", utilization, T0, status), sid)
    assert len(logged(server, "seven_day")) == n_before == 1
    assert stored(server, "seven_day") == board_before
    assert server.rate_limit_checked == checked_before


@pytest.mark.parametrize("old, new", [("rejected", "allowed"), ("allowed_warning", "allowed")])
def test_r3_replay_of_same_window_with_better_status_and_lower_utilization_is_ignored(tmp_path, old, new):
    """R3: a replay with the same resets_at, a better status and a lower utilization is ignored: nothing is logged,
    the board keeps its reading, and server.rate_limit_checked is not touched."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "five_hour", 0.36, T0, old)
    board_before = dict(stored(server, "five_hour"))
    checked_before = dict(server.rate_limit_checked)
    replay(server, report("five_hour", 0.12, T0, new), sid)
    assert len(logged(server, "five_hour")) == 1
    assert stored(server, "five_hour") == board_before
    assert server.rate_limit_checked == checked_before


def test_r3_replay_of_an_older_window_is_ignored(tmp_path):
    """R3: a replay whose resets_at is an hour before the board's reading is ignored."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    board_before = dict(stored(server, "seven_day"))
    checked_before = dict(server.rate_limit_checked)
    replay(server, report("seven_day", 0.01, T0 - 3600), sid)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day") == board_before
    assert server.rate_limit_checked == checked_before


def test_r3_replay_exactly_the_slack_earlier_is_ignored(tmp_path):
    """R3: 60 s earlier is not `more than 60 s later` in R2's sense, so under R3 it is ignored."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "five_hour", 0.36, T0)
    replay(server, report("five_hour", 0.05, T0 - 60), sid)
    assert len(logged(server, "five_hour")) == 1
    assert stored(server, "five_hour")["utilization"] == 0.36


def test_r3_replay_with_no_reset_time_is_ignored_when_board_has_a_reading(tmp_path):
    """R3: a replay whose resets_at is None is ignored when the board has a reading of that window."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    board_before = dict(stored(server, "seven_day"))
    checked_before = dict(server.rate_limit_checked)
    replay(server, report("seven_day", 0.01, None), sid)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day") == board_before
    assert server.rate_limit_checked == checked_before


def test_r3_replay_is_ignored_when_the_board_reading_has_no_reset_time(tmp_path):
    """R3: when the board's reading has resets_at None, a replay is ignored, even one with a reset time."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, None, "allowed_warning")
    board_before = dict(stored(server, "seven_day"))
    checked_before = dict(server.rate_limit_checked)
    replay(server, report("seven_day", 0.02, T0), sid)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day") == board_before
    assert server.rate_limit_checked == checked_before


# ---- R3a: an agreeing replay is a check only


def test_r3a_agreeing_replay_sets_checked_and_logs_nothing(tmp_path):
    """R3a: a replay that agrees with the board's reading (same window, utilization and status) logs no event and
    leaves the board's reading alone, but sets server.rate_limit_checked for the window."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    board_before = dict(stored(server, "seven_day"))
    server.rate_limit_checked.clear()
    count = len(server.log.events)
    replay(server, report("seven_day", 0.36, T0), sid)
    assert len(server.log.events) == count
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day") == board_before
    assert server.rate_limit_checked.get("seven_day") is not None


# ---- R3b: a same-window replay a point or more higher, or with a worse status, is taken


@pytest.mark.parametrize("utilization", [0.37, 0.50])
def test_r3b_same_window_replay_a_point_or_more_higher_is_taken(tmp_path, utilization):
    """R3b: a replay of the board's window (same resets_at, same status) with utilization a point or more higher is
    logged and replaces the board's reading."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    replay(server, report("seven_day", utilization, T0), sid)
    assert len(logged(server, "seven_day")) == 2
    assert stored(server, "seven_day")["utilization"] == utilization


@pytest.mark.parametrize("utilization", [0.365, 0.369])
def test_r3b_same_window_replay_less_than_a_point_higher_agrees_and_counts_as_a_check(tmp_path, utilization):
    """R3a: a replay of the board's window with utilization less than a point higher, and no worse status, agrees
    with the board: nothing is logged, the board keeps its reading, and the window is set in
    server.rate_limit_checked at a time at or after the seed's check."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    board_before = dict(stored(server, "seven_day"))
    checked_seed = server.rate_limit_checked.get("seven_day")
    assert checked_seed is not None
    replay(server, report("seven_day", utilization, T0), sid)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day") == board_before
    assert "seven_day" in server.rate_limit_checked
    assert server.rate_limit_checked["seven_day"] >= checked_seed


@pytest.mark.parametrize("old, new", [("allowed", "allowed_warning"), ("allowed_warning", "rejected"),
                                      ("allowed", "rejected")])
def test_r3b_same_window_replay_with_worse_status_is_taken(tmp_path, old, new):
    """R3b: a replay of the board's window with a worse status (allowed < allowed_warning < rejected), at the same
    utilization, is logged and replaces the board's reading."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "five_hour", 0.36, T0, old)
    replay(server, report("five_hour", 0.36, T0, new), sid)
    assert len(logged(server, "five_hour")) == 2
    assert stored(server, "five_hour")["status"] == new
    assert stored(server, "five_hour")["utilization"] == 0.36


@pytest.mark.parametrize("old, new", [("allowed_warning", "allowed"), ("rejected", "allowed")])
def test_r3b_same_window_replay_with_better_status_and_lower_utilization_is_ignored(tmp_path, old, new):
    """R3b: a replay of the board's window with a better status and a lower utilization is ignored: nothing is
    logged, the board keeps its reading, and server.rate_limit_checked is not touched."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "five_hour", 0.36, T0, old)
    board_before = dict(stored(server, "five_hour"))
    checked_before = dict(server.rate_limit_checked)
    replay(server, report("five_hour", 0.12, T0, new), sid)
    assert len(logged(server, "five_hour")) == 1
    assert stored(server, "five_hour") == board_before
    assert server.rate_limit_checked == checked_before


@pytest.mark.parametrize("first, second", [(0.05, 0.09), (0.09, 0.05)])
def test_r3b_window_reset_during_downtime_keeps_highest_utilization_in_either_order(tmp_path, first, second):
    """R3b: the board's window ended during downtime. Two replays of the new window, in either order (0.05 then 0.09,
    or 0.09 then 0.05), leave the highest utilization, 0.09, with the new resets_at."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    replay(server, report("seven_day", first, T0 + DAY), sid)
    replay(server, report("seven_day", second, T0 + DAY), sid)
    assert stored(server, "seven_day")["utilization"] == 0.09
    assert epoch(stored(server, "seven_day")["resets_at"]) == T0 + DAY


# ---- R4: live reports behave exactly as before


def test_r4_live_report_of_same_window_with_lower_utilization_is_taken(tmp_path):
    """R4: a live report (replay=False, and the default) for the current window is logged and wins, even when its
    utilization is lower than the board's reading."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    take_rate_limit(server, report("seven_day", 0.12, T0), sid, replay=False)
    assert len(logged(server, "seven_day")) == 2
    assert stored(server, "seven_day")["utilization"] == 0.12
    take_rate_limit(server, report("seven_day", 0.20, T0), sid)
    assert len(logged(server, "seven_day")) == 3
    assert stored(server, "seven_day")["utilization"] == 0.20


def test_r4_live_report_of_an_older_window_is_still_dropped(tmp_path):
    """R4: a live report more than STALE_RESET_SECONDS older than the board's reading is dropped, as before."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    seed(server, sid, "seven_day", 0.36, T0)
    take_rate_limit(server, report("seven_day", 0.01, T0 - 3600), sid, replay=False)
    assert len(logged(server, "seven_day")) == 1
    assert stored(server, "seven_day")["utilization"] == 0.36


def test_r4_live_report_for_a_window_with_no_reading_is_taken(tmp_path):
    """R4: a live report for a window the board has no reading of is logged as before."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("five_hour", 0.44, T0), sid, replay=False)
    assert len(logged(server, "five_hour")) == 1
    assert stored(server, "five_hour")["utilization"] == 0.44
    assert server.rate_limit_checked.get("five_hour") is not None


# ---- R5: every driver; Claude's unprefixed window names and a prefixed (agy) one


@pytest.mark.parametrize("kind", ["five_hour", "seven_day", "agy_gemini_5h"])
def test_r5_replay_rules_hold_for_each_window_name_style(tmp_path, kind):
    """R5 (with R1-R3): a replay with the board's window and a lower utilization is ignored; a replay of a newer
    window is taken; a replay of a window with no reading is taken, for Claude's unprefixed names and an
    agy-prefixed one alike."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    # no reading yet: taken (R1)
    replay(server, report(kind, 0.36, T0), sid)
    assert len(logged(server, kind)) == 1
    # same window, lower utilization: ignored (R3)
    replay(server, report(kind, 0.12, T0), sid)
    assert len(logged(server, kind)) == 1
    assert stored(server, kind)["utilization"] == 0.36
    # newer window: taken (R2)
    replay(server, report(kind, 0.02, T0 + DAY), sid)
    assert len(logged(server, kind)) == 2
    assert stored(server, kind)["utilization"] == 0.02
    assert epoch(stored(server, kind)["resets_at"]) == T0 + DAY
