"""Route session questions and user alerts, and link answers to chat messages."""

import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.control import Refused
from flotilla.coordination import interactive_requests as _requests
from flotilla.coordination.alerts import AGENT_ALERT, FLOTILLA_SOURCE, raise_alert
from flotilla.coordination.messages import epoch
from flotilla.coordination.sends import normalized
from flotilla.infra.timing import format_duration, seconds
from flotilla.lifecycle.chat import (
    ASK_USER_TOOLS,
    CALL_MCP_TOOLS,
    ask_user_input,
    is_ask_user_call,
)
from flotilla.log import _pick
from flotilla.telemetry.alarm_base import seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

# alert_user: the longest text after normalizing, and at most ALERT_LIMIT accepted alerts per session in the window.
ALERT_CHARS = 500
ALERT_LIMIT = 3
ALERT_WINDOW_SECONDS = seconds("FLOTILLA_ALERT_USER_SECONDS", 600)


def ask(
    server: "Server", name: str, question: str, options: list[str] | None, multi: bool
) -> str:
    """Log a session's question to the user, raise its user alert (kind question, source flotilla) and return its id."""
    if not normalized(question):
        raise Refused("empty question")
    event = _question_event(server, name, question, options, multi)
    server.log.append(event)
    _alert_question(server, event)
    return event["id"]


def _question_event(server, name, question, options, multi):
    """Allocate the same question record for direct and routed delivery."""
    return {
        "type": "user_question",
        "id": f"q{server.log.made['user_question'] + 1}",
        "session": server.log.board["sessions"][name]["id"],
        "question": question,
        "options": options,
        "multi": multi,
    }


def _alert_question(server, row, **extra):
    """Raise the same question card on initial delivery and escalation."""
    data = {
        "source": FLOTILLA_SOURCE,
        "question_id": row["id"],
        **_pick(row, "options multi"),
        **extra,
    }
    raise_alert(server, "question", row["session"], row["question"], data)


def alert_limit_until(
    previous: list[float], now: float, window: float, limit: int
) -> float | None:
    """Return when the oldest alert keeping the window full expires."""
    within = [moment for moment in previous if now - moment < window]
    if len(within) < limit:
        return None
    return within[len(within) - limit] + window


def alert(
    server: "Server", name: str, text: str, level: str | None = None
) -> str:
    """Rate-limit and log agent alerts without yielding between check and append."""
    text = normalized(text)
    if not text:
        raise Refused("empty alert text")
    if len(text) > ALERT_CHARS:
        raise Refused(
            f"alert text is {len(text)} characters; the limit is {ALERT_CHARS}"
        )
    resolved_level = "default" if level is None else level
    if not isinstance(resolved_level, str) or resolved_level not in ("default", "urgent"):
        raise Refused("level must be 'default' or 'urgent'")
    session_id = server.log.board["sessions"][name]["id"]
    previous = sorted(
        epoch(each["ts"])
        for each in server.log.board["user_alerts"].values()
        if each["kind"] == AGENT_ALERT and each["session"] == session_id
    )
    until = alert_limit_until(previous, time.time(), ALERT_WINDOW_SECONDS, ALERT_LIMIT)
    if until is not None:
        allowed = datetime.fromtimestamp(math.ceil(until), tz=UTC).strftime("%H:%M:%S")
        raise Refused(
            f"too many alerts: {ALERT_LIMIT} in the last {format_duration(ALERT_WINDOW_SECONDS)}; "
            f"the next is allowed at {allowed} UTC. Use alert_user only when your user asked to be alerted "
            "or in a critical situation; put routine news in your reply"
        )
    data = {"level": "urgent"} if resolved_level == "urgent" else {}
    return raise_alert(server, AGENT_ALERT, session_id, text, data)


def closed_reason(question: dict) -> str | None:
    """Return how the question was closed, or None if still open."""
    if question["answered_ts"] is not None:
        return "answered"
    if question["dismissed_ts"] is not None:
        return "dismissed"
    return None


def open_question(server: "Server", question_id: str) -> dict:
    """Return an open question, refusing unknown or closed questions."""
    return _QUESTIONS.require(server, question_id)


