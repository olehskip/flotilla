"""Hold and release board-managed work for explicitly shared provider accounts."""

import json
import math
import os
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.coordination.alert_types import INDIVIDUAL_ALERT_KINDS as _individual
from flotilla.coordination.board_alerts import record_with_alert
from flotilla.coordination.messages import _limit_matches_model, epoch
from flotilla.lifecycle import lifecycle_policy as _policy
from flotilla.log import _pick, format_ts, provider_limit
from flotilla.telemetry.alarm_base import AlertLifecycle, seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

OPENED = "provider_incident_opened"
HELD = "provider_incident_held"
RECOVERING = "provider_incident_recovering"
RELEASED = "provider_incident_released"
CLOSED = "provider_incident_closed"
INCIDENT_EVENTS = frozenset((OPENED, HELD, RECOVERING, RELEASED, CLOSED))
KIND = "provider_incident"
SCOPES_ERROR = (
    "FLOTILLA_PROVIDER_INCIDENT_SCOPES must define disjoint provider account scopes"
)
SCOPE_LABEL = re.compile(r"[A-Za-z0-9._-]{1,64}")


def disjoint_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError(SCOPES_ERROR)
    return result


def configure() -> tuple[dict, float]:
    from flotilla.drivers import DRIVERS

    try:
        scopes = json.loads(
            os.environ.get("FLOTILLA_PROVIDER_INCIDENT_SCOPES", "{}"),
            object_pairs_hook=disjoint_object,
        )
    except ValueError:
        raise ValueError(SCOPES_ERROR) from None
    if not isinstance(scopes, dict) or not all(
        SCOPE_LABEL.fullmatch(scope) for scope in scopes
    ):
        raise ValueError(SCOPES_ERROR)
    members_seen = set()
    for settings in scopes.values():
        if not isinstance(settings, dict) or set(settings) != {
            "members",
            "shared_window",
        }:
            raise ValueError(SCOPES_ERROR)
        members, window = settings["members"], settings["shared_window"]
        if (
            not isinstance(members, dict)
            or not members
            or (
                window is not None
                and (not isinstance(window, str) or not window.strip())
            )
            or any(
                not member.strip()
                or not isinstance(driver, str)
                or driver not in DRIVERS
                for member, driver in members.items()
            )
            or not members_seen.isdisjoint(members)
        ):
            raise ValueError(SCOPES_ERROR)
        members_seen.update(members)
    try:
        stagger = float(
            os.environ.get("FLOTILLA_PROVIDER_INCIDENT_STAGGER_SECONDS", "5")
        )
    except ValueError:
        stagger = 0
    if not 0.001 <= stagger <= 86400:
        raise ValueError(
            "FLOTILLA_PROVIDER_INCIDENT_STAGGER_SECONDS must be between 0.001 and 86400 seconds"
        )
    return scopes, stagger


def apply(board: dict, event: dict) -> None:
    kind, incident_id = event["type"], event["id"]
    incidents = board["provider_incidents"]
    if kind == OPENED:
        incidents[incident_id] = {
            **{
                field: event[field]
                for field in (
                    "id",
                    "alert_id",
                    "scope",
                    "members",
                    "cause",
                    "window",
                    "resets_at",
                )
            },
            "hold_generation": 1,
            "status": "held",
            "released": [],
            "next_release_at": None,
            "quota_windows": [(event["window"], event["resets_at"])]
            if event["cause"] == "quota"
            else [],
        }
        board["open_provider_incidents"][event["scope"]] = incident_id
        return
    incident = incidents[incident_id]
    if kind == HELD:
        window = (event["window"], event["resets_at"])
        if event["cause"] == "quota" and window not in incident["quota_windows"]:
            incident["quota_windows"].append(window)
        incident.update(
            {field: event[field] for field in ("cause", "window", "resets_at")},
            status="held",
            hold_generation=incident["hold_generation"] + 1,
            released=[],
            next_release_at=None,
        )
    elif kind == RECOVERING:
        incident["status"] = "recovering"
    elif kind == RELEASED:
        incident["released"].append(event["session"])
        incident["next_release_at"] = event["next_release_at"]
    elif kind == CLOSED:
        incident["status"] = "closed"
        del board["open_provider_incidents"][incident["scope"]]
        board["user_alerts"][incident["alert_id"]]["resolved_ts"] = event["ts"]


def scope_for(server: "Server", session: dict) -> str | None:
    if session.get("kind") != "sdk":
        return None
    for scope, settings in server.provider_scopes.items():
        if settings["members"].get(session["id"]) == session["driver"]:
            return scope
    return None


def records_hold(incident: dict, session: dict) -> bool:
    stable_id = session["id"]
    return (
        session.get("kind") == "sdk"
        and incident["members"].get(stable_id) == session["driver"]
        and stable_id not in incident["released"]
    )


