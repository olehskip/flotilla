"""Tests for specs/codebase-memory-mcp.md (D1-D14): optional codebase-memory-mcp server across all four drivers,
board & session settings, prompt nudge & delegate exclusion, process machinery protection, and frontend wiring.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from acp_fake import acp_requests, acp_sid_of
from codex_fake import observations as codex_observations
from conftest import REPO, descendants, needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events
from node_runner import run_node_eval
from opencode_fake import install_opencode_fake, read_wire
from sdk_fake import FAKE_SDK
from sdk_fixtures import fake_argv, sdk, sdk_new, start_runner, starts  # noqa: F401
from test_agy_midturn_queue import _make_delegate_client
from test_antigravity_driver import DriverEnv
from test_codex_steer_visibility import CodexDriverEnv
from test_processes import proc as make_proc
from test_processes_stop import proc_alive, proc_start
from test_reload_runner import runner_pid
from test_ui_polish import (
    FRONTEND,
    NODE_LOADER,
    SESSION_DEFAULTS,
    SESSION_SETTINGS_DIALOG_TSX,
    SESSION_SETTINGS_TS,
    SETTINGS_PAGE_TSX,
    SRC,
    needs_node,
)

from flotilla.lifecycle import codebase_memory as cbm
from flotilla import control, log, runner, server as server_mod
from flotilla.coordination import graph
from flotilla.telemetry import processes
from flotilla.control import Refused
from flotilla.drivers import antigravity as agy_mod
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import SessionConfig
from flotilla.drivers.claude import ClaudeDelegateClient, ClaudeDriver
from flotilla.drivers.codex import CodexDelegateClient, CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.server import Config, Server

T0 = "2026-12-20T10:00:00.000Z"
T1 = "2026-12-20T10:01:00.000Z"
T2 = "2026-12-20T10:02:00.000Z"
T3 = "2026-12-20T10:03:00.000Z"
T4 = "2026-12-20T10:04:00.000Z"

PROMPT_CBM_PATH = REPO / "prompts" / "codebase-memory.md"
SETTINGS_MODEL_TS = SRC / "entities" / "settings" / "model.ts"
SESSIONS_MODEL_TS = SRC / "entities" / "sessions" / "model.ts"
MOCK_TS = FRONTEND / "dev" / "mock.ts"


# ---- Shared helpers


def _install_fake_cbm(bin_dir: Path) -> Path:
    """Create a lightweight executable fake codebase-memory-mcp binary (never invokes the real binary)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / "codebase-memory-mcp"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    return binary


def _path_without_cbm(base_path: str | None = None) -> str:
    """Return a PATH string with every directory containing a codebase-memory-mcp binary removed."""
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    kept = []
    for entry in raw.split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "codebase-memory-mcp"
        try:
            if candidate.exists():
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


def _session_new(
    name: str,
    sid: str,
    *,
    kind: str = "sdk",
    driver: str = "claude",
    cwd: str = "/tmp/work",
    ts: str = T0,
    conv_id: str | None = None,
) -> dict:
    return {
        "type": "session_new",
        "kind": kind,
        "agent": driver,
        "driver": driver,
        "id": sid,
        "name": name,
        "screen": f"flotilla_{name}",
        "dir": cwd,
        "session_id": None if kind == "screen" else (conv_id or f"conv-{sid}"),
        "ts": ts,
    }


def _mcp_config_from_argv(argv: list[str]) -> dict:
    """Parse --mcp-config JSON from a Claude CLI argv list; returns {} if absent."""
    for i, arg in enumerate(argv):
        if arg == "--mcp-config" and i + 1 < len(argv):
            return json.loads(argv[i + 1]).get("mcpServers", {})
        if arg.startswith("--mcp-config="):
            return json.loads(arg.split("=", 1)[1]).get("mcpServers", {})
    return {}


def _parse_codex_c_args(argv: list[str]) -> dict:
    """Parse all `-c` / `--config` assignments from Codex app-server argv using tomllib."""
    assignments = [argv[i + 1] for i, arg in enumerate(argv) if arg in ("-c", "--config") and i + 1 < len(argv)]
    return tomllib.loads("\n".join(assignments))


def _proc_environ(pid: int) -> dict[str, str]:
    """Read /proc/<pid>/environ into a dict."""
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    out: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


def _make_scratch_server(tmp_path: Path, events: list[dict] | None = None) -> Server:
    """Create an isolated in-memory Server backed by a temp SQLite event log."""
    home = tmp_path / "home"
    claude_home = tmp_path / "claude"
    dist = tmp_path / "dist"
    for d in (home, claude_home / "projects" / "x", dist):
        d.mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules v1\n")
    (dist / "index.html").write_text("<html></html>\n")
    srv = Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )
    for ev in events or ():
        srv.log.append(dict(ev))
    return srv


def _run_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_LOADER
        + "\n(async () => {\n"
        + body
        + "\n})().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# =============================================================================
# D1: Event log defaults, fold, rename, forget, replay
# =============================================================================


def test_d1_event_log_defaults_fold_rename_forget_and_prefix_replay():
    """D1: DEFAULT_SETTINGS, NAME_FIELDS, session_new, setting, session_codebase_memory_settings, rename, forget, and prefix fold."""
    assert log.DEFAULT_SETTINGS["codebase_memory"] is True
    assert log.empty_board()["settings"]["codebase_memory"] is True
    assert log.NAME_FIELDS["session_codebase_memory_settings"] == ()

    events = [
        _session_new("w1", "id-w1", ts=T0),
        {"type": "setting", "key": "codebase_memory", "value": False, "ts": T1},
        {"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": True, "ts": T2},
        {"type": "session_codebase_memory_settings", "session": "id-unknown", "codebase_memory": False, "ts": T2},
        {"type": "session_rename", "old": "w1", "new": "w1_renamed", "ts": T3},
    ]

    # Prefix replay at each timestamp
    b0 = log.fold([dict(e) for e in events[:1]])
    assert b0["settings"]["codebase_memory"] is True
    assert b0["sessions"]["w1"]["codebase_memory"] is None

    b1 = log.fold([dict(e) for e in events[:2]])
    assert b1["settings"]["codebase_memory"] is False
    assert b1["sessions"]["w1"]["codebase_memory"] is None

    b2 = log.fold([dict(e) for e in events[:4]])
    assert b2["settings"]["codebase_memory"] is False
    assert b2["sessions"]["w1"]["codebase_memory"] is True
    assert set(b2["sessions"]) == {"w1"}

    # Rename preserves override
    b3 = log.fold([dict(e) for e in events])
    assert "w1" not in b3["sessions"]
    assert b3["sessions"]["w1_renamed"]["codebase_memory"] is True

    # Restoring board setting True, and False / None session overrides fold cleanly
    b_restored = log.fold(
        [dict(e) for e in events]
        + [
            {"type": "setting", "key": "codebase_memory", "value": True, "ts": T4},
            {"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": False, "ts": T4},
        ]
    )
    assert b_restored["settings"]["codebase_memory"] is True
    assert b_restored["sessions"]["w1_renamed"]["codebase_memory"] is False

    b_null = log.fold(
        [dict(e) for e in events]
        + [{"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": None, "ts": T4}]
    )
    assert b_null["sessions"]["w1_renamed"]["codebase_memory"] is None

    # Forget drops session
    b_forgot = log.fold([dict(e) for e in events] + [{"type": "session_forget", "name": "w1_renamed", "ts": T4}])
    assert "w1_renamed" not in b_forgot["sessions"]


# =============================================================================
# D2: Resolution and fold invariants (Hypothesis property tests + Interface)
# =============================================================================


@given(
    board_default=st.booleans(),
    override=st.sampled_from([None, False, True]),
    binary_installed=st.booleans(),
    handoff=st.booleans(),
)
def test_d2_resolution_invariants_property(board_default, override, binary_installed, handoff):
    """D2 (property): effective_enabled, is_active, binary_path, and resolve_command obey exact boolean invariants."""
    saved_override = os.environ.pop("FLOTILLA_CODEBASE_MEMORY_BIN", None)
    try:
        with tempfile.TemporaryDirectory(prefix="cbm-prop-") as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            expected_bin = str(_install_fake_cbm(bin_dir)) if binary_installed else None
            search_path = str(bin_dir)

            board = {"settings": {"codebase_memory": board_default}}
            session = {"codebase_memory": override}

            want_enabled = board_default if override is None else override
            assert cbm.effective_enabled(board, session) is want_enabled
            assert cbm.binary_path(search_path) == expected_bin
            assert cbm.is_active(board, session, path=search_path) is (want_enabled and binary_installed)

            cfg = SessionConfig(
                session_id="sid-prop",
                cwd=tmp,
                serve_socket=Path(tmp) / "flotilla.sock",
                codebase_memory=want_enabled,
                handoff=handoff,
            )
            got_cmd = cbm.resolve_command(cfg, path=search_path)
            if want_enabled and binary_installed and not handoff:
                assert got_cmd == expected_bin
            else:
                assert got_cmd is None
    finally:
        if saved_override is not None:
            os.environ["FLOTILLA_CODEBASE_MEMORY_BIN"] = saved_override


