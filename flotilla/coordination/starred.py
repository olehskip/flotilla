"""Combined snapshot for the Overview tab (`GET /api/starred`)."""

import asyncio
import json
import re
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla.coordination.alerts import (
    ASK_TOOL,
    FLOTILLA_SOURCE,
    same_usage_window,
    usage_alert,
)
from flotilla.coordination.messages import (
    attention,
    epoch,
    flotilla_items,
    stuck_reason,
    usage_alert_active,
)
from flotilla.lifecycle import auto_reload
from flotilla.lifecycle.auto_hibernate import is_sleeping
from flotilla.lifecycle.chat import ask_questions, one_line
from flotilla.lifecycle.doing import AGENT_TOOLS, running_subagents
from flotilla.log import _pick, flotilla_code, now_ts, parse_ts
from flotilla.sdk import has_transcript_source, is_sdk
from flotilla.telemetry.runs import session_runs

if TYPE_CHECKING:
    from flotilla.server import Server

FEED_LIMIT = 40
MAX_ACTIVITIES = 3
MAX_PEER_MESSAGES = 3
ACTIVITY_TAIL_ITEMS = 40
STATUS_ORDER = {
    "error": 0,
    "waiting": 1,
    "working": 2,
    "idle": 3,
    "sleeping": 4,
    "stopped": 5,
}
EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
SEARCH_TOOLS = frozenset({"Grep", "Glob"})
WEB_TOOLS = frozenset({"WebSearch", "WebFetch"})
SUBAGENT_TOOLS = frozenset(AGENT_TOOLS)
PEER_TOOLS = frozenset({"tell", "ask", "task"})
USER_ATTENTION_REASONS = frozenset({"waiting", "error", "overdue", "refused"})
RUN_FEED_STATES = frozenset({"paused", "stalled", "ended", "failed"})


def _clip(text: object, limit: int) -> str:
    """Collapse whitespace in text and clip it to limit characters."""
    return one_line(text, limit) if isinstance(text, str) else ""


def _tool_field(raw_input: object, field: str) -> str | None:
    """Read a tool argument even when the last JSON string is truncated."""
    parsed = raw_input
    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            match = re.search(
                rf'"{re.escape(field)}"\s*:\s*"((?:[^"\\]|\\.)*)', raw_input
            )
            if not match:
                return None
            try:
                return json.loads(f'"{match[1]}"') or None
            except json.JSONDecodeError:
                return match[1] or None
    value = parsed.get(field) if isinstance(parsed, dict) else None
    return value if isinstance(value, str) and value else None


def _short_tool(name: object) -> str:
    """Strip a nonempty MCP tool prefix."""
    if not isinstance(name, str) or not name:
        return "tool"
    return (name[5:].partition("__")[2] or name) if name.startswith("mcp__") else name


def _format_tool_activity(tool_name: object, raw_input: object) -> str:
    """Format a tool call for the activity ticker."""

    def field(*keys):
        """Return the first populated argument."""
        return next((v for key in keys if (v := _tool_field(raw_input, key))), None)

    short = _short_tool(tool_name)
    if short in EDIT_TOOLS or short == "Read":
        reading = short == "Read"
        path = (
            field("file_path", "path")
            if reading
            else field("file_path", "notebook_path", "path")
        )
        label = Path(path).name if path else ""
        return f"{'reading' if reading else 'editing'} {label or 'file'}"
    if short == "Bash":
        cmd = field("command")
        return f"running Bash: {_clip(cmd, 60)}" if cmd else "running Bash"
    if short in SEARCH_TOOLS:
        pattern = field("pattern")
        return f"searching {_clip(pattern, 50)}" if pattern else "searching files"
    if short in WEB_TOOLS:
        return "searching the web"
    if short in SUBAGENT_TOOLS:
        desc = field("description", "subagent_type", "Role", "SubagentType")
        return f"started {_clip(desc, 50)}" if desc else "started subagent"
    if short == ASK_TOOL:
        return "waiting for you"
    if short == "SendMessage":
        to = field("to")
        return (
            f"→ {to}: {field('recipient_kind') or 'message'} …"
            if to
            else "sending message"
        )
    if short in PEER_TOOLS and (to := field("to")):
        return f"→ {to}: {'info' if short == 'tell' else short} …"
    return f"calling {short}"


