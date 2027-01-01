"""User alerts: a question waiting for the user, a tool call running long, a usage limit hit, raised and resolved each poll; and the alerts sessions raise with alert_user."""

import asyncio
import logging
import re
import time
from abc import ABC, abstractmethod
from collections import Counter as _Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flotilla.coordination import alert_types
from flotilla.coordination.alert_types import ALERT_SPECS
from flotilla.coordination.messages import USAGE_WINDOW_SECONDS, epoch
from flotilla.infra.timing import format_duration, seconds
from flotilla.lifecycle.chat import one_line
from flotilla.lifecycle.doing import AGENT_TOOLS
from flotilla.log import _optional, driver_of, format_ts, provider_limit
from flotilla.sdk import epoch_ts, has_legacy_transcript, is_sdk
from flotilla.telemetry.alarm_base import AlertLifecycle, seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

AGENT_ALERT = alert_types.AGENT_ALERT
ASK_TOOL = "AskUserQuestion"
# The data source of a question alert raised by ask_user.
FLOTILLA_SOURCE = "flotilla"
# The data source of a question alert raised directly by a session driver (e.g. interactive permission prompts).
DRIVER_SOURCE = alert_types.DRIVER_SOURCE
# Default Allow / Deny options synthesized when a permission request supplies no usable options.
DEFAULT_PERMISSION_OPTIONS: list[tuple[str, str, str | None]] = [
    ("Allow", "allow", "allow_once"),
    ("Deny", "deny", "reject_once"),
]
# Calls that run a subagent: shown as waiting for agents, not as long tools.
SUBAGENT_TOOLS = AGENT_TOOLS
# A tool call open longer than this in a busy session raises a long_tool alert.
LONG_TOOL_SECONDS = seconds("FLOTILLA_LONG_TOOL_SECONDS", 600)
INPUT_CHARS = 200
REJECTION = re.compile(r"hit your (.+?) limit\W+resets (.+?) \(([^)]+)\)")
CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.IGNORECASE)
ALERT_FIELDS = ("id", "ts", "kind", "text", "data", "seen_ts", "resolved_ts")
# The remaining share (percent) of the 5-hour limit below which a usage alert is raised, once per threshold and window.
USAGE_THRESHOLDS = (25, 10, 5, 1, 0)
FIVE_HOUR = "five_hour"
# The limit names of transcript rejections ("hit your session limit") as the SDK's rate-limit windows name them.
REJECTION_LIMITS = {"session": FIVE_HOUR, "5-hour": FIVE_HOUR, "weekly": "seven_day"}


class AlertMonitor(ABC):
    """Track one background delivery task per monitor, independent of serve polling."""

    def __init__(self, lifecycle: AlertLifecycle):
        """Share the server and event log bound to this alert kind."""
        self.lifecycle = lifecycle
        self.server = lifecycle.server
        self.log = self.server.log
        self.delivery: asyncio.Task | None = None

    @abstractmethod
    async def deliver(self) -> None:
        """Route eligible pending notifications and record accepted deliveries."""

    def start_delivery(self, tasks, failure: str) -> None:
        """Register a delivery and release the task reference on completion."""

        async def deliver_safely():
            """Log background failures while allowing cancellation."""
            try:
                await self.deliver()
            except Exception:
                logging.getLogger(type(self).__module__).exception(failure)

        self.delivery = asyncio.create_task(deliver_safely())
        if tasks is not None:
            tasks.add(self.delivery)
            self.delivery.add_done_callback(tasks.discard)


def resets_at(ts: str, clock: str, zone: str) -> str | None:
    """Return when a limit resets: the first time after ts that a clock like "2:50am" shows in zone; None if unreadable."""
    match = CLOCK.fullmatch(clock.strip())
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    if match is None:
        return None
    hour = int(match.group(1)) % 12 + (12 if match.group(3).lower() == "pm" else 0)
    moment = datetime.fromisoformat(ts).astimezone(tz)
    reset = moment.replace(
        hour=hour, minute=int(match.group(2) or 0), second=0, microsecond=0
    )
    if reset <= moment:
        reset += timedelta(days=1)
    return format_ts(datetime.fromtimestamp(reset.timestamp(), tz=ZoneInfo("UTC")))


def usage_key(data: dict) -> tuple[str, int | str | None]:
    """Return what makes a usage alert once per limit window: the normalized limit and its reset."""
    limit = REJECTION_LIMITS.get(data["limit"], data["limit"])
    reset = data.get("resets_at")
    if reset:
        try:
            return limit, int(epoch(reset))
        except (TypeError, ValueError):
            pass
    return limit, data.get("resets")


