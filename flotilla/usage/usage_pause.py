"""Hold queued prompts when a session reaches its configured usage threshold."""

import time
from typing import TYPE_CHECKING

from flotilla.coordination.messages import _limit_fits, _ts_epoch
from flotilla.lifecycle.auto_continue import effective, is_weekly
from flotilla.sdk import is_sdk

if TYPE_CHECKING:
    from flotilla.server import Server

FIVE_HOUR = "pause_five_hour_pct"
WEEKLY = "pause_weekly_pct"
JITTER_SECONDS = 60


def pause_of(session: dict) -> dict | None:
    """Return a persisted pause only while it belongs to the current driver."""
    pause = session.get("usage_pause")
    return pause if pause and pause["driver"] == session["driver"] else None


def thresholds(board: dict, session: dict) -> dict:
    """Resolve the two percentages, respecting explicit zero overrides."""
    return {
        key: board["settings"][key] if session.get(key) is None else session[key]
        for key in (FIVE_HOUR, WEEKLY)
    }


def bypassed_until(session: dict, window: str) -> float | None:
    """Return the bypassed reset epoch for window on the current driver, or None."""
    bypass = session.get("usage_pause_bypass")
    if not bypass or bypass.get("driver") != session["driver"]:
        return None
    return _ts_epoch((bypass.get("windows") or {}).get(window))


def active_windows(
    board: dict, session: dict, now: float, *, respect_bypass: bool = True
) -> dict[str, tuple[float, str]]:
    """Return exceeded windows as {window: (reset_epoch, resets_at)}."""
    limits = thresholds(board, session)
    hits: dict[str, tuple[float, str]] = {}
    for key, event in board["rate_limits"].items():
        if not _limit_fits(key, session):
            continue
        if is_weekly(key):
            window = WEEKLY
        elif key == "five_hour" or key.endswith("_five_hour"):
            window = FIVE_HOUR
        else:
            continue
        threshold = limits[window]
        utilization = event.get("utilization")
        reset = _ts_epoch(event.get("resets_at"))
        if (
            not threshold
            or utilization is None
            or utilization < threshold / 100
            or not reset
            or reset <= now
        ):
            continue
        bypass = bypassed_until(session, window) if respect_bypass else None
        if bypass is not None and reset <= bypass + JITTER_SECONDS:
            continue
        prior = hits.get(window)
        if prior is None or reset > prior[0]:
            hits[window] = (reset, event["resets_at"])
    return hits


def active_window(board: dict, session: dict, now: float) -> tuple[str, str] | None:
    """Return the latest reset and the threshold that caused it."""
    hits = active_windows(board, session, now)
    if not hits:
        return None
    window = max(hits, key=lambda key: (hits[key], key))
    return hits[window][1], window


def pause_enabled(pause: dict, limits: dict) -> bool:
    """Check that the policy responsible for a saved hold is still enabled."""
    return bool(limits.get(pause.get("window"), any(limits.values())))


def same_window(old: dict | None, new: dict) -> bool:
    """Return whether old and new describe the same pause window within reset-time jitter."""
    if (
        not old
        or old["driver"] != new["driver"]
        or old.get("window") != new.get("window")
    ):
        return False
    if old["until"] == new["until"]:
        return True
    old_ts, new_ts = _ts_epoch(old["until"]), _ts_epoch(new["until"])
    return bool(old_ts and new_ts and abs(new_ts - old_ts) <= JITTER_SECONDS)


def record(
    server: "Server",
    session: dict,
    pause: dict | None,
    *,
    bypass: dict | None | object = ...,
) -> None:
    """Fold a pause or release (and optional manual bypass) into the board event log."""
    event: dict = {
        "type": "session_usage_pause",
        "session": session["id"],
        "pause": pause,
    }
    if bypass is not ...:
        event["bypass"] = bypass
    server.log.append(event)


def advance(server: "Server") -> None:
    """Observe thresholds before queue delivery, without interrupting active turns."""
    board = server.log.board
    now = time.time()
    for name, session in board["sessions"].items():
        if not is_sdk(session):
            continue
        old = pause_of(session)
        limits = thresholds(board, session)
        if not old and not any(limits.values()):
            continue
        active = active_window(
            board, {**session, **server.settings(name, session)}, now
        )
        if active:
            until, window = active
            new = {"until": until, "driver": session["driver"], "window": window}
            if not same_window(old, new):
                record(server, session, new)
        elif old and (
            not pause_enabled(old, limits)
            or (effective(board, session)[0] and (_ts_epoch(old["until"]) or 0) <= now)
        ):
            record(server, session, None)


def resume(server: "Server", name: str, session: dict) -> bool:
    """Release a usage hold now, bypassing currently exceeded windows until they reset."""
    old = pause_of(session)
    if not old:
        return False
    now = time.time()
    board = server.log.board
    enriched = {**session, **server.settings(name, session)}
    hits = active_windows(board, enriched, now, respect_bypass=False)
    windows = {key: reset for key, (_, reset) in hits.items()}
    window = old.get("window")
    if (
        window
        and window not in windows
        and pause_enabled(old, thresholds(board, session))
        and (_ts_epoch(old["until"]) or 0) > now
    ):
        windows[window] = old["until"]
    bypass = {"driver": session["driver"], "windows": windows} if windows else None
    record(server, session, None, bypass=bypass)
    return True
