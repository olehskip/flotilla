"""Tests for specs/agy-doing-steps.md (D1-D12): Antigravity update_steps checklist in Doing and Overview."""

from __future__ import annotations

import ast
import asyncio
import builtins
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest
from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from conftest import REPO
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE, TS_DIR
from test_starred import AUTH, cards_by_name

from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.drivers import DRIVERS
from flotilla.drivers.antigravity import AntigravityTranscripts, backfill_history
from flotilla.drivers.base import Driver
from flotilla.drivers.codex import CodexDriver, CodexTranscripts
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts

FRONTEND = REPO / "frontend"
SESSIONS_DIR = FRONTEND / "src" / "entities" / "sessions"
MODEL_TS = SESSIONS_DIR / "model.ts"
DOING_PANEL_TSX = SESSIONS_DIR / "DoingPanel.tsx"
DOCS_DIR = REPO / "docs"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

MODEL = "gemini-4-neon-high"
BASE_TS = "2026-12-16T10:00:00.000Z"

STATUS_MAP = {
    "done": "completed",
    "completed": "completed",
    "in_progress": "in_progress",
    "skipped": "skipped",
    "failed": "failed",
    "pending": "pending",
}

D1_INPUT_STEPS = [
    {"title": "  Inspect repo  ", "status": "done"},
    {"title": "Write spec", "status": "in_progress"},
    {"title": "Old probe", "status": "skipped"},
    {"title": "Broken step", "status": "failed"},
    {"title": "Deploy", "status": "pending"},
    {"title": "Already done", "status": "completed"},
]

D1_EXPECTED_TASKS = [
    {"id": "1", "subject": "Inspect repo", "activeForm": None, "status": "completed"},
    {"id": "2", "subject": "Write spec", "activeForm": None, "status": "in_progress"},
    {"id": "3", "subject": "Old probe", "activeForm": None, "status": "skipped"},
    {"id": "4", "subject": "Broken step", "activeForm": None, "status": "failed"},
    {"id": "5", "subject": "Deploy", "activeForm": None, "status": "pending"},
    {"id": "6", "subject": "Already done", "activeForm": None, "status": "completed"},
]


# ---- Shared isolated helpers


def _agy_jsonl(state: Path, sid: str) -> Path:
    return state / "antigravity" / f"{sid}.jsonl"


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    return path


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _update_steps_record(
    ts: str,
    msg_id: str,
    steps: Any,
    *,
    tool_name: str = "Run update_steps",
    tool_id: str | None = None,
    sid: str = "s",
) -> dict[str, Any]:
    """Build an assistant transcript record calling update_steps."""
    uid = tool_id or f"tu-{msg_id}"
    return assistant(ts, msg_id, [tool_use(uid, tool_name, {"steps": steps})], usage(10, 5, 0, 0), model=MODEL, sid=sid)


