"""Messages sessions send each other with Claude's own messaging, read from transcripts."""

import math
import re
from collections.abc import Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from flotilla.coordination.graph import allows, speaks_with
from flotilla.infra.jsonl import file_records
from flotilla.infra.timing import seconds
from flotilla.log import TRANSCRIPT_VIA, _nullable, _optional, _pick, parse_ts

OPENING = "<cross-session-message "
CROSS_SESSION = re.compile(
    r"<cross-session-message\s([^>]*)>(.*?)(?:</cross-session-message>|$)", re.DOTALL
)
ATTRIBUTE = re.compile(r'([\w-]+)="([^"]*)"')
SOCKET_PID = re.compile(r"^uds:.*/(\d+)\.sock$")
DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
ASCII_DIGITS = re.compile(r"[0-9]+")
DEFAULT_QUERY_LIMIT = 50
MAX_QUERY_LIMIT = 200
MERGE_SECONDS = 60
# A flotilla message unanswered this long is overdue.
OVERDUE_SECONDS = seconds("FLOTILLA_OVERDUE_SECONDS", 15 * 60)
# A usage alert or rejection without a readable reset time counts as current this long.
USAGE_WINDOW_SECONDS = 5 * 3600
LIMIT_ERROR_RE = re.compile(
    r"usage limit|rate[ _]limit|hit your (?:.{0,40}?)limit|quota", re.IGNORECASE
)


def socket_pid(address: str | None) -> int | None:
    """Return the pid of a uds:.../<pid>.sock address, or None for any other address."""
    match = SOCKET_PID.match(address or "")
    return int(match.group(1)) if match else None


def record_messages(record: dict) -> list[dict]:
    """Return the messages one transcript record receives (a queue enqueue) or sends (SendMessage calls)."""
    ts = record.get("timestamp")
    try:
        datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return []
    if record.get("type") == "queue-operation" and record.get("operation") == "enqueue":
        content = record.get("content")
        if not isinstance(content, str) or not content.startswith(OPENING):
            return []
        match = CROSS_SESSION.match(content)
        if match is None:
            return []
        attributes = dict(ATTRIBUTE.findall(match.group(1)))
        return [
            {
                "ts": ts,
                "direction": "in",
                "from_name": attributes.get("from-name"),
                "from_pid": socket_pid(attributes.get("from")),
                "text": match.group(2).strip(),
            }
        ]
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict):
        return []
    sent = []
    for block in message.get("content") or []:
        if not (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") == "SendMessage"
        ):
            continue
        tool_input = block.get("input")
        if not isinstance(tool_input, dict):
            continue
        text = tool_input.get("message", tool_input.get("content"))
        kind = tool_input.get("recipient_kind") or "session"
        summary = tool_input.get("summary")
        target = tool_input.get("to")
        if all(isinstance(value, str) for value in (target, text, kind)) and isinstance(
            summary, (str, type(None))
        ):
            sent.append(
                {
                    "ts": ts,
                    "direction": "out",
                    "to": target,
                    "kind": kind,
                    "summary": summary,
                    "text": text,
                }
            )
    return sent


class MessageReader:
    """The messages of one transcript, fed one record at a time, each counted once."""

    def __init__(self):
        """Start with nothing seen."""
        self.seen: set[tuple] = set()

    def add(self, record: dict) -> list[dict]:
        """Return the messages of this record not seen before."""
        new = []
        for message in record_messages(record):
            key = (message["ts"], message["direction"], message["text"])
            if key not in self.seen:
                self.seen.add(key)
                new.append(message)
        return new


def transcript_messages(path: Path) -> list[dict]:
    """Return the messages a transcript records as received or sent."""
    reader = MessageReader()
    return [message for record in file_records(path) for message in reader.add(record)]


def epoch(ts: str) -> float:
    """Return a timestamp as epoch seconds."""
    return datetime.fromisoformat(ts).timestamp()