def test_d2_binary_path_respects_env_override(tmp_path, monkeypatch):
    """D2: binary_path() respects FLOTILLA_CODEBASE_MEMORY_BIN when set (empty or non-executable returns None; executable resolves) and falls back to PATH when unset."""
    path_dir = tmp_path / "on_path"
    path_bin = _install_fake_cbm(path_dir)
    alt_dir = tmp_path / "alt"
    alt_bin = _install_fake_cbm(alt_dir)
    non_exec = tmp_path / "not_exec"
    non_exec.write_text("#!/bin/sh\nexit 0\n")
    non_exec.chmod(0o644)

    # Unset -> resolves via PATH
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    assert cbm.binary_path(str(path_dir)) == str(path_bin)

    # Set to explicit executable -> returns it even if PATH is empty or has another binary
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(alt_bin))
    assert cbm.binary_path("") == str(alt_bin)
    assert cbm.binary_path(str(path_dir)) == str(alt_bin)

    # Set to empty string -> None even when installed on PATH
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", "")
    assert cbm.binary_path(str(path_dir)) is None

    # Set to nonexistent or non-executable file -> None even when installed on PATH
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", "/nonexistent/codebase-memory-mcp")
    assert cbm.binary_path(str(path_dir)) is None

    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(non_exec))
    assert cbm.binary_path(str(path_dir)) is None


@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("setting"), st.booleans()),
            st.tuples(st.just("override"), st.sampled_from([None, False, True])),
            st.tuples(st.just("rename"), st.integers(min_value=1, max_value=50)),
        ),
        max_size=25,
    )
)
def test_d2_fold_sequence_invariants_property(ops):
    """D2 (property): any sequence of setting, session_codebase_memory_settings, and session_rename folds to the last values."""
    events = [_session_new("w0", "id-w", ts=T0)]
    current_name = "w0"
    last_board = True
    last_override = None

    for idx, (kind, val) in enumerate(ops, start=1):
        ts = f"2026-12-20T10:00:{idx:02d}.000Z"
        if kind == "setting":
            events.append({"type": "setting", "key": "codebase_memory", "value": val, "ts": ts})
            last_board = val
        elif kind == "override":
            events.append({"type": "session_codebase_memory_settings", "session": "id-w", "codebase_memory": val, "ts": ts})
            last_override = val
        else:
            new_name = f"w{val}"
            if new_name != current_name:
                events.append({"type": "session_rename", "old": current_name, "new": new_name, "ts": ts})
                current_name = new_name

    board = log.fold([dict(e) for e in events])
    assert board["settings"]["codebase_memory"] is last_board
    assert board["sessions"][current_name]["codebase_memory"] is last_override


def test_d2_interface_constants_and_mcp_config_builders():
    """D2/Interface: module constants and claude_mcp_config, acp_mcp_config, codex_mcp_args match exact shapes."""
    assert cbm.BINARY_NAME == "codebase-memory-mcp"
    assert cbm.SERVER_NAME == "codebase-memory-mcp"
    assert cbm.ENV_VAR == "FLOTILLA_CODEBASE_MEMORY"
    assert cbm.MCP_ENV == {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""}

    cmd = "/tmp/fake bin/codebase-memory-mcp"
    assert cbm.claude_mcp_config(cmd) == {
        "command": cmd,
        "args": [],
        "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""},
    }
    assert cbm.acp_mcp_config(cmd) == {
        "name": "codebase-memory-mcp",
        "command": cmd,
        "args": [],
        "env": [{"name": "FLOTILLA_ID", "value": ""}, {"name": "FLOTILLA_NAME", "value": ""}],
    }

    args_no_cache = cbm.codex_mcp_args(cmd, env={})
    assert args_no_cache == [
        "-c",
        f"mcp_servers.codebase-memory-mcp.command={json.dumps(cmd, ensure_ascii=False)}",
        "-c",
        "mcp_servers.codebase-memory-mcp.args=[]",
        "-c",
        'mcp_servers.codebase-memory-mcp.default_tools_approval_mode="approve"',
        "-c",
        'mcp_servers.codebase-memory-mcp.env.FLOTILLA_ID=""',
        "-c",
        'mcp_servers.codebase-memory-mcp.env.FLOTILLA_NAME=""',
    ]
    assert _parse_codex_c_args(args_no_cache) == {
        "mcp_servers": {
            "codebase-memory-mcp": {
                "command": cmd,
                "args": [],
                "default_tools_approval_mode": "approve",
                "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""},
            }
        }
    }

    args_with_cache = cbm.codex_mcp_args(cmd, env={"CBM_CACHE_DIR": "/tmp/cbm-cache"})
    assert args_with_cache == args_no_cache + ["-c", 'mcp_servers.codebase-memory-mcp.env_vars=["CBM_CACHE_DIR"]']
    assert _parse_codex_c_args(args_with_cache)["mcp_servers"]["codebase-memory-mcp"]["env_vars"] == ["CBM_CACHE_DIR"]


# =============================================================================
# D3: Board Settings HTTP API
# =============================================================================


def test_d3_board_settings_http_api_defaults_partial_update_validation_and_replay(inproc):
    """D3: GET/POST /api/settings defaults codebase_memory to True, preserves across partial updates, rejects invalid values with 422, and survives restart."""
    inproc.start_server()
    assert inproc.get_json("/api/settings")["codebase_memory"] is True

    status, body = post(inproc, "/api/settings", {"codebase_memory": False})
    assert status == 200, body
    assert body["codebase_memory"] is False
    assert [strip_ts(e) for e in events_of(inproc, "setting")] == [
        {"type": "setting", "key": "codebase_memory", "value": False},
    ]

    # Subsequent partial POST preserves codebase_memory=False
    status2, body2 = post(inproc, "/api/settings", {"auto_reload": True})
    assert status2 == 200, body2
    assert body2["codebase_memory"] is False
    assert body2["auto_reload"] is True

    # Invalid values return 422 and append no event
    before = len(events_of(inproc, "setting"))
    for bad in (None, 1, 0, "true", "false", []):
        bad_status, _ = post(inproc, "/api/settings", {"codebase_memory": bad})
        assert bad_status == 422, (bad, bad_status)
    assert len(events_of(inproc, "setting")) == before

    # Replay across restart
    assert inproc.stop_server() == 0
    inproc.start_server()
    assert inproc.get_json("/api/settings")["codebase_memory"] is False


# =============================================================================
# D4: Session override HTTP API
# =============================================================================


def test_d4_session_override_http_api_sdk_screen_unknown_and_validation(inproc):
    """D4: POST /api/sessions/{name}/codebase-memory-settings supports True/False/None on SDK (running or stopped), 404s unknown, 409s screen with exact detail, and 422s missing/invalid values."""
    seed_events(
        inproc,
        [
            _session_new("w_stopped", "id-ws", kind="sdk", ts=T0),
            {
                "type": "session_state",
                "name": "w_stopped",
                "running": False,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": "conv-id-ws",
                "cwd": "/tmp/work",
                "ts": T0,
            },
            _session_new("w_running", "id-wr", kind="sdk", ts=T0),
            {
                "type": "session_state",
                "name": "w_running",
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": "conv-id-wr",
                "cwd": "/tmp/work",
                "ts": T0,
            },
            _session_new("s1", "id-s1", kind="screen", ts=T0),
        ],
    )
    inproc.start_server()

    for val in (True, False, None):
        status, body = post(inproc, "/api/sessions/w_stopped/codebase-memory-settings", {"codebase_memory": val})
        assert (status, body) == (200, {"codebase_memory": val}), (val, status, body)

    status_run, body_run = post(inproc, "/api/sessions/w_running/codebase-memory-settings", {"codebase_memory": True})
    assert (status_run, body_run) == (200, {"codebase_memory": True})

    logged = [strip_ts(e) for e in events_of(inproc, "session_codebase_memory_settings")]
    assert logged == [
        {"type": "session_codebase_memory_settings", "session": "id-ws", "codebase_memory": True},
        {"type": "session_codebase_memory_settings", "session": "id-ws", "codebase_memory": False},
        {"type": "session_codebase_memory_settings", "session": "id-ws", "codebase_memory": None},
        {"type": "session_codebase_memory_settings", "session": "id-wr", "codebase_memory": True},
    ]

    # Unknown session -> 404
    assert post(inproc, "/api/sessions/nobody/codebase-memory-settings", {"codebase_memory": True})[0] == 404

    # Legacy screen session -> 409 with exact detail
    sc_status, sc_body = post(inproc, "/api/sessions/s1/codebase-memory-settings", {"codebase_memory": True})
    assert (sc_status, sc_body) == (409, {"detail": "s1: Codebase memory needs a runner session"})

    # Missing field or invalid values -> 422 without logging
    before = len(events_of(inproc, "session_codebase_memory_settings"))
    for bad in ({}, {"codebase_memory": 1}, {"codebase_memory": 0}, {"codebase_memory": "on"}, {"codebase_memory": []}):
        bad_status, _ = post(inproc, "/api/sessions/w_stopped/codebase-memory-settings", bad)
        assert bad_status == 422, (bad, bad_status)
    assert len(events_of(inproc, "session_codebase_memory_settings")) == before


