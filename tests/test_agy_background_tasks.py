"""Tests for specs/agy-background-tasks.md (D1-D12): Antigravity background tasks, reload_work, parking, and UI."""

import asyncio
import gc
import json
import os
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import pytest
from acp_fake import acp_config, acp_inbox, acp_op, acp_requests, acp_sid_of, acp_starts, install_acp_fake
from agy_transcript_fixtures import add, calls, result as tr_result, text as tr_text, transcript
from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import cli, post, start
from hypothesis import given
from hypothesis import strategies as st
from night_helpers import edge, filled_contract, no_default_edges
from node_runner import run_node_eval
from sdk_fixtures import RunnerConn, install_sdk_fake, sdk, sdk_new, starts  # noqa: F401
from test_agy_midturn_queue import _make_delegate_client
from test_agy_wakeup import _brain_dirs, _conv_db_path, _set_db_steps, _write_message, _write_subagent
from _driver_builders import (
    running_driver,
    events_of_type,
    EXPECTED_CAPABILITIES,
    DriverEnv,
    agy_jsonl,
    read_jsonl,
    write_steps,
    write_steps as _set_agy_steps,
    _pb_bytes,
    _pb_fixed32,
    _pb_fixed64,
    _pb_task_details,
    _pb_varint,
)
from test_auto_reload import _make_server, _stale_events
from test_night_contract import assert_contract_prefix, prompt_file, system_prompt
from test_processes_stop import DOCKER_BULLET, SSH_BULLET, contract_bullets, index_of
from test_queued_behind import waiting_behind
from test_r3_images import png
from test_r4_serve import Live
from test_safe_clear import clear as safe_clear_api
from test_sessions_table import NODE_PREAMBLE, TS_DIR
from test_starred import cards_by_name
from test_switch_agent import DRIVERS as SWITCH_DRIVERS, parts as switch_parts

from flotilla.lifecycle import auto_reload, doing
from flotilla.coordination import tool_ops
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import (
    OOB_WAKE_PROMPT,
    PARK_SETTLE_SECONDS,
    SUBAGENT_WAKE_PROMPT,
    AntigravityDriver,
    parse_agy_task_details,
)
from flotilla.drivers.base import SessionConfig
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink

FRONTEND = REPO / "frontend"
SESSIONS_DIR = FRONTEND / "src" / "entities" / "sessions"
CONTRACT_PATH = REPO / "prompts" / "contract-mcp.md"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15
STEP_GENERIC = 132

STATUS_WAITING = 1
STATUS_RUNNING = 2
STATUS_DONE = 3
STATUS_FAILED = 7
STATUS_GENERATING = 8

FALLBACK_TS = "2026-12-13T12:00:00.000Z"
IDLE_STATUS = {"type": "status", "busy": False, "phase": "idle"}