def _duration_seconds(start_ts: str | None, end_ts: str | None) -> float | None:
    """Return non-negative elapsed seconds between two ISO timestamps, or None."""
    if not start_ts or not end_ts:
        return None
    try:
        return round(max(0.0, epoch(end_ts) - epoch(start_ts)), 1)
    except ValueError:
        return None


def _live_label(live, last):
    """Suppress live indicators already represented by an unfinished chat item."""
    phase = live.get("phase")
    current = last["text"] if last and last["duration_s"] is None else ""
    if phase == "retrying":
        detail = (live.get("detail") or "").strip()
        return f"retrying: {detail}" if detail else "retrying"
    if phase == "waiting_input" and not current.startswith("waiting for you"):
        tool = live.get("tool")
        return f"waiting for you: permission for {tool}" if tool else "waiting for you"
    if phase == "subagents":
        count = len(live.get("names") or [])
        if count > 1 or not current.startswith("started "):
            return f"waiting for {count} {'agent' if count == 1 else 'agents'}"
    if phase == "preparing":
        return f"preparing {_short_tool(live.get('tool'))}"
    if phase in ("model", "typing"):
        raw = live.get("detail")
        detail = raw.strip() if isinstance(raw, str) else ""
        text = (
            "typing"
            if phase == "typing"
            else (f"thinking: {detail}" if detail else "thinking")
        )
        if current != text:
            return text
    return None


def _extract_activities(
    session_key: str,
    chat_items: list[dict],
    live_activity: dict | None,
    is_active: bool,
) -> list[dict]:
    """Merge recent chat activities and the current runner phase in chronological order."""
    extracted = []

    def add(key, text, start, end=None):
        """Use the same ticker payload for live and completed activities."""
        duration = _duration_seconds(start, end)
        extracted.append(
            {"id": key, "text": text, "started_ts": start, "duration_s": duration}
        )

    def tool(key, item, ts, end=None):
        """Format both live and recorded tool use."""
        text = _format_tool_activity(item.get("tool"), item.get("input"))
        add(f"tool:{key}", text, ts, end)

    start = max(0, len(chat_items) - ACTIVITY_TAIL_ITEMS)
    timed = [
        (idx, item)
        for idx, item in enumerate(chat_items[start:], start)
        if isinstance(item.get("ts"), str) and item["ts"]
    ]
    for offset, (idx, item) in enumerate(timed):
        ts = item["ts"]
        if item.get("kind") == "thinking":
            if (
                extracted
                and extracted[-1]["text"] == "thinking"
                and extracted[-1]["started_ts"] == ts
            ):
                continue
            end = timed[offset + 1][1]["ts"] if offset + 1 < len(timed) else None
            add(f"{session_key}:chat:{idx}:thinking", "thinking", ts, end)
        elif item.get("kind") == "tool":
            key = item.get("id") or f"{session_key}:chat:{idx}:tool"
            tool(key, item, ts, item.get("result_ts"))

    if is_active and live_activity is not None:
        live = live_activity
        phase, since = live.get("phase"), live.get("since")
        last = extracted[-1] if extracted else None
        if phase == "tool":
            key = live.get("tool_use_id")
            if key and not any(a["id"] == f"tool:{key}" for a in extracted):
                tool(key, live, since or now_ts())
        elif text := _live_label(live, last):
            suffix = "waiting" if phase == "waiting_input" else phase
            add(
                f"{session_key}:live:{suffix}:{since or ''}",
                text,
                since or (last["started_ts"] if last else now_ts()),
            )
    return extracted[-MAX_ACTIVITIES:]


