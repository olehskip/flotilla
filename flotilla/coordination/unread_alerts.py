"""Unread assistant-message alerts: delay timers, cross-device chat seen watermarks, and auto-resolution."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.control import Unknown, known_session
from flotilla.coordination.alert_types import NEW_MESSAGE_ALERT
from flotilla.infra.timing import format_duration, seconds
from flotilla.lifecycle.chat import ChatReader, flotilla_item, one_line
from flotilla.log import now_ts, parse_ts
from flotilla.sdk import has_transcript_source
from flotilla.telemetry.alarm_base import AlertLifecycle, seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

PREVIEW_CHARS = 300
MAX_DELAY_MINUTES = 1440
MINUTE_SECONDS = seconds("FLOTILLA_MINUTE_SECONDS", 60)

TURN_BOUNDARY_KINDS = frozenset({"user", "message", "alert", "notice"})


def _parse_epoch(ts: object) -> float | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        moment = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def _queued_item_ids(chat: ChatReader) -> set[int]:
    """Pair pending envelopes with the last unused matching item, ignoring timestamps."""
    ids = {id(item) for _, item in chat.queued_prompts}
    for raw in reversed(list(chat.queued_flotilla)):
        expected = flotilla_item(raw, None)
        if expected is not None:
            for item in reversed(chat.items):
                if id(item) not in ids and (item | {"ts": None}) == (
                    expected | {"ts": None}
                ):
                    ids.add(id(item))
                    break
    return ids


def effective(board: dict, session: dict) -> tuple[bool, int]:
    settings = board["settings"]
    on = session.get("new_message_alert")
    minutes = session.get("new_message_alert_minutes")
    return (
        bool(settings.get("new_message_alert", False) if on is None else on),
        int(
            settings.get("new_message_alert_minutes", 5) if minutes is None else minutes
        ),
    )


def turn_is_open(server: Server, name: str, session: dict, chat: ChatReader) -> bool:
    return bool(
        session["running"]
        and (server.board_status(name, session) != "idle" or chat.open_tools)
    )


def completed_turn_replies(
    items: list[dict], *, busy: bool, queued_item_ids: set[int] | None = None
) -> list[dict]:
    """Explicit turn markers collapse all pending segments. Only the trailing turn can be busy."""
    completed, pending = [], []
    queued = queued_item_ids or set()
    reply = None
    for item in items:
        kind = item.get("kind")
        if kind == "turn" and not item.get("open"):
            if reply is not None or pending:
                completed.append(reply if reply is not None else pending[-1])
            pending.clear()
            reply = None
        elif kind in TURN_BOUNDARY_KINDS and id(item) not in queued:
            if reply is not None:
                pending.append(reply)
            reply = None
        elif (
            kind == "assistant"
            and isinstance(item.get("text"), str)
            and item["text"].strip()
            and _parse_epoch(item.get("ts")) is not None
        ):
            reply = item
    if not busy and reply is not None:
        pending.append(reply)
    return completed + pending


def _replies(server, name, session):
    """Reuse timestamped completed replies until a new snapshot or turn state arrives."""
    session_id = server.log.session_ids.get(name)
    transcripts = server.transcripts.get(session_id) if session_id else None
    if transcripts is None or transcripts.main is None:
        return []
    main = transcripts.main
    chat = main.chat
    busy = turn_is_open(server, name, session, chat)
    key = busy, len(chat.items), getattr(chat, "last_ts", None)
    cached = getattr(chat, "completed_replies", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    replies = completed_turn_replies(
        chat.items,
        busy=busy,
        queued_item_ids=_queued_item_ids(chat),
    )
    timed = [(_parse_epoch(item["ts"]), item) for item in replies]
    if getattr(main, "published", False):
        chat.completed_replies = key, timed
    return timed


def _time_key(ts):
    return _parse_epoch(ts) or float("-inf")


def latest_assistant_ts(server: Server, name: str) -> str | None:
    session = server.log.board["sessions"].get(name)
    if session is None:
        return None
    return max(
        (item["ts"] for _, item in _replies(server, name, session)),
        key=_time_key,
        default=None,
    )


def unread_reply_count(server: Server, name: str, session: dict) -> int:
    replies = _replies(server, name, session)
    if not replies:
        return 0
    cursors = (
        session.get("chat_read_ts"),
        session.get("chat_seen_ts"),
        server.log.conversation_since.get(name),
        session.get("started"),
    )
    cutoff = max(_parse_epoch(ts) or 0 for ts in cursors)
    return sum(ts > cutoff for ts, _ in replies)


def unread_watermark(
    board: dict, session: dict, conversation_since: str | None
) -> float:
    """Only fall back to session start when no usable cursor exists."""
    candidates = [
        session.get("new_message_alert_since"),
        session.get("chat_seen_ts"),
        conversation_since,
    ]
    session_id = session["id"]
    for alert in board["user_alerts"].values():
        if alert["kind"] != NEW_MESSAGE_ALERT or alert["session"] != session_id:
            continue
        seen, resolved = alert["seen_ts"], alert["resolved_ts"]
        if resolved is not None or seen is not None:
            candidates.append(alert["data"].get("reply_ts"))
            if seen != resolved:
                candidates.append(seen)
            if resolved is None:
                candidates.append(alert["ts"])
    latest = max(
        (value for ts in candidates if (value := _parse_epoch(ts)) is not None),
        default=None,
    )
    if latest is None:
        latest = _parse_epoch(session.get("started"))
    return latest if latest is not None else float("-inf")


def _alert_text(delay_minutes: int, count: int, preview: str) -> str:
    if delay_minutes == 0:
        return (
            f"New reply: {preview}"
            if count == 1
            else f"New replies ({count}): {preview}"
        )
    suffix = "" if count == 1 else f" ({count} replies)"
    return f"Unread for {format_duration(delay_minutes * 60)}{suffix}: {preview}"


def _unread(server, name, session):
    replies = _replies(server, name, session)
    if replies:
        cutoff = unread_watermark(
            server.log.board, session, server.log.conversation_since.get(name)
        )
        for ts, item in replies:
            if ts > cutoff:
                yield ts, item


def check_new_message_alerts(server: Server, now: float) -> None:
    """Resolve orphaned new_message alerts and raise new ones for overdue unread completed replies."""
    board = server.log.board
    active_ids = {session["id"] for session in board["sessions"].values()}
    lifecycle = AlertLifecycle(server, NEW_MESSAGE_ALERT)
    open_unseen = set()
    for alert in lifecycle.open():
        if alert["session"] not in active_ids:
            lifecycle.resolve(alert["id"])
        elif alert["seen_ts"] is None:
            open_unseen.add(alert["session"])
    for name, session in list(board["sessions"].items()):
        enabled, delay_minutes = effective(board, session)
        if not enabled or session["id"] in open_unseen:
            continue
        unread = list(_unread(server, name, session))
        if not unread:
            continue
        first_epoch, first = unread[0]
        _, latest = unread[-1]
        if delay_minutes > 0 and not lifecycle.due(
            now, first_epoch, delay_minutes * MINUTE_SECONDS
        ):
            continue
        count = len(unread)
        preview = one_line(latest["text"], PREVIEW_CHARS)
        data = {
            "reply_ts": latest["ts"],
            "first_unread_ts": first["ts"],
            "unread_count": count,
            "delay_minutes": delay_minutes,
            "preview": preview,
        }
        lifecycle.trigger(
            session["id"],
            _alert_text(delay_minutes, count, preview),
            data,
        )
        open_unseen.add(session["id"])


def mark_session_seen_sync(
    server: Server, name: str, seen_ts: str | None = None, *, force: bool = False
) -> dict:
    """Advance the cursor only when forced or covering unread replies or alerts."""
    board = server.log.board
    session = known_session(server, name)
    if seen_ts is not None:
        target_ts = parse_ts(seen_ts)
    else:
        now_str = now_ts()
        latest = latest_assistant_ts(server, name)
        target_ts = (
            now_str if latest is None else max(now_str, parse_ts(latest), key=_time_key)
        )
    target_epoch = _parse_epoch(target_ts)
    assert target_epoch is not None

    session_id = session["id"]
    lifecycle = AlertLifecycle(server, NEW_MESSAGE_ALERT)
    to_resolve = [
        alert
        for alert in lifecycle.open(session_id)
        if (ts := _parse_epoch(alert["data"].get("reply_ts"))) is None
        or ts <= target_epoch
    ]
    current = _parse_epoch(session.get("chat_seen_ts"))
    enabled, _ = effective(board, session)
    events = []
    advances = current is None or target_epoch > current
    if advances and (
        to_resolve
        or force
        or (
            enabled
            and any(ts <= target_epoch for ts, _ in _unread(server, name, session))
        )
    ):
        events.append(
            {"type": "session_seen", "session": session_id, "seen_ts": target_ts}
        )
    for alert in to_resolve:
        events.append(lifecycle.resolution_event(alert["id"]))
        events.extend(seen_events(alert))
    if events:
        server.log.append_many(events)
    return {
        "chat_seen_ts": session.get("chat_seen_ts"),
        "changed": bool(events),
        "resolved": len(to_resolve),
    }


def mark_user_responded(server: Server, name: str) -> None:
    """Mark a session seen after a user response when alerting is enabled or a new_message alert is open."""
    board = server.log.board
    session = board["sessions"].get(name)
    if session is None:
        return
    enabled, _ = effective(board, session)
    if enabled or AlertLifecycle(server, NEW_MESSAGE_ALERT).open(session["id"]):
        mark_session_seen_sync(server, name, force=True)


async def mark_session_seen(
    server: Server, name: str, seen_ts: str | None = None
) -> dict:
    """Refresh the session's transcript and record that the user saw it."""
    session = known_session(server, name)
    if has_transcript_source(session):
        await server.read_transcripts([name], scope="current")
    if server.log.board["sessions"].get(name, {}).get("id") != session["id"]:
        raise Unknown(f"unknown session {name}")
    return mark_session_seen_sync(server, name, seen_ts)
