"""Messages between sessions, sent by the board tools (flotilla/coordination/tool_ops.py), and what flotilla serve does for flotilla card and flotilla board."""

import json
from typing import TYPE_CHECKING

from flotilla.coordination.graph import has_edge, load_edges
from flotilla.coordination.messages import _terminal, flotilla_items, involves
from flotilla.lifecycle.lifecycle_policy import pending_action
from flotilla.log import _optional, _pick, _session_entry, now_ts
from flotilla.sdk import is_sdk

if TYPE_CHECKING:
    from flotilla.server import Server

KINDS = ("task", "ack", "refuse", "status", "blocked", "done", "ask", "answer", "info")


def caller(server: "Server", request: dict) -> str | None:
    """Return the current name of the session that sent a request: by its FLOTILLA_ID, else by its FLOTILLA_NAME and the renames since; None outside a session."""
    if request.get("from_id"):
        return server.log.name_of(request["from_id"])
    name = request.get("from")
    if name is None or name in server.log.board["sessions"]:
        return name
    for event in server.log.events:
        if event["type"] == "session_rename" and event["old"] == name:
            name = event["new"]
    return name


def _delivery(message_id, delivery):
    """Format the result for both new sends and idempotent acknowledgments."""
    return 0, json.dumps({"id": message_id, "delivery": delivery})


def _items(log):
    return flotilla_items(
        log.flotilla_messages,
        now_ts(),
        closed=log.board["closed_messages"],
        redelivered=log.board["redelivered"],
    )


def queued_users(board, stable_id):
    """Iterate pending user sends in durable queue order."""
    return (
        item for item in board["queues"].get(stable_id, []) if item["state"] == "queued"
    )


def delivery_blocked(server, name, stable_id, *, allow_switch=False):
    """Hold input during lifecycle changes, except for explicit switch replay."""
    if allow_switch:
        journal = server.log.pending_switches.get(stable_id, {})
        replay = (
            journal.get("action")
            if journal.get("phase") in ("starting", "resuming")
            else None
        )
        busy = server.busy.get(name) not in (None, "switch-agent", replay)
    else:
        busy = name in server.busy or stable_id in server.log.pending_switches
    return busy or name in server.reloading or name in server.compact_pending


def _peer_message(envelope, recipient, delivered_ts):
    """Log the same message fields for immediate and deferred peer acceptance."""
    return {
        "type": "message",
        "via": "flotilla",
        **_pick(envelope, "id from"),
        "to": recipient,
        **_pick(envelope, "kind text card re"),
        "delivery": "peer",
        "delivered_ts": delivered_ts,
        **_optional(envelope, "reply_required from_id to_id"),
    }


async def say(
    server: "Server", request: dict, stopping: frozenset[str]
) -> tuple[int, str]:
    """Send a flotilla message from the calling session to request["to"], or refuse it; return (exit code, output)."""
    from flotilla.coordination import draft_wait
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
    from flotilla.telemetry.provider_incidents import holding
    from flotilla.usage import cold_cache

    request = {**request, "from": caller(server, request)}
    reason = check(server, request)
    if reason is None:
        await server.poll()
        if request["re"] and request["re"] in server.log.board["closed_messages"]:
            reason = f"{request['re']} is closed"
        else:
            reason = recipient_state(server, request["to"], stopping)
    if reason is not None:
        return refuse(server, request, reason)
    log = server.log
    recipient = request["to"]
    recipient_session = log.board["sessions"][recipient]
    stable_id = recipient_session["id"]
    if request["kind"] == "ack" and not request["text"].strip():
        target = next(
            item for item in log.flotilla_messages if item["id"] == request["re"]
        )
        if _terminal(target):
            delivery = "peer" if target.get("delivered_ts") else "queued"
            return _delivery(target["id"], delivery)

    envelope = _pick(request, "from to kind text card re")
    if sender := log.board["sessions"].get(request["from"]):
        envelope["from_id"] = sender["id"]
    envelope["to_id"] = stable_id
    envelope.update(_optional(request, "reply_required"))
    message_id = f"m{log.peer_message_number + 1}"
    envelope["id"] = message_id
    queued = {"type": "peer_queued", "session": stable_id, **envelope}
    terminal = _terminal(envelope)
    passive = passive_peer(envelope)
    sleeping = is_sleeping(recipient_session)
    action = server.busy.get(recipient) or pending_action(server, stable_id)
    hibernating = (
        sleeping or action in ("hibernate", "wake") or stable_id in server.wake_tasks
    )
    link = server.link(recipient)
    unlinked = recipient not in server.reloading and link is None
    provider_held = holding(server, recipient_session)
    cold_holding = cold_cache.should_hold(server, recipient, recipient_session)
    holdable = cold_cache.is_holdable_peer(envelope)
    cold_held = cold_holding and holdable
    protected = draft_wait.protects(server, recipient)
    held = (
        protected
        or provider_held
        or hibernating
        or cold_held
        or recipient in server.reloading
        or action == "switch-agent"
        or unlinked
        or any(
            prior["session"] == stable_id
            and (passive or not passive_peer(prior))
            and not (
                cold_holding and not holdable and cold_cache.is_holdable_peer(prior)
            )
            for prior in log.board["peer_queue"].values()
        )
        or any(
            item.get("replay_order") is not None
            for item in queued_users(log.board, stable_id)
        )
    )
    ack = envelope["kind"] == "ack"
    events = []
    if terminal or (held and ack and (sleeping or action == "hibernate" or cold_held)):
        queued["initial_delivery" if terminal else "requeue"] = True
        events.extend([_peer_message(envelope, recipient, None), queued])
    elif held:
        events.append(queued)
    if protected:
        events.append(draft_wait.hold(stable_id, peer=message_id))
    if events:
        log.append_many(events)
    if held:
        if hibernating and not provider_held and not (passive or ack):
            ensure_awake(server, recipient, reason="peer_message")
        elif unlinked and not hibernating:
            server.wake_link(recipient)
        return _delivery(message_id, "queued")
    if await deliver_peer(server, queued if terminal else envelope):
        if cold_holding and not holdable:
            await cold_cache.flush_held(server, recipient)
        return _delivery(message_id, "peer")
    if terminal:
        return _delivery(message_id, "queued")
    return 1, f"the runner of {recipient} is not reachable"


