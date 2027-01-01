"""Stats over all sessions."""

import asyncio
from collections import Counter
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query

from flotilla import R
from flotilla.api.board import parse_at
from flotilla.api.messages import message_snapshot
from flotilla.sdk import is_sdk
from flotilla.usage import activity_stats
from flotilla.usage.stats import MAX_HOURS, hourly, messages_for_driver, stats, utc_day
from flotilla.usage.usage import HOUR_MS, ms_of

router = APIRouter()


def session_driver(session: dict) -> str:
    """Return the driver key of a session board entry, distinguishing legacy screens."""
    return session.get("driver") or ("claude" if is_sdk(session) else "screen")


def _daily_messages(
    items: list[dict], events: list[dict], driver: str | None
) -> Counter[str]:
    """Count messages by UTC day with driver attribution at send time."""
    if driver is not None:
        items = messages_for_driver(items, events, driver)
    return Counter(utc_day(item["sent"]) for item in items)


async def _message_counts(driver: str | None) -> Counter[str]:
    """Reuse daily counts across periods until messages or driver history change."""
    snapshot = await message_snapshot()
    events = R.log.driver_events
    key = driver, len(events)
    if key not in snapshot.daily:
        snapshot.daily[key] = await asyncio.to_thread(
            _daily_messages, snapshot.items, events.copy(), driver
        )
        if len(snapshot.daily) > 16:
            snapshot.daily.popitem(last=False)
    return snapshot.daily[key]


@router.get("/stats")
async def get_stats(
    days: int = Query(14, ge=1, le=366), driver: str | None = Query(None)
) -> dict:
    """Return cost, time, tokens and messages per day of the last days, and totals per driver, session, tool and model."""
    counts = await _message_counts(driver)
    board_sessions = R.log.board["sessions"]
    drivers = {
        name: session_driver(session) for name, session in board_sessions.items()
    }
    totals, provider_totals = {}, {}
    for name in board_sessions:
        usage = R.flotilla.cached_usage(name)
        parts = usage.get("by_driver") or {drivers[name]: usage["total"]}
        if driver is None:
            totals[name] = usage["total"]
        elif driver in parts:
            totals[name] = parts[driver]
        for provider, total in parts.items():
            if driver is None or provider == driver:
                provider_totals.setdefault(provider, {})[name] = total
    if driver is not None:
        drivers = dict.fromkeys(totals, driver)
    today = datetime.now(UTC).date()
    result = stats(
        totals, counts, days, today, drivers=drivers, provider_totals=provider_totals
    )
    external = (
        await asyncio.to_thread(
            activity_stats.memory_tools, activity_stats.memory_activity_path()
        )
        if driver is None
        else {}
    )
    result["mcp_tools"] = activity_stats.mcp_tools(result["tools"], external)
    recent: list[dict] = []
    if driver is None:
        local_recent = await asyncio.to_thread(
            activity_stats.memory_recent_calls,
            activity_stats.memory_activity_path(),
            limit=20,
        )
        recent.extend({**call, "session": None} for call in local_recent)
    for name, session in board_sessions.items():
        if driver is not None and R.flotilla.conversation_providers(name):
            parts = R.flotilla.conversation_transcripts(name, driver)
            transcripts = parts[-1] if parts else None
        elif driver is None or session_driver(session) == driver:
            sid = R.log.session_ids.get(name)
            transcripts = R.flotilla.transcripts.get(sid) if sid else None
        else:
            continue
        if transcripts is not None:
            for part in (transcripts.main, *transcripts.subagents.values()):
                if part is not None:
                    recent.extend(
                        {**call, "source": "Transcript", "session": name}
                        for call in reversed(part.chat.mcp_calls)
                    )
    recent.sort(key=activity_stats.mcp_call_sort_key, reverse=True)
    result["mcp_recent"] = recent[:20]
    if driver is None:
        result["activity"] = R.log.activity.rows(today, days)
    return result


@router.get("/stats/hourly")
async def get_hourly(
    start: str = Query(alias="from"),
    end: str = Query(alias="to"),
    session: str | None = None,
    driver: str | None = None,
) -> dict:
    """Return tokens, cost and typed prompts of each UTC hour that overlaps from..to, of all sessions, one driver or one session."""
    first = ms_of(parse_at(start, "from")) // HOUR_MS
    count = max(0, -(-ms_of(parse_at(end, "to")) // HOUR_MS) - first)
    if count > MAX_HOURS:
        raise HTTPException(409, f"at most {MAX_HOURS} hours")
    board_sessions = R.log.board["sessions"]
    if session is not None and session not in board_sessions:
        raise HTTPException(404, f"unknown session {session}")
    names = [session] if session is not None else list(board_sessions)
    counters, prompts, seen = [], [], set()
    # Under the lock, so that no poll changes the transcripts while they are read.
    async with R.flotilla.lock:
        for name in names:
            session_id = R.log.session_ids.get(name)
            if session_id in seen:
                continue
            providers = R.flotilla.conversation_providers(name)
            if providers:
                sources = [
                    each for each in providers if driver is None or each == driver
                ]
            else:
                sources = (
                    [None]
                    if driver is None or driver == session_driver(board_sessions[name])
                    else []
                )
            if not sources:
                continue
            seen.add(session_id)
            for provider in sources:
                usage = R.flotilla.usage_counters(name, provider)
                if usage is None:
                    continue
                main, subagents = usage
                counters += [main, *subagents.values()]
                parts = R.flotilla.conversation_transcripts(name, provider)
                typed = [
                    (item["ts"], item["text"])
                    for part in parts
                    if part.main is not None
                    for item in part.main.chat.items
                    if item["kind"] == "user" and item["ts"]
                ]
                prompts += [ts for ts, _ in (set(typed) if len(parts) > 1 else typed)]
        return {"hours": hourly(counters, prompts, first, count)}
