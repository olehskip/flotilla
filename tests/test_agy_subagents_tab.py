"""Comprehensive tests for specs/agy-subagents-tab.md (D1-D11):
Antigravity native `invoke_subagent` discovery, `transcript_full.jsonl` normalization,
incremental tailing & read-only WAL safety, usage/stats deduplication, parent turn
subagent chips, zero double-counting in Doing/Overview/phase/auto_reload, read-only
send/stop refusal, frontend AgentsTab & DoingPanel behavior, stat-cache performance,
3-arg chat_source compatibility, and Hypothesis incremental equivalence & conservation.
"""

from __future__ import annotations

import builtins
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from _driver_builders import write_jsonl, write_steps
from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from conftest import REPO
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from test_auto_reload import _fake_link, _stale_events
from test_r3_images import RED
from test_agy_doing_steps import _DOING_SSR_HARNESS
from test_sessions_table import NODE_PREAMBLE, TS_DIR
from test_starred import AUTH, cards_by_name, utc_today_t0

from flotilla import R, sdk as sdk_mod, control
from flotilla.lifecycle import auto_reload
from flotilla.coordination import sends, tool_ops
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.lifecycle.doing import claude_context
from flotilla.drivers import DRIVERS, antigravity
from flotilla.drivers.antigravity import AgySubagentTranscript, AntigravityDriver, AntigravityTranscripts, parse_agy_system_message
from flotilla.drivers.base import Driver
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.usage.prices import cost
from flotilla.server import Config, Server
from flotilla.usage.usage import combine, total_cost

FRONTEND = REPO / "frontend"
SESSIONS_DIR = FRONTEND / "src" / "entities" / "sessions"
AGENTS_TAB_TSX = SESSIONS_DIR / "AgentsTab.tsx"
DOING_PANEL_TSX = SESSIONS_DIR / "DoingPanel.tsx"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

MODEL = "gemini-4-neon-high"
CLAUDE_MODEL = "claude-opus-5-5"

STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15
STEP_GENERIC = 132

STATUS_RUNNING = 2
STATUS_DONE = 3

FIXED_MTIME = 1797372000.123
FIXED_MTIME_ISO = datetime.fromtimestamp(FIXED_MTIME, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
BASE_TS = "2026-12-15T22:00:00.000Z"


# ---- Shared isolated test helpers (tmp_path only; never touches ~/.gemini/antigravity-cli or ~/flotilla/state)


def _make_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient wired via R.flotilla with a temporary agy_home."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n", encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)

    cfg = Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist, agy_home=agy_home)
    server = Server(cfg)
    server.log.db.close()
    server.log.db = sqlite3.connect(str(cfg.state / "flotilla.db"), check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    passwd = cfg.state / "passwd"
    passwd.write_text(hash_password("pw") + "\n", encoding="utf-8")
    passwd.chmod(0o600)

    monkeypatch.setattr(R, "settings", cfg)
    monkeypatch.setattr(R, "flotilla", server)
    client = TestClient(create_app(passwd, dist))
    return server, client, agy_home


def _patch_runner_call(monkeypatch, fn) -> None:
    """Patch runner_call across all server control modules."""
    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fn)


async def _empty_tasks(srv, session, request, *args, **kwargs):
    """Simulate a runner with no active tasks."""
    return {"ok": True, "running": [], "running_delegates": [], "background_tasks": []}


def _session_state(server, name, sid, cwd, ts, running, status):
    """Record the runner state after creation, restore, switch or stop."""
    server.log.append(
        dict(
            ts=ts, type="session_state", name=name, running=running, at_shell=False, attached=False, status=status, session_id=sid, cwd=cwd
        )
    )


def _switch_to_claude(server, name, bid, previous, sid, ts):
    """Move an Antigravity conversation to a Claude session."""
    server.log.append(
        dict(
            ts=ts,
            type="session_driver",
            session=bid,
            name=name,
            from_driver="antigravity",
            driver="claude",
            model=CLAUDE_MODEL,
            effort=None,
            previous=previous,
            session_id=sid,
        )
    )


def _register_session(server, name, session_dir, agent, driver, kind, session_id, board_id, ts, running, status):
    """Record the common session metadata for native, SDK and legacy sessions."""
    bid = board_id or uuid.uuid4().hex
    sid = session_id or str(uuid.uuid4())
    session_dir.mkdir(parents=True, exist_ok=True)

    server.log.append(
        {
            "ts": ts,
            "type": "session_new",
            "id": bid,
            "name": name,
            "agent": agent,
            "driver": driver,
            "kind": kind,
            "screen": f"flotilla_{name}",
            "dir": str(session_dir),
            "session_id": sid,
            "role": "worker",
        }
    )
    _session_state(server, name, sid, str(session_dir), at(ts, 1), running, status)

    return bid, sid


def _parent_transcript(state, sid, acp_sid, records=(), model=MODEL):
    """Write the native conversation mapping and normalized parent transcript."""
    directory = state / "antigravity"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{sid}.json").write_text(json.dumps({"session_id": sid, "acp_session_id": acp_sid, "model": model}), encoding="utf-8")
    write_jsonl(directory / f"{sid}.jsonl", records)


def _add_agy_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    session_id: str | None = None,
    acp_sid: str = "acp-parent-1",
    model: str = MODEL,
    running: bool = True,
    status: str = "idle",
    cwd: Path | None = None,
    main_records: list[dict] | None = None,
    ts: str = BASE_TS,
    board_id: str | None = None,
) -> tuple[str, str]:
    """Register an Antigravity session in server.log and write state/antigravity/<sid>.{json,jsonl}."""
    bid, sid = _register_session(
        server,
        name,
        cwd if cwd is not None else tmp_path / name,
        "antigravity",
        "antigravity",
        "sdk",
        session_id,
        board_id,
        ts,
        running,
        status,
    )
    _parent_transcript(server.config.state, sid, acp_sid, main_records or [], model)
    return bid, sid


def _add_claude_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    session_id: str | None = None,
    driver: str | None = "claude",
    kind: str = "sdk",
    running: bool = True,
    status: str = "idle",
    main_records: list[dict] | None = None,
    ts: str = BASE_TS,
    board_id: str | None = None,
) -> tuple[str, str]:
    """Register a Claude SDK (driver='claude') or legacy screen (driver=None) session."""
    bid, sid = _register_session(server, name, tmp_path / name, "claude", driver, kind, session_id, board_id, ts, running, status)
    path = server.config.claude_home / "projects" / "x" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_jsonl(path, main_records or [])
    return bid, sid


def _subagents_dir(agy_home: Path, parent_acp_sid: str) -> Path:
    return agy_home / "brain" / parent_acp_sid / ".system_generated" / "subagents"


def _sub_transcript_path(agy_home: Path, sub_id: str) -> Path:
    return agy_home / "brain" / sub_id / ".system_generated" / "logs" / "transcript_full.jsonl"


def _sub_db_path(agy_home: Path, sub_id: str) -> Path:
    return agy_home / "conversations" / f"{sub_id}.db"


def _write_sub_json(
    agy_home: Path,
    parent_acp_sid: str,
    sub_id: str,
    *,
    filename: str | None = None,
    state: str = "SUBAGENT_STATE_ALIVE",
    type_name: str | None = "spec-writer",
    role: str | None = "Agy Spec Writer",
    spawn_step_index: int | None = None,
    mtime: float | None = None,
) -> Path:
    sub_dir = _subagents_dir(agy_home, parent_acp_sid)
    sub_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {"conversationId": sub_id, "state": state}
    descriptor: dict = {}
    if type_name is not None:
        descriptor["typeName"] = type_name
    if role is not None:
        descriptor["role"] = role
    if descriptor:
        payload["subagentDescriptor"] = descriptor
    if spawn_step_index is not None:
        payload["spawnStepIndex"] = spawn_step_index
    path = sub_dir / (filename or f"{sub_id}.json")
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_sub_transcript(agy_home: Path, sub_id: str, lines: list[dict | str], *, mtime: float | None = None) -> Path:
    """Write an ACP transcript, including any deliberately malformed lines."""
    return write_jsonl(_sub_transcript_path(agy_home, sub_id), lines, ensure_ascii=False, mtime=mtime)


def _write_sub_db(
    agy_home: Path, sub_id: str, rows: list[tuple[int, int, int]], *, wal_mode: bool = False, checkpoint: bool = True
) -> Path:
    """Build the native three-column conversation database."""
    return write_steps(_sub_db_path(agy_home, sub_id), rows, schema="native", wal_mode=wal_mode, checkpoint=checkpoint)


def _subagent(home, parent, sub_id, lines, *, steps=((3, STEP_PLANNER_RESPONSE, STATUS_DONE),), transcript_mtime=None, **metadata):
    """Create a child with its descriptor, conversation database and transcript."""
    _write_sub_json(home, parent, sub_id, **metadata)
    _write_sub_db(home, sub_id, list(steps))
    return _write_sub_transcript(home, sub_id, lines, mtime=transcript_mtime)


def _write_delegate(
    server: Server,
    board_id: str,
    run_id: str,
    *,
    cwd: Path,
    acp_sid: str = "acp-delegate-1",
    model: str = "gemini-2.5-pro",
    prompt_head: str = "delegate task",
    started_by: str = "agent",
    running: bool = False,
    records: list[dict] | None = None,
    ts: str = BASE_TS,
    tool_use_id: str | None = None,
) -> Path:
    """Create delegate event(s) and state/delegates/<board_id>/<run_id>.{json,jsonl}."""
    del_dir = server.config.state / "delegates" / board_id
    del_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": run_id,
        "acp_session_id": acp_sid,
        "model": model,
        "agent": "antigravity",
        "access": "full",
        "started_by": started_by,
        "prompt_head": prompt_head,
    }
    if tool_use_id is not None:
        meta["toolUseId"] = tool_use_id
    (del_dir / f"{run_id}.json").write_text(json.dumps(meta), encoding="utf-8")
    default_records = [
        user_prompt(ts, prompt_head),
        assistant(at(ts, 2), f"del-{run_id}-1", [text("delegate reply")], usage(50, 10, 0, 0), model=model),
    ]
    jsonl_path = del_dir / f"{run_id}.jsonl"
    write_jsonl(jsonl_path, records if records is not None else default_records)
    server.log.append(
        {
            "ts": ts,
            "type": "delegate_start",
            "id": run_id,
            "session": board_id,
            "agent": "antigravity",
            "model": model,
            "access": "full",
            "cwd": str(cwd),
            "prompt_head": prompt_head,
            "started_by": started_by,
            "notify_session": started_by == "agent",
            "notify_lifecycle": False,
        }
    )
    if not running:
        server.log.append({"ts": at(ts, 3), "type": "delegate_done", "id": run_id, "status": "done"})
    return jsonl_path


# ---- transcript_full.jsonl record builders


def _msg_content(sender: str, body: str, ts: str = "2026-12-15T22:00:00Z") -> str:
    return f"<SYSTEM_MESSAGE>\n[Message] timestamp={ts} sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n</SYSTEM_MESSAGE>"


def _system_sdk(step: int, content: str = "SessionStart hook boilerplate") -> dict:
    return {"step_index": step, "type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "status": "DONE", "content": content}


def _system_msg(step: int, sender: str, body: str, ts: str = "2026-12-15T22:00:00Z") -> dict:
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "created_at": ts,
        "content": _msg_content(sender, body, ts=ts),
    }


def _planner(
    step: int,
    content: str = "",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    *,
    model: str | None = MODEL,
    thinking: str | None = None,
    tool_calls: list[dict] | None = None,
    cache_read_tokens: int | None = None,
    ts: str | None = None,
) -> dict:
    """Build a planner step, preserving the distinction between absent and zero usage."""
    rec: dict = {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": content}
    optional = dict(
        model=model,
        thinking=thinking,
        tool_calls=tool_calls,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        created_at=ts,
    )
    rec.update((k, v) for k, v in optional.items() if v is not None)
    return rec


def _generic(
    step: int,
    content: str,
    *,
    status: str = "DONE",
    error: str | None = None,
    created: str = "2026-12-15T22:00:01Z",
    completed: str = "2026-12-15T22:00:02Z",
) -> dict:
    header = f"Created At: {created}\n" if status == "RUNNING" else f"Created At: {created}\nCompleted At: {completed}\n"
    rec: dict = {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "created_at": created,
        "content": header + content,
    }
    if status != "RUNNING":
        rec["completed_at"] = completed
    if error is not None:
        rec["error"] = error
    return rec


def _user_input(step: int, body: str, *, media: list[dict] | None = None, ts: str | None = None) -> dict:
    rec: dict = {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{body}\n</USER_REQUEST>",
    }
    if media is not None:
        rec["media"] = media
    if ts is not None:
        rec["created_at"] = ts
    return rec


def _error_msg(step: int, error: str, *, ts: str | None = None) -> dict:
    rec: dict = {
        "step_index": step,
        "source": "SYSTEM",
        "type": "ERROR_MESSAGE",
        "status": "DONE",
        "content": f"Error: {error}",
        "error": error,
    }
    if ts is not None:
        rec["created_at"] = ts
    return rec


def _usage_only_record(ts: str, mid: str, *, model: str, inp: int, out: int, cache_read: int = 0) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "usageOnly": True,
        "message": {
            "id": mid,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "usage": usage(inp, out, 0, cache_read),
        },
    }


