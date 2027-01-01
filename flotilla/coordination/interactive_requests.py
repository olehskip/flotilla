"""Common lifecycle for interactive cards, manager messages and transcript links."""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from flotilla.control import Refused, Unknown
from flotilla.coordination.messages import epoch

if TYPE_CHECKING:
    from flotilla.server import Server

ROUTING_FIELDS = "routed_to routed_message_id escalated_ts escalated_reason"


@dataclass(frozen=True)
class Requests:
    """Use one open-state predicate for listing, peer replies and escalation."""

    collection: str
    label: str
    state: Callable[[dict], str | None]
    open_state: str | None = None

    def require(
        self, server: "Server", request_id: str, state: str | None = None
    ) -> dict:
        """Validate a transition against the same state used for listing and routing."""
        row = server.log.board[self.collection].get(request_id)
        if row is None:
            raise Unknown(f"unknown {self.label} {request_id}")
        current = self.state(row)
        if current != (self.open_state if state is None else state):
            subject = f"{self.label} {request_id}" if self.open_state else request_id
            raise Refused(f"{subject} is {current}")
        return row

    def rows(
        self, board: dict, session: str | None = None, only_open: bool = True
    ) -> Iterator[dict]:
        """Filter records by stable session id and open state in log order."""
        sid = None
        if session is not None:
            if session not in board["sessions"]:
                raise Unknown(f"unknown session {session}")
            sid = board["sessions"][session]["id"]
        return (
            row
            for row in board[self.collection].values()
            if (not only_open or self.state(row) == self.open_state)
            and (sid is None or row["session"] == sid)
        )

    def routed(self, server: "Server", message_id: str) -> dict | None:
        """Find an outstanding manager ask by peer message id."""
        if message_id:
            for row in self.rows(server.log.board):
                if (
                    row.get("routed_message_id") == message_id
                    and row.get("escalated_ts") is None
                ):
                    return row
        return None

    def effective_redirect(self, board: dict, session: dict) -> bool:
        """Check the worker override before the board routing default."""
        return redirect(board, session, f"redirect_{self.label}s_to_manager")

    def target(self, server, name):
        """Find a manager only when the worker opts into this route."""
        board = server.log.board
        session = board["sessions"].get(name) if name else None
        if session is not None and self.effective_redirect(board, session):
            return managing_manager(server, name)

    def check(self, server, escalate, cancel=None):
        """Escalate unavailable routes after cancelling obsolete driver prompts."""
        escalated = []
        for row in list(server.log.board[self.collection].values()):
            if self.state(row) != self.open_state or (cancel and cancel(server, row)):
                continue
            if reason := unavailable(server, row):
                escalate(server, row["id"], reason, by="flotilla", close_by="flotilla")
                escalated.append(row["id"])
        return escalated


def driver_questions(prompt):
    """Keep only structured entries from a driver prompt."""
    return [q for q in prompt.get("questions") or [] if isinstance(q, dict)]


def redact_secret_answers(open_question: dict | None, answers: object) -> object:
    """Replace answers targeting any isSecret sub-question with '[secret]' for runner logging."""
    if open_question is None or not isinstance(answers, dict):
        return answers
    questions = driver_questions(open_question)
    secrets = [q for q in questions if q.get("isSecret") is True]
    if not secrets:
        return answers
    keys = {
        value
        for q in secrets
        for value in (q.get("question"), q.get("id"))
        if isinstance(value, str) and value
    }
    sole = len(questions) == len(answers) == 1
    return {
        key: "[secret]" if sole or key in keys else value
        for key, value in answers.items()
    }


def driver_options(question: dict, *, legacy: bool = False) -> Iterator[dict]:
    """Normalize labeled driver choices while preserving optional card descriptions."""
    for option in question.get("options") or []:
        if legacy and isinstance(option, str):
            option = {"label": option}
        if (
            not isinstance(option, dict)
            or not isinstance(label := option.get("label"), str)
            or not label
        ):
            continue
        entry = {
            "label": label,
            "optionId": str(option.get("optionId") or label),
            "kind": option.get("kind"),
        }
        if isinstance(description := option.get("description"), str) and description:
            entry["description"] = description
        yield entry


def permission_options(question_dicts: list[dict]) -> list[tuple[str, str, str | None]]:
    """Extract normalized (label, option_id, kind) tuples from driver permission question dicts."""
    from flotilla.coordination.alerts import DEFAULT_PERMISSION_OPTIONS

    first = next((q for q in question_dicts if isinstance(q, dict)), {})

    options = []
    for option in driver_options(first):
        kind = option["kind"]
        kind = kind.strip() if isinstance(kind, str) else None
        options.append((option["label"], option["optionId"], kind or None))
    return options or list(DEFAULT_PERMISSION_OPTIONS)