def holding(server: "Server", session: dict) -> dict | None:
    board = server.log.board
    if not board.get("open_provider_incidents"):
        return None
    if scope := scope_for(server, session):
        incident = active_incident(server, scope)
        if incident is not None and records_hold(incident, session):
            return incident
    return None


def session_view(incident: dict) -> dict:
    return _pick(incident, "id scope status cause resets_at")


def affected_sessions(server: "Server", incident: dict) -> list[dict]:
    return [
        {"id": session["id"], "name": name}
        for name, session in sorted(server.log.board["sessions"].items())
        if incident["members"].get(session["id"]) == session.get("driver")
        and scope_for(server, session) == incident["scope"]
    ]


def notice_text(incident: dict, affected: list[dict], limit: int | None = None) -> str:
    cause = (
        "account on hold"
        if incident["cause"] == "account_hold"
        else "shared quota exhausted"
    )
    prefix = f"{incident['scope']}: {cause}"
    names = ", ".join(member["name"] for member in affected)
    text = (
        f"{prefix}. Affected sessions: {names}"
        if names
        else f"{prefix}. No mapped sessions remain."
    )
    if limit is None or len(text) <= limit:
        return text
    suffix = f" … ({len(affected)} affected sessions total)"
    return text[: limit - len(suffix)].rstrip() + suffix


def active_incident(server: "Server", scope: str) -> dict | None:
    board = server.log.board
    if incident_id := board["open_provider_incidents"].get(scope):
        return board["provider_incidents"][incident_id]
    return None


def observe_failure(
    server: "Server",
    scope: str,
    cause: str,
    window: str | None = None,
    resets_at: str | None = None,
) -> None:
    log = server.log
    evidence = {"cause": cause, "window": window, "resets_at": resets_at}
    if incident := active_incident(server, scope):
        if incident["cause"] == "account_hold" and cause == "quota":
            return
        if (
            cause == "quota"
            and incident["cause"] == "quota"
            and resets_at < incident["resets_at"]
        ):
            return
        if incident["status"] != "held" or any(
            incident[key] != value for key, value in evidence.items()
        ):
            log.append({"type": HELD, "id": incident["id"], **evidence})
        return
    lifecycle = AlertLifecycle(server, KIND)
    members = server.provider_scopes[scope]["members"]
    opened = {
        "type": OPENED,
        "id": f"pi{log.made[OPENED] + 1}",
        "alert_id": lifecycle.next_id,
        "scope": scope,
        "members": members,
        **evidence,
    }
    record_with_alert(
        lifecycle,
        opened,
        notice_text(opened, affected_sessions(server, opened)),
        {"incident_id": opened["id"]},
    )


def observe_limit(link, line: dict) -> None:
    if line.get("incident_source") != "primary":
        return
    from flotilla.sdk import epoch_ts, session_name

    server = link.server
    name = session_name(server, link.session_id)
    if name is None or server.link(name) is not link:
        return
    session = server.log.board["sessions"][name]
    scope = scope_for(server, session)
    if scope is None:
        return
    window = provider_limit(session["driver"], line["rate_limit_type"])
    resets_at = epoch_ts(line["resets_at"])
    utilization = line["utilization"]
    if window != server.provider_scopes[scope][
        "shared_window"
    ] or not _limit_matches_model(window, None):
        return
    if resets_at is None or epoch(resets_at) <= time.time():
        return
    if line["status"] == "rejected" and utilization == 1:
        observe_failure(server, scope, "quota", window, resets_at)
    elif (
        line["status"] == "allowed" and utilization is not None and 0 <= utilization < 1
    ):
        incident = active_incident(server, scope)
        if (
            incident is not None
            and incident["status"] == "held"
            and incident["cause"] == "quota"
            and window == incident["window"]
            and resets_at >= incident["resets_at"]
        ):
            recover(server, incident, "allowed")


def grouped_error(link, name: str, session: dict, line: dict, replay: bool) -> bool:
    if not (line.get("provider_account_hold") or line.get("provider_quota")):
        return False
    server = link.server
    scope = scope_for(server, session)
    if scope is None or server.link(name) is not link:
        return False
    if line.get("provider_account_hold") is True:
        if not replay:
            observe_failure(server, scope, "account_hold")
            return True
        incident = active_incident(server, scope)
        return incident is not None and incident["cause"] == "account_hold"
    quota = line["provider_quota"]
    from flotilla.sdk import epoch_ts

    return suppress_usage(
        server,
        session,
        provider_limit(session["driver"], quota["window"]),
        epoch_ts(quota["resets_at"]),
    )


