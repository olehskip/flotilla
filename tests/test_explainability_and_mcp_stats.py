"""Tests for specs/explainability-and-mcp-stats.md (D1-D13).

Covers Codebase Memory daemon_logs & Antigravity MCP stats, ChatReader MCP metadata,
runner_config event log folding & reporting, config-change auto-reload triggers and loop
protection, structured per-session explainability APIs (auto_reload_status,
auto_hibernate_status, mcp_activity), frontend pure helpers, and Hypothesis properties.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from conftest import REPO
from ctl_fixtures import events_of, post, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events
from node_runner import run_node_eval
from test_auto_reload import (
    W1,
    W2,
    A,
    B,
    C,
    D,
    _FakeRunnerSocket,
    _fake_link,
    _make_server,
    _session_new,
    _session_state,
    _setup_eligible_server,
    _stale_events,
    _ts,
    _wait_until,
)
from test_rtk_settings import TS_NODE_HARNESS
from test_starred import AUTH, add_session as starred_add_session, cards_by_name, make_starred_app

from flotilla.usage import activity_stats
from flotilla.lifecycle import auto_hibernate, auto_reload, codebase_memory
from flotilla import control, log
from flotilla.infra import rtk
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers.base import Driver, SessionConfig
from flotilla.log import NAME_FIELDS, EventLog, empty_board, fold, resolve_renames
from flotilla.coordination.messages import epoch
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink
from flotilla.lifecycle.transcripts import SessionTranscripts
from flotilla.usage.usage import UsageCounter

FRONTEND = REPO / "frontend"


def _has_node_ts() -> bool:
    if shutil.which("node") is None:
        return False
    if (FRONTEND / "node_modules" / "typescript").exists():
        return True
    for entry in os.environ.get("NODE_PATH", "").split(os.pathsep):
        if entry and (Path(entry) / "typescript").exists():
            return True
    return False


needs_node = pytest.mark.skipif(not _has_node_ts(), reason="node or frontend typescript missing")

T0 = "2026-12-25T10:00:00.000Z"


def _run_ts_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + TS_NODE_HARNESS
        + "\nreturn (async () => {\n"
        + body
        + "\n})();\n"
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"node produced no output:\nSTDERR:\n{proc.stderr}"
    return json.loads(lines[-1])


def _create_daemon_logs_db(path: Path, rows: list[tuple]) -> Path:
    """Create a scratch SQLite activity.db with the real daemon_logs schema."""
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            """
            CREATE TABLE daemon_logs (
                id INTEGER PRIMARY KEY,
                ts TEXT,
                level TEXT,
                source TEXT,
                message TEXT,
                event_key TEXT,
                project TEXT,
                origin TEXT
            )
            """
        )
        db.executemany(
            "INSERT INTO daemon_logs (id, ts, level, source, message, event_key, project, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        db.commit()
    return path


def _add_agent_events_table(path: Path, payloads: list[str]) -> Path:
    """Add an agent_events table to a scratch SQLite activity.db."""
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS agent_events (payload TEXT)")
        db.executemany("INSERT INTO agent_events (payload) VALUES (?)", [(p,) for p in payloads])
        db.commit()
    return path


def _current_events(
    name: str = "w1",
    sid: str = W1,
    conv_id: str = "conv-1",
    driver: str = "claude",
    board_auto_reload: bool = True,
    live_config: dict | None = None,
) -> list[dict]:
    """Return baseline events for a current-code, running, idle SDK session with optional live runner_config."""
    events = [
        {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
        _session_new(name=name, sid=sid, conv_id=conv_id, driver=driver, sec=1),
        _session_state(name=name, conv_id=conv_id, running=True, status="idle", sec=2),
        {"type": "runner_revision", "session": sid, "commit": B, "code_commit": B, "ts": _ts(3)},
        {"type": "setting", "key": "auto_reload", "value": board_auto_reload, "ts": _ts(4)},
    ]
    if live_config is not None:
        events.append({"type": "runner_config", "session": sid, "ts": _ts(5), **live_config})
    return events


def _tool_result(ts: str, tool_use_id: str, *, is_error: bool = False) -> dict:
    """Build a Claude-format user record carrying a tool_result with optional is_error."""
    return {
        "type": "user",
        "timestamp": ts,
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": "err" if is_error else "ok",
                    "is_error": is_error,
                }
            ],
        },
    }


def _board_link(idle_since: float, **kwargs) -> SimpleNamespace:
    """Extend _fake_link with RunnerLink attributes read by Server.board(), doing(), and starred."""
    link = _fake_link(idle_since, **kwargs)
    for k, v in (
        ("context", None),
        ("detail", None),
        ("model", None),
        ("effort", None),
        ("add_dirs", None),
        ("movable_tools", []),
        ("hibernate_safe", True),
        ("input_queue", []),
        ("last_error", None),
        ("rate_limits", {}),
        ("compact_context", None),
        ("stop_for_compact", False),
        ("native_auto_compact", None),
        ("capabilities", None),
    ):
        if not hasattr(link, k):
            setattr(link, k, v)
    return link


class _StubDriver(Driver):
    """Minimal Driver subclass for Runner unit tests."""

    name = "stub"
    launch: dict | None = None

    @classmethod
    def chat_source(cls, claude_home, session_id, state=None):
        return None

    async def start(self, config):
        pass

    async def resume(self, session_ref):
        pass

    async def send(self, text, images):
        pass

    async def peer(self, text, meta):
        pass

    async def interrupt(self):
        pass

    async def stop(self):
        pass

    async def stop_for_reload(self, interrupt: bool):
        pass

    async def set_model(self, model):
        pass

    async def answer(self, question_id, answers):
        pass

    def open_questions(self):
        return []

    async def subagent_send(self, agent_id, text, send_id):
        return "hook"

    async def stop_subagent(self, agent_id):
        pass


# =============================================================================
# D1: activity_stats.memory_tools and memory_recent_calls
# =============================================================================


def test_d1_memory_tools_daemon_logs_parsing_filtering_and_normalization(tmp_path):
    """D1: memory_tools counts source='mcp.request' method=tools/call rows (ok and error), normalizes prefixes, and ignores other methods/sources/tools/malformed lines."""
    db_path = _create_daemon_logs_db(
        tmp_path / "activity.db",
        [
            (1, "2026-12-25T10:00:01.000Z", "info", "mcp.request", "level=info msg=mcp.request protocol=jsonrpc method=tools/call tool=search_code status=ok duration_ms=77", "k1", "proj", "mcp"),
            (2, "2026-12-25T10:00:02.000Z", "error", "mcp.request", "method=tools/call tool=search_code status=error duration_ms=12", "k2", "proj", "mcp"),
            (3, "2026-12-25T10:00:03.000Z", "info", "mcp.request", "method=tools/call tool=mcp__codebase-memory-mcp__search_graph status=ok duration_ms=55", "k3", "proj", "mcp"),
            (4, "2026-12-25T10:00:04.000Z", "info", "mcp.request", "method=tools/call tool=mcp__plugin_codebase-memory_codebase-memory-mcp__trace_path status=ok duration_ms=9", "k4", "proj", "mcp"),
            # Ignored methods
            (5, "2026-12-25T10:00:05.000Z", "info", "mcp.request", "method=tools/list status=ok duration_ms=1", "k5", "proj", "mcp"),
            (6, "2026-12-25T10:00:06.000Z", "info", "mcp.request", "method=initialize status=ok duration_ms=1", "k6", "proj", "mcp"),
            (7, "2026-12-25T10:00:07.000Z", "info", "mcp.request", "method=prompts/list status=ok duration_ms=1", "k7", "proj", "mcp"),
            (8, "2026-12-25T10:00:08.000Z", "info", "mcp.request", "method=server/discover status=ok duration_ms=1", "k8", "proj", "mcp"),
            # Ignored sources
            (9, "2026-12-25T10:00:09.000Z", "info", "index.worker", "method=tools/call tool=search_code status=ok duration_ms=5", "k9", "proj", "mcp"),
            (10, "2026-12-25T10:00:10.000Z", "info", "watcher.changed", "method=tools/call tool=list_projects status=ok duration_ms=5", "k10", "proj", "mcp"),
            # Unknown tool name
            (11, "2026-12-25T10:00:11.000Z", "info", "mcp.request", "method=tools/call tool=Read status=ok duration_ms=3", "k11", "proj", "mcp"),
            (12, "2026-12-25T10:00:12.000Z", "info", "mcp.request", "method=tools/call tool=unknown_tool status=ok duration_ms=3", "k12", "proj", "mcp"),
            # Malformed messages
            (13, "2026-12-25T10:00:13.000Z", "info", "mcp.request", "not valid logfmt at all", "k13", "proj", "mcp"),
            (14, "2026-12-25T10:00:14.000Z", "info", "mcp.request", "", "k14", "proj", "mcp"),
            (15, "2026-12-25T10:00:15.000Z", "info", "mcp.request", None, "k15", "proj", "mcp"),
        ],
    )
    assert activity_stats.memory_tools(db_path) == Counter(
        {
            "search_code": 2,
            "search_graph": 1,
            "trace_path": 1,
        }
    )


def test_d1_memory_tools_sums_daemon_logs_and_agent_events_and_handles_table_variants(tmp_path):
    """D1: memory_tools sums daemon_logs and agent_events (phase='start') when both exist, and works with only one table or empty tables."""
    # Both tables present
    both_path = _create_daemon_logs_db(
        tmp_path / "both.db",
        [
            (1, "2026-12-25T10:00:01.000Z", "info", "mcp.request", "method=tools/call tool=search_graph status=ok duration_ms=10", "k1", "p", "mcp"),
            (2, "2026-12-25T10:00:02.000Z", "info", "mcp.request", "method=tools/call tool=list_projects status=ok duration_ms=4", "k2", "p", "mcp"),
        ],
    )
    _add_agent_events_table(
        both_path,
        [
            json.dumps({"tool": "search_graph", "phase": "start"}),
            json.dumps({"tool": "mcp__codebase-memory-mcp__search_graph", "phase": "start"}),
            json.dumps({"tool": "search_graph", "phase": "end"}),
            json.dumps({"tool": "get_architecture", "phase": "start"}),
            json.dumps({"tool": "Read", "phase": "start"}),
            "malformed",
        ],
    )
    assert activity_stats.memory_tools(both_path) == Counter(
        {
            "search_graph": 3,
            "list_projects": 1,
            "get_architecture": 1,
        }
    )

    # agent_events only
    agent_only = _add_agent_events_table(
        tmp_path / "agent_only.db",
        [json.dumps({"tool": "index_status", "phase": "start"})],
    )
    assert activity_stats.memory_tools(agent_only) == Counter({"index_status": 1})
    assert activity_stats.memory_recent_calls(agent_only) == []

    # Empty daemon_logs table
    empty_path = _create_daemon_logs_db(tmp_path / "empty.db", [])
    assert activity_stats.memory_tools(empty_path) == Counter()
    assert activity_stats.memory_recent_calls(empty_path) == []


def test_d1_memory_tools_and_recent_calls_error_handling_never_creates_file(tmp_path):
    """D1: missing file, directory, PermissionError, and corrupt SQLite return empty results without creating files."""
    missing = tmp_path / "missing.db"
    assert activity_stats.memory_tools(missing) == Counter()
    assert activity_stats.memory_recent_calls(missing) == []
    assert not missing.exists()

    directory = tmp_path / "adir"
    directory.mkdir()
    assert activity_stats.memory_tools(directory) == Counter()
    assert activity_stats.memory_recent_calls(directory) == []

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"definitely not a sqlite database")
    assert activity_stats.memory_tools(corrupt) == Counter()
    assert activity_stats.memory_recent_calls(corrupt) == []

    denied = Mock()
    denied.is_file.side_effect = PermissionError("denied")
    assert activity_stats.memory_tools(denied) == Counter()
    assert activity_stats.memory_recent_calls(denied) == []


def test_d1_memory_recent_calls_ordering_shape_status_duration_limit_and_privacy(tmp_path):
    """D1: memory_recent_calls orders newest ts then id desc, normalizes tool/status/duration_ms, strips payloads, and honors limit."""
    db_path = _create_daemon_logs_db(
        tmp_path / "recent.db",
        [
            # Same timestamp tie-break by id desc (id=3 before id=2)
            (1, "2026-12-25T10:00:01.000Z", "info", "mcp.request", "method=tools/call tool=list_projects status=ok duration_ms=15 args=secret_payload", "k1", "p", "mcp"),
            (2, "2026-12-25T10:00:05.000Z", "error", "mcp.request", "method=tools/call tool=mcp__codebase-memory-mcp__search_code status=error duration_ms=bad", "k2", "p", "mcp"),
            (3, "2026-12-25T10:00:05.000Z", "warn", "mcp.request", "method=tools/call tool=mcp__plugin_codebase-memory_codebase-memory-mcp__search_graph status=timeout", "k3", "p", "mcp"),
            (4, "2026-12-25T10:00:09.000Z", "info", "mcp.request", "method=tools/call tool=trace_path status=ok duration_ms=77", "k4", "p", "mcp"),
            # Ignored rows
            (5, "2026-12-25T10:00:10.000Z", "info", "mcp.request", "method=tools/list status=ok duration_ms=1", "k5", "p", "mcp"),
            (6, "2026-12-25T10:00:11.000Z", "info", "index.worker", "method=tools/call tool=search_code status=ok duration_ms=1", "k6", "p", "mcp"),
            (7, "2026-12-25T10:00:12.000Z", "info", "mcp.request", "method=tools/call tool=Read status=ok duration_ms=1", "k7", "p", "mcp"),
        ],
    )

    all_calls = activity_stats.memory_recent_calls(db_path, limit=20)
    assert all_calls == [
        {
            "server": "codebase-memory-mcp",
            "tool": "trace_path",
            "ts": "2026-12-25T10:00:09.000Z",
            "duration_ms": 77,
            "status": "ok",
            "source": "Local activity",
        },
        {
            "server": "codebase-memory-mcp",
            "tool": "search_graph",
            "ts": "2026-12-25T10:00:05.000Z",
            "duration_ms": None,
            "status": "error",
            "source": "Local activity",
        },
        {
            "server": "codebase-memory-mcp",
            "tool": "search_code",
            "ts": "2026-12-25T10:00:05.000Z",
            "duration_ms": None,
            "status": "error",
            "source": "Local activity",
        },
        {
            "server": "codebase-memory-mcp",
            "tool": "list_projects",
            "ts": "2026-12-25T10:00:01.000Z",
            "duration_ms": 15,
            "status": "ok",
            "source": "Local activity",
        },
    ]
    assert "secret_payload" not in json.dumps(all_calls)

    assert len(activity_stats.memory_recent_calls(db_path, limit=2)) == 2
    assert [c["tool"] for c in activity_stats.memory_recent_calls(db_path, limit=2)] == ["trace_path", "search_graph"]
    assert activity_stats.memory_recent_calls(db_path, limit=0) == []
    assert activity_stats.memory_recent_calls(db_path, limit=-3) == []


# =============================================================================
# D2: activity_stats.parse_mcp_tool
# =============================================================================


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected"),
    [
        ("mcp__flotilla__peers", None, ("flotilla", "peers")),
        ("Run mcp__flotilla__peers", None, ("flotilla", "peers")),
        (
            "mcp__plugin_codebase-memory_codebase-memory-mcp__search_graph",
            None,
            ("codebase-memory-mcp", "search_graph"),
        ),
        ("mcp_flotilla_inbox", None, ("flotilla", "inbox")),
        ("Run mcp_flotilla_inbox", None, ("flotilla", "inbox")),
        ("mcp_codebase-memory-mcp_list_projects", None, ("codebase-memory-mcp", "list_projects")),
        ("Run mcp_codebase-memory-mcp_list_projects", None, ("codebase-memory-mcp", "list_projects")),
        (
            "Run call_mcp_tool",
            {"ServerName": "codebase-memory-mcp", "ToolName": "list_projects", "Arguments": {}},
            ("codebase-memory-mcp", "list_projects"),
        ),
        (
            "call_mcp_tool",
            {"ServerName": "flotilla", "ToolName": "peers", "Arguments": {}},
            ("flotilla", "peers"),
        ),
        (
            "Run call_mcp_tool",
            {"ServerName": "plugin_codebase-memory_codebase-memory-mcp", "ToolName": "search_code"},
            ("codebase-memory-mcp", "search_code"),
        ),
        # Invalid call_mcp_tool inputs -> None
        ("Run call_mcp_tool", None, None),
        ("call_mcp_tool", "not-a-dict", None),
        ("call_mcp_tool", [], None),
        ("call_mcp_tool", {}, None),
        ("Run call_mcp_tool", {"ServerName": "", "ToolName": "peers"}, None),
        ("Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": ""}, None),
        ("Run call_mcp_tool", {"ServerName": 123, "ToolName": "peers"}, None),
        ("Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": None}, None),
        ("Run call_mcp_tool", {"ServerName": "bad/server", "ToolName": "peers"}, None),
        ("Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": "bad/tool"}, None),
        ("Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": "x" * 101}, None),
        # Non-MCP tools -> None
        ("Bash", None, None),
        ("Read", None, None),
        ("Edit", None, None),
        (None, None, None),
        ("", None, None),
        (123, None, None),
        ("mcp__onlyserver", None, None),
    ],
)
def test_d2_parse_mcp_tool_cases(tool_name, tool_input, expected):
    """D2: parse_mcp_tool normalizes Claude, Antigravity call_mcp_tool, and legacy mcp_ formats and rejects invalid/non-MCP names."""
    assert activity_stats.parse_mcp_tool(tool_name, tool_input) == expected


# =============================================================================
# D3: UsageCounter normalization & GET /api/stats + /api/sessions/{name}/usage
# =============================================================================


def test_d3_usage_counter_normalizes_call_mcp_tool_and_preserves_invalid():
    """D3: UsageCounter records valid call_mcp_tool / Run call_mcp_tool under mcp__<server>__<tool> across tools, open_tools, calls, and slowest; invalid keeps raw name."""
    counter = UsageCounter()
    recs = [
        user_prompt(T0, "search"),
        assistant(
            at(T0, 1),
            "m1",
            [
                tool_use(
                    "t1",
                    "Run call_mcp_tool",
                    {"ServerName": "plugin_codebase-memory_codebase-memory-mcp", "ToolName": "search_graph", "Arguments": {}},
                ),
                tool_use(
                    "t2",
                    "call_mcp_tool",
                    {"ServerName": "flotilla", "ToolName": "peers", "Arguments": {}},
                ),
                tool_use("t3", "Run call_mcp_tool", {"ServerName": "", "ToolName": "broken"}),
            ],
            usage(10, 5, 0, 0),
        ),
        tool_result(at(T0, 4), "t1"),
        tool_result(at(T0, 6), "t2"),
        tool_result(at(T0, 7), "t3"),
    ]
    for r in recs:
        counter.add(r)

    res = counter.result()
    assert set(res["tools"]) == {
        "mcp__codebase-memory-mcp__search_graph",
        "mcp__flotilla__peers",
        "Run call_mcp_tool",
    }
    assert res["tools"]["mcp__codebase-memory-mcp__search_graph"]["calls"] == 1
    assert res["tools"]["mcp__flotilla__peers"]["calls"] == 1
    assert res["tools"]["Run call_mcp_tool"]["calls"] == 1
    slowest_names = [s["tool"] for s in res["slowest"]]
    assert "mcp__codebase-memory-mcp__search_graph" in slowest_names
    assert "mcp__flotilla__peers" in slowest_names

    # Open tool before tool_result uses normalized name too.
    open_counter = UsageCounter()
    open_counter.add(
        assistant(
            at(T0, 1),
            "m-open",
            [tool_use("t-open", "Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": "inbox"})],
            usage(1, 1, 0, 0),
        )
    )
    assert open_counter.open_tools["t-open"][0] == "mcp__flotilla__inbox"


def test_d3_antigravity_call_mcp_tool_in_usage_and_stats_endpoints(inproc, tmp_path, monkeypatch):
    """D3: Antigravity Run call_mcp_tool calls appear normalized in /api/sessions/{name}/usage, /api/stats, and /api/stats?driver=antigravity."""
    monkeypatch.setenv("CBM_CACHE_DIR", str(tmp_path))
    today = time.strftime("%Y-%m-%d", time.gmtime())
    t_base = f"{today}T09:00:00.000Z"

    seed_events(
        inproc,
        [
            _session_new("agy1", "id-agy1", conv_id="conv-agy1", driver="antigravity", sec=1),
            _session_state("agy1", conv_id="conv-agy1", running=True, status="idle", sec=2),
            _session_new("cl1", "id-cl1", conv_id="conv-cl1", driver="claude", sec=3),
            _session_state("cl1", conv_id="conv-cl1", running=True, status="idle", sec=4),
        ],
    )
    agy_dir = inproc.state / "antigravity"
    agy_dir.mkdir(parents=True, exist_ok=True)
    agy_recs = [
        user_prompt(t_base, "use mcp"),
        assistant(
            at(t_base, 1),
            "ma1",
            [
                tool_use("a1", "Run call_mcp_tool", {"ServerName": "codebase-memory-mcp", "ToolName": "list_projects", "Arguments": {}}),
                tool_use("a2", "Run call_mcp_tool", {"ServerName": "codebase-memory-mcp", "ToolName": "list_projects", "Arguments": {}}),
                tool_use("a3", "Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": "peers", "Arguments": {}}),
            ],
            usage(10, 5, 0, 0),
        ),
        tool_result(at(t_base, 2), "a1"),
        tool_result(at(t_base, 3), "a2"),
        tool_result(at(t_base, 4), "a3"),
    ]
    (agy_dir / "conv-agy1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in agy_recs))

    cl_path = inproc.claude_home / "projects" / "x" / "conv-cl1.jsonl"
    cl_recs = [
        user_prompt(t_base, "check inbox"),
        assistant(
            at(t_base, 1),
            "mc1",
            [tool_use("c1", "mcp__flotilla__inbox", {})],
            usage(10, 5, 0, 0),
        ),
        tool_result(at(t_base, 2), "c1"),
    ]
    cl_path.write_text("".join(json.dumps(r) + "\n" for r in cl_recs))

    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))

    usage_resp = inproc.get_json("/api/sessions/agy1/usage")
    assert usage_resp["total"]["tools"]["mcp__codebase-memory-mcp__list_projects"]["calls"] == 2
    assert usage_resp["total"]["tools"]["mcp__flotilla__peers"]["calls"] == 1

    all_stats = inproc.get_json("/api/stats")
    assert all_stats["mcp_tools"] == [
        {"server": "codebase-memory-mcp", "tool": "list_projects", "source": "Transcript", "calls": 2},
        {"server": "flotilla", "tool": "peers", "source": "Transcript", "calls": 1},
        {"server": "flotilla", "tool": "inbox", "source": "Transcript", "calls": 1},
    ]

    agy_stats = inproc.get_json("/api/stats?driver=antigravity")
    assert agy_stats["mcp_tools"] == [
        {"server": "codebase-memory-mcp", "tool": "list_projects", "source": "Transcript", "calls": 2},
        {"server": "flotilla", "tool": "peers", "source": "Transcript", "calls": 1},
    ]


# =============================================================================
# D4: ChatReader MCP metadata & GET /api/stats mcp_recent
# =============================================================================


def test_d4_chat_reader_mcp_metadata_counts_calls_and_results():
    """D4: ChatReader attaches item['mcp'] on MCP tools only, keeps raw tool name, tracks mcp_counts and mcp_calls through ok/error/missing-id/clamped-duration results."""
    reader = ChatReader()
    reader.add(
        assistant(
            "2026-12-25T10:00:01.000Z",
            "m1",
            [
                tool_use("tu-bash", "Bash", {"command": "echo hi"}),
                tool_use("tu-ok", "Run call_mcp_tool", {"ServerName": "codebase-memory-mcp", "ToolName": "search_graph", "Arguments": {"q": "x"}}),
                tool_use("tu-err", "mcp__flotilla__peers", {}),
                # Missing string id -> still tracked as running
                {"type": "tool_use", "name": "mcp__plugin_codebase-memory_codebase-memory-mcp__trace_path", "input": {}},
                # Clamp negative duration to 0
                tool_use("tu-neg", "mcp__flotilla__inbox", {}),
                # Unparseable result ts -> duration_ms None
                tool_use("tu-badts", "mcp__flotilla__runs", {}),
            ],
            usage(1, 1, 0, 0),
        )
    )

    tool_items = [i for i in reader.items if i["kind"] == "tool"]
    by_tool = [(i["tool"], i.get("mcp"), "mcp" in i) for i in tool_items]
    assert by_tool == [
        ("Bash", None, False),
        ("Run call_mcp_tool", {"server": "codebase-memory-mcp", "tool": "search_graph"}, True),
        ("mcp__flotilla__peers", {"server": "flotilla", "tool": "peers"}, True),
        ("mcp__plugin_codebase-memory_codebase-memory-mcp__trace_path", {"server": "codebase-memory-mcp", "tool": "trace_path"}, True),
        ("mcp__flotilla__inbox", {"server": "flotilla", "tool": "inbox"}, True),
        ("mcp__flotilla__runs", {"server": "flotilla", "tool": "runs"}, True),
    ]
    assert reader.mcp_counts == Counter({"codebase-memory-mcp": 2, "flotilla": 3})
    assert all(c["status"] == "running" and c["duration_ms"] is None for c in reader.mcp_calls)

    reader.add(_tool_result("2026-12-25T10:00:01.250Z", "tu-ok", is_error=False))
    reader.add(_tool_result("2026-12-25T10:00:02.500Z", "tu-err", is_error=True))
    reader.add(_tool_result("2026-12-25T09:59:59.000Z", "tu-neg", is_error=False))
    reader.add(_tool_result("not-a-timestamp", "tu-badts", is_error=False))

    assert reader.mcp_calls == [
        {"server": "codebase-memory-mcp", "tool": "search_graph", "ts": "2026-12-25T10:00:01.000Z", "duration_ms": 250, "status": "ok"},
        {"server": "flotilla", "tool": "peers", "ts": "2026-12-25T10:00:01.000Z", "duration_ms": 1500, "status": "error"},
        {"server": "codebase-memory-mcp", "tool": "trace_path", "ts": "2026-12-25T10:00:01.000Z", "duration_ms": None, "status": "running"},
        {"server": "flotilla", "tool": "inbox", "ts": "2026-12-25T10:00:01.000Z", "duration_ms": 0, "status": "ok"},
        {"server": "flotilla", "tool": "runs", "ts": "2026-12-25T10:00:01.000Z", "duration_ms": None, "status": "ok"},
    ]


def test_d4_stats_mcp_recent_merges_local_and_transcripts_and_filters_by_driver(inproc, tmp_path, monkeypatch):
    """D4: GET /api/stats mcp_recent merges Local activity and main+subagent transcripts sorted desc (capped at 20, bad/None ts last), and ?driver= omits Local activity and other drivers."""
    monkeypatch.setenv("CBM_CACHE_DIR", str(tmp_path))
    _create_daemon_logs_db(
        tmp_path / "activity.db",
        [
            (1, "2026-12-25T10:00:30.000Z", "info", "mcp.request", "method=tools/call tool=search_code status=ok duration_ms=42", "k1", "p", "mcp"),
            (2, "2026-12-25T10:00:10.000Z", "error", "mcp.request", "method=tools/call tool=trace_path status=error duration_ms=11", "k2", "p", "mcp"),
        ],
    )

    seed_events(
        inproc,
        [
            _session_new("cl1", "id-cl1", conv_id="conv-cl1", driver="claude", sec=1),
            _session_state("cl1", conv_id="conv-cl1", running=True, status="idle", sec=2),
            _session_new("agy1", "id-agy1", conv_id="conv-agy1", driver="antigravity", sec=3),
            _session_state("agy1", conv_id="conv-agy1", running=True, status="idle", sec=4),
        ],
    )

    # Claude main transcript + subagent transcript
    cl_main = inproc.claude_home / "projects" / "x" / "conv-cl1.jsonl"
    cl_main_recs = [
        assistant("2026-12-25T10:00:25.000Z", "cm1", [tool_use("c1", "mcp__flotilla__peers", {})], usage(1, 1, 0, 0)),
        tool_result("2026-12-25T10:00:25.100Z", "c1"),
        # Record with None timestamp -> should sort last
        assistant(None, "cm2", [tool_use("c2", "mcp__flotilla__runs", {})], usage(1, 1, 0, 0)),
    ]
    cl_main.write_text("".join(json.dumps(r) + "\n" for r in cl_main_recs))

    cl_sub = inproc.claude_home / "projects" / "x" / "conv-cl1" / "subagents" / "agent-sub1.jsonl"
    cl_sub.parent.mkdir(parents=True, exist_ok=True)
    cl_sub_recs = [
        {**assistant("2026-12-25T10:00:20.000Z", "cs1", [tool_use("s1", "mcp__flotilla__inbox", {})], usage(1, 1, 0, 0)), "isSidechain": True, "agentId": "sub1"},
        {**tool_result("2026-12-25T10:00:20.050Z", "s1"), "isSidechain": True, "agentId": "sub1"},
    ]
    cl_sub.write_text("".join(json.dumps(r) + "\n" for r in cl_sub_recs))

    # Antigravity transcript
    agy_dir = inproc.state / "antigravity"
    agy_dir.mkdir(parents=True, exist_ok=True)
    agy_recs = [
        assistant(
            "2026-12-25T10:00:35.000Z",
            "am1",
            [tool_use("a1", "Run call_mcp_tool", {"ServerName": "codebase-memory-mcp", "ToolName": "search_graph", "Arguments": {}})],
            usage(1, 1, 0, 0),
        ),
        tool_result("2026-12-25T10:00:35.080Z", "a1"),
    ]
    (agy_dir / "conv-agy1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in agy_recs))

    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))

    all_recent = inproc.get_json("/api/stats")["mcp_recent"]
    assert all_recent == [
        {"server": "codebase-memory-mcp", "tool": "search_graph", "ts": "2026-12-25T10:00:35.000Z", "duration_ms": 80, "status": "ok", "source": "Transcript", "session": "agy1"},
        {"server": "codebase-memory-mcp", "tool": "search_code", "ts": "2026-12-25T10:00:30.000Z", "duration_ms": 42, "status": "ok", "source": "Local activity", "session": None},
        {"server": "flotilla", "tool": "peers", "ts": "2026-12-25T10:00:25.000Z", "duration_ms": 100, "status": "ok", "source": "Transcript", "session": "cl1"},
        {"server": "flotilla", "tool": "inbox", "ts": "2026-12-25T10:00:20.000Z", "duration_ms": 50, "status": "ok", "source": "Transcript", "session": "cl1"},
        {"server": "codebase-memory-mcp", "tool": "trace_path", "ts": "2026-12-25T10:00:10.000Z", "duration_ms": 11, "status": "error", "source": "Local activity", "session": None},
        {"server": "flotilla", "tool": "runs", "ts": None, "duration_ms": None, "status": "running", "source": "Transcript", "session": "cl1"},
    ]

    agy_recent = inproc.get_json("/api/stats?driver=antigravity")["mcp_recent"]
    assert agy_recent == [
        {"server": "codebase-memory-mcp", "tool": "search_graph", "ts": "2026-12-25T10:00:35.000Z", "duration_ms": 80, "status": "ok", "source": "Transcript", "session": "agy1"},
    ]

    cl_recent = inproc.get_json("/api/stats?driver=claude")["mcp_recent"]
    assert [(r["session"], r["tool"], r["source"]) for r in cl_recent] == [
        ("cl1", "peers", "Transcript"),
        ("cl1", "inbox", "Transcript"),
        ("cl1", "runs", "Transcript"),
    ]


def test_d4_stats_mcp_recent_caps_at_20_entries(inproc, tmp_path, monkeypatch):
    """D4: GET /api/stats mcp_recent returns at most 20 newest entries."""
    monkeypatch.setenv("CBM_CACHE_DIR", str(tmp_path))
    rows = [
        (i, f"2026-12-25T10:00:{i:02d}.000Z", "info", "mcp.request", "method=tools/call tool=search_code status=ok duration_ms=5", f"k{i}", "p", "mcp")
        for i in range(1, 26)
    ]
    _create_daemon_logs_db(tmp_path / "activity.db", rows)
    inproc.start_server()
    recent = inproc.get_json("/api/stats")["mcp_recent"]
    assert len(recent) == 20
    assert recent[0]["ts"] == "2026-12-25T10:00:25.000Z"
    assert recent[-1]["ts"] == "2026-12-25T10:00:06.000Z"


# =============================================================================
# D5: runner_config event fold, cleanup, replay, and /api/board omission
# =============================================================================


def test_d5_runner_config_fold_cleanup_rename_replay_and_board_omission(tmp_path, inproc):
    """D5: runner_config folds into board['runner_configs'], clears on runner_starting/forget/duplicate session_new, survives rename, replays identically, and is omitted from GET /api/board."""
    assert NAME_FIELDS.get("runner_config") == ()
    assert empty_board()["runner_configs"] == {}

    cfg_ev = {
        "type": "runner_config",
        "session": W1,
        "role": "worker",
        "codebase_memory": True,
        "rtk_filter": False,
        "mcp_servers": ["flotilla", "codebase-memory-mcp"],
        "ts": _ts(2),
    }
    events = [
        _session_new("w1", W1, sec=1),
        cfg_ev,
        {"type": "session_rename", "old": "w1", "new": "w1_new", "ts": _ts(3)},
    ]
    board = fold([dict(e) for e in events])
    assert board["runner_configs"][W1] == {
        "role": "worker",
        "codebase_memory": True,
        "rtk_filter": False,
        "mcp_servers": ["flotilla", "codebase-memory-mcp"],
    }

    # runner_starting pops sid
    after_start = fold([*events, {"type": "runner_starting", "session": W1, "ts": _ts(4)}])
    assert W1 not in after_start["runner_configs"]

    # session_forget pops sid
    after_forget = fold([*events, {"type": "session_forget", "name": "w1_new", "ts": _ts(4)}])
    assert W1 not in after_forget["runner_configs"]

    # duplicate session_new replacing the same name pops old sid
    after_dup = fold([_session_new("w1", W1, sec=1), cfg_ev, _session_new("w1", W2, sec=4)])
    assert W1 not in after_dup["runner_configs"]

    # SQLite EventLog replay produces identical runner_configs
    db = tmp_path / "flotilla.db"
    live = EventLog(db)
    for ev in events:
        live.append(dict(ev))
    assert EventLog(db).board["runner_configs"] == live.board["runner_configs"]

    # GET /api/board omits top-level runner_configs
    seed_events(inproc, events)
    inproc.start_server()
    assert "runner_configs" not in inproc.get_json("/api/board")


# =============================================================================
# D6: Runner config reporting and backward compatibility
# =============================================================================


def test_d6_runner_rtk_filter_attached_mcp_servers_and_answer_replies(tmp_path, monkeypatch):
    """D6: Runner computes rtk_filter and attached_mcp_servers(), and includes runner_config in subscribe and status replies."""
    server, home = _make_server(tmp_path, prefix="rc-")
    try:
        # Clean env -> rtk_filter False
        monkeypatch.delenv("FLOTILLA_RTK_FILTER", raising=False)
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        session = SessionConfig(
            session_id="conv-1",
            cwd=str(tmp_path),
            serve_socket=server.config.state / "flotilla.sock",
            flotilla_id=W1,
            role="manager",
            codebase_memory=True,
        )
        runner = Runner(server.config, _StubDriver, session)
        runner.running = True
        runner.ready.set()
        runner.driver.launch = {"mcp": ["flotilla", "codebase-memory-mcp", "", 42]}

        assert runner.rtk_filter is False
        assert runner.attached_mcp_servers() == ["flotilla", "codebase-memory-mcp"]

        expected_cfg = {
            "role": "manager",
            "codebase_memory": True,
            "rtk_filter": False,
            "mcp_servers": ["flotilla", "codebase-memory-mcp"],
        }
        sub_reply = asyncio.run(runner.answer({"op": "subscribe"}, None))
        status_reply = asyncio.run(runner.answer({"op": "status"}, None))
        assert sub_reply["runner_config"] == expected_cfg
        assert status_reply["runner_config"] == expected_cfg

        # Absent / non-list launch['mcp'] -> []
        runner.driver.launch = {"mcp": "not-a-list"}
        assert runner.attached_mcp_servers() == []
        runner.driver.launch = None
        assert runner.attached_mcp_servers() == []

        # FLOTILLA_RTK_FILTER=1 -> rtk_filter True
        monkeypatch.setenv("FLOTILLA_RTK_FILTER", "1")
        runner2 = Runner(server.config, _StubDriver, session)
        runner2.running = True
        runner2.ready.set()
        assert runner2.rtk_filter is True
        status2 = asyncio.run(runner2.answer({"op": "status"}, None))
        assert status2["runner_config"]["rtk_filter"] is True
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d6_runner_link_running_again_record_runner_config_and_start_runner(tmp_path, monkeypatch):
    """D6: RunnerLink subscribe and control.running_again call record_runner_config; deduplicates; clears auto_reload_config_done on live tuple change; start_runner emits runner_starting; older runners omitting runner_config stay backward-compatible."""

    async def run():
        server, home = _make_server(tmp_path, _current_events(), prefix="d6-")
        try:
            sock = server.config.state / "run" / "conv-1.sock"
            # 1. Backward-compatible older runner omitting runner_config
            fake_old = _FakeRunnerSocket(
                sock,
                {
                    "type": "reply",
                    "op": "subscribe",
                    "ok": True,
                    "busy": False,
                    "phase": "idle",
                    "questions": [],
                    "rate_limits": [],
                    "background_tasks": [],
                    "running_subagents": [],
                    "reload_work": 0,
                    "last_error": None,
                    "runner_commit": B,
                },
            )
            await fake_old.start()
            link_old = RunnerLink(server, "conv-1")
            try:
                assert await _wait_until(lambda: link_old.connected)
                assert W1 not in server.log.board["runner_configs"]
                assert [e for e in server.log.events if e["type"] == "runner_config"] == []
                assert auto_reload.pending_changes(server.log.board, server.log.board["sessions"]["w1"]) == []
            finally:
                link_old.active = False
                link_old.task.cancel()
                with suppress(asyncio.CancelledError):
                    await link_old.task
                await fake_old.close()
                sock.unlink(missing_ok=True)

            # 2. Modern runner reporting runner_config on subscribe
            cfg1 = {
                "role": "worker",
                "codebase_memory": True,
                "rtk_filter": False,
                "mcp_servers": ["flotilla", "codebase-memory-mcp"],
            }
            fake_new = _FakeRunnerSocket(
                sock,
                {
                    "type": "reply",
                    "op": "subscribe",
                    "ok": True,
                    "busy": False,
                    "phase": "idle",
                    "questions": [],
                    "rate_limits": [],
                    "background_tasks": [],
                    "running_subagents": [],
                    "reload_work": 0,
                    "last_error": None,
                    "runner_commit": B,
                    "runner_config": cfg1,
                },
            )
            await fake_new.start()
            link_new = RunnerLink(server, "conv-1")
            try:
                assert await _wait_until(lambda: W1 in server.log.board["runner_configs"])
                assert server.log.board["runner_configs"][W1] == cfg1
            finally:
                link_new.active = False
                link_new.task.cancel()
                with suppress(asyncio.CancelledError):
                    await link_new.task
                await fake_new.close()

            # 3. Duplicate record_runner_config appends no second event; changing live tuple clears auto_reload_config_done
            before_count = len([e for e in server.log.events if e["type"] == "runner_config"])
            server.auto_reload_config_done[W1] = (("manager", True, False), ("worker", True, False))
            server.record_runner_config("conv-1", dict(cfg1))
            assert len([e for e in server.log.events if e["type"] == "runner_config"]) == before_count
            assert W1 in server.auto_reload_config_done

            cfg2 = {**cfg1, "role": "manager"}
            server.record_runner_config("conv-1", cfg2)
            assert len([e for e in server.log.events if e["type"] == "runner_config"]) == before_count + 1
            assert W1 not in server.auto_reload_config_done

            # 4. control.running_again records runner_config from status reply
            cfg3 = {**cfg2, "rtk_filter": True}

            async def fake_runner_call(srv, sess, req, *a, **kw):
                return {"ok": True, "runner_commit": B, "runner_config": cfg3}

            async def fake_poll():
                pass

            monkeypatch.setattr(control, "runner_call", fake_runner_call)
            monkeypatch.setattr(server, "poll", fake_poll)
            server.runners["conv-1"] = _board_link(time.monotonic() - 10.0)
            assert await control.running_again(server, "w1") is True
            assert server.log.board["runner_configs"][W1] == cfg3

            # 5. control.start_runner emits runner_starting when sid is in runner_configs even if not in runner_revisions
            server.log.board["runner_revisions"].pop(W1, None)
            assert W1 in server.log.board["runner_configs"]

            async def fake_launch(*a, **kw):
                pass

            monkeypatch.setattr(control, "launch", fake_launch)
            monkeypatch.setattr(control, "write_prompt", lambda *a, **kw: tmp_path / "p.md")
            before_starts = len([e for e in server.log.events if e["type"] == "runner_starting"])
            await control.start_runner(server, "w1", server.log.board["sessions"]["w1"], "conv-1", True, None, None)
            after_starts = [e for e in server.log.events if e["type"] == "runner_starting"]
            assert len(after_starts) == before_starts + 1
            assert after_starts[-1]["session"] == W1
            assert W1 not in server.log.board["runner_configs"]
        finally:
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(run())


# =============================================================================
# D7: Config-change auto-reload eligibility & pending_changes
# =============================================================================


def test_d7_pending_changes_ordering_null_compat_and_revert(tmp_path):
    """D7: pending_changes returns ordered keys from ['code', 'role', 'codebase_memory', 'rtk'], ignores None live fields / non-running / non-SDK, and clears when reverted."""
    events = [
        {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
        _session_new("w1", W1, sec=1),
        _session_state("w1", running=True, status="idle", sec=2),
        {"type": "runner_revision", "session": W1, "commit": A, "code_commit": A, "ts": _ts(3)},
        {
            "type": "runner_config",
            "session": W1,
            "role": "worker",
            "codebase_memory": True,
            "rtk_filter": False,
            "mcp_servers": ["flotilla"],
            "ts": _ts(4),
        },
        {"type": "session_role", "session": W1, "role": "manager", "ts": _ts(5)},
        {"type": "session_codebase_memory_settings", "session": W1, "codebase_memory": False, "ts": _ts(6)},
        {"type": "session_rtk_settings", "session": W1, "rtk_filter": True, "ts": _ts(7)},
    ]
    board = fold(events)
    sess = board["sessions"]["w1"]
    assert auto_reload.pending_changes(board, sess) == ["code", "role", "codebase_memory", "rtk"]

    # Non-running or non-SDK returns []
    assert auto_reload.pending_changes(board, {**sess, "running": False}) == []
    assert auto_reload.pending_changes(board, {**sess, "kind": "screen"}) == []

    # None fields in live runner_config never report config drift
    board_partial = fold(
        [
            *_current_events(
                live_config={"role": None, "codebase_memory": None, "rtk_filter": None, "mcp_servers": []}
            ),
            {"type": "session_role", "session": W1, "role": "manager", "ts": _ts(6)},
            {"type": "session_codebase_memory_settings", "session": W1, "codebase_memory": False, "ts": _ts(7)},
            {"type": "session_rtk_settings", "session": W1, "rtk_filter": True, "ts": _ts(8)},
        ]
    )
    assert auto_reload.pending_changes(board_partial, board_partial["sessions"]["w1"]) == []


def test_d7_session_and_board_http_changes_drive_pending_changes_and_eligibility(inproc, monkeypatch):
    """D7: session endpoints (/role, /codebase-memory-settings, /rtk-settings) and board /api/settings (for inheriting sessions) drive pending_changes and eligible(), and reverting clears them."""
    live_cfg = {"role": "worker", "codebase_memory": True, "rtk_filter": False, "mcp_servers": ["flotilla"]}
    seed_events(
        inproc,
        [
            *_current_events(name="w1", sid=W1, conv_id="conv-1", board_auto_reload=True, live_config=live_cfg),
            _session_new("w2", W2, conv_id="conv-2", sec=6),
            _session_state("w2", conv_id="conv-2", running=True, status="idle", sec=7),
            {"type": "runner_revision", "session": W2, "commit": B, "code_commit": B, "ts": _ts(8)},
            {"type": "runner_config", "session": W2, "ts": _ts(9), **live_cfg},
            # w2 explicitly locks codebase_memory=True and rtk_filter=False so board settings do not drift it
            {"type": "session_codebase_memory_settings", "session": W2, "codebase_memory": True, "ts": _ts(10)},
            {"type": "session_rtk_settings", "session": W2, "rtk_filter": False, "ts": _ts(11)},
        ],
    )
    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))
    server = inproc._server
    now_mono = time.monotonic()
    now_epoch = time.time()
    links = {"w1": _fake_link(now_mono - 420.0), "w2": _fake_link(now_mono - 420.0)}
    monkeypatch.setattr(server, "link", lambda n: links.get(n))

    def s(n):
        return server.log.board["sessions"][n]

    assert auto_reload.pending_changes(server.log.board, s("w1")) == []
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is False

    # Session role change -> pending ['role'], eligible True
    assert post(inproc, "/api/sessions/w1/role", {"role": "manager"})[0] == 200
    assert auto_reload.pending_changes(server.log.board, s("w1")) == ["role"]
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is True

    # Revert role -> clears pending and eligible
    assert post(inproc, "/api/sessions/w1/role", {"role": "worker"})[0] == 200
    assert auto_reload.pending_changes(server.log.board, s("w1")) == []
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is False

    # Session codebase-memory and rtk settings
    assert post(inproc, "/api/sessions/w1/codebase-memory-settings", {"codebase_memory": False})[0] == 200
    assert post(inproc, "/api/sessions/w1/rtk-settings", {"rtk_filter": True})[0] == 200
    assert auto_reload.pending_changes(server.log.board, s("w1")) == ["codebase_memory", "rtk"]
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is True

    # Safety guard: active turn blocks even for config drift
    links["w1"].busy = True
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is False
    links["w1"].busy = False

    # Disabling auto_reload blocks even when pending_changes is non-empty
    assert post(inproc, "/api/sessions/w1/reload-settings", {"auto_reload": False})[0] == 200
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is False
    assert post(inproc, "/api/sessions/w1/reload-settings", {"auto_reload": None})[0] == 200

    # Reset w1 to inherit board defaults, then flip board settings -> drifts w1 (inheriting) but not w2 (explicit)
    assert post(inproc, "/api/sessions/w1/codebase-memory-settings", {"codebase_memory": None})[0] == 200
    assert post(inproc, "/api/sessions/w1/rtk-settings", {"rtk_filter": None})[0] == 200
    assert auto_reload.pending_changes(server.log.board, s("w1")) == []

    assert post(inproc, "/api/settings", {"codebase_memory": False, "rtk_filter": True})[0] == 200
    assert auto_reload.pending_changes(server.log.board, s("w1")) == ["codebase_memory", "rtk"]
    assert auto_reload.eligible(server, "w1", s("w1"), now_mono, now_epoch) is True
    assert auto_reload.pending_changes(server.log.board, s("w2")) == []
    assert auto_reload.eligible(server, "w2", s("w2"), now_mono, now_epoch) is False


# =============================================================================
# D8: Config-reload loop protection, event format, and chat notices
# =============================================================================


def test_d8_notice_text_and_merge_reload_notices_with_reasons():
    """D8: notice_text formats pure-code and config-reason reloads per spec, and merge_reload_notices passes entry['reasons']."""
    assert auto_reload.notice_text("abcdef123456") == "Reloaded automatically onto abcdef1"
    assert auto_reload.notice_text(None) == "Reloaded automatically"
    assert auto_reload.notice_text("abcdef123456", ["role"]) == "Reloaded automatically (role changed)"
    assert auto_reload.notice_text(None, ["role"]) == "Reloaded automatically (role changed)"
    assert (
        auto_reload.notice_text("abcdef123456", ["codebase_memory", "rtk"])
        == "Reloaded automatically (codebase memory, RTK changed)"
    )
    assert (
        auto_reload.notice_text("abcdef123456", ["code", "role"])
        == "Reloaded automatically onto abcdef1 (role)"
    )
    assert (
        auto_reload.notice_text(None, ["code", "role"])
        == "Reloaded automatically (code, role changed)"
    )

    board = fold(
        [
            _session_new(conv_id="conv-1"),
            {
                "type": "session_auto_reload",
                "session": W1,
                "name": "w1",
                "session_id": "conv-1",
                "from_commit": B,
                "commit": B,
                "reasons": ["role"],
                "ts": "2026-12-25T10:00:05.000Z",
            },
        ]
    )
    sess = board["sessions"]["w1"]
    assert sess["auto_reload_last"] == {
        "ts": "2026-12-25T10:00:05.000Z",
        "from_commit": B,
        "commit": B,
        "reasons": ["role"],
    }
    assert board["auto_reloads"][W1][0]["reasons"] == ["role"]

    merged, _ = auto_reload.merge_reload_notices(board, sess, "conv-1", [])
    assert merged == [
        {"kind": "notice", "ts": "2026-12-25T10:00:05.000Z", "text": "Reloaded automatically (role changed)"}
    ]


def test_d8_pure_code_vs_config_reload_loop_protection_and_failure_backoff(tmp_path, monkeypatch):
    """D8: pure-code reload preserves exact keys & auto_reload_done; prior code reload does not block config reload; config reload uses auto_reload_config_done/failures and refusal backoff."""
    events = [
        *_stale_events(),
        {
            "type": "runner_config",
            "session": W1,
            "role": "worker",
            "codebase_memory": True,
            "rtk_filter": False,
            "mcp_servers": ["flotilla"],
            "ts": _ts(5),
        },
    ]
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch, events=events)

    async def run():
        monkeypatch.setattr(auto_reload, "STAGGER_SECONDS", 0)
        sess = lambda: server.log.board["sessions"]["w1"]

        # failure_key stays exact 3-tuple
        assert auto_reload.failure_key(server.log.board, sess(), "conv-1") == (B, A, "conv-1")

        # 1. Pure-code auto-reload logs event WITHOUT 'reasons', exact auto_reload_last keys, and sets auto_reload_done[sid] == B
        async def ok_code_reload(srv, name, interrupt=False, check_work=False):
            srv.log.append({"type": "runner_revision", "session": W1, "commit": B, "code_commit": B, "ts": _ts(10)})
            return "ok"

        monkeypatch.setattr(control, "reload", ok_code_reload)
        auto_reload.schedule_auto_reload(server)
        assert server.auto_reload_task is not None
        await server.auto_reload_task

        code_ev = [strip_ts(e) for e in server.log.events if e["type"] == "session_auto_reload"][-1]
        assert "reasons" not in code_ev
        assert code_ev == {
            "type": "session_auto_reload",
            "session": W1,
            "name": "w1",
            "session_id": "conv-1",
            "from_commit": A,
            "commit": B,
        }
        assert set(sess()["auto_reload_last"]) == {"ts", "from_commit", "commit"}
        assert server.auto_reload_done[W1] == B

        # 2. Earlier code auto-reload (auto_reload_done[W1] == B) does NOT block subsequent config reload
        server.log.append({"type": "session_role", "session": W1, "role": "manager", "ts": _ts(11)})
        assert auto_reload.pending_changes(server.log.board, sess()) == ["role"]
        assert auto_reload.eligible(server, "w1", sess(), time.monotonic() + 500, time.time()) is True

        # 3. Refused on config reload sets REFUSAL_BACKOFF_SECONDS without setting auto_reload_config_failures
        async def refuse_reload(srv, name, interrupt=False, check_work=False):
            raise control.Refused("busy")

        monkeypatch.setattr(control, "reload", refuse_reload)
        auto_reload.schedule_auto_reload(server)
        await server.auto_reload_task
        assert server.auto_reload_config_failures == {}
        assert server.auto_reload_refusals.get(W1, 0.0) > time.monotonic()
        server.auto_reload_refusals.clear()

        # 4. Failed on config reload sets auto_reload_config_failures[W1] == config_failure_key(...)
        expected_cfk = auto_reload.config_failure_key(server.log.board, sess(), "conv-1")

        async def fail_reload(srv, name, interrupt=False, check_work=False):
            raise control.Failed("boom")

        monkeypatch.setattr(control, "reload", fail_reload)
        auto_reload.schedule_auto_reload(server)
        await server.auto_reload_task
        assert server.auto_reload_config_failures[W1] == expected_cfk
        assert auto_reload.eligible(server, "w1", sess(), time.monotonic() + 500, time.time()) is False

        # Changing desired config (e.g. rtk_filter) changes config_failure_key -> unlocks eligibility
        server.log.append({"type": "session_rtk_settings", "session": W1, "rtk_filter": True, "ts": _ts(12)})
        assert auto_reload.config_failure_key(server.log.board, sess(), "conv-1") != expected_cfk
        assert auto_reload.eligible(server, "w1", sess(), time.monotonic() + 500, time.time()) is True

        # 5. Config reload succeeds but broken runner still reports old config -> auto_reload_config_done prevents repeat loop
        calls: list[str] = []

        async def stale_cfg_reload(srv, name, interrupt=False, check_work=False):
            calls.append(name)
            return "ok"

        monkeypatch.setattr(control, "reload", stale_cfg_reload)
        for _ in range(3):
            auto_reload.schedule_auto_reload(server)
            if server.auto_reload_task:
                await server.auto_reload_task

        assert calls == ["w1"]
        cfg_ev = [strip_ts(e) for e in server.log.events if e["type"] == "session_auto_reload"][-1]
        assert cfg_ev["reasons"] == ["role", "rtk"]
        assert server.auto_reload_config_done[W1] == (
            auto_reload.desired_config_key(server.log.board, sess()),
            auto_reload.live_config_key(server.log.board, sess()),
        )
        assert auto_reload.eligible(server, "w1", sess(), time.monotonic() + 500, time.time()) is False

        # Runner reporting a different live config clears auto_reload_config_done -> unlocks
        server.record_runner_config(
            "conv-1",
            {"role": "manager", "codebase_memory": True, "rtk_filter": False, "mcp_servers": ["flotilla"]},
        )
        assert W1 not in server.auto_reload_config_done
        assert auto_reload.pending_changes(server.log.board, sess()) == ["rtk"]
        assert auto_reload.eligible(server, "w1", sess(), time.monotonic() + 500, time.time()) is True

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)


# =============================================================================
# D9: auto_reload.status and API exposure
# =============================================================================


def test_d9_auto_reload_status_all_states_blockers_and_waits(tmp_path, monkeypatch):
    """D9: auto_reload.status covers reloading, non-SDK, stopped/sleeping, current, disabled, hard blockers, timed waits, and ready."""
    events = [
        *_stale_events(),
        {
            "type": "runner_config",
            "session": W1,
            "role": "worker",
            "codebase_memory": True,
            "rtk_filter": False,
            "mcp_servers": ["flotilla"],
            "ts": _ts(5),
        },
        {"type": "session_role", "session": W1, "role": "manager", "ts": _ts(6)},
    ]
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch, events=events, idle_age=60.0)
    try:
        sess = lambda: server.log.board["sessions"]["w1"]

        # 1. Reloading
        server.reloading.add("w1")
        st_rel = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_rel["state"] == "reloading"
        assert st_rel["reasons"] == ["Reloading now"]
        assert st_rel["next_in_seconds"] is None
        server.reloading.clear()

        # 2. Non-SDK session
        st_scr = auto_reload.status(server, "w1", {**sess(), "kind": "screen"}, now_mono, now_epoch)
        assert st_scr["state"] == "disabled"
        assert st_scr["pending_changes"] == []
        assert st_scr["reasons"] == ["Not a runner session"]
        assert st_scr["next_in_seconds"] is None

        # 3. Stopped and sleeping SDK sessions
        st_stop = auto_reload.status(server, "w1", {**sess(), "running": False, "hibernated": False}, now_mono, now_epoch)
        assert st_stop["state"] == "current"
        assert st_stop["pending_changes"] == []
        assert st_stop["reasons"] == ["Session stopped"]
        assert st_stop["next_in_seconds"] is None

        st_sleep = auto_reload.status(server, "w1", {**sess(), "running": False, "hibernated": True}, now_mono, now_epoch)
        assert st_sleep["state"] == "current"
        assert st_sleep["pending_changes"] == []
        assert st_sleep["reasons"] == ["Session sleeping"]
        assert st_sleep["next_in_seconds"] is None

        # 4. waiting_idle with idle progress (60s / 360s -> 300s remaining)
        st_wait = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_wait["state"] == "waiting_idle"
        assert st_wait["enabled"] is True
        assert st_wait["pending_changes"] == ["code", "role"]
        assert len(st_wait["change_details"]) == 2
        assert any("stale" in d.lower() for d in st_wait["change_details"])
        assert any("manager" in d for d in st_wait["change_details"])
        assert st_wait["idle_seconds"] == 60
        assert st_wait["idle_threshold_seconds"] == auto_reload.IDLE_SECONDS
        assert st_wait["next_in_seconds"] == auto_reload.IDLE_SECONDS - 60
        assert st_wait["reasons"] == ["Idle 1m / 6m"]

        # 5. Ready to reload when idle >= IDLE_SECONDS
        link.idle_since = now_mono - auto_reload.IDLE_SECONDS - 5
        st_ready = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_ready["state"] == "waiting_idle"
        assert st_ready["next_in_seconds"] == 0
        assert st_ready["reasons"] == ["Ready to reload"]

        # 6. Refusal backoff, stagger cooldown, and another session reloading
        server.auto_reload_refusals[W1] = now_mono + 45.2
        server.last_auto_reload = now_mono - 10.0  # 20s stagger left (30 - 10)
        server.reloading.add("other")
        st_waits = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_waits["state"] == "waiting_idle"
        assert st_waits["next_in_seconds"] == int(math.ceil(45.2))
        assert "Retry backoff (46s)" in st_waits["reasons"]
        assert "Stagger cooldown (20s)" in st_waits["reasons"]
        assert "Another session reloading" in st_waits["reasons"]
        server.auto_reload_refusals.clear()
        server.last_auto_reload = None
        server.reloading.clear()

        # 7. Disabled when auto_reload off
        st_off = auto_reload.status(server, "w1", {**sess(), "auto_reload": False}, now_mono, now_epoch)
        assert st_off["state"] == "disabled"
        assert st_off["enabled"] is False
        assert st_off["pending_changes"] == ["code", "role"]
        assert st_off["reasons"] == ["Auto-reload off"]
        assert st_off["next_in_seconds"] is None

        # 8. Hard blockers produce state="blocked", next_in_seconds=None, deterministic reasons
        link.busy = True
        link.questions = {"q1": {"id": "q1"}}
        link.running_subagents = ["s1", "s2"]
        link.background_tasks = [{"id": "b1"}]
        server.busy["w1"] = "op"
        st_blk = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_blk["state"] == "blocked"
        assert st_blk["next_in_seconds"] is None
        assert "Session busy" in st_blk["reasons"]
        assert "Active turn" in st_blk["reasons"]
        assert "1 open question" in st_blk["reasons"]
        assert "2 running subagents" in st_blk["reasons"]
        assert "Background task" in st_blk["reasons"]
        link.busy = False
        link.questions = {}
        link.running_subagents = []
        link.background_tasks = []
        server.busy.clear()

        # Disconnected runner
        link.connected = False
        st_disc = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_disc["state"] == "blocked"
        assert "Runner disconnected" in st_disc["reasons"]
        link.connected = True

        # 9. Current when no pending changes
        server.log.append({"type": "runner_revision", "session": W1, "commit": B, "code_commit": B, "ts": _ts(20)})
        server.log.append({"type": "session_role", "session": W1, "role": "worker", "ts": _ts(21)})
        link.idle_since = now_mono - 75.0
        st_cur = auto_reload.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_cur["state"] == "current"
        assert st_cur["pending_changes"] == []
        assert st_cur["change_details"] == []
        assert st_cur["reasons"] == []
        assert st_cur["next_in_seconds"] is None
        assert st_cur["idle_seconds"] == 75
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d9_d10_d11_api_exposure_on_board_doing_and_starred_fingerprint(tmp_path, inproc, monkeypatch):
    """D9/D10/D11: GET /api/board (live vs ?at=), /api/sessions/{name}/doing, and /api/starred expose auto_reload_status, auto_hibernate_status, and mcp_activity; starred seq ignores ticking next_in_seconds."""
    live_cfg = {
        "role": "worker",
        "codebase_memory": True,
        "rtk_filter": False,
        "mcp_servers": ["flotilla", "codebase-memory-mcp"],
    }
    seed_events(
        inproc,
        [
            *_current_events(name="w1", sid=W1, conv_id="conv-1", board_auto_reload=True, live_config=live_cfg),
            {"type": "session_role", "session": W1, "role": "manager", "ts": _ts(6)},
            {"type": "setting", "key": "auto_hibernate", "value": True, "ts": _ts(7)},
        ],
    )
    # Seed main + subagent transcripts with MCP calls for D11
    main_path = inproc.claude_home / "projects" / "x" / "conv-1.jsonl"
    main_recs = [
        assistant("2026-12-25T10:00:05.000Z", "m1", [tool_use("t1", "mcp__flotilla__peers", {})], usage(1, 1, 0, 0)),
        tool_result("2026-12-25T10:00:05.050Z", "t1"),
    ]
    main_path.write_text("".join(json.dumps(r) + "\n" for r in main_recs))

    sub_path = inproc.claude_home / "projects" / "x" / "conv-1" / "subagents" / "agent-sub1.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    sub_recs = [
        {
            **assistant(
                "2026-12-25T10:00:09.000Z",
                "ms1",
                [tool_use("ts1", "mcp__codebase-memory-mcp__search_graph", {})],
                usage(1, 1, 0, 0),
            ),
            "isSidechain": True,
            "agentId": "sub1",
        },
        {**tool_result("2026-12-25T10:00:09.077Z", "ts1"), "isSidechain": True, "agentId": "sub1"},
    ]
    sub_path.write_text("".join(json.dumps(r) + "\n" for r in sub_recs))
    old_mtime = time.time() - 120
    os.utime(sub_path, (old_mtime, old_mtime))

    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))
    server = inproc._server
    now_mono = time.monotonic()
    link = _board_link(now_mono - 60.0)
    monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)

    # Live /api/board
    live_board = inproc.get_json("/api/board")
    sess_view = live_board["sessions"]["w1"]
    assert sess_view["auto_reload_status"]["state"] == "waiting_idle"
    assert sess_view["auto_reload_status"]["pending_changes"] == ["role"]
    assert sess_view["auto_hibernate_status"]["state"] == "waiting_idle"
    assert sess_view["mcp_activity"] == {
        "attached": ["flotilla", "codebase-memory-mcp"],
        "counts": {"codebase-memory-mcp": 1, "flotilla": 1},
        "recent": [
            {"server": "codebase-memory-mcp", "tool": "search_graph", "ts": "2026-12-25T10:00:09.000Z", "duration_ms": 77, "status": "ok"},
            {"server": "flotilla", "tool": "peers", "ts": "2026-12-25T10:00:05.000Z", "duration_ms": 50, "status": "ok"},
        ],
    }

    # /api/sessions/{name}/doing exposes all three
    doing_view = inproc.get_json("/api/sessions/w1/doing")
    assert doing_view["auto_reload_status"]["state"] == "waiting_idle"
    assert doing_view["auto_hibernate_status"]["state"] == "waiting_idle"
    assert doing_view["mcp_activity"]["attached"] == ["flotilla", "codebase-memory-mcp"]
    assert doing_view["mcp_activity"]["counts"] == {"codebase-memory-mcp": 1, "flotilla": 1}

    # /api/starred exposes card['auto_reload_status'] and fingerprint ignores ticking next_in_seconds
    st_server, client, _ = make_starred_app(tmp_path / "starred", monkeypatch)
    sid, conv = starred_add_session(st_server, tmp_path / "starred", "star1", running=True, status="idle")
    st_server.log.append({"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(1)})
    st_server.log.append(
        {"type": "runner_config", "session": sid, "role": "worker", "codebase_memory": True, "rtk_filter": False, "mcp_servers": ["flotilla"], "ts": _ts(3)}
    )
    st_server.log.append({"type": "session_role", "session": sid, "role": "manager", "ts": _ts(4)})

    clock = {"mono": 1000.0}
    s_link = _board_link(940.0, session_id=conv)
    monkeypatch.setattr(st_server, "link", lambda n: s_link if n == "star1" else None)
    monkeypatch.setattr("flotilla.coordination.starred.time.monotonic", lambda: clock["mono"])

    r1 = client.get("/api/starred", auth=AUTH)
    assert r1.status_code == 200
    c1 = cards_by_name(r1.json())["star1"]
    assert c1["auto_reload_status"]["state"] == "waiting_idle"
    assert c1["auto_reload_status"]["pending_changes"] == ["role"]

    # Advancing monotonic clock ticks next_in_seconds without bumping card seq
    clock["mono"] = 1020.0
    r2 = client.get("/api/starred", auth=AUTH)
    c2 = cards_by_name(r2.json())["star1"]
    assert c2["auto_reload_status"]["next_in_seconds"] < c1["auto_reload_status"]["next_in_seconds"]
    assert c2["seq"] == c1["seq"]

    # Changing pending_changes bumps card seq
    st_server.log.append({"type": "session_rtk_settings", "session": sid, "rtk_filter": True, "ts": _ts(5)})
    r3 = client.get("/api/starred", auth=AUTH)
    c3 = cards_by_name(r3.json())["star1"]
    assert c3["auto_reload_status"]["pending_changes"] == ["role", "rtk"]
    assert c3["seq"] > c2["seq"]


# =============================================================================
# D10: auto_hibernate.status
# =============================================================================


def test_d10_auto_hibernate_status_all_states_blockers_and_timers(tmp_path, monkeypatch):
    """D10: auto_hibernate.status covers sleeping, non-SDK, stopped, disabled, hard blockers, timed waits, and ready."""
    minute = auto_hibernate.MINUTE_SECONDS
    events = [
        _session_new("w1", W1, sec=1),
        _session_state("w1", running=True, status="idle", sec=2),
        {"type": "setting", "key": "auto_hibernate", "value": True, "ts": _ts(3)},
        {"type": "setting", "key": "auto_hibernate_minutes", "value": 10, "ts": _ts(4)},
    ]
    server, home = _make_server(tmp_path, events, prefix="ahs-")
    try:
        now_mono = 5000.0
        now_epoch = epoch(_ts(4)) + 12 * minute
        link = _fake_link(now_mono - 2 * minute)
        link.hibernate_safe = True
        link.input_queue = []
        monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)

        sess = lambda: server.log.board["sessions"]["w1"]

        # 1. Sleeping
        st_sleep = auto_hibernate.status(server, "w1", {**sess(), "running": False, "hibernated": True}, now_mono, now_epoch)
        assert st_sleep["state"] == "sleeping"
        assert st_sleep["reasons"] == ["Sleeping (wakes on new work)"]
        assert st_sleep["next_in_seconds"] is None

        # 2. Non-SDK
        st_scr = auto_hibernate.status(server, "w1", {**sess(), "kind": "screen"}, now_mono, now_epoch)
        assert st_scr["state"] == "disabled"
        assert st_scr["reasons"] == ["Not a runner session"]
        assert st_scr["next_in_seconds"] is None

        # 3. Stopped
        st_stop = auto_hibernate.status(server, "w1", {**sess(), "running": False, "hibernated": False}, now_mono, now_epoch)
        assert st_stop["state"] == "stopped"
        assert st_stop["reasons"] == ["Session stopped"]
        assert st_stop["next_in_seconds"] is None

        # 4. Disabled
        st_off = auto_hibernate.status(server, "w1", {**sess(), "auto_hibernate": False}, now_mono, now_epoch)
        assert st_off["state"] == "disabled"
        assert st_off["enabled"] is False
        assert st_off["reasons"] == ["Auto-hibernate off"]
        assert st_off["next_in_seconds"] is None

        # 5. Waiting idle: mono_elapsed=2m < epoch_elapsed=12m -> effective_idle=2m, threshold=10m, rem=8m
        st_wait = auto_hibernate.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_wait["state"] == "waiting_idle"
        assert st_wait["enabled"] is True
        assert st_wait["idle_seconds"] == 2 * minute
        assert st_wait["idle_threshold_seconds"] == 10 * minute
        assert st_wait["next_in_seconds"] == 8 * minute
        assert st_wait["reasons"] == ["Idle 2m / 10m"]

        # 6. Ready to hibernate when effective_idle >= threshold
        link.idle_since = now_mono - 11 * minute
        st_ready = auto_hibernate.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_ready["state"] == "waiting_idle"
        assert st_ready["next_in_seconds"] == 0
        assert st_ready["reasons"] == ["Ready to hibernate"]

        # 7. Backoff and stagger waits
        server.auto_hibernate_backoff[W1] = now_mono + 40.3
        server.last_auto_hibernate = now_mono - 5.0  # 25s stagger remaining
        st_bo = auto_hibernate.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_bo["state"] == "waiting_idle"
        assert st_bo["next_in_seconds"] == int(math.ceil(40.3))
        assert "Retry backoff (41s)" in st_bo["reasons"]
        assert "Stagger cooldown (25s)" in st_bo["reasons"]
        server.auto_hibernate_backoff.clear()
        server.last_auto_hibernate = None

        # 8. Hard blockers
        link.hibernate_safe = False
        link.input_queue = [{"kind": "user", "ref": "u1"}]
        link.running_delegates = ["d1"]
        server.reloading.add("w1")
        st_blk = auto_hibernate.status(server, "w1", sess(), now_mono, now_epoch)
        assert st_blk["state"] == "blocked"
        assert st_blk["next_in_seconds"] is None
        assert "Reloading" in st_blk["reasons"]
        assert "Runner does not support hibernate" in st_blk["reasons"]
        assert "Queued runner input" in st_blk["reasons"]
        assert "Running delegate" in st_blk["reasons"]
        server.reloading.clear()
        link.hibernate_safe = True
        link.input_queue = []
        link.running_delegates = []
    finally:
        shutil.rmtree(home, ignore_errors=True)


# =============================================================================
# D11: Server.mcp_activity unit checks
# =============================================================================


def test_d11_server_mcp_activity_stopped_and_limit(tmp_path):
    """D11: Server.mcp_activity returns empty attached when stopped, aggregates main+subagents, and respects limit."""
    server, home = _make_server(
        tmp_path,
        [
            _session_new("w1", W1, conv_id="conv-1", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
            {"type": "runner_config", "session": W1, "role": "worker", "codebase_memory": True, "rtk_filter": False, "mcp_servers": ["flotilla", "codebase-memory-mcp"], "ts": _ts(3)},
        ],
        prefix="mcpa-",
    )
    try:
        main_path = server.config.claude_home / "projects" / "x" / "conv-1.jsonl"
        recs = []
        for i in range(1, 5):
            recs.append(assistant(f"2026-12-25T10:00:0{i}.000Z", f"m{i}", [tool_use(f"t{i}", "mcp__flotilla__peers", {})], usage(1, 1, 0, 0)))
            recs.append(tool_result(f"2026-12-25T10:00:0{i}.100Z", f"t{i}"))
        main_path.write_text("".join(json.dumps(r) + "\n" for r in recs))
        st_tr = SessionTranscripts(server.config.claude_home, "conv-1")
        st_tr.update(server.config.harness)
        server.transcripts["conv-1"] = st_tr

        sess = server.log.board["sessions"]["w1"]
        act = server.mcp_activity("w1", sess, limit=2)
        assert act["attached"] == ["flotilla", "codebase-memory-mcp"]
        assert act["counts"] == {"flotilla": 4}
        assert len(act["recent"]) == 2
        assert [r["ts"] for r in act["recent"]] == ["2026-12-25T10:00:04.000Z", "2026-12-25T10:00:03.000Z"]

        # Stopped session -> attached == []
        act_stopped = server.mcp_activity("w1", {**sess, "running": False}, limit=2)
        assert act_stopped["attached"] == []
        assert act_stopped["counts"] == {"flotilla": 4}
    finally:
        shutil.rmtree(home, ignore_errors=True)


# =============================================================================
# D12: Frontend pure helpers (chat.ts and doingPrefs.ts) via Node
# =============================================================================


@needs_node
def test_d12_frontend_chat_mcp_badge_display_name_and_tool_summary():
    """D12: mcpBadgeInfo, toolDisplayName, and toolSummary handle tool.mcp, fallback MCP formats, call_mcp_tool Arguments, and non-MCP tools."""
    result = _run_ts_node(
        r"""