def _iso_from_epoch(seconds: int, nanos: int = 0) -> str:
    micro = (nanos // 1000) if 0 <= nanos < 1_000_000_000 else 0
    dt = datetime.fromtimestamp(seconds, UTC).replace(microsecond=micro)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _set_no_step_type_steps(db_path, rows):
    """Populate the schema lacking step_type."""
    write_steps(db_path, rows, schema="legacy")


# ---- Async & JSONL helpers


async def _await(pred, timeout: float = 5.0, msg="timed out waiting for condition"):
    end = time.monotonic() + timeout
    while True:
        val = pred()
        if val:
            return val
        if time.monotonic() >= end:
            detail = msg() if callable(msg) else msg
            raise AssertionError(detail)
        await asyncio.sleep(0.015)


def _bg_events(events: list[dict]) -> list[dict]:
    return events_of_type(events, "background_tasks")


def _rw_events(events: list[dict]) -> list[dict]:
    return events_of_type(events, "reload_work")


def _error_events(events: list[dict]) -> list[dict]:
    return events_of_type(events, "error")


def _usage_only_totals(jsonl_path: Path) -> dict[str, int]:
    totals = {"input": 0, "output": 0, "cache_read": 0}
    for rec in read_jsonl(jsonl_path):
        if rec.get("usageOnly"):
            u = (rec.get("message") or {}).get("usage") or {}
            totals["input"] += int(u.get("input_tokens") or 0)
            totals["output"] += int(u.get("output_tokens") or 0)
            totals["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
    return totals


def _tool_result_records(jsonl_path: Path) -> list[dict]:
    found: list[dict] = []
    for rec in read_jsonl(jsonl_path):
        if rec.get("type") != "user":
            continue
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                found.append(block)
    return found


def _chat_and_turn(jsonl_path: Path) -> tuple[ChatReader, doing.TurnWatch]:
    reader = ChatReader()
    turn = doing.TurnWatch()
    for rec in read_jsonl(jsonl_path):
        reader.add(rec)
        turn.add(rec)
    return reader, turn


@pytest.fixture
def agy_bg_env(tmp_path, monkeypatch):
    """Isolated DriverEnv + temp FLOTILLA_AGY_HOME + fast DB_POLL_SECONDS & PARK_SETTLE_SECONDS."""
    return _background_env(tmp_path, monkeypatch, 0.05)


def _background_env(tmp_path, monkeypatch, interval):
    """Configure fast polling for fixture and Hypothesis examples."""
    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", interval)
    monkeypatch.setattr(antigravity, "PARK_SETTLE_SECONDS", interval)
    return env, agy_home


def _run_background(agy_bg_env, cfg, scenario):
    """Start an idle ACP driver, record the scenario events and always stop it."""
    env, agy_home = agy_bg_env
    events = []

    async def run():
        async with running_driver(AntigravityDriver(events.append), cfg) as drv:
            acp_sid = acp_sid_of(env, cfg.session_id)
            db = _conv_db_path(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()
            await scenario(drv, acp_sid, db, events)

    asyncio.run(run())
    return events


def _park_rows(blob, *, end=None, with_tool_call=False):
    """Build a running background step followed by a completed response."""
    rows = [(1, STEP_USER_INPUT, STATUS_DONE, None)]
    if with_tool_call:
        rows.append((2, STEP_PLANNER_RESPONSE, STATUS_DONE, None))
    rows.append((len(rows) + 1, STEP_GENERIC, STATUS_RUNNING, blob))
    rows.append((end if end is not None else len(rows) + 1, STEP_PLANNER_RESPONSE, STATUS_DONE, None))
    return rows


async def _wait_idle(events):
    """Wait for idle as the final event, ignoring earlier idle notifications."""
    await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)


async def _wait_prompt(env, acp_sid, count):
    """Wait for exactly count prompts on this ACP session."""
    await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == count)


def _chunk(text):
    """Build an ACP assistant text notification."""
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


async def _add_usage(env, acp_sid, start, steps):
    """Send sequential token usage steps and return the next step number."""
    for step, (inp, outp, cr) in enumerate(steps, start):
        await asyncio.to_thread(
            acp_op,
            env,
            acp_sid,
            {
                "op": "usage_step",
                "step": step,
                "model": "gemini-4-neon-high",
                "input_tokens": inp,
                "output_tokens": outp,
                "cache_read_tokens": cr,
            },
        )
    return start + len(steps)


async def _request_permission(env, acp_sid, call_id):
    """Leave a permission request open for the test to answer."""
    await asyncio.to_thread(
        acp_op,
        env,
        acp_sid,
        {
            "op": "server_request",
            "method": "session/request_permission",
            "params": {
                "sessionId": acp_sid,
                "toolCall": {
                    "toolCallId": call_id,
                    "name": "run_command",
                    "title": "git status",
                    "kind": "execute",
                    "status": "pending",
                    "rawInput": {"CommandLine": "git status"},
                },
                "options": [
                    {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                ],
            },
            "timeout": 5.0,
        },
        False,
    )


# ---- D1: Speaking contract (prompts/contract-mcp.md)


def test_d1_contract_detached_runs_bullet_placement_and_wording():
    """D1: prompts/contract-mcp.md keeps UNCHANGED_CONTRACT_PREFIX, adds one schedule/CronCreate/IsDaemon: true bullet
    immediately after the poll-log bullet in ## Detached runs, and keeps DOCKER_BULLET and SSH_BULLET last."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    before, sep, _ = text.partition("\n## Asking your user\n")
    assert sep == "\n## Asking your user\n", text
    assert_contract_prefix(before)

    bullets = contract_bullets("## Detached runs")
    poll_idx = index_of(bullets, "* Do not poll the log yourself with sleeps or greps:")
    assert bullets[-2:] == [DOCKER_BULLET, SSH_BULLET], bullets
    assert poll_idx + 2 == len(bullets) - 3, (
        f"Expected new bullet at poll_idx+1 ({poll_idx + 1}) followed by describe_process bullet before "
        f"DOCKER_BULLET (idx {len(bullets) - 2}), got bullets={bullets}"
    )
    assert "describe_process" in bullets[poll_idx + 2], bullets[poll_idx + 2]

    bullet = bullets[poll_idx + 1]
    assert "schedule" in bullet, bullet
    assert "CronCreate" in bullet, bullet
    assert "track_run" in bullet, bullet
    assert '<flotilla-alert kind="run">' in bullet, bullet
    assert "IsDaemon: true" in bullet, bullet
    low = bullet.lower()
    assert "antigravity" in low, bullet
    assert "cron" in low and "turn" in low, bullet
    assert any(word in low for word in ("never", "do not", "don't")), bullet


@needs_screen
def test_d1_start_and_reload_deliver_contract_to_antigravity_and_claude(ctl, monkeypatch):
    """D1/D2: rebuild both contracts on reload and resend only Claude's append."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)
    no_default_edges(ctl)
    a, c = ctl.name(), ctl.name()
    edge(ctl, a, c)

    # 1. Antigravity start + reload
    r_agy = cli(ctl, "new", a, "--driver", "antigravity", timeout=60)
    assert r_agy.returncode == 0, r_agy.stderr
    sa = ctl.wait_session(a, {"driver": "antigravity", "running": True}, timeout=20)
    agy_sid = sa["session_id"]
    acp_sid = acp_sid_of(ctl, agy_sid)
    want_a = filled_contract(a)
    assert "IsDaemon: true" in want_a and "CronCreate" in want_a
    assert prompt_file(ctl, a).read_text() == want_a
    new_reqs = acp_requests(ctl, acp_sid, "session/new")
    assert len(new_reqs) == 1
    assert new_reqs[0]["params"]["_meta"]["antigravity"]["systemPrompt"]["append"] == want_a

    r_agy_rel = cli(ctl, "reload", a, "--yes", timeout=60)
    assert r_agy_rel.returncode == 0, r_agy_rel.stderr
    assert acp_starts(ctl, agy_sid) == ["new", "resume"]
    res_reqs = acp_requests(ctl, acp_sid, "session/resume")
    assert len(res_reqs) == 1
    agy = res_reqs[0]["params"].get("_meta", {}).get("antigravity", {})
    assert "append" not in agy.get("systemPrompt", {})
    assert prompt_file(ctl, a).read_text() == want_a

    # 2. Claude start + reload
    r_cl = cli(ctl, "new", c, timeout=60)
    assert r_cl.returncode == 0, r_cl.stderr
    fake_c = ctl.wait_fake(f"flotilla_{c}", timeout=30)
    want_c = filled_contract(c)
    assert prompt_file(ctl, c).read_text() == want_c
    assert system_prompt(fake_c) == want_c

    r_cl_rel = cli(ctl, "reload", c, "--yes", timeout=60)
    assert r_cl_rel.returncode == 0, r_cl_rel.stderr
    fake_c2 = ctl.wait_fake(f"flotilla_{c}", timeout=30, not_pid=fake_c["pid"])
    assert starts(ctl, fake_c["session_id"]) == ["new", "resume"]
    assert prompt_file(ctl, c).read_text() == want_c
    assert system_prompt(fake_c2) == want_c


# ---- D2: Protobuf task_details decoding and BackgroundTask normalization


def test_d2_parse_agy_task_details_cron_timer_shell_and_timestamps():
    """D2: Decode cron prompts, daemon flags and timestamps while skipping unknown fields."""
    # Case 1a: Cron with prompt, non-daemon, nanos -> .071Z, plus unknown fields 2, 3, and wire types 0/1/2/5
    unknowns = _pb_varint(9, 42) + _pb_fixed64(10, 0x0102030405060708) + _pb_bytes(11, b"\xde\xad\xbe\xef") + _pb_fixed32(12, 0xCAFEBABE)
    cron_blob = _pb_task_details(
        task_id="sid/task-106",
        log_uri="file:///tmp/task-106.log",
        output_preview="some preview text",
        description="Cron: */15 * * * *, Prompt: Check fop-full-load",
        summary="cron (every 15 minutes)",
        timestamp_secs=1797182827,
        timestamp_nanos=71888477,
        extra=unknowns,
    )
    task, is_daemon = parse_agy_task_details(cron_blob, 3, FALLBACK_TS)
    assert (task, is_daemon) == (
        {
            "id": "sid/task-106",
            "kind": "cron",
            "command": "Check fop-full-load",
            "waits_for": "*/15 * * * *",
            "started_at": "2026-12-13T17:27:07.071Z",
        },
        False,
    )

    # Case 1b: Same with field 6 = 1 -> is_daemon = True
    cron_daemon_blob = _pb_task_details(
        task_id="sid/task-106",
        description="Cron: */15 * * * *, Prompt: Check fop-full-load",
        is_daemon=True,
        summary="cron (every 15 minutes)",
        timestamp_secs=1797182827,
        timestamp_nanos=71888477,
    )
    assert parse_agy_task_details(cron_daemon_blob, 3, FALLBACK_TS) == (task, True)

    # Case 1c: Timestamp without nanos -> .000Z; out-of-range nanos -> .000Z
    cron_no_nanos = _pb_task_details(
        task_id="sid/task-106",
        description="Cron: */15 * * * *, Prompt: Check fop-full-load",
        summary="cron (every 15 minutes)",
        timestamp_secs=1797182827,
    )
    t_no_nanos, d_no_nanos = parse_agy_task_details(cron_no_nanos, 3, FALLBACK_TS)
    assert d_no_nanos is False
    assert t_no_nanos["started_at"] == "2026-12-13T17:27:07.000Z"

    cron_bad_nanos = _pb_task_details(
        task_id="sid/task-106",
        description="Cron: */15 * * * *, Prompt: Check fop-full-load",
        timestamp_secs=1797182827,
        timestamp_nanos=1_500_000_000,
    )
    t_bad_nanos, _ = parse_agy_task_details(cron_bad_nanos, 3, FALLBACK_TS)
    assert t_bad_nanos["started_at"] == "2026-12-13T17:27:07.000Z"


@pytest.mark.parametrize(
    "step,task_id,description,summary,kind,command,waits_for,seconds,started_at",
    [
        (
            4,
            "sid/task-107",
            "Cron: */5 * * * *",
            "cron (every 5 minutes)",
            "cron",
            "*/5 * * * *",
            "*/5 * * * *",
            1797182827,
            "2026-12-13T17:27:07.000Z",
        ),
        (
            5,
            "sid/task-12913",
            "Timer: 10m, Prompt: Check pytest",
            "10m timer",
            "timer",
            "Check pytest",
            "10m",
            1797182827,
            "2026-12-13T17:27:07.000Z",
        ),
        (6, "sid/task-12914", "Timer: 10s", "10s timer", "timer", "10s", "10s", None, FALLBACK_TS),
        (7, "sid/task-25", "sleep 10", "Sleep test", "shell", "sleep 10", "Sleep test", None, FALLBACK_TS),
        (8, "sid/task-26", "sleep 10", "", "shell", "sleep 10", None, None, FALLBACK_TS),
        (9, "sid/task-27", "sleep 10", "sleep 10", "shell", "sleep 10", None, None, FALLBACK_TS),
    ],
    ids=["cron-no-prompt", "timer-prompt", "timer-no-prompt", "shell-summary", "shell-empty", "shell-repeated"],
)
def test_d2_task_commands_and_summaries(step, task_id, description, summary, kind, command, waits_for, seconds, started_at):
    """D2: Decode cron, timer and shell commands with and without distinct summaries."""
    blob = _pb_task_details(task_id=task_id, description=description, summary=summary, timestamp_secs=seconds)
    assert parse_agy_task_details(blob, step, FALLBACK_TS) == (
        {"id": task_id, "kind": kind, "command": command, "waits_for": waits_for, "started_at": started_at},
        False,
    )


def test_d2_parse_agy_task_details_missing_and_malformed_fallbacks():
    """D2: case 6 — missing field 1 falls back to step-<idx>, missing/out-of-range field 8 falls back to
    fallback_started_at, and empty/truncated/invalid/non-bytes blobs return valid shell fallback without raising."""
    # Missing field 1 and missing field 8
    blob_no_id = _pb_task_details(description="echo hi")
    assert parse_agy_task_details(blob_no_id, 42, FALLBACK_TS) == (
        {"id": "step-42", "kind": "shell", "command": "echo hi", "waits_for": None, "started_at": FALLBACK_TS},
        False,
    )

    # Out-of-range timestamp seconds
    blob_huge_ts = _pb_task_details(task_id="t-overflow", description="echo hi", timestamp_secs=1 << 60)
    t_ov, d_ov = parse_agy_task_details(blob_huge_ts, 11, FALLBACK_TS)
    assert t_ov["started_at"] == FALLBACK_TS and d_ov is False

    expected_empty = ({"id": "step-99", "kind": "shell", "command": "", "waits_for": None, "started_at": FALLBACK_TS}, False)
    malformed_inputs = [
        b"",
        b"\x08\x80",  # truncated varint
        b"\x08" + b"\x80" * 12,  # overlong (>10-byte) varint
        b"\x0a\x20short",  # truncated length-delimited payload
        b"\x0b\x01",  # invalid wire type 3 (start group)
        b"\x0c\x01",  # invalid wire type 4 (end group)
        b"\x0e\x01",  # invalid wire type 6
        b"\x0f\x01",  # invalid wire type 7
        None,
        12345,
        "not bytes",
        ["list"],
    ]
    for bad in malformed_inputs:
        got = parse_agy_task_details(bad, 99, FALLBACK_TS)
        assert got == expected_empty, (bad, got)


# ---- D3: AntigravityDriver.background_tasks() and background_tasks event lifecycle


def test_d3_unstarted_driver_defaults_and_interface_constants():
    """D3/Interface: unstarted AntigravityDriver returns [] for background_tasks(), 0 for reload_work(), preserves
    CAPABILITIES unchanged, and exports positive float PARK_SETTLE_SECONDS."""
    drv = AntigravityDriver(lambda _: None)
    assert drv.background_tasks() == []
    assert drv.reload_work() == 0
    derived_or_default_flags = {
        "compact_clear",
        "set_effort",
        "interrupt_subagent",
        "recent_subagents",
        "tasks_cover_reload_work",
        "native_auto_compact",
    }
    expected_raw_caps = {key: value for key, value in EXPECTED_CAPABILITIES.items() if key not in derived_or_default_flags}
    assert AntigravityDriver.CAPABILITIES == expected_raw_caps
    assert AntigravityDriver.capabilities() == EXPECTED_CAPABILITIES
    assert AntigravityDriver.CAPABILITIES["subagents"] is True
    assert AntigravityDriver.CAPABILITIES["background_tool"] is False
    assert AntigravityDriver.CAPABILITIES.get("compact_clear", False) is False
    assert AntigravityDriver.CAPABILITIES.get("set_effort", False) is False
    assert isinstance(PARK_SETTLE_SECONDS, float) and PARK_SETTLE_SECONDS > 0


def test_d3_background_tasks_active_sorting_shallow_copy_fallback_ts_and_terminal_filtering(agy_bg_env):
    """D3: active daemon & non-daemon bg tasks surface during idle and active turn sorted by (started_at, id),
    foreground and terminal steps are excluded, returned dicts are shallow copies, missing field 8 keeps a stable
    started_at across polls with no duplicate events, and updates/removals emit background_tasks events."""
    env, _ = agy_bg_env
    cfg = env.config()

    blob_b = _pb_task_details(
        task_id="task-b", description="Timer: 10m, Prompt: check b", is_daemon=False, timestamp_secs=1797182827, timestamp_nanos=0
    )
    blob_a = _pb_task_details(
        task_id="task-a", description="Cron: */15 * * * *, Prompt: check a", is_daemon=True, timestamp_secs=1797182827, timestamp_nanos=0
    )
    blob_earlier = _pb_task_details(
        task_id="task-z-early", description="sleep 60", summary="Early shell", is_daemon=False, timestamp_secs=1797182800, timestamp_nanos=0
    )
    blob_no_ts = _pb_task_details(task_id="task-no-ts", description="Timer: 5m, Prompt: no ts", is_daemon=True)
    blob_done = _pb_task_details(task_id="task-done", description="Timer: 1m, Prompt: finished")
    blob_failed = _pb_task_details(task_id="task-fail", description="Timer: 2m, Prompt: failed")

    async def run(drv, acp_sid, db, events):
        # Idle: insert mix of active daemon/non-daemon, foreground (NULL task_details), and terminal rows
        _set_agy_steps(
            db,
            [
                (1, STEP_USER_INPUT, STATUS_DONE, None),
                (2, STEP_GENERIC, STATUS_RUNNING, None),  # foreground -> excluded
                (3, STEP_GENERIC, STATUS_WAITING, blob_b),  # non-daemon WAITING -> included
                (4, STEP_GENERIC, STATUS_RUNNING, blob_a),  # daemon RUNNING -> included
                (5, STEP_GENERIC, STATUS_RUNNING, blob_earlier),  # earlier started_at -> first
                (6, STEP_GENERIC, STATUS_DONE, blob_done),  # DONE -> excluded
                (7, STEP_GENERIC, STATUS_FAILED, blob_failed),  # FAILED -> excluded
                (8, STEP_GENERIC, STATUS_RUNNING, blob_no_ts),  # missing field 8 -> stable fallback ts
            ],
        )
        await _await(lambda: len(drv.background_tasks()) == 4, msg=lambda: drv.background_tasks())

        tasks1 = drv.background_tasks()
        assert [t["id"] for t in tasks1[:3]] == ["task-z-early", "task-a", "task-b"], tasks1
        assert tasks1 == sorted(tasks1, key=lambda t: (t["started_at"], t["id"])), tasks1
        no_ts_row = next(t for t in tasks1 if t["id"] == "task-no-ts")
        assert TS_RE.match(no_ts_row["started_at"]), no_ts_row

        # Shallow copy: caller mutation must not affect driver state
        tasks1[0]["command"] = "MUTATED"
        assert drv.background_tasks()[0]["command"] == "sleep 60"

        # Wait across multiple polls: fallback started_at stays identical and no duplicate event is emitted
        bg_count_before = len(_bg_events(events))
        await asyncio.sleep(0.22)
        assert len(_bg_events(events)) == bg_count_before, _bg_events(events)
        no_ts_after = next(t for t in drv.background_tasks() if t["id"] == "task-no-ts")
        assert no_ts_after["started_at"] == no_ts_row["started_at"]

        # Field change on an active task emits a new background_tasks event
        blob_a_v2 = _pb_task_details(
            task_id="task-a",
            description="Cron: */10 * * * *, Prompt: check a updated",
            is_daemon=True,
            timestamp_secs=1797182827,
            timestamp_nanos=0,
        )
        _set_agy_steps(db, [(4, STEP_GENERIC, STATUS_RUNNING, blob_a_v2)])
        await _await(lambda: [t["command"] for t in drv.background_tasks()] == ["check a updated"], msg=lambda: drv.background_tasks())
        assert _bg_events(events)[-1]["tasks"][0]["command"] == "check a updated"

        # Active turn ([hold]): background_tasks updates still polled and emitted during an active turn
        await drv.send("work [hold]", [])
        await _wait_prompt(env, acp_sid, 1)
        _set_agy_steps(db, [(4, STEP_GENERIC, STATUS_RUNNING, blob_a_v2), (9, STEP_GENERIC, STATUS_RUNNING, blob_b)])
        await _await(lambda: {t["id"] for t in drv.background_tasks()} == {"task-a", "task-b"})

        # Transition all to terminal -> background_tasks clears to [] and emits empty list
        _set_agy_steps(db, [(4, STEP_GENERIC, STATUS_DONE, blob_a_v2), (9, STEP_GENERIC, STATUS_FAILED, blob_b)])
        await _await(lambda: drv.background_tasks() == [])
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await _await(lambda: events[-1] == IDLE_STATUS)

    _run_background(agy_bg_env, cfg, run)


def test_d3_preexisting_orphaned_bg_steps_excluded_on_start_and_resume(agy_bg_env):
    """D3: pre-existing status IN (1, 2) task_details rows present at _snapshot_startup() (start or resume) are
    snapshotted by (idx, task_id) and excluded from background_tasks(), reload_work(), and parking."""
    env, agy_home = agy_bg_env
    pre_acp = f"acp-pre-bg-{uuid.uuid4().hex[:8]}"
    acp_config(env, fixed_acp_sid=pre_acp)
    db = _conv_db_path(agy_home, pre_acp)

    orphan_blob = _pb_task_details(
        task_id="orphan/task-1", description="Timer: 30m, Prompt: stale orphan", is_daemon=False, timestamp_secs=1797182000
    )
    fresh_blob = _pb_task_details(
        task_id="fresh/task-2", description="Timer: 5m, Prompt: new timer", is_daemon=False, timestamp_secs=1797182900
    )
    _set_agy_steps(db, _park_rows(orphan_blob))

    sid = str(uuid.uuid4())
    events1: list[dict] = []

    async def run():
        drv1 = AntigravityDriver(events1.append)
        await drv1.start(env.config(sid))
        try:
            await asyncio.sleep(0.18)
            assert drv1.background_tasks() == []
            assert drv1.reload_work() == 0
            assert await drv1.check_reload_work() == 0
            assert _bg_events(events1) == []

            # Pre-existing orphan must NOT trigger parking on a held turn
            await drv1.send("turn with orphan [park_bg]", [])
            await _await(lambda: len(acp_requests(env, pre_acp, "session/prompt")) == 1)
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_RUNNING, orphan_blob),
                    (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await asyncio.sleep(0.22)
            assert drv1.busy is True, "pre-existing orphaned step must not park the turn"
            await asyncio.to_thread(acp_op, env, pre_acp, {"op": "finish_parked"})
            await _await(lambda: not drv1.busy)

            # Adding a NEW bg row after startup IS surfaced while the orphan stays excluded
            _set_agy_steps(db, [(2, STEP_GENERIC, STATUS_RUNNING, orphan_blob), (5, STEP_GENERIC, STATUS_RUNNING, fresh_blob)])
            await _await(lambda: [t["id"] for t in drv1.background_tasks()] == ["fresh/task-2"])
            assert drv1.reload_work() == 1
        finally:
            await drv1.stop()

        # On resume=True, step 5 is now ALSO pre-existing at _snapshot_startup() -> excluded
        events2: list[dict] = []
        drv2 = AntigravityDriver(events2.append)
        await drv2.start(env.config(sid, resume=True))
        try:
            await asyncio.sleep(0.18)
            assert drv2.background_tasks() == []
            assert drv2.reload_work() == 0
            assert await drv2.check_reload_work() == 0
        finally:
            await drv2.stop()

    asyncio.run(run())


def test_d3_missing_corrupt_minimal_db_and_stop_clears_background_tasks(agy_bg_env):
    """D3: missing DB, corrupt DB, or minimal steps(idx, status) table yields [] with no error; stop() clears
    active background_tasks and emits background_tasks: [] before reload_work: 0."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        db = _conv_db_path(agy_home, acp_sid)
        try:
            # 1. Missing DB -> []
            await asyncio.sleep(0.15)
            assert drv.background_tasks() == []
            assert _error_events(events) == []

            # 2. Corrupt DB -> []
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b"not a sqlite database at all")
            await asyncio.sleep(0.15)
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0
            assert _error_events(events) == []

            # 3. Minimal DB without task_details -> []
            db.unlink()
            _set_db_steps(db, [(1, STATUS_RUNNING)])
            await asyncio.sleep(0.15)
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0
            assert _error_events(events) == []

            # 4. Schema with task_details but without step_type -> still surfaces background_tasks
            blob = _pb_task_details(task_id="t-no-stype", description="Timer: 3m, Prompt: check", is_daemon=True)
            _set_no_step_type_steps(db, [(1, STATUS_RUNNING, blob)])
            await _await(lambda: [t["id"] for t in drv.background_tasks()] == ["t-no-stype"])
            assert drv.reload_work() == 1
        finally:
            events.clear()
            await drv.stop()

        assert drv.background_tasks() == []
        assert _error_events(events) == []
        bg_idx = next(i for i, e in enumerate(events) if e == {"type": "background_tasks", "tasks": []})
        rw_indices = [i for i, e in enumerate(events) if e == {"type": "reload_work", "count": 0}]
        assert rw_indices and bg_idx < rw_indices[-1], events

    asyncio.run(run())


# ---- D4: reload_work, check_reload_work(), Runner + RunnerLink non-double-counting, auto-reload


def test_d4_reload_work_combined_oob_and_bg_and_event_ordering(agy_bg_env):
    """D4: reload_work() and check_reload_work() return oob + bg; background_tasks is always emitted immediately
    before reload_work (even on same-total OOB/bg swap); OOB scans never clobber bg count."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            # Start 1 OOB subagent -> reload_work == 1
            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-1"), [(1, STATUS_RUNNING)])
            await _await(lambda: {"type": "reload_work", "count": 1} in events)
            assert drv.running_subagents() == ["sub-1"]
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1
            assert await drv.check_reload_work() == 1

            # Add 1 daemon + 1 non-daemon bg task -> reload_work == 3, background_tasks emitted BEFORE reload_work
            events.clear()
            blob_d = _pb_task_details(task_id="bg-daemon", description="Cron: */5 * * * *, Prompt: d", is_daemon=True)
            blob_n = _pb_task_details(task_id="bg-nondaemon", description="Timer: 5m, Prompt: n", is_daemon=False)
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d), (2, STEP_GENERIC, STATUS_RUNNING, blob_n)])
            await _await(lambda: {"type": "reload_work", "count": 3} in events, msg=lambda: events)
            assert drv.running_subagents() == ["sub-1"]
            assert len(drv.background_tasks()) == 2
            assert drv.reload_work() == 3
            assert await drv.check_reload_work() == 3

            bg_pos = next(i for i, e in enumerate(events) if e.get("type") == "background_tasks" and len(e["tasks"]) == 2)
            rw_pos = next(i for i, e in enumerate(events) if e == {"type": "reload_work", "count": 3})
            assert bg_pos < rw_pos, events

            # Wait several OOB scan ticks: reload_work must NOT be clobbered to 1
            await asyncio.sleep(0.2)
            assert all(e["count"] == 3 for e in _rw_events(events[rw_pos:])), events[rw_pos:]

            # Swap in same tick: sub-1 killed (B_sub 1->0) while bg-nondaemon added (B_db 1->2) -> total stays 2
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d)])
            await _await(lambda: {"type": "reload_work", "count": 2} in events)
            events.clear()

            # Now kill sub-1 (B_sub 1->0) AND add bg-nondaemon back (B_db 1->2): numeric total stays 2!
            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_KILLED")
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d), (2, STEP_GENERIC, STATUS_RUNNING, blob_n)])
            await _await(
                lambda: (
                    any(
                        e.get("type") == "background_tasks" and {t["id"] for t in e["tasks"]} == {"bg-daemon", "bg-nondaemon"}
                        for e in events
                    )
                    and any(e == {"type": "reload_work", "count": 2} for e in events)
                ),
                msg=lambda: events,
            )
            swap_bg_pos = next(
                i
                for i, e in enumerate(events)
                if e.get("type") == "background_tasks" and {t["id"] for t in e["tasks"]} == {"bg-daemon", "bg-nondaemon"}
            )
            swap_rw_pos = next(i for i in range(swap_bg_pos + 1, len(events)) if events[i] == {"type": "reload_work", "count": 2})
            assert swap_bg_pos < swap_rw_pos, events
            assert drv.running_subagents() == []
            assert drv.reload_work() == 2
            assert await drv.check_reload_work() == 2

            # Explicit same-total swap between O_extra (corrupt subagent JSON: 0->1) and background_tasks (2->1):
            # numeric total stays 2, yet background_tasks([bg-daemon]) MUST be followed by forced reload_work(2).
            events.clear()
            (sub_dir / "corrupt-swap.json").write_text("{corrupt")
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d)])
            await _await(
                lambda: any(e.get("type") == "background_tasks" and [t["id"] for t in e["tasks"]] == ["bg-daemon"] for e in events),
                msg=lambda: events,
            )
            o_bg_pos = next(
                i for i, e in enumerate(events) if e.get("type") == "background_tasks" and [t["id"] for t in e["tasks"]] == ["bg-daemon"]
            )
            await _await(
                lambda: any(events[i] == {"type": "reload_work", "count": 2} for i in range(o_bg_pos + 1, len(events))), msg=lambda: events
            )
            o_rw_pos = next(i for i in range(o_bg_pos + 1, len(events)) if events[i] == {"type": "reload_work", "count": 2})
            assert o_bg_pos < o_rw_pos, events
            assert drv.reload_work() == 2
            assert await drv.check_reload_work() == 2
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d4_real_runner_runner_link_non_double_counting_and_auto_reload(agy_bg_env, monkeypatch):
    """D4: through a real Runner + RunnerLink (plus subscribe/tasks ops), link.reload_work == O + B + D across
    OOB, bg, and delegate transitions and late subscribe; auto_reload.eligible() is False and stop_for_reload
    refuses with work=True while bg task is active even when idle, then recovers once bg finishes."""
    env, agy_home = agy_bg_env
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    events_seed = _stale_events(name="w1", conv_id=conv_id, driver="antigravity", board_auto_reload=True)
    for ev in events_seed:
        if ev.get("type") == "session_new":
            ev["dir"] = str(env.cwd)
        elif ev.get("type") == "session_state":
            ev["cwd"] = str(env.cwd)
    server, home = _make_server(env.base, events_seed, prefix="agbg-")
    assert server.config.agy_home == agy_home

    session = SessionConfig(session_id=conv_id, cwd=str(env.cwd), serve_socket=server.config.state / "flotilla.sock", flotilla_id="id-w1")

    async def scenario():
        runner = Runner(server.config, AntigravityDriver, session)
        runner_task = asyncio.create_task(runner.run())
        link = None
        try:
            await _await(runner.ready.is_set, timeout=10.0, msg="runner never became ready")
            link = RunnerLink(server, conv_id)
            monkeypatch.setattr(server, "link", lambda name: link if name == "w1" else None)
            await _await(lambda: link.connected and not link.busy, timeout=10.0)
            acp_sid = acp_sid_of(server.config, conv_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)

            assert link.reload_work == 0
            assert link.background_tasks == []

            # Start O=1 OOB subagent, B=2 bg tasks (1 daemon + 1 non-daemon), D=1 delegate -> O+B+D == 4
            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-1"), [(1, STATUS_RUNNING)])
            blob_d = _pb_task_details(task_id="d-cron", description="Cron: */15 * * * *, Prompt: watch", is_daemon=True)
            blob_t = _pb_task_details(task_id="t-timer", description="Timer: 10m, Prompt: check", is_daemon=False)
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d), (2, STEP_GENERIC, STATUS_RUNNING, blob_t)])
            await _await(
                lambda: link.reload_work == 3 and len(link.background_tasks) == 2 and link.running_subagents == ["sub-1"],
                timeout=5.0,
                msg=lambda: (link.reload_work, link.background_tasks, link.running_subagents),
            )

            # Start D=1 delegate via tool_ops -> O+B+D == 4
            rc, msg = await tool_ops.answer_tool(server, "w1", {"tool": "delegate", "args": {"prompt": "del [hold]"}})
            assert rc == 0, msg
            del_info = json.loads(msg)
            run_id = del_info["id"]
            await _await(
                lambda: link.reload_work == 4, timeout=5.0, msg=lambda: (link.reload_work, link.background_tasks, link.running_delegates)
            )

            # Late subscriber and `tasks` op agree on exact state
            conn = await asyncio.to_thread(RunnerConn, runner.socket)
            try:
                sub_reply = await asyncio.to_thread(conn.request, {"op": "subscribe"})
                assert sub_reply["ok"] is True
                assert sub_reply["reload_work"] == 4, sub_reply
                assert len(sub_reply["background_tasks"]) == 2, sub_reply
                assert sub_reply["running_subagents"] == ["sub-1"], sub_reply

                tasks_reply = await asyncio.to_thread(conn.request, {"op": "tasks"})
                assert tasks_reply["ok"] is True
                assert len(tasks_reply["background_tasks"]) == 2, tasks_reply
                assert tasks_reply["running"] == ["sub-1"], tasks_reply
            finally:
                conn.close()

            # Stop delegate (D: 1->0) and kill OOB (O: 1->0), keep B=1 daemon bg task -> reload_work == 1
            rc_stop, msg_stop = await tool_ops.answer_tool(server, "w1", {"tool": "delegate_stop", "args": {"id": run_id}})
            assert rc_stop == 0, msg_stop
            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_KILLED")
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, blob_d)])
            await _await(
                lambda: link.reload_work == 1 and [t["id"] for t in link.background_tasks] == ["d-cron"],
                timeout=5.0,
                msg=lambda: (link.reload_work, link.background_tasks),
            )

            # Session is idle, past the idle threshold, yet daemon bg task blocks auto_reload.eligible() AND stop_for_reload
            # Clear the delegate-stop alert (server.poll() is not running here) so only the bg task blocks eligible().
            server.pending_alerts.clear()
            link.idle_since = time.monotonic() - (auto_reload.IDLE_SECONDS + 1)
            sess = server.log.board["sessions"]["w1"]
            assert auto_reload.eligible(server, "w1", sess, time.monotonic(), time.time()) is False

            refused = await runner.answer({"op": "stop_for_reload", "interrupt": False, "check_work": True}, None)
            assert refused.get("ok") is False and refused.get("work") is True, refused
            assert runner.running is True and not runner.done.is_set()

            # Finish the last bg task -> background_tasks=[], reload_work=0, eligible becomes True, stop_for_reload ok
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_DONE, blob_d)])
            await _await(lambda: link.background_tasks == [] and link.reload_work == 0, timeout=5.0)
            link.idle_since = time.monotonic() - (auto_reload.IDLE_SECONDS + 1)
            assert auto_reload.eligible(server, "w1", sess, time.monotonic(), time.time()) is True

            allowed = await runner.answer({"op": "stop_for_reload", "interrupt": False, "check_work": True}, None)
            assert allowed.get("ok") is True, allowed
        finally:
            if link is not None:
                link.active = False
                link.task.cancel()
                with suppress(asyncio.CancelledError):
                    await link.task
            if not runner_task.done():
                runner.done.set()
                with suppress(Exception):
                    await asyncio.wait_for(runner_task, timeout=5.0)
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(scenario())


