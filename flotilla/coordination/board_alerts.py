"""Alerts: sessions are told when a summary, the graph or a session they deal with changes, and of the messages they owe a reply to that turned overdue."""

import time
from typing import TYPE_CHECKING

from flotilla.coordination.alert_types import (
    DRAFT_BYPASS_KINDS,
    INDIVIDUAL_ALERT_KINDS,
    WAKING_ALERT_KINDS,
)
from flotilla.coordination.graph import (
    DEFAULT_EDGES,
    expand,
    graph_path,
    has_edge,
    load_edges,
)
from flotilla.coordination.messages import OVERDUE_SECONDS, epoch, flotilla_items
from flotilla.infra.timing import format_duration, seconds
from flotilla.log import now_ts
from flotilla.telemetry.alarm_base import AlertLifecycle

if TYPE_CHECKING:
    from flotilla.server import Server

BATCH_SECONDS = seconds("FLOTILLA_ALERT_BATCH_SECONDS", 5)
HOLD_SECONDS = 0.75 * seconds("FLOTILLA_POLL_SECONDS", 2)
OPEN = ("open", "overdue")
RUNNER_TRANSITIONS = (
    "reload",
    "clear",
    "restore",
    "compact",
    "switch-agent",
    "hibernate",
    "wake",
)
REMIND_MAX_SECONDS = seconds("FLOTILLA_OVERDUE_REMIND_MAX_SECONDS", 24 * 60 * 60)


def record_with_alert(
    lifecycle: AlertLifecycle, record: dict, text: str, data: dict
) -> None:
    """Commit a request or incident before its notification in one log batch."""
    alert = {
        "type": "user_alert",
        "id": lifecycle.next_id,
        "kind": lifecycle.kind,
        "session": record.get("session"),
        "text": text,
        "data": data,
    }
    lifecycle.server.log.append_many([record, alert])


def queue_alert(
    server: "Server",
    name: str,
    kind: str,
    text: str,
    ids: tuple[str, ...] = (),
    meta: dict | None = None,
) -> None:
    """Keep overdue message ids and optional envelope metadata until delivery."""
    entry = {
        "to": server.log.board["sessions"][name]["id"],
        "kind": kind,
        "text": text,
        "ids": list(ids),
        "since": time.monotonic(),
        "ts": now_ts(),
    }
    if meta:
        entry["meta"] = dict(meta)
    from flotilla.coordination import draft_wait

    if kind not in DRAFT_BYPASS_KINDS and draft_wait.protects(server, name):
        entry.pop("since")
        server.log.append(draft_wait.hold(entry["to"], alert=entry))
    else:
        server.pending_alerts.append(entry)


def senders(server: "Server", name: str, edges: list[list] | None = None) -> list[str]:
    """Return the sessions that share a graph.json pair with a session, in name order, never the session itself."""
    sessions = server.log.board["sessions"]
    if sessions.get(name, {}).get("isolated"):
        return []
    edges = load_edges(server.config.home) if edges is None else edges
    return [
        other
        for other in sorted(sessions)
        if other != name and has_edge(edges, other, name, sessions)
    ]


def _notify_peers(server, name, kind, text):
    for other in senders(server, name):
        queue_alert(server, other, kind, text)


def summary_alerts(server: "Server", name: str, text: str) -> None:
    queue_alert(
        server,
        name,
        "summary",
        f"Your summary changed. You are now responsible for: {text}",
    )
    _notify_peers(server, name, "summary", f"{name}'s summary changed: {text}")


def role_alerts(
    server: "Server", name: str, role: str, previous: str | None = None
) -> None:
    """Queue an alert to a session when its role changes."""
    from flotilla.server import driver_capabilities

    session = server.log.board["sessions"].get(name)
    if session is None or not driver_capabilities(session.get("driver")).get(
        "peer_input"
    ):
        return
    if role == "manager":
        detail = "Manager tools (start_session, set_pair) and manager prompts take effect on the next Reload."
    elif previous == "manager":
        detail = "Manager tools and manager prompts are removed on the next Reload."
    else:
        detail = "Role prompts update on the next Reload."
    queue_alert(server, name, "role", f"Your role changed to {role}. {detail}")


def file_edges(server: "Server") -> list[list]:
    """Return the pairs graph.json has now in normal form, applying role defaults if the file exists."""
    path = graph_path(server.config.home)
    if not path.exists():
        return DEFAULT_EDGES
    return load_edges(server.config.home, server.log.board["sessions"])


def _snapshot_graph(server):
    server.graph_edges = file_edges(server)
    server.graph_session_isolation = {
        name: bool(session.get("isolated"))
        for name, session in server.log.board["sessions"].items()
    }