def message_items(events: list[dict]) -> list[dict]:
    """Return logged message events as items, newest first, merging an out and its in into one item."""
    ins: dict[tuple, list[dict]] = {}
    for event in events:
        if event["direction"] == "in":
            ins.setdefault((event["seen_in"], event["text"]), []).append(event)
    merged = set()
    items = []
    for event in events:
        if event["direction"] != "out":
            continue
        seen = ["out"]
        for candidate in ins.get((event["to"], event["text"]), []):
            if id(candidate) not in merged and (
                abs(epoch(candidate["sent"]) - epoch(event["sent"])) <= MERGE_SECONDS
            ):
                merged.add(id(candidate))
                seen = ["out", "in"]
                break
        items.append(item(event, seen))
    items += [
        item(event, ["in"])
        for event in events
        if event["direction"] == "in" and id(event) not in merged
    ]
    return sorted(items, key=lambda each: epoch(each["sent"]), reverse=True)


def item(event: dict, seen: list[str]) -> dict:
    """Return the item of one message event."""
    return {**_pick(event, "sent from to kind summary text"), "seen": seen}


def matches_party(party: str | None, target: str) -> bool:
    """Return whether party equals target or names one of target's subagents."""
    return party is not None and (party == target or party.startswith(target + "/"))


def involves(item: dict, session: str) -> bool:
    """Return whether the item is from or to the session or one of its subagents."""
    return any(matches_party(party, session) for party in (item["from"], item["to"]))


def graph(
    items: list[dict],
    sessions: dict[str, dict],
    agents: bool,
    since_epoch: float | None = None,
) -> dict:
    """Return who speaks to whom: every flotilla session and edge names as nodes, traffic counts since since_epoch, and open/overdue counts across all items."""

    def is_subagent(party: str) -> bool:
        return "/" in party and party.split("/", 1)[0] in sessions

    edges: dict[tuple[str, str], dict] = {}
    window_last: dict[tuple[str, str], str] = {}
    open_last: dict[tuple[str, str], str] = {}
    for each in items:
        if each["from"] is None or each["to"] is None:
            continue
        if not agents and (
            each["kind"] == "agent"
            or is_subagent(each["from"])
            or is_subagent(each["to"])
        ):
            continue
        in_window = since_epoch is None or epoch(each["sent"]) >= since_epoch
        state = each.get("state") if each.get("via") == "flotilla" else None
        is_open = state in ("open", "overdue")
        if not in_window and not is_open:
            continue
        key = (each["from"], each["to"])
        edge = edges.setdefault(
            key,
            {
                "from": key[0],
                "to": key[1],
                "count": 0,
                "last": each["sent"],
                "open": 0,
                "overdue": 0,
            },
        )
        for active, counter, latest in (
            (in_window, "count", window_last),
            (is_open, "open", open_last),
        ):
            if active:
                edge[counter] += 1
                prev = latest.get(key)
                if prev is None or epoch(each["sent"]) > epoch(prev):
                    latest[key] = each["sent"]
        if state == "overdue":
            edge["overdue"] += 1
    for key, edge in edges.items():
        edge["last"] = window_last.get(key) or open_last[key]
    nodes = {
        name: {"id": name, "flotilla": True, "running": session["running"]}
        for name, session in sessions.items()
    }
    for edge in edges.values():
        for party in (edge["from"], edge["to"]):
            nodes.setdefault(party, {"id": party, "flotilla": False, "running": None})
    return {
        "nodes": sorted(nodes.values(), key=lambda node: node["id"]),
        "edges": sorted(edges.values(), key=lambda edge: (edge["from"], edge["to"])),
    }


def message_state(message: dict, replies: list[dict], now: str) -> str:
    """Return open, answered, overdue or closed for a flotilla message given the later messages."""
    answered = any(
        reply.get("re") == message["id"]
        and reply["from"] == message["to"]
        and reply["to"] == message["from"]
        for reply in replies
    )
    return reply_state(message, answered, now)