# ---- D5: Parking a turn held open only by non-daemon background task(s)


def test_d5_park_turn_flushes_text_closes_live_open_tool_and_sets_idle(agy_bg_env):
    """D5: when a turn is held open only by non-daemon bg task(s) and final PLANNER_RESPONSE DONE > bg step,
    driver parks without session/cancel: closes open tool with ('running in background', False) BEFORE flushed
    assistant text, finishes startup_input, leaves ChatReader.open_tools=={}, TurnWatch.answered==True,
    phase_activity=='idle', and emits status: idle."""
    env, _ = agy_bg_env
    acp_config(env, park_text="Timer armed for 10m.")
    cfg = env.config()

    async def run(drv, acp_sid, db, events):
        # Spy on finish_startup_input() to verify parking resolves startup/handoff waiters
        finish_calls = 0
        orig_finish = drv.finish_startup_input

        def _spy_finish(*args, **kwargs):
            nonlocal finish_calls
            finish_calls += 1
            return orig_finish(*args, **kwargs)

        drv.finish_startup_input = _spy_finish
        await drv.send("arm timer [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" and "Timer armed" in e.get("text", "") for e in events))

        timer_blob = _pb_task_details(
            task_id=f"{acp_sid}/task-10",
            description="Timer: 10m, Prompt: Check pytest",
            is_daemon=False,
            summary="10m timer",
            timestamp_secs=1797182827,
        )
        _set_agy_steps(db, _park_rows(timer_blob, with_tool_call=True))

        # Driver parks cleanly -> emits idle without sending session/cancel
        await _await(lambda: IDLE_STATUS in events, timeout=5.0, msg=lambda: events)
        assert acp_requests(env, acp_sid, "session/cancel") == []
        assert finish_calls >= 1, "finish_startup_input() was not called on park"
        assert [t["id"] for t in drv.background_tasks()] == [f"{acp_sid}/task-10"]
        assert drv.reload_work() == 1

    events = _run_background(agy_bg_env, cfg, run)

    # Event ordering: tool_result ('running in background', error=False) chronologically BEFORE flushed assistant text
    msg_events = [e["message"] for e in events if e.get("type") == "message"]
    tr_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "tool_result")
    asst_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "assistant" and "Timer armed for 10m." in m.get("text", ""))
    assert tr_idx < asst_idx, msg_events
    assert msg_events[tr_idx]["result"] == "running in background"
    assert msg_events[tr_idx]["error"] is False
    assert {"type": "block_end"} in events

    # JSONL ChatReader, TurnWatch, and doing.phase_activity checks
    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    reader, turn = _chat_and_turn(jsonl_path)
    assert reader.open_tools == {}, reader.open_tools
    assert turn.answered is True
    act = doing.phase_activity(reader, turn, [], "idle", FALLBACK_TS, time.time())
    assert act["phase"] == "idle", act

    tool_items = [it for it in reader.items if it.get("kind") == "tool"]
    assert len(tool_items) == 1
    assert tool_items[0]["result"] == "running in background"
    assert tool_items[0]["error"] is False
    asst_items = [it for it in reader.items if it.get("kind") == "assistant"]
    assert any("Timer armed for 10m." in it["text"] for it in asst_items), asst_items
    assert reader.items.index(tool_items[0]) < reader.items.index(asst_items[-1])


