"""What a session is doing: its activity phase, context fill, Claude's task list and its running subagents."""

import json
import os
from collections.abc import Iterable
from pathlib import Path

from flotilla.lifecycle.chat import ChatReader, activity, one_line, user_text
from flotilla.usage.prices import context_window

STEP_CHARS = 160

CONTEXT_FIELDS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)
TASK_STATUSES = ("pending", "in_progress", "completed")
SUBAGENT_SECONDS = 60
DESCRIPTION_CHARS = 120
MAIN_THREAD = "repl_main_thread"
MAIN_THREADS = (MAIN_THREAD, "sdk")
AGENT_TOOLS = ("Agent", "Task", "invoke_subagent", "Run invoke_subagent")


def context(used: int, window: int | None) -> dict:
    """Return the context fill of used tokens in a window; pct is null when the window is unknown."""
    return {
        "used": used,
        "window": window,
        "pct": round(100 * used / window, 1) if window else None,
    }


def claude_context(last_usage: tuple[str, dict] | None) -> dict | None:
    """Return the context fill from (model, usage) of the last assistant message, or None without one."""
    if last_usage is None:
        return None
    model, usage = last_usage
    used = sum(usage.get(field) or 0 for field in CONTEXT_FIELDS)
    return context(used, context_window(model))


def _json_object(path):
    """Read an optional metadata object, ignoring missing or partial files."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def task_of(path: Path) -> dict | None:
    """Return one valid task's display fields."""
    task = _json_object(path)
    if (
        str(task.get("id")).isdigit()
        and isinstance(task.get("subject"), str)
        and task.get("status") in TASK_STATUSES
    ):
        return {key: task.get(key) for key in ("id", "subject", "activeForm", "status")}
    return None


def tasks(claude_home: Path, session_id: str) -> list[dict]:
    """Return Claude's task list of a session from <claude_home>/tasks/<session id>, in numeric id order; [] without the folder."""
    folder = claude_home / "tasks" / session_id
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    found = [
        task_of(folder / name)
        for name in names
        if not name.startswith(".") and name.endswith(".json")
    ]
    return sorted(
        (task for task in found if task is not None), key=lambda task: int(task["id"])
    )


def _main_input(tool_input: object) -> object:
    """Return the first non-empty string field of a tool call's input (its command, path or query), else the input."""
    if isinstance(tool_input, dict):
        for value in tool_input.values():
            if isinstance(value, str) and value.strip():
                return value
    return tool_input


class SubagentWatch:
    """The start, first prompt and open tool calls of a subagent transcript, fed one record at a time."""

    def __init__(self):
        self.since: str | None = None
        self.description: str | None = None
        self.open_tools: dict[str, dict] = {}
        self.latest: dict | None = None
        self.steps = 0
        self.updated: str | None = None

    def add(self, record: dict) -> None:
        """Take the start, the first prompt and the tool calls opened or closed by one record."""
        if self.since is None:
            self.since = record.get("timestamp")
        message = record.get("message")
        if not isinstance(message, dict) or record.get("isMeta"):
            return
        content = message.get("content")
        blocks = (
            [block for block in content if isinstance(block, dict)]
            if isinstance(content, list)
            else []
        )
        if record.get("type") == "user":
            text = user_text(content)
            if self.description is None and text is not None:
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                if lines and lines[0] == "---" and "---" in lines[1:]:
                    lines = lines[lines.index("---", 1) + 1 :]
                self.description = next(
                    (line[:DESCRIPTION_CHARS] for line in lines if line != "---"), ""
                )
            for block in blocks:
                if block.get("type") == "tool_result":
                    self.open_tools.pop(block.get("tool_use_id"), None)
        elif record.get("type") == "assistant":
            for block in blocks:
                if block.get("type") == "tool_use":
                    self.open_tools[block.get("id")] = {
                        "tool": block.get("name"),
                        "input": block.get("input"),
                        "ts": record.get("timestamp"),
                    }
                self.take_step(record.get("timestamp"), block)

    def take_step(self, ts: str | None, block: dict) -> None:
        """Count one tool call, text or thinking block of an assistant record and keep it as the newest step."""
        kind = block.get("type")
        if kind == "tool_use":
            text = f"{block.get('name') or '?'}: {one_line(_main_input(block.get('input')), STEP_CHARS)}"
            kind, text = "tool", text[:STEP_CHARS]
        elif kind in ("text", "thinking"):
            first = next(
                (
                    line
                    for line in str(block.get(kind) or "").splitlines()
                    if line.strip()
                ),
                "",
            )
            if not first:
                return
            text = one_line(first, STEP_CHARS)
        else:
            return
        self.latest, self.updated = {"ts": ts, "kind": kind, "text": text}, ts
        self.steps += 1

    def progress(self) -> dict:
        """Return the newest step, the steps so far and when the newest one was written."""
        return {"latest": self.latest, "steps": self.steps, "updated": self.updated}

    def item(self, agent_id: str) -> dict:
        """Return the subagent as the doing reply lists it; last_activity is its newest open tool call, or None."""
        last = activity(self.open_tools, None, None, False)
        return {
            "id": agent_id,
            "description": self.description,
            "last_activity": last if last["kind"] == "tool" else None,
            "since": self.since,
        }