def decision_kind_for(
    options: list[tuple[str, str, str | None]], option_id: str | None, label: str | None
) -> str | None:
    """Return the canonical decision kind (allow/reject variant or None) for a chosen permission option."""
    for text, key, kind in options:
        matches_id = option_id is not None and key == option_id
        if not matches_id and (label is None or text != label):
            continue
        if kind:
            return kind
        key, text = key.lower(), text.lower()
        if "allow" in key or "accept" in key or text.startswith("allow"):
            return "allow"
        denied = any(word in key for word in ("deny", "reject", "decline"))
        if denied or text.startswith(("deny", "reject")):
            return "reject"
        break
    return None


def notify(server: "Server", name: str, row: dict, notice: str, reason: str) -> None:
    """Queue a user response and wake a sleeping recipient."""
    from flotilla.coordination.sends import queue_send
    from flotilla.coordination.unread_alerts import mark_user_responded
    from flotilla.lifecycle.auto_hibernate import (
        SESSION_WAKING,
        ensure_awake,
        is_sleeping,
    )

    send_id = queue_send(server, row["session"], notice)
    mark_user_responded(server, name)
    if is_sleeping(server.log.board["sessions"][name]):
        server.queue_reasons[send_id] = SESSION_WAKING
        ensure_awake(server, name, reason=reason, force=True)


