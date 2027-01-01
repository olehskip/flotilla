"""Aggregate recorded board and MCP activity without exposing invocation payloads."""

import os
import re
import sqlite3
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from datetime import date, timedelta
from itertools import islice
from pathlib import Path
from typing import ClassVar

from flotilla.coordination.messages import epoch

TOOL_NAME = re.compile(r"[A-Za-z0-9_. -]{1,100}\Z")
_LOGFMT_PAIR = re.compile(
    r'(?:^|\s)([A-Za-z0-9_.-]+)=(?:"([^"\\]*(?:\\.[^"\\]*)*)"|(\S+))'
)
MEMORY_TOOLS = frozenset(
    {
        "delete_project",
        "get_architecture",
        "get_code_snippet",
        "get_file_outline",
        "index_repository",
        "index_status",
        "ingest_traces",
        "list_projects",
        "manage_adr",
        "query_graph",
        "search_code",
        "search_graph",
        "trace_path",
    }
)
_MEMORY = "codebase-memory-mcp"
_PLUGIN = "plugin_codebase-memory_codebase-memory-mcp"


def parse_mcp_tool(
    tool_name: object, tool_input: object = None
) -> tuple[str, str] | None:
    """Decode the supported driver spellings before validating both components."""
    if not isinstance(tool_name, str):
        return None
    name = tool_name.removeprefix("Run ")
    if name == "call_mcp_tool" and isinstance(tool_input, dict):
        server, tool = tool_input.get("ServerName"), tool_input.get("ToolName")
    elif name.startswith("mcp__") and "__" in name[5:]:
        server, tool = name[5:].split("__", 1)
    elif name.startswith(("mcp_flotilla_", f"mcp_{_MEMORY}_")):
        _, server, tool = name.split("_", 2)
    else:
        return None
    if all(
        isinstance(part, str) and TOOL_NAME.fullmatch(part) for part in (server, tool)
    ):
        return (_MEMORY if server == _PLUGIN else server), tool
    return None


def memory_tool(name: str) -> str | None:
    """Only allow known bare tools or explicitly namespaced memory tools."""
    if name in MEMORY_TOOLS:
        return name
    for prefix in (f"mcp__{_MEMORY}__", f"mcp__{_PLUGIN}__"):
        if name.startswith(prefix) and TOOL_NAME.fullmatch(tool := name[len(prefix) :]):
            return tool
    return None


def _parse_daemon_log_message(message: object) -> tuple[str, int | None, str] | None:
    if not isinstance(message, str):
        return None
    fields = {
        key: quoted if quoted is not None else bare
        for key, quoted, bare in (m.groups() for m in _LOGFMT_PAIR.finditer(message))
        if key in ("method", "tool", "status", "duration_ms")
    }
    if fields.get("method") != "tools/call" or not (
        tool := memory_tool(fields.get("tool", ""))
    ):
        return None
    try:
        duration = int(fields.get("duration_ms", "-1"))
    except ValueError:
        duration = -1
    return (
        tool,
        duration if duration >= 0 else None,
        "ok" if fields.get("status") == "ok" else "error",
    )


def _read_activity(path, read, empty):
    """Discard partial results on a missing or unreadable local journal."""
    try:
        if path.is_file():
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
                tables = db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
                return read(db, {name for (name,) in tables})
    except (OSError, sqlite3.Error):
        pass
    return empty()


def _daemon_calls(db, tables, recent=False):
    if "daemon_logs" in tables:
        # Count-only journals need neither timestamps nor an id column.
        stamp, order = ("ts", " ORDER BY ts DESC, id DESC") if recent else ("NULL", "")
        query = f"SELECT {stamp}, message FROM daemon_logs WHERE source = 'mcp.request'{order}"
        for ts, message in db.execute(query):
            if parsed := _parse_daemon_log_message(message):
                yield ts, *parsed