def _finish(server, rows, events, closer=None):
    """Include legacy alerts without a kind in the same batch as the peer closure."""
    ids = {row["id"] for row in rows}
    alerts = [
        alert
        for alert in server.log.board["user_alerts"].values()
        if alert["data"].get("question_id") in ids and not alert["resolved_ts"]
    ]
    events.extend({"type": "user_alert_resolved", "id": a["id"]} for a in alerts)
    if closer == "user":
        events.extend(seen_events(*alerts))
    _requests.finish_many(server, rows, events, closer)


def dismiss(
    server: "Server",
    question_id: str,
    *,
    telegram_message: dict[str, int] | None = None,
) -> dict:
    """Close an open question and resolve its alerts without sending a reply."""
    question = open_question(server, question_id)
    _dismiss(server, [question], telegram_message)
    return question_view(server, question)


def _dismiss(server, rows, telegram_message=None):
    """Dismiss the selected open questions in a single transaction."""
    events = [
        {
            "type": "user_question_dismissed",
            "id": row["id"],
            "telegram_message": telegram_message,
        }
        for row in rows
    ]
    _finish(server, rows, events, "user")


def dismiss_many(server: "Server", ids: list[str]) -> dict[str, list[str]]:
    """Ignore duplicates and questions already handled since the user confirmed."""
    questions = server.log.board["questions"]
    rows = [
        questions[qid]
        for qid in dict.fromkeys(ids)
        if qid in questions and closed_reason(questions[qid]) is None
    ]
    if rows:
        _dismiss(server, rows)
    return {"dismissed": [row["id"] for row in rows]}


def dismiss_by_session(
    server: "Server", name: str, question_id: str, reason: str | None = None
) -> dict:
    """Cancel the calling session's own open question without sending a reply."""
    if not isinstance(question_id, str) or not question_id.strip():
        raise Refused("question id must be a non-empty string")
    if reason is not None and not isinstance(reason, str):
        raise Refused("reason must be a string or null")
    question = server.log.board["questions"].get(question_id)
    if question is None:
        raise Refused(f"unknown question {question_id}")
    if question["session"] != server.log.board["sessions"][name]["id"]:
        raise Refused("you can only dismiss your own questions")
    question = open_question(server, question_id)
    event = {
        "type": "user_question_dismissed",
        "id": question_id,
        "telegram_message": None,
        "dismissed_by": "session",
    }
    if reason and (trimmed := normalized(reason)):
        event["dismiss_reason"] = trimmed[:500]
    _finish(server, [question], [event], "session")
    return question_view(server, question)


def answer(
    server: "Server",
    question_id: str,
    given: str | list[str],
    *,
    telegram_message: dict[str, int] | None = None,
) -> dict:
    """Log the answer, resolve the question's alerts and queue a reply to the session."""
    question = open_question(server, question_id)
    text = ", ".join(given) if isinstance(given, list) else given
    if not normalized(text):
        raise Refused("empty answer")
    name = server.log.name_of(question["session"])
    if name is None:
        raise Refused(f"the session that asked {question_id} is not on the board")
    event = {
        "type": "user_answer",
        "id": question_id,
        "answer": given,
        "answered_via": "user",
        "answered_by": None,
        "telegram_message": telegram_message,
    }
    _finish(server, [question], [event], "user")
    first_line = normalized(question["question"]).splitlines()[0]
    notice = f'Answer to your question {question_id} ("{first_line}"): {text}'
    _requests.notify(server, name, question, notice, "question_answer")
    return question_view(server, question)


def question_view(server: "Server", question: dict) -> dict:
    """Return a question as the API shows it, with sessions resolved to their current names."""
    hidden = ("telegram_message", "routed_to_name", "answered_by_name")
    return {
        **{k: v for k, v in question.items() if k not in hidden},
        **_requests.routing_view(server, question),
    }


_QUESTIONS = _requests.Requests("questions", "question", closed_reason)


def questions(
    server: "Server", only_open: bool, session: str | None = None
) -> list[dict]:
    """List questions in log order, optionally by session and open state."""
    rows = _QUESTIONS.rows(server.log.board, session, only_open)
    return [question_view(server, row) for row in rows]