# =============================================================================
# D5: GET /api/board live and replay
# =============================================================================


def test_d5_board_api_live_availability_and_historical_replay(inproc, monkeypatch):
    """D5: GET /api/board exposes codebase_memory, codebase_memory_available (from PATH / env override), per-session codebase_memory, and respects ?at=."""
    seed_events(
        inproc,
        [
            _session_new("w1", "id-w1", kind="sdk", ts=T0),
            {"type": "setting", "key": "codebase_memory", "value": False, "ts": T1},
            {"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": True, "ts": T2},
        ],
    )
    inproc.start_server()
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)

    # Installed on PATH -> codebase_memory_available is True
    _install_fake_cbm(inproc.bin)
    monkeypatch.setenv("PATH", f"{inproc.bin}{os.pathsep}{_path_without_cbm()}")
    live = inproc.board()
    assert live["codebase_memory"] is False
    assert live["codebase_memory_available"] is True
    assert live["sessions"]["w1"]["codebase_memory"] is True

    # Nonexistent FLOTILLA_CODEBASE_MEMORY_BIN -> codebase_memory_available is False even when on PATH
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", "/nonexistent/codebase-memory-mcp")
    assert inproc.board()["codebase_memory_available"] is False
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)

    # Removed from PATH -> codebase_memory_available is False
    monkeypatch.setenv("PATH", _path_without_cbm())
    live_unavail = inproc.board()
    assert live_unavail["codebase_memory"] is False
    assert live_unavail["codebase_memory_available"] is False


# =============================================================================
# D6: Prompt nudge and delegate contract exclusion
# =============================================================================


def test_d6_prompt_file_contract_text_and_delegate_exclusion(tmp_path):
    """D6: prompts/codebase-memory.md has required heading/tools; graph.contract_text appends it iff codebase_memory=True; runner._delegate_contract excludes it."""
    assert PROMPT_CBM_PATH.is_file(), f"missing {PROMPT_CBM_PATH}"
    nudge = PROMPT_CBM_PATH.read_text(encoding="utf-8")
    lines = [line for line in nudge.strip().splitlines() if line.strip()]
    assert nudge.startswith("# Codebase memory"), nudge[:80]
    assert 4 <= len(lines) <= 20, f"expected concise ~8-12 line prompt, got {len(lines)} lines"
    for tool in (
        "index_repository",
        "list_projects",
        "index_status",
        "search_graph",
        "trace_path",
        "get_file_outline",
        "get_code_snippet",
        "get_architecture",
        "search_code",
    ):
        assert tool in nudge, f"prompts/codebase-memory.md must mention {tool}"

    # Default and codebase_memory=False return exact existing contract with no # Codebase memory
    base_worker = graph.contract_text("w1", "worker")
    false_worker = graph.contract_text("w1", "worker", codebase_memory=False)
    assert base_worker == false_worker
    assert "# Codebase memory" not in base_worker

    # codebase_memory=True appends prompts/codebase-memory.md at the end, after role prompts
    for role in ("worker", "manager", "verifier"):
        without = graph.contract_text(role, role, codebase_memory=False)
        with_cbm = graph.contract_text(role, role, codebase_memory=True)
        assert with_cbm.startswith(without.rstrip())
        assert with_cbm.rstrip().endswith(nudge.strip())
        assert with_cbm.count("# Codebase memory") == 1

    # runner._delegate_contract stops at the first '# ' heading after line 0, excluding # Codebase memory
    prompt_file = tmp_path / "w1.md"
    prompt_file.write_text(graph.contract_text("w1", "worker", codebase_memory=True), encoding="utf-8")
    delegate_prompt = runner._delegate_contract(prompt_file)
    assert delegate_prompt is not None
    assert "# Codebase memory" not in delegate_prompt
    assert "index_repository" not in delegate_prompt
    assert "search_graph" not in delegate_prompt