def graph_alerts(server: "Server") -> None:
    """Compare both graphs on today's sessions, respecting historical isolation."""
    before, previous = server.graph_edges, server.graph_session_isolation
    _snapshot_graph(server)
    edges, isolation = server.graph_edges, server.graph_session_isolation
    if before is None or (before == edges and previous == isolation):
        return
    sessions = server.log.board["sessions"]
    old_sessions = {
        name: dict(session, isolated=(previous or {}).get(name, isolation[name]))
        for name, session in sessions.items()
    }
    old = {tuple(pair) for pair in expand(before, old_sessions)}
    new = {tuple(pair) for pair in expand(edges, sessions)}
    for one, other in sorted(old - new):
        queue_alert(server, one, "graph", f"You can no longer message {other}.")
        queue_alert(server, other, "graph", f"You can no longer message {one}.")
    for one, other in sorted(new - old):
        queue_alert(
            server, one, "graph", now_messages(other, sessions[other]["summary"])
        )
        queue_alert(server, other, "graph", now_messages(one, sessions[one]["summary"]))


def now_messages(name: str, summary: str) -> str:
    """Return the line of an added pair to one of its ends: "You can now message B: <summary>"."""
    head = f"You can now message {name}"
    return f"{head}: {summary}" if summary else f"{head}."


def _messages(server, now):
    board = server.log.board
    return flotilla_items(
        server.log.flotilla_messages,
        now,
        closed=board["closed_messages"],
        redelivered=board["redelivered"],
    )


def session_alerts(
    server: "Server",
    name: str,
    before: dict | None,
    after: dict,
    *,
    was_hibernated: bool = False,
) -> None:
    """Suppress transient changes during runner maintenance or hibernation."""
    sessions = server.log.board["sessions"]
    session = sessions.get(name)
    if before is None or before["running"] == after["running"]:
        return
    if server.busy.get(name) in RUNNER_TRANSITIONS:
        return
    if after["running"] and was_hibernated:
        return
    if session is not None and (
        session["id"] in server.log.pending_switches
        or (not after["running"] and session.get("hibernated"))
    ):
        return
    if after["running"]:
        _notify_peers(server, name, "session", f"{name} is running again.")
        return
    _notify_peers(
        server,
        name,
        "session",
        f"{name} stopped; messages to it are refused until it runs again.",
    )
    waiting: dict[str, list[str]] = {}
    for item in _messages(server, now_ts()):
        if item["to"] == name and item["state"] in OPEN and item["from"] in sessions:
            waiting.setdefault(item["from"], []).append(item["id"])
    for other, ids in sorted(waiting.items()):
        text = f"Your open messages to {name} ({', '.join(ids)}) may not be answered."
        queue_alert(server, other, "session", text)


def renamed_alerts(server: "Server", old: str, new: str) -> None:
    _snapshot_graph(server)
    _notify_peers(server, new, "session", f"{old} is now called {new}.")


def forgotten_alerts(server: "Server", name: str) -> None:
    _notify_peers(server, name, "session", f"{name} was removed from the board.")


def remindable(server: "Server") -> list[dict]:
    """Ignore messages sent before either current session started."""
    sessions = server.log.board["sessions"]
    now = now_ts()
    return [
        item
        for item in _messages(server, now)
        if item["state"] == "overdue"
        and item["from"] in sessions
        and item["to"] in sessions
        and item["sent"] >= sessions[item["to"]]["started"]
        and item["sent"] >= sessions[item["from"]]["started"]
        and AlertLifecycle.within(epoch(now), epoch(item["sent"]), REMIND_MAX_SECONDS)
    ]


def overdue_alerts(server: "Server") -> None:
    reminded = server.log.board["overdue_reminded"]
    queued = {each for alert in server.pending_alerts for each in alert["ids"]}
    for queue in server.log.board["draft_wait"].values():
        for item in queue["items"]:
            if "alert" in item:
                queued.update(item["alert"]["ids"])
    owed: dict[str, list[dict]] = {}
    for item in remindable(server):
        if not AlertLifecycle.duplicate(item["id"], reminded, queued):
            owed.setdefault(item["to"], []).append(item)
    waited = format_duration(max(60, int(OVERDUE_SECONDS)))
    for name, items in owed.items():
        lines = []
        for item in items:
            if item.get("reply_required") and item["kind"] == "ask":
                instruction = "answer it or refuse it"
            elif item.get("reply_required") or item["kind"] == "task":
                instruction = "acknowledge it or refuse it"
            else:
                instruction = (
                    "answer it if it asks something, ack it if not, or refuse it"
                )
            lines.append(
                f"{item['id']} from {item['from']} ({item['kind']}) has waited {waited} "
                f"for your reply: {instruction}; inbox() has its text."
            )
        queue_alert(
            server,
            name,
            "overdue",
            "\n".join(lines),
            tuple(item["id"] for item in items),
        )


def still_due(alerts: list[dict], due: set[str]) -> list[dict]:
    """Filter overdue lines and ids in lockstep."""
    kept = []
    for alert in alerts:
        if not alert["ids"]:
            kept.append(alert)
            continue
        pairs = [
            (message_id, line)
            for message_id, line in zip(alert["ids"], alert["text"].split("\n"))
            if message_id in due
        ]
        if pairs:
            ids, lines = zip(*pairs)
            kept.append(dict(alert, ids=list(ids), text="\n".join(lines)))
    return kept


