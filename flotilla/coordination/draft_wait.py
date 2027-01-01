"""Protect an idle runner's next turn while its user edits a draft."""

import time
from datetime import UTC, datetime

from flotilla.lifecycle.lifecycle_policy import setting
from flotilla.log import format_ts


def _has_draft(session):
    """Treat whitespace-only text as an empty draft."""
    return bool((session.get("draft") or "").strip())


def _deadline(board, session):
    """Use a short grace period for a clear, unless protection is disabled."""
    seconds = setting(board, session, "draft_wait_seconds")
    saved = datetime.fromisoformat(session["draft_ts"]).timestamp()
    deadline = saved + (seconds if _has_draft(session) or not seconds else 2)
    if sent := session.get("draft_send_ts"):
        deadline = min(deadline, datetime.fromisoformat(sent).timestamp() + 10)
    return deadline


def protects(server, name):
    """Join a pending FIFO or start one for an idle runner with a fresh draft."""
    board = server.log.board
    session = board["sessions"][name]
    queue = board["draft_wait"].get(session["id"])
    if queue is not None and not queue.get("cold_cache"):
        return True
    return (
        _has_draft(session)
        and setting(board, session, "draft_wait_seconds") > 0
        and time.time() < _deadline(board, session)
        and server.board_status(name, session) == "idle"
    )


def hold(stable_id, **item):
    """Build the hold event for the originating transaction."""
    return {"type": "draft_wait_held", "session": stable_id, "item": item}


def capture_pending(server, name):
    """Move waiting deliveries into protection when a draft starts during a retry or batch."""
    from flotilla.coordination.alert_types import DRAFT_BYPASS_KINDS
    from flotilla.coordination.board_alerts import discard_alerts
    from flotilla.coordination.say import session_peer_queue

    board = server.log.board
    owner = board["sessions"][name]["id"]
    if not protects(server, name):
        return
    pending = [
        (peer["ts"], hold(owner, peer=peer["id"]))
        for peer in session_peer_queue(server, owner)
        if peer.get("replay_order") is None
    ]
    for row in board["watches"].values():
        if row["owner"] != owner:
            continue
        for occurrence, notice in row["pending"].items():
            if (
                not notice.get("draft_wait")
                and (row["id"], occurrence) not in server.watchers.sending
            ):
                pending.append(
                    (notice["ts"], hold(owner, watch=row["id"], occurrence=occurrence))
                )
    alerts = [
        a
        for a in server.pending_alerts
        if a["to"] == owner and a["kind"] not in DRAFT_BYPASS_KINDS
    ]
    for alert in alerts:
        payload = {key: value for key, value in alert.items() if key != "since"}
        pending.append((alert["ts"], hold(owner, alert=payload)))
    if pending:
        pending.sort(key=lambda pair: pair[0])
        server.log.append_many([event for _, event in pending])
        discard_alerts(server, alerts)


def _preview(board, item):
    """Resolve current peer names and expose source identifiers without content."""
    if "peer" in item:
        return {"kind": "peer", "sender": board["peer_queue"][item["peer"]]["from"]}
    if "watch" in item:
        return {"kind": "watch", "id": item["watch"]}
    alert = item["alert"]
    preview = {"kind": alert["kind"]}
    if "id" in alert.get("meta", {}):
        preview["id"] = alert["meta"]["id"]
    return preview


def view(board, session):
    """Project pending items and the current automatic release time."""
    queue = board["draft_wait"].get(session["id"])
    if not queue or queue["released"]:
        return None
    previews = [_preview(board, item) for item in queue["items"][:4]]
    deadline = format_ts(datetime.fromtimestamp(_deadline(board, session), UTC))
    return {"count": len(queue["items"]), "release_at": deadline, "previews": previews}


async def deliver(server):
    """Retry eligible queues under the poll lock, after user input."""
    from flotilla.usage import cold_cache

    board = server.log.board
    for stable_id, queue in list(board["draft_wait"].items()):
        name = server.log.name_of(stable_id)
        session = board["sessions"][name]
        if not queue["released"] and time.time() < _deadline(board, session):
            continue
        if (
            (not queue["released"] or queue.get("cold_cache"))
            and cold_cache.should_hold(server, name, session)
            and cold_cache.holdable_queue(board, queue)
        ):
            if not queue["released"]:
                server.log.append(
                    {
                        "type": "draft_wait_released",
                        "session": stable_id,
                        "cold_cache": True,
                    }
                )
            continue
        await release(server, name, session)


async def release(server, name, session):
    """Release protection once and drain in order until the runner refuses."""
    from flotilla.coordination import board_alerts, say
    from flotilla.coordination.alert_types import WAKING_ALERT_KINDS
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping

    board = server.log.board
    stable_id = session["id"]
    queue = board["draft_wait"].get(stable_id)
    if not queue:
        return 0
    count = 0
    if not queue["released"]:
        count = len(queue["items"])
    if count or queue.get("cold_cache"):
        server.log.append({"type": "draft_wait_released", "session": stable_id})
    if any(say.queued_users(board, stable_id)):
        return count
    if is_sleeping(session):
        for item in queue["items"]:
            if (
                "watch" in item
                or item.get("alert", {}).get("kind") in WAKING_ALERT_KINDS
            ):
                ensure_awake(server, name, reason="draft_wait")
                break
            if "peer" in item:
                peer = board["peer_queue"][item["peer"]]
                if peer["kind"] != "ack" and not say.passive_peer(peer):
                    ensure_awake(server, name, reason="peer_message")
                    break
        return count
    if say.delivery_blocked(server, name, stable_id) or stable_id in server.wake_tasks:
        return count
    from flotilla.usage import cold_cache

    should_flush = (
        stable_id not in server.flushing_wakeups
        and cold_cache.should_hold(server, name, session)
    )
    done = {"type": "draft_wait_done", "session": stable_id}
    delivered = False
    with cold_cache.defer_flush(server, stable_id):
        while queue["items"]:
            item = queue["items"][0]
            if "peer" in item:
                peer = board["peer_queue"][item["peer"]]
                if not await say.deliver_peer(server, peer):
                    break
            elif "watch" in item:
                row = board["watches"][item["watch"]]
                if not await server.watchers.push_notice(
                    name, row, item["occurrence"], done
                ):
                    break
            elif not await board_alerts.deliver_held_alert(
                server, name, item["alert"], done
            ):
                break
            delivered = True
    if delivered and should_flush:
        await cold_cache.flush_held(server, name)
    return count