def _last_reply(chat_items: list[dict]) -> tuple[str | None, str | None]:
    """Return (text, ts) of the newest non-empty assistant chat item, never user or drafts."""
    for item in reversed(chat_items):
        if item.get("kind") == "assistant":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return text, item.get("ts")
    return None, None


def _option_labels(raw_options: object) -> list[str] | None:
    """Normalize question options into a list of label strings, or None when empty."""
    if not isinstance(raw_options, list) or not raw_options:
        return None
    labels = (
        option.get("label") if isinstance(option, dict) else option
        for option in raw_options
    )
    return [label for label in labels if isinstance(label, str)] or None


def _open_questions(
    session_id: str,
    running: bool,
    alerts: list[dict],
    link_questions: dict[str, dict],
    open_tools: dict[str, dict],
) -> list[dict]:
    """Prefer alerts over live questions, then use open tools for missing calls."""
    questions, seen = [], set()

    def add(key, text, data=None, multi="multi"):
        """Project the common option fields from board and driver questions."""
        data = data or {}
        questions.append(
            {
                "id": key,
                "question": str(text or ""),
                "options": _option_labels(data.get("options")),
                "multi": bool(data.get(multi)),
            }
        )

    def append_call(key, data, fallback=""):
        """Number only calls with multiple questions."""
        parsed = ask_questions(data.get("questions")) or []
        for index, q in enumerate(parsed):
            qid = key if len(parsed) == 1 else f"{key}:{index}"
            add(qid, q.get("question") or fallback, q, "multiSelect")
        return bool(parsed)

    for alert in alerts:
        if (
            alert.get("kind") != "question"
            or alert.get("resolved_ts") is not None
            or alert.get("session") != session_id
        ):
            continue
        data = alert.get("data") or {}
        text = alert.get("text")
        if data.get("source") == FLOTILLA_SOURCE:
            add(str(data.get("question_id") or alert["id"]), text, data)
            continue
        key = data.get("driver_question_id") or data.get("tool_use_id")
        if key:
            seen.add(str(key))
        if not append_call(str(key or alert["id"]), data, text):
            add(str(alert["id"]), text)

    if running:
        tools = (
            (k, t.get("input"))
            for k, t in open_tools.items()
            if t.get("tool") == ASK_TOOL
        )
        for key, line in chain(link_questions.items(), tools):
            if key not in seen and isinstance(line, dict) and append_call(key, line):
                seen.add(key)
    return questions


def _session_has_rejection(
    alert_data: dict,
    session_id: str,
    rejected_events: list[dict],
    transcript_rejections: list[tuple[str, str]],
) -> bool:
    """Match account-wide limits to sessions with a rejection in the same window."""
    target = {"limit": alert_data.get("limit") or "usage", **alert_data}
    for event in rejected_events:
        if event.get("session") != session_id:
            continue
        data = {
            "limit": event.get("rate_limit_type") or "usage",
            "resets_at": event.get("resets_at"),
            "resets": None,
        }
        if same_usage_window(data, target):
            return True
    for ts, text in transcript_rejections:
        parsed = usage_alert(ts, text, time.time())
        if parsed is not None and same_usage_window(parsed["data"], target):
            return True
    return False


def _session_error(
    session: dict,
    alerts: list[dict],
    rejected_events: list[dict],
    transcript_rejections: list[tuple[str, str]],
    now_epoch: float,
) -> dict | None:
    """Prefer runner errors, retaining the reset time of the latest applicable limit."""
    sid = session["id"]
    raw = session.get("error")
    runner_error = isinstance(raw, dict) and raw.get("text")
    error = None
    resets_at = None
    for alert in reversed(alerts):
        if alert.get("resolved_ts") is not None:
            continue
        kind, owner = alert.get("kind"), alert.get("session")
        if kind == "session_error" and owner == sid and error is None:
            error = alert
        if kind != "usage" or not usage_alert_active(alert, now_epoch):
            continue
        data = alert.get("data") or {}
        if owner == sid or (
            owner is None
            and _session_has_rejection(
                data, sid, rejected_events, transcript_rejections
            )
        ):
            resets_at = data.get("resets_at")
            error = alert
            break
    if runner_error:
        return {
            "text": str(raw["text"]),
            "ts": raw.get("ts") or now_ts(),
            "resets_at": resets_at,
        }
    if error is None:
        return None
    default = "usage limit" if error["kind"] == "usage" else "session error"
    return {
        "text": str(error.get("text") or default),
        "ts": error["ts"],
        "resets_at": resets_at,
    }