def recent_subagents(
    subagents: list[tuple[str, Path, SubagentWatch]], now: float
) -> list[tuple[str, Path, SubagentWatch]]:
    """Return subagents written within SUBAGENT_SECONDS of now."""
    recent = []
    for agent_id, path, watch in subagents:
        try:
            written = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if now - written <= SUBAGENT_SECONDS:
            recent.append((agent_id, path, watch))
    return recent


def running_subagents(
    subagents: list[tuple[str, Path, SubagentWatch]],
    now: float,
    runner_ids: Iterable[str] = (),
    exclude_recent: Iterable[str] = (),
    metas: dict[str, dict] | None = None,
) -> list[dict]:
    """List reported or recent subagents with transcripts, ordered by start time."""
    reported = set(runner_ids)
    ignored = set(exclude_recent)
    recent = {
        agent_id
        for agent_id, _, _ in recent_subagents(subagents, now)
        if agent_id not in ignored
    }
    running = []
    for agent_id, _, watch in subagents:
        if agent_id not in recent and agent_id not in reported:
            continue
        item = watch.item(agent_id)
        if metas and agent_id in metas:
            meta = metas[agent_id]
            item["description"] = (
                meta.get("description")
                or item["description"]
                or meta.get("agentType")
                or agent_id
            )
            item["since"] = item["since"] or meta.get("started")
            if meta.get("last_activity"):
                item["last_activity"] = meta["last_activity"]
        running.append(item)
    return sorted(running, key=lambda sub: (sub["since"] or "", sub["id"]))


class TurnWatch:
    """When the model's current call began in a session's own transcript, fed one record at a time."""

    def __init__(self):
        self.call_start: str | None = None
        self.answered = True

    def add(self, record: dict) -> None:
        """Take one record: an assistant record answers the call, a prompt, tool result or api-request (re)starts it."""
        if record.get("usageOnly"):
            return
        if record.get("type") == "assistant" and isinstance(
            record.get("message"), dict
        ):
            self.answered = True
            return
        ts = record.get("timestamp")
        if not isinstance(ts, str) or not starts_call(record):
            return
        self.call_start, self.answered = ts, False


def starts_call(record: dict) -> bool:
    """Recognize prompts, tool results and main-thread requests, excluding compaction summaries."""
    if record.get("type") == "api-request":
        return record.get("querySource") in MAIN_THREADS
    message = record.get("message")
    if (
        record.get("type") != "user"
        or not isinstance(message, dict)
        or record.get("isMeta")
        or record.get("isCompactSummary")
    ):
        return False
    content = message.get("content")
    return user_text(content) is not None or any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in content
        if isinstance(content, list)
    )