def test_d6_control_write_prompt_uses_codebase_memory_is_active(tmp_path, monkeypatch):
    """D6: control.write_prompt includes # Codebase memory iff effective setting is True and codebase-memory-mcp is on PATH."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    srv = _make_scratch_server(tmp_path, [_session_new("w1", "id-w1", ts=T0)])
    try:
        bin_dir = tmp_path / "cbm-bin"
        _install_fake_cbm(bin_dir)
        path_with = f"{bin_dir}{os.pathsep}{_path_without_cbm()}"
        path_without = _path_without_cbm()

        # Default board True + binary present -> included
        monkeypatch.setenv("PATH", path_with)
        session = srv.log.board["sessions"]["w1"]
        assert "# Codebase memory" in control.write_prompt(srv, "w1", session).read_text()

        # Board True + binary absent -> excluded
        monkeypatch.setenv("PATH", path_without)
        assert "# Codebase memory" not in control.write_prompt(srv, "w1", session).read_text()

        # Board True + session override False + binary present -> excluded
        monkeypatch.setenv("PATH", path_with)
        srv.log.append({"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": False, "ts": T1})
        session = srv.log.board["sessions"]["w1"]
        assert "# Codebase memory" not in control.write_prompt(srv, "w1", session).read_text()

        # Board False + session override None + binary present -> excluded
        srv.log.append({"type": "setting", "key": "codebase_memory", "value": False, "ts": T2})
        srv.log.append({"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": None, "ts": T2})
        session = srv.log.board["sessions"]["w1"]
        assert "# Codebase memory" not in control.write_prompt(srv, "w1", session).read_text()

        # Board False + session override True + binary present -> included
        srv.log.append({"type": "session_codebase_memory_settings", "session": "id-w1", "codebase_memory": True, "ts": T3})
        session = srv.log.board["sessions"]["w1"]
        assert "# Codebase memory" in control.write_prompt(srv, "w1", session).read_text()
    finally:
        srv.log.db.close()


# =============================================================================
# D7: Launch environment and runner SessionConfig
# =============================================================================


def test_d7_serve_only_env_session_env_and_runner_env_all_drivers(monkeypatch):
    """D7: FLOTILLA_CODEBASE_MEMORY is in SERVE_ONLY_ENV, stripped by session_env(), and set to '1' in runner_env() iff effective_enabled across all four drivers."""
    assert "FLOTILLA_CODEBASE_MEMORY" in server_mod.SERVE_ONLY_ENV
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY", "1")
    assert "FLOTILLA_CODEBASE_MEMORY" not in server_mod.session_env()

    cases = [
        (False, None, False),
        (True, None, True),
        (True, False, False),
        (False, True, True),
    ]
    for driver in ("claude", "antigravity", "codex", "opencode"):
        for board_default, override, want in cases:
            board = log.empty_board()
            board["settings"]["codebase_memory"] = board_default
            session = {"codebase_memory": override, "driver": driver}
            env = server_mod.runner_env(board, "w1", "id-w1", driver, session)
            if want:
                assert env.get("FLOTILLA_CODEBASE_MEMORY") == "1", (driver, board_default, override, env)
            else:
                assert "FLOTILLA_CODEBASE_MEMORY" not in env, (driver, board_default, override, env)


@needs_screen
def test_d7_runner_run_reads_flotilla_codebase_memory_env(sdk):
    """D7: runner.run() sets SessionConfig.codebase_memory = (os.environ.get('FLOTILLA_CODEBASE_MEMORY') == '1')."""
    cbm_bin = _install_fake_cbm(sdk.bin)

    # With FLOTILLA_CODEBASE_MEMORY=1 -> driver receives codebase-memory-mcp
    r_on = start_runner(sdk, env={"FLOTILLA_CODEBASE_MEMORY": "1", "FLOTILLA_CODEBASE_MEMORY_BIN": str(cbm_bin)})
    try:
        servers_on = _mcp_config_from_argv(fake_argv(sdk, r_on.sid))
        assert servers_on.get("codebase-memory-mcp") == {
            "command": str(cbm_bin),
            "args": [],
            "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""},
        }, servers_on
    finally:
        r_on.stop()

    # Without FLOTILLA_CODEBASE_MEMORY (and with "0") -> omitted even when binary is available
    for extra_env in (
        {"FLOTILLA_CODEBASE_MEMORY_BIN": str(cbm_bin)},
        {"FLOTILLA_CODEBASE_MEMORY": "0", "FLOTILLA_CODEBASE_MEMORY_BIN": str(cbm_bin)},
    ):
        r_off = start_runner(sdk, env=extra_env)
        try:
            servers_off = _mcp_config_from_argv(fake_argv(sdk, r_off.sid))
            assert "codebase-memory-mcp" not in servers_off, (extra_env, servers_off)
        finally:
            r_off.stop()


# =============================================================================
# D8: ClaudeDriver MCP wiring, resume, handoff, delegate, missing binary
# =============================================================================


def test_d8_claude_driver_options_handoff_delegate_and_missing_binary(tmp_path, monkeypatch, caplog):
    """D8: ClaudeDriver.options() wires codebase-memory-mcp alongside flotilla, omits for False/handoff/missing binary (logging warning), and ClaudeDelegateClient includes it only when enabled."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_claude = bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\nexit 0\n")
    fake_claude.chmod(0o755)
    cbm_bin = _install_fake_cbm(bin_dir)

    path_with_cbm = f"{bin_dir}{os.pathsep}{_path_without_cbm()}"
    monkeypatch.setenv("PATH", path_with_cbm)
    sock = tmp_path / "flotilla.sock"

    # Enabled + installed -> both flotilla and codebase-memory-mcp
    drv = ClaudeDriver(lambda _: None)
    drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=sock, codebase_memory=True)
    opts = drv.options()
    assert "flotilla" in opts.mcp_servers
    assert opts.mcp_servers["codebase-memory-mcp"] == {
        "command": str(cbm_bin),
        "args": [],
        "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""},
    }

    # Disabled -> omitted
    drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=sock, codebase_memory=False)
    assert "codebase-memory-mcp" not in drv.options().mcp_servers

    # Handoff=True even when codebase_memory=True -> omitted
    drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=sock, codebase_memory=True, handoff=True)
    assert "codebase-memory-mcp" not in drv.options().mcp_servers

    # ClaudeDelegateClient._options() omits codebase-memory-mcp by default even with FLOTILLA_CODEBASE_MEMORY=1
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY", "1")
    delegate = ClaudeDelegateClient(
        transcript_path=tmp_path / "del.jsonl",
        emit=lambda _: None,
        cwd=str(tmp_path),
        add_dirs=[],
        role="worker",
        access="full",
        model=None,
        system_prompt=None,
        serve_socket=sock,
        caller_id="caller-1",
        run_id="d1",
    )
    del_opts = delegate._options()
    assert "codebase-memory-mcp" not in (del_opts.mcp_servers or {})

    # Missing binary when enabled -> omitted without error, logs warning
    cbm_bin.unlink()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{_path_without_cbm()}")
    drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=sock, codebase_memory=True)
    with caplog.at_level(logging.WARNING):
        opts_missing = drv.options()
    assert "codebase-memory-mcp" not in opts_missing.mcp_servers
    assert any("codebase-memory-mcp" in rec.getMessage() for rec in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


def test_d8_claude_driver_resume_and_set_effort_retain_codebase_memory(tmp_path, monkeypatch):
    """D8: ClaudeDriver.resume() and set_effort() reconnects retain config.codebase_memory and pass codebase-memory-mcp on restart."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    bin_dir = tmp_path / "bin"
    out_dir = tmp_path / "out"
    claude_home = tmp_path / "ch"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "projects" / "x").mkdir(parents=True)
    bin_dir.mkdir()
    out_dir.mkdir()
    harness = tmp_path / "harness.md"
    harness.write_text("rules v1\n")
    screen_fake = bin_dir / "claude-screen"
    screen_fake.write_text("#!/bin/sh\nexit 0\n")
    screen_fake.chmod(0o755)
    claude_bin = bin_dir / "claude"
    claude_bin.write_text(
        FAKE_SDK.format(
            python=sys.executable,
            out=str(out_dir),
            claude_home=str(claude_home),
            harness=str(harness),
            screen_fake=str(screen_fake),
        )
    )
    claude_bin.chmod(0o755)
    cbm_bin = _install_fake_cbm(bin_dir)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{_path_without_cbm()}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FLOTILLA_CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("FLOTILLA_HARNESS", str(harness))
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)

    sid = str(uuid.uuid4())
    cfg = SessionConfig(
        session_id=sid,
        cwd=str(tmp_path),
        serve_socket=tmp_path / "flotilla.sock",
        codebase_memory=True,
    )
    expected_cbm = {"command": str(cbm_bin), "args": [], "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""}}

    async def exercise():
        drv = ClaudeDriver(lambda _: None)
        await drv.start(cfg)
        try:
            argv_initial = json.loads((out_dir / "sdk" / sid / "argv.json").read_text())
            assert _mcp_config_from_argv(argv_initial).get("codebase-memory-mcp") == expected_cbm

            await drv.resume(sid)
            assert drv.config.codebase_memory is True
            argv_resumed = json.loads((out_dir / "sdk" / sid / "argv.json").read_text())
            assert _mcp_config_from_argv(argv_resumed).get("codebase-memory-mcp") == expected_cbm

            await drv.set_effort("high")
            assert drv.config.codebase_memory is True
            argv_effort = json.loads((out_dir / "sdk" / sid / "argv.json").read_text())
            assert _mcp_config_from_argv(argv_effort).get("codebase-memory-mcp") == expected_cbm
        finally:
            await drv.stop()

    asyncio.run(exercise())


# =============================================================================
# D9: AntigravityDriver MCP wiring, resume, handoff, delegate, child check, missing binary
# =============================================================================


def test_d9_antigravity_driver_mcp_wiring_resume_handoff_delegate_and_missing(tmp_path, monkeypatch):
    """D9: AntigravityDriver sends flotilla[0] + codebase-memory-mcp[1] on new/resume, omits on False/handoff/missing, and AcpDelegateClient includes it only when enabled."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    cbm_bin = _install_fake_cbm(env.bin)
    monkeypatch.setenv("PATH", f"{env.bin}{os.pathsep}{_path_without_cbm()}")

    want_cbm = {
        "name": "codebase-memory-mcp",
        "command": str(cbm_bin),
        "args": [],
        "env": [{"name": "FLOTILLA_ID", "value": ""}, {"name": "FLOTILLA_NAME", "value": ""}],
    }

    async def exercise():
        # 1. Enabled + installed: session/new and session/resume both have [flotilla, codebase-memory-mcp]
        sid = str(uuid.uuid4())
        cfg_on = replace(env.config(session_id=sid), codebase_memory=True)
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg_on)
        acp_sid = acp_sid_of(env, sid)
        await drv.stop()

        [new_req] = acp_requests(env, acp_sid, "session/new")
        new_servers = new_req["params"]["mcpServers"]
        assert len(new_servers) == 2 and new_servers[0]["name"] == "flotilla"
        assert new_servers[1] == want_cbm

        drv_res = AntigravityDriver(lambda _: None)
        await drv_res.start(replace(cfg_on, resume=True))
        await drv_res.stop()
        [res_req] = acp_requests(env, acp_sid, "session/resume")
        res_servers = res_req["params"]["mcpServers"]
        assert len(res_servers) == 2 and res_servers[0]["name"] == "flotilla"
        assert res_servers[1] == want_cbm

        # 2. codebase_memory=False -> only flotilla
        sid_off = str(uuid.uuid4())
        drv_off = AntigravityDriver(lambda _: None)
        await drv_off.start(replace(env.config(session_id=sid_off), codebase_memory=False))
        acp_off = acp_sid_of(env, sid_off)
        await drv_off.stop()
        [off_req] = acp_requests(env, acp_off, "session/new")
        assert [s["name"] for s in off_req["params"]["mcpServers"]] == ["flotilla"]

        # 3. handoff=True even when codebase_memory=True -> only flotilla
        sid_ho = str(uuid.uuid4())
        drv_ho = AntigravityDriver(lambda _: None)
        await drv_ho.start(replace(env.config(session_id=sid_ho), codebase_memory=True, handoff=True))
        acp_ho = acp_sid_of(env, sid_ho)
        await drv_ho.stop()
        [ho_req] = acp_requests(env, acp_ho, "session/new")
        assert [s["name"] for s in ho_req["params"]["mcpServers"]] == ["flotilla"]

        # 4. AcpDelegateClient omits codebase-memory-mcp by default
        monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY", "1")
        del_client, _, _ = _make_delegate_client(env)
        del_acp_sid, _ = await del_client.start_session("hi")
        await del_client.stop_run()
        [del_req] = acp_requests(env, del_acp_sid, "session/new")
        assert all(s.get("name") != "codebase-memory-mcp" for s in del_req["params"].get("mcpServers") or [])

        # 5. Missing binary -> only flotilla, succeeds without error
        cbm_bin.unlink()
        monkeypatch.setenv("PATH", f"{env.bin}{os.pathsep}{_path_without_cbm()}")
        sid_miss = str(uuid.uuid4())
        drv_miss = AntigravityDriver(lambda _: None)
        await drv_miss.start(replace(env.config(session_id=sid_miss), codebase_memory=True))
        acp_miss = acp_sid_of(env, sid_miss)
        await drv_miss.stop()
        [miss_req] = acp_requests(env, acp_miss, "session/new")
        assert [s["name"] for s in miss_req["params"]["mcpServers"]] == ["flotilla"]

    asyncio.run(exercise())