def same_usage_window(a: dict, b: dict) -> bool:
    """Return whether two usage alert data dicts refer to the same limit and reset window."""
    if REJECTION_LIMITS.get(a["limit"], a["limit"]) != REJECTION_LIMITS.get(
        b["limit"], b["limit"]
    ):
        return False
    reset_a, reset_b = a.get("resets_at"), b.get("resets_at")
    if reset_a and reset_b:
        try:
            return abs(epoch(reset_a) - epoch(reset_b)) < 60
        except (TypeError, ValueError):
            pass
    return usage_key(a) == usage_key(b)


def usage_alert(ts: str, text: str, now: float) -> dict | None:
    """Return the text and data of the usage alert for a rejection at ts, or None once its limit window has passed."""
    match = REJECTION.search(text)
    limit, clock, zone = match.groups() if match else ("usage", "", "")
    reset = resets_at(ts, clock, zone) if match else None
    current = epoch(reset) > now if reset else now - epoch(ts) < USAGE_WINDOW_SECONDS
    if not current:
        return None
    text = f"Claude {limit} limit reached: 0% left" + (
        f", resets {clock}" if match else ""
    )
    data = {
        "limit": limit,
        "threshold": 0,
        "remaining": 0,
        "resets_at": reset,
        "resets": clock or None,
    }
    return {"text": text, "data": data}


def _clean(value):
    return value.strip() if isinstance(value, str) else ""


def normalize_permission_options(
    raw_options: object,
) -> list[tuple[str, str, str | None]]:
    """First occurrence wins per id. Reserve unique labels before disambiguating duplicates."""
    entries = {}
    for item in raw_options if isinstance(raw_options, list) else ():
        if isinstance(item, dict) and (option_id := _clean(item.get("optionId"))):
            entries.setdefault(
                option_id,
                (
                    _clean(item.get("name")) or option_id,
                    _clean(item.get("kind")) or None,
                ),
            )
    counts = _Counter(name for name, _ in entries.values())
    reserved = {name for name, count in counts.items() if count == 1}
    normalized = []
    for option_id, (name, kind) in entries.items():
        label = name
        if counts[name] > 1:
            label = base = f"{name} ({option_id})"
            suffix = 2
            while label in reserved:
                label = f"{base} #{suffix}"
                suffix += 1
            reserved.add(label)
        normalized.append((label, option_id, kind))
    return normalized or list(DEFAULT_PERMISSION_OPTIONS)


def resolve_permission_choice(
    options: list[tuple[str, str, str | None]], choice: object
) -> tuple[str, str] | None:
    """Prefer exact labels then ids, unique case-insensitive matches, then ordinal."""
    value = _clean(choice)
    if not value or not options:
        return None
    for field in (0, 1):
        for option in options:
            if option[field] == value:
                return option[1], option[0]
    for field in (0, 1):
        matches = [(o[1], o[0]) for o in options if o[field].lower() == value.lower()]
        if len(matches) == 1:
            return matches[0]
    return next(
        (
            (oid, label)
            for i, (label, oid, _) in enumerate(options, 1)
            if value == str(i)
        ),
        None,
    )


def ensure_driver_question_alert(
    server: "Server", session_id: str, question: dict, *, extra_data: dict | None = None
) -> dict | None:
    kind = question.get("kind")
    if kind not in ("permission", "question"):
        return None
    qid = question.get("id")
    questions = question.get("questions")
    if (
        not isinstance(qid, str)
        or not qid
        or not isinstance(questions, list)
        or not questions
    ):
        return None
    alerts = server.log.board["user_alerts"]
    existing = open_alerts(
        server, "question", session_id, source=DRIVER_SOURCE, driver_question_id=qid
    )
    if existing:
        return existing[0]
    text = "\n".join(
        str(q.get("question") or "") for q in questions if isinstance(q, dict)
    )
    data = {
        "source": DRIVER_SOURCE,
        "kind": kind,
        "driver_question_id": qid,
        "tool_use_id": question.get("tool_use_id") or qid,
        "tool": question.get("tool"),
        "questions": questions,
    }
    if extra_data:
        data.update(extra_data)
    return alerts.get(raise_alert(server, "question", session_id, text, data))