LINK_SLACK_SECONDS = 60


def chat_user_questions(items: list[dict], asked: list[dict]) -> dict[int, dict]:
    """Link successful tool calls by id, falling back to text and time for legacy results."""
    linked = _requests.linked_calls(
        items,
        asked,
        "user_question",
        ASK_USER_TOOLS,
        is_ask_user_call,
        call_question,
        lambda q: q["question"],
        LINK_SLACK_SECONDS,
        wrapped_tools=CALL_MCP_TOOLS,
    )
    fields = "id question options multi answer answered_ts dismissed_ts"
    routing = _requests.ROUTING_FIELDS + " answered_via answered_by"
    result = {}
    for index, row in linked.items():
        view = _pick(row, fields)
        if row.get("routed_to") is not None or row.get("answered_via") == "manager":
            view.update(_requests.optional_fields(row, routing))
        result[index] = view
    return result


def call_question(item: dict) -> str | None:
    """The question text of an ask_user call item: its user_question's, else its (cut) input's."""
    view = item.get("user_question")
    if isinstance(view, dict) and isinstance(view.get("question"), str):
        return view["question"]
    parsed = ask_user_input(_requests.tool_input(item))
    return parsed["question"] if parsed is not None else None


def _routed_question_text(event, worker_name):
    """Format the peer ask from the question as it will be recorded."""
    more = ", comma-separated option numbers" if event["multi"] else ""
    lines = [
        f"Redirected ask_user question {event['id']} from {worker_name}:",
        event["question"],
        *_requests.option_lines(event["options"], event["multi"]),
        (
            "Reply with answer(id, text) to answer on the user's behalf "
            f"(you may reply with an option number{more}, or text), "
            "or refuse(id, text) with a reason to escalate this question to the user."
        ),
    ]
    return "\n".join(lines)


effective_redirect = _QUESTIONS.effective_redirect
managing_manager = _requests.managing_manager


async def ask_or_route(
    server: "Server", name: str, question: str, options: list[str] | None, multi: bool
) -> dict:
    """Route ask_user to the active managing manager when enabled and unambiguous, else fall back to ask()."""
    if not normalized(question):
        raise Refused("empty question")
    stopping = _requests.stopping_sessions(server)
    async with server.lock:
        if target := _QUESTIONS.target(server, name):
            event = _question_event(server, name, question, options, multi)
            text = _routed_question_text(event, name)
            if route := await _requests.route(server, name, target, text, stopping):
                server.log.append({**event, **route})
                return {
                    "id": event["id"],
                    "routed_to": target[0],
                    "message_id": route["routed_message_id"],
                }
        return {"id": ask(server, name, question, options, multi)}


def escalate(
    server: "Server",
    question_id: str,
    reason: str,
    *,
    by: str = "flotilla",
    close_by: str | None = None,
) -> dict:
    """Escalate an open routed question to the user."""
    question = open_question(server, question_id)
    event = _requests.escalate(
        server, question, "user_question_escalated", reason, by, close_by
    )
    if event is not None:
        _alert_question(
            server,
            question,
            escalated_from=event["from_manager"],
            escalated_reason=event["reason"],
        )
    return question_view(server, question)


find_open_routed_question = _QUESTIONS.routed


def complete_manager_answer(
    server: "Server",
    question_id: str,
    manager_id: str,
    manager_name: str,
    raw_text: str,
    reply_message_id: str,
) -> dict:
    """Record a manager's peer answer on an open routed question."""
    from flotilla.control import resolve_question_answer

    question = open_question(server, question_id)
    try:
        resolved = resolve_question_answer(question, raw_text)
    except Refused:
        resolved = raw_text
    event = {
        "type": "user_answer",
        "id": question_id,
        "answer": resolved,
        "answered_via": "manager",
        "answered_by": manager_id,
        "answered_by_name": manager_name,
        "message_id": reply_message_id,
    }
    _finish(server, [question], [event])
    return question_view(server, question)


def check_routed_questions(server: "Server") -> list[str]:
    """Escalate open routed questions whose managing manager became unavailable."""
    return _QUESTIONS.check(server, escalate)