def test_d5_park_turn_with_generic_running_in_transcript_uses_real_result_no_duplicate(agy_bg_env):
    """D5: if transcript_full.jsonl already has a GENERIC RUNNING line for the background step, its real result text
    closes the tool call in transcript order before assistant text and no second tool_result is written."""
    env, agy_home = agy_bg_env
    acp_config(
        env,
        park_text="Command running in background.",
        park_tool_name="run_command",
        park_tool_title="Run command",
        park_tool_kind="execute",
        park_tool_input={"CommandLine": "sleep 60"},
    )
    cfg = env.config()

    async def run(drv, acp_sid, db, events):
        tpath = transcript(agy_home, acp_sid)
        await drv.send("run bg cmd [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))

        # Seed transcript_full.jsonl with the tool call, GENERIC RUNNING result, and final PLANNER_RESPONSE
        add(
            tpath,
            calls(2, [("run_command", {"CommandLine": "sleep 60"})]),
            tr_result(3, "Background command started with ID cmd-99", status="RUNNING"),
            tr_text(4, "Command running in background."),
        )
        shell_blob = _pb_task_details(task_id=f"{acp_sid}/task-cmd-99", description="sleep 60", summary="Sleep bg", is_daemon=False)
        _set_agy_steps(db, _park_rows(shell_blob, with_tool_call=True))
        await _await(lambda: IDLE_STATUS in events, timeout=5.0, msg=lambda: events)

    _run_background(agy_bg_env, cfg, run)

    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    tr_blocks = _tool_result_records(jsonl_path)
    assert len(tr_blocks) == 1, tr_blocks
    assert "Background command started with ID cmd-99" in str(tr_blocks[0]["content"])
    assert tr_blocks[0].get("is_error") is False

    reader, turn = _chat_and_turn(jsonl_path)
    assert reader.open_tools == {}
    assert turn.answered is True


@pytest.mark.parametrize(
    "guard_case",
    [
        "foreground_running",
        "model_generating",
        "planner_predates_bg",
        "daemon_only",
        "open_permission",
        "handoff_mode",
        "missing_step_type",
        "missing_task_details",
    ],
)
def test_d5_park_negative_guards_do_not_park(agy_bg_env, guard_case):
    """D5: negative guards — driver must NOT park when foreground tool is running, model is generating (status=8),
    PLANNER_RESPONSE predates bg step, only daemon task(s) are active, permission prompt is open, handoff=True, or
    DB schema lacks task_details or step_type."""
    env, _ = agy_bg_env
    cfg = env.config()
    if guard_case == "handoff_mode":
        cfg = SessionConfig(session_id=cfg.session_id, cwd=cfg.cwd, serve_socket=cfg.serve_socket, handoff=True)

    non_daemon_blob = _pb_task_details(task_id="bg-nd", description="Timer: 10m, Prompt: wait", is_daemon=False)
    daemon_blob = _pb_task_details(task_id="bg-d", description="Cron: */10 * * * *, Prompt: poll", is_daemon=True)

    async def run(drv, acp_sid, db, events):
        await drv.send("guard turn [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))

        if guard_case == "open_permission":
            # Open an interactive permission prompt via server_request
            await _request_permission(env, acp_sid, "perm-guard-1")
            await _await(lambda: len(drv.open_questions()) == 1, timeout=3.0)

        if guard_case == "foreground_running":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_RUNNING, None),  # foreground tool running
                    (3, STEP_GENERIC, STATUS_RUNNING, non_daemon_blob),
                    (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
        elif guard_case == "model_generating":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_RUNNING, non_daemon_blob),
                    (3, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None),  # status=8
                ],
            )
        elif guard_case == "planner_predates_bg":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),  # idx 2 < bg idx 3
                    (3, STEP_GENERIC, STATUS_RUNNING, non_daemon_blob),
                ],
            )
        elif guard_case == "daemon_only":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_RUNNING, daemon_blob),  # is_daemon=True only
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
        elif guard_case in ("open_permission", "handoff_mode"):
            _set_agy_steps(db, _park_rows(non_daemon_blob))
        elif guard_case == "missing_step_type":
            _set_no_step_type_steps(db, [(1, STATUS_DONE, None), (2, STATUS_RUNNING, non_daemon_blob), (3, STATUS_DONE, None)])
        elif guard_case == "missing_task_details":
            _set_db_steps(db, [(1, STATUS_DONE), (2, STATUS_RUNNING), (3, STATUS_DONE)])

        # Wait past settle + several DB poll intervals -> MUST stay busy and NOT emit idle
        await asyncio.sleep(0.28)
        assert drv.busy is True, f"guard {guard_case} unexpectedly parked! events={events}"
        assert IDLE_STATUS not in events, f"guard {guard_case} emitted idle: {events}"

        # Clean shutdown of the turn
        if guard_case == "open_permission":
            await drv.answer("perm-guard-1", {"0": "Allow"})
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked"})
        await _await(lambda: IDLE_STATUS in events, timeout=5.0)

    _run_background(agy_bg_env, cfg, run)


# ---- D6: Unblocking queued and incoming prompts while parked (superseding RPC reconciliation)


def test_d6_case_a_queued_messages_before_park_unblock_without_idle_or_cancel(agy_bg_env):
    """D6 Case A: messages u1 and u2 queued before Turn 1 parks immediately start Turn 2 (u1) on park without
    emitting idle or sending session/cancel, then Turn 3 (u2); superseded Turn 1 resolving emits no idle or error."""
    env, _ = agy_bg_env
    acp_config(env, park_supersede_delay=0.06)
    cfg = env.config()

    async def run(drv, acp_sid, db, events):
        # Start Turn 1 (will park) and queue u1 and u2 BEFORE park triggers
        await drv.send_with_ref("turn1 [park_bg]", [], ref="u0")
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))

        await drv.send_with_ref("queued u1 [hold]", [], ref="u1")
        await drv.send_with_ref("queued u2", [], ref="u2")
        await _await(
            lambda: (
                [e["items"] for e in events if e.get("type") == "input_queue"][-1:]
                == [[{"kind": "user", "ref": "u1"}, {"kind": "user", "ref": "u2"}]]
            )
        )

        # Now satisfy park condition for Turn 1
        timer_blob = _pb_task_details(task_id="bg-t1", description="Timer: 10m, Prompt: wait", is_daemon=False)
        _set_agy_steps(db, _park_rows(timer_blob))

        # Turn 2 (u1) must start immediately without emitting idle
        await _wait_prompt(env, acp_sid, 2)
        # Wait longer than park_supersede_delay so Turn 1's superseded end_turn arrives WHILE Turn 2 is held
        await asyncio.sleep(0.18)
        assert drv.busy is True
        assert IDLE_STATUS not in events, f"premature idle emitted while Turn 2 running: {events}"
        assert _error_events(events) == []
        assert acp_requests(env, acp_sid, "session/cancel") == []

        # Release Turn 2 -> Turn 3 (u2) runs -> finishes idle
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await _await(
            lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 3 and events[-1] == IDLE_STATUS,
            timeout=5.0,
            msg=lambda: (acp_requests(env, acp_sid, "session/prompt"), events),
        )
        assert _error_events(events) == []
        assert acp_requests(env, acp_sid, "session/cancel") == []
        assert acp_inbox(env, cfg.session_id) == ["turn1 [park_bg]", "queued u1 [hold]", "queued u2"]

    _run_background(agy_bg_env, cfg, run)


def test_d6_case_b_incoming_text_image_peer_alert_and_chained_parking(agy_bg_env):
    """D6 Case B: while parked & idle, incoming user text, image, peer(), and alert each immediately transition
    to busy/model, supersede parked RPC without session/cancel; chained parking re-parks Turn 2..4 cleanly, and
    finishing the bg task before Turn 5 ends lets Turn 5 finish normally on end_turn."""
    env, _ = agy_bg_env
    cfg = env.config()
    shot = png((20, 120, 220))
    timer_blob = _pb_task_details(task_id="bg-chain", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        # Turn 1 parks
        await drv.send_with_ref("turn 1 [park_bg]", [], ref="u1")
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(db, _park_rows(timer_blob))
        await _wait_idle(events)
        events.clear()

        async def repark(turn, text, rows):
            """Check each superseding turn streams its own text and parks again."""
            await _wait_prompt(env, acp_sid, turn)
            assert {"type": "status", "busy": True, "phase": "model"} in events
            await _await(lambda: any(e.get("type") == "delta" and text in e.get("text", "") for e in events))
            _set_agy_steps(
                db, rows + [(2 * turn, STEP_USER_INPUT, STATUS_DONE, None), (2 * turn + 1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)]
            )
            await _wait_idle(events)
            events.clear()

        await drv.send_with_ref("turn 2 text [park_bg]", [], ref="u2")
        await repark(2, "turn 2 text", _park_rows(timer_blob))
        running = [(2, STEP_GENERIC, STATUS_RUNNING, timer_blob)]
        await drv.send_with_ref("turn 3 img [park_bg]", [("image/png", shot)], ref="u3")
        await repark(3, "turn 3 img", running)
        await drv.peer("peer ping [park_bg]", {"from": "lead", "kind": "ask", "id": "m1"})
        await repark(4, "peer ping", running)

        # 4. Incoming alert -> supersedes Turn 4; bg finishes before Turn 5 ends -> normal end_turn
        _set_agy_steps(db, [(2, STEP_GENERIC, STATUS_DONE, timer_blob)])
        await drv.peer("run finished alert", {"kind": "run"})
        await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 5 and events[-1:] == [IDLE_STATUS], timeout=5.0)
        assert drv.background_tasks() == []
        assert drv.reload_work() == 0
        assert acp_requests(env, acp_sid, "session/cancel") == []
        assert _error_events(events) == []

        # Verify prompt #3 actually carried the image block
        p3 = acp_requests(env, acp_sid, "session/prompt")[2]["params"]["prompt"]
        assert any(b.get("type") == "image" for b in p3), p3

    _run_background(agy_bg_env, cfg, run)


def test_d6_superseded_rpc_usage_reconciliation_no_double_count(agy_bg_env):
    """D6: when superseded Turn 1 resolves with end_turn usage while Turn 2 is running, Turn 1 reconciles against
    Turn 1's own step_tokens (no double counting), and Turn 2 reconciles its own usage accurately."""
    env, _ = agy_bg_env
    acp_config(
        env,
        park_supersede_delay=0.12,
        prompt_usages={
            "1": {"inputTokens": 300, "outputTokens": 50, "cachedReadTokens": 20, "totalTokens": 370},
            "2": {"inputTokens": 400, "outputTokens": 80, "cachedReadTokens": 30, "totalTokens": 510},
        },
    )
    cfg = env.config()
    timer_blob = _pb_task_details(task_id="bg-u", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        # Turn 1 with 2 model usage steps totaling (300, 50, 20)
        await drv.send("t1 [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _add_usage(env, acp_sid, 1, [(100, 20, 10), (200, 30, 10)])
        _set_agy_steps(
            db,
            [
                (1, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                (2, STEP_GENERIC, STATUS_RUNNING, timer_blob),
                (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
            ],
        )
        await _wait_idle(events)
        events.clear()

        # Turn 2 supersedes Turn 1 and holds while Turn 1 resolves (park_supersede_delay=0.12)
        await drv.send("t2 [hold]", [])
        await _wait_prompt(env, acp_sid, 2)
        await _add_usage(env, acp_sid, 4, [(150, 25, 5)])
        # Wait past Turn 1's delayed resolution while Turn 2 is still running
        await asyncio.sleep(0.25)
        assert drv.busy is True
        assert IDLE_STATUS not in events, events
        assert _error_events(events) == []

        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await _wait_idle(events)

    _run_background(agy_bg_env, cfg, run)

    totals = _usage_only_totals(agy_jsonl(env.state, cfg.session_id))
    assert totals == {"input": 700, "output": 130, "cache_read": 50}, totals


# ---- D7: Autonomous wakeup when a background task completes or a recurring cron fires while parked


def test_d7_lone_tool_call_update_completed_no_duplicate_and_does_not_unpark(agy_bg_env):
    """D7: while parked, tool_call_update(completed|failed) for an already-closed call emits no duplicate
    tool_result and alone does NOT unpark the session."""
    env, _ = agy_bg_env
    cfg = env.config()
    timer_blob = _pb_task_details(task_id="bg-lone", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        await drv.send("park tool [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(db, _park_rows(timer_blob))
        await _wait_idle(events)
        events.clear()

        # Emit lone tool_call_update(completed) and tool_call_update(failed) for the already-closed call
        await asyncio.to_thread(
            acp_op,
            env,
            acp_sid,
            {
                "op": "emit",
                "notifications": [
                    {"sessionUpdate": "tool_call_update", "toolCallId": "tc-park-bg", "status": "completed", "rawOutput": "done\n"},
                    {"sessionUpdate": "tool_call_update", "toolCallId": "tc-park-bg", "status": "failed", "rawOutput": "err\n"},
                ],
            },
        )
        await asyncio.sleep(0.22)
        assert drv.busy is False, events
        assert not any(e.get("type") == "status" and e.get("busy") for e in events), events
        assert not any(e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_result" for e in events), events

    _run_background(agy_bg_env, cfg, run)

    assert len(_tool_result_records(agy_jsonl(env.state, cfg.session_id))) == 1


def test_d7_autonomous_wakeup_one_shot_completion_and_usage_reconciliation(agy_bg_env):
    """D7: autonomous wakeup via agent_message_chunk unparks to busy/model, streams follow-up reply, reconciles
    cumulative pre-park + post-wake step_tokens without double-counting, and refreshes background_tasks=[] and
    reload_work=0 BEFORE emitting status: idle."""
    env, _ = agy_bg_env
    cfg = env.config()
    timer_blob = _pb_task_details(task_id="bg-oneshot", description="Timer: 10s, Prompt: ping", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        await drv.send("oneshot [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _add_usage(env, acp_sid, 1, [(100, 20, 5)])
        _set_agy_steps(db, _park_rows(timer_blob))
        await _wait_idle(events)
        events.clear()

        # Autonomous wakeup via agent_message_chunk
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [_chunk("Timer fired! ")]})
        await _await(lambda: {"type": "status", "busy": True, "phase": "model"} in events, timeout=5.0)
        assert drv.busy is True

        # Post-wake usage step + finish parked RPC with DB marked DONE
        await _add_usage(env, acp_sid, 2, [(150, 30, 10)])
        await asyncio.to_thread(
            acp_op,
            env,
            acp_sid,
            {
                "op": "finish_parked",
                "text": "All green.",
                "clear_db": True,
                "usage": {"inputTokens": 250, "outputTokens": 50, "cachedReadTokens": 15, "totalTokens": 315},
            },
        )
        await _wait_idle(events)

    events = _run_background(agy_bg_env, cfg, run)

    # background_tasks: [] and reload_work: 0 emitted BEFORE final idle
    idle_pos = len(events) - 1
    bg_empty_pos = next(i for i, e in enumerate(events) if e == {"type": "background_tasks", "tasks": []})
    rw_zero_pos = next(i for i, e in enumerate(events) if e == {"type": "reload_work", "count": 0})
    assert bg_empty_pos < rw_zero_pos < idle_pos, events

    # Follow-up text persisted and cumulative tokens not double-counted
    reader, _ = _chat_and_turn(agy_jsonl(env.state, cfg.session_id))
    asst_texts = [it["text"] for it in reader.items if it.get("kind") == "assistant"]
    assert any("Timer fired! All green." in t for t in asst_texts), asst_texts
    assert _usage_only_totals(agy_jsonl(env.state, cfg.session_id)) == {"input": 250, "output": 50, "cache_read": 15}


@pytest.mark.parametrize("trigger", ["new_tool_call", "permission_request", "db_active_non_bg"])
def test_d7_wakeup_triggers_new_tool_call_permission_and_db_active_non_bg(agy_bg_env, trigger):
    """D7: while parked, a new tool_call, a session/request_permission, or DB active_non_bg > 0 each unpark
    the driver to busy and finish cleanly."""
    env, _ = agy_bg_env
    cfg = env.config()
    timer_blob = _pb_task_details(task_id=f"bg-{trigger}", description="Timer: 1m, Prompt: wake", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        await drv.send("park [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(db, _park_rows(timer_blob))
        await _wait_idle(events)
        events.clear()

        if trigger == "new_tool_call":
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-wake-new",
                            "name": "run_command",
                            "title": "Bash",
                            "kind": "execute",
                            "status": "in_progress",
                            "rawInput": {"command": "echo woke"},
                        }
                    ],
                },
            )
            await _await(lambda: {"type": "status", "busy": True, "phase": "tool"} in events, timeout=5.0)
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "finish_parked",
                    "notifications": [
                        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-wake-new", "status": "completed", "rawOutput": "woke\n"}
                    ],
                    "text": "tool wakeup done",
                    "clear_db": True,
                },
            )
        elif trigger == "permission_request":
            await _request_permission(env, acp_sid, "tc-wake-perm")
            await _await(lambda: drv.busy is True and len(drv.open_questions()) == 1, timeout=5.0)
            await drv.answer("tc-wake-perm", {"0": "Allow"})
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "text": "perm wakeup done", "clear_db": True})
        elif trigger == "db_active_non_bg":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_RUNNING, timer_blob),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    (4, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None),
                ],
            )
            await _await(lambda: {"type": "status", "busy": True, "phase": "model"} in events, timeout=5.0)
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "text": "db wakeup done", "clear_db": True})

        await _wait_idle(events)
        assert drv.background_tasks() == []
        assert _error_events(events) == []

    _run_background(agy_bg_env, cfg, run)


