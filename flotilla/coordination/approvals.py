"""Routing driver permission prompts to a session's managing manager and tracking their lifecycle."""

import json
from typing import TYPE_CHECKING

from flotilla.control import Refused, Unknown
from flotilla.coordination import interactive_requests as _requests
from flotilla.coordination.alerts import (
    ensure_driver_question_alert,
    resolve_driver_question_alert,
    resolve_permission_choice,
)
from flotilla.coordination.interactive_requests import (
    decision_kind_for,
    permission_options,
)
from flotilla.log import _pick
from flotilla.sdk import schedule_task

if TYPE_CHECKING:
    from flotilla.sdk import RunnerLink
    from flotilla.server import Server


def _routed_approval_text(event, worker_name):
    """Format the peer ask using the same options used for answer validation."""
    lines = [f"Redirected permission approval {event['id']} from {worker_name}:"]
    if tool := event["tool"]:
        lines.append(f"Tool: {tool}")
    if event["question"]:
        lines.append(event["question"])
    options = permission_options(event["questions"])
    lines.extend(_requests.option_lines([label for label, _, _ in options]))
    lines.append(
        "Reply with answer(id, text) using one of the options above (label or option number) "
        "to approve/deny directly, or refuse(id, reason) to escalate to the user."
    )
    return "\n".join(lines)


def _escalated_extra_data(server: "Server", approval: dict) -> dict:
    """Build user_alert extra_data linking an escalated driver permission back to its approval."""
    name = _requests.routed_name(server, approval, "routed_to")
    return {
        "approval_id": approval["id"],
        **_requests.optional_fields(approval, _requests.ROUTING_FIELDS),
        "routed_to_name": name,
        "escalated_from": approval.get("routed_to"),
        "escalated_from_name": name,
    }


def approval_view(server: "Server", approval: dict) -> dict:
    """Expose only driver approval fields and current session names."""
    optional = "tool_use_id tool resolved_ts resolution_reason answer decision_kind"
    return {
        **_pick(approval, "id driver_question_id ts"),
        "question": approval.get("question") or "",
        "questions": list(approval.get("questions") or []),
        **_requests.optional_fields(approval, optional),
        **_requests.routing_view(server, approval),
    }


_APPROVALS = _requests.Requests(
    "driver_approvals",
    "approval",
    lambda row: (
        None
        if row.get("resolved_ts") is None
        else row.get("resolution_reason") or "closed"
    ),
)


def approvals(
    server: "Server", only_open: bool, session: str | None = None
) -> list[dict]:
    """List approvals in log order, optionally by session and open state."""
    rows = _APPROVALS.rows(server.log.board, session, only_open)
    return [approval_view(server, row) for row in rows]


def open_approval_for_question(
    server: "Server", session_id: str, question_id: str
) -> dict | None:
    """Return the open routed driver approval for (session_id, question_id), or None."""
    if not session_id or not question_id:
        return None
    for row in _APPROVALS.rows(server.log.board):
        if row["session"] == session_id and row["driver_question_id"] == question_id:
            return row
    return None


effective_redirect = _APPROVALS.effective_redirect
find_open_routed_approval = _APPROVALS.routed


def enrich_question_event(server: "Server", session_id: str, event: dict) -> dict:
    """Return a copy of a live question or question_closed event enriched with approval provenance."""
    enriched = dict(event)
    qid = event.get("id")
    if not isinstance(qid, str) or not qid:
        return enriched
    if event.get("type") == "question":
        if approval := open_approval_for_question(server, session_id, qid):
            view = approval_view(server, approval)
            enriched["approval_id"] = view["id"]
            enriched.update(_pick(view, _requests.ROUTING_FIELDS))
    elif event.get("type") == "question_closed":
        for row in reversed(server.log.board["driver_approvals"].values()):
            if row["session"] == session_id and row["driver_question_id"] == qid:
                view = approval_view(server, row)
                fields = _pick(view, "answered_via answered_by decision_kind routed_to")
                enriched.update(
                    {key: value for key, value in fields.items() if value is not None}
                )
                break
    return enriched


