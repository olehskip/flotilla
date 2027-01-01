"""Deliver one queued send per SDK session once its runner link is subscribed."""

import unicodedata
from typing import TYPE_CHECKING

from flotilla.coordination.say import (
    deliver_peer,
    delivery_blocked,
    peer_precedes_user,
    queued_users,
    replay_order,
    session_peer_queue,
)
from flotilla.sdk import is_sdk, runner_call

if TYPE_CHECKING:
    from flotilla.server import Server

ITEM_FIELDS = ("id", "text", "state", "ts", "sent_ts", "reason")
RUNNER_UNREACHABLE = "runner not reachable"
RUNNER_CONNECTING = "connecting to the runner"


def normalized(text: str) -> str:
    """Strip surrounding whitespace and control characters except newline and tab."""
    return "".join(
        char for char in text if unicodedata.category(char) != "Cc" or char in "\n\t"
    ).strip()


def queue_send(
    server: "Server", session_id: str, text: str, *, newer_draft: bool = False
) -> str:
    """Append a user send to the session's queue and return its ID."""
    send_id = f"u{server.log.made['user_send'] + 1}"
    event: dict = {"type": "user_send", "id": send_id, "to": session_id, "text": text}
    if newer_draft:
        event["newer_draft"] = True
    server.log.append(event)
    return send_id


def item_view(item: dict) -> dict:
    """Return a queue item as the API shows it."""
    return {field: item[field] for field in ITEM_FIELDS}


def _ready(server, name, session, item):
    """Require a running, subscribed link and explain any wait."""
    if not session["running"]:
        server.queue_reasons[item["id"]] = RUNNER_UNREACHABLE
        return False
    if server.link(name) is None:
        server.queue_reasons[item["id"]] = RUNNER_CONNECTING
        server.wake_link(name)
        return False
    return True


def _held(envelope, cold_holding):
    """Allow unreplayed, holdable peers to wait until after the user send."""
    from flotilla.usage import cold_cache

    return (
        cold_holding
        and envelope.get("replay_order") is None
        and cold_cache.is_holdable_peer(envelope)
    )


async def deliver_peers_before_user(
    server: "Server",
    name: str,
    session: dict,
    user_item: dict,
    *,
    cold_holding: bool = False,
) -> bool:
    """Deliver preceding peer envelopes and report whether the user send may proceed."""
    for envelope in session_peer_queue(server, session["id"]):
        if not peer_precedes_user(envelope, user_item):
            break
        if _held(envelope, cold_holding):
            continue
        if not _ready(server, name, session, user_item) or delivery_blocked(
            server, name, session["id"]
        ):
            return False
        if not await deliver_peer(server, envelope):
            server.queue_reasons[user_item["id"]] = RUNNER_UNREACHABLE
            return False
    return True


async def deliver(server: "Server") -> None:
    """Send the head of each SDK session's queue or wake its sleeping runner."""
    from flotilla.lifecycle.auto_hibernate import (
        SESSION_WAKING,
        ensure_awake,
        is_sleeping,
    )
    from flotilla.telemetry.provider_incidents import holding
    from flotilla.usage import cold_cache
    from flotilla.usage.usage_pause import pause_of

    board = server.log.board
    for name, session in list(board["sessions"].items()):
        stable_id = session["id"]
        if not is_sdk(session):
            continue
        queued = list(queued_users(board, stable_id))
        if not queued or holding(server, session):
            continue
        if pause := pause_of(session):
            reason = f"paused for usage until {pause['until']}"
        elif (
            is_sleeping(session)
            or server.busy.get(name) in ("hibernate", "wake")
            or stable_id in server.wake_tasks
        ):
            task = ensure_awake(server, name, reason="user_send")
            failure = server.wake_failures.get(stable_id)
            reason = (
                f"wake failed: {failure[1]}"
                if task is None and failure
                else SESSION_WAKING
            )
        else:
            if delivery_blocked(server, name, stable_id):
                continue
            head = min(queued, key=replay_order)
            held = cold_cache.should_hold(server, name, session)
            if await deliver_peers_before_user(
                server, name, session, head, cold_holding=held
            ):
                await send_item(server, name, session, head, was_holding=held)
            continue
        for item in queued:
            server.queue_reasons[item["id"]] = reason


async def send_item(
    server: "Server",
    name: str,
    session: dict,
    item: dict,
    *,
    was_holding: bool | None = None,
) -> None:
    """Recheck peer ordering and mark the send complete only after runner acceptance."""
    from flotilla.telemetry.provider_incidents import holding
    from flotilla.usage import cold_cache
    from flotilla.usage.usage_pause import pause_of

    if holding(server, session) or pause_of(session):
        return
    held = (
        cold_cache.should_hold(server, name, session)
        if was_holding is None
        else was_holding
    )
    if any(
        peer_precedes_user(peer, item) and not _held(peer, held)
        for peer in session_peer_queue(server, session["id"])
    ):
        return
    if not _ready(server, name, session, item):
        return
    send_id = item["id"]
    reply = await runner_call(
        server, session, {"op": "send", "id": send_id, "text": normalized(item["text"])}
    )
    if reply is None or not reply["ok"]:
        server.queue_reasons[send_id] = RUNNER_UNREACHABLE
        return
    server.queue_reasons.pop(send_id, None)
    events = []
    if item["sent_ts"] is None:
        events.append(
            {
                "type": "message",
                "via": "user",
                "from": "user",
                "to": name,
                "text": item["text"],
            }
        )
    events.append({"type": "user_send_state", "id": send_id, "state": "sent"})
    queue = server.log.board["draft_wait"].get(session["id"])
    fresh = bool(session["draft"].strip()) and "draft_send_ts" not in session
    if queue and (queue.get("cold_cache") or (not queue["released"] and not fresh)):
        events.append({"type": "draft_wait_released", "session": session["id"]})
    server.log.append_many(events)
    if held:
        await cold_cache.flush_held(server, name)