def _decoded(raw):
    """Decode a transcript field, allowing truncated JSON."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def tool_input(item):
    """Accept both decoded and serialized transcript tool inputs."""
    raw = item.get("input")
    return _decoded(raw) if isinstance(raw, str) else raw


def result_id(result: object) -> str | None:
    """Extract the request id from a JSON tool result."""
    value = _decoded(result) if isinstance(result, str) else None
    named = value.get("id") if isinstance(value, dict) else None
    return named if isinstance(named, str) else None


def ts_epoch(ts: object) -> float | None:
    """Parse a log or transcript timestamp when available."""
    try:
        return epoch(ts) if isinstance(ts, str) else None
    except ValueError:
        return None


def linked_calls(
    items,
    records,
    field,
    tools,
    matches_tool,
    call_key,
    record_key,
    slack,
    *,
    wrapped_tools=None,
):
    """Reserve explicit ids first, then match legacy calls by content and time."""
    by_id = {row["id"]: row for row in records}
    linked, unnamed = {}, []
    for index, item in enumerate(items):
        if item.get("kind") != "tool" or item.get("error"):
            continue
        tool = item.get("tool")
        if tool not in tools and not isinstance(item.get(field), dict):
            if wrapped_tools is not None and tool not in wrapped_tools:
                continue
            if not matches_tool(tool, tool_input(item)):
                continue
        named = result_id(item.get("result"))
        if named is None:
            unnamed.append((index, item))
        elif named in by_id:
            linked[index] = by_id.pop(named)
    for index, item in unnamed:
        key, start = call_key(item), ts_epoch(item.get("ts"))
        if key is None or start is None:
            continue
        end = ts_epoch(item.get("result_ts")) or start
        for row in records:
            when = ts_epoch(row.get("ts"))
            if (
                row["id"] in by_id
                and record_key(row) == key
                and when is not None
                and start - slack <= when <= end + slack
            ):
                linked[index] = row
                del by_id[row["id"]]
                break
    return dict(sorted(linked.items()))


def redirect(board, session, setting):
    """Prefer a session override to the board setting."""
    override = session.get(setting)
    return bool(board["settings"].get(setting, False) if override is None else override)


def managing_manager(server: "Server", name: str) -> tuple[str, str] | None:
    """Return (manager_name, manager_stable_id) for worker name when unambiguous and active, else None."""
    from flotilla.coordination.graph import load_edges
    from flotilla.coordination.say import supports_peer_input
    from flotilla.coordination.tool_ops import managed_sessions
    from flotilla.lifecycle.auto_hibernate import is_sleeping
    from flotilla.sdk import is_sdk

    sessions = server.log.board["sessions"]
    session = sessions.get(name)
    if session is None or session.get("role") == "manager" or session.get("isolated"):
        return None
    edges = load_edges(server.config.home, sessions, write=False)
    candidates = [
        (manager, row["id"])
        for manager, row in sorted(sessions.items())
        if manager != name
        and row.get("role") == "manager"
        and not row.get("isolated")
        and is_sdk(row)
        and supports_peer_input(row)
        and row.get("running")
        and not is_sleeping(row)
        and server.busy.get(manager) not in ("stop", "hibernate")
        and name in managed_sessions(server, manager, edges=edges)
    ]
    if len(candidates) == 1:
        return candidates[0]
    started_by = session.get("started_by")
    if isinstance(started_by, dict) and (creator := started_by.get("session_id")):
        return next((pair for pair in candidates if pair[1] == creator), None)
    return None


def optional_fields(row, fields):
    """Include missing optional card fields as null."""
    return {key: row.get(key) for key in fields.split()}


def routed_name(server, row, field):
    """Fall back to the name recorded before session removal."""
    sid = row.get(field)
    name = server.log.name_of(sid) if sid is not None else None
    return name or row.get(field + "_name")


def routing_view(server, row):
    """Resolve stable ids to current names, retaining historical names after removal."""
    view = {"session": server.log.name_of(row["session"]), "session_id": row["session"]}
    for field in ("routed_to", "answered_by"):
        sid = row.get(field)
        view[field] = routed_name(server, row, field) if sid is not None else None
        view[field + "_id"] = sid
    fields = "routed_message_id escalated_ts escalated_reason answered_via"
    return {**view, **optional_fields(row, fields)}


def option_lines(labels, multi=False):
    """Number options as displayed in a manager ask."""
    if not labels:
        return []
    return [
        "Options (multi-select):" if multi else "Options:",
        *(f"  {i}. {label}" for i, label in enumerate(labels, 1)),
    ]


def stopping_sessions(server):
    """Snapshot stopping sessions before waiting for the routing lock."""
    return frozenset(name for name, action in server.busy.items() if action == "stop")


async def route(server, name, target, text, stopping):
    """Send a peer ask and return the routing fields for its log record."""
    from flotilla.coordination import say

    manager, sid = target
    message = {
        "from": name,
        "to": manager,
        "kind": "ask",
        "text": text,
        "card": None,
        "re": None,
        "reply_required": True,
    }
    code, output = await say.say(server, message, stopping)
    if code == 0:
        return {
            "routed_to": sid,
            "routed_to_name": manager,
            "routed_message_id": json.loads(output)["id"],
        }


def finish(server, row, events, closer=None, *, close_at=None) -> None:
    """Close the peer ask in the same log batch and cancel redelivery."""
    finish_many(server, [row], events, closer, close_at=close_at)


def finish_many(server, rows, events, closer=None, *, close_at=None):
    """Commit request outcomes and peer closures together before retiring retries."""
    mids = dict.fromkeys(
        row["routed_message_id"] for row in rows if row.get("routed_message_id")
    )
    if closer is not None:
        position = len(events) if close_at is None else close_at
        events[position:position] = [
            {"type": "message_closed", "id": mid, "by": closer}
            for mid in mids
            if mid not in server.log.board["closed_messages"]
        ]
    server.log.append_many(events)
    for mid in mids:
        server.pending_redeliveries.pop(mid, None)


def escalate(server, row, event_type, reason, by, close_by) -> dict | None:
    """Close the manager message before recording escalation."""
    from flotilla.coordination.sends import normalized

    if row.get("escalated_ts") is not None:
        return None
    reason = normalized(reason)
    if not reason:
        raise Refused("empty text")
    event = {
        "type": event_type,
        "id": row["id"],
        "from_manager": row.get("routed_to"),
        "reason": reason,
    }
    finish(server, row, [event], by if close_by is None else close_by, close_at=0)
    return event


def unavailable(server, row):
    """Ignore transient manager downtime while a runner is changing state."""
    from flotilla.coordination.board_alerts import RUNNER_TRANSITIONS
    from flotilla.lifecycle.auto_hibernate import is_sleeping

    sid = row.get("routed_to")
    if sid is None or row.get("escalated_ts") is not None:
        return None
    name = server.log.name_of(sid)
    mid = row.get("routed_message_id")
    if mid and mid in server.log.board["closed_messages"]:
        return "routed message closed"
    if name is None:
        return "manager left the board"
    manager = server.log.board["sessions"][name]
    if manager.get("role") != "manager":
        return "manager role changed"
    if manager.get("isolated"):
        return "manager is isolated"
    if is_sleeping(manager):
        return "manager went to sleep"
    if (
        not manager.get("running")
        and name not in server.reloading
        and server.busy.get(name) not in RUNNER_TRANSITIONS
        and sid not in server.log.pending_switches
        and sid not in server.wake_tasks
    ):
        return "manager stopped"
    return None