def _peer_traffic(name: str, items: list[dict]) -> tuple[int, int, int, list[dict]]:
    """Count all open messages and return the most recent previews."""
    incoming = outgoing = overdue = 0
    previews = deque(maxlen=MAX_PEER_MESSAGES)
    for item in items:
        sent, received = item.get("from") == name, item.get("to") == name
        if not (sent or received):
            continue
        state = item.get("state")
        pending = state in ("open", "overdue")
        if pending:
            incoming += received
            outgoing += sent
            overdue += received and state == "overdue"
        previews.append(
            {
                "id": str(item["id"]),
                "ts": item["sent"],
                "direction": "out" if sent else "in",
                "peer": str(item["to"] if sent else item["from"]),
                "kind": str(item.get("kind") or "message"),
                "text": str(item.get("text") or ""),
                "open": pending,
                "overdue": state == "overdue",
            }
        )
    return incoming, outgoing, overdue, list(previews)


def _run_transition(name, event, state, previous):
    """Describe only changes that belong in the feed."""
    if state == previous:
        return None
    if state == "running" and previous in ("paused", "stalled"):
        return f"{name} resumed"
    if state not in RUN_FEED_STATES:
        return None
    detail = event.get("pause_reason") if state == "paused" else None
    if state in ("ended", "failed") and event.get("outcome") != state:
        detail = event.get("outcome")
    return f"{name} {state}: {detail}" if detail else f"{name} {state}"


def _build_feed(server: "Server", flotilla_messages: list[dict]) -> list[dict]:
    """Merge visible messages, run transitions and alerts, newest first."""
    log = server.log
    sessions = log.board["sessions"]
    hidden_ids = set(log.board["starred_hidden"])
    hidden = {name for name, session in sessions.items() if session["id"] in hidden_ids}
    visible = sessions.keys() - hidden
    feed = []

    def in_feed(*names):
        """Keep mixed conversations if at least one session is visible."""
        return hidden.isdisjoint(names) or not visible.isdisjoint(names)

    def add(key, ts, session, kind, text, target=None):
        """Normalize timestamps and break ties in reverse insertion order."""
        if not in_feed(session, target):
            return
        try:
            ts = parse_ts(ts)
        except (ValueError, OverflowError):
            ts = ""
        feed.append(
            {
                "id": key,
                "ts": ts,
                "session": session,
                "kind": kind,
                "text": text,
                "target": target,
            }
        )

    messages = deque(
        (m for m in flotilla_messages if in_feed(m["from"], m["to"])), maxlen=FEED_LIMIT
    )
    for msg in messages:
        add(
            f"msg:{msg['id']}",
            msg["ts"],
            msg["from"],
            "message",
            f"{msg['kind']}: {_clip(msg['text'], 160)}",
            msg["to"],
        )

    tracked, states = {}, {}
    last_rejected = next((name for name in sessions if name not in hidden), None)
    for event in log.events:
        kind = event.get("type")
        sid = event.get("session")
        if kind == "rate_limit" and event.get("status") == "rejected":
            name = log.name_of(sid) if sid else None
            if name and name not in hidden:
                last_rejected = name
        elif kind in ("run_track", "run_state"):
            key = event["id"]
            if kind == "run_track":
                tracked[key] = event
                states[key] = "running"
                if not (name := log.name_of(event["session"])):
                    continue
                state, text = "start", f"started {event['name']}"
            else:
                run = tracked.get(key)
                if run is None or run["session"] is None:
                    run = log.board["runs"].get(key) or run
                state = event.get("state") or "running"
                previous, states[key] = states.get(key), state
                name = log.name_of(run["session"]) if run and run["session"] else None
                if not name or not run["name"]:
                    continue
                text = _run_transition(run["name"], event, state, previous)
            if text:
                add(f"run:{key}:{state}:{event['ts']}", event["ts"], name, "run", text)
        elif kind == "user_alert":
            alert = event.get("kind")
            data = event.get("data") or {}
            name = log.name_of(sid) if sid else None
            if alert == "question" and name:
                target, category, prefix = name, "question", "asks: "
            elif alert in ("usage", "session_error", "error"):
                if (
                    alert == "usage"
                    and data.get("remaining", 0) != 0
                    and data.get("threshold", 0) != 0
                ):
                    continue
                target = name or last_rejected
                category, prefix = "error", ""
            else:
                continue
            if target:
                text = prefix + _clip(event.get("text") or "", 160)
                add(f"alert:{event['id']}", event["ts"], target, category, text)

    feed.reverse()
    feed.sort(key=lambda item: item["ts"], reverse=True)
    return feed[:FEED_LIMIT]