def resolve_driver_question_alert(
    server: "Server",
    session_id: str,
    question_id: str,
    *,
    reason: str,
    answer: str | None = None,
    telegram_message: dict[str, int] | None = None,
    answered_via: str | None = None,
    answered_by: str | None = None,
    answered_by_name: str | None = None,
    decision_kind: str | None = None,
) -> bool:
    key = (session_id, question_id)
    pending_origin = server.pending_permission_origins.pop(key, None)
    provenance = {}
    if reason == "answered":
        actor = server.pending_permission_actors.get(key) or {}
        if answer is None:
            answer = actor.get("answer")
        if telegram_message is None:
            telegram_message = pending_origin
        fields = {
            "answered_via": answered_via,
            "answered_by": answered_by,
            "answered_by_name": answered_by_name,
            "decision_kind": decision_kind,
        }
        for field, value in fields.items():
            value = actor.get(field) if value is None else value
            if value is not None:
                provenance[field] = value
        if "answered_by" in provenance and not provenance.get("answered_by_name"):
            provenance.pop("answered_by_name", None)
            name = server.log.name_of(provenance["answered_by"])
            if name is not None:
                provenance["answered_by_name"] = name
    alerts = open_alerts(
        server,
        "question",
        session_id,
        source=DRIVER_SOURCE,
        driver_question_id=question_id,
    )
    return _resolve_questions(
        server, alerts, reason, answer, telegram_message, provenance
    )


def open_alerts(
    server: "Server", kind: str, session_id: str | None = None, **fields
) -> list[dict]:
    """Snapshot unresolved alerts matching the session and supplied data fields."""
    return AlertLifecycle(server, kind).open(session_id, **fields)


def _resolve_questions(
    server, alerts, reason, answer, telegram_message, provenance=None
) -> bool:
    """Attach the original Telegram message only for answers and actor details only for routed prompts."""
    base = {"reason": reason}
    if answer is not None:
        base["answer"] = answer
    if reason == "answered" and telegram_message is not None:
        base["telegram_message"] = telegram_message
    lifecycle = AlertLifecycle(server, "question")
    for alert in alerts:
        data = alert["data"]
        resolution = base.copy()
        if provenance and (
            provenance.get("answered_via") == "manager"
            or data.get("approval_id") is not None
            or data.get("routed_to") is not None
        ):
            resolution.update(provenance)
        events = [lifecycle.resolution_event(alert["id"], resolution)]
        if reason == "cancelled" or (
            reason == "answered"
            and provenance
            and provenance.get("answered_via") == "user"
        ):
            events.extend(seen_events(alert))
        server.log.append_many(events)
    return bool(alerts)


def cancel_prompt(server: "Server", alert: dict) -> None:
    """Cancel an obsolete question, including legacy alerts without a driver ID."""
    qid = alert["data"].get("driver_question_id")
    if alert["data"].get("source") == DRIVER_SOURCE and qid and alert["session"]:
        server.pending_permission_origins.pop((alert["session"], qid), None)
    _resolve_questions(server, [alert], "cancelled", None, None)


def raise_alert(
    server: "Server", kind: str, session_id: str | None, text: str, data: dict
) -> str:
    """Log a new user alert and return its ID."""
    return AlertLifecycle(server, kind).trigger(session_id, text, data)


def _tracks_questions(session):
    from flotilla.server import driver_capabilities

    return has_legacy_transcript(session) or driver_capabilities(session["driver"]).get(
        "questions", False
    )


def _session(server, alert):
    name = server.log.name_of(alert["session"]) if alert["session"] else None
    return name, server.log.board["sessions"].get(name) if name else None


