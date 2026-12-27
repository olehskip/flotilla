"""The bot's read-only commands: replies in Telegram HTML built from the same server reads the API routes use."""

import html
import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla import control
from flotilla.coordination import questions
from flotilla.coordination.alerts import alert_view
from flotilla.coordination.graph import load_edges
from flotilla.coordination.messages import board_items, epoch
from flotilla.infra.timing import format_duration
from flotilla.lifecycle.chat import one_line
from flotilla.log import now_ts
from flotilla.usage.stats import stats
from flotilla.usage.usage_left import usage_left

if TYPE_CHECKING:
    from flotilla.server import Config, Server

REPLY_CHARS = 4000
MORE = "… (more on the board)"
ITEM_CHARS = 300
LINE_CHARS = 200
CHAT_ITEMS = 3
CHAT_PAGE = 100
MESSAGES_DEFAULT = 10
COMMANDS = (
    ("status", "/status", "running sessions, counts, open alerts, today's cost"),
    ("sessions", "/sessions [workspace]", "every session, or one workspace's"),
    ("s", "/s <name>", "one session: state, activity, last chat items, questions"),
    ("alerts", "/alerts", "unseen and unresolved user alerts"),
    ("questions", "/questions", "open ask_user questions, with answer buttons"),
    ("messages", "/messages [n]", "the last n messages between sessions"),
    ("usage", "/usage", "usage per limit (% used), today's tokens and cost"),
    ("mute", "/mute 1h|tomorrow|off", "mute Telegram alerts"),
    ("help", "/help", "this list"),
)


def escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def fit(lines: list[str]) -> str:
    text = "\n".join(lines)
    if len(text) <= REPLY_CHARS:
        return text
    # Trim whole lines so an HTML element is never cut in half.
    room = REPLY_CHARS - len(MORE)
    for index, line in enumerate(lines):
        room -= len(line) + 1
        if room < 0:
            return "\n".join([*lines[:index], MORE])
    return text


def board_link(config: "Config", name: str | None) -> str:
    public_url = (getattr(config, "public_url", None) or "").strip().rstrip("/")
    base = public_url or f"http://{config.bind}:{config.port}"
    return f"{base}/" + (f"sessions/{name}" if name else "")


def elapsed(since: str | None, now: float) -> str | None:
    if not since:
        return None
    return format_duration(max(0, int(now - epoch(since))))


def phase_text(activity: dict | None, now: float) -> str | None:
    if activity is None:
        return None
    phase = activity["phase"]
    if phase == "waiting_input":
        tool = activity.get("tool")
        text = (
            f"waiting for you: permission for {tool}"
            if tool
            else "waiting for you (a question or permission)"
        )
    elif phase == "tool":
        text = f"running {activity['tool']}: {activity['input']}"
    elif phase == "subagents":
        names = activity["names"]
        text = f"waiting for {len(names)} agent{'s' if len(names) != 1 else ''}: {', '.join(names)}"
    elif phase in ("retrying", "model"):
        label = "thinking" if phase == "model" else phase
        text = f"{label}: {detail}" if (detail := activity.get("detail")) else label
    elif phase == "preparing":
        text = f"preparing {activity.get('tool') or 'tool'}"
    else:
        text = "typing" if phase == "typing" else "idle"
    took = elapsed(activity.get("since"), now)
    return f"{text} · {took}" if took else text


def state_text(session: dict) -> str:
    if session["running"]:
        return f"running, {session['status']}"
    return "sleeping" if session.get("hibernated") else "stopped"


def _labelled(label, body):
    """Render a bold label and plain text without accepting user markup."""
    return f"<b>{escape(label)}</b> {escape(body)}"


def session_line(
    name: str, session: dict, now: float, activity: bool, *, model=False
) -> str:
    """Format the shared session header with the detail requested by the command."""
    parts = [state_text(session)]
    if activity:
        parts.append(phase_text(session["activity"], now))
    if model:
        parts.append(" ".join(filter(None, (session["model"], session["effort"]))))
    pct = (session.get("context") or {}).get("pct")
    if pct is not None:
        parts.append(f"ctx {pct:.0f}%")
    return _labelled(name, " · ".join(filter(None, parts)))


