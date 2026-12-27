"""Persist known compaction metadata and expose the Safe compact chat boundary."""

from typing import TYPE_CHECKING

from flotilla.log import _pick

if TYPE_CHECKING:
    from flotilla.server import Server


def record_native(
    server: "Server", name: str, conversation: str, items: list[dict]
) -> None:
    """Record each observed transcript boundary once, including across replay."""
    if not items:
        return
    board = server.log.board
    session = board["sessions"][name]
    previous = board["compaction_events"].get(conversation, {})
    for index, item in enumerate(items):
        if index in previous:
            continue
        server.log.append(
            {
                "type": "session_compaction",
                "session": session["id"],
                "conversation": conversation,
                "index": index,
                **_pick(item, "auto trigger"),
                "observed_ts": item["ts"],
                **_pick(item, "duration_ms pre_tokens post_tokens"),
            }
        )


def record_safe(
    server: "Server", name: str, conversation: str, auto: bool, before: int | None
) -> None:
    """Record a successful change of conversation using Safe compact."""
    server.log.append(
        {
            "type": "session_compaction",
            "session": server.log.board["sessions"][name]["id"],
            "conversation": conversation,
            "index": -1,
            "auto": auto,
            "pre_tokens": before,
            "post_tokens": None,
        }
    )


def safe_item(board: dict, conversation: str | None) -> dict | None:
    """Read the board's Safe compact boundary for the current conversation."""
    event = board["compaction_events"].get(conversation, {}).get(-1)
    if event is None:
        return None
    return {
        "kind": "compaction",
        "ts": event["ts"],
        "trigger": "auto" if event["auto"] else "manual",
        **_pick(event, "auto pre_tokens post_tokens"),
        "duration_ms": None,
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