def check_alerts(server: "Server") -> None:
    """Snapshot history before polling so newly raised questions survive this pass."""
    from flotilla.coordination.unread_alerts import check_new_message_alerts
    from flotilla.telemetry.provider_incidents import suppress_usage

    now = time.time()
    board = server.log.board
    history: dict[str, list] = {}
    for alert in board["user_alerts"].values():
        history.setdefault(alert["kind"], []).append(alert)
    questions = history.get("question", [])
    seen_question_calls = {
        (a["session"], a["data"]["tool_use_id"])
        for a in questions
        if a["data"].get("tool_use_id")
        and a["data"].get("source") != DRIVER_SOURCE
        and (a.get("resolution") or {}).get("reason") != "cancelled"
    }
    seen_long_tool_calls = {
        a["data"].get("tool_use_id") for a in history.get("long_tool", [])
    } - {None}
    seen_usage = [
        a["data"]
        for a in history.get("usage", [])
        if a["data"].get("threshold", 0) == 0
    ]
    open_questions = [
        a for a in questions if not a["resolved_ts"] and alert_types.is_driver_prompt(a)
    ]
    waiting = {a["session"] for a in open_questions if "tool_use_id" not in a["data"]}
    calls = set()
    for name, session in board["sessions"].items():
        session_id = server.log.session_ids.get(name)
        transcripts = server.transcripts.get(session_id) if session_id else None
        if (
            not _tracks_questions(session)
            or transcripts is None
            or transcripts.main is None
        ):
            continue
        open_tools = transcripts.main.chat.open_tools
        if not is_sdk(session):
            calls.update((session["id"], key) for key in open_tools)
        for ts, text in transcripts.main.rejections:
            alert = usage_alert(ts, text, now)
            if alert is not None and not any(
                same_usage_window(seen, alert["data"]) for seen in seen_usage
            ):
                data = alert["data"]
                window = provider_limit(
                    session["driver"],
                    REJECTION_LIMITS.get(data["limit"], data["limit"]),
                )
                if not suppress_usage(server, session, window, data["resets_at"]):
                    seen_usage.append(data)
                    raise_alert(server, "usage", None, alert["text"], data)
                if all(
                    each_ts != ts for each_ts, _ in transcripts.main.limit_rejections
                ):
                    log_rejection(server, session["id"], alert["data"])
        for ts, info in transcripts.main.limit_rejections:
            log_limit_rejection(server, session["id"], info)
        if not session["running"]:
            continue
        link = server.link(name) if is_sdk(session) else None
        waiting_call_ids = {
            str(q[field])
            for q in (link.questions.values() if link is not None else ())
            for field in ("tool_use_id", "id")
            if q.get(field)
        }
        asking = False
        for call_id, tool in open_tools.items():
            if tool["tool"] == ASK_TOOL:
                asking = True
                if is_sdk(session) and call_id not in waiting_call_ids:
                    continue
                if (session["id"], call_id) not in seen_question_calls:
                    prompts = (tool["input"] or {}).get("questions") or []
                    questions = [q for q in prompts if isinstance(q, dict)]
                    text = "\n".join(str(q.get("question")) for q in questions)
                    data = {"tool_use_id": call_id, "questions": questions}
                    raise_alert(server, "question", session["id"], text, data)
            elif (
                call_id not in seen_long_tool_calls
                and call_id not in waiting_call_ids
                and tool["tool"] not in SUBAGENT_TOOLS
                and server.board_status(name, session) == "busy"
                and tool["ts"]
                and now - epoch(tool["ts"]) > LONG_TOOL_SECONDS
            ):
                preview = one_line(tool["input"], INPUT_CHARS)
                text = f"{tool['tool']} running over {format_duration(LONG_TOOL_SECONDS)}: {preview}"
                data = {
                    "tool_use_id": call_id,
                    "tool": tool["tool"],
                    "input": preview,
                    "since": tool["ts"],
                }
                raise_alert(server, "long_tool", session["id"], text, data)
        if (
            (not is_sdk(session) or link is not None)
            and session["status"] == "waiting"
            and not asking
            and session["id"] not in waiting
        ):
            raise_alert(
                server,
                "question",
                session["id"],
                f"{name} waits for you: a permission prompt",
                {},
            )
    usage_threshold_alert(server, list(board["user_alerts"].values()))
    for alert in open_questions:
        name, session = _session(server, alert)
        data = alert["data"]
        if session is None or not session["running"]:
            cancel_prompt(server, alert)
            continue
        link = server.link(name) if is_sdk(session) else None
        if is_sdk(session) and link is None:
            runner = server._runner(name)
            if not getattr(runner, "awaiting_initial_subscription", False):
                cancel_prompt(server, alert)
            continue
        if data.get("source") == DRIVER_SOURCE:
            if link is None or data.get("driver_question_id") not in link.questions:
                cancel_prompt(server, alert)
            continue
        call_id = data.get("tool_use_id")
        if call_id is None:
            if session["status"] == "waiting":
                continue
        elif (
            (session["id"], call_id) in calls
            or not _tracks_questions(session)
            or link
            and any(
                call_id in (qid, q.get("tool_use_id"))
                for qid, q in link.questions.items()
            )
        ):
            continue
        cancel_prompt(server, alert)
    for alert in history.get("session_error", []):
        if alert["resolved_ts"] is None:
            _, session = _session(server, alert)
            if session is None or session.get("error") is None:
                AlertLifecycle(server, "session_error").resolve(alert["id"])
    check_new_message_alerts(server, now)


def resolve_session_error_alerts(server: "Server", session_id: str) -> None:
    """Resolve every open session_error user_alert belonging to session_id."""
    lifecycle = AlertLifecycle(server, "session_error")
    for alert in lifecycle.open(session_id):
        lifecycle.resolve(alert["id"])