def _tok_dict(inp: int, out: int, cache_read: int = 0) -> dict[str, int]:
    return {"input": inp, "output": out, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": cache_read}


# D1: Discovery and GET /api/sessions/{name}/subagents listing


def _list_subagents(client, name):
    """Require a successful response before inspecting the listing."""
    resp = client.get(f"/api/sessions/{name}/subagents", auth=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_d1_subagents_listing_running_finished_killed_mixed_delegate_pre_reload(tmp_path, monkeypatch):
    """D1: GET /api/sessions/{name}/subagents lists running, finished, killed native subagents and delegates
    sorted by (started or '', id), with exact fields even when the runner reports pre-reload empty tasks."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d1-main"
    proj_dir = tmp_path / "agy_d1"
    bid, _ = _add_agy_session(server, tmp_path, "agy_d1", acp_sid=acp_sid, cwd=proj_dir, running=True)

    # Pre-reload runner reports empty running / running_delegates / background_tasks
    async def pre_reload_tasks(srv, session, request, *args, **kwargs):
        assert request["op"] == "tasks"
        return {"ok": True, "running": [], "running_delegates": [], "background_tasks": []}

    _patch_runner_call(monkeypatch, pre_reload_tasks)

    # sub-run: ALIVE + non-terminal DB (5, 132, 2), 2 PLANNER_RESPONSE steps, open tool call at tail
    _subagent(
        agy_home,
        acp_sid,
        "sub-run",
        [
            _system_sdk(0),
            _system_msg(1, acp_sid, "Write the spec", ts="2026-12-15T22:00:01Z"),
            _planner(2, "Drafting spec sections.", 1000, 200, cache_read_tokens=4000, ts="2026-12-15T22:00:02Z"),
            _planner(
                4,
                "Inspecting chat module.",
                500,
                100,
                tool_calls=[{"name": "read_file", "args": {"Path": str(proj_dir / "flotilla" / "lifecycle" / "chat.py")}}],
                cache_read_tokens=5000,
                ts="2026-12-15T22:00:04Z",
            ),
        ],
        mtime=FIXED_MTIME + 10,
        steps=[(1, STEP_USER_INPUT, STATUS_DONE), (5, STEP_GENERIC, STATUS_RUNNING)],
    )

    # sub-run-idle-tool: running native subagent with NO open tool call -> activity is None
    _subagent(
        agy_home,
        acp_sid,
        "sub-run-no-tool",
        [
            _system_msg(1, acp_sid, "Explore files", ts="2026-12-15T22:00:05Z"),
            _planner(2, "Thinking about files.", 100, 20, ts="2026-12-15T22:00:06Z"),
        ],
        type_name="explorer",
        role="Code Explorer",
        mtime=FIXED_MTIME + 15,
        steps=[(2, STEP_GENERIC, STATUS_RUNNING)],
    )

    # sub-done: ALIVE in json, but DB last step is terminal (10, 15, 3)
    _subagent(
        agy_home,
        acp_sid,
        "sub-done",
        [_system_msg(1, acp_sid, "Review code", ts="2026-12-15T22:00:10Z"), _planner(2, "Looks good.", 300, 50, ts="2026-12-15T22:00:11Z")],
        type_name="reviewer",
        role="Code Reviewer",
        mtime=FIXED_MTIME + 20,
        steps=[(10, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    # sub-killed: KILLED in json even though DB last step is (2, 132, 2)
    _subagent(
        agy_home,
        acp_sid,
        "sub-killed",
        [
            _system_msg(1, acp_sid, "Stopped work", ts="2026-12-15T22:00:20Z"),
            _planner(2, "Interrupted.", 100, 10, ts="2026-12-15T22:00:21Z"),
        ],
        state="SUBAGENT_STATE_KILLED",
        type_name="worker",
        role="Killed Worker",
        mtime=FIXED_MTIME + 30,
        steps=[(2, STEP_GENERIC, STATUS_RUNNING)],
    )

    # Delegate d1 mixed in
    _write_delegate(server, bid, "d1", cwd=proj_dir, ts="2026-12-15T21:59:00.000Z")

    rows = _list_subagents(client, "agy_d1")
    ids = [r["id"] for r in rows]
    assert set(ids) == {"sub-run", "sub-run-no-tool", "sub-done", "sub-killed", "d1"}, ids
    assert rows == sorted(rows, key=lambda r: (r.get("started") or "", r["id"])), rows

    by_id = {r["id"]: r for r in rows}

    # Verify sub-run exact fields
    run_row = by_id["sub-run"]
    expected_tokens_dict = _tok_dict(1000 + 500, 200 + 100, 4000 + 5000)
    expected_tokens_sum = sum(expected_tokens_dict.values())
    expected_cost = cost(MODEL, expected_tokens_dict)
    expected_ctx = claude_context((MODEL, usage(500, 100, 0, 5000)))
    assert run_row["state"] == "running", run_row
    assert run_row["type"] == "spec-writer", run_row
    assert run_row["description"] == "Agy Spec Writer", run_row
    assert run_row["model"] == MODEL, run_row
    assert run_row["tokens"] == expected_tokens_sum, run_row
    assert run_row["cost_usd"] == pytest.approx(expected_cost), run_row
    assert run_row["context"] == expected_ctx, run_row
    assert run_row["steps"] >= 1, run_row
    assert run_row["latest"] is not None, run_row
    assert run_row["activity"] is not None, run_row
    assert "flotilla/lifecycle/chat.py" in json.dumps(run_row["activity"]), run_row["activity"]
    assert run_row["sends"] == [], run_row

    # Verify running subagent without open tool has activity is None
    assert by_id["sub-run-no-tool"]["state"] == "running"
    assert by_id["sub-run-no-tool"]["activity"] is None
    assert by_id["sub-run-no-tool"]["latest"] is not None

    # Verify sub-done and sub-killed
    for finished_id in ("sub-done", "sub-killed"):
        row = by_id[finished_id]
        assert row["state"] == "finished", (finished_id, row)
        assert row["activity"] is None, (finished_id, row)
        assert row["latest"] is None, (finished_id, row)

    # Delegate d1 remains present with delegate kind
    assert by_id["d1"].get("kind") == "delegate", by_id["d1"]


def test_d1_stopped_session_marks_running_subagent_finished(tmp_path, monkeypatch):
    """D1: when the parent Antigravity session is stopped (running is False), sub-run is still listed
    and reports state == 'finished' and latest is None."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d1-stopped"
    _add_agy_session(server, tmp_path, "agy_stop", acp_sid=acp_sid, running=False, status="unknown")

    _subagent(
        agy_home,
        acp_sid,
        "sub-run",
        [_system_msg(1, acp_sid, "Run while parent stops"), _planner(2, "Working...", 100, 20)],
        role="Writer",
        steps=[(5, STEP_GENERIC, STATUS_RUNNING)],
    )

    rows = {r["id"]: r for r in _list_subagents(client, "agy_stop")}
    assert "sub-run" in rows
    assert rows["sub-run"]["state"] == "finished", rows["sub-run"]
    assert rows["sub-run"]["latest"] is None, rows["sub-run"]
    assert rows["sub-run"]["activity"] is None, rows["sub-run"]


def test_d1_runner_background_tasks_marks_subagent_running(tmp_path, monkeypatch):
    """D1: when runner op:tasks reports {'id': 'subagent:sub-run', 'kind': 'subagent', ...} in background_tasks,
    sub-run reports state == 'running'."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d1-bg"
    _add_agy_session(server, tmp_path, "agy_bg", acp_sid=acp_sid, running=True)

    _subagent(
        agy_home,
        acp_sid,
        "sub-run",
        [_system_msg(1, acp_sid, "Still active in runner"), _planner(2, "Finishing up.")],
        role="Writer",
        steps=[(10, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    async def tasks_with_bg(srv, session, request, *args, **kwargs):
        return {
            "ok": True,
            "running": [],
            "running_delegates": [],
            "background_tasks": [
                {
                    "id": "subagent:sub-run",
                    "kind": "subagent",
                    "command": "Writer (spec-writer)",
                    "waits_for": None,
                    "started_at": FIXED_MTIME_ISO,
                }
            ],
        }

    _patch_runner_call(monkeypatch, tasks_with_bg)

    rows = {r["id"]: r for r in _list_subagents(client, "agy_bg")}
    assert rows["sub-run"]["state"] == "running", rows["sub-run"]


def test_d1_subagent_discovered_before_transcript_exists(tmp_path, monkeypatch):
    """D1: if sub-new.json exists before transcript_full.jsonl is created, sub-new still appears with
    state == 'running', started and updated from sub-new.json's mtime, tokens == 0, cost_usd == 0."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d1-new"
    _add_agy_session(server, tmp_path, "agy_new", acp_sid=acp_sid, running=True)

    _patch_runner_call(monkeypatch, _empty_tasks)

    _write_sub_json(
        agy_home, acp_sid, "sub-new", state="SUBAGENT_STATE_ALIVE", type_name="implementer", role="Fresh Subagent", mtime=FIXED_MTIME
    )
    _write_sub_db(agy_home, "sub-new", [(1, STEP_GENERIC, STATUS_RUNNING)])
    assert not _sub_transcript_path(agy_home, "sub-new").exists()

    rows = {r["id"]: r for r in _list_subagents(client, "agy_new")}
    assert "sub-new" in rows, rows
    row = rows["sub-new"]
    assert row["state"] == "running", row
    assert row["type"] == "implementer", row
    assert row["description"] == "Fresh Subagent", row
    assert row["started"] == FIXED_MTIME_ISO, row
    assert row["updated"] == FIXED_MTIME_ISO, row
    assert row["tokens"] == 0, row
    assert row["cost_usd"] == 0, row


def test_d1_delegate_precedence_corrupt_json_and_path_traversal_skipped(tmp_path, monkeypatch):
    """D1: native subagent colliding with delegate ID is skipped (delegate takes precedence);
    corrupt/non-dict JSON and path-traversal conversationId are skipped without hiding valid siblings."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d1-edge"
    proj_dir = tmp_path / "agy_edge"
    bid, _ = _add_agy_session(server, tmp_path, "agy_edge", acp_sid=acp_sid, cwd=proj_dir, running=True)

    _patch_runner_call(monkeypatch, _empty_tasks)

    # Delegate d1
    _write_delegate(server, bid, "d1", cwd=proj_dir, prompt_head="real delegate prompt")
    # Native subagent with colliding ID 'd1' -> must be skipped
    _write_sub_json(agy_home, acp_sid, "d1", type_name="fake-native", role="Should Not Shadow Delegate")
    _write_sub_transcript(agy_home, "d1", [_system_msg(1, acp_sid, "shadowed")])

    # Corrupt JSON, non-dict JSON, and path-traversal IDs
    sub_dir = _subagents_dir(agy_home, acp_sid)
    (sub_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (sub_dir / "nondict.json").write_text(json.dumps(["a", "list"]), encoding="utf-8")
    for i, unsafe in enumerate(("../escape", "a/b", "a\\b", ".."), 1):
        _write_sub_json(agy_home, acp_sid, unsafe, filename=f"trav{i}.json", role=f"Escape {i}")

    # Valid sibling subagent must still be discovered
    _subagent(
        agy_home,
        acp_sid,
        "sub-valid",
        [_system_msg(1, acp_sid, "valid sibling")],
        type_name="verifier",
        role="Valid Sibling",
        steps=[(5, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    by_id = {r["id"]: r for r in _list_subagents(client, "agy_edge")}
    assert set(by_id) == {"d1", "sub-valid"}, by_id
    assert by_id["d1"].get("kind") == "delegate", by_id["d1"]
    assert by_id["d1"]["description"] != "Should Not Shadow Delegate", by_id["d1"]
    assert by_id["sub-valid"]["description"] == "Valid Sibling", by_id["sub-valid"]


# D2: Normalization of transcript_full.jsonl into GET .../subagents/{agent}/chat


def test_d2_parse_agy_system_message_unit():
    """D2 / Interface: parse_agy_system_message handles SYSTEM_SDK, missing/non-string content,
    parent sender -> ('user', body), and system or '<sub_id>/' sender -> ('notice', first_non_empty_line)."""
    sub_id = "sub-unit-1"
    parent_acp = "acp-parent-99"

    assert parse_agy_system_message(_system_sdk(0), sub_id) is None
    assert parse_agy_system_message({"type": "SYSTEM_MESSAGE", "source": "SYSTEM"}, sub_id) is None
    assert parse_agy_system_message({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": 123}, sub_id) is None
    assert (
        parse_agy_system_message({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "plain text without envelope"}, sub_id) is None
    )

    parent_rec = _system_msg(1, parent_acp, "Inspect the parser\nCheck line 42")
    assert parse_agy_system_message(parent_rec, sub_id) == ("user", "Inspect the parser\nCheck line 42")

    task_rec = _system_msg(6, f"{sub_id}/task-5", f'\n\nTask id "{sub_id}/task-5" finished with result:\nCommand exited with code 0')
    assert parse_agy_system_message(task_rec, sub_id) == ("notice", f'Task id "{sub_id}/task-5" finished with result:')

    sys_rec = _system_msg(7, "system", "\nTimer fired\nExtra details")
    assert parse_agy_system_message(sys_rec, sub_id) == ("notice", "Timer fired")


@pytest.mark.parametrize(
    "step,sender,body,adjacent,kind",
    [
        (1, "acp-parent-inner", "Inspect the envelope:\n<SYSTEM_MESSAGE>\ninner\n</SYSTEM_MESSAGE>", False, "user"),
        (2, "acp-parent-inner", "Quoted closing tag </SYSTEM_MESSAGE>", False, "user"),
        (3, "acp-parent-inner", "Quoted closing tag </SYSTEM_MESSAGE>", True, "user"),
        (4, "system", "System line ending with </SYSTEM_MESSAGE>", False, "notice"),
    ],
    ids=["multiline", "inline", "adjacent", "notice"],
)
def test_d2_parse_agy_system_message_preserves_inner_closing_tag(step, sender, body, adjacent, kind):
    """D2: strip only the outer wrapper and preserve every inner closing tag."""
    sub_id = "sub-inner-tag"
    record = _system_msg(step, sender, body)
    if adjacent:
        record["content"] = record["content"].removesuffix("\n</SYSTEM_MESSAGE>") + "</SYSTEM_MESSAGE>"
    assert parse_agy_system_message(record, sub_id) == (kind, body)


def test_d2_full_9_step_normalization_chat_route_queries_and_images_404(tmp_path, monkeypatch):
    """D2: all 9 steps of transcript_full.jsonl normalize into exact chat items in order, without reading
    arbitrary file:// media from disk; ?after=, ?q=, ?around=, ?since=, and /images/0 -> 404 all work."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d2-parent"
    sub_id = "sub-d2-full"
    proj_dir = tmp_path / "proj_d2"
    _add_agy_session(server, tmp_path, "agy_d2", acp_sid=acp_sid, cwd=proj_dir, running=True)

    # Real PNG file on disk to prove USER_INPUT never reads file:// media URIs from disk
    secret_png = tmp_path / "secret.png"
    secret_png.write_bytes(RED)

    _subagent(
        agy_home,
        acp_sid,
        sub_id,
        [
            _system_sdk(0, "SessionStart hook boilerplate that must never appear"),
            _system_msg(1, acp_sid, "Inspect the parser\nCheck line 42", ts="2026-12-15T22:00:00Z"),
            _planner(
                2,
                "Reading file now.",
                1000,
                200,
                cache_read_tokens=4000,
                thinking="Checking parser structure.",
                tool_calls=[{"name": "read_file", "args": {"Path": str(proj_dir / "flotilla" / "lifecycle" / "chat.py")}}],
                ts="2026-12-15T22:00:01Z",
            ),
            _generic(3, "Showing lines 1-10", status="DONE"),
            _planner(
                4, "", model=None, tool_calls=[{"name": "run_command", "args": {"CommandLine": "pytest -q"}}], ts="2026-12-15T22:00:03Z"
            ),
            _generic(5, f"Tool is running as a background task with task id: {sub_id}/task-5", status="RUNNING"),
            _system_msg(
                6,
                f"{sub_id}/task-5",
                f'Task id "{sub_id}/task-5" finished with result:\nCommand exited with code 0',
                ts="2026-12-15T22:00:10Z",
            ),
            _planner(7, "All checks passed.", 500, 100, tool_calls=[], cache_read_tokens=5000, ts="2026-12-15T22:00:12Z"),
            _error_msg(8, "quota exceeded", ts="2026-12-15T22:00:13Z"),
            _user_input(9, "One more check", media=[{"mime_type": "image/png", "uri": secret_png.as_uri()}], ts="2026-12-15T22:00:15Z"),
        ],
        type_name="tester",
        role=None,
        steps=[(10, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    chat_url = f"/api/sessions/agy_d2/subagents/{sub_id}/chat"
    resp = client.get(f"{chat_url}?limit=1000", auth=AUTH)
    assert resp.status_code == 200, resp.text
    page = resp.json()
    items = page["items"]

    # Step 0 must not appear anywhere and must not become description
    assert not any("SessionStart hook boilerplate" in json.dumps(it) for it in items), items
    subs = {r["id"]: r for r in client.get("/api/sessions/agy_d2/subagents", auth=AUTH).json()}
    assert "SessionStart hook boilerplate" not in (subs[sub_id].get("description") or "")

    # Exact item sequence:
    # 0: user (step 1)
    # 1: thinking (step 2)
    # 2: assistant (step 2)
    # 3: tool read_file (step 2+3)
    # 4: tool run_command (step 4+5)
    # 5: turn (closed before step 6 notice)
    # 6: notice (step 6)
    # 7: assistant (step 7)
    # 8: assistant (step 8 error)
    # 9: turn (closed before step 9 user_input)
    # 10: user (step 9)
    kinds = [it["kind"] for it in items]
    assert kinds == ["user", "thinking", "assistant", "tool", "tool", "turn", "notice", "assistant", "assistant", "turn", "user"], items

    assert items[0]["text"] == "Inspect the parser\nCheck line 42"
    assert items[1]["text"] == "Checking parser structure."
    assert items[2]["text"] == "Reading file now."
    assert items[3]["id"] == f"agy_{sub_id}_2_0"
    assert items[3]["tool"] == "File flotilla/lifecycle/chat.py"
    assert items[3]["result"] == "Showing lines 1-10"
    assert items[3]["error"] is False
    assert items[4]["id"] == f"agy_{sub_id}_4_0"
    assert items[4]["tool"] == "pytest -q"
    assert items[4]["result"] == f"Tool is running as a background task with task id: {sub_id}/task-5"
    assert items[4]["error"] is False

    # Turn 1 (closed before step 6 notice)
    t1 = items[5]
    assert t1["open"] is False
    assert t1["calls"] is not None and t1["calls"] >= 1
    assert t1["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(1000, 200, 4000)))
    assert t1["context"] == 5000
    assert t1["tokens"] == 5200

    # Step 6 notice
    assert items[6]["text"] == f'Task id "{sub_id}/task-5" finished with result:'
    # Step 7 assistant
    assert items[7]["text"] == "All checks passed."
    # Step 8 ERROR_MESSAGE (SYNTHETIC model so cost_usd stays non-null)
    assert items[8]["text"] == "⚠ quota exceeded"
    t2 = items[9]
    assert t2["open"] is False
    assert t2["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(500, 100, 5000)))

    # Step 9 USER_INPUT without reading file:// media from disk
    assert items[10]["text"] == "One more check"
    assert not items[10].get("images"), items[10]

    # Image endpoint returns 404 (including on step 9 which had a file:// media URI)
    assert client.get(f"{chat_url}/0/images/0", auth=AUTH).status_code == 404
    assert client.get(f"{chat_url}/10/images/0", auth=AUTH).status_code == 404

    # Usage cost_usd must stay non-null (SYNTHETIC ignored, never poisoned by "antigravity")
    usage_body = client.get("/api/sessions/agy_d2/usage", auth=AUTH).json()
    sub_u = next(s for s in usage_body["subagents"] if s["id"] == sub_id)
    assert sub_u["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(1500, 300, 9000)))

    # ?after=N
    after_page = client.get(f"{chat_url}?after=6&limit=100", auth=AUTH).json()
    assert after_page["from"] == 6
    assert [it["kind"] for it in after_page["items"]] == kinds[6:]

    # ?q= search
    search_resp = client.get(f"{chat_url}?q=All+checks", auth=AUTH)
    assert search_resp.status_code == 200, search_resp.text
    search_body = search_resp.json()
    assert [(m["index"], m["kind"]) for m in search_body["matches"]] == [(7, "assistant")], search_body

    # ?around= and ?since=
    around_resp = client.get(f"{chat_url}?around=3&limit=5", auth=AUTH)
    assert around_resp.status_code == 200, around_resp.text
    assert any(it.get("id") == f"agy_{sub_id}_2_0" for it in around_resp.json()["items"])

    since_resp = client.get(f"{chat_url}?since=2026-12-15T22:00:10Z&limit=20", auth=AUTH)
    assert since_resp.status_code == 200, since_resp.text
    assert len(since_resp.json()["items"]) >= 1

    # Direct relative Path with cwd="" produces exact "File flotilla/lifecycle/chat.py"
    direct_path = tmp_path / "direct_rel.jsonl"
    write_jsonl(direct_path, [_planner(2, tool_calls=[{"name": "read_file", "args": {"Path": "flotilla/lifecycle/chat.py"}}])])
    tr = AgySubagentTranscript(direct_path, "sub-rel", cwd="")
    tr.update(None)
    assert tr.chat.items[0]["tool"] == "File flotilla/lifecycle/chat.py"


def test_d2_tokenless_planner_preserves_context_and_never_poisons_cost(tmp_path):
    """D2: tokenless PLANNER_RESPONSE omits usage, falls back to last model or SYNTHETIC (never 'antigravity'),
    preserves meta['context'] from last tokenized step, and keeps cost_usd non-null."""
    # Case 1: tokenized step followed by tokenless step
    p1 = tmp_path / "tok_then_tokenless.jsonl"
    write_jsonl(p1, [_planner(2, "first", 1000, 200, cache_read_tokens=4000), _planner(4, "tokenless follow-up", model=None)])
    tr1 = AgySubagentTranscript(p1, "sub-tok1")
    tr1.update(None)
    expected_ctx = claude_context((MODEL, usage(1000, 200, 0, 4000)))
    assert tr1.meta["context"] == expected_ctx, tr1.meta
    assert tr1.meta["model"] == MODEL, tr1.meta
    u1 = tr1.usage.result()
    assert u1["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(1000, 200, 4000))), u1
    assert "antigravity" not in u1["by_model"], u1["by_model"]

    # Case 2: only tokenless step with no prior model -> falls back to SYNTHETIC, cost_usd == 0 (not None)
    p2 = tmp_path / "only_tokenless.jsonl"
    write_jsonl(p2, [_planner(2, "bare reply", model=None)])
    tr2 = AgySubagentTranscript(p2, "sub-tok2")
    tr2.update(None)
    u2 = tr2.usage.result()
    assert u2["cost_usd"] == 0, u2
    assert "antigravity" not in u2["by_model"], u2["by_model"]


def test_d2_unfinished_tail_tool_orphaned_close_and_error_invalid_generic(tmp_path):
    """D2: unfinished tail tool stays open (result is None, error is False) and surfaces in watch last_activity;
    non-GENERIC at result_step or higher step closes orphaned tool as ('ended', True); ERROR and INVALID GENERIC
    mark error=True and fall back to error text when content is empty."""
    sub_id = "sub-tools"
    path = tmp_path / "tools.jsonl"

    # 1. Unfinished tail tool
    write_jsonl(
        path, [_planner(2, tool_calls=[{"name": "run_command", "args": {"CommandLine": "sleep 60"}}], input_tokens=100, output_tokens=20)]
    )
    tr = AgySubagentTranscript(path, sub_id)
    tr.update(None)
    tools = [it for it in tr.chat.items if it["kind"] == "tool"]
    assert len(tools) == 1
    assert tools[0]["result"] is None and tools[0]["error"] is False, tools[0]
    assert tr.watch.item(sub_id)["last_activity"] is not None
    assert "sleep 60" in json.dumps(tr.watch.item(sub_id)["last_activity"])

    # 2. Non-GENERIC step arriving at result_step (3) closes orphaned tool with result='ended', error=True
    write_jsonl(path, [_planner(3, "Moved on.", tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo two"}}])], append=True)
    tr.update(None)
    tools = [it for it in tr.chat.items if it["kind"] == "tool"]
    assert tools[0]["result"] == "ended" and tools[0]["error"] is True, tools[0]
    assert tools[1]["result"] is None and tools[1]["error"] is False, tools[1]

    # 3. Skipping result_step (4) and receiving step 5 (> result_step) closes tools[1] as ('ended', True)
    write_jsonl(
        path,
        [
            _planner(
                5,
                tool_calls=[
                    {"name": "run_command", "args": {"CommandLine": "bad1"}},
                    {"name": "run_command", "args": {"CommandLine": "bad2"}},
                ],
            ),
            _generic(6, "", status="ERROR", error="permission denied"),
            _generic(7, "", status="INVALID", error="bad schema"),
        ],
        append=True,
    )
    tr.update(None)
    tools = [it for it in tr.chat.items if it["kind"] == "tool"]
    assert len(tools) == 4, tools
    assert tools[1]["result"] == "ended" and tools[1]["error"] is True, tools[1]
    assert tools[2]["result"] == "permission denied" and tools[2]["error"] is True, tools[2]
    assert tools[3]["result"] == "bad schema" and tools[3]["error"] is True, tools[3]


def test_d2_tail_open_reflects_running_finished_and_stopped(tmp_path, monkeypatch):
    """D2: tail turn item has open=True when session is running and subagent meta['finished'] is False,
    and open=False once finished or when parent session is stopped."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d2-tail"
    sub_id = "sub-tail"
    _, sid = _add_agy_session(server, tmp_path, "agy_tail", acp_sid=acp_sid, running=True)

    _subagent(
        agy_home,
        acp_sid,
        sub_id,
        [_system_msg(1, acp_sid, "do work"), _planner(2, "working", 100, 20)],
        steps=[(2, STEP_GENERIC, STATUS_RUNNING)],
    )

    # Running session + unfinished subagent -> tail open=True
    chat_url = f"/api/sessions/agy_tail/subagents/{sub_id}/chat"
    p_running = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert p_running["items"][-1]["kind"] == "turn"
    assert p_running["items"][-1]["open"] is True, p_running["items"]

    # Finish subagent DB -> tail open=False
    _write_sub_db(agy_home, sub_id, [(3, STEP_PLANNER_RESPONSE, STATUS_DONE)])
    # Ensure DB mtime changes even within same tick
    db_p = _sub_db_path(agy_home, sub_id)
    st_db = db_p.stat()
    os.utime(db_p, (st_db.st_atime + 2, st_db.st_mtime + 2))

    p_finished = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert p_finished["items"][-1]["kind"] == "turn"
    assert p_finished["items"][-1]["open"] is False, p_finished["items"]

    # Revert DB to running, but stop parent session -> tail open=False
    _write_sub_db(agy_home, sub_id, [(4, STEP_GENERIC, STATUS_RUNNING)])
    st_db2 = db_p.stat()
    os.utime(db_p, (st_db2.st_atime + 4, st_db2.st_mtime + 4))
    _session_state(server, "agy_tail", sid, str(tmp_path / "agy_tail"), at(BASE_TS, 10), False, "unknown")
    p_stopped = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert p_stopped["items"][-1]["kind"] == "turn"
    assert p_stopped["items"][-1]["open"] is False, p_stopped["items"]


# D3: Incremental tailing, truncation/restart recovery, and read-only safety


def test_d3_incremental_tailing_truncation_recovery_and_malformed_lines(tmp_path, monkeypatch):
    """D3: appending new steps updates incrementally without duplication/double-counting;
    duplicate/out-of-order/blank/malformed lines are skipped; truncation resets cleanly from byte 0."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d3"
    sub_id = "sub-d3"
    _add_agy_session(server, tmp_path, "agy_d3", acp_sid=acp_sid, running=True)

    _patch_runner_call(monkeypatch, _empty_tasks)

    _subagent(
        agy_home,
        acp_sid,
        sub_id,
        [_system_msg(1, acp_sid, "Initial task"), _planner(2, "Step one done.", 100, 30, cache_read_tokens=200)],
        type_name="worker",
        role="Tailing Worker",
        steps=[(2, STEP_GENERIC, STATUS_RUNNING)],
    )

    chat_url = f"/api/sessions/agy_d3/subagents/{sub_id}/chat"

    def current_row():
        """Fetch the refreshed row after a transcript change."""
        return next(r for r in _list_subagents(client, "agy_d3") if r["id"] == sub_id)

    chat1 = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert [it["text"] for it in chat1["items"] if it["kind"] == "assistant"] == ["Step one done."]
    row1 = current_row()
    assert row1["tokens"] == 330

    # Append blank lines, malformed JSON, duplicate step 2, out-of-order step 1, and valid new step 3
    write_jsonl(
        _sub_transcript_path(agy_home, sub_id),
        [
            "\n",
            "   \n",
            "{broken json line\n",
            _planner(2, "DUPLICATE", 9999, 9999),
            _planner(1, "OUT OF ORDER", 8888, 8888),
            _planner(3, "Step two done.", 50, 20, cache_read_tokens=100),
        ],
        append=True,
        ensure_ascii=False,
    )

    chat2 = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert [it["text"] for it in chat2["items"] if it["kind"] == "assistant"] == ["Step one done.", "Step two done."]
    row2 = current_row()
    assert row2["tokens"] == 330 + 170

    # Truncate / replace with shorter fresh content -> resets cleanly from byte 0
    _write_sub_transcript(agy_home, sub_id, [_system_msg(1, acp_sid, "Restarted task"), _planner(2, "Fresh start.", 10, 5)])
    chat3 = client.get(f"{chat_url}?limit=100", auth=AUTH).json()
    assert [it["text"] for it in chat3["items"] if it["kind"] == "assistant"] == ["Fresh start."]
    row3 = current_row()
    assert row3["tokens"] == 15


def test_d3_readonly_safety_writable_wal_dir_and_chmod_555_444(tmp_path):
    """D3: AntigravityTranscripts.update() creates zero -shm/-wal sidecars on a writable WAL-mode DB dir,
    and succeeds without error on a read-only 0o555 agy_home tree with 0o444 WAL-mode DBs."""
    state = tmp_path / "state"
    sid = "sess-ro"
    acp_sid = "acp-ro"
    _parent_transcript(state, sid, acp_sid)

    # Case A: Writable WAL-mode DB dir with NO -wal/-shm sidecars
    agy_writable = tmp_path / "agy_writable"
    _write_sub_json(agy_writable, acp_sid, "sub-wal")
    _write_sub_transcript(agy_writable, "sub-wal", [_system_msg(1, acp_sid, "wal test"), _planner(2, "ok", 10, 5)])
    db_w = _write_sub_db(agy_writable, "sub-wal", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)], wal_mode=True, checkpoint=True)
    # Remove any -wal/-shm left by sqlite3 setup so we verify update() never creates them
    for suffix in ("-wal", "-shm"):
        Path(str(db_w) + suffix).unlink(missing_ok=True)
    assert not Path(str(db_w) + "-wal").exists()
    assert not Path(str(db_w) + "-shm").exists()

    def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
        out = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                st_p = p.stat()
                out[str(p.relative_to(root))] = (st_p.st_mtime_ns, st_p.st_size)
        return out

    before_w = snapshot_tree(agy_writable)
    tr_w = AntigravityTranscripts(state, sid, agy_home=agy_writable)
    tr_w.update(None)
    tr_w.update(None)
    after_w = snapshot_tree(agy_writable)
    assert after_w == before_w, (before_w, after_w)
    assert not Path(str(db_w) + "-wal").exists()
    assert not Path(str(db_w) + "-shm").exists()
    assert "sub-wal" in tr_w.subagents
    assert tr_w.subagents["sub-wal"].meta["finished"] is True

    # Case B: Read-only 0o555 agy_home directory tree with 0o444 WAL-mode DBs (both without and with -wal)
    agy_ro = tmp_path / "agy_ro"
    _write_sub_json(agy_ro, acp_sid, "sub-ro-clean")
    _write_sub_transcript(agy_ro, "sub-ro-clean", [_system_msg(1, acp_sid, "ro clean"), _planner(2, "clean", 20, 10)])
    db_ro1 = _write_sub_db(agy_ro, "sub-ro-clean", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)], wal_mode=True, checkpoint=True)
    for suffix in ("-wal", "-shm"):
        Path(str(db_ro1) + suffix).unlink(missing_ok=True)

    _write_sub_json(agy_ro, acp_sid, "sub-ro-wal")
    _write_sub_transcript(agy_ro, "sub-ro-wal", [_system_msg(1, acp_sid, "ro with wal"), _planner(2, "wal", 30, 10)])
    _write_sub_db(agy_ro, "sub-ro-wal", [(2, STEP_GENERIC, STATUS_RUNNING)], wal_mode=True, checkpoint=False)
    # Keep -wal file (if created) and make everything strictly read-only
    all_files = [p for p in agy_ro.rglob("*") if p.is_file()]
    all_dirs = sorted([agy_ro, *[p for p in agy_ro.rglob("*") if p.is_dir()]], key=lambda p: len(p.parts), reverse=True)
    try:
        for f in all_files:
            f.chmod(0o444)
        for d in all_dirs:
            d.chmod(0o555)

        tr_ro = AntigravityTranscripts(state, sid, agy_home=agy_ro)
        tr_ro.update(None)
        assert {"sub-ro-clean", "sub-ro-wal"} <= set(tr_ro.subagents), tr_ro.subagents
        assert tr_ro.subagents["sub-ro-clean"].meta["finished"] is True
        assert tr_ro.subagents["sub-ro-clean"].usage.result()["tokens"]["input"] == 20
        assert tr_ro.subagents["sub-ro-wal"].usage.result()["tokens"]["input"] == 30
    finally:
        for d in reversed(all_dirs):
            d.chmod(0o755)
        for f in all_files:
            f.chmod(0o644)


# D4: Usage & stats accounting with zero double-counting


def test_d4_usage_route_breakdown_zero_overlap_and_sequential_model_time(tmp_path, monkeypatch):
    """D4: GET /api/sessions/{name}/usage includes native subagents with exact tokens/cost/times,
    keeps parent session on its own usageOnly records with zero overlap, total == combine([session, *subagents]),
    and sequentialModelTime prevents double-counting model_s on consecutive PLANNER_RESPONSE steps."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d4"
    t0 = "2026-12-15T22:00:00.000Z"

    parent_records = [
        user_prompt(t0, "run subagents"),
        _usage_only_record(at(t0, 2), "parent-u1", model=MODEL, inp=2000, out=300, cache_read=1000),
    ]
    _add_agy_session(server, tmp_path, "agy_d4", acp_sid=acp_sid, main_records=parent_records)

    # sub-a: consecutive PLANNER_RESPONSE steps at t+2, t+7, t+11 after user at t+0 -> model_s == 2 + 5 + 4 = 11.0
    _subagent(
        agy_home,
        acp_sid,
        "sub-a",
        [
            _system_msg(1, acp_sid, "task A", ts=t0),
            _planner(2, "part 1", 400, 40, cache_read_tokens=100, ts=at(t0, 2)),
            _planner(3, "part 2", 500, 50, cache_read_tokens=200, ts=at(t0, 7)),
            _planner(4, "part 3", 600, 60, cache_read_tokens=300, ts=at(t0, 11)),
        ],
        type_name="a",
        role="Sub A",
        steps=[(5, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    # sub-b: tool call + result for tools_s and tools dict
    _subagent(
        agy_home,
        acp_sid,
        "sub-b",
        [
            _system_msg(1, acp_sid, "task B", ts=t0),
            _planner(
                2,
                tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo ok"}}],
                input_tokens=100,
                output_tokens=20,
                ts=at(t0, 2),
            ),
            _generic(3, "ok", status="DONE", created=at(t0, 2), completed=at(t0, 5)),
            _planner(4, "done B", 100, 10, ts=at(t0, 7)),
        ],
        type_name="b",
        role="Sub B",
        steps=[(5, STEP_PLANNER_RESPONSE, STATUS_DONE)],
    )

    resp = client.get("/api/sessions/agy_d4/usage", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Parent session counts ONLY its own usageOnly records
    assert body["session"]["tokens"] == _tok_dict(2000, 300, 1000), body["session"]
    assert body["session"]["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(2000, 300, 1000)))

    subs_by_id = {s["id"]: s for s in body["subagents"]}
    assert set(subs_by_id) == {"sub-a", "sub-b"}, subs_by_id

    sub_a = subs_by_id["sub-a"]
    assert sub_a["tokens"] == _tok_dict(1500, 150, 600), sub_a
    assert sub_a["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(1500, 150, 600))), sub_a
    assert MODEL in sub_a["by_model"], sub_a
    assert sub_a["model_s"] == pytest.approx(11.0), sub_a  # 2 + 5 + 4 (not double-counted 2 + 7 + 11 = 20)
    assert sub_a["tools_s"] == 0, sub_a
    assert sub_a["wall_s"] >= 11.0, sub_a

    sub_b = subs_by_id["sub-b"]
    assert sub_b["tokens"] == _tok_dict(200, 30, 0), sub_b
    assert sub_b["cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(200, 30, 0))), sub_b
    assert sum(v["calls"] for v in sub_b["tools"].values()) == 1, sub_b["tools"]
    assert sub_b["tools_s"] == pytest.approx(3.0), sub_b

    # total == combine([session, *subagents]) with zero overlap
    expected_total = combine([body["session"], *body["subagents"]])
    assert body["total"]["tokens"] == expected_total["tokens"]
    assert body["total"]["tokens"] == _tok_dict(2000 + 1500 + 200, 300 + 150 + 30, 1000 + 600)
    assert body["total"]["cost_usd"] == pytest.approx(expected_total["cost_usd"])


def test_d4_multi_conversation_merge_usage_and_stats_zero_double_counting(tmp_path, monkeypatch):
    """D4: across snapshot restore sharing the same sub_id and across driver switch (antigravity -> claude),
    Server.merge_usage and GET /api/stats count each agy_<sub_id>_<step> message ID at most once."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    acp_sid = "acp-shared"

    # Session 1: snapshot restore where s1 and s2 share the same acp_sid -> same sub_id
    bid1, s1 = _add_agy_session(
        server,
        tmp_path,
        "agy_restore",
        session_id="conv-r1",
        acp_sid=acp_sid,
        main_records=[_usage_only_record(at(today, 10), "m-r1", model=MODEL, inp=100, out=10)],
        ts=today,
    )
    s2 = "conv-r2"
    _parent_transcript(server.config.state, s2, acp_sid, [_usage_only_record(at(today, 20), "m-r2", model=MODEL, inp=200, out=20)])
    server.log.append(
        {
            "ts": at(today, 15),
            "type": "session_conversation",
            "session": bid1,
            "name": "agy_restore",
            "previous": s1,
            "session_id": s2,
            "reason": "restore",
            "snapshot": None,
            "restored_from": "v1",
        }
    )
    _session_state(server, "agy_restore", s2, str(tmp_path / "agy_restore"), at(today, 16), True, "idle")

    _subagent(
        agy_home,
        acp_sid,
        "sub-shared",
        [_system_msg(1, acp_sid, "shared work", ts=at(today, 11)), _planner(2, "done", 500, 50, cache_read_tokens=100, ts=at(today, 12))],
    )

    # Session 2: driver switch antigravity -> claude
    bid2, sw_agy = _add_agy_session(
        server,
        tmp_path,
        "agy_to_claude",
        session_id="conv-sw-agy",
        acp_sid="acp-sw",
        main_records=[_usage_only_record(at(today, 30), "m-sw-a", model=MODEL, inp=50, out=5)],
        ts=today,
    )
    _subagent(
        agy_home,
        "acp-sw",
        "sub-sw",
        [_system_msg(1, "acp-sw", "pre-switch sub", ts=at(today, 31)), _planner(2, "ok", 300, 30, ts=at(today, 32))],
    )

    sw_cl = "conv-sw-cl"
    cl_path = server.config.claude_home / "projects" / "x" / f"{sw_cl}.jsonl"
    write_jsonl(
        cl_path,
        [
            user_prompt(at(today, 40), "continue in claude"),
            assistant(at(today, 41), "cl-m1", [text("resumed")], usage(40, 15, 0, 0), model=CLAUDE_MODEL),
        ],
    )
    _switch_to_claude(server, "agy_to_claude", bid2, sw_agy, sw_cl, at(today, 35))
    _session_state(server, "agy_to_claude", sw_cl, str(tmp_path / "agy_to_claude"), at(today, 36), True, "idle")

    # Refresh usage for both sessions via HTTP and Server.merge_usage
    u_restore = client.get("/api/sessions/agy_restore/usage", auth=AUTH).json()
    # sub-shared counted ONCE (500 in, 50 out, 100 cache_read), not twice!
    assert u_restore["total"]["tokens"] == _tok_dict(100 + 200 + 500, 10 + 20 + 50, 100), u_restore
    assert [s["id"] for s in u_restore["subagents"]].count("sub-shared") == 1, u_restore["subagents"]

    u_switch = client.get("/api/sessions/agy_to_claude/usage", auth=AUTH).json()
    assert u_switch["total"]["tokens"] == _tok_dict(50 + 300 + 40, 5 + 30 + 15, 0), u_switch

    # Verify Server.merge_usage directly and populate cached_usage for GET /api/stats
    server.merge_usage("agy_restore", [server.transcripts[s1], server.transcripts[s2]])
    merged_restore = server.cached_usage("agy_restore")
    assert merged_restore["total"]["tokens"] == _tok_dict(800, 80, 100), merged_restore

    server.merge_usage("agy_to_claude", [server.transcripts[sw_agy], server.transcripts[sw_cl]])
    merged_switch = server.cached_usage("agy_to_claude")
    assert merged_switch["total"]["tokens"] == _tok_dict(390, 50, 0), merged_switch

    # GET /api/stats reflects the exact deduplicated totals
    stats = client.get("/api/stats?days=1", auth=AUTH).json()
    by_name = {s["name"]: s for s in stats.get("sessions", [])}
    assert by_name["agy_restore"]["tokens"] == _tok_dict(800, 80, 100), by_name["agy_restore"]
    assert by_name["agy_to_claude"]["tokens"] == _tok_dict(390, 50, 0), by_name["agy_to_claude"]


# D5: Parent main chat turn subagent chips (add_turn_subagents / turn_updates)


def test_d5_parent_chat_turn_subagent_chips_and_turn_updates(tmp_path, monkeypatch):
    """D5: parent chat turn with two parallel Run invoke_subagent calls (agy_<acp>_100_0, agy_<acp>_100_1)
    attaches subagents=2 and exact subagents_cost_usd; recent writes populate turn_updates and aged writes clear it."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d5"
    t0 = BASE_TS

    main_records = [
        user_prompt(at(t0, 0), "spawn two subagents"),
        assistant(
            at(t0, 1),
            "p-m1",
            [
                tool_use(f"agy_{acp_sid}_100_0", "Run invoke_subagent", {"Role": "First"}),
                tool_use(f"agy_{acp_sid}_100_1", "Run invoke_subagent", {"Role": "Second"}),
            ],
            usage(100, 20, 0, 0),
            model=MODEL,
        ),
        tool_result(at(t0, 2), f"agy_{acp_sid}_100_0", "done 1"),
        tool_result(at(t0, 3), f"agy_{acp_sid}_100_1", "done 2"),
        assistant(at(t0, 4), "p-m2", [text("both done")], usage(50, 10, 0, 0), model=MODEL),
        user_prompt(at(t0, 5), "second turn without subagents"),
        assistant(at(t0, 6), "p-m3", [text("plain reply")], usage(20, 5, 0, 0), model=MODEL),
        user_prompt(at(t0, 7), "close second turn"),
    ]
    _add_agy_session(server, tmp_path, "agy_d5", acp_sid=acp_sid, main_records=main_records)

    now = time.time()
    p_sub1 = _subagent(
        agy_home,
        acp_sid,
        "sub-1",
        [_system_msg(1, acp_sid, "first"), _planner(2, "r1", 1000, 100)],
        spawn_step_index=101,
        transcript_mtime=now - 2,
    )

    p_sub2 = _subagent(
        agy_home,
        acp_sid,
        "sub-2",
        [_system_msg(1, acp_sid, "second"), _planner(2, "r2", 2000, 200)],
        spawn_step_index=102,
        transcript_mtime=now - 2,
    )

    cost_1 = cost(MODEL, _tok_dict(1000, 100, 0))
    cost_2 = cost(MODEL, _tok_dict(2000, 200, 0))
    expected_sub_cost = total_cost([cost_1, cost_2])

    page = client.get("/api/sessions/agy_d5/chat?limit=1000", auth=AUTH).json()
    turns = [(idx, it) for idx, it in enumerate(page["items"]) if it["kind"] == "turn"]
    assert len(turns) == 2, page["items"]
    turn0_idx, turn0 = turns[0]
    _, turn1 = turns[1]

    assert turn0["subagents"] == 2, turn0
    assert turn0["subagents_cost_usd"] == pytest.approx(expected_sub_cost), turn0
    assert "subagents" not in turn1 and "subagents_cost_usd" not in turn1, turn1

    assert page["turn_updates"] == [{"index": turn0_idx, "subagents": 2, "subagents_cost_usd": pytest.approx(expected_sub_cost)}], page[
        "turn_updates"
    ]

    # Age both transcripts past SUBAGENT_SECONDS (60s) -> turn_updates becomes [] while turn0 retains chips
    old_mtime = now - 300
    os.utime(p_sub1, (old_mtime, old_mtime))
    os.utime(p_sub2, (old_mtime, old_mtime))
    page_old = client.get("/api/sessions/agy_d5/chat?limit=1000", auth=AUTH).json()
    assert page_old["turn_updates"] == [], page_old["turn_updates"]
    assert page_old["items"][turn0_idx]["subagents"] == 2
    assert page_old["items"][turn0_idx]["subagents_cost_usd"] == pytest.approx(expected_sub_cost)


def test_d5_snapshot_restore_underscored_old_acp_switched_segment_and_claude_delegate_unchanged(tmp_path, monkeypatch):
    """D5: works with agy_<old_acp>_<P>_<k> containing underscores after snapshot restore, in prior Antigravity
    segments before a driver-switch divider, and preserves Claude Agent and delegate turn chips."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    t0 = BASE_TS

    # 1. Snapshot restore where parent JSONL retains agy_<old_acp_with_underscores>_100_0
    old_acp = "old_acp_with_underscores"
    new_acp = "new_acp_after_restore"
    restore_records = [
        user_prompt(at(t0, 0), "pre-restore spawn"),
        assistant(
            at(t0, 1),
            "r-m1",
            [tool_use(f"agy_{old_acp}_100_0", "Run invoke_subagent", {"Role": "Restored"})],
            usage(50, 10, 0, 0),
            model=MODEL,
        ),
        tool_result(at(t0, 2), f"agy_{old_acp}_100_0", "ok"),
        assistant(at(t0, 3), "r-m2", [text("done")], usage(10, 5, 0, 0), model=MODEL),
        user_prompt(at(t0, 4), "after"),
    ]
    _add_agy_session(server, tmp_path, "agy_snap", acp_sid=new_acp, main_records=restore_records)
    _subagent(agy_home, new_acp, "sub-snap", [_system_msg(1, new_acp, "snap work"), _planner(2, "ok", 400, 40)], spawn_step_index=101)
    snap_page = client.get("/api/sessions/agy_snap/chat?limit=1000", auth=AUTH).json()
    snap_turns = [it for it in snap_page["items"] if it["kind"] == "turn"]
    assert len(snap_turns) == 1
    assert snap_turns[0]["subagents"] == 1
    assert snap_turns[0]["subagents_cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(400, 40, 0)))

    # 2. Prior Antigravity segment before switch divider + current Claude segment with Agent & delegate
    prior_acp = "prior_acp_seg"
    prior_records = [
        user_prompt(at(t0, 0), "agy turn"),
        assistant(
            at(t0, 1), "sw-a1", [tool_use(f"agy_{prior_acp}_10_0", "invoke_subagent", {"Role": "Prior"})], usage(30, 10, 0, 0), model=MODEL
        ),
        tool_result(at(t0, 2), f"agy_{prior_acp}_10_0", "ok"),
        assistant(at(t0, 3), "sw-a2", [text("agy done")], usage(10, 5, 0, 0), model=MODEL),
        user_prompt(at(t0, 4), "close agy"),
    ]
    bid_sw, agy_sid = _add_agy_session(
        server, tmp_path, "agy_switched", session_id="sid-prior-agy", acp_sid=prior_acp, main_records=prior_records
    )
    _subagent(agy_home, prior_acp, "sub-prior", [_system_msg(1, prior_acp, "prior"), _planner(2, "ok", 600, 60)], spawn_step_index=11)

    cl_sid = "sid-curr-claude"
    cl_records = [
        user_prompt(at(t0, 20), "claude turn"),
        assistant(
            at(t0, 21),
            "sw-c1",
            [
                tool_use("toolu_cl1", "Agent", {"prompt": "check"}),
                tool_use("toolu_del1", "mcp__flotilla__delegate", {"prompt": "del check"}),
            ],
            usage(20, 10, 0, 0),
            model=CLAUDE_MODEL,
        ),
        tool_result(at(t0, 22), "toolu_cl1", "ok"),
        {
            "type": "user",
            "timestamp": at(t0, 23),
            "sessionId": cl_sid,
            "uuid": "r-toolu_del1",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_del1", "content": json.dumps({"id": "d1"})}],
            },
        },
        assistant(at(t0, 24), "sw-c2", [text("claude done")], usage(10, 5, 0, 0), model=CLAUDE_MODEL),
        user_prompt(at(t0, 25), "close claude"),
    ]
    cl_path = server.config.claude_home / "projects" / "x" / f"{cl_sid}.jsonl"
    write_jsonl(cl_path, cl_records)

    # Claude native subagent matching toolu_cl1
    cl_sub_dir = server.config.claude_home / "projects" / "x" / cl_sid / "subagents"
    cl_sub_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(
        cl_sub_dir / "agent-clsub1.jsonl",
        [
            {
                **assistant(at(t0, 22), "cs1", [text("cl sub")], usage(50, 10, 0, 0), model=CLAUDE_MODEL),
                "isSidechain": True,
                "agentId": "clsub1",
            }
        ],
    )
    (cl_sub_dir / "agent-clsub1.meta.json").write_text(json.dumps({"toolUseId": "toolu_cl1"}), encoding="utf-8")

    # Delegate matching toolu_del1
    _write_delegate(
        server,
        bid_sw,
        "d1",
        cwd=tmp_path / "agy_switched",
        model="gemini-2.5-pro",
        tool_use_id="toolu_del1",
        records=[
            user_prompt(at(t0, 22), "del check"),
            assistant(at(t0, 23), "dm1", [text("del ok")], usage(80, 20, 0, 0), model="gemini-2.5-pro"),
        ],
    )

    _switch_to_claude(server, "agy_switched", bid_sw, agy_sid, cl_sid, at(t0, 15))
    _session_state(server, "agy_switched", cl_sid, str(tmp_path / "agy_switched"), at(t0, 16), True, "idle")

    sw_page = client.get("/api/sessions/agy_switched/chat?limit=1000", auth=AUTH).json()
    sw_turns = [it for it in sw_page["items"] if it["kind"] == "turn"]
    assert len(sw_turns) >= 2, sw_page["items"]

    # Prior Antigravity segment turn
    assert sw_turns[0]["subagents"] == 1, sw_turns[0]
    assert sw_turns[0]["subagents_cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(600, 60, 0))), sw_turns[0]

    # Current Claude segment turn (1 Claude Agent + 1 delegate = 2)
    cl_turn = sw_turns[-1]
    assert cl_turn["subagents"] == 2, cl_turn
    expected_cl_and_del = total_cost([cost(CLAUDE_MODEL, _tok_dict(50, 10, 0)), cost("gemini-2.5-pro", _tok_dict(80, 20, 0))])
    assert cl_turn["subagents_cost_usd"] == pytest.approx(expected_cl_and_del), cl_turn


def test_d5_parallel_planner_batch_subagent_followed_by_non_subagent_tools(tmp_path, monkeypatch):
    """D5: in a parallel PLANNER_RESPONSE batch where invoke_subagent (agy_<acp>_20_0) is followed by
    non-subagent tool calls (agy_<acp>_20_1 = File a.py, agy_<acp>_20_2 = File b.py) and the spawned
    subagent JSON has spawnStepIndex == 23 (P + 1 + max_k), meta['toolUseId'] resolves to
    agy_<acp>_20_0 and the parent turn chip reports subagents == 1 with exact subagents_cost_usd."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp = "acp-d5-par"
    t0 = BASE_TS

    main_records = [
        user_prompt(at(t0, 0), "spawn subagent alongside file reads"),
        assistant(
            at(t0, 1),
            "p-m1",
            [
                tool_use(f"agy_{acp}_20_0", "Run invoke_subagent", {"Role": "Parallel Worker"}),
                tool_use(f"agy_{acp}_20_1", "File a.py", {"Path": "a.py"}),
                tool_use(f"agy_{acp}_20_2", "File b.py", {"Path": "b.py"}),
            ],
            usage(100, 20, 0, 0),
            model=MODEL,
        ),
        tool_result(at(t0, 2), f"agy_{acp}_20_0", "subagent done"),
        tool_result(at(t0, 3), f"agy_{acp}_20_1", "contents a"),
        tool_result(at(t0, 4), f"agy_{acp}_20_2", "contents b"),
        assistant(at(t0, 5), "p-m2", [text("all done")], usage(50, 10, 0, 0), model=MODEL),
        user_prompt(at(t0, 6), "close turn"),
    ]
    _, sid = _add_agy_session(server, tmp_path, "agy_d5_par", acp_sid=acp, main_records=main_records)

    _subagent(
        agy_home, acp, "sub-par", [_system_msg(1, acp, "parallel worker task"), _planner(2, "finished", 750, 75)], spawn_step_index=23
    )

    resp = client.get("/api/sessions/agy_d5_par/chat?limit=1000", auth=AUTH)
    assert resp.status_code == 200, resp.text
    page = resp.json()

    sub = server.transcripts[sid].subagents["sub-par"]
    assert sub.meta["toolUseId"] == f"agy_{acp}_20_0", sub.meta

    turns = [it for it in page["items"] if it["kind"] == "turn"]
    assert len(turns) == 1, page["items"]
    assert turns[0]["subagents"] == 1, turns[0]
    assert turns[0]["subagents_cost_usd"] == pytest.approx(cost(MODEL, _tok_dict(750, 75, 0))), turns[0]


# D6: Zero double-counting in Doing, Overview (starred), phase_activity, auto_reload


def test_d6_zero_double_counting_doing_starred_phase_activity_and_auto_reload(tmp_path, monkeypatch):
    """D6: on an Antigravity session (CAPABILITIES['subagents'] is True), a running native subagent
    appears ONLY in background_tasks (never duplicated in doing['subagents'] or starred card['subagents']),
    while a running delegate still appears in doing['subagents']; phase stays 'idle' when parked and
    immediately after finish; auto_reload gates only on reload_work/background_tasks, not recent mtime."""
    assert AntigravityDriver.CAPABILITIES["subagents"] is True

    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    bid = "id-agy-d6"
    sid = "conv-agy-d6"
    acp_sid = "acp-d6"
    proj_dir = tmp_path / "agy_d6"
    proj_dir.mkdir(parents=True, exist_ok=True)

    # Seed stale auto-reload events for Antigravity session
    for ev in _stale_events(name="agy_d6", sid=bid, conv_id=sid, driver="antigravity", board_auto_reload=True):
        ev_copy = dict(ev)
        if ev_copy.get("type") == "session_new":
            ev_copy["dir"] = str(proj_dir)
        elif ev_copy.get("type") == "session_state":
            ev_copy["cwd"] = str(proj_dir)
        server.log.append(ev_copy)

    _parent_transcript(server.config.state, sid, acp_sid)

    now_epoch = time.time()
    now_mono = time.monotonic()

    # Running native subagent written 1 second ago
    p_sub = _subagent(
        agy_home,
        acp_sid,
        "sub-run",
        [_system_msg(1, acp_sid, "writing spec"), _planner(2, "drafting", 50, 10)],
        transcript_mtime=now_epoch - 1,
        steps=[(2, STEP_GENERIC, STATUS_RUNNING)],
    )

    # Running delegate d1
    _write_delegate(server, bid, "d1", cwd=proj_dir, running=True, prompt_head="active delegate")

    bg_task = {
        "id": "subagent:sub-run",
        "kind": "subagent",
        "command": "Agy Spec Writer (spec-writer)",
        "waits_for": None,
        "started_at": FIXED_MTIME_ISO,
    }
    link = _fake_link(now_mono - (auto_reload.IDLE_SECONDS + 1), reload_work=1, session_id=sid)
    link.background_tasks = [bg_task]
    link.running_delegates = ["d1"]
    link.movable_tools = []
    link.context = None
    monkeypatch.setattr(server, "link", lambda name: link if name == "agy_d6" else None)
    server.runners[sid] = link

    # Ensure transcripts are populated
    server.transcripts[sid] = server.chat_source(server.log.board["sessions"]["agy_d6"], sid)
    server.transcripts[sid].update(server.config.harness)

    # 1. GET /api/sessions/agy_d6/doing (both native sub-run and delegate d1 running)
    doing_body = client.get("/api/sessions/agy_d6/doing", auth=AUTH).json()
    assert any(t["id"] == "subagent:sub-run" for t in doing_body["background_tasks"]), doing_body
    doing_sub_ids = [s["id"] for s in doing_body["subagents"]]
    assert "sub-run" not in doing_sub_ids, doing_body
    assert "d1" in doing_sub_ids, doing_body

    # 2. GET /api/starred (both native sub-run and delegate d1 running)
    starred = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_d6"]
    assert any(t["id"] == "subagent:sub-run" for t in starred["background_tasks"]), starred
    starred_sub_ids = [s["id"] for s in starred["subagents"]]
    assert "sub-run" not in starred_sub_ids, starred
    assert "d1" in starred_sub_ids, starred

    # 3. Finish delegate d1 so ONLY the native Antigravity subagent sub-run is running:
    #    doing/starred subagents empty, background_tasks still shows sub-run, phase stays "idle",
    #    and auto_reload stays blocked by reload_work / background_tasks.
    server.log.append({"ts": at(BASE_TS, 20), "type": "delegate_done", "id": "d1", "status": "done"})
    link.running_delegates = []
    doing_only_native = client.get("/api/sessions/agy_d6/doing", auth=AUTH).json()
    assert any(t["id"] == "subagent:sub-run" for t in doing_only_native["background_tasks"]), doing_only_native
    assert doing_only_native["subagents"] == [], doing_only_native
    starred_only_native = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_d6"]
    assert any(t["id"] == "subagent:sub-run" for t in starred_only_native["background_tasks"]), starred_only_native
    assert starred_only_native["subagents"] == [], starred_only_native

    sess = server.log.board["sessions"]["agy_d6"]
    act = server.activity("agy_d6", sess)
    assert act["phase"] == "idle", act

    # 4. auto_reload blocked by reload_work / background_tasks while running
    assert auto_reload.eligible(server, "agy_d6", sess, now_mono, now_epoch) is False

    # 5. Finish sub-run while sub-run's transcript mtime is STILL 1 second ago!
    _write_sub_db(agy_home, "sub-run", [(5, STEP_PLANNER_RESPONSE, STATUS_DONE)])
    db_p = _sub_db_path(agy_home, "sub-run")
    st_db = db_p.stat()
    os.utime(db_p, (st_db.st_atime + 2, st_db.st_mtime + 2))
    os.utime(p_sub, (now_epoch - 1, now_epoch - 1))
    link.background_tasks = []
    link.reload_work = 0
    server.transcripts[sid].update(server.config.harness)

    sess_after = server.log.board["sessions"]["agy_d6"]
    assert server.activity("agy_d6", sess_after)["phase"] == "idle"
    assert auto_reload.eligible(server, "agy_d6", sess_after, now_mono, now_epoch) is True


def test_d6_claude_sdk_and_legacy_screen_sessions_preserve_recent_subagents(tmp_path, monkeypatch):
    """D6: Claude SDK sessions (CAPABILITIES['subagents'] is True) and legacy non-SDK Claude screen sessions
    (driver is None) preserve recent_subagents in doing, starred, phase_activity, and auto_reload."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    now_epoch = time.time()
    now_mono = time.monotonic()

    # 1. Claude SDK session with recent subagent
    bid_cl = "id-cl-d6"
    sid_cl = "conv-cl-d6"
    for ev in _stale_events(name="cl_d6", sid=bid_cl, conv_id=sid_cl, driver="claude", board_auto_reload=True):
        server.log.append(dict(ev))
    cl_main = server.config.claude_home / "projects" / "x" / f"{sid_cl}.jsonl"
    write_jsonl(cl_main, [user_prompt(BASE_TS, "hello")])
    cl_sub = server.config.claude_home / "projects" / "x" / sid_cl / "subagents" / "agent-a1.jsonl"
    cl_sub.parent.mkdir(parents=True, exist_ok=True)
    write_jsonl(cl_sub, [user_prompt(BASE_TS, "sub work")])
    os.utime(cl_sub, (now_epoch - 2, now_epoch - 2))

    link_cl = _fake_link(now_mono - 200.0, reload_work=0, session_id=sid_cl)
    link_cl.movable_tools = []
    link_cl.context = None

    # 2. Legacy non-SDK Claude screen session (driver is None) with recent subagent
    _, sid_leg = _add_claude_session(
        server,
        tmp_path,
        "legacy_d6",
        driver=None,
        kind="screen",
        running=True,
        status="idle",
        main_records=[user_prompt(BASE_TS, "legacy prompt")],
    )
    leg_sub = server.config.claude_home / "projects" / "x" / sid_leg / "subagents" / "agent-a2.jsonl"
    leg_sub.parent.mkdir(parents=True, exist_ok=True)
    write_jsonl(leg_sub, [user_prompt(BASE_TS, "legacy sub")])
    os.utime(leg_sub, (now_epoch - 2, now_epoch - 2))

    monkeypatch.setattr(server, "link", lambda name: link_cl if name == "cl_d6" else None)
    server.runners[sid_cl] = link_cl

    for nm, sid in (("cl_d6", sid_cl), ("legacy_d6", sid_leg)):
        tr = server.chat_source(server.log.board["sessions"][nm], sid)
        tr.update(server.config.harness)
        server.transcripts[sid] = tr

    # Claude SDK preserves doing["subagents"], starred["subagents"], phase == "subagents", auto_reload block
    cl_doing = client.get("/api/sessions/cl_d6/doing", auth=AUTH).json()
    assert [s["id"] for s in cl_doing["subagents"]] == ["a1"], cl_doing
    cards = cards_by_name(client.get("/api/starred", auth=AUTH).json())
    assert [s["id"] for s in cards["cl_d6"]["subagents"]] == ["a1"], cards["cl_d6"]
    assert server.activity("cl_d6", server.log.board["sessions"]["cl_d6"])["phase"] == "subagents"
    assert auto_reload.eligible(server, "cl_d6", server.log.board["sessions"]["cl_d6"], now_mono, now_epoch) is False

    # Legacy screen session (driver is None) preserves doing["subagents"], starred["subagents"], phase == "subagents"
    leg_doing = client.get("/api/sessions/legacy_d6/doing", auth=AUTH).json()
    assert [s["id"] for s in leg_doing["subagents"]] == ["a2"], leg_doing
    assert [s["id"] for s in cards["legacy_d6"]["subagents"]] == ["a2"], cards["legacy_d6"]
    assert server.activity("legacy_d6", server.log.board["sessions"]["legacy_d6"])["phase"] == "subagents"


# D7: Native subagent controls and old runner refusals


def test_native_controls_old_runner_refusal_unknown_delegate_and_claude(tmp_path, monkeypatch):
    """D1/D10: retain old runner errors and delegate, stopped-session and Claude guards."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d7"
    proj_dir = tmp_path / "agy_d7"
    bid_agy, sid_agy = _add_agy_session(server, tmp_path, "agy_d7", acp_sid=acp_sid, cwd=proj_dir, running=True)

    _subagent(agy_home, acp_sid, "sub-run", [_system_msg(1, acp_sid, "working")], steps=[(2, STEP_GENERIC, STATUS_RUNNING)])
    _write_delegate(server, bid_agy, "d1", cwd=proj_dir, running=True, prompt_head="delegate run")

    # Claude SDK session with native subagent a1
    _, sid_cl = _add_claude_session(server, tmp_path, "cl_d7", driver="claude", running=True)
    cl_sub = server.config.claude_home / "projects" / "x" / sid_cl / "subagents" / "agent-a1.jsonl"
    cl_sub.parent.mkdir(parents=True, exist_ok=True)
    write_jsonl(cl_sub, [user_prompt(BASE_TS, "claude sub")])

    links = {
        "agy_d7": SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=["d1"], running_subagents=[]),
        "cl_d7": SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=[], running_subagents=["a1"]),
    }
    monkeypatch.setattr(server, "link", lambda n: links.get(n))

    runner_calls: list[tuple[str, dict]] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        if isinstance(session, dict):
            sname = session.get("name") or next(
                (nm for nm, s in server.log.board["sessions"].items() if s.get("id") == session.get("id")), session.get("screen", "")
            )
        else:
            sname = str(session)
        runner_calls.append((sname, request))
        op = request.get("op")
        if op == "delegate_send":
            return {"ok": True, "queued": True, "id": request["id"], "status": "running"}
        if op == "delegate_stop":
            return {"ok": True, "message": f"stopped {request['id']}"}
        if sname == "agy_d7" and op in ("subagent_send", "stop_task"):
            return {"ok": False, "error": f"unknown op {op}"}
        if op == "subagent_send":
            return {"ok": True, "via": "hook"}
        if op == "stop_task":
            return {"ok": True, "message": "stopped"}
        return {"ok": True}

    _patch_runner_call(monkeypatch, fake_runner_call)

    def control(name, child, action, status, text=None):
        """Check the HTTP outcome before inspecting driver and event side effects."""
        response = client.post(
            f"/api/sessions/{name}/subagents/{child}/{action}",
            json={"text": text} if text is not None else {},
            auth=AUTH,
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == status, response.text
        return response

    # 1. Running Antigravity session: native sub-run /send -> 409 from old runner, no event
    r_send = control("agy_d7", "sub-run", "send", 409, "hi")
    assert r_send.json()["detail"] == "unknown op subagent_send"
    assert [e for e in server.log.events if e["type"] == "subagent_send"] == []
    assert runner_calls.pop()[1]["op"] == "subagent_send"

    # 2. Unknown subagent ID -> 404
    control("agy_d7", "unknown-id", "send", 404, "hi")
    assert runner_calls == []

    # 3. Running Antigravity session: native sub-run /stop -> 409 from old runner
    r_stop = control("agy_d7", "sub-run", "stop", 409)
    assert r_stop.json()["detail"] == "unknown op stop_task"
    assert runner_calls.pop()[1] == {"op": "stop_task", "task_id": "sub-run"}

    # 4. Delegate d1 on same Antigravity session: /send and /stop route through delegate paths unchanged
    r_del_send = control("agy_d7", "d1", "send", 200, "check")
    assert runner_calls[-1] == (
        "agy_d7",
        {"op": "delegate_send", "id": "d1", "text": "check", "send_id": r_del_send.json()["id"], "expect_running": True},
    )
    control("agy_d7", "d1", "stop", 200)
    assert runner_calls[-1][1]["op"] == "delegate_stop"

    # 5. Stopped Antigravity session: native sub-run /send still returns 409 with zero new subagent_send events
    prior_send_count = len([e for e in server.log.events if e["type"] == "subagent_send"])
    prior_calls_count = len(runner_calls)
    _session_state(server, "agy_d7", sid_agy, str(proj_dir), at(BASE_TS, 20), False, "unknown")
    control("agy_d7", "sub-run", "send", 409, "hi")
    assert len([e for e in server.log.events if e["type"] == "subagent_send"]) == prior_send_count
    assert len(runner_calls) == prior_calls_count

    # 6. Claude SDK session: native subagent a1 /send and /stop route unchanged
    control("cl_d7", "a1", "send", 200, "ping")
    assert runner_calls[-1][0] == "cl_d7" and runner_calls[-1][1]["op"] == "subagent_send"

    control("cl_d7", "a1", "stop", 200)
    assert runner_calls[-1][0] == "cl_d7" and runner_calls[-1][1]["op"] == "stop_task"


# D8: Frontend AgentsTab.tsx and DoingPanel.tsx behavior (agent-neutral)


_FRONTEND_REACT_HARNESS = (
    NODE_PREAMBLE
    + r"""
const hookState = { slots: [], idx: 0 };
const captured = {
  composer: null,
  actionOpts: [],
  buttons: [],
  costs: [],
  chatFrame: 0,
  chatFrameOnQuote: [],
};

function resetCaptured() {
  captured.composer = null;
  captured.actionOpts = [];
  captured.confirm = null;
  captured.buttons = [];
  captured.costs = [];
  captured.chatFrame = 0;
  captured.chatFrameOnQuote = [];
}

const fakeReact = {
  Component: class {},
  lazy: () => () => null,
  Suspense: ({ children }) => children,
  memo: (c) => c,
  forwardRef: (c) => c,
  createElement(type, props, ...children) {
    const p = { ...(props || {}) };
    if (children.length === 1) p.children = children[0];
    else if (children.length > 1) p.children = children;
    return { $$typeof: Symbol.for("react.element"), type, props: p };
  },
  Fragment: Symbol.for("react.fragment"),
  createContext(def) {
    return { Provider: ({ children }) => children, _def: def };
  },
  useContext(ctx) { return ctx._def; },
  useState(init) {
    const i = hookState.idx++;
    if (!(i in hookState.slots)) {
      hookState.slots[i] = typeof init === "function" ? init() : init;
    }
    const set = (v) => {
      hookState.slots[i] = typeof v === "function" ? v(hookState.slots[i]) : v;
    };
    return [hookState.slots[i], set];
  },
  useRef(init) {
    const i = hookState.idx++;
    if (!(i in hookState.slots)) hookState.slots[i] = { current: init };
    return hookState.slots[i];
  },
  useEffect() {},
  useImperativeHandle() {},
  useCallback(fn) { return fn; },
  useMemo(fn) { return fn(); },
  useSyncExternalStore(_sub, getSnap, getServerSnap) { return (getServerSnap || getSnap)(); },
};

function flatText(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(flatText).join("");
  if (typeof node === "object" && node.props) return flatText(node.props.children);
  return "";
}

function renderTree(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(renderTree).join("");
  if (typeof node === "object" && node.type) {
    if (node.type === fakeReact.Fragment) return renderTree(node.props.children);
    if (typeof node.type === "function") return renderTree(node.type(node.props));
    if (typeof node.type === "string") {
      const attrs = Object.entries(node.props || {})
        .filter(([k]) => k !== "children" && k !== "style" && typeof node.props[k] !== "function")
        .map(([k, v]) => `${k}=${JSON.stringify(String(v))}`)
        .join(" ");
      const inner = renderTree(node.props.children);
      return `<${node.type}${attrs ? " " + attrs : ""}>${inner}</${node.type}>`;
    }
    return renderTree(node.props && node.props.children);
  }
  return "";
}
function loadAgentsTab(agentsData, chatData) {
  let resourceCalls = 0;
  const loadedMods = new Map();
  function customLoad(abs) {
    if (loadedMods.has(abs)) return loadedMods.get(abs).exports;
    const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
      fileName: abs,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    });
    const mod = { exports: {} };
    loadedMods.set(abs, mod);
    const req = (id) => {
      if (id === "react") return fakeReact;
      if (id === "react/jsx-runtime") {
        return {
          Fragment: fakeReact.Fragment,
          jsx: (t, p) => fakeReact.createElement(t, p),
          jsxs: (t, p) => fakeReact.createElement(t, p),
        };
      }
      if (id === "../../ui/board/resource") {
        return { usePolledResource: (_read, { intervalMs }) => ({
          resource: { data: resourceCalls++ === 0 ? agentsData : chatData, load: async () => {}, error: null, loading: false },
          polling: { refresh: () => {}, settled: async () => {} },
          intervalMs,
        }) };
      }
      if (id === "#board-ui") {
        return new Proxy({
          useNow: () => currentNow,
          useConfirmAction: () => ({ pending: () => false, run: (...args) => { captured.confirm = args; } }),
          useAction: () => ({
            error: () => null, clearError: () => {}, pending: () => false,
            run: async (_key, _fn, opts) => { captured.actionOpts.push(opts); return { status: "ok" }; },
          }),
          useTableProps: () => ({}),
          LiveStatus: () => null,
          ResourceStatus: () => null,
          TableEmpty: () => null,
          TableSection: (p) => fakeReact.createElement("section", p, p && p.children),
          EmptyValue: () => fakeReact.createElement("span", null, "-"),
        }, { get: (t, p) => (p in t ? t[p] : () => null) });
      }
      if (id === "antd") {
        const comp = (tag) => (p) => fakeReact.createElement(tag, p, p && p.children);
        const Typography = { Text: comp("span"), Paragraph: comp("p") };
        return new Proxy({
          Flex: comp("div"),
          Space: comp("div"),
          theme: { useToken: () => ({ token: {} }) },
          Tag: comp("span"),
          Button: (p) => {
            const label = flatText(p && p.children);
            captured.buttons.push({ label, disabled: p.disabled, onClick: p.onClick });
            return fakeReact.createElement("button", p, p && p.children);
          },
          Tooltip: comp("div"),
          Switch: comp("input"),
          Table: (p) => {
            const cols = (p && p.columns) || [];
            const rows = (p && p.dataSource) || [];
            return fakeReact.createElement(
              "table",
              null,
              rows.map((row, ridx) =>
                fakeReact.createElement(
                  "tr",
                  { key: ridx },
                  cols.map((col, cidx) => {
                    const val = col.dataIndex ? row[col.dataIndex] : undefined;
                    const cell = col.render ? col.render(val, row, ridx) : val;
                    return fakeReact.createElement("td", { key: cidx }, cell);
                  })
                )
              )
            );
          },
          Typography,
        }, { get: (t, p) => (p in t ? t[p] : comp("div")) });
      }
      if (id === "./board") {
        return { useBoard: () => ({ board: { data: { delegate_agy: true, sessions: {} } }, refresh: async () => {} }) };
      }
      if (id === "./chat/ChatFrame") {
        return {
          ChatFrame: (p) => {
            captured.chatFrame += 1;
            captured.chatFrameOnQuote.push(p.onQuote === undefined ? "undefined" : typeof p.onQuote);
            return fakeReact.createElement("div", { "data-chat-frame": "1" }, p.before, p.after);
          },
        };
      }
      if (id === "./ComposerBox") {
        return {
          ComposerBox: (p) => {
            captured.composer = p;
            return fakeReact.createElement("div", { "data-composer": "1" });
          },
        };
      }
      if (id === "./cells") {
        const realCells = customLoad(resolveFile(path.dirname(abs), id));
        return {
          ...realCells,
          Cost: (p) => {
            captured.costs.push({ usd: p.usd, flatRate: !!p.flatRate });
            return fakeReact.createElement("span", { "data-cost": String(p.usd), "data-flat-rate": String(!!p.flatRate) });
          },
        };
      }
      if (id === "./ChatImages") return { ChatImagesProvider: ({ children }) => children };
      if (id === "./ChatItems" || id === "../ChatItems") {
        return {
          toBlocks: () => [],
          ChatActionsContext: { Provider: ({ children }) => children, _def: {} },
          CitationBody: ({ text }) => fakeReact.createElement("span", null, text),
        };
      }
      if (id === "./quotes") {
        return {
          formatQuote: () => "",
          insertQuoteAt: (text) => ({ text, caret: text.length }),
          resolveCitationTarget: () => null,
        };
      }
      if (id === "./NewChildAgentDialog" || id === "./NewDelegateDialog") {
        return { NewChildAgentDialog: () => null, NewDelegateDialog: () => null };
      }
      if (id === "./QuestionForm") return { QuestionContext: fakeReact.createContext({}) };
      if (id === "../../ui/useNarrow") return { useNarrow: () => false };
      if (id === "../../ui/useTouchTyping") return { useTouchTyping: () => false };
      if (id === "../../app/router") return { childSessionPath: (...a) => a.join("/"), navigate: () => {} };
      if (id.startsWith(".")) return customLoad(resolveFile(path.dirname(abs), id));
      return fakeProxy;
    };
    vm.runInNewContext(outputText, {
      window: { matchMedia: () => ({ matches: false }), addEventListener() {}, removeEventListener() {} },
      localStorage: { getItem: () => null },
      Date: class extends Date { static now() { return currentNow; } },
      exports: mod.exports, module: mod, require: req, console, Math, Intl, Set, Map, Array, Object,
      JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
    }, { filename: abs });
    return mod.exports;
  }
  return {
    mod: customLoad(AGENTS_TAB),
    reset({ keepState = false } = {}) {
      if (!keepState) hookState.slots = [];
      hookState.idx = 0;
      resourceCalls = 0;
      resetCaptured();
    },
  };
}

"""
)


@needs_node
def test_d8_agents_tab_readonly_native_subagent_delegate_claude_and_flat_rate_cost():
    """D8: AgentsTab omits Stop agent and AgentComposer for native Antigravity subagents while showing
    header, ChatFrame, flatRate Cost, and read-only hint; keeps Stop agent & AgentComposer for delegates
    and Claude subagents; passes flatRate to Cost in both AgentsTable and AgentChat."""
    script = (
        f"const AGENTS_TAB = {json.dumps(str(AGENTS_TAB_TSX))};\n"
        + _FRONTEND_REACT_HARNESS
        + r"""
const currentNow = Date.parse("2026-12-15T22:01:00.000Z");

const nativeAgy = {
  id: "sub-run",
  type: "spec-writer",
  description: "Agy Spec Writer",
  state: "running",
  model: "gemini-4-neon-high",
  tokens: 5200,
  cost_usd: 0.042,
  context: { used: 5000, window: 1048576, pct: 0.5 },
  latest: { kind: "assistant", text: "Writing spec" },
  steps: 3,
  activity: { kind: "tool", tool: "read_file", input: "chat.py", since: "2026-12-15T22:00:30.000Z" },
  started: "2026-12-15T22:00:00.000Z",
  updated: "2026-12-15T22:00:40.000Z",
  sends: [],
};

const agyDelegate = {
  id: "d1",
  kind: "delegate",
  type: "antigravity",
  description: "Check parser",
  state: "running",
  status: "running",
  model: "gemini-2.5-pro",
  tokens: 1000,
  cost_usd: 0.01,
  sends: [],
};

const claudeSub = {
  id: "a1b2c3",
  type: "Explore",
  description: "Explore repo",
  state: "running",
  model: "claude-opus-4-6",
  tokens: 800,
  cost_usd: 0.02,
  sends: [],
};

const agySess = { name: "agy-1", running: true, driver: "antigravity", capabilities: { subagents: false, delegates: true } };
const clSess = { name: "cl-1", running: true, driver: "claude", capabilities: { subagents: true, delegates: true } };

function renderCase(agentsList, session, agentId) {
  const h = loadAgentsTab(agentsList, { from: 0, items: [] });
  h.reset();
  const html = renderTree(fakeReact.createElement(h.mod.AgentsTab, {
    session,
    agent: agentId,
    onAgent: () => {},
    active: true,
    chatPollMs: 3000,
    sessions: new Set([session.name]),
  }));
  return {
    html,
    hasStop: captured.buttons.some((b) => b.label.includes("Stop agent")),
    hasComposer: captured.composer !== null,
    chatFrameCount: captured.chatFrame,
    chatFrameOnQuote: [...captured.chatFrameOnQuote],
    costs: [...captured.costs],
  };
}

const nativeChat = renderCase([nativeAgy], agySess, "sub-run");
const nativeNotLoaded = renderCase([], agySess, "sub-run");
const delegateChat = renderCase([agyDelegate], agySess, "d1");
const enabledDelegate = renderCase([agyDelegate], {...agySess, capabilities: {subagents: true, delegates: true}}, "d1");
const claudeChat = renderCase([claudeSub], clSess, "a1b2c3");
const tableView = renderCase([nativeAgy, agyDelegate, claudeSub], agySess, null);

console.log(JSON.stringify({ nativeChat, nativeNotLoaded, delegateChat, enabledDelegate, claudeChat, tableView }));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    note = "Read-only: this driver does not support messaging or stopping native subagents."

    # 1. Native Antigravity subagent in AgentChat
    nc = got["nativeChat"]
    assert nc["hasStop"] is False, nc
    assert nc["hasComposer"] is False, nc
    assert nc["chatFrameCount"] == 1, nc
    assert nc["chatFrameOnQuote"] == ["undefined"], nc
    assert note in nc["html"], nc["html"]
    assert "Agy Spec Writer" in nc["html"] and "spec-writer" in nc["html"], nc["html"]
    assert nc["costs"] == [{"usd": 0.042, "flatRate": True}], nc["costs"]

    # When agent is not yet loaded, read-only hint must not render prematurely
    assert note not in got["nativeNotLoaded"]["html"], got["nativeNotLoaded"]

    # 2. Delegate on Antigravity session still renders Stop agent & AgentComposer with flatRate=True
    dc = got["delegateChat"]
    assert got["enabledDelegate"]["hasStop"] and got["enabledDelegate"]["hasComposer"]
    assert dc["hasStop"] is True, dc
    assert dc["hasComposer"] is True, dc
    assert dc["chatFrameOnQuote"] == ["function"], dc
    assert note not in dc["html"], dc["html"]
    assert dc["costs"] == [{"usd": 0.01, "flatRate": True}], dc["costs"]

    # 3. Claude subagent still renders Stop agent & AgentComposer with flatRate=False
    cc = got["claudeChat"]
    assert cc["hasStop"] is True, cc
    assert cc["hasComposer"] is True, cc
    assert cc["chatFrameOnQuote"] == ["function"], cc
    assert note not in cc["html"], cc["html"]
    assert cc["costs"] == [{"usd": 0.02, "flatRate": False}], cc["costs"]

    # 4. AgentsTable passes flatRate correctly for Gemini native, delegate, and Claude rows
    assert got["tableView"]["costs"] == [
        {"usd": 0.042, "flatRate": True},
        {"usd": 0.01, "flatRate": True},
        {"usd": 0.02, "flatRate": False},
    ], got["tableView"]["costs"]


@needs_node
def test_d8_doing_panel_background_task_line_subagent_link_and_plain_tasks():
    """D8: DoingPanel renders subagent:* task commands as clickable buttons invoking
    onAgent(sub_id) when onAgent is provided, and keeps shell/cron/timer/monitor (or missing onAgent) plain."""
    script = (
        f"const DOING_PANEL = {json.dumps(str(DOING_PANEL_TSX))};\n"
        + _DOING_SSR_HARNESS
        + r"""
const { DoingBody } = loadDoingPanel(DOING_PANEL, "\nexports.DoingBody = DoingBody;\n");
const started_at = "2026-12-15T22:00:00.000Z";
const clicked = [];
const onAgent = (id) => clicked.push(id);
const createElement = fakeReact.createElement;
let buttons;
fakeReact.createElement = (type, props, ...children) => {
  const element = createElement(type, props, ...children);
  if (type === "button") buttons.push(element.props);
  return element;
};

function renderTask(task, cb) {
  resetHooks();
  buttons = [];
  const doing = { activity: null, tasks: [], subagents: [], watches: [], background_tasks: [task] };
  const html = renderTree(fakeReact.createElement(DoingBody, { name: "agy-1", doing, onAgent: cb }));
  const matches = buttons.filter(b => flatText(b.children) === task.command);
  return {
    html,
    buttons: matches.map(b => ({ label: flatText(b.children), clickable: typeof b.onClick === "function" })),
    clickFirst: () => matches[0]?.onClick?.(),
  };
}

const subRes = renderTask(
  { id: "subagent:sub-abc-123", kind: "subagent", command: "Agy Spec Writer (spec-writer)", waits_for: null, started_at },
  onAgent
);
subRes.clickFirst();

const subNoCb = renderTask(
  { id: "subagent:sub-abc-123", kind: "subagent", command: "Agy Spec Writer (spec-writer)", waits_for: null, started_at },
  undefined
);

const subBadPrefix = renderTask(
  { id: "other:sub-abc-123", kind: "subagent", command: "Non-prefixed subagent", waits_for: null, started_at },
  onAgent
);

const plainResults = {};
for (const [kind, cmd] of [
  ["shell", "pytest -q"],
  ["cron", "check status"],
  ["timer", "wait 30s"],
  ["monitor", "watch logs"],
]) {
  const r = renderTask({ id: `${kind}-1`, kind, command: cmd, waits_for: null, started_at }, onAgent);
  plainResults[kind] = { buttons: r.buttons, hasText: r.html.includes(cmd) };
}

console.log(JSON.stringify({
  subButtons: subRes.buttons,
  clicked,
  subNoCbButtons: subNoCb.buttons,
  subNoCbHasText: subNoCb.html.includes("Agy Spec Writer (spec-writer)"),
  subBadPrefixButtons: subBadPrefix.buttons,
  plainResults,
}));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert len(got["subButtons"]) == 1, got["subButtons"]
    assert got["subButtons"][0]["label"] == "Agy Spec Writer (spec-writer)"
    assert got["subButtons"][0]["clickable"] is True
    assert got["clicked"] == ["sub-abc-123"], got["clicked"]

    # Without onAgent or without 'subagent:' prefix -> plain non-link text
    assert got["subNoCbButtons"] == [] and got["subNoCbHasText"] is True
    assert got["subBadPrefixButtons"] == []

    # Non-subagent kinds remain plain non-link text
    for kind in ("shell", "cron", "timer", "monitor"):
        assert got["plainResults"][kind] == {"buttons": [], "hasText": True}, (kind, got["plainResults"])


@needs_node
def test_d8_doing_panel_background_command_truncates_multiline_heredoc():
    """Multiline/long background shell commands render in a single <pre> preview with Show more/less."""
    script = (
        f"const DOING_PANEL = {json.dumps(str(DOING_PANEL_TSX))};\n"
        + _DOING_SSR_HARNESS
        + r"""
const { DoingBody } = loadDoingPanel(DOING_PANEL, "\nexports.DoingBody = DoingBody;\n");
const started_at = "2026-12-15T22:00:00.000Z";
const longCmd = [
  "cd /repo &&",
  "uv run python - <<'PY'",
  "import json",
  "import sys",
  "print('hidden line')",
  "PY",
].join("\n");

let buttons = [];
const createElement = fakeReact.createElement;
fakeReact.createElement = (type, props, ...children) => {
  const el = createElement(type, props, ...children);
  if (type === "button") buttons.push(el.props);
  return el;
};

const doing = {
  activity: null,
  tasks: [],
  subagents: [],
  watches: [],
  background_tasks: [{ id: "bg-1", kind: "shell", command: longCmd, waits_for: null, started_at }],
};

resetHooks();
buttons = [];
const collapsedHtml = renderTree(fakeReact.createElement(DoingBody, { name: "agy-1", doing }));
const showMoreBtn = buttons.find(b => flatText(b.children) === "Show more");
if (!showMoreBtn) throw new Error("expected Show more button");
showMoreBtn.onClick();

// Re-render without resetting hook state to verify expanded view
buttons = [];
hookState.idx = 0;
const expandedHtml = renderTree(fakeReact.createElement(DoingBody, { name: "agy-1", doing }));
const showLessBtn = buttons.find(b => flatText(b.children) === "Show less");

console.log(JSON.stringify({
  collapsedHasPre: collapsedHtml.includes('<pre className="flotilla-doing-cmd">'),
  collapsedHasHead: collapsedHtml.includes("cd /repo") && collapsedHtml.includes("uv run python"),
  collapsedHidesBody: !collapsedHtml.includes("hidden line"),
  expandedHasBody: expandedHtml.includes("hidden line"),
  hasShowLess: Boolean(showLessBtn),
}));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got == {
        "collapsedHasPre": True,
        "collapsedHasHead": True,
        "collapsedHidesBody": True,
        "expandedHasBody": True,
        "hasShowLess": True,
    }, got


# D9: Performance & stat-based caching over many subagents


@pytest.mark.serial
def test_d9_sixty_subagents_stat_cache_zero_opens_and_fast_wall_time(tmp_path, monkeypatch):
    """D9: with 60 subagents (57 finished x 20 steps, 3 running), steady-state AntigravityTranscripts.update(None)
    performs 0 sqlite3.connect calls, 0 open() calls on subagent files, and completes in < 50 ms."""
    state = tmp_path / "state"
    sid = "sess-d9"
    acp_sid = "acp-d9"
    _parent_transcript(state, sid, acp_sid)

    agy_home = tmp_path / "agy_home"

    for count, prefix, role, prompt, last in [
        (57, "fin", "Fin", "task", (20, STEP_PLANNER_RESPONSE, STATUS_DONE)),
        (3, "run", "Run", "running", (5, STEP_GENERIC, STATUS_RUNNING)),
    ]:
        for i in range(count):
            lines = [_system_msg(1, acp_sid, f"{prompt} {i}")]
            for step in range(2, last[0] + 1):
                lines.append(_planner(step, f"step {step}", 10, 5))
            _subagent(agy_home, acp_sid, f"sub-{prefix}-{i:02d}", lines, steps=[last], type_name="worker", role=f"{role} {i}")

    tr = AntigravityTranscripts(state, sid, agy_home=agy_home, cwd=str(tmp_path))
    tr.update(None)
    assert len(tr.subagents) == 60

    # Instrument sqlite3.connect and builtins.open + Path.open
    sqlite_calls: list[str] = []
    open_calls: list[str] = []
    agy_prefix = str(agy_home)

    real_connect = sqlite3.connect
    real_open = builtins.open
    real_path_open = Path.open

    def spy_connect(database, *args, **kwargs):
        sqlite_calls.append(str(database))
        return real_connect(database, *args, **kwargs)

    def spy_open(file, *args, **kwargs):
        s = os.fspath(file) if isinstance(file, (str, bytes, os.PathLike)) else ""
        if isinstance(s, bytes):
            s = s.decode("utf-8", errors="ignore")
        if s.startswith(agy_prefix):
            open_calls.append(s)
        return real_open(file, *args, **kwargs)

    def spy_path_open(self, *args, **kwargs):
        s = str(self)
        if s.startswith(agy_prefix):
            open_calls.append(s)
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)
    monkeypatch.setattr(antigravity.sqlite3, "connect", spy_connect)
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(Path, "open", spy_path_open)

    t_start = time.perf_counter()
    tr.update(None)
    elapsed = time.perf_counter() - t_start

    assert sqlite_calls == [], f"unexpected sqlite3.connect calls on steady-state poll: {sqlite_calls}"
    assert open_calls == [], f"unexpected open() calls under agy_home on steady-state poll: {open_calls}"
    assert elapsed < 0.05, f"steady-state update(None) over 60 subagents took {elapsed * 1000:.1f} ms (>= 50 ms)"


def test_d9_wal_append_invalidates_db_cache_without_changing_db_mtime(tmp_path):
    """D9: appending to <sub_id>.db-wal without modifying <sub_id>.db's mtime invalidates the cached
    DB signature and updates meta['finished'] on the next update(None)."""
    state = tmp_path / "state"
    sid = "sess-wal-inv"
    acp_sid = "acp-wal-inv"
    _parent_transcript(state, sid, acp_sid)

    agy_home = tmp_path / "agy_home"
    sub_id = "sub-wal-inv"
    _write_sub_json(agy_home, acp_sid, sub_id)
    _write_sub_transcript(agy_home, sub_id, [_system_msg(1, acp_sid, "wal cache test")])
    db_path = _write_sub_db(agy_home, sub_id, [(1, STEP_GENERIC, STATUS_RUNNING)], wal_mode=True, checkpoint=True)

    tr = AntigravityTranscripts(state, sid, agy_home=agy_home)
    tr.update(None)
    assert tr.subagents[sub_id].meta["finished"] is False

    # Record .db stat before WAL write
    db_stat_before = db_path.stat()

    # Append terminal row in WAL mode with autocheckpoint disabled -> writes to -wal without growing .db.
    # Keep the connection open while asserting and polling so SQLite does not auto-checkpoint and delete -wal.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE steps SET status = ? WHERE idx = 1", (STATUS_DONE,))
        conn.execute("INSERT INTO steps (idx, step_type, status) VALUES (?, ?, ?)", (2, STEP_PLANNER_RESPONSE, STATUS_DONE))
        conn.commit()

        # Ensure .db's own (mtime_ns, size) is identical to before while -wal changed
        os.utime(db_path, ns=(db_stat_before.st_atime_ns, db_stat_before.st_mtime_ns))
        wal_path = Path(str(db_path) + "-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0
        assert (db_path.stat().st_mtime_ns, db_path.stat().st_size) == (db_stat_before.st_mtime_ns, db_stat_before.st_size)

        tr.update(None)
        assert tr.subagents[sub_id].meta["finished"] is True
    finally:
        conn.close()


# D10: Other chat_source callers & fake drivers remain compatible


def test_d10_chat_source_3_arg_compatibility_and_fake_drivers(tmp_path, monkeypatch):
    """D10: AntigravityDriver.chat_source keeps 3-arg compatibility returning empty native subagents when
    agy_home is omitted; Server.chat_source attaches agy_home/cwd only via hasattr so 3-arg fake drivers
    and ClaudeDriver/CodexDriver keep working unchanged."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    claude_home = server.config.claude_home
    state = server.config.state

    # 3-arg positional and keyword calls on AntigravityDriver.chat_source
    src_pos = AntigravityDriver.chat_source(claude_home, "sid-pos", state)
    assert isinstance(src_pos, AntigravityTranscripts)
    assert src_pos.update(None) == []
    assert src_pos.subagents == {}

    src_kw = AntigravityDriver.chat_source(claude_home, "sid-kw", state=state)
    assert isinstance(src_kw, AntigravityTranscripts)
    assert src_kw.update(None) == []
    assert src_kw.subagents == {}

    # Fake driver with strict 3-arg chat_source returning object without agy_home or cwd
    class _StrictFakeDriver(Driver):
        name = "strict_fake"

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return SimpleNamespace(update=lambda h: [], sid=session_id)

    monkeypatch.setitem(DRIVERS, "strict_fake", _StrictFakeDriver)
    fake_src = server.chat_source({"driver": "strict_fake", "dir": str(tmp_path), "id": "bid-fake"}, "sid-fake")
    assert fake_src.sid == "sid-fake"
    assert not hasattr(fake_src, "agy_home")
    assert not hasattr(fake_src, "cwd")

    # Antigravity via Server.chat_source receives agy_home and cwd automatically
    agy_src = server.chat_source({"driver": "antigravity", "dir": str(tmp_path / "work"), "id": "bid-a"}, "sid-a")
    assert isinstance(agy_src, AntigravityTranscripts)
    assert agy_src.agy_home == server.config.agy_home
    assert agy_src.cwd == str(tmp_path / "work")

    # ClaudeDriver and CodexDriver via Server.chat_source work without error
    cl_src = server.chat_source({"driver": "claude", "dir": str(tmp_path), "id": "bid-c"}, "sid-c")
    assert cl_src is not None
    assert ClaudeDriver.chat_source(claude_home, "sid-c", state=state) is not None
    assert CodexDriver.chat_source(claude_home, "sid-x", state=state) is not None
    cx_src = server.chat_source({"driver": "codex", "dir": str(tmp_path), "id": "bid-x"}, "sid-x")
    assert cx_src is not None


# D11: Property test (Hypothesis): incremental vs one-shot equivalence & token conservation


_SAFE_TEXT = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters=" ._-:/"), min_size=1, max_size=24
).filter(lambda s: s.strip() != "")

_MODELS = st.sampled_from(["gemini-4-neon-high", "gemini-4-hydrogen", "gemini-2.5-pro"])


@st.composite
def _agy_transcript_scenario(draw):
    """Generate a sequence of transcript_full.jsonl lines (including optional malformed/duplicate/blank
    lines), exact expected token sums across distinct increasing PLANNER_RESPONSE steps, and split indices."""
    sub_id = "sub-prop"
    parent_acp = "acp-prop"
    n_events = draw(st.integers(min_value=1, max_value=18))

    raw_lines: list[str] = []
    expected_in = 0
    expected_cache_read = 0
    expected_out = 0

    step = 0
    last_emitted_planner: dict | None = None
    t_sec = 0

    for _ in range(n_events):
        t_sec += draw(st.integers(min_value=1, max_value=5))
        ts = f"2026-12-15T22:{t_sec // 60:02d}:{t_sec % 60:02d}Z"
        kind = draw(
            st.sampled_from(["system_sdk", "system_parent", "system_task", "user_input", "planner_plain", "planner_tools", "error_msg"])
        )

        if kind == "system_sdk":
            rec = _system_sdk(step, draw(_SAFE_TEXT))
            raw_lines.append(json.dumps(rec) + "\n")
            step += 1
        elif kind == "system_parent":
            rec = _system_msg(step, parent_acp, draw(_SAFE_TEXT), ts=ts)
            raw_lines.append(json.dumps(rec) + "\n")
            step += 1
        elif kind == "system_task":
            rec = _system_msg(step, f"{sub_id}/task-{step}", f"Task {step} finished\nline2", ts=ts)
            raw_lines.append(json.dumps(rec) + "\n")
            step += 1
        elif kind == "user_input":
            rec = _user_input(step, draw(_SAFE_TEXT), ts=ts)
            raw_lines.append(json.dumps(rec) + "\n")
            step += 1
        elif kind == "error_msg":
            rec = _error_msg(step, draw(_SAFE_TEXT), ts=ts)
            raw_lines.append(json.dumps(rec) + "\n")
            step += 1
        elif kind in ("planner_plain", "planner_tools"):
            tokenized = draw(st.booleans())
            thinking = draw(st.one_of(st.none(), _SAFE_TEXT))
            content = draw(st.one_of(st.just(""), _SAFE_TEXT))
            tool_calls = None
            if kind == "planner_tools":
                n_calls = draw(st.integers(min_value=1, max_value=3))
                tool_calls = []
                for c_idx in range(n_calls):
                    t_kind = draw(st.sampled_from(["read_file", "run_command", "manage_task"]))
                    if t_kind == "read_file":
                        tool_calls.append({"name": "read_file", "args": {"Path": f"src/f{c_idx}.py"}})
                    elif t_kind == "run_command":
                        tool_calls.append({"name": "run_command", "args": {"CommandLine": f"echo {c_idx}"}})
                    else:
                        tool_calls.append({"name": "manage_task", "args": {"Action": "list"}})

            if tokenized:
                model = draw(_MODELS)
                inp = draw(st.integers(min_value=0, max_value=5000))
                cr = draw(st.integers(min_value=0, max_value=5000))
                out = draw(st.integers(min_value=1, max_value=1000))
                expected_in += inp
                expected_cache_read += cr
                expected_out += out
                rec = _planner(step, content, inp, out, model=model, thinking=thinking, tool_calls=tool_calls, cache_read_tokens=cr, ts=ts)
            else:
                rec = _planner(step, content, model=None, thinking=thinking, tool_calls=tool_calls, ts=ts)
            raw_lines.append(json.dumps(rec) + "\n")
            last_emitted_planner = rec
            p_step = step
            step += 1

            # Emit GENERIC results for some/all tool calls (occasionally skipping a result step)
            if tool_calls:
                for k in range(len(tool_calls)):
                    r_step = p_step + 1 + k
                    skip = draw(st.booleans()) if k == len(tool_calls) - 1 else False
                    if not skip:
                        g_status = draw(st.sampled_from(["DONE", "RUNNING", "ERROR", "INVALID"]))
                        g_body = draw(st.one_of(st.just(""), _SAFE_TEXT))
                        g_err = draw(_SAFE_TEXT) if g_status in ("ERROR", "INVALID") else None
                        raw_lines.append(json.dumps(_generic(r_step, g_body, status=g_status, error=g_err)) + "\n")
                    step = max(step, r_step + 1)

        # Occasionally inject blank, malformed JSON, or duplicate step_index <= last_step line
        noise = draw(st.sampled_from(["none", "none", "none", "blank", "malformed", "duplicate"]))
        if noise == "blank":
            raw_lines.append("\n")
        elif noise == "malformed":
            raw_lines.append("{not-json-line\n")
        elif noise == "duplicate" and last_emitted_planner is not None:
            raw_lines.append(json.dumps(last_emitted_planner) + "\n")

    n_lines = len(raw_lines)
    if n_lines > 1:
        cut_points = sorted(draw(st.sets(st.integers(min_value=1, max_value=n_lines - 1), min_size=1, max_size=min(6, n_lines - 1))))
    else:
        cut_points = []
    return sub_id, raw_lines, cut_points, (expected_in, expected_cache_read, expected_out)


@given(scenario=_agy_transcript_scenario())
def test_d11_property_incremental_vs_oneshot_equivalence_and_token_conservation(scenario):
    """D11: feeding arbitrary transcript_full.jsonl chunks incrementally to AgySubagentTranscript.update(None)
    produces the exact same chat.items, usage tokens/cost_usd/by_model, and watch.progress() as one-shot
    reading, and counts every valid PLANNER_RESPONSE step's tokens exactly once."""
    sub_id, raw_lines, cut_points, (expected_in, expected_cache_read, expected_out) = scenario

    with tempfile.TemporaryDirectory(prefix="agy-prop-") as td:
        root = Path(td)
        inc_path = root / "inc.jsonl"
        one_path = root / "one.jsonl"

        # One-shot read
        write_jsonl(one_path, raw_lines, mtime=FIXED_MTIME)
        one = AgySubagentTranscript(one_path, sub_id, cwd="")
        one.update(None)

        # Incremental chunked reads across arbitrary boundaries 0 < c_1 < ... < N
        inc = AgySubagentTranscript(inc_path, sub_id, cwd="")
        bounds = [0, *cut_points, len(raw_lines)]
        for start_i, end_i in zip(bounds, bounds[1:]):
            write_jsonl(inc_path, raw_lines[start_i:end_i], append=True, mtime=FIXED_MTIME)
            inc.update(None)

        assert inc.chat.items == one.chat.items
        assert inc.usage.result()["tokens"] == one.usage.result()["tokens"]
        assert inc.usage.result()["cost_usd"] == one.usage.result()["cost_usd"]
        assert inc.usage.result()["by_model"] == one.usage.result()["by_model"]
        assert inc.watch.progress() == one.watch.progress()

        # Exact token conservation
        assert inc.usage.result()["tokens"] == {
            "input": expected_in,
            "output": expected_out,
            "cache_write_5m": 0,
            "cache_write_1h": 0,
            "cache_read": expected_cache_read,
        }
