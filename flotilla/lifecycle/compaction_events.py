"""Persist known compaction metadata and expose the Safe compact chat boundary."""

from datetime import datetime
from typing import TYPE_CHECKING

from flotilla.log import _pick, now_ts

if TYPE_CHECKING:
    from flotilla.server import Server


def _enrich(server: "Server", event: dict, measurements: dict) -> None:
    """Append newly available measurements while preserving the original boundary."""
    updates = {
        key: value
        for key, value in measurements.items()
        if event.get(key) is None and value is not None
    }
    if updates:
        enriched = {**event, **updates}
        stamp = enriched.pop("ts")
        enriched["observed_ts"] = event.get("observed_ts") or stamp
        server.log.append(enriched)


def _first_context(server: "Server", conversation: str) -> int | None:
    """Find the opening context even when the runner answered before finalization."""
    view = server.transcripts.get(conversation)
    if view is not None and view.main is not None:
        chat = view.main.chat
        if chat.first_context is not None or chat.compactions:
            return chat.first_context
    link = server.runners.get(conversation)
    return link.first_context if link else None


def complete_safe(server: "Server", conversation: str) -> None:
    """Fill a Safe compact boundary on the first live or replayed usage sample."""
    event = server.log.board["compaction_events"].get(conversation, {}).get(-1)
    if event is not None and event["post_tokens"] is None:
        _enrich(server, event, {"post_tokens": _first_context(server, conversation)})


def record_native(
    server: "Server", name: str, conversation: str, items: list[dict]
) -> None:
    """Record each observed transcript boundary once, including across replay."""
    complete_safe(server, conversation)
    if not items:
        return
    board = server.log.board
    session = board["sessions"][name]
    previous = board["compaction_events"].get(conversation, {})
    for index, item in enumerate(items):
        measurements = _pick(item, "duration_ms pre_tokens post_tokens")
        if index in previous:
            _enrich(server, previous[index], measurements)
            continue
        server.log.append(
            {
                "type": "session_compaction",
                "session": session["id"],
                "conversation": conversation,
                "index": index,
                **_pick(item, "auto trigger"),
                "observed_ts": item["ts"],
                **measurements,
            }
        )


def record_safe(
    server: "Server",
    name: str,
    conversation: str,
    auto: bool,
    before: int | None,
    *,
    started: str | None = None,
) -> None:
    """Record a successful change of conversation using Safe compact."""
    previous = server.log.board["compaction_events"].get(conversation, {}).get(-1)
    after = _first_context(server, conversation)
    if previous is not None:
        _enrich(server, previous, {"pre_tokens": before, "post_tokens": after})
        return
    duration = None
    if started is not None:
        elapsed = datetime.fromisoformat(now_ts()) - datetime.fromisoformat(started)
        duration = max(0, round(elapsed.total_seconds() * 1000))
    server.log.append(
        {
            "type": "session_compaction",
            "duration_ms": duration,
            "session": server.log.board["sessions"][name]["id"],
            "conversation": conversation,
            "index": -1,
            "auto": auto,
            "pre_tokens": before,
            "post_tokens": after,
        }
    )


def safe_item(board: dict, conversation: str | None) -> dict | None:
    """Read the board's Safe compact boundary for the current conversation."""
    event = board["compaction_events"].get(conversation, {}).get(-1)
    if event is None:
        return None
    return {
        "kind": "compaction",
        "ts": event.get("observed_ts") or event["ts"],
        "trigger": "auto" if event["auto"] else "manual",
        **_pick(event, "auto pre_tokens post_tokens"),
        "duration_ms": event.get("duration_ms"),
        "summary": None,
    }


def history(board: dict, stable_id: str) -> list[dict]:
    """Return all persisted boundaries for a stable session, in time order."""
    rows = (
        {
            "ts": event.get("observed_ts") or event["ts"],
            "trigger": event.get("trigger", "auto" if event["auto"] else "manual"),
            **_pick(event, "auto pre_tokens post_tokens"),
            "duration_ms": event.get("duration_ms"),
        }
        for conversation in board["compaction_events"].values()
        for event in conversation.values()
        if event["session"] == stable_id
    )
    return sorted(rows, key=lambda row: row["ts"])