def open_alerts(server: "Server") -> list[dict]:
    return [
        alert_view(server, alert)
        for alert in reversed(server.log.board["user_alerts"].values())
        if alert["seen_ts"] is None and alert["resolved_ts"] is None
    ]


def today(server: "Server") -> dict:
    totals = {
        name: server.cached_usage(name)["total"]
        for name in server.log.board["sessions"]
    }
    day = stats(totals, [], 1, datetime.now(UTC).date())["days"][-1]
    return {"tokens": sum(day["tokens"].values()), "cost_usd": day["cost_usd"] or 0}


def status(server: "Server") -> str:
    now = time.time()
    sessions = server.board()["sessions"]
    running = {name: s for name, s in sessions.items() if s["running"]}
    lines = [session_line(name, s, now, True) for name, s in running.items()]
    busy = sum(s["status"] == "busy" for s in running.values())
    attention = sum(bool(s["attention"]) for s in sessions.values())
    sleeping = sum(state_text(s) == "sleeping" for s in sessions.values())
    sleeping_count = f", {sleeping} sleeping" if sleeping else ""
    spent = today(server)
    lines += [
        *([""] if lines else []),
        escape(
            f"{len(running)} running, {busy} busy{sleeping_count}, {attention} need attention; "
            f"{len(open_alerts(server))} open alerts; today ${spent['cost_usd']:.2f}"
        ),
    ]
    return fit(lines)


def sessions(server: "Server", workspace: str | None) -> str:
    now = time.time()
    board = server.board()["sessions"]
    if workspace is not None:
        for entry in server.log.board["workspaces"].values():
            if workspace in (entry["name"], entry["id"]):
                board = {
                    n: s for n, s in board.items() if entry["id"] in s["workspaces"]
                }
                break
        else:
            return escape(f"No workspace {workspace}.")
    lines = [session_line(name, s, now, False) for name, s in board.items()]
    return fit(lines) if lines else "No sessions."


def chat_line(item: dict) -> str:
    if item["kind"] in ("user", "assistant"):
        prefix = "› " if item["kind"] == "user" else ""
        text = prefix + one_line(item["text"], ITEM_CHARS)
    else:
        text = f"{item['tool']}: {one_line(item['input'], ITEM_CHARS)}"
    return escape(text[:ITEM_CHARS])


def _preview(text):
    """Limit a command preview to the first nonblank line."""
    return one_line((text.strip().splitlines() or [""])[0], LINE_CHARS)


def question_line(question: dict) -> str:
    return escape(f"{question['id']}: {_preview(question['question'])}")


async def session(server: "Server", name: str) -> str:
    board = server.board()["sessions"]
    found = board.get(name)
    if found is None:
        return escape(f"No session {name}.")
    now = time.time()
    lines = [session_line(name, found, now, False, model=True)]
    activity = phase_text(found["activity"], now)
    if activity:
        lines.append(escape(activity))
    if found["summary"].strip():
        lines.append(f"<i>{escape(_preview(found['summary']))}</i>")
    page = await control.chat(server, name, None, CHAT_PAGE, turns=False)
    items = [i for i in page["items"] if i["kind"] in ("user", "assistant", "tool")]
    if items:
        lines += ["", *[chat_line(item) for item in items[-CHAT_ITEMS:]]]
    asked = [q for q in open_questions(server) if q["session"] == name]
    if asked:
        lines += ["", "Open questions:", *[question_line(q) for q in asked]]
    lines += ["", escape(board_link(server.config, name))]
    return fit(lines)


def alerts(server: "Server") -> str:
    lines = []
    for alert in open_alerts(server):
        when = datetime.fromisoformat(alert["ts"]).astimezone()
        body = f"{alert['session'] or '-'} {when:%H:%M}: {_preview(alert['text'])}"
        lines.append(_labelled(alert["kind"], body))
    return fit(lines) if lines else "No open alerts."


def open_questions(server: "Server") -> list[dict]:
    return questions.questions(server, True)


def open_permissions(server: "Server") -> list[tuple[str | None, dict]]:
    from flotilla.safety.telegram import driver_question

    return _open_prompts(server, driver_question)


