"""specs/usage-checked.md D1-D4: GET /api/usage-left gives, per window, "checked" (the last report serve received,
kept in memory only) beside "updated" (the last logged change)."""

import re
import time
import uuid

from conftest import needs_screen, wait_for
from ctl_fixtures import events_of
from flotilla.coordination.messages import epoch
from flotilla.sdk import take_rate_limit
from flotilla.server import Config, Server
from flotilla.usage.usage_left import usage_left
from sdk_fixtures import emit, rate_limit_event, sdk, sdk_new, start  # noqa: F401
from test_alert_fixes import make_server

ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$")
SLACK = 0.002  # the ISO times carry milliseconds; a truncated time may sit up to 1 ms before the bracket


def report(utilization, status="allowed", kind="seven_day", resets_at=1795500000):
    """One rate_limit line as the runner sends it to serve (one per window)."""
    return {"type": "rate_limit", "rate_limit_type": kind, "status": status, "utilization": utilization,
            "resets_at": resets_at}


def timed(server, line, session):
    """Feed one report to serve; return the (start, end) wall-clock seconds around it."""
    t0 = time.time()
    take_rate_limit(server, line, session)
    return t0, time.time()


def within(iso, span):
    assert isinstance(iso, str) and ISO.match(iso), iso
    t = epoch(iso)
    assert span[0] - SLACK <= t <= span[1] + SLACK, (iso, span)


def limit(server, kind="seven_day"):
    got = {item["type"]: item for item in usage_left(server).get("limits", [])}
    assert kind in got, usage_left(server)
    return got[kind]


def logged(server, kind="seven_day"):
    return [e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == kind]


def add_session(server, tmp_path, name):
    board_id = uuid.uuid4().hex
    server.log.append({"ts": "2026-11-15T22:00:02.000Z", "type": "session_new", "id": board_id, "name": name,
                       "agent": "claude", "screen": f"flotilla_{name}", "dir": str(tmp_path / name),
                       "session_id": str(uuid.uuid4()), "role": "worker"})
    return board_id


# ---- D1

def test_report_under_a_point_sets_checked_but_not_updated(tmp_path):
    """D1: seven_day at 0.50, then 1 s later at 0.502: one rate_limit event is logged; the limit's updated is the
    first report's time and checked is the time serve took the second one, in the same ISO format."""
    server, sid = make_server(tmp_path)
    first = timed(server, report(0.50), sid)
    time.sleep(1.0)
    second = timed(server, report(0.502), sid)
    assert len(logged(server)) == 1, logged(server)
    got = limit(server)
    assert got["updated"] == logged(server)[0]["ts"]
    within(got["updated"], first)
    within(got["checked"], second)
    assert len(got["checked"]) == len(got["updated"]) and got["checked"][-1] == got["updated"][-1], got


@needs_screen
def test_usage_left_route_has_checked_after_an_unlogged_report(sdk):
    """D1: through a real serve and runner: seven_day at 0.50, then 0.502 a second later: one rate_limit event for
    seven_day, and GET /api/usage-left gives updated = that event's time and checked = when serve got the second."""
    start(sdk)
    n, sid = sdk_new(sdk)

    def info(seven):
        w = {"seven_day": {"status": "allowed", "utilization": seven, "resetsAt": 1795500000}}
        return {"status": "allowed", "rateLimitType": "seven_day", "utilization": None, "resetsAt": 1795500000,
                "unifiedWindows": w}

    def seven_events():
        return [e for e in events_of(sdk, "rate_limit") if e.get("rate_limit_type") == "seven_day"]

    def seven():
        return {i["type"]: i for i in sdk.get_json("/api/usage-left").get("limits", [])}.get("seven_day")

    emit(sdk, sid, rate_limit_event(sid, info(0.50)))
    assert wait_for(lambda: seven_events(), 10, 0.2), sdk.get_json("/api/usage-left")
    time.sleep(1.0)
    t0 = time.time()
    emit(sdk, sid, rate_limit_event(sid, info(0.502)))
    got = wait_for(lambda: (s := seven()) and s.get("checked") and s["checked"] != s["updated"] and s, 10, 0.2)
    t1 = time.time()
    assert got, seven()
    time.sleep(1.0)
    events = seven_events()
    assert len(events) == 1, events
    assert got["updated"] == events[0]["ts"]
    within(got["checked"], (t0, t1))
    assert epoch(got["checked"]) > epoch(got["updated"])


# ---- D2

def test_report_moving_a_point_sets_updated_and_checked_to_its_time(tmp_path):
    """D2: after 0.50, a report at 0.52 (two points) is logged and sets both updated and checked to its time."""
    server, sid = make_server(tmp_path)
    timed(server, report(0.50), sid)
    time.sleep(0.05)
    span = timed(server, report(0.52), sid)
    assert len(logged(server)) == 2, logged(server)
    got = limit(server)
    within(got["updated"], span)
    assert got["checked"] == got["updated"] == logged(server)[-1]["ts"]