def _terminal(message: dict) -> bool:
    """Distinguish explicit FYIs from legacy messages without a reply flag."""
    return message.get("reply_required") is False


def reply_state(message: dict, answered: bool, now: str, closed: bool = False) -> str:
    """Return the state of a flotilla message given whether its recipient has answered it."""
    if message["kind"] == "ack" or _terminal(message) or closed:
        return "closed"
    if answered:
        return "answered"
    return "overdue" if epoch(now) - epoch(message["ts"]) >= OVERDUE_SECONDS else "open"


def message_states(events, now, closed):
    """Yield each original message and its current state without building API rows."""
    replies = {
        (event["re"], event["from"], event["to"]) for event in events if event.get("re")
    }
    for event in events:
        answered = (event["id"], event["to"], event["from"]) in replies
        yield event, reply_state(event, answered, now, closed=event["id"] in closed)


def flotilla_items(
    events: list[dict],
    now: str,
    closed: Mapping[str, str] | Collection[str] | None = None,
    redelivered: Mapping[str, str] | None = None,
) -> list[dict]:
    """Return logged flotilla messages as items in log order, each with its reply state at now."""
    closed_map = closed if isinstance(closed, Mapping) else None
    return [
        {
            "sent": event["ts"],
            **_pick(event, "from to kind"),
            "summary": None,
            "text": event["text"],
            "seen": [],
            "via": "flotilla",
            "id": event["id"],
            **_nullable(event, "card re delivery"),
            "delivered_ts": event.get("delivered_ts"),
            **_optional(event, "reply_required"),
            "closed_ts": closed_map.get(event["id"])
            if closed_map is not None
            else None,
            "redelivered_ts": redelivered.get(event["id"]) if redelivered else None,
            "state": state,
        }
        for event, state in message_states(events, now, closed or ())
    ]


def board_items(
    observed: list[dict],
    flotilla: list[dict],
    user: list[dict],
    names,
    edges: list[list[str]],
    now: str,
    closed: Mapping[str, str] | Collection[str] | None = None,
    redelivered: Mapping[str, str] | None = None,
) -> list[dict]:
    """Return observed, flotilla and user messages as items newest first: observed ones flagged with whether the graph allows them."""
    items = [
        {
            **each,
            "via": TRANSCRIPT_VIA,
            "allowed": allows(edges, names, each["from"], each["to"]),
        }
        for each in message_items(observed)
    ]
    items += flotilla_items(flotilla, now, closed=closed, redelivered=redelivered)
    items += [
        {
            "sent": event["ts"],
            "from": "user",
            "to": event["to"],
            "kind": None,
            "summary": None,
            "text": event["text"],
            "seen": [],
            "via": "user",
        }
        for event in user
    ]
    return sorted(items, key=lambda each: epoch(each["sent"]), reverse=True)


def attention(
    name: str,
    session: dict,
    flotilla: list[dict],
    refusals: list[dict],
    waiting: bool = False,
) -> list[str]:
    """Return why a session needs the user, given the flotilla message items; empty when nothing is needed."""
    to_it = [each for each in flotilla if each["to"] == name]
    checks = (
        (session["status"] == "waiting" or waiting, "waiting"),
        (session.get("error") is not None, "error"),
        (
            session["status"] == "idle"
            and any(each["state"] in ("open", "overdue") for each in to_it),
            "idle with open messages",
        ),
        (any(each["state"] == "overdue" for each in to_it), "overdue"),
        (session["harness"]["state"] == "stale", "stale harness"),
        (session.get("flotilla_code", {}).get("state") == "stale", "stale flotilla"),
        (any(each["from"] == name for each in refusals), "refused"),
    )
    return [reason for active, reason in checks if active]


def _ts_epoch(value: str | float | None) -> float | None:
    """Return an ISO timestamp or epoch number as epoch seconds; None stays None."""
    return epoch(value) if isinstance(value, str) else value