def call_name(call: dict) -> str:
    """Return the name of a subagent-spawning call from its input fields, else the tool."""
    given = call["input"] if isinstance(call["input"], dict) else {}
    return (
        given.get("description")
        or given.get("subagent_type")
        or given.get("Role")
        or given.get("SubagentType")
        or call["tool"]
    )


def subagent_meta(path: Path) -> dict:
    """Return Claude's agent-<id>.meta.json beside a subagent transcript, or {} if it is missing or malformed."""
    return _json_object(path.with_name(path.stem + ".meta.json"))


def phase_activity(
    chat: ChatReader,
    turn: TurnWatch,
    subagents: list[tuple[str, Path, SubagentWatch]],
    status: str,
    status_since: str | None,
    now: float,
    retry: tuple[str | None, str | None] | None = None,
    waiting: tuple[str | None, str | None] | None = None,
    typing: bool = False,
    typing_since: str | None = None,
    preparing: tuple[str | None, str | None] | None = None,
    thinking_detail: str | None = None,
    runner_subagents: Iterable[str] = (),
    subagent_metas: dict[str, dict] | None = None,
) -> dict:
    """Select the highest-priority live phase and its start time."""
    base = {**chat.activity(status == "busy"), "names": []}
    if waiting is not None:
        tool, since = waiting
        return {
            **base,
            "phase": "waiting_input",
            "tool": tool,
            "since": since or base["since"],
        }
    if status == "waiting":
        return {
            **base,
            "phase": "waiting_input",
            "since": status_since or base["since"],
        }

    def phase(name, since=None, **details):
        return {
            **base,
            "phase": name,
            **details,
            "since": since or turn.call_start or base["since"],
        }

    if status != "idle" and retry is not None:
        return phase("retrying", retry[1], detail=retry[0])
    for key, call in reversed(chat.open_tools.items()):
        if call["tool"] not in AGENT_TOOLS:
            return {**base, **activity({key: call}, None, None, False)}
    if status != "idle" and preparing is not None:
        return phase("preparing", preparing[1], tool=preparing[0] or None)
    agent_calls = chat.open_tools
    names = [call_name(call) for call in agent_calls.values()]
    starts = [call["ts"] for call in agent_calls.values() if call["ts"]]
    runner_order = dict.fromkeys(runner_subagents)
    recent_ids = {agent_id for agent_id, _, _ in recent_subagents(subagents, now)}
    active_subs: list[tuple[str, dict, SubagentWatch]] = []
    seen_sub_ids: set[str] = set()
    for agent_id, path, watch in subagents:
        if agent_id not in recent_ids and agent_id not in runner_order:
            continue
        seen_sub_ids.add(agent_id)
        meta = (
            subagent_metas[agent_id]
            if subagent_metas and agent_id in subagent_metas
            else subagent_meta(path)
        )
        active_subs.append((agent_id, meta, watch))
    matched_call_ids = {
        meta["toolUseId"]
        for _, meta, _ in active_subs
        if meta.get("toolUseId") in agent_calls
    }
    unmatched = len(agent_calls) - len(matched_call_ids)
    for agent_id, meta, watch in active_subs:
        tool_use_id = meta.get("toolUseId")
        if tool_use_id in agent_calls:
            continue
        if tool_use_id is None and unmatched:
            unmatched -= 1
            continue
        names.append(
            meta.get("description")
            or meta.get("agentType")
            or watch.description
            or agent_id
        )
    if not agent_calls:
        for agent_id in runner_order:
            if agent_id not in seen_sub_ids:
                meta = subagent_metas.get(agent_id, {}) if subagent_metas else {}
                names.append(
                    meta.get("description") or meta.get("agentType") or agent_id
                )
    if names:
        return {
            **base,
            "phase": "subagents",
            "names": names,
            "since": min(starts, default=chat.last_ts),
        }
    if status != "idle" and typing:
        return phase("typing", typing_since)
    detail = thinking_detail.strip() if isinstance(thinking_detail, str) else None
    if status != "idle" and (not turn.answered or detail):
        result = phase("model")
        if detail:
            result["detail"] = detail
        return result
    return {**base, "phase": "idle"}