def peer_meta(message: dict) -> dict:
    """Return the meta a runner gets with a peer message."""
    meta = _pick(message, "from kind id")
    meta.update({field: message[field] for field in ("card", "re") if message[field]})
    meta.update(_optional(message, "reply_required"))
    return meta


def passive_peer(envelope: dict) -> bool:
    """Return whether an FYI is waiting for its initial runner delivery."""
    return (
        envelope["kind"] == "info"
        and _terminal(envelope)
        and not envelope.get("requeue")
    )


def supports_peer_input(session: dict) -> bool:
    """Return whether the session's driver takes peer input."""
    from flotilla.server import driver_capabilities

    return driver_capabilities(session.get("driver")).get("peer_input", False)


def replay_order(item):
    """Sort captured inputs ahead of ordinary FIFO traffic."""
    order = item.get("replay_order")
    return order if order is not None else float("inf")


def session_peer_queue(server: "Server", stable_id: str) -> list[dict]:
    """Return held peer envelopes for stable_id in delivery order (requeued items first, then FIFO)."""
    _, session = _session_entry(server.log.board, stable_id)
    if session is None or not supports_peer_input(session):
        return []
    items = [
        envelope
        for envelope in server.log.board["peer_queue"].values()
        if envelope["session"] == stable_id and not envelope.get("draft_wait")
    ]

    return sorted(items, key=lambda env: (not env.get("requeue"), replay_order(env)))


def peer_precedes_user(envelope: dict, user_item: dict) -> bool:
    """Return whether a held peer envelope must be delivered before a queued user send."""
    if not envelope.get("requeue"):
        return False
    order = user_item.get("replay_order")
    return order is None or replay_order(envelope) < order


def user_precedes_peer(user_item: dict, envelope: dict) -> bool:
    """Return whether a queued user send must be delivered before a held peer envelope."""
    order = user_item.get("replay_order")
    return order is not None and (
        not envelope.get("requeue") or order < replay_order(envelope)
    )


def record_peer_delivery(
    server: "Server", message_id: str, stable_id: str, *, replay: bool = False
) -> None:
    """Record a matching initial acceptance without clearing captured replay from earlier input."""
    envelope = server.log.board["peer_queue"].get(message_id)
    if (
        envelope is not None
        and envelope["session"] == stable_id
        and envelope.get("initial_delivery")
        and bool(envelope.get("requeue")) == replay
    ):
        server.log.append(
            {"type": "peer_delivery_receipt", "id": message_id, "session": stable_id}
        )