def usage_alert_active(alert: dict, now_epoch: float) -> bool:
    """Return whether a 0% usage alert is still within its reset window."""
    return _alert_end(alert, now_epoch) is not None


def _alert_end(alert, now_epoch):
    """Return a live alert's reset time or use its original five-hour window."""
    data = alert.get("data") or {}
    if data.get("remaining", 0) != 0 and data.get("threshold", 0) != 0:
        return None
    if reset := data.get("resets_at"):
        try:
            end = epoch(reset)
            return end if end > now_epoch else None
        except ValueError:
            pass
    try:
        start = epoch(alert["ts"])
    except ValueError:
        return None
    return (
        start + USAGE_WINDOW_SECONDS
        if now_epoch - start < USAGE_WINDOW_SECONDS
        else None
    )


def _limit_driver(limit_key: str) -> str:
    """Return the driver a rate_limits key belongs to."""
    from flotilla.drivers import DEFAULT_DRIVER, RATE_LIMIT_PREFIXES

    for prefix, driver in RATE_LIMIT_PREFIXES.items():
        if limit_key.startswith(prefix):
            return driver
    return DEFAULT_DRIVER


def _limit_matches_model(limit_key: str, model: str | None) -> bool:
    """Check a model-scoped window with its provider."""
    from flotilla.drivers import DRIVERS

    return DRIVERS[_limit_driver(limit_key)].limit_matches_model(limit_key, model)


def _usage_alert_applies(alert: dict, session: dict) -> bool:
    """Match session alerts and legacy unscoped alerts for the default provider."""
    from flotilla.drivers import DEFAULT_DRIVER

    sid = alert.get("session")
    return sid == session.get("id") or (
        sid is None and session.get("driver") in (DEFAULT_DRIVER, None)
    )


def _limit_applies(limit_key: str, event: dict, session: dict) -> bool:
    """Return whether a rate_limit entry applies to session."""
    if event.get("session") is not None and event.get("session") == session.get("id"):
        return True
    return _limit_fits(limit_key, session)


def _session_model(session):
    return session.get("model") or (session.get("model_switch") or {}).get("model")


def _limit_fits(limit_key: str, session: dict) -> bool:
    """Return whether a limit window is of session's driver and model."""
    session_driver = session.get("driver") or "claude"
    if _limit_driver(limit_key) != session_driver:
        return False
    return _limit_matches_model(limit_key, _session_model(session))


def _active_limits(session: dict, board: dict, now_epoch: float):
    """Yield window keys and reset times. Usage alerts have no window key."""
    for key, event in (board.get("rate_limits") or {}).items():
        if event.get("status") == "rejected":
            reset = _ts_epoch(event.get("resets_at"))
            if (reset is None or reset > now_epoch) and _limit_applies(
                key, event, session
            ):
                yield (key,), math.inf if reset is None else reset
    for alert in (board.get("user_alerts") or {}).values():
        if alert.get("resolved_ts") is not None or alert.get("kind") != "usage":
            continue
        end = _alert_end(alert, now_epoch)
        if end is not None and _usage_alert_applies(alert, session):
            yield (), end


def _active_error(session, board, causes, now_epoch):
    """Check reset and later allowance reports for the failed turn."""
    reset = bool(causes) and max(causes.values()) <= now_epoch
    return not reset and not _limit_error_cleared(session, board, causes)