def handle_driver_permission(
    link: "RunnerLink", session_id: str, question: dict
) -> dict:
    """Handle an incoming driver permission prompt: route to manager or raise a user alert."""
    server = link.server

    def alert_user():
        """Report direct delivery when no manager can handle this prompt."""
        alert = ensure_driver_question_alert(server, session_id, question)
        return {"action": "alerted", "alert_id": alert["id"] if alert else None}

    qid = question.get("id")
    if question.get("kind") != "permission" or not isinstance(qid, str) or not qid:
        return alert_user()
    existing = open_approval_for_question(server, session_id, qid)
    if existing is not None:
        if existing.get("escalated_ts") is not None:
            ensure_driver_question_alert(
                server,
                session_id,
                question,
                extra_data=_escalated_extra_data(server, existing),
            )
            return {"action": "escalated", "approval_id": existing["id"]}
        return {"action": "existing", "approval_id": existing["id"]}
    key = (session_id, qid)
    if key in server.routing_approvals:
        return {"action": "in_flight"}
    name = server.log.name_of(session_id)
    if _APPROVALS.target(server, name) is None:
        return alert_user()
    server.routing_approvals.add(key)
    try:
        schedule_task(server, route_or_alert(server, session_id, dict(question)))
    except Exception:
        server.routing_approvals.discard(key)
        raise
    return {"action": "routing"}


async def route_or_alert(
    server: "Server", session_id: str, question: dict
) -> dict | None:
    """Route a driver permission prompt to the managing manager under server.lock, falling back to user alert."""
    qid = question.get("id")
    if not isinstance(qid, str) or not qid:
        return None
    stopping = _requests.stopping_sessions(server)
    try:
        async with server.lock:
            name = server.log.name_of(session_id)
            session = server.log.board["sessions"].get(name) if name else None
            if session is None or not session.get("running"):
                return None
            link = server.link(name)
            if link is None or qid not in link.questions:
                return None
            existing = open_approval_for_question(server, session_id, qid)
            if existing is not None:
                return approval_view(server, existing)
            target = _APPROVALS.target(server, name)
            raw = _requests.driver_questions(question) if target else []
            if not raw:
                ensure_driver_question_alert(server, session_id, question)
                return None
            aid = f"da{server.log.made['driver_approval_routed'] + 1}"
            event = {
                "type": "driver_approval_routed",
                "id": aid,
                "session": session_id,
                "driver_question_id": qid,
                "tool_use_id": question.get("tool_use_id") or qid,
                "tool": question.get("tool"),
                "question": "\n".join(str(q.get("question") or "") for q in raw),
                "questions": raw,
            }
            text = _routed_approval_text(event, name)
            route = await _requests.route(server, name, target, text, stopping)
            # The runner can close the prompt or leave while say is in progress.
            current = server.log.name_of(session_id)
            link = server.link(current) if current else None
            pending = link is not None and qid in link.questions
            if not route:
                if pending:
                    ensure_driver_question_alert(server, session_id, question)
                return None
            event.update(route)
            session = server.log.board["sessions"].get(current) if current else None
            if session and session.get("running") and pending:
                server.log.append(event)
                link.publish(
                    enrich_question_event(server, session_id, link.questions[qid])
                )
            else:
                events = [event, _resolution(aid, "cancelled")]
                _requests.finish(server, route, events, "flotilla", close_at=1)
            return approval_view(server, server.log.board["driver_approvals"][aid])
    finally:
        server.routing_approvals.discard((session_id, qid))


def escalate(
    server: "Server",
    approval_id: str,
    reason: str,
    *,
    by: str = "flotilla",
    close_by: str | None = None,
) -> dict:
    """Escalate an open routed driver approval to a normal user permission alert."""
    approval = _APPROVALS.require(server, approval_id)
    event = _requests.escalate(
        server, approval, "driver_approval_escalated", reason, by, close_by
    )
    if event is None:
        return approval_view(server, approval)
    session_id = approval["session"]
    qid = approval["driver_question_id"]
    worker_name = server.log.name_of(session_id)
    link = server.link(worker_name) if worker_name else None
    live_q = link.questions.get(qid) if link is not None else None
    payload = (
        dict(live_q)
        if isinstance(live_q, dict)
        else {
            "id": qid,
            "kind": "permission",
            "tool": approval.get("tool"),
            "tool_use_id": approval.get("tool_use_id") or qid,
            "questions": list(approval.get("questions") or []),
        }
    )
    ensure_driver_question_alert(
        server, session_id, payload, extra_data=_escalated_extra_data(server, approval)
    )
    if link is not None and live_q is not None:
        link.publish(enrich_question_event(server, session_id, live_q))
    return approval_view(server, approval)