const load = makeLoader();
const chat = load(path.join(FRONTEND, "src/entities/sessions/chat.ts"));

const out = {
  fromField: chat.mcpBadgeInfo({ tool: "Run call_mcp_tool", input: "{}", mcp: { server: "codebase-memory-mcp", tool: "search_graph" } }),
  mcpDouble: chat.mcpBadgeInfo({ tool: "mcp__flotilla__peers", input: "{}" }),
  runMcpDouble: chat.mcpBadgeInfo({ tool: "Run mcp__flotilla__peers", input: "{}" }),
  pluginNorm: chat.mcpBadgeInfo({ tool: "mcp__plugin_codebase-memory_codebase-memory-mcp__search_graph", input: "{}" }),
  mcpFlotilla: chat.mcpBadgeInfo({ tool: "mcp_flotilla_inbox", input: "{}" }),
  runMcpFlotilla: chat.mcpBadgeInfo({ tool: "Run mcp_flotilla_inbox", input: "{}" }),
  mcpCbm: chat.mcpBadgeInfo({ tool: "mcp_codebase-memory-mcp_list_projects", input: "{}" }),
  runMcpCbm: chat.mcpBadgeInfo({ tool: "Run mcp_codebase-memory-mcp_list_projects", input: "{}" }),
  nonMcp: chat.mcpBadgeInfo({ tool: "Bash", input: '{"command":"ls"}' }),
  onlyServer: chat.mcpBadgeInfo({ tool: "mcp__onlyserver", input: "{}" }),

  dispField: chat.toolDisplayName({ tool: "Run call_mcp_tool", input: "{}", mcp: { server: "codebase-memory-mcp", tool: "search_graph" } }),
  dispParsed: chat.toolDisplayName({ tool: "mcp__flotilla__peers", input: "{}" }),
  dispNonMcp: chat.toolDisplayName({ tool: "Bash", input: '{"command":"ls"}' }),

  sumEmptyArgs: chat.toolSummary({
    tool: "Run call_mcp_tool",
    input: JSON.stringify({ ServerName: "codebase-memory-mcp", ToolName: "list_projects", Arguments: {} }),
  }),
  sumCallMcpEmpty: chat.toolSummary({
    tool: "call_mcp_tool",
    input: JSON.stringify({ ServerName: "flotilla", ToolName: "peers", Arguments: {} }),
  }),
  sumWithArgs: chat.toolSummary({
    tool: "Run call_mcp_tool",
    input: JSON.stringify({ ServerName: "codebase-memory-mcp", ToolName: "search_graph", Arguments: { name_pattern: "MyFunc" } }),
  }),
  sumBash: chat.toolSummary({ tool: "Bash", input: '{"command":"echo hi"}' }),
  sumRead: chat.toolSummary({ tool: "Read", input: '{"file_path":"/tmp/x.py"}' }),
};
console.log(JSON.stringify(out));
"""
    )

    assert result["fromField"] == {"server": "codebase-memory-mcp", "tool": "search_graph"}
    assert result["mcpDouble"] == {"server": "flotilla", "tool": "peers"}
    assert result["runMcpDouble"] == {"server": "flotilla", "tool": "peers"}
    assert result["pluginNorm"] == {"server": "codebase-memory-mcp", "tool": "search_graph"}
    assert result["mcpFlotilla"] == {"server": "flotilla", "tool": "inbox"}
    assert result["runMcpFlotilla"] == {"server": "flotilla", "tool": "inbox"}
    assert result["mcpCbm"] == {"server": "codebase-memory-mcp", "tool": "list_projects"}
    assert result["runMcpCbm"] == {"server": "codebase-memory-mcp", "tool": "list_projects"}
    assert result["nonMcp"] is None
    assert result["onlyServer"] is None

    assert result["dispField"] == "codebase-memory-mcp:search_graph"
    assert result["dispParsed"] == "flotilla:peers"
    assert result["dispNonMcp"] == "Bash"

    assert result["sumEmptyArgs"] == ""
    assert result["sumCallMcpEmpty"] == ""
    assert "MyFunc" in result["sumWithArgs"]
    assert "ServerName" not in result["sumWithArgs"]
    assert "ToolName" not in result["sumWithArgs"]
    assert result["sumBash"] == "echo hi"
    assert result["sumRead"] == "/tmp/x.py"


@needs_node
def test_d12_frontend_doing_prefs_defaults_and_persists_automation_and_mcp():
    """D12: doingPrefs parsePrefs defaults missing 'automation' and 'mcp' keys to false without breaking legacy stored flotilla.doing JSON."""
    result = _run_ts_node(
        r"""