def _limit_error_causes(session: dict, board: dict) -> dict[str, float]:
    """Return the windows that caused session's limit error, each with the epoch it resets at."""
    error_epoch = epoch(session["error"]["ts"])
    windows = {
        limit_key: event
        for limit_key, event in (board.get("rate_limits") or {}).items()
        if event.get("status") in ("allowed_warning", "rejected")
        and epoch(event["ts"]) <= error_epoch
    }
    # Of a window both kept with the error and on the board, the later report.
    for limit_key, event in (session.get("error_limits") or {}).items():
        if limit_key not in windows or epoch(event["ts"]) >= epoch(
            windows[limit_key]["ts"]
        ):
            windows[limit_key] = event
    rejected, warned = {}, []
    # A session can report every model group's windows: only its model's can have caused the error.
    known_model = _session_model(session)
    for limit_key, event in windows.items():
        if not (
            _limit_fits(limit_key, session)
            if known_model
            else _limit_applies(limit_key, event, session)
        ):
            continue
        reset = _ts_epoch(event.get("resets_at"))
        if reset is None:
            reset = float("inf")
        # One that had reset before the error did not limit the turn.
        if reset <= error_epoch:
            continue
        if event["status"] == "rejected":
            rejected[limit_key] = reset
        else:
            warned.append((event.get("utilization") or 0, reset, limit_key))
    if rejected or not warned:
        return rejected
    # Of equally used ones, the last to reset.
    _, reset, limit_key = max(warned)
    return {limit_key: reset}


def _limit_error_cleared(session: dict, board: dict, causes: dict[str, float]) -> bool:
    """Return whether a later allowed report of one of causes cleared session's limit error."""
    error_epoch = epoch(session["error"]["ts"])
    for limit_key, event in (board.get("rate_limits") or {}).items():
        # A report in the same second as the error counts as after it.
        if event.get("status") != "allowed" or epoch(event["ts"]) < error_epoch:
            continue
        # Who reported it does not count: a session reports other groups' windows too.
        if limit_key in causes or (not causes and _limit_fits(limit_key, session)):
            return True
    return False


def stuck_reason(
    to: str,
    item_id: str,
    board: dict,
    now_epoch: float,
    *,
    status_override: str | None = None,
    reloading: bool = False,
    pending_redelivery: bool = False,
) -> str:
    """Return why an open or overdue flotilla message to receiver `to` has not been answered yet."""
    session = (board.get("sessions") or {}).get(to)
    if session is None:
        return "receiver removed"
    if not session.get("running"):
        if session.get("hibernated"):
            if item_id in (board.get("peer_queue") or {}) or pending_redelivery:
                return "waking receiver"
            return "receiver sleeping"
        if not reloading:
            return "receiver stopped"
    if next(_active_limits(session, board, now_epoch), None) is not None:
        return "at a usage limit"
    error = session.get("error")
    if error is not None:
        if not LIMIT_ERROR_RE.search(error["text"]):
            return "crashed turn"
        causes = _limit_error_causes(session, board)
        if _active_error(session, board, causes, now_epoch):
            return "at a usage limit"
    status = status_override if status_override is not None else session.get("status")
    if status in ("busy", "waiting", "shell") or reloading:
        return "busy"
    if item_id in (board.get("peer_queue") or {}) or pending_redelivery:
        return "waiting for delivery"
    return "receiver idle"