def test_d9_antigravity_live_command_child_ignores_cbm_machinery_but_detects_real_child(tmp_path):
    """D9: _has_live_command_child_sync treats codebase-memory-mcp stdio/daemon children as MCP machinery, while still reporting non-MCP children."""
    # Spawn a parent python process that spawns ONLY a stdio codebase-memory-mcp child (argv == ["/tmp/.../codebase-memory-mcp"])
    # using `exec -a <path>/codebase-memory-mcp cat` reading from a held pipe so its /proc/<pid>/cmdline has len 1.
    cbm_argv0 = str(tmp_path / "codebase-memory-mcp")
    helper = (
        "import os, subprocess, sys, time\n"
        f"p1 = subprocess.Popen(['bash', '-c', 'exec -a {cbm_argv0} cat'], stdin=subprocess.PIPE)\n"
        f"p2 = subprocess.Popen(['bash', '-c', 'exec -a {cbm_argv0} {sys.executable} -c \"import time; time.sleep(60)\" --cbm-daemon-internal'])\n"
        "print(f'{p1.pid} {p2.pid}', flush=True)\n"
        "line = sys.stdin.readline()\n"
        "p3 = None\n"
        "if line.strip() == 'spawn_real':\n"
        "    p3 = subprocess.Popen(['sleep', '60'])\n"
        "    print(p3.pid, flush=True)\n"
        "    sys.stdin.readline()\n"
        "for p in (p1, p2, p3):\n"
        "    if p is not None:\n"
        "        p.kill()\n"
        "        p.wait()\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", helper],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        pids_line = parent.stdout.readline().strip()
        assert pids_line, parent.stderr.read()
        p1_pid, p2_pid = (int(x) for x in pids_line.split())
        # Wait until bash has exec'd into the target argv[0] for both children
        assert wait_for(
            lambda: Path(f"/proc/{p1_pid}/cmdline").read_bytes().startswith(cbm_argv0.encode())
            and Path(f"/proc/{p2_pid}/cmdline").read_bytes().startswith(cbm_argv0.encode()),
            timeout=5.0,
            interval=0.02,
        )

        # Only CBM MCP children -> must return None
        assert agy_mod._has_live_command_child_sync(parent.pid) is None

        # Now also spawn a real non-MCP child (`sleep 60`) -> must detect it
        parent.stdin.write("spawn_real\n")
        parent.stdin.flush()
        p3_pid = int(parent.stdout.readline().strip())
        assert wait_for(lambda: proc_alive(p3_pid), timeout=5.0, interval=0.02)
        detected = agy_mod._has_live_command_child_sync(parent.pid)
        assert detected is not None and "sleep 60" in detected, detected
    finally:
        for child_pid in descendants(parent.pid):
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        parent.kill()
        parent.wait(timeout=5)


# =============================================================================
# D10: CodexDriver MCP wiring, CBM_CACHE_DIR, wait_for_mcp, handoff, delegate, missing binary
# =============================================================================


