"""User alerts: questions waiting for the user, long tool calls and usage limits."""

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from flotilla import R, control
from flotilla.api.control import control_errors
from flotilla.coordination import manager_actions
from flotilla.coordination.alerts import alert_view
from flotilla.log import USER_ALERT_EVENTS
from flotilla.telemetry.alarm_base import seen_events
from flotilla.telemetry.provider_incidents import INCIDENT_EVENTS, recover

router = APIRouter()


@router.get("/user-alerts")
async def get_user_alerts(
    after: str | None = Query(None, pattern=r"^\d*$"),
) -> list[dict] | dict:
    """Return the user alerts newest first; with after (a cursor, empty for the first request), {"items", "cursor"} with alerts changed since that cursor and current open resource alerts.

    A cursor is how many events the log had.
    """
    alerts = R.log.board["user_alerts"]
    count = len(R.log.events)
    start = int(after) if after and int(after) <= count else 0
    if not start:
        items = [alert_view(R.flotilla, alert) for alert in reversed(alerts.values())]
        return items if after is None else {"items": items, "cursor": str(count)}
    events = R.log.events[start:]
    changed = {event["id"] for event in events if event["type"] in USER_ALERT_EVENTS}
    for offset in range(start, count):
        changed.update(R.log.session_alert_changes.get(offset, ()))
    actions = R.log.board["manager_actions"]
    changed.update(
        actions[event["id"]]["alert_id"]
        for event in events
        if event["type"] in ("manager_action_decided", "manager_action_finished")
    )
    incidents = R.log.board["provider_incidents"]
    changed.update(
        incidents[event["id"]]["alert_id"]
        for event in events
        if event["type"] in INCIDENT_EVENTS
    )
    changed_secret_ids = {
        event["id"]
        for event in events
        if event["type"] in ("secret_provided", "secret_declined", "secret_revoked")
    }
    if changed_secret_ids:
        changed.update(
            alert["id"]
            for alert in alerts.values()
            if alert["kind"] == "secret_request"
            and alert["data"].get("secret_request_id") in changed_secret_ids
        )
    if incidents and any(
        event["type"]
        in ("session_rename", "session_forget", "session_driver", "session_new")
        for event in events
    ):
        changed.update(incident["alert_id"] for incident in incidents.values())
    # Resource readings refresh in memory without adding a notification each sample.
    changed.update(
        alert["id"]
        for alert in R.log.board["resource_alerts"].values()
        if alert["resolved_ts"] is None
    )
    if not changed:
        return {"items": [], "cursor": str(count)}
    items = [
        alert_view(R.flotilla, alert)
        for alert in reversed(alerts.values())
        if alert["id"] in changed
    ]
    return {"items": items, "cursor": str(count)}


@router.post("/user-alerts/seen")
async def post_all_user_alerts_seen() -> dict:
    """Mark every unseen user alert seen in one pass; return the count newly marked."""
    events = seen_events(*R.log.board["user_alerts"].values())
    if events:
        R.log.append_many(events)
    return {"count": len(events)}


@router.post("/user-alerts/{alert_id}/seen")
async def post_user_alert_seen(alert_id: str) -> dict:
    """Mark a user alert seen, once; return it."""
    alert = R.log.board["user_alerts"].get(alert_id)
    if alert is None:
        raise HTTPException(404, f"unknown user alert {alert_id}")
    if events := seen_events(alert):
        R.log.append_many(events)
    return alert_view(R.flotilla, alert)


class IncidentRecovery(BaseModel):
    """The user's confirmation for the hold displayed in the alert drawer."""

    confirmed: StrictBool
    hold_generation: StrictInt = Field(gt=0)


@router.post("/provider-incidents/{id}/recover")
async def post_provider_incident_recovery(id: str, body: IncidentRecovery) -> dict:
    """Release the confirmed incident generation through the existing queues."""
    if not body.confirmed:
        raise HTTPException(422, "confirm recovery before resuming queued work")
    server = R.flotilla
    async with server.lock:
        incident = server.log.board["provider_incidents"].get(id)
        if incident is None:
            raise HTTPException(404, "unknown provider incident")
        if incident["hold_generation"] != body.hold_generation:
            raise HTTPException(409, "this provider hold has changed")
        recover(server, incident, "confirmed")
        return {"id": id, "status": incident["status"]}


class ManagerDecision(BaseModel):
    """One explicit decision on a manager approval card."""

    model_config = ConfigDict(extra="forbid")
    decision: manager_actions.Decision


@router.post("/session-start-requests/{request_id}/decision")
async def post_manager_decision(request_id: str, body: ManagerDecision) -> dict:
    """Decide either kind of manager action from the board."""
    with control_errors(control.Refused):
        return await manager_actions.decide(R.flotilla, request_id, body.decision)