def _next_seq(server: "Server", name: str, fingerprint: tuple) -> int:
    """Return a per-session monotonically non-decreasing seq counter that bumps when fingerprint changes."""
    if getattr(server, "starred_seq", None) is None:
        server.starred_seq = {}
    previous, seq = server.starred_seq.get(name, (None, 0))
    seq += previous != fingerprint
    server.starred_seq[name] = (fingerprint, seq)
    return seq


def _session_state(server, board, name, session, items, now_mono, now_epoch, today):
    """Capture mutable session and transcript data under the board lock."""
    from flotilla.server import Server, uses_recent_subagents

    sid = server.log.session_ids.get(name)
    reader = server.transcripts.get(sid) if sid else None
    chat, tools, rejections = [], {}, []
    if reader is not None and (main := reader.main) is not None:
        # Turn markers must not change ticker indexes.
        chat = [item for item in main.chat.items if item["kind"] != "turn"]
        tools = dict(main.chat.open_tools)
        rejections = list(main.rejections)
    subagents = []
    if reader is not None and session["running"]:
        tails, metas = Server._subagents(reader)
        subagents = running_subagents(
            tails,
            now_epoch,
            server.board_running_subagents(name, session),
            exclude_recent=board["delegates"].keys()
            if uses_recent_subagents(session)
            else reader.subagents.keys(),
            metas=metas,
        )
    link = server.link(name) if is_sdk(session) else None
    questions = dict(link.questions) if link is not None else {}
    status = server.board_status(name, session)
    live, context = server.activity(name, session), server.context(name)
    daily_usage = server.cached_usage(name)["total"]["by_day"]
    model = server.settings(name, session).get("model")
    background = server.board_background_tasks(name, session)
    runs = session_runs(server, board, session["id"])
    reason = None
    if overdue := items.get("overdue"):
        sessions = {**board["sessions"], name: {**session, "model": model}}
        reason = stuck_reason(
            name,
            overdue["id"],
            {**board, "sessions": sessions},
            now_epoch,
            status_override=status,
            reloading=name in server.reloading,
            pending_redelivery=overdue["id"] in server.pending_redeliveries,
        )
    return reader, {
        "session": {**session, "flotilla_code": flotilla_code(board, session)},
        "session_id": sid,
        "chat_items": chat,
        "open_tools": tools,
        "rejections": rejections,
        "subagents": subagents,
        "link_questions": questions,
        "board_status": status,
        "live_activity": live,
        "context": context,
        "cost_today_usd": daily_usage.get(today, {}).get("cost_usd"),
        "model": model,
        "background_tasks": background,
        "runs": runs,
        "overdue_reason": reason,
        "status_since": server.log.status_since.get(name),
        "auto_reload_status": auto_reload.status(
            server, name, session, now_mono, now_epoch
        ),
    }