def memory_recent_calls(path: Path, *, limit: int = 20) -> list[dict]:
    def recent(db, tables):
        calls = _daemon_calls(db, tables, recent=True)
        return [
            {
                "server": _MEMORY,
                "tool": tool,
                "ts": ts if isinstance(ts, str) else None,
                "duration_ms": duration,
                "status": status,
                "source": "Local activity",
            }
            for ts, tool, duration, status in islice(calls, limit)
        ]

    return [] if limit <= 0 else _read_activity(path, recent, list)


def memory_tools(path: Path) -> Counter:
    def counts(db, tables):
        totals = Counter()
        if "agent_events" in tables:
            rows = db.execute("""
                SELECT payload ->> '$.tool', count(*) FROM agent_events
                WHERE json_valid(payload) AND payload ->> '$.phase' = 'start'
                GROUP BY payload ->> '$.tool'
            """)
            for name, count in rows:
                if isinstance(name, str) and (tool := memory_tool(name)):
                    totals[tool] += count
        totals.update(tool for _, tool, _, _ in _daemon_calls(db, tables))
        return totals

    return _read_activity(path, counts, Counter)


def mcp_call_sort_key(call: dict) -> tuple[bool, float]:
    ts = call.get("ts")
    if isinstance(ts, str) and ts:
        try:
            return True, epoch(ts)
        except (ValueError, TypeError, OverflowError):
            pass
    return False, float("-inf")


def memory_activity_path() -> Path:
    if configured := os.environ.get("CBM_CACHE_DIR"):
        return Path(configured) / "activity.db"
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache / _MEMORY / "activity.db"


def mcp_tools(rows: list[dict], external: Mapping) -> list[dict]:
    totals = Counter()
    for row in rows:
        if parsed := parse_mcp_tool(row.get("tool")):
            totals[(*parsed, "Transcript")] += row["calls"]
    totals.update(
        {(_MEMORY, name, "Local activity"): count for name, count in external.items()}
    )
    return [
        {"server": server, "tool": name, "source": source, "calls": count}
        for (server, name, source), count in totals.most_common()
    ]


class ActivityIndex:
    """Fold lifecycle counts once per event, retaining one counter per UTC day."""

    labels: ClassVar = {
        "session_new": "Sessions created",
        "session_error": "Turn errors",
        "session_compaction": "Compactions",
        "auto": "Auto-compactions",
        "reload": "Reloads",
        "run_track": "Runs registered",
        "ended": "Runs ended",
        "failed": "Runs failed",
        "stalled": "Runs stalled",
    }

    def __init__(self):
        """Start with no recorded activity."""
        self.by_day: dict[str, Counter] = {}

    def track(self, event: dict) -> None:
        """Count a lifecycle event on its observed or recorded UTC day."""
        kind = event["type"]
        match kind:
            case "session_new" | "run_track" | "session_compaction":
                pass
            case "session_error" if event.get("text"):
                pass
            case "reload" if event.get("step") == "ok":
                pass
            case "run_state" if event.get("state") in ("ended", "failed", "stalled"):
                kind = event["state"]
            case _:
                return
        from flotilla.usage.stats import utc_day

        observed = event.get("observed_ts") if kind == "session_compaction" else None
        day = utc_day(observed or event["ts"])
        counts = self.by_day.setdefault(day, Counter())
        counts[kind] += 1
        if kind == "session_compaction":
            counts["auto"] += bool(event["auto"])

    def rows(self, today: date, days: int) -> list[dict]:
        """Sum recorded counts from the selected UTC day onwards."""
        since = (today - timedelta(days=days - 1)).isoformat()
        counts = Counter()
        for day, daily in self.by_day.items():
            if day >= since:
                counts.update(daily)
        return [
            {"name": label, "count": counts[key]} for key, label in self.labels.items()
        ]


def activity(events: list[dict], today: date, days: int) -> list[dict]:
    """Count lifecycle events in the selected UTC period."""
    index = ActivityIndex()
    for event in events:
        index.track(event)
    return index.rows(today, days)