def _query_text(value: object, field: str) -> str | None:
    """Normalize optional text filters and preserve the party-specific diagnostic."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    detail = "expected string" if field in ("sender", "receiver") else repr(value)
    raise ValueError(f"invalid {field}: {detail}")


def _parse_bound(
    value: object, field: str, is_until: bool
) -> tuple[float, bool] | None:
    """Return epoch and inclusivity. An until date excludes midnight of the next day."""
    if not (text := _query_text(value, field)):
        return None
    try:
        if DATE_ONLY.fullmatch(text):
            day = date.fromisoformat(text)
            start = datetime(day.year, day.month, day.day, tzinfo=UTC)
            if is_until:
                return (start + timedelta(days=1)).timestamp(), False
            return start.timestamp(), True
        return epoch(parse_ts(text)), True
    except ValueError as error:
        raise ValueError(f"invalid {field}: {value}") from error


def _parse_limit(value: object) -> int:
    """Return a clamped query limit in 1..200, defaulting None to 50; raise ValueError for non-integers."""
    if value is None:
        return DEFAULT_QUERY_LIMIT
    if isinstance(value, int) and not isinstance(value, bool):
        return max(1, min(value, MAX_QUERY_LIMIT))
    raise ValueError(f"invalid limit: {value!r}")


def _parse_cursor(value: object) -> int:
    """Return a non-negative integer offset from a decimal cursor string; raise ValueError if invalid."""
    if not (text := _query_text(value, "cursor")):
        return 0
    if not ASCII_DIGITS.fullmatch(text):
        raise ValueError(f"invalid cursor: {value!r}")
    return int(text)


def _involves_other_isolated(item: dict, viewer: str, sessions) -> bool:
    """Return whether item involves any isolated session other than viewer."""
    if not isinstance(sessions, Mapping):
        return False
    for party in (item.get("from"), item.get("to")):
        if not party:
            continue
        base = party.split("/", 1)[0] if "/" in party else party
        if base != viewer and sessions.get(base, {}).get("isolated"):
            return True
    return False


def visible_to(item: dict, caller: str, edges: list[list[str]], sessions) -> bool:
    """Return whether caller may see item: one involving it or a session it may speak with, a manager included."""
    if _involves_other_isolated(item, caller, sessions):
        return False
    return (
        involves(item, caller)
        or speaks_with(edges, caller, item["from"], sessions)
        or speaks_with(edges, caller, item["to"], sessions)
    )


def filter_messages(
    items: list[dict],
    caller: str,
    edges: list[list[str]],
    sessions,
    args: dict,
    scope: set[str] | None = None,
) -> dict:
    """Filter items by caller visibility, sender/receiver, since/until, and return a paginated slice."""
    sender = _query_text(args.get("sender"), "sender")
    receiver = _query_text(args.get("receiver"), "receiver")
    since = _parse_bound(args.get("since"), "since", is_until=False)
    until = _parse_bound(args.get("until"), "until", is_until=True)
    limit = _parse_limit(args.get("limit", DEFAULT_QUERY_LIMIT))
    offset = _parse_cursor(args.get("cursor"))
    matched = []
    for item in items:
        if scope is None:
            if not visible_to(item, caller, edges, sessions):
                continue
        elif _involves_other_isolated(item, caller, sessions) or not any(
            involves(item, each) for each in scope
        ):
            continue
        if sender is not None and not matches_party(item["from"], sender):
            continue
        if receiver is not None and not matches_party(item["to"], receiver):
            continue
        sent = epoch(item["sent"])
        if since is not None and sent < since[0]:
            continue
        if until is not None and (sent > until[0] if until[1] else sent >= until[0]):
            continue
        matched.append(item)
    page = matched[offset : offset + limit]
    total = len(matched)
    next_cursor = str(offset + len(page)) if offset + len(page) < total else None
    return {"items": page, "next_cursor": next_cursor, "total": total}


def limit_state(
    session: dict, board: dict, now_epoch: float
) -> tuple[float | None, list[str]]:
    """Return (limit_until, windows): when the session's usage limit ends, and the window keys that make it up."""
    ends: list[float] = []
    windows: set[str] = set()
    for keys, end in _active_limits(session, board, now_epoch):
        ends.append(end)
        windows.update(keys)
    error = session.get("error")
    if error is not None and LIMIT_ERROR_RE.search(error["text"]):
        causes = _limit_error_causes(session, board)
        windows.update(causes)
        if _active_error(session, board, causes, now_epoch):
            if causes:
                ends.append(max(causes.values()))
            elif not ends:
                # No reset known for the error: a later report of an active window is the best guess, else none.
                ends.append(math.inf)
    return (max(ends) if ends else None), sorted(windows)


def limit_until(session: dict, board: dict, now_epoch: float) -> float | None:
    """Return the reset epoch, infinity if unknown, or None without a limit."""
    return limit_state(session, board, now_epoch)[0]