def _card_status(st, err, questions):
    """Choose the highest-priority status and its matching timestamp."""
    session, live = st["session"], st["live_activity"] or {}
    if is_sleeping(session):
        return "sleeping", session["hibernated_ts"]
    if not session["running"]:
        return "stopped", st["status_since"] or live.get("since") or session.get(
            "started"
        )
    if err is not None:
        return "error", err["ts"]
    if (
        st["board_status"] == "waiting"
        or questions
        or live.get("phase") == "waiting_input"
    ):
        status = "waiting"
    else:
        status = "working" if st["board_status"] == "busy" else "idle"
    return status, live.get("since") or st["status_since"] or session.get("started")


def _finish_card(server, card, fingerprint, children):
    """Roll child costs and changes into a parent card."""
    costs = [
        entry["cost_today_usd"]
        for entry in [card, *children]
        if entry["cost_today_usd"] is not None
    ]
    card["cost_today_usd"] = round(sum(costs), 6) if costs else None
    child_keys = ("name", "title", "status", "needs_user", "isolated", "cost_today_usd")
    children_fp = tuple(tuple(child[key] for key in child_keys) for child in children)
    card["children"] = children
    card["seq"] = _next_seq(server, card["name"], (*fingerprint, children_fp))
    return card


def _cards(server, states, tasks, alerts, rejected, now, items, hidden):
    """Build cards and group child summaries by parent before calculating sequence numbers."""
    from flotilla.server import driver_capabilities

    ids = {st["session"]["id"] for st in states.values()}
    children, parents = {}, []
    for name, st in states.items():
        session, links, runs = st["session"], st["link_questions"], st["runs"]
        questions = _open_questions(
            session["id"], session["running"], alerts, links, st["open_tools"]
        )
        err = _session_error(session, alerts, rejected, st["rejections"], now)
        waiting = session["running"] and any(
            q.get("kind") in ("permission", "question") for q in links.values()
        )
        traffic = items[name]["messages"]
        attn = attention(
            name,
            {**session, "status": st["board_status"]},
            traffic,
            items[name]["refusals"],
            waiting=waiting,
        )
        incoming, outgoing, overdue, messages = _peer_traffic(name, traffic)
        status, since = _card_status(st, err, questions)
        needs_user = (
            bool(questions)
            or err is not None
            or overdue > 0
            or any(run["state"] == "stalled" for run in runs)
            or not USER_ATTENTION_REASONS.isdisjoint(attn)
        )
        common = {
            "name": name,
            "driver": session.get("driver"),
            **_pick(st, "model cost_today_usd"),
            "status": status,
            "status_since": since,
            "needs_user": needs_user,
        }
        parent = session.get("parent")
        if parent and parent in ids:
            child = {
                **common,
                "title": session.get("title"),
                "isolated": bool(session.get("isolated", False)),
            }
            children.setdefault(parent, []).append(
                (session.get("started") or "", name, child)
            )
            continue

        chat = st["chat_items"]
        activities = _extract_activities(
            st["session_id"] or name,
            chat,
            st["live_activity"],
            status in ("working", "waiting"),
        )
        reply, reply_ts = _last_reply(chat)
        task_list = tasks.get(name, [])
        done = sum(task["status"] == "completed" for task in task_list)
        active = next((t for t in task_list if t["status"] == "in_progress"), None)
        if active is not None:
            active = active.get("activeForm") or active["subject"]
        reload_status = st["auto_reload_status"]
        fingerprint = (
            st["session_id"],
            status,
            len(chat),
            reply_ts,
            err["ts"] if err else None,
            tuple(q["id"] for q in questions),
            tuple(session["flotilla_code"].values()),
            (reload_status["state"], tuple(reload_status["pending_changes"])),
            tuple(
                (a["id"], a["text"], a["duration_s"] is not None) for a in activities
            ),
            tuple((m["id"], m["open"], m["overdue"]) for m in messages),
            tuple((r["id"], r["state"], r.get("last_progress_ts")) for r in runs),
            st["overdue_reason"],
            done,
            len(task_list),
            active,
        )
        card = {
            "id": session["id"],
            **common,
            "hidden": session["id"] in hidden,
            "attention": attn,
            "flotilla_code": session["flotilla_code"],
            **_pick(
                st,
                "auto_reload_status runs subagents background_tasks overdue_reason context",
            ),
            "error": err,
            "activities": activities,
            "last_reply": reply,
            "last_reply_ts": reply_ts,
            "tasks_done": done,
            "tasks_total": len(task_list),
            "active_task": active,
            "open_questions": questions,
            "overdue_count": overdue,
            "peer_open_in": incoming,
            "peer_open_out": outgoing,
            "peer_messages": messages,
            "capabilities": driver_capabilities(session.get("driver")),
        }
        parents.append((card, fingerprint))

    return [
        _finish_card(
            server,
            card,
            fingerprint,
            [child for _, _, child in sorted(children.get(card["id"], []))],
        )
        for card, fingerprint in parents
    ]


