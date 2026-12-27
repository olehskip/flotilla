"""Usage left: the rate-limit windows as SDK sessions and transcripts report them, for GET /api/usage-left and the Telegram bot."""

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from flotilla.coordination.messages import (
    _limit_driver,
    _limit_fits,
    _limit_matches_model,
    epoch,
)
from flotilla.lifecycle.auto_continue import is_weekly
from flotilla.log import format_ts, provider_limit
from flotilla.sdk import is_sdk
from flotilla.usage.prices import cost
from flotilla.usage.usage import TOKEN_FIELDS

if TYPE_CHECKING:
    from flotilla.server import Server

HISTORY_DAYS = 7
WEEKLY_WINDOW_SECONDS = 7 * 86400


def weekly_window_for(session: dict, board: dict) -> tuple[str, dict] | None:
    """Return the matching weekly (window_key, rate_limit_event) for a session, or None."""
    from flotilla.drivers import DEFAULT_DRIVER, DRIVERS, Driver

    rate_limits = board.get("rate_limits") or {}
    driver = DRIVERS.get(session.get("driver") or DEFAULT_DRIVER, Driver)
    for key in driver.WEEKLY_RATE_LIMIT_KEYS:
        if key in rate_limits:
            return key, rate_limits[key]
    matches = [
        (key, event)
        for key, event in sorted(rate_limits.items())
        if is_weekly(key) and _limit_fits(key, session)
    ]
    return matches[0] if matches else None


def _counters_for(server: "Server", name: str, session: dict, driver: str):
    """Select the provider segment for switched sessions and all counters for unswitched ones."""
    board = getattr(getattr(server, "log", None), "board", {})
    known = hasattr(server, "conversation_providers") and name in board.get(
        "sessions", {}
    )
    if known and (providers := server.conversation_providers(name)):
        return server.usage_counters(name, driver) if driver in providers else None
    if (session.get("driver") or "claude") != driver:
        return None
    return server.usage_counters(name, None if known else driver)


def _span_cost(
    counters: tuple | None, window_key: str, since_ms: int
) -> tuple[float, bool]:
    """Sum priced messages since the cutoff and flag any missing prices."""
    if counters is None:
        return 0.0, False
    main, subagents = counters
    total, unpriced = 0.0, False
    for counter in (main, *subagents.values()):
        for record in counter.messages.values():
            last_ms, model, raw_tokens = record[1], record[2], record[3]
            if last_ms < since_ms or not _limit_matches_model(window_key, model):
                continue
            price = cost(model, dict(zip(TOKEN_FIELDS, raw_tokens)))
            if price is None:
                unpriced = True
            else:
                total += price
    return total, unpriced


def session_weekly_shares(
    server: "Server", board: dict, now_epoch: float
) -> dict[str, dict | None]:
    """Estimate each session's weekly share since its last clear or the start of the window."""
    sessions = board.get("sessions") or {}
    enriched = {}
    for name, session in sessions.items():
        model = session.get("model")
        if model is None and hasattr(server, "settings"):
            model = server.settings(name, session).get("model")
        enriched[name] = {**session, "model": model}

    account_totals = {}
    shares = dict.fromkeys(sessions)
    for name, session in sessions.items():
        matched = weekly_window_for(enriched[name], board)
        if matched is None:
            continue
        key, event = matched
        reset = event.get("resets_at")
        elapsed = reset is not None and epoch(reset) <= now_epoch
        raw = event.get("utilization")
        if not elapsed and raw is None:
            continue
        utilization = 0.0 if elapsed else float(raw)
        driver = _limit_driver(key)
        if reset is None:
            start = datetime.fromtimestamp(now_epoch - WEEKLY_WINDOW_SECONDS, UTC)
        else:
            start = datetime.fromisoformat(reset).astimezone(UTC)
            if not elapsed:
                start -= timedelta(seconds=WEEKLY_WINDOW_SECONDS)
        since = format_ts(start)
        start_ms = round(start.timestamp() * 1000)
        group = (driver, key, start_ms)
        if group not in account_totals:
            account_totals[group] = sum(
                _span_cost(_counters_for(server, other, data, driver), key, start_ms)[0]
                for other, data in sessions.items()
            )
        account_cost = account_totals[group]
        clear = session.get("last_clear_ts")
        since_ms = start_ms
        if clear is not None and (clear_ms := round(epoch(clear) * 1000)) >= start_ms:
            since, since_ms = clear, clear_ms
        session_cost, unpriced = _span_cost(
            _counters_for(server, name, session, driver), key, since_ms
        )
        account_pct = utilization * 100.0
        if utilization <= 0.0:
            pct = 0.0
        elif account_cost <= 0.0:
            if unpriced:
                continue
            pct = 0.0
        else:
            raw_pct = session_cost / account_cost * account_pct
            pct = round(min(max(raw_pct, 0.0), account_pct), 6)
        shares[name] = {
            "pct": pct,
            "window": key,
            "account_pct": round(account_pct, 6),
            "session_cost_usd": round(session_cost, 6),
            "account_cost_usd": round(account_cost, 6),
            "since": since,
            "resets_at": reset,
        }
    return shares


def expired(event: dict, now: float) -> bool:
    """Return whether the event's window has reset."""
    return event["resets_at"] is not None and epoch(event["resets_at"]) <= now


def usage_left(server: "Server") -> dict:
    """Return current limits, recent history and the latest rejection."""
    log = server.log
    board = log.board
    since = format_ts(datetime.now(UTC) - timedelta(days=HISTORY_DAYS))
    events = [
        event
        for event in log.events
        if event["type"] == "rate_limit" and event["ts"] >= since
    ]
    rejections = [event for event in events if event["status"] == "rejected"]
    last = rejections[-1] if rejections else None
    now = time.time()

    def source(session):
        return log.name_of(session) if session else None

    def window(event):
        """Preserve historical keys when the event has no explicit provider."""
        return provider_limit(event.get("driver"), event["rate_limit_type"])

    limits = []
    for key, event in sorted(board["rate_limits"].items()):
        reset = expired(event, now)
        limits.append(
            {
                "type": key,
                "utilization": 0.0 if reset else event["utilization"],
                "status": "allowed" if reset else event["status"],
                "resets_at": event["resets_at"],
                "updated": event["ts"],
                "checked": server.rate_limit_checked.get(key),
                "source_session": source(event["session"]),
                **({"driver": event["driver"]} if event.get("driver") else {}),
            }
        )
    history = [
        {field: event[field] for field in ("ts", "utilization", "status", "resets_at")}
        | {"type": window(event), "session": source(event.get("session"))}
        for event in events
    ]
    return {
        "limits": limits,
        "history": history,
        "last_rejection": {
            "ts": last["ts"],
            "type": window(last),
            "resets_at": last["resets_at"],
            "session": source(last["session"]),
        }
        if last
        else None,
        "sdk_running": any(
            is_sdk(session) and session["running"]
            for session in board["sessions"].values()
        ),
    }
