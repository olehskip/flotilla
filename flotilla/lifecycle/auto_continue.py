"""Automatic continue: after a usage limit resets, send a session a notice to continue (spec auto-continue)."""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.coordination.messages import (
    LIMIT_ERROR_RE,
    _limit_driver,
    _limit_fits,
    _ts_epoch,
    epoch,
    limit_state,
)
from flotilla.infra.timing import seconds
from flotilla.lifecycle import lifecycle_policy as _policy
from flotilla.log import format_ts
from flotilla.sdk import schedule_task
from flotilla.telemetry.alarm_base import AlertLifecycle, seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

MARGIN_SECONDS = seconds("FLOTILLA_CONTINUE_MARGIN_SECONDS", 60)
REPEAT_SECONDS = seconds("FLOTILLA_CONTINUE_REPEAT_SECONDS", 600)
CONTINUE_TEXT = "The usage limit that ended your last turn has reset. Continue the work from where it stopped."
ALERT_KIND = "usage_reset"
# week_left is compared with the percent within this, so 1 - 0.7 is not taken for more than 30%
TOLERANCE = 1e-9
BLOCKING_CONTINUE_STATES = ("waiting", "waiting_report", "due")


def is_weekly(limit_key: str) -> bool:
    from flotilla.drivers import DRIVERS

    return DRIVERS[_limit_driver(limit_key)].is_weekly(limit_key)


def week_left(session: dict, board: dict, now_epoch: float) -> float | None:
    shares = []
    for limit_key, event in (board.get("rate_limits") or {}).items():
        if not is_weekly(limit_key) or not _limit_fits(limit_key, session):
            continue
        reset = _ts_epoch(event.get("resets_at"))
        if reset is not None and reset <= now_epoch:
            shares.append(1.0)
            continue
        utilization = event.get("utilization")
        if utilization is None:
            continue
        shares.append(1 - utilization)
    return min(shares) if shares else None


def effective(board: dict, session: dict) -> tuple[bool, int]:
    return bool(_policy.setting(board, session, "auto_continue")), int(
        _policy.setting(board, session, "continue_week_left_pct")
    )


def iso(moment: float) -> str:
    when = datetime.fromtimestamp(moment, UTC)
    if when.microsecond == 0:
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")
    return format_ts(when)


def continue_plan(board: dict, session: dict, now_epoch: float) -> dict | None:
    """Use the error-time windows to recover an elapsed reset when the current limit has cleared."""
    error = session.get("error")
    if (
        error is None
        or session.get("kind") == "screen"
        or not LIMIT_ERROR_RE.search(error["text"])
    ):
        return None
    on, pct = effective(board, session)
    until, windows = limit_state(session, board, now_epoch)
    error_epoch = epoch(error["ts"])
    if until is None:
        # The limit is over: it ended when the windows that held it at the error reset, or at the error when a report
        # cleared it.
        ended, _ = limit_state(session, board, error_epoch)
        until = error_epoch if ended is None or math.isinf(ended) else ended
    at = None if math.isinf(until) else max(until, error_epoch) + MARGIN_SECONDS
    plan = {
        "state": "waiting",
        "at": None if at is None else iso(at),
        "windows": windows,
        "reason": None,
        "week_left": week_left(session, board, now_epoch),
        "week_left_pct": pct,
    }
    last = session.get("auto_continue_last")
    if last is not None and last.get("error_ts") == error["ts"]:
        if last.get("outcome") == "sent":
            return {**plan, "state": "sent"}
        return {**plan, "state": "skipped", "reason": last.get("reason")}
    if not on:
        return {**plan, "state": "off"}
    if (
        last is not None
        and last.get("outcome") == "sent"
        and error_epoch - epoch(last["ts"]) < REPEAT_SECONDS
    ):
        return {**plan, "state": "skipped", "reason": "repeat"}
    if at is None:
        return {**plan, "state": "waiting_report"}
    if now_epoch < at:
        return plan
    if pct > 0:
        if plan["week_left"] is None:
            return {**plan, "state": "skipped", "reason": "weekly_unknown"}
        if plan["week_left"] <= pct / 100 + TOLERANCE:
            return {**plan, "state": "skipped", "reason": "weekly_low"}
    return {**plan, "state": "due"}


def session_plan(
    server: Server, name: str, session: dict, now_epoch: float
) -> dict | None:
    model = server.settings(name, session)["model"]
    return continue_plan(server.log.board, {**session, "model": model}, now_epoch)