def _open_prompts(server, parse):
    return [
        (server.log.name_of(alert["session"]) if alert.get("session") else None, prompt)
        for alert in server.log.board["user_alerts"].values()
        if alert.get("resolved_ts") is None and (prompt := parse(alert)) is not None
    ]


def messages(server: "Server", count: int) -> str:
    board, observed, flotilla, user = server.log.snapshot()
    items = board_items(
        observed,
        flotilla,
        user,
        board["sessions"],
        load_edges(server.config.home),
        now_ts(),
        closed=board["closed_messages"],
        redelivered=board["redelivered"],
    )
    between = [item for item in items if item["via"] != "user"][:count]
    lines = [
        escape(
            f"{item['kind'] or 'message'} {item['from']} → {item['to']}: {_preview(item['text'])}"
        )
        for item in between
    ]
    return fit(lines) if lines else "No messages."


# The names and order of the limit windows, as the board's Usage page shows them (frontend/src/entities/usage/model.ts).
LIMIT_NAMES = {
    "five_hour": "Five hours",
    "seven_day": "Seven days",
    "seven_day_opus": "Seven days, Opus",
    "seven_day_sonnet": "Seven days, Sonnet",
    "overage": "Overage",
    "codex_five_hour": "Codex: Five hours",
    "codex_seven_day": "Codex: Seven days",
    "agy_gemini_5h": "Antigravity: Gemini (5h)",
    "agy_gemini_weekly": "Antigravity: Gemini (7d)",
    "agy_3p_5h": "Antigravity: Claude & GPT (5h)",
    "agy_3p_weekly": "Antigravity: Claude & GPT (7d)",
    "agy_gemini_argon_wtu_weekly": "Antigravity: Gemini Argon (7d)",
    "agy_individual_quota": "Antigravity: individual quota",
}


def limit_name(kind: str) -> str:
    if kind in LIMIT_NAMES:
        return LIMIT_NAMES[kind]
    if kind.startswith("agy_"):
        return f"Antigravity: {kind[4:].replace('_', ' ')}"
    return kind.replace("_", " ")


def limit_order(kind: str) -> tuple[bool, int, str]:
    known = list(LIMIT_NAMES)
    return (
        kind.startswith("agy_"),
        known.index(kind) if kind in known else len(known),
        limit_name(kind),
    )


def usage(server: "Server") -> str:
    lines = []
    found = usage_left(server)
    for limit in sorted(found["limits"], key=lambda limit: limit_order(limit["type"])):
        used = (
            f"{math.floor(100 * limit['utilization'] + 0.5)}% used"
            if limit["utilization"] is not None
            else "unknown"
        )
        resets = (
            f", resets {datetime.fromisoformat(limit['resets_at']).astimezone():%a %H:%M}"
            if limit["resets_at"]
            else ""
        )
        body = f"{used} ({limit['status']}){resets}"
        lines.append(_labelled(limit_name(limit["type"]), body))
    rejection = found["last_rejection"]
    if not lines:
        if rejection:
            label = limit_name(rejection["type"])
            lines.append(
                escape(f"Last rejection: {label}, resets {rejection['resets_at']}")
            )
        else:
            lines.append("Usage: unknown.")
    spent = today(server)
    lines.append(escape(f"Today: {spent['tokens']:,} tokens, ${spent['cost_usd']:.2f}"))
    return fit(lines)


def open_ask_tool_questions(server: "Server") -> list[tuple[str | None, dict]]:
    from flotilla.safety.telegram import ask_tool_question

    return _open_prompts(server, lambda alert: ask_tool_question(server, alert))


def help_text() -> str:
    return fit([escape(f"{syntax} — {detail}") for _, syntax, detail in COMMANDS])


def _message_count(args):
    count = int(args[0]) if args and args[0].isdigit() else 0
    return count or MESSAGES_DEFAULT


_READS = {
    "/status": lambda server, args: status(server),
    "/sessions": lambda server, args: sessions(server, " ".join(args) or None),
    "/alerts": lambda server, args: alerts(server),
    "/messages": lambda server, args: messages(server, _message_count(args)),
    "/usage": lambda server, args: usage(server),
}


async def _render(server, command, args):
    if command in ("/s", "/session") and args:
        return await session(server, args[0])
    render = _READS.get(command)
    return render(server, args) if render else help_text()