def test_report_with_new_status_sets_updated_and_checked_to_its_time(tmp_path):
    """D2: after 0.50 allowed, a report at 0.50 allowed_warning (status changed) is logged and sets both updated and
    checked to its time."""
    server, sid = make_server(tmp_path)
    timed(server, report(0.50), sid)
    time.sleep(0.05)
    span = timed(server, report(0.50, status="allowed_warning"), sid)
    assert len(logged(server)) == 2, logged(server)
    got = limit(server)
    within(got["updated"], span)
    assert got["checked"] == got["updated"] == logged(server)[-1]["ts"]


def test_checks_are_kept_per_window_type(tmp_path):
    """D2: a report for one window type sets checked for that type only."""
    server, sid = make_server(tmp_path)
    timed(server, report(0.50, kind="seven_day"), sid)
    timed(server, report(0.30, kind="five_hour", resets_at=1795000000), sid)
    time.sleep(0.05)
    span = timed(server, report(0.502, kind="seven_day"), sid)
    within(limit(server, "seven_day")["checked"], span)
    five = limit(server, "five_hour")
    assert five["checked"] == five["updated"] == logged(server, "five_hour")[0]["ts"]
    assert server.rate_limit_checked["seven_day"] == limit(server, "seven_day")["checked"]


# ---- D3

def test_checked_is_not_logged(tmp_path):
    """D3: an unlogged report adds no event to the log, and no logged event carries the check time."""
    server, sid = make_server(tmp_path)
    timed(server, report(0.50), sid)
    count = len(server.log.events)
    time.sleep(0.05)
    timed(server, report(0.502), sid)
    checked = limit(server)["checked"]
    assert len(server.log.events) == count
    assert not any("checked" in e or checked in map(str, e.values()) for e in server.log.events), \
        [e for e in server.log.events if e["type"] == "rate_limit"]


def test_restart_clears_checked_and_keeps_updated(tmp_path):
    """D3: a new serve on the same home has checked null for every window and the same updated; the next report
    sets checked again."""
    server, sid = make_server(tmp_path)
    timed(server, report(0.50), sid)
    time.sleep(0.05)
    timed(server, report(0.502), sid)
    before = limit(server)
    assert before["checked"] and before["checked"] != before["updated"], before

    again = Server(Config(home=server.config.home, claude_home=server.config.claude_home,
                          harness=server.config.harness, port=0, bind="127.0.0.1",
                          frontend_dist=server.config.frontend_dist))
    after = limit(again)
    assert after["checked"] is None
    assert after["updated"] == before["updated"]
    assert all(item["checked"] is None for item in usage_left(again)["limits"]), usage_left(again)
    assert again.rate_limit_checked == {}

    span = timed(again, report(0.503), sid)
    got = limit(again)
    within(got["checked"], span)
    assert got["updated"] == before["updated"]


# ---- D4

def test_report_from_another_session_counts_as_check(tmp_path):
    """D4: session w1 reports seven_day 0.50; session w2 reports 0.502: updated stays w1's report time, checked is
    the time of w2's report."""
    server, w1 = make_server(tmp_path)
    w2 = add_session(server, tmp_path, "w2")
    first = timed(server, report(0.50), w1)
    time.sleep(0.05)
    second = timed(server, report(0.502), w2)
    assert len(logged(server)) == 1, logged(server)
    got = limit(server)
    within(got["updated"], first)
    within(got["checked"], second)


@needs_screen
def test_subscribe_reply_limits_count_as_check_after_restart(sdk):
    """D4 (with D3): after a serve restart, the last known limits in the runner's subscribe reply set checked to the
    time serve took them, while updated stays the logged report's time."""
    start(sdk)
    n, sid = sdk_new(sdk)
    w = {"seven_day": {"status": "allowed", "utilization": 0.50, "resetsAt": 1795500000}}
    emit(sdk, sid, rate_limit_event(sid, {"status": "allowed", "rateLimitType": "seven_day", "utilization": None,
                                          "resetsAt": 1795500000, "unifiedWindows": w}))

    def seven():
        return {i["type"]: i for i in sdk.get_json("/api/usage-left").get("limits", [])}.get("seven_day")
    assert wait_for(seven, 10, 0.2), sdk.get_json("/api/usage-left")
    updated = seven()["updated"]
    assert sdk.stop_server() == 0
    t0 = time.time()
    start(sdk)
    got = wait_for(lambda: (s := seven()) and s.get("checked") and s, 20, 0.2)
    t1 = time.time()
    assert got, sdk.get_json("/api/usage-left")
    assert got["updated"] == updated
    within(got["checked"], (t0, t1))