def _resolution(aid, reason, answer=None, decision_kind=None):
    """Keep actor fields empty for cancellations."""
    return {
        "type": "driver_approval_resolved",
        "id": aid,
        "reason": reason,
        "answer": answer,
        "decision_kind": decision_kind,
        "answered_via": None,
        "answered_by": None,
        "answered_by_name": None,
    }


def resolve_for_question(
    server: "Server",
    session_id: str,
    question_id: str,
    *,
    reason: str,
    answer: str | None = None,
    decision_kind: str | None = None,
    answered_via: str | None = None,
    answered_by: str | None = None,
    answered_by_name: str | None = None,
    close_by: str = "flotilla",
) -> dict | None:
    """Resolve an open routed driver approval for (session_id, question_id) if present."""
    approval = open_approval_for_question(server, session_id, question_id)
    if approval is None:
        return None
    event = _resolution(approval["id"], reason, answer, decision_kind)
    if reason == "answered":
        actor = server.pending_permission_actors.get((session_id, question_id)) or {}
        event.update(
            answered_via=answered_via,
            answered_by=answered_by,
            answered_by_name=answered_by_name,
        )
        fields = "answer decision_kind answered_via answered_by answered_by_name"
        for field in fields.split():
            if event[field] is None:
                event[field] = actor.get(field)
        if close_by == "flotilla" and actor.get("close_by"):
            close_by = actor["close_by"]
        if event["answered_via"] is None:
            event["answered_via"] = "user"
        answer = event["answer"]
        if event["decision_kind"] is None and answer is not None:
            opts = permission_options(approval.get("questions") or [])
            event["decision_kind"] = decision_kind_for(
                opts, *(resolve_permission_choice(opts, answer) or (None, answer))
            )
        if event["answered_by"] is not None and event["answered_by_name"] is None:
            event["answered_by_name"] = server.log.name_of(event["answered_by"])
    _requests.finish(server, approval, [event], close_by)
    return approval_view(server, approval)


async def answer_routed_approval(
    server: "Server", manager_name: str, message_id: str, raw_text: str
) -> tuple[int, str]:
    """Resolve a routed driver approval directly from a manager's peer answer tool call."""
    from flotilla import control

    if (
        message_id in server.log.board["closed_messages"]
        or (approval := find_open_routed_approval(server, message_id)) is None
    ):
        return 2, f"refused: {message_id} is closed"
    mgr_session = server.log.board["sessions"].get(manager_name)
    if mgr_session is None or mgr_session["id"] != approval.get("routed_to"):
        return 2, f"refused: {message_id} is not routed to {manager_name}"
    opts = permission_options(approval.get("questions") or [])
    resolved = resolve_permission_choice(opts, raw_text)
    if resolved is None:
        labels = ", ".join(label for label, _, _ in opts)
        return (
            2,
            f"refused: invalid permission choice: {raw_text!r}; expected one of: {labels}",
        )
    _, canonical_label = resolved
    worker_name = server.log.name_of(approval["session"])
    try:
        if worker_name is None:
            raise Unknown(f"{message_id} is closed")
        raw = approval.get("questions") or []
        first = raw[0] if raw and isinstance(raw[0], dict) else {}
        prompt = str(first.get("question") or approval.get("question") or "")
        await control.answer_question(
            server,
            worker_name,
            approval["driver_question_id"],
            {prompt: canonical_label},
            answered_via="manager",
            answered_by=mgr_session["id"],
            answered_by_name=manager_name,
            _locked=True,
        )
    except Unknown as error:
        resolve_for_question(
            server,
            approval["session"],
            approval["driver_question_id"],
            reason="cancelled",
        )
        return 2, f"refused: {error}"
    except Refused as error:
        return 2, f"refused: {error}"
    return 0, json.dumps(
        {
            "id": message_id,
            "approval_id": approval["id"],
            "answered": True,
            "answer": canonical_label,
        }
    )


def _cancel_obsolete(server, approval):
    """Cancel a stopped worker's approval or a prompt its runner has closed."""
    sid, qid = approval["session"], approval["driver_question_id"]
    name = server.log.name_of(sid)
    session = server.log.board["sessions"].get(name) if name else None
    if session and session.get("running"):
        link = server.link(name)
        if link is None or qid in link.questions:
            return False
    resolve_for_question(server, sid, qid, reason="cancelled")
    resolve_driver_question_alert(server, sid, qid, reason="cancelled")
    return True


def check_routed_approvals(server: "Server") -> list[str]:
    """Escalate open routed driver approvals whose manager became unavailable or whose peer message closed."""
    return _APPROVALS.check(server, escalate, _cancel_obsolete)