def _make_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient wired via R.flotilla with a temp agy_home."""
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

    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
        agy_home=agy_home,
    )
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


def _add_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    agent: str,
    driver: str | None,
    kind: str = "sdk",
    session_id: str | None = "auto",
    running: bool = True,
    status: str = "idle",
    cwd: Path | None = None,
    ts: str = BASE_TS,
    board_id: str | None = None,
) -> tuple[str, str | None]:
    """Register a session in server.log without touching transcript files."""
    bid = board_id or uuid.uuid4().hex
    sid = str(uuid.uuid4()) if session_id == "auto" else session_id
    session_dir = cwd if cwd is not None else (tmp_path / name)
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
    server.log.append(
        {
            "ts": at(ts, 1),
            "type": "session_state",
            "name": name,
            "running": running,
            "at_shell": False,
            "attached": False,
            "status": status,
            "session_id": sid,
            "cwd": str(session_dir),
        }
    )
    return bid, sid


def _write_agy_session_files(
    server: Server,
    sid: str,
    records: list[dict[str, Any]],
    *,
    acp_sid: str = "acp-main-1",
    model: str = MODEL,
) -> Path:
    """Write state/antigravity/<sid>.{json,jsonl} for an Antigravity session."""
    agy_dir = server.config.state / "antigravity"
    agy_dir.mkdir(parents=True, exist_ok=True)
    (agy_dir / f"{sid}.json").write_text(
        json.dumps({"session_id": sid, "acp_session_id": acp_sid, "model": model}),
        encoding="utf-8",
    )
    return _write_jsonl(agy_dir / f"{sid}.jsonl", records)


def _write_claude_tasks(claude_home: Path, sid: str, items: list[dict[str, Any]]) -> Path:
    """Write Claude task JSON files under <claude_home>/tasks/<sid>/<id>.json."""
    folder = claude_home / "tasks" / sid
    folder.mkdir(parents=True, exist_ok=True)
    for item in items:
        (folder / f"{item['id']}.json").write_text(json.dumps(item), encoding="utf-8")
    return folder


# ==============================================================================
# D1: Parsing and status mapping
# ==============================================================================


@pytest.mark.parametrize("tool_name", ["Run update_steps", "update_steps"])
def test_d1_parsing_and_status_mapping_both_tool_names(tmp_path, tool_name):
    """D1: Run update_steps and update_steps map all 6 step statuses, trim titles, and index 1..N untruncated."""
    state = tmp_path / "state"
    agy_home = tmp_path / "agy_home"
    sid = "sid-d1"
    _write_jsonl(
        _agy_jsonl(state, sid),
        [
            user_prompt(BASE_TS, "build feature", sid=sid),
            _update_steps_record(at(BASE_TS, 2), "m1", D1_INPUT_STEPS, tool_name=tool_name, sid=sid),
        ],
    )

    tr = AntigravityTranscripts(state, sid, agy_home=agy_home, cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == D1_EXPECTED_TASKS

    # Large checklist beyond ChatReader's input truncation limit is parsed completely without truncation.
    many_steps = [{"title": f"Step {i:02d} " + ("x" * 120), "status": "done" if i % 2 else "pending"} for i in range(1, 21)]
    _append_jsonl(
        _agy_jsonl(state, sid),
        [_update_steps_record(at(BASE_TS, 5), "m2", many_steps, tool_name=tool_name, sid=sid)],
    )
    tr.update(None)
    assert tr.tasks() == [
        {
            "id": str(i),
            "subject": f"Step {i:02d} " + ("x" * 120),
            "activeForm": None,
            "status": "completed" if i % 2 else "pending",
        }
        for i in range(1, 21)
    ]


def test_d1_missing_empty_or_no_update_steps_returns_empty(tmp_path):
    """D1: missing transcript, empty transcript, or transcript without update_steps returns []."""
    state = tmp_path / "state"
    agy_home = tmp_path / "agy_home"

    tr_missing = AntigravityTranscripts(state, "missing-sid", agy_home=agy_home, cwd=str(tmp_path))
    assert tr_missing.tasks() == []
    tr_missing.update(None)
    assert tr_missing.tasks() == []

    _write_jsonl(_agy_jsonl(state, "empty-sid"), [])
    tr_empty = AntigravityTranscripts(state, "empty-sid", agy_home=agy_home, cwd=str(tmp_path))
    tr_empty.update(None)
    assert tr_empty.tasks() == []

    _write_jsonl(
        _agy_jsonl(state, "other-tools-sid"),
        [
            user_prompt(BASE_TS, "check repo", sid="other-tools-sid"),
            assistant(
                at(BASE_TS, 1),
                "m1",
                [tool_use("u1", "Read", {"file_path": "/repo/a.py"}), text("checked")],
                usage(5, 5, 0, 0),
                model=MODEL,
                sid="other-tools-sid",
            ),
            tool_result(at(BASE_TS, 2), "u1", sid="other-tools-sid"),
        ],
    )
    tr_other = AntigravityTranscripts(state, "other-tools-sid", agy_home=agy_home, cwd=str(tmp_path))
    tr_other.update(None)
    assert tr_other.tasks() == []


# ==============================================================================
# D2: Full replacement, explicit clear, multiple blocks, and tool_result independence
# ==============================================================================


def test_d2_full_replacement_reindexes_and_explicit_clear(tmp_path):
    """D2: a later valid update_steps replaces the list completely re-indexed from '1', and steps=[] clears it."""
    state = tmp_path / "state"
    sid = "sid-d2-replace"
    path = _agy_jsonl(state, sid)
    _write_jsonl(path, [_update_steps_record(BASE_TS, "m1", D1_INPUT_STEPS, sid=sid)])

    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == D1_EXPECTED_TASKS

    _append_jsonl(
        path,
        [
            _update_steps_record(
                at(BASE_TS, 5),
                "m2",
                [
                    {"title": "Run suite", "status": "done"},
                    {"title": "Ship release", "status": "in_progress"},
                ],
                sid=sid,
            )
        ],
    )
    tr.update(None)
    assert tr.tasks() == [
        {"id": "1", "subject": "Run suite", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Ship release", "activeForm": None, "status": "in_progress"},
    ]

    _append_jsonl(path, [_update_steps_record(at(BASE_TS, 10), "m3", [], tool_name="update_steps", sid=sid)])
    tr.update(None)
    assert tr.tasks() == []

    _append_jsonl(
        path,
        [_update_steps_record(at(BASE_TS, 15), "m4", [{"title": "After clear", "status": "pending"}], sid=sid)],
    )
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "After clear", "activeForm": None, "status": "pending"}]


def test_d2_multiple_update_steps_blocks_in_one_record_last_valid_wins(tmp_path):
    """D2: when one assistant record contains multiple update_steps tool_use blocks, the last valid block wins."""
    state = tmp_path / "state"
    sid = "sid-d2-multi"
    path = _agy_jsonl(state, sid)
    _write_jsonl(
        path,
        [
            assistant(
                BASE_TS,
                "m1",
                [
                    tool_use(
                        "u1",
                        "Run update_steps",
                        {"steps": [{"title": "Early A", "status": "done"}, {"title": "Early B", "status": "pending"}]},
                    ),
                    tool_use("u2", "Read", {"file_path": "/tmp/x.py"}),
                    tool_use(
                        "u3",
                        "update_steps",
                        {"steps": [{"title": "Winner step", "status": "in_progress"}]},
                    ),
                    tool_use("u4", "Run update_steps", {"steps": "not-a-list"}),
                ],
                usage(10, 5, 0, 0),
                model=MODEL,
                sid=sid,
            )
        ],
    )

    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "Winner step", "activeForm": None, "status": "in_progress"}]

    # Last valid block being explicit clear [] wins over an earlier non-empty block in the same record.
    _append_jsonl(
        path,
        [
            assistant(
                at(BASE_TS, 5),
                "m2",
                [
                    tool_use("u5", "Run update_steps", {"steps": [{"title": "Temporary", "status": "pending"}]}),
                    tool_use("u6", "Run update_steps", {"steps": []}),
                ],
                usage(10, 5, 0, 0),
                model=MODEL,
                sid=sid,
            )
        ],
    )
    tr.update(None)
    assert tr.tasks() == []


@pytest.mark.parametrize(
    "result_spec",
    [
        None,
        {"content": "", "is_error": False},
        {"content": "OK", "is_error": False},
        {"content": "ended", "is_error": True},
    ],
    ids=["absent", "empty", "ok", "synthetic-error-ended"],
)
def test_d2_tool_result_independence(tmp_path, result_spec):
    """D2: checklist is kept regardless of absent, empty, OK, or is_error=True synthetic 'ended' tool_result."""
    state = tmp_path / "state"
    sid = "sid-d2-result"
    records: list[dict[str, Any]] = [
        _update_steps_record(
            BASE_TS,
            "m1",
            [{"title": "Keep me", "status": "in_progress"}],
            tool_id="tu-keep",
            sid=sid,
        )
    ]
    if result_spec is not None:
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": "tu-keep",
            "content": result_spec["content"],
        }
        if result_spec["is_error"]:
            block["is_error"] = True
        records.append(
            {
                "type": "user",
                "timestamp": at(BASE_TS, 1),
                "sessionId": sid,
                "uuid": "r-tu-keep",
                "message": {"role": "user", "content": [block]},
            }
        )

    _write_jsonl(_agy_jsonl(state, sid), records)
    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "Keep me", "activeForm": None, "status": "in_progress"}]


# ==============================================================================
# D3: Malformed inputs and non-matching records
# ==============================================================================


def test_d3_malformed_update_steps_inputs_ignored_and_preserve_prior(tmp_path):
    """D3: malformed update_steps inputs (non-dict, missing/non-list steps, zero valid items) do not raise and preserve prior tasks."""
    state = tmp_path / "state"
    sid = "sid-d3-bad"
    path = _agy_jsonl(state, sid)
    initial = [
        {"title": "Stable 1", "status": "done"},
        {"title": "Stable 2", "status": "pending"},
    ]
    expected = [
        {"id": "1", "subject": "Stable 1", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Stable 2", "activeForm": None, "status": "pending"},
    ]

    # Starting from empty with malformed input stays [].
    malformed_inputs: list[Any] = [
        None,
        "steps string",
        123,
        ["not", "a", "dict"],
        {},
        {"other": []},
        {"steps": None},
        {"steps": "not-a-list"},
        {"steps": {"title": "Wrong container", "status": "done"}},
        {"steps": 42},
        {
            "steps": [
                "not-a-dict",
                42,
                None,
                {"status": "done"},
                {"title": "   \t\n", "status": "done"},
                {"title": 99, "status": "pending"},
                {"title": "Bad status", "status": "cancelled"},
                {"title": "Non-str status", "status": True},
            ]
        },
    ]

    empty_bad = [
        assistant(
            at(BASE_TS, idx),
            f"mb-{idx}",
            [tool_use(f"ub-{idx}", "Run update_steps" if idx % 2 == 0 else "update_steps", bad_inp)],
            usage(1, 1, 0, 0),
            model=MODEL,
            sid=sid,
        )
        for idx, bad_inp in enumerate(malformed_inputs)
    ]
    _write_jsonl(path, empty_bad)
    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == []

    # Establish valid checklist, then feed every malformed input again -> preserved unchanged.
    _append_jsonl(path, [_update_steps_record(at(BASE_TS, 50), "m-good", initial, sid=sid)])
    tr.update(None)
    assert tr.tasks() == expected

    after_bad = [
        assistant(
            at(BASE_TS, 60 + idx),
            f"ma-{idx}",
            [tool_use(f"ua-{idx}", "update_steps" if idx % 2 == 0 else "Run update_steps", bad_inp)],
            usage(1, 1, 0, 0),
            model=MODEL,
            sid=sid,
        )
        for idx, bad_inp in enumerate(malformed_inputs)
    ]
    _append_jsonl(path, after_bad)
    tr.update(None)
    assert tr.tasks() == expected


def test_d3_mixed_valid_and_malformed_step_items_keeps_valid_sequentially(tmp_path):
    """D3: mixed steps list skips malformed entries and keeps valid entries in order with sequential '1'..'k' ids."""
    state = tmp_path / "state"
    sid = "sid-d3-mixed"
    mixed_steps = [
        "string-entry",
        None,
        {"title": "First valid", "status": "done"},
        {"status": "pending"},
        {"title": 123, "status": "done"},
        {"title": "   \t ", "status": "in_progress"},
        {"title": "  Second valid  ", "status": "in_progress"},
        {"title": "Unknown status", "status": "cancelled"},
        {"title": "Case mismatch", "status": "DONE"},
        {"title": "Missing status"},
        {"title": "Non-str status", "status": 2},
        {"title": "Third valid", "status": "failed"},
        ["nested", "list"],
    ]
    _write_jsonl(_agy_jsonl(state, sid), [_update_steps_record(BASE_TS, "m1", mixed_steps, sid=sid)])

    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == [
        {"id": "1", "subject": "First valid", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Second valid", "activeForm": None, "status": "in_progress"},
        {"id": "3", "subject": "Third valid", "activeForm": None, "status": "failed"},
    ]


def test_d3_non_assistant_usage_only_and_other_tools_leave_tasks_unchanged(tmp_path):
    """D3: non-assistant records, usageOnly=True records, and other tool names with a 'steps' key are ignored."""
    state = tmp_path / "state"
    sid = "sid-d3-ignore"
    path = _agy_jsonl(state, sid)
    _write_jsonl(
        path,
        [_update_steps_record(BASE_TS, "m1", [{"title": "Real task", "status": "in_progress"}], sid=sid)],
    )
    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    expected = [{"id": "1", "subject": "Real task", "activeForm": None, "status": "in_progress"}]
    assert tr.tasks() == expected

    spoof_block = tool_use("u-spoof", "Run update_steps", {"steps": [{"title": "Spoofed", "status": "done"}]})
    _append_jsonl(
        path,
        [
            # Non-assistant record (user) carrying a tool_use-shaped block
            {
                "type": "user",
                "timestamp": at(BASE_TS, 2),
                "sessionId": sid,
                "uuid": "u-user-spoof",
                "message": {"role": "user", "content": [spoof_block]},
            },
            # Non-assistant record (system)
            {
                "type": "system",
                "timestamp": at(BASE_TS, 3),
                "sessionId": sid,
                "uuid": "u-sys-spoof",
                "message": {"role": "assistant", "content": [spoof_block]},
            },
            # Assistant record with usageOnly: True
            {
                "type": "assistant",
                "timestamp": at(BASE_TS, 4),
                "sessionId": sid,
                "usageOnly": True,
                "message": {
                    "id": "m-usage-only",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [spoof_block],
                    "usage": usage(10, 5, 0, 0),
                },
            },
            # Assistant record with different tool names that still pass input={"steps": [...]}
            assistant(
                at(BASE_TS, 5),
                "m-other-tool",
                [
                    tool_use("u-o1", "update_plan", {"steps": [{"title": "Plan", "status": "pending"}]}),
                    tool_use("u-o2", "mcp__foo__update_steps", {"steps": [{"title": "MCP", "status": "pending"}]}),
                    tool_use("u-o3", "Run update_steps_extra", {"steps": [{"title": "Extra", "status": "pending"}]}),
                ],
                usage(5, 5, 0, 0),
                model=MODEL,
                sid=sid,
            ),
        ],
    )
    tr.update(None)
    assert tr.tasks() == expected


# ==============================================================================
# D4: Incremental append and file truncation / replacement restart
# ==============================================================================


def test_d4_incremental_append_updates_without_rereading_earlier_bytes(tmp_path, monkeypatch):
    """D4: appending a new update_steps line updates tasks() without re-reading earlier transcript bytes."""
    state = tmp_path / "state"
    sid = "sid-d4-inc"
    path = _agy_jsonl(state, sid)
    padding_text = "P" * 16384
    _write_jsonl(
        path,
        [
            assistant(BASE_TS, "m0", [text(padding_text)], usage(1, 1, 0, 0), model=MODEL, sid=sid),
            _update_steps_record(at(BASE_TS, 1), "m1", [{"title": "Initial", "status": "pending"}], sid=sid),
        ],
    )
    initial_size = path.stat().st_size
    assert initial_size > 16384

    bytes_read = 0
    real_open = builtins.open
    real_path_open = Path.open
    target_path = str(path.resolve())

    class _CountingFile:
        def __init__(self, fh):
            self._fh = fh

        def _count(self, data):
            nonlocal bytes_read
            if isinstance(data, bytes):
                bytes_read += len(data)
            elif isinstance(data, str):
                bytes_read += len(data.encode("utf-8"))
            return data

        def read(self, *args, **kwargs):
            return self._count(self._fh.read(*args, **kwargs))

        def readline(self, *args, **kwargs):
            return self._count(self._fh.readline(*args, **kwargs))

        def readlines(self, *args, **kwargs):
            lines = self._fh.readlines(*args, **kwargs)
            for ln in lines:
                self._count(ln)
            return lines

        def __iter__(self):
            return self

        def __next__(self):
            return self._count(next(self._fh))

        def __enter__(self):
            self._fh.__enter__()
            return self

        def __exit__(self, *args):
            return self._fh.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._fh, name)

    def _matches_target(file) -> bool:
        if not isinstance(file, (str, bytes, os.PathLike)):
            return False
        s = os.fspath(file)
        if isinstance(s, bytes):
            s = s.decode("utf-8", errors="ignore")
        try:
            return str(Path(s).resolve()) == target_path
        except OSError:
            return False

    def spy_open(file, *args, **kwargs):
        fh = real_open(file, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if "r" in str(mode) and _matches_target(file):
            return _CountingFile(fh)
        return fh

    def spy_path_open(self, *args, **kwargs):
        fh = real_path_open(self, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if "r" in str(mode) and _matches_target(self):
            return _CountingFile(fh)
        return fh

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(Path, "open", spy_path_open)

    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "Initial", "activeForm": None, "status": "pending"}]
    assert bytes_read >= initial_size

    # Append a small record; second update(None) must read only the newly appended tail.
    bytes_read = 0
    _append_jsonl(
        path,
        [_update_steps_record(at(BASE_TS, 5), "m2", [{"title": "Appended", "status": "done"}], sid=sid)],
    )
    appended_bytes = path.stat().st_size - initial_size
    tr.update(None)

    assert tr.tasks() == [{"id": "1", "subject": "Appended", "activeForm": None, "status": "completed"}]
    assert 0 < bytes_read <= appended_bytes + 64, (bytes_read, appended_bytes, initial_size)


def test_d4_truncation_and_atomic_replace_reset_checklist(tmp_path):
    """D4: truncating or atomically replacing state/antigravity/<sid>.jsonl resets tasks() to [] or the new checklist."""
    state = tmp_path / "state"
    sid = "sid-d4-reset"
    path = _agy_jsonl(state, sid)

    # 1. Truncation strictly shorter with no update_steps -> [].
    _write_jsonl(
        path,
        [
            assistant(BASE_TS, "m0", [text("X" * 4096)], usage(1, 1, 0, 0), model=MODEL, sid=sid),
            _update_steps_record(at(BASE_TS, 1), "m1", D1_INPUT_STEPS, sid=sid),
        ],
    )
    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    tr.update(None)
    assert tr.tasks() == D1_EXPECTED_TASKS

    _write_jsonl(path, [user_prompt(at(BASE_TS, 10), "fresh short", sid=sid)])
    tr.update(None)
    assert tr.tasks() == []

    # 2. Truncation strictly shorter with a new update_steps -> only the new checklist.
    _write_jsonl(
        path,
        [
            assistant(at(BASE_TS, 11), "m2", [text("Y" * 4096)], usage(1, 1, 0, 0), model=MODEL, sid=sid),
            _update_steps_record(at(BASE_TS, 12), "m3", D1_INPUT_STEPS, sid=sid),
        ],
    )
    tr.update(None)
    assert tr.tasks() == D1_EXPECTED_TASKS

    _write_jsonl(path, [_update_steps_record(at(BASE_TS, 15), "m4", [{"title": "After truncate", "status": "done"}], sid=sid)])
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "After truncate", "activeForm": None, "status": "completed"}]

    # 3. Atomic os.replace (new inode) even when replacement is larger than previous file -> reset to [] / new checklist.
    tmp_empty = path.with_suffix(".jsonl.tmp1")
    _write_jsonl(
        tmp_empty,
        [assistant(at(BASE_TS, 20), "m5", [text("Z" * 8192)], usage(1, 1, 0, 0), model=MODEL, sid=sid)],
    )
    os.replace(tmp_empty, path)
    tr.update(None)
    assert tr.tasks() == []

    tmp_new = path.with_suffix(".jsonl.tmp2")
    _write_jsonl(
        tmp_new,
        [
            assistant(at(BASE_TS, 21), "m6", [text("W" * 10240)], usage(1, 1, 0, 0), model=MODEL, sid=sid),
            _update_steps_record(at(BASE_TS, 22), "m7", [{"title": "Replaced step", "status": "skipped"}], sid=sid),
        ],
    )
    os.replace(tmp_new, path)
    tr.update(None)
    assert tr.tasks() == [{"id": "1", "subject": "Replaced step", "activeForm": None, "status": "skipped"}]


# ==============================================================================
# D5: Main-transcript isolation from subagents and delegates
# ==============================================================================


def test_d5_main_transcript_isolated_from_delegates_and_native_subagents(tmp_path, monkeypatch):
    """D5: update_steps calls in delegate or native Antigravity subagent transcripts never populate or overwrite parent tasks."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = "acp-d5-parent"
    bid, sid = _add_session(server, tmp_path, "agy_d5", agent="antigravity", driver="antigravity", running=True)
    assert sid is not None
    main_path = _write_agy_session_files(server, sid, [user_prompt(BASE_TS, "coordinate", sid=sid)], acp_sid=acp_sid)

    # Delegate transcript containing Run update_steps (under both board_id and session_id paths).
    del_records = [
        user_prompt(BASE_TS, "delegate work"),
        _update_steps_record(at(BASE_TS, 2), "dm1", [{"title": "Delegate step", "status": "in_progress"}]),
    ]
    for caller_key in (bid, sid):
        del_dir = server.config.state / "delegates" / caller_key
        del_dir.mkdir(parents=True, exist_ok=True)
        (del_dir / "run1.json").write_text(
            json.dumps({"id": "run1", "acp_session_id": "acp-del-1", "model": MODEL, "agent": "antigravity"}),
            encoding="utf-8",
        )
        _write_jsonl(del_dir / "run1.jsonl", del_records)

    # Native Antigravity subagent registered under <agy_home>/brain/<acp_sid>/.system_generated/subagents/
    sub_id = "sub-d5-1"
    sub_meta = agy_home / "brain" / acp_sid / ".system_generated" / "subagents" / f"{sub_id}.json"
    sub_meta.parent.mkdir(parents=True, exist_ok=True)
    sub_meta.write_text(
        json.dumps(
            {
                "conversationId": sub_id,
                "state": "SUBAGENT_STATE_ALIVE",
                "subagentDescriptor": {"typeName": "worker", "role": "Sub Worker"},
            }
        ),
        encoding="utf-8",
    )
    sub_transcript = agy_home / "brain" / sub_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_jsonl(
        sub_transcript,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": MODEL,
                "content": "",
                "created_at": "2026-12-16T10:00:02Z",
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {"steps": [{"title": "Native subagent step", "status": "in_progress"}]},
                    }
                ],
            }
        ],
    )

    # Direct AntigravityTranscripts check and HTTP /doing check: parent has no tasks.
    tr = AntigravityTranscripts(server.config.state, sid, agy_home=agy_home, cwd=str(tmp_path / "agy_d5"))
    tr.update(None)
    assert tr.tasks() == []

    resp = client.get("/api/sessions/agy_d5/doing", auth=AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tasks"] == []

    # Parent writes its own checklist; subsequent delegate & subagent update_steps must not overwrite it.
    _append_jsonl(
        main_path,
        [
            _update_steps_record(
                at(BASE_TS, 10),
                "pm1",
                [{"title": "Parent task 1", "status": "done"}, {"title": "Parent task 2", "status": "pending"}],
                sid=sid,
            )
        ],
    )
    _append_jsonl(
        server.config.state / "delegates" / bid / "run1.jsonl",
        [_update_steps_record(at(BASE_TS, 12), "dm2", [{"title": "Delegate override", "status": "failed"}])],
    )
    _append_jsonl(
        sub_transcript,
        [
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": MODEL,
                "content": "",
                "created_at": "2026-12-16T10:00:13Z",
                "tool_calls": [
                    {
                        "name": "Run update_steps",
                        "args": {"steps": [{"title": "Subagent override", "status": "failed"}]},
                    }
                ],
            }
        ],
    )

    expected_parent = [
        {"id": "1", "subject": "Parent task 1", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Parent task 2", "activeForm": None, "status": "pending"},
    ]
    tr.update(None)
    assert tr.tasks() == expected_parent
    resp2 = client.get("/api/sessions/agy_d5/doing", auth=AUTH)
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["tasks"] == expected_parent


# ==============================================================================
# D6: Agent-neutral chat_source.tasks() across all drivers and callers
# ==============================================================================


def test_d6_session_transcripts_tasks_claude_order_skips_bad_and_works_without_main(tmp_path):
    """D6: SessionTranscripts.tasks() returns numeric-ordered Claude tasks, skips dot/malformed files, works with main=None, and returns [] when absent."""
    claude_home = tmp_path / "claude"
    sid = "claude-sid-d6"
    folder = _write_claude_tasks(
        claude_home,
        sid,
        [
            {"id": "10", "subject": "Ship", "activeForm": "Shipping", "status": "pending"},
            {"id": "2", "subject": "Test", "activeForm": "Testing", "status": "in_progress"},
            {"id": "1", "subject": "Plan", "activeForm": "Planning", "status": "completed"},
        ],
    )
    (folder / ".lock").write_text("", encoding="utf-8")
    (folder / ".3.json").write_text(json.dumps({"id": "3", "subject": "Hidden", "status": "pending"}), encoding="utf-8")
    (folder / "4.json").write_text("{broken json", encoding="utf-8")

    # No main JSONL file exists -> tr.main is None, yet tasks() still works.
    tr = SessionTranscripts(claude_home, sid)
    tr.update(None)
    assert tr.main is None
    assert tr.tasks() == [
        {"id": "1", "subject": "Plan", "activeForm": "Planning", "status": "completed"},
        {"id": "2", "subject": "Test", "activeForm": "Testing", "status": "in_progress"},
        {"id": "10", "subject": "Ship", "activeForm": "Shipping", "status": "pending"},
    ]

    # Absent tasks directory returns [].
    tr_absent = SessionTranscripts(claude_home, "absent-sid")
    tr_absent.update(None)
    assert tr_absent.tasks() == []


def test_d6_antigravity_tasks_returns_fresh_copy_and_codex_returns_empty(tmp_path):
    """D6: AntigravityTranscripts.tasks() returns fresh list & dict copies ([] before any valid call); CodexTranscripts.tasks() returns []."""
    state = tmp_path / "state"
    claude_home = tmp_path / "claude"
    sid = "agy-copy-d6"

    tr = AntigravityTranscripts(state, sid, agy_home=tmp_path / "agy", cwd=str(tmp_path))
    before = tr.tasks()
    assert before == []
    before.append({"id": "99", "subject": "Pollute", "activeForm": None, "status": "pending"})
    assert tr.tasks() == []

    _write_jsonl(
        _agy_jsonl(state, sid),
        [_update_steps_record(BASE_TS, "m1", [{"title": "Immutable", "status": "done"}], sid=sid)],
    )
    tr.update(None)
    first = tr.tasks()
    assert first == [{"id": "1", "subject": "Immutable", "activeForm": None, "status": "completed"}]

    first[0]["subject"] = "MUTATED"
    first[0]["status"] = "failed"
    first.append({"id": "2", "subject": "Extra", "activeForm": None, "status": "pending"})

    second = tr.tasks()
    assert second == [{"id": "1", "subject": "Immutable", "activeForm": None, "status": "completed"}]
    assert second is not first
    assert second[0] is not first[0]

    codex_tr = CodexDriver.chat_source(claude_home, "codex-sid-d6", state=state)
    assert isinstance(codex_tr, CodexTranscripts)
    codex_tr.update(None)
    cx_tasks = codex_tr.tasks()
    assert cx_tasks == []
    cx_tasks.append({"id": "1", "subject": "Mutated", "activeForm": None, "status": "pending"})
    assert codex_tr.tasks() == []


def test_d6_server_and_starred_agent_neutral_tasks(tmp_path, monkeypatch):
    """D6: Server.doing and starred_snapshot load tasks via transcripts.tasks() with no agent/driver name branching."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    custom_tasks = [
        {"id": "1", "subject": "Custom done", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Custom active", "activeForm": "Running custom", "status": "in_progress"},
    ]

    class _CustomTranscripts(AntigravityTranscripts):
        def tasks(self) -> list[dict]:
            return [dict(item) for item in custom_tasks]

    class _CustomDriver(Driver):
        name = "custom_task_drv"
        CAPABILITIES = dict(Driver.CAPABILITIES)

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return _CustomTranscripts(state, session_id)

    monkeypatch.setitem(DRIVERS, "custom_task_drv", _CustomDriver)
    _add_session(server, tmp_path, "s_custom", agent="custom_task_drv", driver="custom_task_drv", running=True)

    doing_resp = client.get("/api/sessions/s_custom/doing", auth=AUTH)
    assert doing_resp.status_code == 200, doing_resp.text
    assert doing_resp.json()["tasks"] == custom_tasks

    starred_resp = client.get("/api/starred", auth=AUTH)
    assert starred_resp.status_code == 200, starred_resp.text
    card = cards_by_name(starred_resp.json())["s_custom"]
    assert card["tasks_done"] == 1
    assert card["tasks_total"] == 2
    assert card["active_task"] == "Running custom"

    # Static check: server.py (Server.doing) and starred.py (starred_snapshot) do not import doing.tasks
    # and do not branch on session["agent"] == "claude" to load tasks; both invoke .tasks().
    def _imports_doing_tasks(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("doing"):
                if any(alias.name == "tasks" for alias in node.names):
                    return True
        return False

    def _has_tasks_method_call(fn_node: ast.AST) -> bool:
        for n in ast.walk(fn_node):
            if not isinstance(n, ast.Call):
                continue
            if isinstance(n.func, ast.Attribute) and n.func.attr == "tasks":
                return True
            is_to_thread = (isinstance(n.func, ast.Attribute) and n.func.attr == "to_thread") or (
                isinstance(n.func, ast.Name) and n.func.id == "to_thread"
            )
            if is_to_thread and n.args and isinstance(n.args[0], ast.Attribute) and n.args[0].attr == "tasks":
                return True
        return False

    def _has_agent_branch_for_tasks(fn_node: ast.AST) -> bool:
        def _is_agent_driver_check(expr: ast.AST) -> bool:
            for n in ast.walk(expr):
                if isinstance(n, ast.Compare):
                    all_nodes = [n.left, *n.comparators]
                    has_agent_val = any(
                        isinstance(x, ast.Constant) and x.value in ("claude", "antigravity", "codex") for x in all_nodes
                    )
                    has_agent_key = any(
                        isinstance(x, ast.Constant) and x.value in ("agent", "driver") for x in ast.walk(n)
                    )
                    if has_agent_val and has_agent_key:
                        return True
            return False

        def _touches_tasks(node: ast.AST) -> bool:
            for n in ast.walk(node):
                if isinstance(n, ast.Attribute) and n.attr == "tasks":
                    return True
                if isinstance(n, ast.Name) and n.id == "tasks" and isinstance(n.ctx, ast.Store):
                    return True
            return False

        for n in ast.walk(fn_node):
            if isinstance(n, ast.If) and _is_agent_driver_check(n.test):
                if any(_touches_tasks(stmt) for stmt in (*n.body, *n.orelse)):
                    return True
            if isinstance(n, ast.IfExp) and _is_agent_driver_check(n.test):
                if _touches_tasks(n.body) or _touches_tasks(n.orelse):
                    return True
        return False

    server_tree = ast.parse((REPO / "flotilla" / "server.py").read_text(encoding="utf-8"))
    assert not _imports_doing_tasks(server_tree), "flotilla/server.py must not import doing.tasks"
    server_cls = next(n for n in server_tree.body if isinstance(n, ast.ClassDef) and n.name == "Server")
    doing_fn = next(
        n for n in server_cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "doing"
    )
    assert _has_tasks_method_call(doing_fn), "Server.doing must call transcripts.tasks()"
    assert not _has_agent_branch_for_tasks(doing_fn), "Server.doing must not branch on agent/driver to load tasks"

    starred_tree = ast.parse((REPO / "flotilla" / "coordination" / "starred.py").read_text(encoding="utf-8"))
    assert not _imports_doing_tasks(starred_tree), "flotilla/coordination/starred.py must not import doing.tasks"
    snap_fn = next(
        n
        for n in starred_tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "starred_snapshot"
    )
    assert _has_tasks_method_call(snap_fn), "starred_snapshot must call transcripts.tasks()"
    assert not _has_agent_branch_for_tasks(snap_fn), "starred_snapshot must not branch on agent/driver to load tasks"


# ==============================================================================
# D7: GET /api/sessions/{name}/doing end-to-end and zero-reload existing sessions
# ==============================================================================


def test_d7_doing_existing_running_and_stopped_agy_without_runner_reload(tmp_path, monkeypatch):
    """D7: freshly started serve with no runner connected returns update_steps tasks for both running and stopped Antigravity sessions."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    assert server.runners == {}

    _, sid_run = _add_session(
        server, tmp_path, "agy_run", agent="antigravity", driver="antigravity", running=True, status="idle"
    )
    _, sid_stop = _add_session(
        server, tmp_path, "agy_stop", agent="antigravity", driver="antigravity", running=False, status="unknown"
    )
    assert sid_run is not None and sid_stop is not None

    _write_agy_session_files(server, sid_run, [_update_steps_record(BASE_TS, "m1", D1_INPUT_STEPS, sid=sid_run)])
    _write_agy_session_files(
        server,
        sid_stop,
        [_update_steps_record(BASE_TS, "m2", [{"title": "Stopped task", "status": "failed"}], sid=sid_stop)],
    )

    r_run = client.get("/api/sessions/agy_run/doing", auth=AUTH)
    assert r_run.status_code == 200, r_run.text
    body_run = r_run.json()
    assert set(body_run) == {
        "activity", "tasks", "subagents", "background_tasks", "movable_tools", "runs", "watches", "jobs",
        "auto_reload_status", "auto_hibernate_status", "cache_warmth", "cold_cache_status", "mcp_activity"
    }
    assert body_run["tasks"] == D1_EXPECTED_TASKS

    r_stop = client.get("/api/sessions/agy_stop/doing", auth=AUTH)
    assert r_stop.status_code == 200, r_stop.text
    assert r_stop.json()["tasks"] == [{"id": "1", "subject": "Stopped task", "activeForm": None, "status": "failed"}]


def test_d7_doing_taken_over_agy_backfill_history(tmp_path, monkeypatch):
    """D7: a taken-over agy CLI session whose backfill_history wrote Run update_steps records returns those tasks via /doing."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    cid = str(uuid.uuid4())
    cwd = tmp_path / "agy_taken_over"
    cwd.mkdir(parents=True, exist_ok=True)

    native_transcript = agy_home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_jsonl(
        native_transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-16T10:00:00Z",
                "content": "<USER_REQUEST>\nFix tasks\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": MODEL,
                "created_at": "2026-12-16T10:00:01Z",
                "content": "",
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {
                            "steps": [
                                {"title": "Backfilled done", "status": "done"},
                                {"title": "Backfilled active", "status": "in_progress"},
                                {"title": "Backfilled skipped", "status": "skipped"},
                            ]
                        },
                    }
                ],
            },
        ],
    )

    ok = asyncio.run(backfill_history(server.config.state, cid, str(cwd), agy_home))
    assert ok is True
    assert _agy_jsonl(server.config.state, cid).exists()

    _add_session(
        server,
        tmp_path,
        "agy_taken_over",
        agent="antigravity",
        driver="antigravity",
        session_id=cid,
        cwd=cwd,
        running=True,
    )
    resp = client.get("/api/sessions/agy_taken_over/doing", auth=AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tasks"] == [
        {"id": "1", "subject": "Backfilled done", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Backfilled active", "activeForm": None, "status": "in_progress"},
        {"id": "3", "subject": "Backfilled skipped", "activeForm": None, "status": "skipped"},
    ]


def test_d7_doing_claude_sdk_legacy_screen_codex_and_none_session_id(tmp_path, monkeypatch):
    """D7: /doing returns <claude_home>/tasks/<sid> for Claude SDK & legacy screen sessions, and [] for Codex or session_id=None."""
    server, client, _ = _make_app(tmp_path, monkeypatch)

    _, sid_sdk = _add_session(server, tmp_path, "cl_sdk", agent="claude", driver="claude", kind="sdk")
    _, sid_scr = _add_session(server, tmp_path, "cl_screen", agent="claude", driver=None, kind="screen")
    _add_session(server, tmp_path, "cx_sess", agent="codex", driver="codex", kind="sdk")
    _add_session(server, tmp_path, "agy_nosid", agent="antigravity", driver="antigravity", session_id=None)
    _add_session(server, tmp_path, "cl_nosid", agent="claude", driver="claude", session_id=None)

    assert sid_sdk is not None and sid_scr is not None
    _write_claude_tasks(
        server.config.claude_home,
        sid_sdk,
        [
            {"id": "1", "subject": "SDK task 1", "activeForm": "Doing SDK 1", "status": "completed"},
            {"id": "2", "subject": "SDK task 2", "activeForm": "Doing SDK 2", "status": "in_progress"},
        ],
    )
    _write_claude_tasks(
        server.config.claude_home,
        sid_scr,
        [{"id": "1", "subject": "Legacy task", "activeForm": "Doing legacy", "status": "pending"}],
    )

    assert client.get("/api/sessions/cl_sdk/doing", auth=AUTH).json()["tasks"] == [
        {"id": "1", "subject": "SDK task 1", "activeForm": "Doing SDK 1", "status": "completed"},
        {"id": "2", "subject": "SDK task 2", "activeForm": "Doing SDK 2", "status": "in_progress"},
    ]
    assert client.get("/api/sessions/cl_screen/doing", auth=AUTH).json()["tasks"] == [
        {"id": "1", "subject": "Legacy task", "activeForm": "Doing legacy", "status": "pending"},
    ]
    assert client.get("/api/sessions/cx_sess/doing", auth=AUTH).json()["tasks"] == []
    assert client.get("/api/sessions/agy_nosid/doing", auth=AUTH).json()["tasks"] == []
    assert client.get("/api/sessions/cl_nosid/doing", auth=AUTH).json()["tasks"] == []


# ==============================================================================
# D8: GET /api/starred Overview cards
# ==============================================================================


def test_d8_starred_agy_counts_active_task_none_and_seq_bump(tmp_path, monkeypatch):
    """D8: Antigravity card reports exact tasks_done/tasks_total/active_task (None when none in_progress) and bumps seq when active_task or counts change."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    _, sid = _add_session(server, tmp_path, "agy_star", agent="antigravity", driver="antigravity", running=True)
    assert sid is not None

    initial_steps = [
        {"title": "Step A", "status": "done"},
        {"title": "Step B", "status": "done"},
        {"title": "Run tests", "status": "in_progress"},
        {"title": "Skip old", "status": "skipped"},
        {"title": "Bad try", "status": "failed"},
        {"title": "Ship it", "status": "pending"},
    ]
    path = _write_agy_session_files(server, sid, [_update_steps_record(BASE_TS, "m1", initial_steps, sid=sid)])

    card1 = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_star"]
    assert card1["tasks_done"] == 2
    assert card1["tasks_total"] == 6
    assert card1["active_task"] == "Run tests"
    assert isinstance(card1["seq"], int)

    # Change ONLY active_task while tasks_done (2) and tasks_total (6) remain identical -> seq must increase.
    same_counts_new_active = [
        {"title": "Step A", "status": "done"},
        {"title": "Step B", "status": "done"},
        {"title": "Run tests", "status": "pending"},
        {"title": "Skip old", "status": "skipped"},
        {"title": "Bad try", "status": "failed"},
        {"title": "Ship it", "status": "in_progress"},
    ]
    _append_jsonl(path, [_update_steps_record(at(BASE_TS, 5), "m2", same_counts_new_active, sid=sid)])
    card2 = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_star"]
    assert card2["tasks_done"] == 2
    assert card2["tasks_total"] == 6
    assert card2["active_task"] == "Ship it"
    assert card2["seq"] > card1["seq"]

    # No step in_progress -> active_task is None, seq increases.
    no_active = [
        {"title": "Step A", "status": "done"},
        {"title": "Step B", "status": "done"},
        {"title": "Run tests", "status": "pending"},
        {"title": "Skip old", "status": "skipped"},
        {"title": "Bad try", "status": "failed"},
        {"title": "Ship it", "status": "pending"},
    ]
    _append_jsonl(path, [_update_steps_record(at(BASE_TS, 10), "m3", no_active, sid=sid)])
    card3 = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_star"]
    assert card3["tasks_done"] == 2
    assert card3["tasks_total"] == 6
    assert card3["active_task"] is None
    assert card3["seq"] > card2["seq"]

    # Counts change (3/6, still active_task None) -> seq increases.
    counts_changed = [
        {"title": "Step A", "status": "done"},
        {"title": "Step B", "status": "done"},
        {"title": "Run tests", "status": "completed"},
        {"title": "Skip old", "status": "skipped"},
        {"title": "Bad try", "status": "failed"},
        {"title": "Ship it", "status": "pending"},
    ]
    _append_jsonl(path, [_update_steps_record(at(BASE_TS, 15), "m4", counts_changed, sid=sid)])
    card4 = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_star"]
    assert card4["tasks_done"] == 3
    assert card4["tasks_total"] == 6
    assert card4["active_task"] is None
    assert card4["seq"] > card3["seq"]

    # Unchanged poll does not bump seq.
    card5 = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_star"]
    assert card5["seq"] == card4["seq"]


def test_d8_starred_claude_and_codex_cards(tmp_path, monkeypatch):
    """D8: Claude cards keep tasks_done/tasks_total/active_task (activeForm or subject); Codex cards report 0/0/None."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    _, sid_cl_af = _add_session(server, tmp_path, "cl_af", agent="claude", driver="claude", running=True)
    _, sid_cl_subj = _add_session(server, tmp_path, "cl_subj", agent="claude", driver="claude", running=True)
    _add_session(server, tmp_path, "cx_star", agent="codex", driver="codex", running=True)

    assert sid_cl_af is not None and sid_cl_subj is not None
    _write_claude_tasks(
        server.config.claude_home,
        sid_cl_af,
        [
            {"id": "1", "subject": "Plan", "activeForm": "Planning", "status": "completed"},
            {"id": "2", "subject": "Build API", "activeForm": "Building API", "status": "in_progress"},
            {"id": "3", "subject": "Docs", "activeForm": "Writing docs", "status": "pending"},
        ],
    )
    _write_claude_tasks(
        server.config.claude_home,
        sid_cl_subj,
        [
            {"id": "1", "subject": "Fallback subject", "activeForm": None, "status": "in_progress"},
        ],
    )

    cards = cards_by_name(client.get("/api/starred", auth=AUTH).json())
    assert (cards["cl_af"]["tasks_done"], cards["cl_af"]["tasks_total"], cards["cl_af"]["active_task"]) == (
        1,
        3,
        "Building API",
    )
    assert (cards["cl_subj"]["tasks_done"], cards["cl_subj"]["tasks_total"], cards["cl_subj"]["active_task"]) == (
        0,
        1,
        "Fallback subject",
    )
    assert (cards["cx_star"]["tasks_done"], cards["cx_star"]["tasks_total"], cards["cx_star"]["active_task"]) == (
        0,
        0,
        None,
    )


# ==============================================================================
# D9: Conversation lifecycle: Safe compact, Switch agent, Restore
# ==============================================================================


def test_d9_lifecycle_safe_compact_switch_agent_and_restore(tmp_path, monkeypatch):
    """D9: Safe compact and Switch agent isolate new conversations from prior checklists; Restore returns the restored transcript's checklist."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    bid, sid1 = _add_session(server, tmp_path, "life", agent="antigravity", driver="antigravity", running=True)
    assert sid1 is not None

    checklist_v1 = [
        {"title": "Snap done", "status": "done"},
        {"title": "Snap active", "status": "in_progress"},
    ]
    expected_v1 = [
        {"id": "1", "subject": "Snap done", "activeForm": None, "status": "completed"},
        {"id": "2", "subject": "Snap active", "activeForm": None, "status": "in_progress"},
    ]
    v1_path = _write_agy_session_files(server, sid1, [_update_steps_record(BASE_TS, "m1", checklist_v1, sid=sid1)])

    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == expected_v1
    c_before = cards_by_name(client.get("/api/starred", auth=AUTH).json())["life"]
    assert (c_before["tasks_done"], c_before["tasks_total"], c_before["active_task"]) == (1, 2, "Snap active")

    # 1. Safe compact (clear) moves to sid2 with an empty transcript -> zero leakage from sid1.
    sid2 = str(uuid.uuid4())
    sid2_path = _write_agy_session_files(server, sid2, [user_prompt(at(BASE_TS, 10), "handoff", sid=sid2)])
    server.log.append(
        {
            "ts": at(BASE_TS, 10),
            "type": "session_conversation",
            "name": "life",
            "session_id": sid2,
            "previous": sid1,
            "reason": "clear",
        }
    )
    server.log.append(
        {
            "ts": at(BASE_TS, 11),
            "type": "session_state",
            "name": "life",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid2,
            "cwd": str(tmp_path / "life"),
        }
    )
    assert server.log.board["sessions"]["life"]["session_id"] == sid2
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == []
    c_clear = cards_by_name(client.get("/api/starred", auth=AUTH).json())["life"]
    assert (c_clear["tasks_done"], c_clear["tasks_total"], c_clear["active_task"]) == (0, 0, None)

    # New conversation sid2 records its own checklist.
    _append_jsonl(
        sid2_path,
        [_update_steps_record(at(BASE_TS, 15), "m2", [{"title": "Post-compact step", "status": "pending"}], sid=sid2)],
    )
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == [
        {"id": "1", "subject": "Post-compact step", "activeForm": None, "status": "pending"}
    ]

    # 2. Restore moves to a snapshot conversation copy (sid_restored) -> returns snapshot's checklist.
    sid_restored = str(uuid.uuid4())
    restored_path = _agy_jsonl(server.config.state, sid_restored)
    restored_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(v1_path, restored_path)
    (server.config.state / "antigravity" / f"{sid_restored}.json").write_text(
        json.dumps({"session_id": sid_restored, "acp_session_id": "acp-restored", "model": MODEL}),
        encoding="utf-8",
    )
    server.log.append(
        {
            "ts": at(BASE_TS, 20),
            "type": "session_conversation",
            "name": "life",
            "session_id": sid_restored,
            "previous": sid2,
            "reason": "restore",
        }
    )
    server.log.append(
        {
            "ts": at(BASE_TS, 21),
            "type": "session_state",
            "name": "life",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid_restored,
            "cwd": str(tmp_path / "life"),
        }
    )
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == expected_v1
    c_restored = cards_by_name(client.get("/api/starred", auth=AUTH).json())["life"]
    assert (c_restored["tasks_done"], c_restored["tasks_total"], c_restored["active_task"]) == (1, 2, "Snap active")

    # 3. Switch agent (antigravity -> claude -> antigravity fresh sid) -> no leakage across switches.
    sid_claude = str(uuid.uuid4())
    server.log.append(
        {
            "ts": at(BASE_TS, 30),
            "type": "session_driver",
            "session": bid,
            "driver": "claude",
            "from_driver": "antigravity",
            "model": "claude-opus-5-5",
            "effort": None,
            "previous": sid_restored,
            "session_id": sid_claude,
        }
    )
    server.log.append(
        {
            "ts": at(BASE_TS, 31),
            "type": "session_state",
            "name": "life",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid_claude,
            "cwd": str(tmp_path / "life"),
        }
    )
    assert server.log.board["sessions"]["life"]["driver"] == "claude"
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == []
    c_sw_cl = cards_by_name(client.get("/api/starred", auth=AUTH).json())["life"]
    assert (c_sw_cl["tasks_done"], c_sw_cl["tasks_total"], c_sw_cl["active_task"]) == (0, 0, None)

    _write_claude_tasks(
        server.config.claude_home,
        sid_claude,
        [{"id": "1", "subject": "Claude after switch", "activeForm": "Working on Claude", "status": "in_progress"}],
    )
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == [
        {"id": "1", "subject": "Claude after switch", "activeForm": "Working on Claude", "status": "in_progress"}
    ]

    sid_agy_new = str(uuid.uuid4())
    _write_agy_session_files(server, sid_agy_new, [])
    server.log.append(
        {
            "ts": at(BASE_TS, 40),
            "type": "session_driver",
            "session": bid,
            "driver": "antigravity",
            "from_driver": "claude",
            "model": MODEL,
            "effort": None,
            "previous": sid_claude,
            "session_id": sid_agy_new,
        }
    )
    server.log.append(
        {
            "ts": at(BASE_TS, 41),
            "type": "session_state",
            "name": "life",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid_agy_new,
            "cwd": str(tmp_path / "life"),
        }
    )
    assert client.get("/api/sessions/life/doing", auth=AUTH).json()["tasks"] == []
    c_sw_agy = cards_by_name(client.get("/api/starred", auth=AUTH).json())["life"]
    assert (c_sw_agy["tasks_done"], c_sw_agy["tasks_total"], c_sw_agy["active_task"]) == (0, 0, None)


# ==============================================================================
# D10: Frontend AgentTask and DoingPanel.tsx rendering
# ==============================================================================


_DOING_SSR_HARNESS = NODE_PREAMBLE + r"""
const hookState = { slots: [], idx: 0 };
function resetHooks() {
  hookState.slots = [];
  hookState.idx = 0;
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
  useCallback(fn) { return fn; },
  useMemo(fn) { return fn(); },
  useSyncExternalStore(_sub, getSnap, getServerSnap) { return (getServerSnap || getSnap)(); },
  useId: () => "id",
};

function flatText(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(flatText).join("");
  if (typeof node === "object" && node.type) {
    if (node.type === fakeReact.Fragment) return flatText(node.props && node.props.children);
    if (typeof node.type === "function") return flatText(node.type(node.props || {}));
    return flatText(node.props && node.props.children);
  }
  if (typeof node === "object" && node.props) return flatText(node.props.children);
  return "";
}

function renderTree(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(renderTree).join("");
  if (typeof node === "object" && node.type) {
    if (node.type === fakeReact.Fragment) return renderTree(node.props && node.props.children);
    if (typeof node.type === "function") return renderTree(node.type(node.props || {}));
    if (typeof node.type === "string") {
      const attrs = Object.entries(node.props || {})
        .filter(([k, v]) => k !== "children" && k !== "style" && v !== undefined && typeof v !== "function")
        .map(([k, v]) => `${k}=${JSON.stringify(String(v))}`)
        .join(" ");
      const inner = renderTree(node.props && node.props.children);
      return `<${node.type}${attrs ? " " + attrs : ""}>${inner}</${node.type}>`;
    }
    return renderTree(node.props && node.props.children);
  }
  return "";
}

const memStorage = {
  getItem() { return null; },
  setItem() {},
  removeItem() {},
};
const fakeWin = {
  localStorage: memStorage,
  addEventListener() {},
  removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};

const loadedMods = new Map();
function loadDoingPanel(abs, appendExport = "") {
  if (!appendExport && loadedMods.has(abs)) return loadedMods.get(abs).exports;
  const src = fs.readFileSync(abs, "utf8") + appendExport;
  const { outputText } = ts.transpileModule(src, {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  if (!appendExport) loadedMods.set(abs, mod);
  const req = (id) => {
    if (id === "react") return fakeReact;
    if (id === "react/jsx-runtime") {
      return {
        Fragment: fakeReact.Fragment,
        jsx: (t, p) => fakeReact.createElement(t, p),
        jsxs: (t, p) => fakeReact.createElement(t, p),
      };
    }
    if (id === "@ant-design/icons") {
      return new Proxy({}, {
        get(_t, prop) {
          if (prop === "__esModule") return true;
          return (p) => fakeReact.createElement("icon", { ...(p || {}), "data-icon": String(prop) });
        },
      });
    }
    if (id === "#board-ui") {
      const comp = (tag) => (p) => fakeReact.createElement(tag, p, p && p.children);
      return new Proxy({
        useNow: () => Date.parse("2026-12-16T10:01:00.000Z"),
        useResource: () => ({ data: null, load: async () => {}, error: null, loading: false }),
        usePolling: () => ({ refresh: () => {}, settled: async () => {} }),
        useAction: () => ({ pending: () => false, error: () => null, clearError: () => {}, run: async () => ({ status: "ok" }) }),
        EmptyValue: () => fakeReact.createElement("span", null, "-"),
      }, { get: (t, p) => (p in t ? t[p] : comp("div")) });
    }
    if (id === "antd") {
      const comp = (tag) => (p) => fakeReact.createElement(tag, p, p && p.children);
      const Typography = {
        Text: (p) => fakeReact.createElement("span", {
          ...(p || {}),
          "data-antd": "Typography.Text",
          "data-type": (p && p.type) || "",
          "data-delete": String(Boolean(p && p.delete)),
        }, p && p.children),
        Paragraph: comp("p"),
      };
      return new Proxy({
        Flex: comp("div"),
        Space: comp("div"),
        Tag: comp("span"),
        Badge: (p) => fakeReact.createElement("span", p, p && p.text, p && p.children),
        Spin: comp("span"),
        Tooltip: comp("span"),
        Button: comp("button"),
        Typography,
      }, { get: (t, p) => (p in t ? t[p] : comp("div")) });
    }
    if (id === "./board") return { useBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }) };
    if (id.startsWith(".")) return loadDoingPanel(resolveFile(path.dirname(abs), id));
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
    JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
    window: fakeWin, localStorage: memStorage, globalThis: { localStorage: memStorage, window: fakeWin },
  });
  return mod.exports;
}

function getFnParams(filePath, fnName) {
  const sf = ts.createSourceFile(filePath, fs.readFileSync(filePath, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let found = null;
  function visit(node) {
    if (found) return;
    if (ts.isFunctionDeclaration(node) && node.name && node.name.text === fnName) {
      found = node;
      return;
    }
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.name.text === fnName && node.initializer &&
        (ts.isArrowFunction(node.initializer) || ts.isFunctionExpression(node.initializer))) {
      found = node.initializer;
      return;
    }
    ts.forEachChild(node, visit);
  }
  visit(sf);
  if (!found) return null;
  return found.parameters.map((p) => {
    if (ts.isObjectBindingPattern(p.name)) {
      return {
        kind: "object",
        keys: p.name.elements.map((el) => (el.propertyName ? el.propertyName.getText(sf) : el.name.getText(sf))),
      };
    }
    return { kind: "id", name: p.name.getText(sf) };
  });
}
"""


@needs_node
def test_d10_agent_task_type_and_status_union():
    """D10: AgentTask in model.ts has optional nullable activeForm and status union of pending|in_progress|completed|skipped|failed."""
    script = (
        f"const MODEL_TS = {json.dumps(str(MODEL_TS))};\n"
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        + r"""
const path = require("path");
const ts = require("typescript");

const virtualFile = path.join(path.dirname(MODEL_TS), "__virtual_agent_task_check.ts");
const virtualSrc = `
import type { AgentTask } from "./model";
type Equal<A, B> = (<T>() => T extends A ? 1 : 2) extends (<T>() => T extends B ? 1 : 2) ? true : false;
type Assert<T extends true> = T;
export type FormCheck = Assert<Equal<Pick<AgentTask, "activeForm">, { activeForm?: string | null }>>;
export type StatusCheck = Assert<Equal<AgentTask["status"], "pending" | "in_progress" | "completed" | "skipped" | "failed">>;
const samples: AgentTask[] = [
  { id: "1", subject: "a", activeForm: null, status: "pending" },
  { id: "2", subject: "b", activeForm: "working", status: "in_progress" },
  { id: "3", subject: "c", activeForm: undefined, status: "completed" },
  { id: "4", subject: "d", status: "skipped" },
  { id: "5", subject: "e", activeForm: null, status: "failed" },
];
export { samples };
`;

const configPath = path.join(FRONTEND, "tsconfig.json");
const parsed = ts.parseJsonConfigFileContent(
  ts.readConfigFile(configPath, ts.sys.readFile).config,
  ts.sys,
  FRONTEND
);
const host = ts.createCompilerHost(parsed.options);
const origGetSourceFile = host.getSourceFile.bind(host);
host.getSourceFile = (fileName, languageVersion, ...rest) => {
  if (path.resolve(fileName) === path.resolve(virtualFile)) {
    return ts.createSourceFile(fileName, virtualSrc, languageVersion);
  }
  return origGetSourceFile(fileName, languageVersion, ...rest);
};
const origFileExists = host.fileExists.bind(host);
host.fileExists = (f) => path.resolve(f) === path.resolve(virtualFile) || origFileExists(f);

const prog = ts.createProgram([virtualFile], { ...parsed.options, noEmit: true }, host);
const diags = prog.getSemanticDiagnostics(prog.getSourceFile(virtualFile)).map((d) =>
  ts.flattenDiagnosticMessageText(d.messageText, "\n")
);

console.log(JSON.stringify(diags));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got == [], f"AgentTask typecheck failed: {got}"


@needs_node
def test_d10_doing_panel_task_line_renders_all_five_statuses():
    """D10: TaskLine renders exact icons, aria-labels, and Typography/span/strong markup for all 5 statuses."""
    script = (
        f"const DOING_PANEL = {json.dumps(str(DOING_PANEL_TSX))};\n"
        + _DOING_SSR_HARNESS
        + r"""
const { DoingBody } = loadDoingPanel(DOING_PANEL, "\nexports.DoingBody = DoingBody;\n");
function renderTask(task) {
  resetHooks();
  const doing = { activity: null, tasks: [task], subagents: [], watches: [], jobs: [], runs: [] };
  const el = fakeReact.createElement(DoingBody, { name: "agy-1", doing });
  return { html: renderTree(el), text: flatText(el) };
}

const out = {
  completed: renderTask({ id: "1", subject: "Done item", activeForm: null, status: "completed" }),
  in_progress_af: renderTask({ id: "2", subject: "Raw subject", activeForm: "Active form label", status: "in_progress" }),
  in_progress_null: renderTask({ id: "3", subject: "Fallback subject", activeForm: null, status: "in_progress" }),
  skipped: renderTask({ id: "4", subject: "Skipped item", activeForm: null, status: "skipped" }),
  failed: renderTask({ id: "5", subject: "Failed item", activeForm: null, status: "failed" }),
  pending: renderTask({ id: "6", subject: "Pending item", activeForm: null, status: "pending" }),
};
console.log(JSON.stringify(out));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    # completed: CheckSquareOutlined (aria-label="done") + Typography.Text type="secondary" delete
    h = got["completed"]["html"]
    assert 'data-icon="CheckSquareOutlined"' in h and 'aria-label="done"' in h, h
    assert 'data-antd="Typography.Text"' in h and 'data-type="secondary"' in h and 'data-delete="true"' in h, h
    assert "Done item" in h, h

    # in_progress with activeForm: LoadingOutlined (aria-label="in progress") + <strong> inside .flotilla-task-active
    h = got["in_progress_af"]["html"]
    assert 'data-icon="LoadingOutlined"' in h and 'aria-label="in progress"' in h, h
    assert "flotilla-task-active" in h and "<strong>Active form label</strong>" in h, h

    # in_progress with activeForm: null falls back to subject
    h = got["in_progress_null"]["html"]
    assert 'data-icon="LoadingOutlined"' in h and 'aria-label="in progress"' in h, h
    assert "flotilla-task-active" in h and "<strong>Fallback subject</strong>" in h, h

    # skipped: MinusSquareOutlined (aria-label="skipped") + Typography.Text type="secondary" delete
    h = got["skipped"]["html"]
    assert 'data-icon="MinusSquareOutlined"' in h and 'aria-label="skipped"' in h, h
    assert 'data-antd="Typography.Text"' in h and 'data-type="secondary"' in h and 'data-delete="true"' in h, h
    assert "Skipped item" in h, h

    # failed: CloseSquareOutlined (aria-label="failed") + Typography.Text type="danger" (not delete)
    h = got["failed"]["html"]
    assert 'data-icon="CloseSquareOutlined"' in h and 'aria-label="failed"' in h, h
    assert 'data-antd="Typography.Text"' in h and 'data-type="danger"' in h and 'data-delete="false"' in h, h
    assert "Failed item" in h, h

    # pending: BorderOutlined (aria-label="pending") + <span>{task.subject}</span>
    h = got["pending"]["html"]
    assert 'data-icon="BorderOutlined"' in h and 'aria-label="pending"' in h, h
    assert "<span>Pending item</span>" in h, h
    assert 'data-delete="true"' not in h and 'data-type="danger"' not in h, h


@needs_node
def test_d10_doing_panel_body_and_line_counts_fallback_and_fallthrough():
    """D10: DoingBody counts only completed in Tasks done/total (and shows 'no task list' when empty); DoingLine shows activeForm||subject for first in_progress task and falls through otherwise."""
    script = (
        f"const DOING_PANEL = {json.dumps(str(DOING_PANEL_TSX))};\n"
        + _DOING_SSR_HARNESS
        + r"""
const mod = loadDoingPanel(
  DOING_PANEL,
  "\nexports.__DoingBody = typeof DoingBody !== 'undefined' ? DoingBody : null;"
  + "\nexports.__DoingLine = typeof DoingLine !== 'undefined' ? DoingLine : null;\n"
);
const DoingBody = mod.__DoingBody;
const DoingLine = mod.__DoingLine;
if (typeof DoingBody !== "function") throw new Error("DoingBody not found in DoingPanel.tsx");
if (typeof DoingLine !== "function") throw new Error("DoingLine not found in DoingPanel.tsx");

const bodyParams = getFnParams(DOING_PANEL, "DoingBody");
const lineParams = getFnParams(DOING_PANEL, "DoingLine");
const NOW = Date.parse("2026-12-16T10:01:00.000Z");

function buildValues(doingData) {
  const collapsed = { now: false, runs: false, jobs: false, tasks: false, subagents: false, background: false };
  return {
    d: doingData,
    doing: doingData,
    data: doingData,
    now: NOW,
    name: "agy-1",
    session: {
      name: "agy-1",
      running: true,
      driver: "antigravity",
      status: "idle",
      activity: doingData.activity,
      capabilities: {},
    },
    running: true,
    phase: doingData.activity ? (doingData.activity.phase || "tool") : "idle",
    status: "idle",
    activity: doingData.activity,
    tasks: doingData.tasks,
    runs: doingData.runs,
    jobs: doingData.jobs,
    subagents: doingData.subagents,
    background_tasks: doingData.background_tasks,
    movable_tools: doingData.movable_tools,
    collapsed,
    prefs: { hidden: false, sideHidden: false, phoneCollapseLevel: 0, collapsed },
    loading: false,
    error: null,
    moving: () => false,
  };
}

function invokeComponent(fn, params, doingData) {
  resetHooks();
  const vals = buildValues(doingData);
  if (!params || params.length === 0) {
    const el = fakeReact.createElement(fn, {});
    return { html: renderTree(el), text: flatText(el) };
  }
  if (params.length === 1 && params[0].kind === "object") {
    const props = {};
    for (const k of params[0].keys) {
      if (k in vals) props[k] = vals[k];
      else if (k.startsWith("on") || k.startsWith("set") || k.startsWith("toggle")) props[k] = () => {};
    }
    const el = fakeReact.createElement(fn, props);
    return { html: renderTree(el), text: flatText(el) };
  }
  if (params.length === 1 && params[0].kind === "id") {
    const p = params[0].name;
    const arg = p in vals ? vals[p] : vals;
    const res = fn(arg);
    return { html: renderTree(res), text: flatText(res) };
  }
  const args = params.map((p) => (p.kind === "id" && p.name in vals ? vals[p.name] : vals));
  const res = fn(...args);
  return { html: renderTree(res), text: flatText(res) };
}

const emptyDoing = {
  activity: null,
  tasks: [],
  subagents: [],
  background_tasks: [],
  movable_tools: [],
  runs: [],
  jobs: [],
};

const fiveTasks = [
  { id: "1", subject: "One done", activeForm: null, status: "completed" },
  { id: "2", subject: "Two active", activeForm: null, status: "in_progress" },
  { id: "3", subject: "Three skipped", activeForm: null, status: "skipped" },
  { id: "4", subject: "Four failed", activeForm: null, status: "failed" },
  { id: "5", subject: "Five pending", activeForm: null, status: "pending" },
];

const bodyMixed = invokeComponent(DoingBody, bodyParams, { ...emptyDoing, tasks: fiveTasks });
const bodyEmpty = invokeComponent(DoingBody, bodyParams, emptyDoing);

const lineWithActiveForm = invokeComponent(DoingLine, lineParams, {
  ...emptyDoing,
  tasks: [
    { id: "1", subject: "Done first", activeForm: null, status: "completed" },
    { id: "2", subject: "Second raw", activeForm: "Running checks", status: "in_progress" },
    { id: "3", subject: "Third raw", activeForm: "Should not pick", status: "in_progress" },
  ],
});

const lineNullActiveForm = invokeComponent(DoingLine, lineParams, {
  ...emptyDoing,
  tasks: [
    { id: "1", subject: "Done first", activeForm: null, status: "completed" },
    { id: "2", subject: "Write spec", activeForm: null, status: "in_progress" },
  ],
});

const noActiveTasks = [
  { id: "1", subject: "Done item", activeForm: null, status: "completed" },
  { id: "2", subject: "Skipped item", activeForm: null, status: "skipped" },
  { id: "3", subject: "Failed item", activeForm: null, status: "failed" },
  { id: "4", subject: "Pending item", activeForm: null, status: "pending" },
];

const lineFallthroughRun = invokeComponent(DoingLine, lineParams, {
  ...emptyDoing,
  tasks: noActiveTasks,
  runs: [{ id: "r1", name: "backfill-job", state: "running", log: "/tmp/r.log", pid: 10, stall_minutes: 15, started_ts: "2026-12-16T10:00:00.000Z" }],
});

const lineFallthroughBg = invokeComponent(DoingLine, lineParams, {
  ...emptyDoing,
  tasks: noActiveTasks,
  activity: { kind: "idle", tool: null, input: null, since: "2026-12-16T10:00:00.000Z", phase: "idle" },
  background_tasks: [{ id: "bg1", kind: "shell", command: "pytest -q", waits_for: null, started_at: "2026-12-16T10:00:00.000Z" }],
});

const lineFallthroughActivity = invokeComponent(DoingLine, lineParams, {
  ...emptyDoing,
  tasks: noActiveTasks,
  activity: { kind: "tool", tool: "Bash", input: "git status", phase: "tool", since: "2026-12-16T10:00:30.000Z" },
});

console.log(JSON.stringify({
  bodyMixed: bodyMixed.text,
  bodyEmpty: bodyEmpty.text,
  lineWithActiveForm: lineWithActiveForm.text,
  lineNullActiveForm: lineNullActiveForm.text,
  lineFallthroughRun: lineFallthroughRun.text,
  lineFallthroughBg: lineFallthroughBg.text,
  lineFallthroughActivity: lineFallthroughActivity.text,
}));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    # DoingBody: 1 completed out of 5 (skipped & failed do not count as completed)
    assert re.search(r"Tasks\s*1/5", got["bodyMixed"]), got["bodyMixed"]
    for subj in ("One done", "Two active", "Three skipped", "Four failed", "Five pending"):
        assert subj in got["bodyMixed"], (subj, got["bodyMixed"])

    # DoingBody empty: Tasks + no task list
    assert "Tasks" in got["bodyEmpty"] and "no task list" in got["bodyEmpty"], got["bodyEmpty"]

    # DoingLine: first in_progress uses activeForm, falling back to subject when null
    assert "Doing: Running checks" in got["lineWithActiveForm"], got["lineWithActiveForm"]
    assert "Should not pick" not in got["lineWithActiveForm"], got["lineWithActiveForm"]
    assert "Doing: Write spec" in got["lineNullActiveForm"], got["lineNullActiveForm"]

    # DoingLine fallthrough when no task is in_progress
    assert "backfill-job" in got["lineFallthroughRun"], got["lineFallthroughRun"]
    assert "Pending item" not in got["lineFallthroughRun"], got["lineFallthroughRun"]
    assert (
        "background task" in got["lineFallthroughBg"] or "pytest -q" in got["lineFallthroughBg"]
    ), got["lineFallthroughBg"]
    assert "Pending item" not in got["lineFallthroughBg"], got["lineFallthroughBg"]
    assert ("Bash" in got["lineFallthroughActivity"] or "git status" in got["lineFallthroughActivity"]), got[
        "lineFallthroughActivity"
    ]
    assert "Pending item" not in got["lineFallthroughActivity"], got["lineFallthroughActivity"]


# ==============================================================================
# D11: Documentation
# ==============================================================================


def test_d11_docs_describe_tasks_and_antigravity_update_steps():
    """D11: behaviour.md, design.md, api.md, and drivers.md document driver-neutral tasks() and Antigravity update_steps."""
    behaviour = (DOCS_DIR / "behaviour.md").read_text(encoding="utf-8")
    design = (DOCS_DIR / "design.md").read_text(encoding="utf-8")
    api = (DOCS_DIR / "api.md").read_text(encoding="utf-8")
    drivers = (DOCS_DIR / "drivers.md").read_text(encoding="utf-8")

    assert "update_steps" in behaviour, "docs/behaviour.md must describe Antigravity's update_steps task list"
    assert "skipped" in behaviour and "failed" in behaviour, "docs/behaviour.md must document skipped and failed statuses"

    assert "tasks()" in design and "update_steps" in design, (
        "docs/design.md must document tasks() and Antigravity update_steps"
    )

    assert "skipped" in api and "failed" in api, "docs/api.md must document skipped and failed task statuses"
    assert "update_steps" in api or "tasks()" in api, "docs/api.md must mention update_steps or tasks()"

    assert "tasks()" in drivers, "docs/drivers.md must document the driver-neutral tasks() transcript-reader method"
    assert "update_steps" in drivers or "AntigravityTranscripts" in drivers, (
        "docs/drivers.md must document Antigravity's tasks() / update_steps support"
    )

    combined = "\n".join([behaviour, design, api, drivers]).lower()
    assert "replac" in combined, "docs must describe replacement semantics for update_steps"
    assert "reload" in combined or "restart" in combined, "docs must describe zero-reload / restart support"
    assert "conversation" in combined or "compact" in combined, "docs must describe per-conversation task scope"


# ==============================================================================
# D12: Property test (Hypothesis): incremental vs one-shot equivalence & mutation isolation
# ==============================================================================


_TITLE_TEXT = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters=" _-:/."),
    min_size=1,
    max_size=24,
).filter(lambda s: s.strip() != "")

_WHITESPACE = st.sampled_from(["", " ", "  ", "\t"])
_VALID_STATUS = st.sampled_from(["done", "completed", "pending", "in_progress", "skipped", "failed"])
_TOOL_NAME = st.sampled_from(["Run update_steps", "update_steps"])


def _reference_tasks(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Spec D1-D3 reference oracle for the mapped checklist of a sequence of JSONL records."""
    current: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict) or rec.get("type") != "assistant" or rec.get("usageOnly"):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("name") not in ("Run update_steps", "update_steps"):
                continue
            inp = block.get("input")
            if not isinstance(inp, dict) or "steps" not in inp:
                continue
            raw_steps = inp["steps"]
            if not isinstance(raw_steps, list):
                continue
            if len(raw_steps) == 0:
                current = []
                continue
            parsed: list[dict[str, Any]] = []
            for item in raw_steps:
                if not isinstance(item, dict):
                    continue
                title = item.get("title")
                status = item.get("status")
                if not isinstance(title, str) or not title.strip():
                    continue
                if not isinstance(status, str) or status not in STATUS_MAP:
                    continue
                parsed.append(
                    {
                        "id": str(len(parsed) + 1),
                        "subject": title.strip(),
                        "activeForm": None,
                        "status": STATUS_MAP[status],
                    }
                )
            if parsed:
                current = parsed
    return current


@st.composite
def _step_item_strategy(draw):
    kind = draw(
        st.sampled_from(
            [
                "valid",
                "valid",
                "valid",
                "non_dict",
                "missing_title",
                "blank_title",
                "bad_title_type",
                "bad_status",
                "bad_status_type",
            ]
        )
    )
    if kind == "valid":
        prefix = draw(_WHITESPACE)
        suffix = draw(_WHITESPACE)
        return {"title": f"{prefix}{draw(_TITLE_TEXT)}{suffix}", "status": draw(_VALID_STATUS)}
    if kind == "non_dict":
        return draw(st.sampled_from(["str", 42, None, ["a"]]))
    if kind == "missing_title":
        return {"status": draw(_VALID_STATUS)}
    if kind == "blank_title":
        return {"title": "   \t ", "status": draw(_VALID_STATUS)}
    if kind == "bad_title_type":
        return {"title": 123, "status": draw(_VALID_STATUS)}
    if kind == "bad_status":
        return {"title": draw(_TITLE_TEXT), "status": draw(st.sampled_from(["cancelled", "DONE", ""]))}
    return {"title": draw(_TITLE_TEXT), "status": draw(st.sampled_from([None, 1, True]))}


@st.composite
def _record_list_strategy(draw, *, min_records: int = 0, max_records: int = 16):
    n = draw(st.integers(min_value=min_records, max_value=max_records))
    records: list[dict[str, Any]] = []
    for i in range(n):
        ts = at(BASE_TS, i + 1)
        kind = draw(
            st.sampled_from(
                [
                    "update_steps_valid",
                    "update_steps_clear",
                    "update_steps_mixed",
                    "update_steps_multi_block",
                    "update_steps_bad_input",
                    "other_tool",
                    "usage_only",
                    "assistant_text",
                    "user_prompt",
                    "tool_result_err",
                ]
            )
        )
        if kind == "update_steps_valid":
            n_steps = draw(st.integers(min_value=1, max_value=10))
            steps = [
                {"title": f"{draw(_WHITESPACE)}{draw(_TITLE_TEXT)}{draw(_WHITESPACE)}", "status": draw(_VALID_STATUS)}
                for _ in range(n_steps)
            ]
            records.append(_update_steps_record(ts, f"m{i}", steps, tool_name=draw(_TOOL_NAME)))
        elif kind == "update_steps_clear":
            records.append(_update_steps_record(ts, f"m{i}", [], tool_name=draw(_TOOL_NAME)))
        elif kind == "update_steps_mixed":
            steps = draw(st.lists(_step_item_strategy(), min_size=1, max_size=10))
            records.append(_update_steps_record(ts, f"m{i}", steps, tool_name=draw(_TOOL_NAME)))
        elif kind == "update_steps_multi_block":
            b1 = tool_use(
                f"u{i}a",
                draw(_TOOL_NAME),
                {"steps": draw(st.lists(_step_item_strategy(), min_size=0, max_size=4))},
            )
            b2 = tool_use(
                f"u{i}b",
                draw(_TOOL_NAME),
                draw(
                    st.one_of(
                        st.just({"steps": draw(st.lists(_step_item_strategy(), min_size=0, max_size=4))}),
                        st.just({"steps": "bad"}),
                        st.just("not-dict"),
                    )
                ),
            )
            records.append(assistant(ts, f"m{i}", [b1, b2], usage(1, 1, 0, 0), model=MODEL))
        elif kind == "update_steps_bad_input":
            bad_inp = draw(st.sampled_from([None, "bad", 7, [], {}, {"steps": None}, {"steps": "nope"}, {"steps": 3}]))
            records.append(
                assistant(ts, f"m{i}", [tool_use(f"ub{i}", draw(_TOOL_NAME), bad_inp)], usage(1, 1, 0, 0), model=MODEL)
            )
        elif kind == "other_tool":
            records.append(
                assistant(
                    ts,
                    f"m{i}",
                    [tool_use(f"uo{i}", draw(st.sampled_from(["Read", "Bash", "update_plan"])), {"steps": [{"title": "X", "status": "done"}]})],
                    usage(1, 1, 0, 0),
                    model=MODEL,
                )
            )
        elif kind == "usage_only":
            records.append(
                {
                    "type": "assistant",
                    "timestamp": ts,
                    "usageOnly": True,
                    "message": {
                        "id": f"mu{i}",
                        "type": "message",
                        "role": "assistant",
                        "model": MODEL,
                        "content": [tool_use(f"uu{i}", "Run update_steps", {"steps": [{"title": "Ignored", "status": "done"}]})],
                        "usage": usage(1, 1, 0, 0),
                    },
                }
            )
        elif kind == "assistant_text":
            records.append(assistant(ts, f"m{i}", [text(draw(_TITLE_TEXT))], usage(1, 1, 0, 0), model=MODEL))
        elif kind == "user_prompt":
            records.append(user_prompt(ts, draw(_TITLE_TEXT)))
        else:
            records.append(
                {
                    "type": "user",
                    "timestamp": ts,
                    "sessionId": "s",
                    "uuid": f"r{i}",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": f"tu-m{max(0, i - 1)}", "content": "ended", "is_error": True}],
                    },
                }
            )
    return records


@st.composite
def _stream_scenario(draw):
    reset_mode = draw(st.sampled_from(["none", "replace", "truncate"]))
    pre_records = draw(_record_list_strategy(min_records=1, max_records=8)) if reset_mode != "none" else []
    final_records = draw(_record_list_strategy(min_records=0, max_records=16))

    def _cuts(n: int) -> list[int]:
        if n <= 1:
            return []
        return sorted(draw(st.sets(st.integers(min_value=1, max_value=n - 1), min_size=1, max_size=min(6, n - 1))))

    return reset_mode, pre_records, _cuts(len(pre_records)), final_records, _cuts(len(final_records))


@given(scenario=_stream_scenario())
def test_d12_property_incremental_vs_oneshot_equivalence_and_mutation_isolation(scenario):
    """D12: incremental update(None) across arbitrary chunks and replace/truncate resets matches one-shot read, matches the spec oracle, and isolates caller mutations."""
    reset_mode, pre_records, pre_cuts, final_records, final_cuts = scenario

    with tempfile.TemporaryDirectory(prefix="agy-steps-prop-") as td:
        root = Path(td)
        inc_state = root / "inc_state"
        one_state = root / "one_state"
        agy_home = root / "agy_home"
        sid = "prop-sid"

        inc_path = _agy_jsonl(inc_state, sid)
        one_path = _agy_jsonl(one_state, sid)
        inc_path.parent.mkdir(parents=True, exist_ok=True)
        one_path.parent.mkdir(parents=True, exist_ok=True)

        inc = AntigravityTranscripts(inc_state, sid, agy_home=agy_home, cwd=str(root))

        # Stream optional pre-reset records.
        if reset_mode != "none":
            pre_bounds = [0, *pre_cuts, len(pre_records)]
            for lo, hi in zip(pre_bounds, pre_bounds[1:]):
                _append_jsonl(inc_path, pre_records[lo:hi])
                inc.update(None)

        # Compute final chunk boundaries.
        if final_records:
            final_bounds = [0, *final_cuts, len(final_records)]
            first_chunk = final_records[final_bounds[0] : final_bounds[1]]
            rest_chunks = [final_records[lo:hi] for lo, hi in zip(final_bounds[1:], final_bounds[2:])]
        else:
            first_chunk = []
            rest_chunks = []

        first_chunk_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in first_chunk)
        first_chunk_bytes = len(first_chunk_text.encode("utf-8"))

        if reset_mode == "replace":
            tmp_file = inc_path.with_suffix(".jsonl.replace")
            tmp_file.write_text(first_chunk_text, encoding="utf-8")
            os.replace(tmp_file, inc_path)
            inc.update(None)
        elif reset_mode == "truncate":
            # Ensure pre-truncation offset is strictly greater than first_chunk_bytes so Tail sees st_size < offset.
            cur_size = inc_path.stat().st_size if inc_path.exists() else 0
            if cur_size <= first_chunk_bytes:
                pad_len = (first_chunk_bytes - cur_size) + 256
                _append_jsonl(inc_path, [assistant(BASE_TS, "m-pad", [text("P" * pad_len)], usage(1, 1, 0, 0), model=MODEL)])
                inc.update(None)
                assert inc_path.stat().st_size > first_chunk_bytes
            inc_path.write_text(first_chunk_text, encoding="utf-8")
            inc.update(None)
        else:
            if first_chunk or not inc_path.exists():
                _append_jsonl(inc_path, first_chunk)
                inc.update(None)

        for chunk in rest_chunks:
            _append_jsonl(inc_path, chunk)
            inc.update(None)

        # Fresh single-pass read of the exact final file.
        _write_jsonl(one_path, final_records)
        one = AntigravityTranscripts(one_state, sid, agy_home=agy_home, cwd=str(root))
        one.update(None)

        inc_tasks = inc.tasks()
        one_tasks = one.tasks()
        expected = _reference_tasks(final_records)

        assert inc_tasks == one_tasks
        assert inc_tasks == expected

        # Mutating returned list or nested dicts must not affect subsequent tasks() calls.
        if inc_tasks:
            inc_tasks[0]["subject"] = "MUTATED_BY_CALLER"
            inc_tasks[0]["status"] = "failed"
            inc_tasks[0]["injected"] = True
        inc_tasks.append({"id": "999", "subject": "Injected", "activeForm": None, "status": "pending"})

        if one_tasks:
            one_tasks[0]["subject"] = "MUTATED_ONE"
        one_tasks.clear()

        assert inc.tasks() == expected
        assert one.tasks() == expected