def test_d10_codex_driver_mcp_args_cache_dir_wait_handoff_delegate_and_missing(tmp_path, monkeypatch):
    """D10/D12: CodexDriver passes TOML-valid -c mcp_servers.codebase-memory-mcp.* (with CBM_CACHE_DIR env_vars iff set), waits only on flotilla, and omits for False/handoff/missing."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    env = CodexDriverEnv(tmp_path, monkeypatch)
    cbm_bin = _install_fake_cbm(env.bin)
    monkeypatch.setenv("PATH", f"{env.bin}{os.pathsep}{_path_without_cbm()}")
    monkeypatch.delenv("CBM_CACHE_DIR", raising=False)

    def last_start_config() -> tuple[list[str], dict]:
        starts_log = codex_observations(env, "app-server-starts")
        assert starts_log, "expected app-server-starts.jsonl entry"
        argv = starts_log[-1]["argv"]
        return argv, _parse_codex_c_args(argv)

    async def exercise():
        # 1. Enabled + installed + no CBM_CACHE_DIR (wait_for_mcp completes with only flotilla ready)
        drv1 = CodexDriver(lambda _: None)
        await drv1.start(replace(env.config(), codebase_memory=True))
        await drv1.stop()
        _, cfg1 = last_start_config()
        assert cfg1["mcp_servers"]["codebase-memory-mcp"] == {
            "command": str(cbm_bin),
            "args": [],
            "default_tools_approval_mode": "approve",
            "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""},
        }
        assert "env_vars" not in cfg1["mcp_servers"]["codebase-memory-mcp"]

        # 2. With CBM_CACHE_DIR set -> env_vars=["CBM_CACHE_DIR"] included
        monkeypatch.setenv("CBM_CACHE_DIR", str(tmp_path / "cbm-cache"))
        drv2 = CodexDriver(lambda _: None)
        await drv2.start(replace(env.config(), codebase_memory=True))
        await drv2.stop()
        _, cfg2 = last_start_config()
        assert cfg2["mcp_servers"]["codebase-memory-mcp"]["env_vars"] == ["CBM_CACHE_DIR"]
        monkeypatch.delenv("CBM_CACHE_DIR", raising=False)

        # 3. codebase_memory=False -> omitted
        drv3 = CodexDriver(lambda _: None)
        await drv3.start(replace(env.config(), codebase_memory=False))
        await drv3.stop()
        argv3, cfg3 = last_start_config()
        assert "codebase-memory-mcp" not in cfg3.get("mcp_servers", {})
        assert not any("mcp_servers.codebase-memory-mcp" in a for a in argv3)

        # 4. handoff=True even when codebase_memory=True -> omitted
        drv4 = CodexDriver(lambda _: None)
        await drv4.connect_app_server(replace(env.config(handoff=True), codebase_memory=True))
        await drv4.stop()
        argv4, cfg4 = last_start_config()
        assert "codebase-memory-mcp" not in cfg4.get("mcp_servers", {})
        assert not any("mcp_servers.codebase-memory-mcp" in a for a in argv4)

        # 5. D12: Enabled delegates receive the same configuration. The client default stays off.
        drv5 = CodexDriver(lambda _: None)
        await drv5.connect_app_server(replace(env.config(), codebase_memory=True), delegate_id="del-1")
        await drv5.stop()
        _, cfg5 = last_start_config()
        assert cfg5["mcp_servers"].get("codebase-memory-mcp") == cfg1["mcp_servers"]["codebase-memory-mcp"]

        monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY", "1")
        del_drv = CodexDelegateClient(
            transcript_path=env.state / "delegate.jsonl",
            emit=lambda _: None,
            cwd=str(env.cwd),
            add_dirs=[],
            role="worker",
            access="full",
            model=None,
            system_prompt=None,
            serve_socket=env.state / "flotilla.sock",
            caller_id="caller-1",
            run_id="run-1",
        )
        await del_drv.start_delegate_thread()
        await del_drv.stop_run()
        argv_del, cfg_del = last_start_config()
        assert "codebase-memory-mcp" not in cfg_del.get("mcp_servers", {})
        assert not any("mcp_servers.codebase-memory-mcp" in a for a in argv_del)

        # 6. Missing binary when codebase_memory=True -> omitted and start() succeeds
        cbm_bin.unlink()
        monkeypatch.setenv("PATH", f"{env.bin}{os.pathsep}{_path_without_cbm()}")
        drv6 = CodexDriver(lambda _: None)
        await drv6.start(replace(env.config(), codebase_memory=True))
        await drv6.stop()
        argv6, cfg6 = last_start_config()
        assert "codebase-memory-mcp" not in cfg6.get("mcp_servers", {})
        assert not any("mcp_servers.codebase-memory-mcp" in a for a in argv6)

    asyncio.run(exercise())


# =============================================================================
# D11: OpenCodeDriver MCP wiring, resume/load, missing binary
# =============================================================================


def test_d11_opencode_driver_mcp_wiring_new_resume_load_and_missing(tmp_path, monkeypatch):
    """D11: OpenCodeDriver sends codebase-memory-mcp in mcpServers on session/new, session/resume, and session/load, and [] when False or binary missing."""
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    project = tmp_path / "proj"
    project.mkdir()
    wire = tmp_path / "acp-wire.jsonl"
    bin_dir = tmp_path / "bin"
    install_opencode_fake(bin_dir, wire)
    cbm_bin = _install_fake_cbm(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{_path_without_cbm()}")

    want_servers = [
        {
            "name": "codebase-memory-mcp",
            "command": str(cbm_bin),
            "args": [],
            "env": [{"name": "FLOTILLA_ID", "value": ""}, {"name": "FLOTILLA_NAME", "value": ""}],
        }
    ]

    def wire_methods(method: str) -> list[dict]:
        return [entry for entry in read_wire(wire) if entry.get("method") == method]

    async def exercise():
        # 1. Enabled + installed -> session/new, session/resume, session/load all carry want_servers
        cfg_on = SessionConfig(
            session_id="oc-on",
            cwd=str(project),
            serve_socket=tmp_path / "state" / "flotilla.sock",
            flotilla_id="stable-oc",
            codebase_memory=True,
        )
        drv = OpenCodeDriver(lambda _: None)
        await drv.start(cfg_on)
        await drv.stop()
        [new_req] = wire_methods("session/new")
        assert new_req["params"]["mcpServers"] == want_servers

        await drv.resume(cfg_on.session_id)
        await drv.stop()
        [res_req] = wire_methods("session/resume")
        assert res_req["params"]["mcpServers"] == want_servers

        wire.with_suffix(".load-only").touch()
        await drv.resume(cfg_on.session_id)
        await drv.stop()
        [load_req] = wire_methods("session/load")
        assert load_req["params"]["mcpServers"] == want_servers
        wire.with_suffix(".load-only").unlink()

        # 2. codebase_memory=False -> mcpServers: []
        cfg_off = replace(cfg_on, session_id="oc-off", codebase_memory=False)
        drv_off = OpenCodeDriver(lambda _: None)
        await drv_off.start(cfg_off)
        await drv_off.stop()
        assert wire_methods("session/new")[-1]["params"]["mcpServers"] == []

        # 3. Missing binary when codebase_memory=True -> mcpServers: [], succeeds without error
        cbm_bin.unlink()
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{_path_without_cbm()}")
        cfg_miss = replace(cfg_on, session_id="oc-miss", codebase_memory=True)
        drv_miss = OpenCodeDriver(lambda _: None)
        await drv_miss.start(cfg_miss)
        await drv_miss.stop()
        assert wire_methods("session/new")[-1]["params"]["mcpServers"] == []

    asyncio.run(exercise())


# =============================================================================
# D12: Process machinery protection in processes.py
# =============================================================================


def test_d12_is_machinery_argv_and_sampler_build_and_resource_stop(tmp_path, monkeypatch):
    """D12: is_machinery_argv matches server/daemon only; Sampler.build omits stdio & reparented CBM daemons from items and forgotten; resource_stop_processes returns False for CBM trees."""
    # is_machinery_argv cases
    assert cbm.is_machinery_argv(["/any/path/codebase-memory-mcp"]) is True
    assert cbm.is_machinery_argv(["codebase-memory-mcp"]) is True
    assert cbm.is_machinery_argv(["/any/path/codebase-memory-mcp", "--cbm-daemon-internal"]) is True
    assert cbm.is_machinery_argv(["/any/path/codebase-memory-mcp", "--flag", "--cbm-daemon-internal", "x"]) is True
    assert cbm.is_machinery_argv([]) is False
    assert cbm.is_machinery_argv(["/bin/bash", "-c", "codebase-memory-mcp"]) is False
    assert cbm.is_machinery_argv(["/any/path/codebase-memory-mcp", "cli", "list_projects"]) is False
    assert cbm.is_machinery_argv(["/any/path/other-tool", "--cbm-daemon-internal"]) is False

    # Sampler.build omits both direct stdio CBM under screen and detached PID-1 CBM daemon (even with FLOTILLA_ID)
    aid = "aaaa1111"
    dead_id = "dead9999"
    srv = _make_scratch_server(
        tmp_path,
        [
            _session_new("a", aid, ts=T0),
            {
                "type": "session_state",
                "name": "a",
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": f"conv-{aid}",
                "cwd": "/tmp/work",
                "ts": T0,
            },
        ],
    )
    try:
        sampler = processes.Sampler(srv)
        procs = {
            10: make_proc(processes, 10, 1, ["SCREEN", "-dmS", "flotilla_a"], flotilla_id=aid),
            11: make_proc(processes, 11, 10, ["python3", "-m", "flotilla", "runner", "id"], flotilla_id=aid),
            12: make_proc(processes, 12, 11, ["/u/.local/bin/claude", "--output-format", "stream-json"], flotilla_id=aid),
            13: make_proc(processes, 13, 12, ["/u/.local/bin/codebase-memory-mcp"], flotilla_id=aid),
            20: make_proc(processes, 20, 12, ["/bin/bash", "-c", "python train.py"], flotilla_id=aid),
            21: make_proc(processes, 21, 20, ["python", "train.py"], flotilla_id=aid),
            99: make_proc(processes, 99, 1, ["/u/.local/bin/codebase-memory-mcp", "--cbm-daemon-internal"], flotilla_id=aid),
            100: make_proc(processes, 100, 1, ["/u/.local/bin/codebase-memory-mcp", "--cbm-daemon-internal"], flotilla_id=dead_id),
        }
        comms = {pid: os.path.basename(p.argv[0]) for pid, p in procs.items()}
        sample = sampler.build(
            runners={f"conv-{aid}": 11},
            procs=procs,
            comms=comms,
            uptime=1000.0,
            meminfo="MemTotal: 1000000 kB\nMemFree: 500000 kB\nMemAvailable: 600000 kB\n",
            cpu_line="cpu 100 0 100 800 0 0 0 0",
            containers=[],
            stats={},
            docker_error=None,
        )
        listed_pids = [item["pid"] for item in sample["items"]]
        assert listed_pids == [20], sample["items"]
        assert sample["forgotten"] == 0, sample

        # resource_stop_processes returns False when any proc in tree has basename codebase-memory-mcp
        uid = os.getuid()
        monkeypatch.setattr(sampler, "read_attribution", lambda _pid, _uid: (aid, "a", None))
        cbm_tree = {
            200: make_proc(processes, 200, 1, ["/bin/bash", "-c", "run"], flotilla_id=aid, uid=uid),
            201: make_proc(processes, 201, 200, ["/usr/local/bin/codebase-memory-mcp", "serve"], flotilla_id=aid, uid=uid),
        }
        assert processes.resource_stop_processes(sampler, cbm_tree, aid) is False

        normal_tree = {
            300: make_proc(processes, 300, 1, ["python3", "train.py"], flotilla_id=aid, uid=uid),
        }
        assert processes.resource_stop_processes(sampler, normal_tree, aid) is True
    finally:
        srv.log.db.close()


def test_d12_stop_process_and_describe_process_refuse_cbm_machinery(tmp_path):
    """D12: stop_process refuses target or descendant matching is_machinery_argv; describe_process refuses target matching is_machinery_argv."""
    aid = "aaaa1111"
    srv = _make_scratch_server(tmp_path, [_session_new("a", aid, ts=T0)])
    cbm_argv0 = str(tmp_path / "codebase-memory-mcp")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "FLOTILLA_HOME": str(srv.config.home),
        "FLOTILLA_ID": aid,
        "FLOTILLA_NAME": "a",
    }

    # 1. Direct target matching is_machinery_argv (detached daemon-style)
    direct = subprocess.Popen(
        ["bash", "-c", f'exec -a {cbm_argv0} {sys.executable} -c "import time; time.sleep(60)" --cbm-daemon-internal'],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    # 2. Wrapper process whose descendant matches is_machinery_argv (stdio len-1 argv)
    wrapper_code = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen(['bash', '-c', 'exec -a {cbm_argv0} cat'], stdin=subprocess.PIPE)\n"
        "print(p.pid, flush=True)\n"
        "sys.stdin.readline()\n"
        "p.kill()\n"
        "p.wait()\n"
    )
    wrapper = subprocess.Popen(
        [sys.executable, "-c", wrapper_code],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        assert wait_for(
            lambda: Path(f"/proc/{direct.pid}/cmdline").read_bytes().startswith(cbm_argv0.encode()),
            timeout=5.0,
            interval=0.02,
        )
        child_pid = int(wrapper.stdout.readline().strip())
        assert wait_for(
            lambda: Path(f"/proc/{child_pid}/cmdline").read_bytes().startswith(cbm_argv0.encode()),
            timeout=5.0,
            interval=0.02,
        )

        with pytest.raises(Refused):
            asyncio.run(processes.stop_process(srv, direct.pid, proc_start(direct.pid)))
        assert proc_alive(direct.pid), "refused stop_process must not kill codebase-memory-mcp"

        with pytest.raises(Refused):
            asyncio.run(processes.stop_process(srv, wrapper.pid, proc_start(wrapper.pid)))
        assert proc_alive(wrapper.pid), "refused stop_process must not kill tree containing codebase-memory-mcp"

        with pytest.raises(Refused):
            processes.describe_process(srv, "a", direct.pid, "attempting to describe cbm")
    finally:
        for p in (direct, wrapper):
            for k in descendants(p.pid):
                try:
                    os.kill(k, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            p.kill()
            p.wait(timeout=5)
        srv.log.db.close()


# =============================================================================
# D13: End-to-end serve + runner launch, reload, override precedence, missing-binary degradation
# =============================================================================


@needs_screen
def test_d13_e2e_launch_reload_and_override_precedence(sdk):
    """D13: New session inherits board default True; session override False drops it only after reload; board False + session True restores it on reload while a new session inherits False."""
    cbm_bin = _install_fake_cbm(sdk.bin)
    want_cbm = {"command": str(cbm_bin), "args": [], "env": {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""}}
    start(sdk, FLOTILLA_CODEBASE_MEMORY_BIN=str(cbm_bin))

    assert sdk.board()["codebase_memory"] is True
    assert sdk.board()["codebase_memory_available"] is True

    # 1. Board default True -> new session starts with FLOTILLA_CODEBASE_MEMORY=1, prompt nudge, and MCP config
    w1, sid1 = sdk_new(sdk, name="w1")
    assert sdk.wait_session(w1, {"running": True, "status": "idle"}, timeout=20)["status"] == "idle"
    old_runner = runner_pid(sdk, sid1)
    assert _proc_environ(old_runner).get("FLOTILLA_CODEBASE_MEMORY") == "1"
    assert "# Codebase memory" in (sdk.state / "prompts" / f"{w1}.md").read_text()
    assert _mcp_config_from_argv(fake_argv(sdk, sid1)).get("codebase-memory-mcp") == want_cbm

    # 2. Session override False does NOT disturb running session; takes effect on reload
    assert post(sdk, f"/api/sessions/{w1}/codebase-memory-settings", {"codebase_memory": False}) == (
        200,
        {"codebase_memory": False},
    )
    quiet(8)
    assert runner_pid(sdk, sid1) == old_runner
    assert starts(sdk, sid1) == ["new"]

    status, body = post(sdk, f"/api/sessions/{w1}/reload", timeout=60)
    assert status == 200, body
    assert sdk.wait_session(w1, {"running": True, "status": "idle", "session_id": sid1}, timeout=20)
    new_runner = runner_pid(sdk, sid1)
    assert new_runner != old_runner
    assert "FLOTILLA_CODEBASE_MEMORY" not in _proc_environ(new_runner)
    assert "# Codebase memory" not in (sdk.state / "prompts" / f"{w1}.md").read_text()
    assert "codebase-memory-mcp" not in _mcp_config_from_argv(fake_argv(sdk, sid1))

    # 3. Board default False + session override True -> reload restores it on w1, while new session w2 inherits False
    assert post(sdk, "/api/settings", {"codebase_memory": False})[0] == 200
    assert post(sdk, f"/api/sessions/{w1}/codebase-memory-settings", {"codebase_memory": True}) == (
        200,
        {"codebase_memory": True},
    )
    status_r2, body_r2 = post(sdk, f"/api/sessions/{w1}/reload", timeout=60)
    assert status_r2 == 200, body_r2
    assert sdk.wait_session(w1, {"running": True, "status": "idle", "session_id": sid1}, timeout=20)
    third_runner = runner_pid(sdk, sid1)
    assert third_runner != new_runner
    assert _proc_environ(third_runner).get("FLOTILLA_CODEBASE_MEMORY") == "1"
    assert "# Codebase memory" in (sdk.state / "prompts" / f"{w1}.md").read_text()
    assert _mcp_config_from_argv(fake_argv(sdk, sid1)).get("codebase-memory-mcp") == want_cbm

    w2, sid2 = sdk_new(sdk, name="w2")
    assert sdk.wait_session(w2, {"running": True, "status": "idle"}, timeout=20)["status"] == "idle"
    assert sdk.board()["sessions"][w2]["codebase_memory"] is None
    assert "FLOTILLA_CODEBASE_MEMORY" not in _proc_environ(runner_pid(sdk, sid2))
    assert "# Codebase memory" not in (sdk.state / "prompts" / f"{w2}.md").read_text()
    assert "codebase-memory-mcp" not in _mcp_config_from_argv(fake_argv(sdk, sid2))


@needs_screen
def test_d13_e2e_missing_binary_degrades_gracefully_when_board_enabled(sdk):
    """D13: With codebase-memory-mcp unavailable (conftest FLOTILLA_CODEBASE_MEMORY_BIN + filtered PATH) and fresh board default True, /api/board reports unavailable and new sessions reach idle cleanly without MCP config or prompt nudge."""
    filtered_path = _path_without_cbm(sdk.env()["PATH"])
    assert shutil.which("codebase-memory-mcp", path=filtered_path) is None
    start(sdk, PATH=filtered_path)

    b = sdk.board()
    assert b["codebase_memory"] is True
    assert b["codebase_memory_available"] is False

    w, sid = sdk_new(sdk, name="w_nobin")
    row = sdk.wait_session(w, {"running": True, "status": "idle"}, timeout=20)
    assert (row["running"], row["status"]) == (True, "idle")
    assert "# Codebase memory" not in (sdk.state / "prompts" / f"{w}.md").read_text()
    assert "codebase-memory-mcp" not in _mcp_config_from_argv(fake_argv(sdk, sid))


# =============================================================================
# D14: Frontend Settings page, Session Settings dialog, override pills, mock, and build
# =============================================================================


@needs_node
def test_d14_active_override_pills_and_session_model_post():
    """D14, D7: activeOverridePills emits exact Codebase memory pill for true/false and omits null/undefined; setCodebaseMemorySettings posts to the session endpoint."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const settingsMod = sb.loadTs(ARGS.sessionSettings);