async def deliver_peer(
    server: "Server", envelope: dict, *, allow_switch: bool = False
) -> bool:
    """Deliver one envelope and log it with its allocated ID after the runner accepts it."""
    from flotilla.usage import cold_cache

    if "session" in envelope:
        recipient, session = _session_entry(server.log.board, envelope["session"])
    else:
        recipient = envelope["to"]
        session = (
            server.log.board["sessions"][recipient] if recipient is not None else None
        )
    if session is None or not supports_peer_input(session):
        return False
    initial = envelope.get("initial_delivery", False)
    options = {"initial_delivery": True} if initial else {}
    with cold_cache.defer_flush(server, session["id"]):
        pushed = await server.push_peer(
            recipient,
            envelope["text"],
            peer_meta(envelope),
            allow_switch=allow_switch,
            **options,
        )
    if not pushed:
        return initial and envelope["id"] in server.log.board["peer_delivery_receipts"]
    if initial:
        record_peer_delivery(
            server,
            envelope["id"],
            envelope["session"],
            replay=bool(envelope.get("requeue")),
        )
    elif envelope.get("requeue"):
        server.log.append({"type": "peer_delivered", "id": envelope["id"]})
    else:
        server.log.append(_peer_message(envelope, recipient, now_ts()))
    return True


async def deliver_peers(server: "Server") -> None:
    """Drain held peer sends in recipient order once that runner is reachable."""
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
    from flotilla.usage import cold_cache

    sessions = dict.fromkeys(
        env["session"] for env in server.log.board["peer_queue"].values()
    )
    for stable_id in sessions:
        name, session = _session_entry(server.log.board, stable_id)
        if name is None:
            continue
        envelopes = session_peer_queue(server, stable_id)
        if not envelopes:
            continue
        if is_sleeping(session):
            suppress = cold_cache.suppresses_sleep_wake(server, name, session)
            if any(
                envelope["kind"] != "ack"
                and not passive_peer(envelope)
                and not (suppress and cold_cache.is_holdable_peer(envelope))
                for envelope in envelopes
            ):
                ensure_awake(server, name, reason="peer_message")
            continue
        link = server.link(name)
        if (
            name in server.busy
            or name in server.reloading
            or stable_id in server.wake_tasks
            or stable_id in server.log.pending_switches
            or link is None
        ):
            continue
        cold_holding = cold_cache.should_hold(server, name, session)
        if cold_holding:
            envelopes = [
                env for env in envelopes if not cold_cache.is_holdable_peer(env)
            ]
        for envelope in envelopes:
            if envelope["id"] not in server.log.board["peer_queue"]:
                continue
            if any(
                user_precedes_peer(item, envelope)
                for item in queued_users(server.log.board, stable_id)
            ):
                break
            if not await deliver_peer(server, envelope):
                break
            if cold_holding:
                await cold_cache.flush_held(server, name)


async def deliver_redeliveries(server: "Server") -> None:
    """Drain user-requested redeliveries once the recipient's lifecycle hold lifts and its runner links."""
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping

    if not server.pending_redeliveries:
        return
    items = {each["id"]: each for each in _items(server.log)}
    for message_id, entry in list(server.pending_redeliveries.items()):
        item = items.get(message_id)
        if item is None or item["state"] in ("answered", "closed"):
            server.pending_redeliveries.pop(message_id, None)
            continue
        name, session = _session_entry(server.log.board, entry["session"])
        if session is None or not is_sdk(session):
            server.pending_redeliveries.pop(message_id, None)
            continue
        if not supports_peer_input(session):
            continue
        if is_sleeping(session):
            ensure_awake(server, name, reason="deliver_message")
            continue
        # Any action waits, a stop too: the runner may be leaving, and the session is judged once it ends.
        if (
            delivery_blocked(server, name, entry["session"])
            or session["id"] in server.wake_tasks
            or message_id in server.log.board["peer_queue"]
        ):
            continue
        if not session["running"]:
            server.pending_redeliveries.pop(message_id, None)
            continue
        if server.link(name) is None:
            continue
        if await server.push_peer(name, item["text"], peer_meta(item)):
            server.pending_redeliveries.pop(message_id, None)
            server.log.append(
                {
                    "type": "message_redelivered",
                    "id": message_id,
                    "to": name,
                    "by": "user",
                }
            )