def test_d7_recurring_cron_reparks_across_ticks_and_silent_end_turn(agy_bg_env):
    """D7: recurring non-daemon cron wakes on each tick and re-parks cleanly when the new PLANNER_RESPONSE finishes;
    silent end_turn completion while parked refreshes background_tasks=[] and stays idle with no error."""
    env, _ = agy_bg_env
    cfg = env.config()
    cron_blob = _pb_task_details(
        task_id="cron-recur", description="Cron: */5 * * * *, Prompt: check status", is_daemon=False, summary="cron (every 5 minutes)"
    )

    async def run(drv, acp_sid, db, events):
        # Initial park
        await drv.send("start cron [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(db, _park_rows(cron_blob))
        await _wait_idle(events)

        # Each new planner response parks the same recurring task again.
        rows = _park_rows(cron_blob)
        for tick in (1, 2):
            events.clear()
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [_chunk(f"tick {tick} ok")]})
            await _await(lambda: drv.busy is True, timeout=5.0)
            rows.append((3 + tick, STEP_PLANNER_RESPONSE, STATUS_DONE, None))
            _set_agy_steps(db, rows)
            await _wait_idle(events)
            assert [t["id"] for t in drv.background_tasks()] == ["cron-recur"]

        # Silent end_turn while parked (no chunks emitted)
        events.clear()
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "clear_db": True})
        await _await(lambda: drv.background_tasks() == [] and drv.reload_work() == 0, timeout=5.0)
        assert drv.busy is False
        assert _error_events(events) == []

    _run_background(agy_bg_env, cfg, run)

    reader, _ = _chat_and_turn(agy_jsonl(env.state, cfg.session_id))
    asst_texts = [it["text"] for it in reader.items if it.get("kind") == "assistant"]
    assert "tick 1 ok" in asst_texts and "tick 2 ok" in asst_texts, asst_texts


# ---- D8: interrupt(), stop(), resume(), unexpected exit, switch-agent/safe-clear, AcpDelegateClient


def test_d8_interrupt_while_parked_idle_daemon_and_supersede_race(agy_bg_env):
    """D8: interrupt() while parked sends session/cancel with no error on 'cancelled'; idle with daemon-only does
    NOT send session/cancel; superseding an interrupted parked RPC before cancel resolves keeps new turn
    interrupted=False while suppressing the old RPC's cancelled error."""
    env, _ = agy_bg_env
    cfg = env.config()
    timer_blob = _pb_task_details(task_id="bg-int", description="Timer: 10m, Prompt: wait", is_daemon=False)
    daemon_blob = _pb_task_details(task_id="bg-daemon-only", description="Cron: */5 * * * *, Prompt: d", is_daemon=True)

    async def run(drv, acp_sid, db, events):
        # Part 1: interrupt() while parked -> sends session/cancel, no error on cancelled, clears bg when step ends
        acp_config(env, park_cancel_clear_db=True)
        await drv.send("parked to cancel [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(db, _park_rows(timer_blob))
        await _wait_idle(events)
        events.clear()

        await drv.interrupt()
        await _await(lambda: len(acp_requests(env, acp_sid, "session/cancel")) == 1, timeout=5.0)
        await _await(lambda: drv.background_tasks() == [], timeout=5.0)
        assert drv.busy is False
        assert _error_events(events) == []

        # Part 2: idle with daemon-only bg task -> interrupt() must NOT send session/cancel
        _set_agy_steps(db, [(4, STEP_GENERIC, STATUS_RUNNING, daemon_blob)])
        await _await(lambda: [t["id"] for t in drv.background_tasks()] == ["bg-daemon-only"])
        cancels_before = len(acp_requests(env, acp_sid, "session/cancel"))
        await drv.interrupt()
        await asyncio.sleep(0.15)
        assert len(acp_requests(env, acp_sid, "session/cancel")) == cancels_before

        # Part 3: supersede race — interrupt parked RPC while cancel reply is held, immediately send new prompt
        acp_config(env, park_cancel_hold=True)
        events.clear()
        await drv.send("park race [park_bg]", [])
        await _wait_prompt(env, acp_sid, 2)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(
            db,
            [
                (5, STEP_USER_INPUT, STATUS_DONE, None),
                (6, STEP_GENERIC, STATUS_RUNNING, timer_blob),
                (7, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
            ],
        )
        await _wait_idle(events)
        events.clear()

        # Interrupt parked Turn 2 (fake holds cancel response until finish_parked(superseded=True))
        await drv.interrupt()
        await _await(lambda: len(acp_requests(env, acp_sid, "session/cancel")) == cancels_before + 1)

        # Immediately send Turn 3 BEFORE Turn 2's cancel response arrives
        await drv.send("turn 3 after interrupt [hold]", [])
        await _wait_prompt(env, acp_sid, 3)
        await _await(lambda: any(e.get("type") == "delta" and "turn 3 after interrupt" in e.get("text", "") for e in events))

        # Release Turn 2's cancelled reply while Turn 3 is active -> no error, no premature idle
        res_sup = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "superseded": True})
        assert res_sup.get("ok") is True, res_sup
        await asyncio.sleep(0.12)
        assert drv.busy is True
        assert _error_events(events) == []
        assert IDLE_STATUS not in events

        # Now release Turn 3 -> completes normally with interrupted=False
        _set_agy_steps(db, [(6, STEP_GENERIC, STATUS_DONE, timer_blob)])
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await _wait_idle(events)
        assert _error_events(events) == []

    _run_background(agy_bg_env, cfg, run)