def discard_alerts(server, targets):
    """Remove only the queued objects accepted for delivery."""
    dropped = {id(alert) for alert in targets}
    server.pending_alerts = [a for a in server.pending_alerts if id(a) not in dropped]


async def push_alerts(
    server: "Server",
    name: str,
    targets: list[dict],
    sending: list[dict],
    *,
    coalesced: bool = False,
) -> tuple[str, str] | None:
    """Send in arrival order and discard only accepted queue entries."""
    kind = ",".join(dict.fromkeys(alert["kind"] for alert in sending))
    text = "\n".join(alert["text"] for alert in sending)
    meta = {"kind": kind}
    if not coalesced and len(sending) == 1 and isinstance(sending[0].get("meta"), dict):
        meta.update(sending[0]["meta"])
    if not await server.push_peer(name, text, meta):
        return None
    if targets:
        discard_alerts(server, targets)
    return kind, text


async def _deliver(
    server, name, session_id, targets, sending, holding, *, individual=False, done=None
):
    from flotilla.usage import cold_cache

    with cold_cache.defer_flush(server, session_id):
        accepted = await push_alerts(server, name, targets, sending)
    if accepted is None:
        return False
    kind, text = accepted
    if individual:
        from flotilla.coordination.delegates import ANSWER_HEAD_CHARS

        if len(text) > ANSWER_HEAD_CHARS:
            text = text[: ANSWER_HEAD_CHARS - 1] + "…"
    else:
        server.alerts_sent[session_id] = time.monotonic()
    events = [AlertLifecycle(server, kind).peer_event(name, text)]
    if not individual:
        ids = [each for alert in sending for each in alert["ids"]]
        if ids:
            events.append({"type": "overdue_reminded", "to": name, "ids": ids})
    if done:
        events.append(done)
    server.log.append_many(events)
    if holding:
        await cold_cache.flush_held(server, name)
    return True


async def deliver_held_alert(server, name, alert, done):
    """Recheck reminders and acknowledge the held entry with its audit event."""
    sending = [alert]
    if alert["ids"]:
        sending = still_due(sending, {m["id"] for m in remindable(server)})
    if not sending:
        server.log.append(done)
        return True
    return await _deliver(
        server,
        name,
        alert["to"],
        [],
        sending,
        False,
        individual=alert["kind"] in INDIVIDUAL_ALERT_KINDS,
        done=done,
    )


async def deliver_alerts(server: "Server") -> None:
    """Retry refused envelopes and batch ordinary alerts per session."""
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
    from flotilla.usage import cold_cache

    due = (
        {item["id"] for item in remindable(server)}
        if any(a["ids"] for a in server.pending_alerts)
        else set()
    )
    batches: dict[str, list[dict]] = {}
    for alert in server.pending_alerts:
        batches.setdefault(alert["to"], []).append(alert)
    for session_id, alerts in batches.items():
        name = server.log.name_of(session_id)
        if name is None:
            server.pending_alerts = [
                each for each in server.pending_alerts if each["to"] != session_id
            ]
            continue
        session = server.log.board["sessions"][name]
        if is_sleeping(session):
            for alert in alerts:
                if alert["kind"] in WAKING_ALERT_KINDS:
                    ensure_awake(server, name, reason=alert["kind"])
                    break
            continue
        now = time.monotonic()
        for alert in alerts:
            if alert["kind"] not in INDIVIDUAL_ALERT_KINDS:
                continue
            holding = cold_cache.should_hold(server, name, session)
            if not holding and not AlertLifecycle.due(
                now, alert["since"], HOLD_SECONDS
            ):
                continue
            if not await _deliver(
                server, name, session_id, [alert], [alert], holding, individual=True
            ):
                break
        targets = [
            a
            for a in server.pending_alerts
            if a["to"] == session_id and a["kind"] not in INDIVIDUAL_ALERT_KINDS
        ]
        if not targets:
            continue
        holding = cold_cache.should_hold(server, name, session)
        if holding:
            targets = [
                a for a in targets if not cold_cache.is_holdable_alert_kind(a["kind"])
            ]
            if not targets:
                continue
        elif not AlertLifecycle.due(
            now, targets[0]["since"], HOLD_SECONDS
        ) or not AlertLifecycle.due(
            now, server.alerts_sent.get(session_id, -BATCH_SECONDS), BATCH_SECONDS
        ):
            continue
        # A correlated alert needs its own envelope.
        for index, alert in enumerate(targets):
            if (alert.get("meta") or {}).get("id"):
                targets = targets[: max(1, index)]
                break
        sending = still_due(targets, due)
        if sending:
            await _deliver(server, name, session_id, targets, sending, holding)
        else:
            discard_alerts(server, targets)