def suppress_usage(
    server: "Server", session: dict, window: str, resets_at: str | None
) -> bool:
    incidents = server.log.board.get("provider_incidents")
    if not incidents or resets_at is None:
        return False
    scope = scope_for(server, session)
    return scope is not None and any(
        incident["scope"] == scope
        and incident["members"].get(session["id"]) == session["driver"]
        and (window, resets_at) in incident["quota_windows"]
        for incident in incidents.values()
    )


def recover(server: "Server", incident: dict, reason: str) -> None:
    """Start recovery and acknowledge the alert only on explicit confirmation."""
    if incident["status"] == "held":
        events = [{"type": RECOVERING, "id": incident["id"], "reason": reason}]
        if reason == "confirmed":
            events.extend(
                seen_events(server.log.board["user_alerts"].get(incident["alert_id"]))
            )
        server.log.append_many(events)


def waiting_work(
    server: "Server", name: str, session: dict, now: float
) -> tuple | None:
    """Rank queued input by arrival before notices and automatic continuations."""
    from flotilla.coordination.board_alerts import BATCH_SECONDS, HOLD_SECONDS
    from flotilla.coordination.say import passive_peer
    from flotilla.lifecycle.auto_continue import held, session_plan
    from flotilla.lifecycle.auto_hibernate import (
        WAKING_ALERT_KINDS,
        _unnotified,
        is_sleeping,
    )

    board = server.log.board
    stable_id = session["id"]
    sleeping = is_sleeping(session)
    if name in server.compact_pending or _policy.transitioning(server, name, stable_id):
        return None
    link = server.link(name)
    if not sleeping and (not session["running"] or link is None):
        return None
    if sleeping and _policy.wake_delayed(server, stable_id):
        return None
    queued_times = [
        item["ts"]
        for item in board["queues"].get(stable_id, ())
        if item["state"] == "queued"
    ]
    peers = [
        item
        for item in board["peer_queue"].values()
        if item["session"] == stable_id
        and (
            not passive_peer(item) or (not sleeping and link is not None and link.busy)
        )
    ]
    if not sleeping or queued_times or any(item["kind"] != "ack" for item in peers):
        queued_times.extend(item["ts"] for item in peers)
    if queued_times:
        return (0, min(queued_times), stable_id)
    clock = time.monotonic()
    notice_ready = clock - server.alerts_sent.get(stable_id, -math.inf) >= BATCH_SECONDS
    ready = (1, "", stable_id)
    if _policy.redelivery(server, stable_id):
        return ready
    for alert in server.pending_alerts:
        if alert["to"] != stable_id:
            continue
        if sleeping:
            if alert["kind"] in WAKING_ALERT_KINDS:
                return ready
        elif clock - alert["since"] >= HOLD_SECONDS and (
            notice_ready or alert["kind"] in _individual
        ):
            return ready
    if any(
        _unnotified(board, field, stable_id)
        for field in ("process_pings", "file_pings")
    ):
        return ready
    if not sleeping:
        if _unnotified(board, "process_stops", stable_id):
            return ready
        for key, alert in board["resource_alerts"].items():
            if (
                key in server.resources.ready
                and stable_id not in alert["notified"]
                and any(member["id"] == stable_id for member in alert["sessions"])
            ):
                return ready
        for key in server.reloaded_subagent_sends:
            item = board["subagent_sends"].get(key)
            if (
                item is not None
                and item["session"] == stable_id
                and item["state"] == "queued"
            ):
                return ready
    if session.get("error") and (sleeping or not held(server, name, session)):
        plan = session_plan(server, name, session, now)
        if plan is not None and plan["state"] == "due":
            return ready
    return None


def advance(server: "Server", now: float) -> None:
    """Release at most one waiting session per recovering incident on each sweep."""
    from flotilla.lifecycle.auto_continue import MARGIN_SECONDS

    log = server.log
    board = log.board
    for incident_id in list(board["open_provider_incidents"].values()):
        incident = board["provider_incidents"][incident_id]
        if incident["status"] == "held" and (
            incident["cause"] == "quota"
            and now >= epoch(incident["resets_at"]) + MARGIN_SECONDS
        ):
            recover(server, incident, "reset")
        if incident["status"] != "recovering" or (
            incident["next_release_at"] and now < epoch(incident["next_release_at"])
        ):
            continue
        candidates = [
            rank
            for member in affected_sessions(server, incident)
            if member["id"] not in incident["released"]
            and (
                rank := waiting_work(
                    server, member["name"], board["sessions"][member["name"]], now
                )
            )
            is not None
        ]
        if not candidates:
            log.append({"type": CLOSED, "id": incident_id})
            continue
        deadline = math.ceil((now + server.provider_incident_stagger) * 1000) / 1000
        log.append(
            {
                "type": RELEASED,
                "id": incident_id,
                "session": min(candidates)[2],
                "next_release_at": format_ts(datetime.fromtimestamp(deadline, UTC)),
            }
        )