def _rejected(server, session_id, limit, reset):
    server.log.append(
        {
            "type": "rate_limit",
            "rate_limit_type": limit,
            "status": "rejected",
            "utilization": 1,
            "resets_at": reset,
            "session": session_id,
            "source": "transcript",
        }
    )


def log_rejection(server: "Server", session_id: str, data: dict) -> None:
    limit = REJECTION_LIMITS.get(data["limit"], data["limit"])
    _rejected(
        server,
        session_id,
        provider_limit(driver_of(server.log.board, session_id), limit),
        data["resets_at"],
    )


def log_limit_rejection(server: "Server", session_id: str, info: dict) -> None:
    limit = provider_limit(
        driver_of(server.log.board, session_id), info.get("rateLimitType") or "unknown"
    )
    resets_at = epoch_ts(info.get("resetsAt"))
    if (limit, resets_at) in server.log.rejected_windows:
        return
    _rejected(server, session_id, limit, resets_at)


def usage_threshold_alert(server: "Server", alerts: list[dict]) -> None:
    """Report only the lowest crossed threshold per five-hour window."""
    limit = server.log.board["rate_limits"].get(FIVE_HOUR)
    if limit is None or limit["utilization"] is None:
        return
    remaining = round(max(0.0, 100 * (1 - limit["utilization"])), 1)
    lowest = next(
        (t for t in reversed(USAGE_THRESHOLDS) if remaining < t or remaining == 0), None
    )
    if lowest is None:
        return
    if lowest == 0 and limit.get("session"):
        from flotilla.telemetry.provider_incidents import suppress_usage

        name = server.log.name_of(limit["session"])
        session = server.log.board["sessions"].get(name)
        if session is not None and suppress_usage(
            server, session, FIVE_HOUR, limit["resets_at"]
        ):
            return
    current = {"limit": FIVE_HOUR, "resets_at": limit["resets_at"], "resets": None}
    if any(
        alert["kind"] == "usage"
        and same_usage_window(alert["data"], current)
        and alert["data"].get("threshold", 0) <= lowest
        for alert in alerts
    ):
        return
    data = dict(current, threshold=lowest, remaining=remaining)
    raise_alert(
        server, "usage", None, f"Claude 5-hour limit: {remaining:g}% left", data
    )


def alert_view(server: "Server", alert: dict) -> dict:
    """Enrich a copy with current session names and public resolution fields."""
    view = {field: alert[field] for field in ALERT_FIELDS}
    view["session"] = server.log.name_of(alert["session"]) if alert["session"] else None
    view["session_id"] = alert["session"]
    data = dict(alert["data"])
    spec = ALERT_SPECS.get(alert["kind"])
    view["data"] = data
    if spec and spec.notice:
        view["text"] = spec.notice(server, data, None)
        return view
    question = server.log.board["questions"].get(data.get("question_id"))
    if question is not None and question["dismissed_ts"] is not None:
        data.update(_optional(question, "dismissed_ts dismissed_by dismiss_reason"))
    if spec and spec.enrich:
        spec.enrich(server, data)
    if data.get("source") != FLOTILLA_SOURCE:
        for field in ("escalated_from", "routed_to"):
            raw_id = data.get(field)
            if isinstance(raw_id, str) and raw_id:
                data[f"{field}_id"] = raw_id
                data[field] = (
                    server.log.name_of(raw_id) or data.get(f"{field}_name") or raw_id
                )
    resolution = alert.get("resolution")
    if isinstance(resolution, dict):
        res_view = {key: resolution.get(key) for key in ("reason", "answer")}
        if resolution.get("answered_via") is not None:
            res_view["answered_via"] = resolution["answered_via"]
        if resolution.get("answered_by") is not None:
            by_id = resolution["answered_by"]
            res_view["answered_by_id"] = by_id
            res_view["answered_by"] = server.log.name_of(by_id) or resolution.get(
                "answered_by_name"
            )
        elif resolution.get("answered_by_name") is not None:
            res_view["answered_by"] = resolution["answered_by_name"]
        if resolution.get("decision_kind") is not None:
            res_view["decision_kind"] = resolution["decision_kind"]
        data["resolution"] = res_view
    return view


def resolve_ask_tool_alert(
    server: "Server",
    session_id: str,
    tool_use_id: str,
    *,
    reason: str,
    answer: str | None = None,
    telegram_message: dict[str, int] | None = None,
    answered_via: str | None = None,
) -> bool:
    alerts = open_alerts(
        server, "question", session_id, source=None, tool_use_id=tool_use_id
    )
    return _resolve_questions(
        server, alerts, reason, answer, telegram_message, {"answered_via": answered_via}
    )