const store = new Map();
store.set("flotilla.doing", JSON.stringify({
  hidden: false,
  sideHidden: true,
  phoneCollapseLevel: 1,
  collapsed: { now: true, runs: false, jobs: false, tasks: true, subagents: false, background: false },
}));
const fakeStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
};
const load = makeLoader({ localStorage: fakeStorage });
const mod = load(path.join(FRONTEND, "src/entities/sessions/doingPrefs.ts"));

const initial = mod.getDoingPrefs();
mod.setDoingSectionCollapsed("automation", true);
mod.setDoingSectionCollapsed("mcp", true);
const updated = mod.getDoingPrefs();
const saved = JSON.parse(store.get("flotilla.doing"));

console.log(JSON.stringify({ initial, updated, saved }));
"""
    )

    assert result["initial"]["sideHidden"] is True
    assert result["initial"]["collapsed"]["now"] is True
    assert result["initial"]["collapsed"]["tasks"] is True
    assert result["initial"]["collapsed"]["automation"] is False
    assert result["initial"]["collapsed"]["mcp"] is False

    assert result["updated"]["collapsed"]["automation"] is True
    assert result["updated"]["collapsed"]["mcp"] is True
    assert result["saved"]["collapsed"]["automation"] is True
    assert result["saved"]["collapsed"]["mcp"] is True


# =============================================================================
# D13: Properties (Hypothesis)
# =============================================================================

_SERVER_CHAR = "abcdefghijklmnopqrstuvwxyz0123456789-."
_TOOL_CHAR = "abcdefghijklmnopqrstuvwxyz0123456789_-."

_MCP_SERVER_ST = st.one_of(
    st.just("plugin_codebase-memory_codebase-memory-mcp"),
    st.text(alphabet=_SERVER_CHAR, min_size=1, max_size=24).filter(
        lambda s: "__" not in s and not s.endswith("_") and bool(activity_stats.TOOL_NAME.fullmatch(s))
    ),
)
_MCP_TOOL_ST = st.text(alphabet=_TOOL_CHAR, min_size=1, max_size=24).filter(
    lambda s: bool(activity_stats.TOOL_NAME.fullmatch(s))
)


@given(
    pairs=st.lists(
        st.tuples(_MCP_SERVER_ST, _MCP_TOOL_ST, st.integers(min_value=1, max_value=5), st.integers(min_value=1, max_value=5)),
        min_size=1,
        max_size=6,
    )
)
def test_d13_property_mcp_normalization_and_accounting(pairs):
    """D13 (property 1): parse_mcp_tool matches across Antigravity and Claude forms, and UsageCounter + mcp_tools preserve exact total counts sorted desc."""
    counter = UsageCounter()
    expected: Counter[tuple[str, str]] = Counter()
    tid = 0
    for server, tool, agy_n, claude_n in pairs:
        p_agy = activity_stats.parse_mcp_tool("Run call_mcp_tool", {"ServerName": server, "ToolName": tool, "Arguments": {}})
        p_claude = activity_stats.parse_mcp_tool(f"mcp__{server}__{tool}", None)
        assert p_agy is not None
        assert p_agy == p_claude
        norm_server, norm_tool = p_agy

        blocks = []
        for _ in range(agy_n):
            tid += 1
            blocks.append(tool_use(f"t{tid}", "Run call_mcp_tool", {"ServerName": server, "ToolName": tool, "Arguments": {}}))
        for _ in range(claude_n):
            tid += 1
            blocks.append(tool_use(f"t{tid}", f"mcp__{server}__{tool}", {}))
        counter.add(assistant(T0, f"m{tid}", blocks, usage(1, 1, 0, 0)))
        expected[(norm_server, norm_tool)] += agy_n + claude_n

    rows = [{"tool": k, "calls": v["calls"]} for k, v in counter.result()["tools"].items()]
    grouped = activity_stats.mcp_tools(rows, {})

    assert [r["calls"] for r in grouped] == sorted((r["calls"] for r in grouped), reverse=True)
    assert sum(r["calls"] for r in grouped) == sum(expected.values())
    got = {(r["server"], r["tool"]): r["calls"] for r in grouped}
    assert got == dict(expected)
    assert all(r["source"] == "Transcript" for r in grouped)


_FOLD_OP = st.one_of(
    st.tuples(
        st.just("runner_config"),
        st.sampled_from(["worker", "manager", None]),
        st.one_of(st.booleans(), st.none()),
        st.one_of(st.booleans(), st.none()),
        st.lists(st.sampled_from(["flotilla", "codebase-memory-mcp", "extra"]), max_size=3, unique=True),
    ),
    st.tuples(st.just("rename"), st.sampled_from(["w1", "w2", "w3", "w4"])),
    st.tuples(st.just("runner_starting")),
    st.tuples(st.just("role"), st.sampled_from(["worker", "manager"])),
    st.tuples(st.just("cbm"), st.one_of(st.booleans(), st.none())),
    st.tuples(st.just("rtk"), st.one_of(st.booleans(), st.none())),
    st.tuples(st.just("forget")),
)


@given(ops=st.lists(_FOLD_OP, min_size=1, max_size=20))
def test_d13_property_runner_config_fold_replay_and_renames(ops):
    """D13 (property 2a): fold(events) equals event-by-event apply, forget/runner_starting clear runner_configs, and resolve_renames leaves runner_config untouched."""
    events: list[dict] = [_session_new("w1", W1, sec=1)]
    cur_name = "w1"
    alive = True
    expect_cfg: dict | None = None

    for idx, op in enumerate(ops, start=2):
        ts = f"2026-12-25T10:{idx // 60:02d}:{idx % 60:02d}.000Z"
        kind = op[0]
        if kind == "runner_config":
            if alive:
                _, role, cbm, rtk_f, mcps = op
                ev = {
                    "type": "runner_config",
                    "session": W1,
                    "role": role,
                    "codebase_memory": cbm,
                    "rtk_filter": rtk_f,
                    "mcp_servers": mcps,
                    "ts": ts,
                }
                events.append(ev)
                expect_cfg = {"role": role, "codebase_memory": cbm, "rtk_filter": rtk_f, "mcp_servers": mcps}
        elif kind == "rename":
            target = op[1]
            if alive and target != cur_name:
                events.append({"type": "session_rename", "old": cur_name, "new": target, "ts": ts})
                cur_name = target
        elif kind == "runner_starting":
            events.append({"type": "runner_starting", "session": W1, "ts": ts})
            expect_cfg = None
        elif kind == "role":
            events.append({"type": "session_role", "session": W1, "role": op[1], "ts": ts})
        elif kind == "cbm":
            events.append({"type": "session_codebase_memory_settings", "session": W1, "codebase_memory": op[1], "ts": ts})
        elif kind == "rtk":
            events.append({"type": "session_rtk_settings", "session": W1, "rtk_filter": op[1], "ts": ts})
        elif kind == "forget":
            if alive:
                events.append({"type": "session_forget", "name": cur_name, "ts": ts})
                alive = False
                expect_cfg = None

    folded = fold([dict(e) for e in events])
    step_board = empty_board()
    for e in events:
        log.apply(step_board, dict(e))
    assert folded == step_board

    if not alive or expect_cfg is None:
        assert W1 not in folded["runner_configs"]
    else:
        assert folded["runner_configs"][W1] == expect_cfg

    # resolve_renames leaves runner_config events completely untouched
    rc_before = [dict(e) for e in events if e["type"] == "runner_config"]
    rc_after = [e for e in resolve_renames([dict(e) for e in events]) if e["type"] == "runner_config"]
    assert rc_after == rc_before


@given(
    stale_code=st.booleans(),
    live_role=st.sampled_from(["worker", "manager"]),
    desired_role=st.sampled_from(["worker", "manager"]),
    live_cbm=st.booleans(),
    desired_cbm=st.booleans(),
    live_rtk=st.booleans(),
    desired_rtk=st.booleans(),
    auto_reload_on=st.booleans(),
    idle_elapsed=st.integers(min_value=0, max_value=500),
    connected=st.booleans(),
    busy=st.booleans(),
    has_question=st.booleans(),
    reload_work=st.integers(min_value=0, max_value=2),
    server_busy=st.booleans(),
)
def test_d13_property_auto_reload_status_eligible_equivalence(
    stale_code,
    live_role,
    desired_role,
    live_cbm,
    desired_cbm,
    live_rtk,
    desired_rtk,
    auto_reload_on,
    idle_elapsed,
    connected,
    busy,
    has_question,
    reload_work,
    server_busy,
):
    """D13 (property 2b): auto_reload.eligible(...) is True iff status()['state'] == 'waiting_idle' and status()['next_in_seconds'] == 0."""
    with tempfile.TemporaryDirectory(prefix="prop-ar-") as td:
        tmp = Path(td)
        events = [
            {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
            _session_new("w1", W1, sec=1),
            _session_state("w1", running=True, status="idle", sec=2),
            {"type": "runner_revision", "session": W1, "commit": A if stale_code else B, "code_commit": A if stale_code else B, "ts": _ts(3)},
            {"type": "setting", "key": "auto_reload", "value": auto_reload_on, "ts": _ts(4)},
            {"type": "runner_config", "session": W1, "role": live_role, "codebase_memory": live_cbm, "rtk_filter": live_rtk, "mcp_servers": ["flotilla"], "ts": _ts(5)},
            {"type": "session_role", "session": W1, "role": desired_role, "ts": _ts(6)},
            {"type": "session_codebase_memory_settings", "session": W1, "codebase_memory": desired_cbm, "ts": _ts(7)},
            {"type": "session_rtk_settings", "session": W1, "rtk_filter": desired_rtk, "ts": _ts(8)},
        ]
        server, home = _make_server(tmp, events, prefix="par-")
        try:
            now_mono = 1000.0
            now_epoch = epoch(_ts(10)) + 1000.0
            link = _fake_link(
                now_mono - idle_elapsed,
                connected=connected,
                busy=busy,
                reload_work=reload_work,
            )
            if has_question:
                link.questions = {"q1": {"id": "q1"}}
            server.link = lambda n: link if n == "w1" else None
            server.last_auto_reload = None
            server.auto_reload_task = None
            server.reloading = set()
            if server_busy:
                server.busy["w1"] = "op"

            sess = server.log.board["sessions"]["w1"]
            st_val = auto_reload.status(server, "w1", sess, now_mono, now_epoch)
            elig = auto_reload.eligible(server, "w1", sess, now_mono, now_epoch)
            assert elig is (st_val["state"] == "waiting_idle" and st_val["next_in_seconds"] == 0)
        finally:
            shutil.rmtree(home, ignore_errors=True)


@given(
    auto_hibernate_on=st.booleans(),
    idle_minutes=st.integers(min_value=1, max_value=10),
    idle_elapsed_sec=st.integers(min_value=0, max_value=700),
    connected=st.booleans(),
    hibernate_safe=st.booleans(),
    busy=st.booleans(),
    has_question=st.booleans(),
    has_queue=st.booleans(),
    server_busy=st.booleans(),
)
def test_d13_property_auto_hibernate_status_eligible_equivalence(
    auto_hibernate_on,
    idle_minutes,
    idle_elapsed_sec,
    connected,
    hibernate_safe,
    busy,
    has_question,
    has_queue,
    server_busy,
):
    """D13 (property 2c): auto_hibernate.eligible(...) is True iff status()['state'] == 'waiting_idle' and status()['next_in_seconds'] == 0."""
    with tempfile.TemporaryDirectory(prefix="prop-ah-") as td:
        tmp = Path(td)
        events = [
            _session_new("w1", W1, sec=1),
            _session_state("w1", running=True, status="idle", sec=2),
            {"type": "setting", "key": "auto_hibernate", "value": auto_hibernate_on, "ts": _ts(3)},
            {"type": "setting", "key": "auto_hibernate_minutes", "value": idle_minutes, "ts": _ts(4)},
        ]
        server, home = _make_server(tmp, events, prefix="pah-")
        try:
            now_mono = 2000.0
            now_epoch = epoch(_ts(4)) + idle_elapsed_sec
            link = _fake_link(now_mono - idle_elapsed_sec, connected=connected, busy=busy)
            link.hibernate_safe = hibernate_safe
            link.input_queue = [{"kind": "user", "ref": "u1"}] if has_queue else []
            if has_question:
                link.questions = {"q1": {"id": "q1"}}
            server.link = lambda n: link if n == "w1" else None
            server.last_auto_hibernate = None
            server.auto_hibernate_task = None
            if server_busy:
                server.busy["w1"] = "op"

            sess = server.log.board["sessions"]["w1"]
            st_val = auto_hibernate.status(server, "w1", sess, now_mono, now_epoch)
            elig = auto_hibernate.eligible(server, "w1", sess, now_mono, now_epoch)
            assert elig is (st_val["state"] == "waiting_idle" and st_val["next_in_seconds"] == 0)
        finally:
            shutil.rmtree(home, ignore_errors=True)