const D = ARGS.defaults;

const calls = [];
const signals = [];
const modelSb = createTsSandbox({
  globals: {
    fetch: async (url, request) => {
      const body = JSON.parse(request.body);
      signals.push(request.signal);
      calls.push({ url: String(url), body, method: request.method });
      return Response.json({ codebase_memory: body.codebase_memory });
    },
  },
});
const modelMod = modelSb.loadTs(ARGS.sessionsModel);
const ac = new AbortController();
let posted = null;
if (typeof modelMod.setCodebaseMemorySettings === "function") {
  posted = [
    await modelMod.setCodebaseMemorySettings("worker 1", true, ac.signal),
    await modelMod.setCodebaseMemorySettings("worker 1", false, ac.signal),
    await modelMod.setCodebaseMemorySettings("worker 1", null, ac.signal),
  ];
}

ac.abort();
console.log(JSON.stringify({
  aborted: signals.map(signal => signal.aborted),
  on: settingsMod.activeOverridePills({ ...D, codebase_memory: true }),
  off: settingsMod.activeOverridePills({ ...D, codebase_memory: false }),
  nullVal: settingsMod.activeOverridePills({ ...D, codebase_memory: null }),
  undefVal: settingsMod.activeOverridePills({ ...D, codebase_memory: undefined }),
  empty: settingsMod.activeOverridePills({}),
  hasFn: typeof modelMod.setCodebaseMemorySettings === "function",
  posted,
  calls,
}));
""",
        {
            "sessionSettings": str(SESSION_SETTINGS_TS),
            "sessionsModel": str(SESSIONS_MODEL_TS),
            "defaults": {**SESSION_DEFAULTS, "codebase_memory": None},
        },
    )
    assert got["on"] == [{"key": "codebase_memory", "label": "Codebase memory: on"}]
    assert got["off"] == [{"key": "codebase_memory", "label": "Codebase memory: off"}]
    assert got["nullVal"] == []
    assert got["undefVal"] == []
    assert got["empty"] == []
    assert got["hasFn"] is True
    assert got["aborted"] == [True, True, True]
    assert got["posted"] == [
        {"codebase_memory": True},
        {"codebase_memory": False},
        {"codebase_memory": None},
    ]
    assert got["calls"] == [
        {
            "url": "/api/sessions/worker%201/codebase-memory-settings",
            "body": {"codebase_memory": True},
            "method": "POST",
        },
        {
            "url": "/api/sessions/worker%201/codebase-memory-settings",
            "body": {"codebase_memory": False},
            "method": "POST",
        },
        {
            "url": "/api/sessions/worker%201/codebase-memory-settings",
            "body": {"codebase_memory": None},
            "method": "POST",
        },
    ]


@needs_node
def test_d14_frontend_dev_mock_settings_board_and_session_override():
    """D14: frontend/dev/mock.ts exposes codebase_memory: true, codebase_memory_available: true on /api/board, and handles POST /api/settings and POST /api/sessions/:name/codebase-memory-settings."""
    got = _run_node(
        r"""