def test_d8_stop_resume_and_unexpected_exit_while_parked_no_unretrieved_futures(agy_bg_env):
    """D8: stop() while parked sends session/close, clears bg before reload_work=0, no error; resume() while parked
    restarts cleanly with empty bg; unexpected exit while parked with superseded RPC pending emits bg=[] before
    reload_work=0, exactly one ended=True error, idle, and zero unretrieved-Future warnings."""
    env, agy_home = agy_bg_env
    timer_blob = _pb_task_details(task_id="bg-life", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def park(drv, acp_sid, events, text):
        """Park the first turn before exercising a lifecycle action."""
        await _await(lambda: IDLE_STATUS in events)
        events.clear()
        await drv.send(text, [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))
        _set_agy_steps(
            _conv_db_path(agy_home, acp_sid), [(1, STEP_GENERIC, STATUS_RUNNING, timer_blob), (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None)]
        )
        await _wait_idle(events)

    async def run():
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict] = []
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
        try:
            # 1. stop() while parked
            ev1: list[dict] = []
            cfg1 = env.config()
            drv1 = AntigravityDriver(ev1.append)
            await drv1.start(cfg1)
            acp1 = acp_sid_of(env, cfg1.session_id)
            await park(drv1, acp1, ev1, "stop parked [park_bg]")
            ev1.clear()

            await drv1.stop()
            assert len(acp_requests(env, acp1, "session/close")) == 1
            assert _error_events(ev1) == []
            assert drv1.background_tasks() == []
            bg_i = next(i for i, e in enumerate(ev1) if e == {"type": "background_tasks", "tasks": []})
            rw_i = next(i for i, e in enumerate(ev1) if e == {"type": "reload_work", "count": 0})
            assert bg_i < rw_i, ev1
            assert ev1[-1] == IDLE_STATUS or not drv1.busy

            # 2. resume() while parked
            ev2: list[dict] = []
            cfg2 = env.config()
            drv2 = AntigravityDriver(ev2.append)
            await drv2.start(cfg2)
            try:
                acp2 = acp_sid_of(env, cfg2.session_id)
                await park(drv2, acp2, ev2, "resume parked [park_bg]")
                acp_config(env, park_cancel_clear_db=True)
                await drv2.resume(cfg2.session_id)
                assert drv2.background_tasks() == []
                assert acp_starts(env, cfg2.session_id) == ["new", "resume"]
                ev2.clear()
                await drv2.send("after resume", [])
                await _await(lambda: ev2[-1:] == [IDLE_STATUS], timeout=5.0)
                assert _error_events(ev2) == []
            finally:
                await drv2.stop()

            # 3. Unexpected exit while parked AND with a held superseded RPC pending
            acp_config(env, park_hold_superseded=True)
            ev3: list[dict] = []
            cfg3 = env.config()
            drv3 = AntigravityDriver(ev3.append)
            await drv3.start(cfg3)
            try:
                acp3 = acp_sid_of(env, cfg3.session_id)
                db3 = _conv_db_path(agy_home, acp3)
                await park(drv3, acp3, ev3, "exit t1 [park_bg]")

                # Turn 2 supersedes Turn 1 (Turn 1 stays held in _superseded_rpcs) and Turn 2 also parks
                await drv3.send("exit t2 [park_bg]", [])
                await _await(lambda: len(acp_requests(env, acp3, "session/prompt")) == 2)
                await _await(lambda: any(e.get("type") == "delta" and "exit t2" in e.get("text", "") for e in ev3))
                _set_agy_steps(
                    db3,
                    [
                        (1, STEP_GENERIC, STATUS_RUNNING, timer_blob),
                        (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                await _await(lambda: ev3[-1:] == [IDLE_STATUS], timeout=5.0)
                ev3.clear()

                # Crash subprocess unexpectedly
                await asyncio.to_thread(acp_op, env, acp3, {"op": "exit", "code": 1})
                await _await(lambda: any(e.get("type") == "error" and e.get("ended") for e in ev3), timeout=5.0)
                await asyncio.sleep(0.1)
                errs = _error_events(ev3)
                assert len(errs) == 1 and errs[0].get("ended") is True, errs
                assert drv3.background_tasks() == []
                bg_pos = next(i for i, e in enumerate(ev3) if e == {"type": "background_tasks", "tasks": []})
                rw_pos = next(i for i, e in enumerate(ev3) if e == {"type": "reload_work", "count": 0})
                assert bg_pos < rw_pos, ev3
                assert drv3.busy is False and drv3.phase == "idle"
                assert not any(e.get("type") == "status" and e.get("busy") for e in ev3), ev3
            finally:
                await drv3.stop()

            gc.collect()
            await asyncio.sleep(0.05)
            assert loop_exceptions == [], loop_exceptions
        finally:
            loop.set_exception_handler(prev_handler)

    asyncio.run(run())


@needs_screen
def test_d8_switch_agent_and_safe_clear_from_and_to_parked_agy(sdk, monkeypatch):
    """D8: switch-agent and safe-clear from a parked Antigravity session preserve the flushed assistant reply and
    succeed cleanly; switch-agent TO Antigravity whose opening handoff turn parks still satisfies wait_startup_input."""
    agy_home = sdk.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    SWITCH_DRIVERS["antigravity"].install(sdk)
    SWITCH_DRIVERS["codex"].install(sdk)
    start(sdk, FLOTILLA_AGY_HOME=str(agy_home), FLOTILLA_AGY_DB_POLL_SECONDS="0.15", FLOTILLA_AGY_PARK_SETTLE_SECONDS="0.15")

    timer_blob_hex = _pb_task_details(
        task_id="switch/task-1", description="Timer: 10m, Prompt: check", is_daemon=False, summary="10m timer"
    ).hex()
    auto_db_rows = [
        [1, STEP_USER_INPUT, STATUS_DONE, None],
        [2, STEP_GENERIC, STATUS_RUNNING, timer_blob_hex],
        [3, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
    ]

    # Part 1: switch-agent FROM a parked Antigravity session -> Codex
    acp_config(sdk, park_text="Parked reply before switch", park_auto_db=auto_db_rows)
    n1, sid1 = sdk_new(sdk, "--driver", "antigravity")
    assert post(sdk, f"/api/sessions/{n1}/send", {"text": "arm timer [park_bg]"})[0] == 200
    assert wait_for(
        lambda: (
            sdk.board()["sessions"][n1]["status"] == "idle"
            and len(sdk.board()["sessions"][n1]["background_tasks"]) == 1
            and any(
                "Parked reply before switch" in str(it.get("text") or "")
                for it in sdk.get_json(f"/api/sessions/{n1}/chat")["items"]
            )
        ),
        timeout=15,
        interval=0.1,
    ), sdk.board()["sessions"][n1]

    status_sw1, body_sw1 = post(
        sdk,
        f"/api/sessions/{n1}/switch-agent",
        {"driver": "codex", "model": "gpt-5.2-codex", "effort": "high", "prompt": "continue on codex"},
        timeout=120,
    )
    assert status_sw1 == 200, body_sw1
    after1 = sdk.wait_session(n1, {"driver": "codex", "running": True}, timeout=20)
    codex_received = wait_for(lambda: SWITCH_DRIVERS["codex"].received(sdk, after1["session_id"]), timeout=20)
    assert codex_received
    opening_text = "".join(switch_parts(codex_received[0])[0])
    assert "Parked reply before switch" in opening_text, opening_text

    # Part 2: switch-agent TO Antigravity whose opening handoff turn parks immediately
    (sdk.out / "codex" / "compact-handoff.txt").write_text("Codex handoff notes for agy.")
    acp_config(sdk, park_prompt_seqs=[1], park_text="Handoff parked on timer", park_auto_db=auto_db_rows)
    status_sw2, body_sw2 = post(
        sdk, f"/api/sessions/{n1}/switch-agent", {"driver": "antigravity", "model": "gemini-2.5-pro", "prompt": "take over"}, timeout=120
    )
    assert status_sw2 == 200, body_sw2
    after2 = sdk.wait_session(n1, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    assert after2["status"] == "idle"
    assert wait_for(
        lambda: (
            sdk.board()["sessions"][n1]["status"] == "idle"
            and len(sdk.board()["sessions"][n1]["background_tasks"]) == 1
            and any(
                "Handoff parked on timer" in str(it.get("text") or "")
                for it in sdk.get_json(f"/api/sessions/{n1}/chat")["items"]
            )
        ),
        timeout=15,
        interval=0.1,
    ), sdk.board()["sessions"][n1]

    # Part 3: safe-clear FROM that parked Antigravity session
    fid = after2["id"]
    acp_config(sdk)
    status_cl, body_cl = safe_clear_api(sdk, n1)
    assert status_cl == 200, body_cl
    after3 = sdk.wait_session(n1, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    assert after3["session_id"] != after2["session_id"]
    ver = body_cl["snapshot"]
    snaps = list((sdk.state / "snapshots" / fid).glob(f"{ver}-*"))
    assert len(snaps) == 1, (ver, snaps)
    snap_jsonl = snaps[0] / f"{after2['session_id']}.jsonl"
    assert snap_jsonl.exists() and "Handoff parked on timer" in snap_jsonl.read_text(), snap_jsonl


def test_d8_acp_delegate_client_does_not_park_waits_for_background_steps(agy_bg_env):
    """D8: AcpDelegateClient is untouched — delegate runs still wait for their background steps via
    _wait_for_async_work and do not park."""
    env, agy_home = agy_bg_env
    sids: list[str] = []
    client, _, _ = _make_delegate_client(env, acp_sid_out=sids)
    timer_blob = _pb_task_details(task_id="del/bg-1", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def run():
        task = asyncio.create_task(client.run_turn("delegate bg [hold]", 15.0))
        await _await(lambda: len(sids) == 1, timeout=5.0)
        acp_sid = sids[0]
        await _wait_prompt(env, acp_sid, 1)

        db = _conv_db_path(agy_home, acp_sid)
        _set_agy_steps(db, _park_rows(timer_blob))
        # Release the prompt RPC: delegate must STILL wait in _wait_for_async_work for step 2 to finish
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await asyncio.sleep(0.25)
        assert not task.done(), "AcpDelegateClient must wait for background step instead of parking/returning early"

        # Mark step 2 DONE -> run_turn completes
        _set_agy_steps(
            db,
            [
                (1, STEP_USER_INPUT, STATUS_DONE, None),
                (2, STEP_GENERIC, STATUS_DONE, timer_blob),
                (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
            ],
        )
        res = await asyncio.wait_for(task, timeout=5.0)
        assert res["status"] == "done", res

    asyncio.run(run())


# ---- D9: OOB wakeups with active background tasks


def test_d9_oob_wakeup_fires_with_daemon_and_non_daemon_bg_and_legacy_fallback(agy_bg_env):
    """D9: with task_details column, active_non_bg==0, and active daemon (idle) or non-daemon (parked) bg task,
    _db_watch_loop still fires OOB wakeups (superseding parked RPC without session/cancel); legacy DB without
    task_details preserves existing _is_finished_sig gating."""
    env, agy_home = agy_bg_env
    daemon_blob = _pb_task_details(task_id="oob-daemon", description="Cron: */10 * * * *, Prompt: d", is_daemon=True)
    timer_blob = _pb_task_details(task_id="oob-timer", description="Timer: 10m, Prompt: t", is_daemon=False)

    async def run():
        # Case 1: idle with active daemon bg task -> HIGH OOB message wakes session
        ev1: list[dict] = []
        cfg1 = env.config()
        drv1 = AntigravityDriver(ev1.append)
        await drv1.start(cfg1)
        try:
            acp1 = acp_sid_of(env, cfg1.session_id)
            msg_dir1, undel_dir1, _, _ = _brain_dirs(agy_home, acp1)
            db1 = _conv_db_path(agy_home, acp1)
            await _await(lambda: IDLE_STATUS in ev1)

            _set_agy_steps(db1, _park_rows(daemon_blob))
            await _await(lambda: [t["id"] for t in drv1.background_tasks()] == ["oob-daemon"])

            _write_message(msg_dir1, undel_dir1, "oob-m1", priority="MESSAGE_PRIORITY_HIGH", content="Cron ping")
            await _await(lambda: len(acp_requests(env, acp1, "session/prompt")) == 1, timeout=3.0)
            p1 = acp_requests(env, acp1, "session/prompt")[0]["params"]["prompt"]
            assert p1 == [{"type": "text", "text": OOB_WAKE_PROMPT}]
        finally:
            await drv1.stop()

        # Case 2: parked with active non-daemon bg task -> HIGH OOB message AND finished OOB subagent wake by
        # superseding parked RPC without sending session/cancel
        ev2: list[dict] = []
        cfg2 = env.config()
        drv2 = AntigravityDriver(ev2.append)
        await drv2.start(cfg2)
        try:
            acp2 = acp_sid_of(env, cfg2.session_id)
            msg_dir2, undel_dir2, sub_dir2, _ = _brain_dirs(agy_home, acp2)
            db2 = _conv_db_path(agy_home, acp2)
            await _await(lambda: IDLE_STATUS in ev2)
            ev2.clear()

            # Start an OOB subagent before parking
            _write_subagent(sub_dir2, "sub-oob", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-oob"), [(1, STATUS_RUNNING)])

            await drv2.send("park before oob [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp2, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in ev2))
            _set_agy_steps(db2, _park_rows(timer_blob))
            await _await(lambda: ev2[-1:] == [IDLE_STATUS], timeout=5.0)

            # Drop HIGH OOB message while parked -> wakes immediately via superseding session/prompt #2
            _write_message(msg_dir2, undel_dir2, "oob-m2", priority="MESSAGE_PRIORITY_HIGH", content="Alert!")
            await _await(lambda: len(acp_requests(env, acp2, "session/prompt")) == 2, timeout=3.0)
            p2 = acp_requests(env, acp2, "session/prompt")[1]["params"]["prompt"]
            assert p2 == [{"type": "text", "text": OOB_WAKE_PROMPT}]
            assert acp_requests(env, acp2, "session/cancel") == []

            # Finish OOB subagent while still holding timer -> SUBAGENT_WAKE_PROMPT fires
            _set_db_steps(_conv_db_path(agy_home, "sub-oob"), [(1, STATUS_DONE)])
            await _await(lambda: len(acp_requests(env, acp2, "session/prompt")) == 3, timeout=3.0)
            p3 = acp_requests(env, acp2, "session/prompt")[2]["params"]["prompt"]
            assert p3 == [{"type": "text", "text": SUBAGENT_WAKE_PROMPT}]
            assert acp_requests(env, acp2, "session/cancel") == []
        finally:
            await drv2.stop()

        # Case 3: legacy DB without task_details column preserves existing _is_finished_sig gating
        ev3: list[dict] = []
        cfg3 = env.config()
        drv3 = AntigravityDriver(ev3.append)
        await drv3.start(cfg3)
        try:
            acp3 = acp_sid_of(env, cfg3.session_id)
            msg_dir3, undel_dir3, _, _ = _brain_dirs(agy_home, acp3)
            db3 = _conv_db_path(agy_home, acp3)
            await _await(lambda: IDLE_STATUS in ev3)

            _set_db_steps(db3, [(1, STATUS_RUNNING)])
            _write_message(msg_dir3, undel_dir3, "oob-m3", priority="MESSAGE_PRIORITY_HIGH", content="Wait legacy")
            await asyncio.sleep(0.22)
            assert acp_requests(env, acp3, "session/prompt") == [], "legacy DB with status=2 must block OOB wakeup"

            _set_db_steps(db3, [(1, STATUS_DONE)])
            await _await(lambda: len(acp_requests(env, acp3, "session/prompt")) == 1, timeout=3.0)
            assert acp_requests(env, acp3, "session/prompt")[0]["params"]["prompt"] == [{"type": "text", "text": OOB_WAKE_PROMPT}]
        finally:
            await drv3.stop()

    asyncio.run(run())


# ---- D10: Frontend timer formatting and end-to-end board / Doing / Live / Starred


@needs_node
def test_d10_frontend_activity_parts_timer_cron_shell_and_multi():
    """D10: activityParts formats timer (with/without waits_for, command==waits_for, empty command), cron
    (with/without distinct command), shell, and 2+ background tasks with exact wording and elapsed time."""
    script = (
        f"const ACTIVITY_TS = {json.dumps(str(SESSIONS_DIR / 'activity.ts'))};\n"
        + NODE_PREAMBLE
        + r"""
const { activityParts } = loadModule(ACTIVITY_TS);

const since = "2026-12-13T10:00:00.000Z";
const now = Date.parse("2026-12-13T10:00:42.000Z");
const idle = { kind: "idle", tool: null, input: null, since, phase: "idle" };

const res = {
  timerFull: activityParts(idle, now, [
    { id: "t1", kind: "timer", command: "check build", waits_for: "10m", started_at: since },
  ]),
  timerSameCmd: activityParts(idle, now, [
    { id: "t2", kind: "timer", command: "10m", waits_for: "10m", started_at: since },
  ]),
  timerEmptyCmd: activityParts(idle, now, [
    { id: "t3", kind: "timer", command: "", waits_for: "10m", started_at: since },
  ]),
  timerNoWaits: activityParts(idle, now, [
    { id: "t4", kind: "timer", command: "check build", waits_for: null, started_at: since },
  ]),
  cronFull: activityParts(idle, now, [
    { id: "c1", kind: "cron", command: "ping", waits_for: "*/15 * * * *", started_at: since },
  ]),
  cronSameCmd: activityParts(idle, now, [
    { id: "c2", kind: "cron", command: "*/15 * * * *", waits_for: "*/15 * * * *", started_at: since },
  ]),
  cronEmptyCmd: activityParts(idle, now, [
    { id: "c3", kind: "cron", command: "", waits_for: "*/15 * * * *", started_at: since },
  ]),
  shellTask: activityParts(idle, now, [
    { id: "s1", kind: "shell", command: "sleep 10", waits_for: "Sleep test", started_at: since },
  ]),
  multi2: activityParts(idle, now, [
    { id: "t1", kind: "timer", command: "check build", waits_for: "10m", started_at: since },
    { id: "c1", kind: "cron", command: "ping", waits_for: "*/15 * * * *", started_at: since },
  ]),
  multi3: activityParts(idle, now, [
    { id: "t1", kind: "timer", command: "a", waits_for: "5m", started_at: since },
    { id: "t2", kind: "timer", command: "b", waits_for: "10m", started_at: since },
    { id: "s1", kind: "shell", command: "sleep 10", waits_for: null, started_at: since },
  ]),
};

console.log(JSON.stringify(res));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got["timerFull"] == {"words": "timer 10m: check build", "time": "42 s"}, got
    assert got["timerSameCmd"] == {"words": "timer 10m", "time": "42 s"}, got
    assert got["timerEmptyCmd"] == {"words": "timer 10m", "time": "42 s"}, got
    assert got["timerNoWaits"] == {"words": "timer: check build", "time": "42 s"}, got
    assert got["cronFull"] == {"words": "cron */15 * * * *: ping", "time": "42 s"}, got
    assert got["cronSameCmd"] == {"words": "cron */15 * * * *", "time": "42 s"}, got
    assert got["cronEmptyCmd"] == {"words": "cron */15 * * * *", "time": "42 s"}, got
    assert got["shellTask"] == {"words": "shell: sleep 10", "time": "42 s"}, got
    assert got["multi2"] == {"words": "waiting on 2 background tasks", "time": "42 s"}, got
    assert got["multi3"] == {"words": "waiting on 3 background tasks", "time": "42 s"}, got


@needs_screen
def test_d10_e2e_serve_board_doing_starred_live_chat_and_send_while_parked(sdk, monkeypatch):
    """D10: end-to-end through flotilla serve, a parked Antigravity session reports status=='idle',
    activity['phase']=='idle', and matching background_tasks on /api/board, /doing, /starred, and /live;
    flushed assistant text appears in /chat with no open tools; POST /send delivers immediately instead of
    getting stuck in waiting_behind."""
    agy_home = sdk.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    install_acp_fake(sdk)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    start(sdk, FLOTILLA_AGY_HOME=str(agy_home), FLOTILLA_AGY_DB_POLL_SECONDS="0.1", FLOTILLA_AGY_PARK_SETTLE_SECONDS="0.05")

    timer_blob = _pb_task_details(
        task_id="e2e/task-42",
        description="Timer: 10m, Prompt: check build",
        is_daemon=False,
        summary="10m timer",
        timestamp_secs=1797182827,
        timestamp_nanos=71888477,
    )
    expected_task = {
        "id": "e2e/task-42",
        "kind": "timer",
        "command": "check build",
        "waits_for": "10m",
        "started_at": "2026-12-13T17:27:07.071Z",
    }
    acp_config(
        sdk,
        park_text="Timer armed on e2e board.",
        park_auto_db=[
            [1, STEP_USER_INPUT, STATUS_DONE, None],
            [2, STEP_GENERIC, STATUS_RUNNING, timer_blob.hex()],
            [3, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
        ],
    )

    n, sid = sdk_new(sdk, "--driver", "antigravity")
    acp_sid = acp_sid_of(sdk, sid)
    live = Live(sdk, n)
    try:
        assert live.resp.status == 200
        status_send, body_send = post(sdk, f"/api/sessions/{n}/send", {"text": "arm timer [park_bg]"})
        assert status_send == 200, body_send

        # Wait until parked: idle + 1 background task + flushed reply in chat
        def parked_on_board() -> bool:
            s = sdk.board()["sessions"].get(n) or {}
            return (
                s.get("status") == "idle"
                and (s.get("activity") or {}).get("phase") == "idle"
                and s.get("background_tasks") == [expected_task]
            )

        assert wait_for(parked_on_board, timeout=15, interval=0.1), sdk.board()["sessions"][n]

        # 1. GET /api/board
        board_sess = sdk.board()["sessions"][n]
        assert board_sess["status"] == "idle"
        assert board_sess["activity"]["phase"] == "idle"
        assert board_sess["background_tasks"] == [expected_task]

        # 2. GET /api/sessions/<name>/doing
        doing_res = sdk.get_json(f"/api/sessions/{n}/doing")
        assert doing_res["activity"]["phase"] == "idle", doing_res
        assert doing_res["background_tasks"] == [expected_task], doing_res

        # 3. GET /api/starred
        starred_res = sdk.get_json("/api/starred")
        card = cards_by_name(starred_res)[n]
        assert card["status"] == "idle", card
        assert card["background_tasks"] == [expected_task], card

        # 4. GET /api/sessions/<name>/live received background_tasks event
        assert wait_for(
            lambda: any(
                isinstance(d, dict) and d.get("type") == "background_tasks" and d.get("tasks") == [expected_task] for d in live.data()
            ),
            timeout=10,
            interval=0.1,
        ), live.data()

        # 5. GET /api/sessions/<name>/chat has flushed assistant text and no open tools
        chat_res = sdk.get_json(f"/api/sessions/{n}/chat")
        items = chat_res["items"]
        assert any(it.get("kind") == "assistant" and "Timer armed on e2e board." in it.get("text", "") for it in items), items
        tool_items = [it for it in items if it.get("kind") == "tool"]
        assert tool_items and all(it.get("result") is not None and it.get("error") is False for it in tool_items), tool_items

        # 6. POST /api/sessions/<name>/send delivers immediately (NOT stuck in waiting_behind)
        st2, b2 = post(sdk, f"/api/sessions/{n}/send", {"text": "follow up while parked"})
        assert st2 == 200, b2
        assert wait_for(
            lambda: any(
                it.get("kind") == "assistant" and "ack: follow up while parked" in it.get("text", "")
                for it in sdk.get_json(f"/api/sessions/{n}/chat")["items"]
            ),
            timeout=15,
            interval=0.1,
        ), sdk.get_json(f"/api/sessions/{n}/chat")["items"]
        q_body = sdk.get_json(f"/api/sessions/{n}/queue")
        assert waiting_behind(q_body, b2["id"]) is None, q_body
        assert acp_requests(sdk, acp_sid, "session/cancel") == []
    finally:
        live.close()


# ---- D11: Property tests (Hypothesis): protobuf task_details parser


@given(blob=st.binary(max_size=512), step_idx=st.integers(0, 100_000))
def test_d11_property_parse_agy_task_details_arbitrary_bytes(blob, step_idx):
    """D11: parse_agy_task_details never raises on arbitrary bytes and always returns a valid (task, is_daemon)
    matching the exact schema."""
    task, is_daemon = parse_agy_task_details(blob, step_idx, FALLBACK_TS)
    assert isinstance(task, dict)
    assert set(task) == {"id", "kind", "command", "waits_for", "started_at"}
    assert isinstance(task["id"], str) and len(task["id"]) > 0
    assert task["kind"] in {"cron", "timer", "shell"}
    assert isinstance(task["command"], str)
    assert task["waits_for"] is None or isinstance(task["waits_for"], str)
    assert isinstance(task["started_at"], str) and TS_RE.match(task["started_at"]), task["started_at"]
    assert isinstance(is_daemon, bool)


_SAFE_TEXT = (
    st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), min_size=1, max_size=40)
    .map(str.strip)
    .filter(lambda s: len(s) > 0 and ", Prompt:" not in s)
)

_UNKNOWN_FIELD_STRATEGY = st.lists(
    st.one_of(
        st.tuples(st.just(0), st.sampled_from([2, 3, 5, 9, 10, 15, 20]), st.integers(0, (1 << 63) - 1)),
        st.tuples(st.just(1), st.sampled_from([2, 3, 5, 9, 11, 16]), st.integers(0, (1 << 64) - 1)),
        st.tuples(st.just(2), st.sampled_from([2, 3, 5, 9, 12, 17]), st.binary(max_size=24)),
        st.tuples(st.just(5), st.sampled_from([2, 3, 5, 9, 13, 18]), st.integers(0, (1 << 32) - 1)),
    ),
    max_size=6,
)


@given(
    task_id=_SAFE_TEXT,
    kind=st.sampled_from(["cron", "timer", "shell"]),
    spec_part=_SAFE_TEXT.filter(lambda s: not s.startswith(("Cron:", "Timer:"))),
    prompt_part=st.one_of(st.none(), _SAFE_TEXT),
    is_daemon=st.booleans(),
    summary=st.one_of(st.none(), _SAFE_TEXT),
    ts_secs=st.integers(0, 4_000_000_000),
    ts_nanos=st.one_of(st.none(), st.integers(0, 999_999_999)),
    unknowns=_UNKNOWN_FIELD_STRATEGY,
    step_idx=st.integers(0, 10_000),
)
def test_d11_property_parse_agy_task_details_valid_protobuf_roundtrip(
    task_id, kind, spec_part, prompt_part, is_daemon, summary, ts_secs, ts_nanos, unknowns, step_idx
):
    """D11: valid protobuf encodings with random task_id, Cron:/Timer:/shell description, is_daemon, summary,
    Timestamp seconds/nanos, and random unknown fields of wire types 0, 1, 2, 5 round-trip accurately."""
    if kind == "cron":
        desc = f"Cron: {spec_part}, Prompt: {prompt_part}" if prompt_part is not None else f"Cron: {spec_part}"
        expected_waits = spec_part
        expected_cmd = prompt_part if prompt_part is not None else spec_part
    elif kind == "timer":
        desc = f"Timer: {spec_part}, Prompt: {prompt_part}" if prompt_part is not None else f"Timer: {spec_part}"
        expected_waits = spec_part
        expected_cmd = prompt_part if prompt_part is not None else spec_part
    else:
        desc = spec_part
        expected_cmd = spec_part
        expected_waits = summary if (summary is not None and summary != spec_part) else None

    extra = bytearray()
    for wtype, fnum, val in unknowns:
        if wtype == 0:
            extra += _pb_varint(fnum, val)
        elif wtype == 1:
            extra += _pb_fixed64(fnum, val)
        elif wtype == 2:
            extra += _pb_bytes(fnum, val)
        elif wtype == 5:
            extra += _pb_fixed32(fnum, val)

    blob = _pb_task_details(
        task_id=task_id,
        description=desc,
        is_daemon=is_daemon,
        summary=summary,
        timestamp_secs=ts_secs,
        timestamp_nanos=ts_nanos,
        extra=bytes(extra),
    )

    got_task, got_daemon = parse_agy_task_details(blob, step_idx, FALLBACK_TS)
    assert got_daemon is is_daemon
    assert got_task == {
        "id": task_id,
        "kind": kind,
        "command": expected_cmd,
        "waits_for": expected_waits,
        "started_at": _iso_from_epoch(ts_secs, ts_nanos or 0),
    }


# ---- D12: Property tests (Hypothesis): reload_work conservation and tool-result / usage conservation


@given(transitions=st.lists(st.tuples(st.integers(0, 3), st.integers(0, 3), st.integers(0, 2)), min_size=1, max_size=25))
def test_d12_property_runner_link_reload_work_conservation(transitions):
    """D12: over arbitrary (O, B, D) transitions emitted in background_tasks-before-reload_work order through
    RunnerLink.take, link.reload_work == O + B + D after every single step (never double-counted, never negative)."""
    with tempfile.TemporaryDirectory(prefix="agbg-rw-") as td:
        root = Path(td)
        conv_id = "conv-prop"
        server, home = _make_server(root, _stale_events(name="w1", conv_id=conv_id, driver="antigravity"), prefix="rw-")
        try:

            async def run_seq():
                link = RunnerLink(server, conv_id)
                link.stop()
                link.take(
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
                    }
                )
                assert link.reload_work == 0

                prev_o, prev_b, prev_d = 0, 0, 0
                for step_i, (o_new, b_new, d_new) in enumerate(transitions):
                    if b_new != prev_b:
                        tasks = [
                            {"id": f"bg-{k}", "kind": "timer", "command": f"task {k}", "waits_for": "5m", "started_at": FALLBACK_TS}
                            for k in range(b_new)
                        ]
                        link.take({"type": "background_tasks", "tasks": tasks})
                        # Forced reload_work immediately after background_tasks (even when total unchanged)
                        link.take({"type": "reload_work", "count": o_new + b_new + d_new})
                    elif o_new != prev_o or d_new != prev_d:
                        link.take({"type": "reload_work", "count": o_new + b_new + d_new})

                    expected = o_new + b_new + d_new
                    assert link.reload_work >= 0, (step_i, link.reload_work)
                    assert link.reload_work == expected, (
                        f"step {step_i}: ({prev_o},{prev_b},{prev_d})->({o_new},{b_new},{d_new}) "
                        f"got reload_work={link.reload_work}, expected {expected}"
                    )
                    assert len(link.background_tasks) == b_new
                    prev_o, prev_b, prev_d = o_new, b_new, d_new

            asyncio.run(run_seq())
        finally:
            shutil.rmtree(home, ignore_errors=True)


_TOKEN_TRIPLE = st.tuples(st.integers(1, 500), st.integers(1, 200), st.integers(0, 150))


@given(
    pre_steps=st.lists(_TOKEN_TRIPLE, min_size=1, max_size=3),
    post_steps=st.lists(_TOKEN_TRIPLE, min_size=0, max_size=3),
    reported_delta=st.tuples(st.integers(-50, 200), st.integers(-20, 80), st.integers(-20, 60)),
)
def test_d12_property_single_turn_park_wakeup_end_tool_and_usage_conservation(pre_steps, post_steps, reported_delta):
    """D12: single-turn park -> wakeup -> end produces at most one tool_result per opened tool call and
    cumulative usageOnly tokens equal max(reported, sum_of_steps) on each dimension."""
    sum_in = sum(s[0] for s in pre_steps) + sum(s[0] for s in post_steps)
    sum_out = sum(s[1] for s in pre_steps) + sum(s[1] for s in post_steps)
    sum_cr = sum(s[2] for s in pre_steps) + sum(s[2] for s in post_steps)

    rep_in = max(0, sum_in + reported_delta[0])
    rep_out = max(0, sum_out + reported_delta[1])
    rep_cr = max(0, sum_cr + reported_delta[2])

    with tempfile.TemporaryDirectory(prefix="agbg-u1-") as td:
        root = Path(td)
        with pytest.MonkeyPatch.context() as mp:
            agy_bg_env = _background_env(root, mp, 0.03)
            env, _ = agy_bg_env

            cfg = env.config()
            timer_blob = _pb_task_details(task_id="prop-t1", description="Timer: 5m, Prompt: wait", is_daemon=False)

            async def run(drv, acp_sid, db, events):
                await drv.send("prop single [park_bg]", [])
                await _wait_prompt(env, acp_sid, 1)
                await _await(lambda: any(e.get("type") == "delta" for e in events))

                step_num = await _add_usage(env, acp_sid, 1, pre_steps)

                _set_agy_steps(db, _park_rows(timer_blob))
                await _wait_idle(events)
                events.clear()

                # Wake up with chunk + late tool_call_update(completed) for already-closed tool
                await asyncio.to_thread(
                    acp_op,
                    env,
                    acp_sid,
                    {
                        "op": "emit",
                        "notifications": [
                            {"sessionUpdate": "tool_call_update", "toolCallId": "tc-park-bg", "status": "completed", "rawOutput": "ok\n"},
                            _chunk("woke"),
                        ],
                    },
                )
                await _await(lambda: drv.busy is True, timeout=5.0)

                await _add_usage(env, acp_sid, step_num, post_steps)

                await asyncio.to_thread(
                    acp_op,
                    env,
                    acp_sid,
                    {
                        "op": "finish_parked",
                        "clear_db": True,
                        "usage": {
                            "inputTokens": rep_in,
                            "outputTokens": rep_out,
                            "cachedReadTokens": rep_cr,
                            "totalTokens": rep_in + rep_out + rep_cr,
                        },
                    },
                )
                await _wait_idle(events)

            _run_background(agy_bg_env, cfg, run)

            jsonl_path = agy_jsonl(env.state, cfg.session_id)
            tr_blocks = _tool_result_records(jsonl_path)
            ids = [b["tool_use_id"] for b in tr_blocks]
            assert len(ids) == len(set(ids)), f"duplicate tool_result records: {tr_blocks}"

            totals = _usage_only_totals(jsonl_path)
            assert totals == {"input": max(rep_in, sum_in), "output": max(rep_out, sum_out), "cache_read": max(rep_cr, sum_cr)}, (
                totals,
                (rep_in, rep_out, rep_cr),
                (sum_in, sum_out, sum_cr),
            )


@given(
    turn1_pre=st.lists(_TOKEN_TRIPLE, min_size=1, max_size=2),
    turn1_parked=st.lists(_TOKEN_TRIPLE, min_size=0, max_size=2),
    turn2_steps=st.lists(_TOKEN_TRIPLE, min_size=1, max_size=2),
    turn2_post=st.lists(_TOKEN_TRIPLE, min_size=0, max_size=2),
)
def test_d12_property_multi_turn_park_supersede_tool_and_usage_conservation(turn1_pre, turn1_parked, turn2_steps, turn2_post):
    """D12: multi-turn park -> supersede with reported_i == sum(all_steps_of_turn_i) split across pre-park,
    while-parked, and post-supersede transcript reads yields at most one tool_result per call and cumulative
    usageOnly tokens equal to sum(all_steps) with zero double-counting."""
    t1_all = turn1_pre + turn1_parked
    t2_all = turn2_steps + turn2_post
    t1_sum = (sum(s[0] for s in t1_all), sum(s[1] for s in t1_all), sum(s[2] for s in t1_all))
    t2_sum = (sum(s[0] for s in t2_all), sum(s[1] for s in t2_all), sum(s[2] for s in t2_all))

    with tempfile.TemporaryDirectory(prefix="agbg-u2-") as td:
        root = Path(td)
        with pytest.MonkeyPatch.context() as mp:
            agy_bg_env = _background_env(root, mp, 0.03)
            env, _ = agy_bg_env
            acp_config(
                env,
                park_supersede_delay=0.08,
                prompt_usages={
                    "1": {"inputTokens": t1_sum[0], "outputTokens": t1_sum[1], "cachedReadTokens": t1_sum[2], "totalTokens": sum(t1_sum)},
                    "2": {"inputTokens": t2_sum[0], "outputTokens": t2_sum[1], "cachedReadTokens": t2_sum[2], "totalTokens": sum(t2_sum)},
                },
            )

            cfg = env.config()
            timer_blob = _pb_task_details(task_id="prop-t2", description="Timer: 5m, Prompt: wait", is_daemon=False)

            async def run(drv, acp_sid, db, events):
                # Turn 1: pre-park steps
                await drv.send("prop m1 [park_bg]", [])
                await _wait_prompt(env, acp_sid, 1)
                await _await(lambda: any(e.get("type") == "delta" for e in events))

                t1_end_idx = max(3, len(t1_all))
                step_num = await _add_usage(env, acp_sid, 1, turn1_pre)

                _set_agy_steps(db, _park_rows(timer_blob, end=t1_end_idx))
                await _wait_idle(events)

                # While parked: additional Turn 1 steps polled by _poll_transcript
                await _add_usage(env, acp_sid, step_num, turn1_parked)
                if turn1_parked:
                    await _await(
                        lambda: (
                            _usage_only_totals(agy_jsonl(env.state, cfg.session_id))
                            == {"input": t1_sum[0], "output": t1_sum[1], "cache_read": t1_sum[2]}
                        ),
                        timeout=3.0,
                    )

                events.clear()
                # Turn 2 supersedes Turn 1
                await drv.send("prop m2 [hold]", [])
                await _wait_prompt(env, acp_sid, 2)
                step_num = t1_end_idx + 1
                step_num = await _add_usage(env, acp_sid, step_num, turn2_steps)

                # Let superseded Turn 1 resolve while Turn 2 is held
                await asyncio.sleep(0.18)

                await _add_usage(env, acp_sid, step_num, turn2_post)

                _set_agy_steps(db, [(2, STEP_GENERIC, STATUS_DONE, timer_blob)])
                await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
                await _wait_idle(events)

            _run_background(agy_bg_env, cfg, run)

            jsonl_path = agy_jsonl(env.state, cfg.session_id)
            tr_blocks = _tool_result_records(jsonl_path)
            ids = [b["tool_use_id"] for b in tr_blocks]
            assert len(ids) == len(set(ids)), f"duplicate tool_result records: {tr_blocks}"

            totals = _usage_only_totals(jsonl_path)
            assert totals == {"input": t1_sum[0] + t2_sum[0], "output": t1_sum[1] + t2_sum[1], "cache_read": t1_sum[2] + t2_sum[2]}, (
                totals,
                t1_sum,
                t2_sum,
            )


# ---- Review regressions: same-tick park/unpark, drain() early step usage, future cleanup, intro+calls ordering


def test_d7_park_immediate_unpark_same_tick_race_in_await_turn_rpc(agy_bg_env):
    """D7: if _park_turn parks rpc and an autonomous agent_message_chunk immediately calls _unpark_to_busy on the
    same event-loop tick before _await_turn_rpc resumes from asyncio.wait, _worker_task does not crash with
    InvalidStateError and completes both the unparked turn and subsequent prompts cleanly."""
    env, _ = agy_bg_env
    cfg = env.config()
    timer_blob = _pb_task_details(task_id="bg-same-tick", description="Timer: 10m, Prompt: wait", is_daemon=False)

    async def run(drv, acp_sid, db, events):
        triggered = False
        orig_park = drv._park_turn

        def _park_then_unpark(*args, **kwargs):
            nonlocal triggered
            res = orig_park(*args, **kwargs)
            if not triggered and drv._parked_rpc is not None:
                triggered = True
                drv._handle_notification(
                    "session/update",
                    {
                        "sessionId": acp_sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "same-tick wake! "}},
                    },
                )
            return res

        drv._park_turn = _park_then_unpark

        await drv.send("turn1 [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" for e in events))

        _set_agy_steps(db, _park_rows(timer_blob))
        await _await(lambda: triggered, timeout=5.0)
        await asyncio.sleep(0.05)

        assert drv._worker_task is not None and not drv._worker_task.done()
        assert drv.busy is True
        assert _error_events(events) == []

        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "text": "done after wake", "clear_db": True})
        await _wait_idle(events)
        assert drv._worker_task is not None and not drv._worker_task.done()
        assert drv.background_tasks() == []
        assert _error_events(events) == []

        # Subsequent prompt runs cleanly on the same surviving _worker_task
        events.clear()
        await drv.send("turn2 after race", [])
        await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2 and events[-1:] == [IDLE_STATUS], timeout=5.0)
        assert drv._worker_task is not None and not drv._worker_task.done()
        assert _error_events(events) == []

    _run_background(agy_bg_env, cfg, run)

    reader, _ = _chat_and_turn(agy_jsonl(env.state, cfg.session_id))
    asst_texts = [it["text"] for it in reader.items if it.get("kind") == "assistant"]
    assert any("same-tick wake! done after wake" in t for t in asst_texts), asst_texts
    assert any("ack: turn2 after race" in t for t in asst_texts), asst_texts


def test_d6_early_usage_step_during_send_json_drain_not_double_counted(agy_bg_env):
    """D6: a PLANNER_RESPONSE usage step read while _send_json is awaiting drain() is credited to the active
    turn's rpc.step_tokens and is not double-counted when _end_turn reconciles turn usage."""
    env, agy_home = agy_bg_env
    acp_config(env, prompt_usages={"1": {"inputTokens": 300, "outputTokens": 60, "cachedReadTokens": 20, "totalTokens": 380}})
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            tpath = transcript(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            assert drv._proc is not None and drv._proc.stdin is not None
            in_prompt_send = False
            injected = False
            tokens_during_drain: dict | None = None

            orig_send_json = drv._send_json
            orig_drain = drv._proc.stdin.drain

            async def _wrapped_send_json(payload: dict) -> None:
                nonlocal in_prompt_send
                if payload.get("method") == "session/prompt":
                    in_prompt_send = True
                    try:
                        await orig_send_json(payload)
                    finally:
                        in_prompt_send = False
                else:
                    await orig_send_json(payload)

            async def _wrapped_drain() -> None:
                nonlocal injected, tokens_during_drain
                if in_prompt_send and not injected:
                    injected = True
                    add(
                        tpath,
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": FALLBACK_TS,
                            "model": "gemini-4-neon-high",
                            "input_tokens": 120,
                            "output_tokens": 25,
                            "cache_read_tokens": 10,
                        },
                    )
                    drv._take_records()
                    if drv._active_rpc is not None:
                        tokens_during_drain = dict(drv._active_rpc.step_tokens)
                await orig_drain()

            drv._send_json = _wrapped_send_json
            drv._proc.stdin.drain = _wrapped_drain

            await drv.send("early step during drain", [])
            await _wait_idle(events)
            assert injected is True
            assert tokens_during_drain == {"input": 120, "output": 25, "cache_read": 10, "cache_write": 0}, tokens_during_drain
            assert _error_events(events) == []
        finally:
            await drv.stop()

    asyncio.run(run())

    totals = _usage_only_totals(agy_jsonl(env.state, cfg.session_id))
    assert totals == {"input": 300, "output": 60, "cache_read": 20}, totals


def test_d8_no_unretrieved_future_exceptions_on_send_eof_and_stop_cancel_race(agy_bg_env):
    """D8: zero 'Future exception was never retrieved' loop errors when _fail_pending races with _send_json
    raising BrokenPipeError AND when stop() cancels _worker_task right after _fail_pending fails the active RPC."""
    env, _ = agy_bg_env

    async def run():
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict] = []
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
        try:
            # 1. _fail_pending races with _send_json raising BrokenPipeError during _start_rpc
            ev1: list[dict] = []
            cfg1 = env.config()
            drv1 = AntigravityDriver(ev1.append)
            await drv1.start(cfg1)
            try:
                await _await(lambda: IDLE_STATUS in ev1)
                ev1.clear()
                orig_send1 = drv1._send_json

                async def _failing_send(payload: dict) -> None:
                    if payload.get("method") == "session/prompt":
                        drv1._fail_pending(antigravity.DriverError("acp exited during send"))
                        raise BrokenPipeError("broken pipe during send")
                    await orig_send1(payload)

                drv1._send_json = _failing_send
                await drv1.send("race broken pipe", [])
                await _await(lambda: not drv1.busy and len(_error_events(ev1)) >= 1, timeout=5.0)
            finally:
                await drv1.stop()

            # 2. stop() cancels _worker_task right after _fail_pending fails the active RPC future
            ev2: list[dict] = []
            cfg2 = env.config()
            drv2 = AntigravityDriver(ev2.append)
            await drv2.start(cfg2)
            try:
                acp2 = acp_sid_of(env, cfg2.session_id)
                await _await(lambda: IDLE_STATUS in ev2)
                ev2.clear()
                await drv2.send("race stop cancel [hold]", [])
                await _await(lambda: len(acp_requests(env, acp2, "session/prompt")) == 1 and drv2._active_rpc is not None, timeout=5.0)
                drv2._fail_pending(antigravity.DriverError("acp exited right before stop"))
                await drv2.stop()
                assert drv2.busy is False
                assert _error_events(ev2) == []
            finally:
                await drv2.stop()

            del drv1, drv2
            gc.collect()
            await asyncio.sleep(0.05)
            unretrieved = [ctx for ctx in loop_exceptions if "Future exception was never retrieved" in str(ctx.get("message", ""))]
            assert unretrieved == [], unretrieved
            assert loop_exceptions == [], loop_exceptions
        finally:
            loop.set_exception_handler(prev_handler)

    asyncio.run(run())


def test_d5_park_turn_planner_step_with_intro_text_and_tool_calls_ordering(agy_bg_env):
    """D5: when transcript_full.jsonl has a PLANNER_RESPONSE step with both introductory text and tool_calls
    followed by the final PLANNER_RESPONSE (no GENERIC line), the 'running in background' tool_result is emitted
    after the introductory text and before the final text."""
    env, agy_home = agy_bg_env
    acp_config(
        env,
        park_text="Timer armed.",
        park_tool_name="schedule",
        park_tool_title="Schedule timer",
        park_tool_kind="other",
        park_tool_input={"DurationSeconds": 600, "Prompt": "check build"},
    )
    cfg = env.config()
    timer_blob = _pb_task_details(
        task_id="bg-intro-order", description="Timer: 10m, Prompt: check build", is_daemon=False, summary="10m timer"
    )

    async def run(drv, acp_sid, db, events):
        tpath = transcript(agy_home, acp_sid)
        await drv.send("arm timer [park_bg]", [])
        await _wait_prompt(env, acp_sid, 1)
        await _await(lambda: any(e.get("type") == "delta" and "Timer armed." in e.get("text", "") for e in events))

        add(
            tpath,
            calls(2, [("schedule", {"DurationSeconds": 600, "Prompt": "check build"})], content="Starting timer now..."),
            tr_text(4, "Timer armed."),
        )
        _set_agy_steps(db, _park_rows(timer_blob, with_tool_call=True))
        await _await(lambda: IDLE_STATUS in events, timeout=5.0, msg=lambda: events)

    events = _run_background(agy_bg_env, cfg, run)

    msg_events = [e["message"] for e in events if e.get("type") == "message"]
    intro_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "assistant" and "Starting timer now..." in m.get("text", ""))
    tr_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "tool_result")
    final_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "assistant" and "Timer armed." in m.get("text", ""))
    assert intro_idx < tr_idx < final_idx, msg_events
    assert msg_events[tr_idx]["result"] == "running in background"
    assert msg_events[tr_idx]["error"] is False

    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    tr_blocks = _tool_result_records(jsonl_path)
    assert len(tr_blocks) == 1, tr_blocks
    assert tr_blocks[0]["content"] == "running in background"
    assert tr_blocks[0].get("is_error") is False

    records = read_jsonl(jsonl_path)
    j_intro = next(
        i
        for i, r in enumerate(records)
        if r.get("type") == "assistant"
        and any(
            b.get("type") == "text" and "Starting timer now..." in b.get("text", "") for b in (r.get("message") or {}).get("content", [])
        )
    )
    j_tr = next(
        i
        for i, r in enumerate(records)
        if r.get("type") == "user"
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in (r.get("message") or {}).get("content", []))
    )
    j_final = next(
        i
        for i, r in enumerate(records)
        if r.get("type") == "assistant"
        and any(b.get("type") == "text" and "Timer armed." in b.get("text", "") for b in (r.get("message") or {}).get("content", []))
    )
    assert j_intro < j_tr < j_final, records

    reader, turn = _chat_and_turn(jsonl_path)
    assert reader.open_tools == {}
    assert turn.answered is True