def matching_error_plan(
    server: Server, name: str, session: dict, error_ts: str
) -> dict | None:
    error = session.get("error")
    if error is None or error["ts"] != error_ts:
        return None
    return session_plan(server, name, session, time.time())


def set_overrides(server: Server, session: dict, value: dict) -> dict:
    server.log.append(
        {"type": "session_continue_settings", "session": session["id"], **value}
    )
    return value


def allow_auto_continue(server: Server, name: str, error_ts: str) -> dict:
    """Enable Automatic continue and acknowledge the matching usage-limit notice."""
    from flotilla.control import Refused, known_session

    session = known_session(server, name)
    plan = matching_error_plan(server, name, session, error_ts)
    if plan is None or (
        plan["state"] != "off" and session["auto_continue"] is not True
    ):
        raise Refused(
            f"{name}: this usage-limit error is no longer eligible for Automatic continue"
        )
    value = {
        "auto_continue": True,
        "continue_week_left_pct": session["continue_week_left_pct"],
    }
    if session["auto_continue"] is not True:
        set_overrides(server, session, value)
    alerts = AlertLifecycle(server, "session_error").open(
        session["id"], error_ts=error_ts
    )
    if events := seen_events(*alerts):
        server.log.append_many(events)
    return value


def log_decision(
    server: Server,
    name: str,
    stable_id: str,
    error_ts: str,
    plan: dict,
    outcome: str,
    reason: str | None,
) -> None:
    server.log.append(
        {
            "type": "session_auto_continue",
            "session": stable_id,
            "name": name,
            "error_ts": error_ts,
            "outcome": outcome,
            "reason": reason,
            "windows": plan["windows"],
            "week_left": plan["week_left"],
        }
    )


def held(server: Server, name: str, session: dict) -> bool:
    if name in server.compact_pending or session["id"] in server.log.pending_switches:
        return True
    queue = server.log.board["queues"].get(session["id"], [])
    if any(item["state"] == "queued" for item in queue):
        return True
    if any(alert["to"] == session["id"] for alert in server.pending_alerts):
        return True
    # A missing link is left to push_peer, which then does not send.
    link = server.link(name)
    return link is not None and (not link.connected or link.busy)


def schedule_continue(server: Server) -> None:
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
    from flotilla.telemetry.provider_incidents import holding

    now = time.time()
    for name, session in list(server.log.board["sessions"].items()):
        if session.get("error") is None or holding(server, session):
            continue
        plan = session_plan(server, name, session, now)
        if plan is None:
            continue
        stable_id, error_ts = session["id"], session["error"]["ts"]
        if plan["state"] == "skipped":
            last = session["auto_continue_last"]
            if last is None or last.get("error_ts") != error_ts:
                log_decision(
                    server, name, stable_id, error_ts, plan, "skipped", plan["reason"]
                )
            continue
        if plan["state"] != "due":
            continue
        if name in server.continue_pending or _policy.transitioning(
            server, name, stable_id
        ):
            continue
        if not session["running"]:
            if is_sleeping(session):
                ensure_awake(server, name, reason="usage_reset")
            else:
                log_decision(
                    server, name, stable_id, error_ts, plan, "skipped", "stopped"
                )
            continue
        if held(server, name, session):
            continue
        server.continue_pending.add(name)
        schedule_task(server, send_continue(server, name, stable_id, error_ts))


async def send_continue(
    server: Server, name: str, stable_id: str, error_ts: str
) -> None:
    try:
        session = server.log.board["sessions"].get(name)
        if (
            session is None
            or session["id"] != stable_id
            or (session.get("error") or {}).get("ts") != error_ts
            or _policy.transitioning(server, name, stable_id, include_wake=False)
            or not session["running"]
            or held(server, name, session)
        ):
            return
        plan = session_plan(server, name, session, time.time())
        if plan is None or plan["state"] != "due":
            return
        if not await server.push_peer(name, CONTINUE_TEXT, {"kind": ALERT_KIND}):
            return
        server.log.append(
            {
                "type": "alert",
                "to": name,
                "kind": ALERT_KIND,
                "text": CONTINUE_TEXT,
                "delivery": "peer",
            }
        )
        log_decision(server, name, stable_id, error_ts, plan, "sent", None)
    finally:
        server.continue_pending.discard(name)