const { Readable } = require("stream");
const sb = createTsSandbox({
  mocks: {
    "node:http": {},
    "node:zlib": require("zlib"),
  },
  globals: {
    Buffer,
    process,
    Uint8Array,
    TextEncoder,
    TextDecoder,
  },
});
const { mockApi } = sb.loadTs(ARGS.mockTs);
let middleware = null;
mockApi().configureServer({ middlewares: { use(fn) { middleware = fn; } } });

function callMock(method, url, bodyObj) {
  return new Promise((resolve) => {
    const req = new Readable({ read() {} });
    req.method = method;
    req.url = url;
    if (bodyObj !== undefined) req.push(JSON.stringify(bodyObj));
    req.push(null);
    const res = {
      statusCode: 200,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(chunk) {
        let parsed = String(chunk || "");
        try { parsed = JSON.parse(parsed); } catch {}
        resolve({ handled: true, status: this.statusCode, body: parsed });
      },
    };
    middleware(req, res, () => resolve({ handled: false, status: 404, body: null }));
  });
}

const initialSettings = await callMock("GET", "/api/settings");
await callMock("POST", "/api/settings", { delegate_models: { codex: "x1" }, delegate_codebase_memory: true });
const firstSave = await callMock("GET", "/api/settings");
await callMock("POST", "/api/settings", { delegate_models: { ...firstSave.body.delegate_models, claude: "c1" } });
const secondSave = await callMock("GET", "/api/settings");
await callMock("POST", "/api/settings", { delegate_models: { claude: "c1" } });
const cleared = await callMock("GET", "/api/settings");
const initialBoard = await callMock("GET", "/api/board");
const firstSdk = Object.keys(initialBoard.body.sessions).find((k) => initialBoard.body.sessions[k].kind !== "screen");
const postSetting = await callMock("POST", "/api/settings", { codebase_memory: false });
const boardAfterSetting = await callMock("GET", "/api/board");
const postSessOn = await callMock("POST", `/api/sessions/${encodeURIComponent(firstSdk)}/codebase-memory-settings`, { codebase_memory: true });
const boardAfterSess = await callMock("GET", "/api/board");
const postSessNull = await callMock("POST", `/api/sessions/${encodeURIComponent(firstSdk)}/codebase-memory-settings`, { codebase_memory: null });

console.log(JSON.stringify({
  firstSdk,
  initialSettings: initialSettings.body.codebase_memory,
  delegateSettings: [initialSettings, firstSave, secondSave, cleared].map(
    ({body}) => [body.delegate_models, body.delegate_codebase_memory, body.codebase_memory]),
  initialBoardCbm: initialBoard.body.codebase_memory,
  initialBoardAvail: initialBoard.body.codebase_memory_available,
  postSetting: { status: postSetting.status, cbm: postSetting.body && postSetting.body.codebase_memory },
  boardAfterSettingCbm: boardAfterSetting.body.codebase_memory,
  postSessOn,
  sessValAfterOn: boardAfterSess.body.sessions[firstSdk].codebase_memory,
  postSessNull,
}));
""",
        {"mockTs": str(MOCK_TS)},
    )
    assert got["delegateSettings"] == [
        [{}, False, True],
        [{"codex": "x1"}, True, True],
        [{"codex": "x1", "claude": "c1"}, True, True],
        [{"claude": "c1"}, True, True],
    ]
    assert got["initialSettings"] is True
    assert got["initialBoardCbm"] is True
    assert got["initialBoardAvail"] is True
    assert got["postSetting"] == {"status": 200, "cbm": False}
    assert got["boardAfterSettingCbm"] is False
    assert got["postSessOn"] == {"handled": True, "status": 200, "body": {"codebase_memory": True}}
    assert got["sessValAfterOn"] is True
    assert got["postSessNull"] == {"handled": True, "status": 200, "body": {"codebase_memory": None}}


@needs_node
def test_d14_frontend_settings_page_dialog_models_and_npm_checks(tmp_path):
    """D14, D7: SettingsPage and SessionSettingsDialog wire Codebase memory MCP Switch/OverrideRadio and unavailable note; frontend typecheck, lint, format:check, and build exit 0."""
    settings_model = SETTINGS_MODEL_TS.read_text(encoding="utf-8")
    assert "codebase_memory" in settings_model

    sessions_model = SESSIONS_MODEL_TS.read_text(encoding="utf-8")
    assert "codebase_memory" in sessions_model
    assert "codebase_memory_available" in sessions_model
    assert "setCodebaseMemorySettings" in sessions_model

    settings_page = SETTINGS_PAGE_TSX.read_text(encoding="utf-8")
    sections = SETTINGS_PAGE_TSX.with_name("settingsSections.ts").read_text()
    assert re.search(r"""codebase_memory:\s*\[['"]Codebase memory MCP['"]""", sections)
    assert re.search(r"\bcodebase_memory:\s*\[", settings_page)
    assert "'aria-label': labels[field]" in settings_page and "<Ant.Switch" in settings_page
    assert "codebase_memory_available" in settings_page
    assert "settingHelp(false," in settings_page
    assert "field === 'codebase_memory' && warning" in settings_page

    dialog_src = SESSION_SETTINGS_DIALOG_TSX.read_text(encoding="utf-8")
    assert "SETTING_FIELDS" in dialog_src
    assert "setCodebaseMemorySettings" in dialog_src
    assert "codebase_memory_available" in dialog_src
    assert "settingHelp(true," in dialog_src
    assert "shared.codebase_memory" in dialog_src
    help_text = _run_node(
        r"""
const sb = createTsSandbox();
const { settingHelp } = sb.loadTs(ARGS.controls);
const { SETTING_FIELDS } = sb.loadTs(ARGS.sessionSettings);
const render = ReactDOMServer.renderToStaticMarkup;
console.log(JSON.stringify({
  fields: SETTING_FIELDS.codebase_memory,
  help: [false, true].map(session => ({
    available: render(settingHelp(session, true).warning),
    unavailable: render(settingHelp(session, false).warning),
    description: render(settingHelp(session, false).codebase_memory),
  })),
}));
""",
        {
            "controls": str(SETTINGS_PAGE_TSX.with_name("SettingsControls.tsx")),
            "sessionSettings": str(SESSION_SETTINGS_TS),
        },
    )
    assert help_text["fields"] == ["codebase_memory"]
    for help_item in help_text["help"]:
        assert help_item["available"] == ""
        assert "codebase-memory-mcp" in help_item["description"]
        assert "codebase-memory-mcp" in help_item["unavailable"]
        assert "PATH" in help_item["unavailable"]
    assert re.search(r"session\.kind\s*[!=]==\s*['\"]screen['\"]", dialog_src)

    def check(script_name):
        """Run one independent frontend check with private build output."""
        command = ["npm", "run", script_name]
        if script_name == "build":
            command.extend(["--", "--outDir", str(tmp_path / "dist")])
        proc = subprocess.run(
            command,
            cwd=str(FRONTEND),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, f"npm run {script_name} failed:\n{proc.stdout}\n{proc.stderr}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(check, ("typecheck", "lint", "format:check", "build")))