async def starred_snapshot(server: "Server") -> dict:
    """Refresh transcripts and return the combined Overview snapshot."""
    names = [
        name
        for name, session in server.log.board["sessions"].items()
        if has_transcript_source(session)
    ]
    await server.read_transcripts(names)
    async with server.lock:
        board, _, raw, _ = server.log.snapshot()
        now_mono, now, now_iso = time.monotonic(), time.time(), now_ts()
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        alerts = list(board["user_alerts"].values())
        messages = flotilla_items(
            raw,
            now_iso,
            closed=board["closed_messages"],
            redelivered=board["redelivered"],
        )
        items = defaultdict(lambda: {"messages": [], "refusals": []})
        for msg in messages:
            for peer in {msg["from"], msg["to"]}:
                items[peer]["messages"].append(msg)
            if msg["state"] == "overdue":
                items[msg["to"]]["overdue"] = msg
            if msg["kind"] == "refuse" and msg["id"] not in board["seen"]:
                items[msg["from"]]["refusals"].append(msg)
        rejected = [
            e
            for e in server.log.events
            if e.get("type") == "rate_limit" and e.get("status") == "rejected"
        ]
        states, readers = {}, {}
        for name, session in dict(board["sessions"]).items():
            reader, states[name] = _session_state(
                server, board, name, session, items[name], now_mono, now, today
            )
            if reader is not None:
                readers[name] = reader
        feed = _build_feed(server, raw)
        order = board["starred_order"]
        hidden = set(board["starred_hidden"])
        settings = dict(board["starred_settings"])

    def read_tasks():
        """Read each session's tasks outside the board lock."""
        return {name: reader.tasks() for name, reader in readers.items()}

    tasks = await asyncio.to_thread(read_tasks) if readers else {}
    cards = _cards(server, states, tasks, alerts, rejected, now, items, hidden)
    if order is None:
        cards.sort(
            key=lambda card: (
                not card["needs_user"],
                STATUS_ORDER[card["status"]],
                card["name"],
            )
        )
    else:
        rank = {sid: index for index, sid in enumerate(order)}
        cards.sort(key=lambda card: rank.get(card["id"], len(rank)))

    summary = {
        "working": sum(card["status"] == "working" for card in cards),
        "waiting": sum(card["status"] == "waiting" for card in cards),
        "runs": sum(len(card["runs"]) for card in cards),
        "cost_today_usd": round(
            sum(card["cost_today_usd"] or 0.0 for card in cards), 6
        ),
    }
    result = {"summary": summary, "cards": cards, "feed": feed, "settings": settings}
    if order is not None:
        result["order"] = order
    return result