def check(server: "Server", request: dict) -> str | None:
    """Return why the message is refused, checking everything but the recipient's state, or None."""
    sender, recipient, kind = request["from"], request["to"], request["kind"]
    card, re, text = request["card"], request["re"], request["text"]
    sessions = server.log.board["sessions"]
    messages = {message["id"]: message for message in server.log.flotilla_messages}
    if kind not in KINDS:
        return f"unknown kind {kind}; kinds: {', '.join(KINDS)}"
    if recipient not in sessions:
        return f"unknown session {recipient}"
    if not has_edge(load_edges(server.config.home), sender, recipient, sessions):
        return f"graph.json has no edge {sender} -> {recipient}"
    if kind == "task" and not card:
        return "task needs --card"
    if card and card not in server.log.board["cards"]:
        return f"unknown card {card}"
    if kind in ("ack", "answer") and not re:
        return f"{kind} needs --re"
    if re and re not in messages:
        return f"unknown message {re}"
    if re and (messages[re]["from"], messages[re]["to"]) != (recipient, sender):
        return f"{re} was not sent to {sender} by {recipient}"
    if re and messages[re]["kind"] == "ack":
        return f"{re} is an ack and needs no reply"
    if re and re in server.log.board["closed_messages"]:
        return f"{re} is closed"
    if (
        kind == "ack"
        and not text.strip()
        and messages[re]["kind"] == "ask"
        and messages[re].get("reply_required") is True
    ):
        return f"{re} is a question; answer or refuse it"
    if kind != "ack" and not text.strip():
        return "empty text"
    return None


def recipient_state(
    server: "Server", recipient: str, stopping: frozenset[str]
) -> str | None:
    """Return why the recipient cannot take a message now, or None; one in stopping is busy with the stop it had then."""
    from flotilla.lifecycle.auto_hibernate import is_sleeping

    session = server.log.board["sessions"][recipient]
    if recipient in stopping:
        return f"{recipient} is busy with a stop"
    action = server.busy.get(recipient) or pending_action(server, session["id"])
    if action in ("reload", "stop") and recipient not in server.reloading:
        return f"{recipient} is busy with a {action}"
    if not (
        session["running"]
        or is_sleeping(session)
        or action in ("hibernate", "wake")
        or session["id"] in server.wake_tasks
        or recipient in server.reloading
        or action == "switch-agent"
    ):
        return f"{recipient} is not running"
    if (
        action in ("compact", "clear", "restore", "rename")
        or recipient in server.compact_pending
    ) and recipient not in server.reloading:
        return f"{recipient} is busy with a {action or 'compact'}"
    if not is_sdk(session):
        return f"{recipient} is not an SDK session; take it over first"
    if not supports_peer_input(session):
        return f"{recipient} does not accept Flotilla peer messages"
    return None


def refuse(server: "Server", request: dict, reason: str) -> tuple[int, str]:
    """Log the refusal and return its exit code and output."""
    server.log.append(
        {"type": "refused", **_pick(request, "from to kind text"), "reason": reason}
    )
    return 2, f"refused: {reason}"


async def reply(
    server: "Server", request: dict, stopping: frozenset[str]
) -> tuple[int, str]:
    """Reply to message request["re"] with request["kind"]: say it to its sender, on its card; stopping as say takes it."""
    request = {**request, "from": caller(server, request)}
    message = next(
        (each for each in server.log.flotilla_messages if each["id"] == request["re"]),
        None,
    )
    response = {
        **request,
        "to": message["from"] if message else None,
        "card": message["card"] if message else None,
    }
    if message is None and request["from"] is not None:
        return refuse(server, response, f"unknown message {request['re']}")
    return await say(server, response, stopping)


async def add_card(server: "Server", request: dict) -> tuple[int, str]:
    """Log a new card and return its id."""
    card_id = f"c{len(server.log.board['cards']) + 1}"
    server.log.append(
        {
            "type": "card",
            "id": card_id,
            **_pick(request, "title spec"),
            "by": caller(server, request) or "user",
        }
    )
    return 0, card_id


async def list_cards(server: "Server", request: dict) -> tuple[int, str]:
    """Return one line per card: id, state, owner (- for none) and title."""
    return 0, "\n".join(
        f"{card['id']} {card['state']} {card['owner'] or '-'} {card['title']}"
        for card in server.log.board["cards"].values()
    )


async def board_json(server: "Server", request: dict) -> tuple[int, str]:
    """Return the board for agents as JSON: sessions, cards and the open and overdue flotilla messages."""
    caller_name = caller(server, request)
    board = server.board()
    items = _items(server.log)
    sessions = board["sessions"]
    hidden = set()
    if caller_name is not None:
        hidden = {
            name
            for name, entry in sessions.items()
            if entry.get("isolated") and name != caller_name
        }
        sessions = {
            name: entry for name, entry in sessions.items() if name not in hidden
        }
    messages = [
        item
        for item in items
        if item["state"] in ("open", "overdue")
        and not any(involves(item, name) for name in hidden)
    ]
    return 0, json.dumps(
        {"sessions": sessions, "cards": board["cards"], "messages": messages}, indent=1
    )


SOCKET_OPS = {"card_add": add_card, "card_list": list_cards, "board": board_json}
