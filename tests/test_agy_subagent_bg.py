"""Tests for specs/agy-subagent-bg.md (D1-D8): Antigravity running subagents in background_tasks,
SQLite status=8 & non-terminal gap classification, reload_work non-double-counting, subagent turn
parking, superseding, autonomous wakeup/re-park, 1-poll OOB grace, frontend, E2E, and properties."""

import asyncio
import gc
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest
from acp_fake import (
    acp_config,
    acp_inbox,
    acp_op,
    acp_requests,
    acp_sid_of,
    acp_starts,
    install_acp_fake,
)
from conftest import TS_RE, needs_screen, wait_for
from ctl_fixtures import post, start
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import RunnerConn, sdk, sdk_new  # noqa: F401
from test_agy_background_tasks import (
    FALLBACK_TS,
    FRONTEND,
    IDLE_STATUS,
    SESSIONS_DIR,
    STATUS_DONE,
    STATUS_GENERATING,
    STATUS_RUNNING,
    STATUS_WAITING,
    STEP_GENERIC,
    STEP_PLANNER_RESPONSE,
    STEP_USER_INPUT,
    _await,
    _bg_events,
    _chat_and_turn,
    _error_events,
    _pb_task_details,
    _rw_events,
    _set_agy_steps,
    _set_no_step_type_steps,
    _tool_result_records,
    _usage_only_totals,
    agy_bg_env,  # noqa: F401
    needs_node,
)
from test_agy_midturn_queue import _make_delegate_client
from test_agy_wakeup import _brain_dirs, _conv_db_path, _set_db_steps, _write_message
from test_antigravity_driver import EXPECTED_CAPABILITIES, DriverEnv, agy_jsonl, read_jsonl
from test_auto_reload import _make_server, _stale_events
from test_queued_behind import waiting_behind
from test_r4_serve import Live
from test_sessions_table import NODE_PREAMBLE
from test_starred import cards_by_name

from flotilla.lifecycle import auto_reload, doing
from flotilla.coordination import tool_ops
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import (
    OOB_WAKE_PROMPT,
    SUBAGENT_WAKE_PROMPT,
    AntigravityDriver,
    format_agy_subagent_label,
)
from flotilla.drivers.base import SessionConfig
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink

STEP_TERMINAL_17 = 17
STEP_SYSTEM_MESSAGE = 101

STATUS_CANCELED = 6
STATUS_ERROR = 7

FIXED_MTIME = 1797182827.123
FIXED_MTIME_ISO = "2026-12-13T17:27:07.123Z"

_UNSET = object()


def _write_subagent_meta(
    sub_dir: Path,
    sub_id: str,
    *,
    filename: str | None = None,
    state: str = "SUBAGENT_STATE_ALIVE",
    role: object = _UNSET,
    type_name: object = _UNSET,
    descriptor: object = _UNSET,
    spawn_step_index: object = _UNSET,
    mtime: float | None = None,
) -> Path:
    """Write a subagent metadata JSON file with optional descriptor, spawnStepIndex, and deterministic st_mtime."""
    sub_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {"conversationId": sub_id, "state": state}
    if descriptor is not _UNSET:
        payload["subagentDescriptor"] = descriptor
    elif role is not _UNSET or type_name is not _UNSET:
        desc: dict = {}
        if role is not _UNSET:
            desc["role"] = role
        if type_name is not _UNSET:
            desc["typeName"] = type_name
        payload["subagentDescriptor"] = desc
    if spawn_step_index is not _UNSET:
        payload["spawnStepIndex"] = spawn_step_index
    path = sub_dir / (filename or f"{sub_id}.json")
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _prompt_texts(env: DriverEnv, acp_sid: str) -> list[str]:
    out = []
    for req in acp_requests(env, acp_sid, "session/prompt"):
        prompt = req["params"].get("prompt") or []
        out.append("".join(b.get("text", "") for b in prompt if isinstance(b, dict) and b.get("type") == "text"))
    return out


def _sub_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "running_subagents"]


# ---- D1: Subagent label formatting (format_agy_subagent_label)


def test_d1_format_agy_subagent_label_exact_cases_and_fallbacks():
    """D1: format_agy_subagent_label formats all 6 exact cases, collapses whitespace, suppresses duplicate
    case-insensitive typeName, and falls back to truncated sub_id or 'subagent' on blank/whitespace sub_id."""
    assert (
        format_agy_subagent_label({"role": "Regression Test Writer", "typeName": "test-writer"}, "abc12345-6789")
        == "Regression Test Writer (test-writer)"
    )
    assert (
        format_agy_subagent_label({"role": "Pre-LI Full-Name Implementer", "typeName": "implementer"}, "abc12345-6789")
        == "Pre-LI Full-Name Implementer"
    )
    assert (
        format_agy_subagent_label({"role": "  Spec\n  Reviewer  ", "typeName": "reviewer"}, "abc12345-6789")
        == "Spec Reviewer"
    )
    assert format_agy_subagent_label({"role": "Only Role"}, "abc12345-6789") == "Only Role"
    assert format_agy_subagent_label({"typeName": "verifier"}, "abc12345-6789") == "verifier"

    long_id = "c75acf5e-4405-492e-b069-1e53da9088ea"
    assert format_agy_subagent_label(None, long_id) == "c75acf5e"
    assert format_agy_subagent_label({}, long_id) == "c75acf5e"
    assert format_agy_subagent_label({"role": "  ", "typeName": ""}, long_id) == "c75acf5e"

    assert format_agy_subagent_label(None, "sub-1") == "sub-1"
    assert format_agy_subagent_label({}, "sub-1") == "sub-1"
    assert format_agy_subagent_label({"role": "  ", "typeName": ""}, "sub-1") == "sub-1"

    # Blank / whitespace sub_id fallback and non-dict / non-string descriptor values
    assert format_agy_subagent_label(None, "") == "subagent"
    assert format_agy_subagent_label({}, "   \n\t  ") == "subagent"
    assert format_agy_subagent_label({"role": 123, "typeName": None}, "  \t ") == "subagent"
    assert format_agy_subagent_label(["not", "a", "dict"], long_id) == "c75acf5e"


# ---- D2: Accurate running vs. finished subagent SQLite classification


@pytest.mark.parametrize(
    ("case_name", "rows"),
    [
        ("status_waiting_1", [(1, STEP_PLANNER_RESPONSE, STATUS_WAITING, None)]),
        ("status_running_2", [(1, STEP_GENERIC, STATUS_RUNNING, None)]),
        ("status_generating_8", [(1, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None)]),
        ("empty_table", []),
        ("gap_generic_132_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None)]),
        ("gap_system_101_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_SYSTEM_MESSAGE, STATUS_DONE, None)]),
        ("gap_user_14_3", [(1, STEP_USER_INPUT, STATUS_DONE, None)]),
    ],
)
def test_d2_full_schema_running_states_surface_block_wakeup_and_skip_snapshot(agy_bg_env, case_name, rows):
    """D2: in a full-schema subagent DB, status IN (1, 2, 8), empty table, and between-step gaps
    (132,3)/(101,3)/(14,3) count as running: surface in background_tasks(), block SUBAGENT_WAKE_PROMPT,
    keep reload_work >= 1, and are NOT marked finished at _snapshot_finished_subagents."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub_id = f"sub-{case_name}"
            sub_db = _conv_db_path(agy_home, sub_id)

            _write_subagent_meta(sub_dir, sub_id, role="Worker", type_name="worker")
            _set_agy_steps(sub_db, rows)

            await _await(
                lambda: drv.running_subagents() == [sub_id],
                timeout=3.0,
                msg=lambda: (case_name, drv.running_subagents(), drv.background_tasks(), events),
            )
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1
            assert await drv.check_reload_work() == 1

            # Must NOT trigger SUBAGENT_WAKE_PROMPT while in running state
            await asyncio.sleep(0.2)
            assert _prompt_texts(env, acp_sid) == []

            # Ordinary user turn calls _snapshot_finished_subagents: must NOT snapshot this running subagent as finished
            await drv.send("parent turn while sub running", [])
            await _await(
                lambda: len(_prompt_texts(env, acp_sid)) == 1 and events[-1:] == [IDLE_STATUS],
                timeout=3.0,
            )
            assert drv.running_subagents() == [sub_id]
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1

            # Transition to terminal PLANNER_RESPONSE DONE -> exits running_subagents() and wakes with SUBAGENT_WAKE_PROMPT
            next_idx = (max(r[0] for r in rows) + 1) if rows else 1
            completed_rows = [(idx, stype, STATUS_DONE, td) for idx, stype, _, td in rows]
            _set_agy_steps(sub_db, [*completed_rows, (next_idx, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: drv.running_subagents() == [] and drv.background_tasks() == [] and len(_prompt_texts(env, acp_sid)) == 2,
                timeout=3.0,
                msg=lambda: (drv.running_subagents(), drv.background_tasks(), _prompt_texts(env, acp_sid)),
            )
            assert _prompt_texts(env, acp_sid)[1] == SUBAGENT_WAKE_PROMPT
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("case_name", "terminal_rows"),
    [
        ("planner_done_15_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None)]),
        ("terminal_17_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_TERMINAL_17, STATUS_DONE, None)]),
        ("generic_canceled_132_6", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_CANCELED, None)]),
        ("generic_error_132_7", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_ERROR, None)]),
        ("planner_canceled_15_6", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_PLANNER_RESPONSE, STATUS_CANCELED, None)]),
    ],
)
def test_d2_full_schema_terminal_states_finish_and_wake(agy_bg_env, case_name, terminal_rows):
    """D2: full-schema subagent DBs ending at (15,3), (17,3), or any step_type with status IN (6,7)
    count as finished: exit background_tasks() and become eligible for SUBAGENT_WAKE_PROMPT."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub_id = f"sub-fin-{case_name}"
            sub_db = _conv_db_path(agy_home, sub_id)

            _write_subagent_meta(sub_dir, sub_id, role="Finisher")
            _set_agy_steps(sub_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(lambda: drv.running_subagents() == [sub_id], timeout=3.0)
            assert drv.background_tasks() == []

            _set_agy_steps(sub_db, terminal_rows)
            await _await(
                lambda: drv.running_subagents() == []
                and drv.background_tasks() == []
                and _prompt_texts(env, acp_sid) == [SUBAGENT_WAKE_PROMPT],
                timeout=3.0,
                msg=lambda: (case_name, drv.running_subagents(), drv.background_tasks(), _prompt_texts(env, acp_sid)),
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=3.0)
            assert drv.reload_work() == 0
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("schema_kind", ["legacy_table", "null_step_type"])
def test_d2_legacy_schema_and_null_step_type_classification(agy_bg_env, schema_kind):
    """D2: legacy steps(idx, status) and full schema with step_type IS NULL treat status=8 as running
    and status=3 (with active_count==0) as finished."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub_id = f"sub-{schema_kind}"
            sub_db = _conv_db_path(agy_home, sub_id)

            _write_subagent_meta(sub_dir, sub_id, role="Legacy Worker")
            if schema_kind == "legacy_table":
                _set_db_steps(sub_db, [(1, STATUS_GENERATING)])
            else:
                _set_agy_steps(sub_db, [(1, None, STATUS_GENERATING, None)])

            await _await(lambda: drv.running_subagents() == [sub_id], timeout=3.0)
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1
            await asyncio.sleep(0.18)
            assert _prompt_texts(env, acp_sid) == []

            if schema_kind == "legacy_table":
                _set_db_steps(sub_db, [(1, STATUS_DONE)])
            else:
                _set_agy_steps(sub_db, [(1, None, STATUS_DONE, None)])

            await _await(
                lambda: drv.running_subagents() == []
                and drv.background_tasks() == []
                and _prompt_texts(env, acp_sid) == [SUBAGENT_WAKE_PROMPT],
                timeout=3.0,
            )
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["own_status_8", "subagent_generating_and_gap"])
def test_d2_delegate_wait_for_async_work_status_8_and_full_schema_subagent(agy_bg_env, mode):
    """D2: AcpDelegateClient._wait_for_async_work waits on its own status=8 (GENERATING) step or a
    full-schema internal subagent at (15,8) and between-step gap (132,3) until terminal, and does not park."""
    env, agy_home = agy_bg_env
    sids: list[str] = []
    client, _, _ = _make_delegate_client(env, acp_sid_out=sids)

    async def run():
        task = asyncio.create_task(client.run_turn("delegate work [hold]", 15.0))
        await _await(lambda: len(sids) == 1, timeout=5.0)
        acp_sid = sids[0]
        await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, timeout=5.0)
        db = _conv_db_path(agy_home, acp_sid)
        _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

        if mode == "own_status_8":
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None),
                ],
            )
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.sleep(0.25)
            assert not task.done(), "delegate must wait while its own step has status=8 (GENERATING)"

            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            res = await asyncio.wait_for(task, timeout=5.0)
            assert res["status"] == "done", res
        else:
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            sub_db = _conv_db_path(agy_home, "del-sub-1")
            _write_subagent_meta(sub_dir, "del-sub-1", role="Delegate Child")
            _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None)])

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.sleep(0.22)
            assert not task.done(), "delegate must wait while full-schema subagent is at (15, 8)"

            # Move subagent to between-step gap (132, 3) -> still NOT finished
            _set_agy_steps(
                sub_db,
                [
                    (1, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                ],
            )
            await asyncio.sleep(0.22)
            assert not task.done(), "delegate must wait while full-schema subagent is at gap (132, 3)"

            # Move subagent to terminal (17, 3) -> delegate completes
            _set_agy_steps(
                sub_db,
                [
                    (1, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_TERMINAL_17, STATUS_DONE, None),
                ],
            )
            res = await asyncio.wait_for(task, timeout=5.0)
            assert res["status"] == "done", res

    asyncio.run(run())


# ---- D3: Surfacing running Antigravity subagents in AntigravityDriver.background_tasks()


def test_d3_running_subagent_shape_mtime_cache_sorting_shallow_copy_and_in_turn(agy_bg_env):
    """D3: running subagents surface with exact BackgroundTask shape (missing/empty/locked/running DB)
    while idle and during _in_turn, sorted jointly with DB bg tasks, shallow-copied, with cached st_mtime
    unaffected by later utime changes, out-of-range mtime falling back to stable now(), and CAPABILITIES unchanged."""
    assert AntigravityDriver.CAPABILITIES["subagents"] is True
    assert AntigravityDriver.CAPABILITIES["background_tool"] is False
    assert AntigravityDriver.capabilities() == EXPECTED_CAPABILITIES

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

            # 1. Running subagent surfaces in running_subagents() (DB not yet created), never in background_tasks()
            meta_s1 = _write_subagent_meta(
                sub_dir,
                "s-missing-db",
                role="Regression Test Writer",
                type_name="test-writer",
                mtime=FIXED_MTIME,
            )
            await _await(lambda: drv.running_subagents() == ["s-missing-db"], timeout=3.0)
            assert drv.background_tasks() == []

            # Shallow copy check
            got = drv.running_subagents()
            got.append("MUTATED")
            assert drv.running_subagents() == ["s-missing-db"]

            # 2. Mutating st_mtime on .json while running does NOT emit duplicate running_subagents event
            sub_events_before = len(_sub_events(events))
            os.utime(meta_s1, (FIXED_MTIME + 500.0, FIXED_MTIME + 500.0))
            await asyncio.sleep(0.22)
            assert drv.running_subagents() == ["s-missing-db"]
            assert drv.background_tasks() == []
            assert len(_sub_events(events)) == sub_events_before, _sub_events(events)

            # 3. Empty table with out-of-range st_mtime (< 0) still counts as running and stays stable across polls
            _write_subagent_meta(sub_dir, "s-bad-mtime", role="Fallback Time", mtime=-100.0)
            _set_agy_steps(_conv_db_path(agy_home, "s-bad-mtime"), [])  # empty table -> running
            await _await(
                lambda: drv.running_subagents() == ["s-bad-mtime", "s-missing-db"],
                timeout=3.0,
            )
            assert drv.background_tasks() == []
            sub_before_stable = len(_sub_events(events))
            await asyncio.sleep(0.22)
            assert drv.running_subagents() == ["s-bad-mtime", "s-missing-db"]
            assert len(_sub_events(events)) == sub_before_stable

            # 4. Locked DB still counts as running and surfaces in running_subagents()
            locked_db = _conv_db_path(agy_home, "s-locked")
            _set_agy_steps(locked_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            lock_conn = sqlite3.connect(locked_db, isolation_level=None)
            lock_conn.execute("BEGIN EXCLUSIVE")
            try:
                _write_subagent_meta(
                    sub_dir,
                    "s-locked",
                    role="Locked DB Child",
                    mtime=FIXED_MTIME - 10.0,
                )
                await _await(
                    lambda: drv.running_subagents() == ["s-bad-mtime", "s-locked", "s-missing-db"],
                    timeout=3.0,
                )
                # 5. Active DB task_details tasks remain in background_tasks(), strictly separated from running_subagents()
                db_earlier = _pb_task_details(
                    task_id="a-db-same-ts",
                    description="Timer: 5m, Prompt: db timer",
                    is_daemon=False,
                    timestamp_secs=1797182827,
                    timestamp_nanos=123_000_000,
                )
                _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, db_earlier)])
                await _await(lambda: [t["id"] for t in drv.background_tasks()] == ["a-db-same-ts"], timeout=3.0)
                assert drv.running_subagents() == ["s-bad-mtime", "s-locked", "s-missing-db"]
                assert all(t["kind"] != "subagent" for t in drv.background_tasks())
                assert drv.reload_work() == 4
            finally:
                lock_conn.rollback()
                lock_conn.close()

            # 6. Surfacing during active turn (_in_turn == True)
            await drv.send("turn [hold]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            _write_subagent_meta(
                sub_dir,
                "s-inturn",
                role="In-Turn Subagent",
                type_name="implementer",
                mtime=FIXED_MTIME + 5.0,
            )
            _set_agy_steps(_conv_db_path(agy_home, "s-inturn"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: "s-inturn" in drv.running_subagents(),
                timeout=3.0,
            )
            assert [t["id"] for t in drv.background_tasks()] == ["a-db-same-ts"]
            assert _error_events(events) == []

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await _await(lambda: not drv.busy, timeout=3.0)
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("resume", [False, True])
def test_d3_dedup_exclusions_and_preexisting_on_start_and_resume(agy_bg_env, resume):
    """D3: pre-existing unchanged subagents (including unfinished (132,3) and (132,2)) are excluded on
    start(resume=False/True); duplicate .json files deduplicate to 1 entry; finished, KILLED, and corrupt
    .json files are excluded."""
    env, agy_home = agy_bg_env
    cfg = env.config()

    async def run():
        if resume:
            drv_init = AntigravityDriver(lambda _: None)
            await drv_init.start(cfg)
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv_init.stop()
        else:
            acp_sid = f"acp-d3-pre-{uuid.uuid4().hex[:8]}"
            acp_config(env, fixed_acp_sid=acp_sid)

        _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
        # Pre-existing unfinished (132,3), pre-existing running (132,2), and pre-existing finished (15,3)
        _write_subagent_meta(sub_dir, "pre-gap", role="Pre Gap")
        _set_agy_steps(_conv_db_path(agy_home, "pre-gap"), [(1, STEP_GENERIC, STATUS_DONE, None)])
        _write_subagent_meta(sub_dir, "pre-run", role="Pre Run")
        _set_agy_steps(_conv_db_path(agy_home, "pre-run"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
        _write_subagent_meta(sub_dir, "pre-fin", role="Pre Fin")
        _set_agy_steps(_conv_db_path(agy_home, "pre-fin"), [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])

        events: list[dict] = []
        drv = AntigravityDriver(events.append)
        await drv.start(replace(cfg, resume=resume))
        try:
            await asyncio.sleep(0.22)
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0
            assert await drv.check_reload_work() == 0

            # Duplicate .json files pointing to same sub_id -> at most 1 entry
            _write_subagent_meta(
                sub_dir, "sub-dup", filename="dup-1.json", role="Dup Worker", mtime=FIXED_MTIME
            )
            _write_subagent_meta(
                sub_dir, "sub-dup", filename="dup-2.json", role="Dup Worker", mtime=FIXED_MTIME + 1.0
            )
            _set_agy_steps(_conv_db_path(agy_home, "sub-dup"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])

            # Exclusions: finished, KILLED, corrupt JSON
            _write_subagent_meta(sub_dir, "sub-already-done", role="Done")
            _set_agy_steps(
                _conv_db_path(agy_home, "sub-already-done"),
                [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
            )
            _write_subagent_meta(sub_dir, "sub-killed", state="SUBAGENT_STATE_KILLED", role="Killed")
            _set_agy_steps(_conv_db_path(agy_home, "sub-killed"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            (sub_dir / "corrupt.json").write_text("{not valid json")

            await _await(
                lambda: drv.running_subagents() == ["sub-dup"],
                timeout=3.0,
                msg=lambda: (drv.running_subagents(), drv.background_tasks()),
            )
            await asyncio.sleep(0.18)
            assert drv.running_subagents() == ["sub-dup"]
            assert drv.background_tasks() == []
            assert _error_events(events) == []

            # Transition sub-dup to KILLED -> removed from running_subagents()
            _write_subagent_meta(sub_dir, "sub-dup", filename="dup-1.json", state="SUBAGENT_STATE_KILLED")
            _write_subagent_meta(sub_dir, "sub-dup", filename="dup-2.json", state="SUBAGENT_STATE_KILLED")
            await _await(lambda: drv.running_subagents() == [], timeout=3.0)
            assert drv.background_tasks() == []
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d3_revival_of_preexisting_during_turn_and_woken_subagent(agy_bg_env):
    """D3: a pre-existing unfinished subagent revived during _in_turn==True pops from preexisting and
    surfaces in background_tasks(); an already-woken finished subagent revived to status=8 also surfaces
    and clears again on finish."""
    env, agy_home = agy_bg_env
    acp_sid = f"acp-d3-rev-{uuid.uuid4().hex[:8]}"
    acp_config(env, fixed_acp_sid=acp_sid)
    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
    pre_db = _conv_db_path(agy_home, "sub-pre-rev")
    _write_subagent_meta(sub_dir, "sub-pre-rev", role="Revivable Pre")
    _set_agy_steps(pre_db, [(1, STEP_GENERIC, STATUS_DONE, None)])

    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.sleep(0.18)
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0

            # Revive pre-existing subagent DURING _in_turn == True
            await drv.send("hold turn [hold]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            _set_agy_steps(
                pre_db,
                [(1, STEP_GENERIC, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_RUNNING, None)],
            )
            await _await(
                lambda: drv.running_subagents() == ["sub-pre-rev"],
                timeout=3.0,
            )
            assert drv.background_tasks() == []

            # Finish revived pre-existing subagent -> clears from running_subagents()
            _set_agy_steps(
                pre_db,
                [
                    (1, STEP_GENERIC, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: drv.running_subagents() == [], timeout=3.0)
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            # Wait for turn end + any wakeup for sub-pre-rev to settle cleanly to reload_work == 0
            await _await(lambda: not drv.busy and drv.reload_work() == 0, timeout=3.0)

            # Spawn a fresh subagent -> finish -> woken -> revive to (2, 15, 8) -> surfaces -> killed -> clears
            woken_db = _conv_db_path(agy_home, "sub-woken-rev")
            _write_subagent_meta(sub_dir, "sub-woken-rev", role="Woken Sub")
            _set_agy_steps(woken_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(lambda: drv.running_subagents() == ["sub-woken-rev"], timeout=3.0)
            assert drv.background_tasks() == []

            prompts_before = len(acp_requests(env, acp_sid, "session/prompt"))
            _set_agy_steps(woken_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: drv.running_subagents() == []
                and drv.background_tasks() == []
                and len(acp_requests(env, acp_sid, "session/prompt")) == prompts_before + 1
                and not drv.busy
                and drv.reload_work() == 0,
                timeout=3.0,
            )

            # Revive already-woken subagent with status=8 (GENERATING)
            _set_agy_steps(
                woken_db,
                [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None), (2, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None)],
            )
            await _await(lambda: drv.running_subagents() == ["sub-woken-rev"], timeout=3.0)
            assert drv.background_tasks() == []

            # Kill revived woken subagent -> clears again
            _write_subagent_meta(sub_dir, "sub-woken-rev", state="SUBAGENT_STATE_KILLED", role="Woken Sub")
            await _await(lambda: drv.running_subagents() == [], timeout=3.0)
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("how", ["stop", "unexpected_exit"])
def test_d3_stop_and_unexpected_exit_clear_subagent_bg_before_reload_work(agy_bg_env, how):
    """D3: stop() and unexpected ACP exit clear running subagents from background_tasks(), emitting
    background_tasks: [] before reload_work: 0."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            _write_subagent_meta(sub_dir, "sub-clear", role="Exiting Sub")
            _set_agy_steps(_conv_db_path(agy_home, "sub-clear"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(lambda: drv.running_subagents() == ["sub-clear"], timeout=3.0)
            assert drv.background_tasks() == []
            events.clear()

            if how == "stop":
                await drv.stop()
            else:
                await asyncio.to_thread(acp_op, env, acp_sid, {"op": "exit", "code": 1}, False)
                await _await(
                    lambda: any(e.get("type") == "error" and e.get("ended") for e in events),
                    timeout=5.0,
                )

            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            sub_idx = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": []})
            rw_idx = next(i for i in range(sub_idx + 1, len(events)) if events[i] == {"type": "reload_work", "count": 0})
            assert sub_idx < rw_idx, events
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D4: Exact reload_work non-double-counting and 3-step lifecycle


def test_d4_subagent_3step_lifecycle_runner_link_and_auto_reload(agy_bg_env, monkeypatch):
    """D4: 3-step subagent lifecycle through real Runner + RunnerLink:
    1) sub-1 running -> B_sub=1, O_extra=0, total=1;
    2) sub-1 finishes (15,3) before parent wakes -> background_tasks=[], reload_work stays 1 (no 0 emitted),
       auto_reload.eligible() is False and stop_for_reload refuses with work=True;
    3) parent wakes and consumes sub-1 -> reload_work=0, auto_reload.eligible() is True, stop_for_reload ok."""
    env, agy_home = agy_bg_env
    conv_id = f"conv-d4-{uuid.uuid4().hex[:8]}"
    events_seed = _stale_events(name="w1", conv_id=conv_id, driver="antigravity", board_auto_reload=True)
    for ev in events_seed:
        if ev.get("type") == "session_new":
            ev["dir"] = str(env.cwd)
        elif ev.get("type") == "session_state":
            ev["cwd"] = str(env.cwd)
    server, home = _make_server(env.base, events_seed, prefix="agsub-")
    assert server.config.agy_home == agy_home

    session = SessionConfig(
        session_id=conv_id,
        cwd=str(env.cwd),
        serve_socket=server.config.state / "flotilla.sock",
        flotilla_id="id-w1",
    )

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
            parent_db = _conv_db_path(agy_home, acp_sid)
            sub_db = _conv_db_path(agy_home, "sub-1")

            # Spy on driver events forwarded through runner to confirm zero premature reload_work: 0
            seen_rw: list[int] = []
            orig_take = link.take

            def _spy_take(msg: dict) -> None:
                if msg.get("type") == "reload_work":
                    seen_rw.append(msg["count"])
                return orig_take(msg)

            link.take = _spy_take

            # Step 1: sub-1 starts running -> B_sub=1, O_extra=0, total=1
            _write_subagent_meta(sub_dir, "sub-1", role="Lifecycle Sub")
            _set_agy_steps(sub_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: link.running_subagents == ["sub-1"] and link.background_tasks == [] and link.reload_work == 1,
                timeout=5.0,
                msg=lambda: (link.running_subagents, link.background_tasks, link.reload_work),
            )
            assert runner.driver.reload_work() == 1
            assert await runner.driver.check_reload_work() == 1

            # Late subscribe and tasks ops agree in Step 1
            conn1 = await asyncio.to_thread(RunnerConn, runner.socket)
            try:
                sub_r1 = await asyncio.to_thread(conn1.request, {"op": "subscribe"})
                assert (
                    sub_r1["ok"] is True
                    and sub_r1["reload_work"] == 1
                    and sub_r1["running_subagents"] == ["sub-1"]
                    and sub_r1["background_tasks"] == []
                ), sub_r1
                tasks_r1 = await asyncio.to_thread(conn1.request, {"op": "tasks"})
                assert (
                    tasks_r1["ok"] is True
                    and tasks_r1["running"] == ["sub-1"]
                    and tasks_r1["background_tasks"] == []
                ), tasks_r1
            finally:
                conn1.close()

            # Step 2: sub-1 finishes (15,3) before parent wakes (hold parent DB active_non_bg=1 so wakeup waits
            # cleanly while session remains idle, deterministically exposing the finished-unwoken state)
            seen_rw.clear()
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: link.running_subagents == [] and link.background_tasks == [] and link.reload_work == 1,
                timeout=5.0,
                msg=lambda: (link.running_subagents, link.background_tasks, link.reload_work, seen_rw),
            )
            await asyncio.sleep(0.18)
            assert 0 not in seen_rw, f"premature reload_work: 0 emitted during step 2: {seen_rw}"
            assert runner.driver.reload_work() == 1
            assert await runner.driver.check_reload_work() == 1
            assert link.reload_work == 1
            assert link.busy is False

            # Verify combined partition (O_extra=1 + B_db=1 + B_sub=1 + D=1 -> bg=1, sub=1, del=1, reload_work=4)
            blob_db = _pb_task_details(task_id="d4-db-1", description="Timer: 5m, Prompt: check", is_daemon=False)
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None), (2, STEP_GENERIC, STATUS_RUNNING, blob_db)])
            _write_subagent_meta(sub_dir, "sub-extra-run", role="Extra Run")
            _set_agy_steps(_conv_db_path(agy_home, "sub-extra-run"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            rc_d, msg_d = await tool_ops.answer_tool(server, "w1", {"tool": "delegate", "args": {"prompt": "del [hold]"}})
            assert rc_d == 0, msg_d
            del_id = json.loads(msg_d)["id"]
            await _await(
                lambda: len(link.background_tasks) == 1
                and link.running_subagents == ["sub-extra-run"]
                and len(link.running_delegates) == 1
                and link.reload_work == 4,
                timeout=5.0,
                msg=lambda: (link.background_tasks, link.running_subagents, link.running_delegates, link.reload_work),
            )
            conn2 = await asyncio.to_thread(RunnerConn, runner.socket)
            try:
                sub_r2 = await asyncio.to_thread(conn2.request, {"op": "subscribe"})
                assert (
                    sub_r2["ok"] is True
                    and sub_r2["reload_work"] == 4
                    and len(sub_r2["background_tasks"]) == 1
                    and sub_r2["running_subagents"] == ["sub-extra-run"]
                ), sub_r2
                tasks_r2 = await asyncio.to_thread(conn2.request, {"op": "tasks"})
                assert (
                    tasks_r2["ok"] is True
                    and len(tasks_r2["background_tasks"]) == 1
                    and tasks_r2["running"] == ["sub-extra-run"]
                ), tasks_r2
            finally:
                conn2.close()

            # Clean up extra B_db, B_sub, D so only unwoken finished sub-1 (O_extra=1) remains for Step 2 reload checks
            rc_s, msg_s = await tool_ops.answer_tool(server, "w1", {"tool": "delegate_stop", "args": {"id": del_id}})
            assert rc_s == 0, msg_s
            server.pending_alerts.clear()
            _write_subagent_meta(sub_dir, "sub-extra-run", state="SUBAGENT_STATE_KILLED", role="Extra Run")
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: link.background_tasks == [] and link.running_subagents == [] and link.reload_work == 1,
                timeout=5.0,
            )

            # auto_reload.eligible() MUST be False and stop_for_reload(check_work=True) MUST refuse with work=True
            link.idle_since = time.monotonic() - (auto_reload.IDLE_SECONDS + 1)
            sess = server.log.board["sessions"]["w1"]
            assert auto_reload.eligible(server, "w1", sess, time.monotonic(), time.time()) is False
            refused = await runner.answer({"op": "stop_for_reload", "interrupt": False, "check_work": True}, None)
            assert refused.get("ok") is False and refused.get("work") is True, refused
            assert runner.running is True and not runner.done.is_set()

            # Step 3: parent DB goes idle -> parent wakes and consumes sub-1 -> total=0, eligible True, stop_for_reload ok
            _set_agy_steps(parent_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: link.reload_work == 0 and not link.busy and len(acp_requests(env, acp_sid, "session/prompt")) == 1,
                timeout=5.0,
                msg=lambda: (link.reload_work, link.busy, acp_requests(env, acp_sid, "session/prompt")),
            )
            assert link.background_tasks == []
            assert link.running_subagents == []
            assert runner.driver.reload_work() == 0
            assert await runner.driver.check_reload_work() == 0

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


def test_d4_driver_event_ordering_3step_and_dedup_corrupt_no_double_count(agy_bg_env):
    """D4: driver emits background_tasks before forced reload_work: 1 in steps 1 and 2 with zero
    reload_work: 0 between them; duplicate .json for finished unwoken subagent and corrupt .json for a
    previously-tracked waiting subagent never double-count O_extra."""
    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            parent_db = _conv_db_path(agy_home, acp_sid)
            sub_db = _conv_db_path(agy_home, "sub-trace")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            # Step 1: sub-trace starts running -> running_subagents([sub-trace]) FIRST, reload_work: 1 SECOND
            _write_subagent_meta(sub_dir, "sub-trace", role="Trace")
            _set_agy_steps(sub_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: {"type": "running_subagents", "ids": ["sub-trace"]} in events
                and {"type": "reload_work", "count": 1} in events,
                timeout=3.0,
            )
            assert drv.background_tasks() == []
            sub1 = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": ["sub-trace"]})
            rw1 = next(i for i in range(sub1 + 1, len(events)) if events[i] == {"type": "reload_work", "count": 1})
            assert sub1 < rw1, events

            # Step 2: sub-trace finishes (15,3) before parent wakes -> running_subagents([]) FIRST, forced reload_work: 1 SECOND, zero 0s
            events.clear()
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: {"type": "running_subagents", "ids": []} in events
                and {"type": "reload_work", "count": 1} in events,
                timeout=3.0,
            )
            sub2 = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": []})
            rw2 = next(i for i in range(sub2 + 1, len(events)) if events[i] == {"type": "reload_work", "count": 1})
            assert sub2 < rw2, events
            assert {"type": "reload_work", "count": 0} not in events, events

            # Step 3: user sends prompt -> consumes sub-trace -> reload_work drops to 0
            _set_agy_steps(parent_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await drv.send("user consumes sub-trace", [])
            await _await(lambda: drv.reload_work() == 0 and not drv.busy, timeout=3.0)
            assert await drv.check_reload_work() == 0

            # Duplicate .json for a finished unwoken subagent -> O_extra == 1 (NOT 2)
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _write_subagent_meta(sub_dir, "sub-dup-fin", filename="df-1.json", role="Dup Fin")
            _write_subagent_meta(sub_dir, "sub-dup-fin", filename="df-2.json", role="Dup Fin")
            _set_agy_steps(_conv_db_path(agy_home, "sub-dup-fin"), [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(lambda: drv.reload_work() == 1, timeout=3.0)
            await asyncio.sleep(0.18)
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1
            assert await drv.check_reload_work() == 1

            # Consume sub-dup-fin via send()
            _set_agy_steps(parent_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await drv.send("consume dup fin", [])
            await _await(lambda: drv.reload_work() == 0 and not drv.busy, timeout=3.0)

            # Corrupt .json for a subagent that was already running (in waiting_subagents) -> O_extra == 1 (NOT 2)
            events.clear()
            sub_cw_path = _write_subagent_meta(sub_dir, "sub-corrupt-wait", role="Corrupt Wait")
            _set_agy_steps(_conv_db_path(agy_home, "sub-corrupt-wait"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: drv.running_subagents() == ["sub-corrupt-wait"] and drv.reload_work() == 1,
                timeout=3.0,
            )
            await asyncio.sleep(0.12)  # let OOB scan track sub-corrupt-wait in waiting_subagents

            events.clear()
            sub_cw_path.write_text("{corrupt")
            await _await(lambda: drv.running_subagents() == [], timeout=3.0)
            await asyncio.sleep(0.22)
            assert drv.reload_work() == 1
            assert await drv.check_reload_work() == 1
            assert not any(e["count"] >= 2 for e in _rw_events(events)), _rw_events(events)
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D5: Parking a turn held open by running subagents (alone or mixed with DB bg tasks)


def test_d5_park_single_subagent_invoke_completed_flushes_no_dup_tool_result(agy_bg_env):
    """D5: when invoke_subagent already closed via tool_call_update(completed) before parent reply and
    PLANNER_RESPONSE DONE > spawnStepIndex, driver parks without session/cancel, flushes text, writes
    no duplicate tool_result, calls finish_startup_input(), keeps subagent in background_tasks(), and emits idle."""
    env, agy_home = agy_bg_env
    acp_config(
        env,
        park_tool_name="invoke_subagent",
        park_tool_title="Invoke subagent",
        park_tool_kind="other",
        park_tool_input={"Role": "Spec Reviewer", "Prompt": "review spec"},
        park_tool_completed=True,
        park_text="Dispatched Spec Reviewer subagent.",
    )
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

            finish_calls = 0
            orig_finish = drv.finish_startup_input

            def _spy_finish(*args, **kwargs):
                nonlocal finish_calls
                finish_calls += 1
                return orig_finish(*args, **kwargs)

            drv.finish_startup_input = _spy_finish

            await drv.send("spawn subagent [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" and "Dispatched" in e.get("text", "") for e in events))

            _write_subagent_meta(
                sub_dir,
                "sub-park-1",
                role="Spec Reviewer",
                type_name="reviewer",
                spawn_step_index=3,
                mtime=FIXED_MTIME,
            )
            _set_agy_steps(_conv_db_path(agy_home, "sub-park-1"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    (3, STEP_GENERIC, STATUS_DONE, None),
                    (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )

            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0, msg=lambda: events)
            assert acp_requests(env, acp_sid, "session/cancel") == []
            assert finish_calls >= 1, "finish_startup_input() was not called on subagent park"
            assert drv.running_subagents() == ["sub-park-1"]
            assert drv.background_tasks() == []
            assert drv.reload_work() == 1
        finally:
            await drv.stop()

    asyncio.run(run())

    assert {"type": "block_end"} in events
    msg_events = [e["message"] for e in events if e.get("type") == "message"]
    assert any(m.get("kind") == "assistant" and "Dispatched Spec Reviewer subagent." in m.get("text", "") for m in msg_events)

    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    tr_blocks = _tool_result_records(jsonl_path)
    assert len(tr_blocks) == 1, f"expected 1 tool_result (no duplicate on already-closed invoke_subagent): {tr_blocks}"
    assert tr_blocks[0].get("is_error") is False

    reader, turn = _chat_and_turn(jsonl_path)
    assert reader.open_tools == {}, reader.open_tools
    assert turn.answered is True
    act = doing.phase_activity(reader, turn, [], "idle", FALLBACK_TS, time.time())
    assert act["phase"] == "idle", act


@pytest.mark.parametrize(
    "variant",
    [
        "parallel_x3",
        "missing_spawn_idx",
        "bool_spawn_idx",
        "mixed_with_daemon_open_tool",
        "revived_preexisting",
    ],
)
def test_d5_park_variants_parallel_missing_bool_spawn_mixed_daemon_and_revived(agy_bg_env, variant):
    """D5: positive subagent parking works for parallel x3 subagents, absent/bool spawnStepIndex
    (default -1), running subagent mixed with a daemon DB bg task + open bg tool, and revived pre-existing subagent."""
    env, agy_home = agy_bg_env
    acp_sid_fixed = f"acp-d5-{variant}-{uuid.uuid4().hex[:6]}"
    acp_config(
        env,
        fixed_acp_sid=acp_sid_fixed,
        park_tool_completed=(variant != "mixed_with_daemon_open_tool"),
        park_text=f"Parked variant {variant}.",
    )
    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid_fixed)

    if variant == "revived_preexisting":
        _write_subagent_meta(sub_dir, "sub-pre-park", role="Pre Revived", spawn_step_index=3, mtime=FIXED_MTIME)
        _set_agy_steps(_conv_db_path(agy_home, "sub-pre-park"), [(1, STEP_GENERIC, STATUS_DONE, None)])

    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            assert acp_sid == acp_sid_fixed
            db = _conv_db_path(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            if variant == "revived_preexisting":
                await asyncio.sleep(0.15)
                assert drv.running_subagents() == []
                assert drv.background_tasks() == []
            events.clear()

            await drv.send(f"run {variant} [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            expected_bg: set[str] = set()
            if variant == "parallel_x3":
                for idx, sid_name in enumerate(["sub-a", "sub-b", "sub-c"], start=3):
                    _write_subagent_meta(
                        sub_dir,
                        sid_name,
                        role=f"Worker {sid_name}",
                        spawn_step_index=idx,
                        mtime=FIXED_MTIME + idx,
                    )
                    _set_agy_steps(_conv_db_path(agy_home, sid_name), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (3, STEP_GENERIC, STATUS_DONE, None),
                        (4, STEP_GENERIC, STATUS_DONE, None),
                        (5, STEP_GENERIC, STATUS_DONE, None),
                        (6, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                expected_subs = ["sub-a", "sub-b", "sub-c"]
            elif variant == "missing_spawn_idx":
                _write_subagent_meta(sub_dir, "sub-no-idx", role="No Index", mtime=FIXED_MTIME)
                _set_agy_steps(_conv_db_path(agy_home, "sub-no-idx"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                expected_subs = ["sub-no-idx"]
            elif variant == "bool_spawn_idx":
                _write_subagent_meta(
                    sub_dir, "sub-bool-idx", role="Bool Index", spawn_step_index=True, mtime=FIXED_MTIME
                )
                _set_agy_steps(_conv_db_path(agy_home, "sub-bool-idx"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                expected_subs = ["sub-bool-idx"]
            elif variant == "mixed_with_daemon_open_tool":
                daemon_blob = _pb_task_details(
                    task_id="daemon-cron-mix",
                    description="Cron: */10 * * * *, Prompt: watch",
                    is_daemon=True,
                )
                _write_subagent_meta(
                    sub_dir, "sub-mix", role="Mixed Sub", spawn_step_index=3, mtime=FIXED_MTIME
                )
                _set_agy_steps(_conv_db_path(agy_home, "sub-mix"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_RUNNING, daemon_blob),
                        (3, STEP_GENERIC, STATUS_DONE, None),
                        (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                expected_subs = ["sub-mix"]
                expected_bg = {"daemon-cron-mix"}
            else:  # revived_preexisting
                _set_agy_steps(
                    _conv_db_path(agy_home, "sub-pre-park"),
                    [(1, STEP_GENERIC, STATUS_DONE, None), (2, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None)],
                )
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (3, STEP_GENERIC, STATUS_DONE, None),
                        (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                expected_subs = ["sub-pre-park"]

            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0, msg=lambda: (variant, events))
            assert acp_requests(env, acp_sid, "session/cancel") == []
            assert drv.running_subagents() == expected_subs
            assert {t["id"] for t in drv.background_tasks()} == expected_bg
            assert drv.reload_work() == len(expected_subs) + len(expected_bg)
        finally:
            await drv.stop()

    asyncio.run(run())

    if variant == "mixed_with_daemon_open_tool":
        # Open tool call must be closed non-error with 'running in background' chronologically BEFORE assistant text
        msg_events = [e["message"] for e in events if e.get("type") == "message"]
        tr_idx = next(i for i, m in enumerate(msg_events) if m.get("kind") == "tool_result")
        asst_idx = next(
            i for i, m in enumerate(msg_events) if m.get("kind") == "assistant" and "Parked variant" in m.get("text", "")
        )
        assert tr_idx < asst_idx, msg_events
        assert msg_events[tr_idx]["result"] == "running in background"
        assert msg_events[tr_idx]["error"] is False


@pytest.mark.parametrize(
    "guard_case",
    [
        "latest_generic_not_planner",
        "planner_before_spawn",
        "planner_equal_spawn",
        "sub_finished_15_3",
        "sub_finished_17_3",
        "sub_canceled_132_6",
        "sub_error_132_7",
        "sub_killed",
        "preexisting_orphan_only",
        "parent_active_non_bg",
        "parent_missing_task_details",
        "parent_missing_step_type",
        "open_permission",
        "handoff_true",
    ],
)
def test_d5_negative_guards_do_not_park(agy_bg_env, guard_case):
    """D5: all negative guard categories prevent parking a held turn."""
    env, agy_home = agy_bg_env
    acp_sid_fixed = f"acp-g-{guard_case}-{uuid.uuid4().hex[:6]}"
    acp_config(env, fixed_acp_sid=acp_sid_fixed, park_tool_completed=True)
    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid_fixed)

    if guard_case == "preexisting_orphan_only":
        _write_subagent_meta(sub_dir, "sub-orphan", role="Orphan", spawn_step_index=2)
        _set_agy_steps(_conv_db_path(agy_home, "sub-orphan"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])

    cfg = env.config()
    if guard_case == "handoff_true":
        cfg = SessionConfig(
            session_id=cfg.session_id,
            cwd=cfg.cwd,
            serve_socket=cfg.serve_socket,
            handoff=True,
        )
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            db = _conv_db_path(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            await drv.send(f"guard {guard_case} [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            if guard_case == "open_permission":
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
                                "toolCallId": "perm-sub-guard",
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
                await _await(lambda: len(drv.open_questions()) == 1, timeout=3.0)

            # Populate subagent & parent DB per guard_case
            if guard_case == "latest_generic_not_planner":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=835)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (834, STEP_USER_INPUT, STATUS_DONE, None),
                        (835, STEP_GENERIC, STATUS_DONE, None),
                        (836, STEP_GENERIC, STATUS_DONE, None),
                    ],
                )
            elif guard_case == "planner_before_spawn":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=836)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (834, STEP_USER_INPUT, STATUS_DONE, None),
                        (835, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
            elif guard_case == "planner_equal_spawn":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=836)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (834, STEP_USER_INPUT, STATUS_DONE, None),
                        (836, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
            elif guard_case in ("sub_finished_15_3", "sub_finished_17_3", "sub_canceled_132_6", "sub_error_132_7"):
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=2)
                term_map = {
                    "sub_finished_15_3": (STEP_PLANNER_RESPONSE, STATUS_DONE),
                    "sub_finished_17_3": (STEP_TERMINAL_17, STATUS_DONE),
                    "sub_canceled_132_6": (STEP_GENERIC, STATUS_CANCELED),
                    "sub_error_132_7": (STEP_GENERIC, STATUS_ERROR),
                }
                st_type, st_val = term_map[guard_case]
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, st_type, st_val, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
            elif guard_case == "sub_killed":
                _write_subagent_meta(sub_dir, "sub-g", state="SUBAGENT_STATE_KILLED", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
            elif guard_case == "preexisting_orphan_only":
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
            elif guard_case == "parent_active_non_bg":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None),
                    ],
                )
            elif guard_case == "parent_missing_task_details":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_db_steps(db, [(1, STATUS_DONE), (2, STATUS_DONE), (3, STATUS_DONE)])
            elif guard_case == "parent_missing_step_type":
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_no_step_type_steps(db, [(1, STATUS_DONE, None), (2, STATUS_DONE, None), (3, STATUS_DONE, None)])
            elif guard_case in ("open_permission", "handoff_true"):
                _write_subagent_meta(sub_dir, "sub-g", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-g"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )

            await asyncio.sleep(0.28)
            assert drv.busy is True, f"guard {guard_case} unexpectedly parked! events={events}"
            assert IDLE_STATUS not in events, f"guard {guard_case} emitted idle: {events}"

            if guard_case == "open_permission":
                await drv.answer("perm-sub-guard", {"0": "Allow"})
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked"})
            await _await(lambda: IDLE_STATUS in events, timeout=5.0)
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d5_negative_guard_interrupt_prevents_park(agy_bg_env):
    """D5: once interrupt() is called on an active turn, satisfying subagent park conditions must NOT park it."""
    env, agy_home = agy_bg_env
    acp_config(env, park_tool_completed=True, park_cancel_hold=True)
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

            await drv.send("interrupt before park [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            await drv.interrupt()
            await _await(lambda: len(acp_requests(env, acp_sid, "session/cancel")) == 1)

            # Now satisfy park condition while cancel reply is still held -> MUST NOT park
            _write_subagent_meta(sub_dir, "sub-int-guard", spawn_step_index=2)
            _set_agy_steps(_conv_db_path(agy_home, "sub-int-guard"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await asyncio.sleep(0.25)
            assert drv.busy is True, events
            assert IDLE_STATUS not in events, events

            # Release cancelled reply -> ends cleanly with zero errors
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            assert _error_events(events) == []
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D6: Superseding, autonomous wakeup/re-park, 1-poll OOB grace, and lifecycle


def test_d6_supersede_prequeued_send_peer_and_usage_reconciliation(agy_bg_env):
    """D6: pre-queued prompt immediately supersedes on subagent park without idle or session/cancel;
    incoming send() and peer() supersede while keeping running subagent in background_tasks();
    delayed Turn 1 resolution reconciles usage with zero double-counting and no spurious idle/error."""
    env, agy_home = agy_bg_env
    acp_config(
        env,
        park_tool_completed=True,
        park_supersede_delay=0.12,
        prompt_usages={
            "1": {"inputTokens": 300, "outputTokens": 50, "cachedReadTokens": 20, "totalTokens": 370},
            "2": {"inputTokens": 400, "outputTokens": 80, "cachedReadTokens": 30, "totalTokens": 510},
        },
    )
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

            # Part 1: Turn 1 with usage steps + pre-queued prompt u1 [hold] BEFORE Turn 1 parks
            await drv.send_with_ref("turn 1 [park_bg]", [], ref="u0")
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "usage_step", "step": 1, "model": "gemini-4-neon-high", "input_tokens": 120, "output_tokens": 20, "cache_read_tokens": 10},
            )
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "usage_step", "step": 2, "model": "gemini-4-neon-high", "input_tokens": 180, "output_tokens": 30, "cache_read_tokens": 10},
            )

            await drv.send_with_ref("prequeued turn 2 [hold]", [], ref="u1")

            _write_subagent_meta(sub_dir, "sub-sup", role="Supersede Worker", spawn_step_index=2, mtime=FIXED_MTIME)
            _set_agy_steps(_conv_db_path(agy_home, "sub-sup"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )

            # Turn 2 must start immediately without emitting idle or session/cancel
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2, timeout=5.0)
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "usage_step", "step": 4, "model": "gemini-4-neon-high", "input_tokens": 150, "output_tokens": 25, "cache_read_tokens": 5},
            )
            # Wait past Turn 1's delayed resolution while Turn 2 is held -> no premature idle or error
            await asyncio.sleep(0.24)
            assert drv.busy is True
            assert IDLE_STATUS not in events, events
            assert _error_events(events) == []
            assert acp_requests(env, acp_sid, "session/cancel") == []
            assert drv.running_subagents() == ["sub-sup"]
            assert drv.background_tasks() == []

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)

            # Check cumulative usage after Turn 1 + Turn 2 (no double-counting)
            assert _usage_only_totals(agy_jsonl(env.state, cfg.session_id)) == {
                "input": 700,
                "output": 130,
                "cache_read": 50,
            }

            # Part 2: Park Turn 3 -> supersede via send() -> park Turn 4 -> supersede via peer()
            events.clear()
            await drv.send("turn 3 [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 3)
            await _await(lambda: any(e.get("type") == "delta" and "turn 3" in e.get("text", "") for e in events))
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (5, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            events.clear()

            await drv.send("turn 4 via send [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 4, timeout=5.0)
            await _await(lambda: any(e.get("type") == "delta" and "turn 4 via send" in e.get("text", "") for e in events))
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (6, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            assert drv.running_subagents() == ["sub-sup"]
            assert drv.background_tasks() == []
            events.clear()

            await drv.peer("turn 5 via peer", {"from": "lead", "kind": "ask", "id": "m1"})
            await _await(
                lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 5 and events[-1:] == [IDLE_STATUS],
                timeout=5.0,
            )
            assert drv.running_subagents() == ["sub-sup"]
            assert drv.background_tasks() == []
            assert acp_requests(env, acp_sid, "session/cancel") == []
            assert _error_events(events) == []
            inbox = acp_inbox(env, cfg.session_id)
            assert inbox[:4] == [
                "turn 1 [park_bg]",
                "prequeued turn 2 [hold]",
                "turn 3 [park_bg]",
                "turn 4 via send [park_bg]",
            ], inbox
            assert len(inbox) == 5 and "turn 5 via peer" in inbox[4], inbox
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d6_autonomous_wakeup_repark_and_clean_end_turn(agy_bg_env):
    """D6: parked on 2 subagents (sub-1, sub-2) -> sub-1 finishes & agy wakes natively inside prompt #1 ->
    re-parks on sub-2 -> sub-2 finishes & prompt #1 resolves cleanly with end_turn -> background_tasks: []
    and reload_work: 0 emitted BEFORE idle, with zero spurious SUBAGENT_WAKE_PROMPT afterward."""
    env, agy_home = agy_bg_env
    acp_config(env, park_tool_completed=True, park_text="Spawned sub-1 and sub-2.")
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-1")
            sub2_db = _conv_db_path(agy_home, "sub-2")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            # Park Turn 1 on sub-1 and sub-2
            await drv.send("spawn two [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            _write_subagent_meta(sub_dir, "sub-1", role="Sub One", spawn_step_index=3, mtime=FIXED_MTIME)
            _write_subagent_meta(sub_dir, "sub-2", role="Sub Two", spawn_step_index=3, mtime=FIXED_MTIME + 1.0)
            _set_agy_steps(sub1_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(sub2_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (3, STEP_GENERIC, STATUS_DONE, None),
                    (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            assert drv.running_subagents() == ["sub-1", "sub-2"]
            assert drv.background_tasks() == []
            events.clear()

            # sub-1 finishes and agy wakes natively inside prompt #1
            _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Sub-1 done, still waiting on sub-2."}}
                    ],
                },
            )
            await _await(lambda: drv.busy is True, timeout=5.0)

            # Parent finishes new PLANNER_RESPONSE DONE while sub-2 is still running -> re-parks on sub-2
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (3, STEP_GENERIC, STATUS_DONE, None),
                    (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    (5, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            assert drv.running_subagents() == ["sub-2"]
            assert drv.background_tasks() == []
            events.clear()

            # sub-2 finishes and agy wakes natively then resolves prompt #1 cleanly with end_turn
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All subagents complete."}}
                    ],
                },
            )
            await _await(lambda: drv.busy is True, timeout=5.0)
            _set_agy_steps(sub2_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "stop_reason": "end_turn"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)

            # running_subagents: [] and reload_work: 0 MUST precede final status: idle
            idle_pos = len(events) - 1
            sub_empty_pos = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": []})
            rw_zero_pos = next(i for i, e in enumerate(events) if e == {"type": "reload_work", "count": 0})
            assert sub_empty_pos < rw_zero_pos < idle_pos, events
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0

            # Subsequent polls MUST NOT fire any spurious SUBAGENT_WAKE_PROMPT
            await asyncio.sleep(0.25)
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1, _prompt_texts(env, acp_sid)
            assert _error_events(events) == []
        finally:
            await drv.stop()

    asyncio.run(run())

    reader, _ = _chat_and_turn(agy_jsonl(env.state, cfg.session_id))
    asst_texts = [it["text"] for it in reader.items if it.get("kind") == "assistant"]
    assert any("Sub-1 done, still waiting on sub-2." in t for t in asst_texts), asst_texts
    assert any("All subagents complete." in t for t in asst_texts), asst_texts


@pytest.mark.parametrize("trigger", ["new_tool_call", "permission_request", "db_active_non_bg"])
def test_d6_autonomous_wakeup_triggers_tool_permission_and_db_active(agy_bg_env, trigger, monkeypatch):
    """D6, D7, D8: while parked on a running subagent, new tool_call, session/request_permission, or parent DB
    active_non_bg > 0 each unpark to busy and complete cleanly with zero spurious SUBAGENT_WAKE_PROMPT."""
    env, agy_home = agy_bg_env
    acp_config(env, park_tool_completed=True)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            sub_db = _conv_db_path(agy_home, "sub-trig")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            await drv.send("park sub [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            _write_subagent_meta(sub_dir, "sub-trig", role="Trigger Sub", spawn_step_index=2)
            _set_agy_steps(sub_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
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
                                "toolCallId": "tc-sub-wake",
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
                _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                await asyncio.to_thread(
                    acp_op,
                    env,
                    acp_sid,
                    {
                        "op": "finish_parked",
                        "notifications": [
                            {"sessionUpdate": "tool_call_update", "toolCallId": "tc-sub-wake", "status": "completed", "rawOutput": "woke\n"}
                        ],
                        "text": "woke via tool",
                    },
                )
            elif trigger == "permission_request":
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
                                "toolCallId": "tc-sub-perm",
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
                await _await(lambda: drv.busy is True and len(drv.open_questions()) == 1, timeout=5.0)
                await drv.answer("tc-sub-perm", {"0": "Allow"})
                collecting = asyncio.Event()
                resume = asyncio.Event()
                snapshot = drv._snapshot_finished_subagents

                async def pause_snapshot():
                    """Hold the turn open while the completed child is still visible to wakeup polling."""
                    collecting.set()
                    await resume.wait()
                    await snapshot()

                monkeypatch.setattr(drv, "_snapshot_finished_subagents", pause_snapshot)
                _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                try:
                    await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "text": "woke via perm"})
                    await asyncio.wait_for(collecting.wait(), timeout=5.0)
                    assert not drv._is_idle_for_wakeup()
                    assert len(acp_requests(env, acp_sid, "session/prompt")) == 1
                finally:
                    resume.set()
            else:  # db_active_non_bg
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                        (4, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None),
                    ],
                )
                await _await(lambda: {"type": "status", "busy": True, "phase": "model"} in events, timeout=5.0)
                _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                _set_agy_steps(
                    db,
                    [
                        (1, STEP_USER_INPUT, STATUS_DONE, None),
                        (2, STEP_GENERIC, STATUS_DONE, None),
                        (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                        (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                    ],
                )
                await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "text": "woke via db"})

            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            await asyncio.sleep(0.22)
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            assert drv.reload_work() == 0
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1
            assert _error_events(events) == []
        finally:
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("oob_kind", ["explicit_high_message", "all_subagents_finished"])
def test_d6_oob_grace_native_wakeup_suppresses_fallback(agy_bg_env, monkeypatch, oob_kind):
    """D6: 1-poll OOB grace while parked — on the first poll observing an actionable OOB wakeup
    (explicit HIGH message or all subagents finished), driver does NOT enqueue a wakeup prompt and
    preserves reload_work >= 1; if agy wakes natively before poll 2, zero OOB/SUBAGENT_WAKE_PROMPT
    is sent and no <task-notification> is written."""
    env, agy_home = agy_bg_env
    # Use a 0.25s poll period so the 1-poll grace window after poll 1 is cleanly observable with zero flake.
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.25)
    monkeypatch.setattr(antigravity, "PARK_SETTLE_SECONDS", 0.05)
    acp_config(env, park_tool_completed=True)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-g1")
            sub2_db = _conv_db_path(agy_home, "sub-g2")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            await drv.send("park grace [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            _write_subagent_meta(sub_dir, "sub-g1", role="Grace One", spawn_step_index=2)
            _set_agy_steps(sub1_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            if oob_kind == "explicit_high_message":
                _write_subagent_meta(sub_dir, "sub-g2", role="Grace Two", spawn_step_index=2)
                _set_agy_steps(sub2_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            events.clear()

            # Trigger OOB wakeup condition and detect the exact tick poll 1 completes via running_subagents change
            if oob_kind == "explicit_high_message":
                _write_message(
                    msg_dir,
                    undel_dir,
                    "m-sub-g1",
                    priority="MESSAGE_PRIORITY_HIGH",
                    sender="sub-g1",
                    content="Sub-g1 reporting result via send_message",
                )
                _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                await _await(
                    lambda: drv.running_subagents() == ["sub-g2"],
                    timeout=3.0,
                )
            else:
                _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                await _await(lambda: drv.running_subagents() == [], timeout=3.0)

            await _await(lambda: drv._parked_oob_grace_rpc is not None, timeout=3.0)

            # Poll 1 just ran: grace MUST have suppressed prompt #2 and kept reload_work >= 1
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1, _prompt_texts(env, acp_sid)
            assert drv.reload_work() >= 1

            # Simulate agy waking natively inside prompt #1 before poll 2 arrives
            if oob_kind == "explicit_high_message":
                (undel_dir / "m-sub-g1").unlink(missing_ok=True)
                _set_agy_steps(sub2_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Handled natively."}}
                    ],
                },
            )
            await _await(lambda: drv.busy is True, timeout=3.0)
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "stop_reason": "end_turn"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)

            # Wait past another full poll period -> ZERO fallback wakeup prompt ever sent
            await asyncio.sleep(0.35)
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1, _prompt_texts(env, acp_sid)
            assert drv.reload_work() == 0
        finally:
            await drv.stop()

    asyncio.run(run())

    records = read_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert not any(
        "<task-notification>" in json.dumps(rec) for rec in records
    ), f"unexpected <task-notification> written on native wakeup: {records}"


@pytest.mark.parametrize("oob_kind", ["explicit_high_message", "all_subagents_finished"])
def test_d6_oob_grace_fallback_fires_on_second_poll_even_with_usage_update(agy_bg_env, monkeypatch, oob_kind):
    """D6: if agy does NOT wake natively by the 2nd poll (even if a non-unparking usage_update arrives
    meanwhile), fallback wakeup fires once on poll 2, superseding _parked_rpc without session/cancel."""
    env, agy_home = agy_bg_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.15)
    monkeypatch.setattr(antigravity, "PARK_SETTLE_SECONDS", 0.05)
    acp_config(env, park_tool_completed=True)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-fb1")
            sub2_db = _conv_db_path(agy_home, "sub-fb2")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            await drv.send("park fallback [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            _write_subagent_meta(sub_dir, "sub-fb1", role="Fallback One", spawn_step_index=2)
            _set_agy_steps(sub1_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            if oob_kind == "explicit_high_message":
                _write_subagent_meta(sub_dir, "sub-fb2", role="Fallback Two", spawn_step_index=2)
                _set_agy_steps(sub2_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            events.clear()

            # Trigger OOB condition and wait for poll 1 to observe it
            if oob_kind == "explicit_high_message":
                expected_prompt = OOB_WAKE_PROMPT
                _write_message(
                    msg_dir,
                    undel_dir,
                    "m-fb1",
                    priority="MESSAGE_PRIORITY_HIGH",
                    sender="sub-fb1",
                    content="Fallback message",
                )
                _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                await _await(
                    lambda: drv.running_subagents() == ["sub-fb2"],
                    timeout=3.0,
                )
            else:
                expected_prompt = SUBAGENT_WAKE_PROMPT
                _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
                await _await(lambda: drv.running_subagents() == [], timeout=3.0)

            await _await(lambda: drv._parked_oob_grace_rpc is not None, timeout=3.0)

            # Immediately after poll 1: suppressed by 1-poll grace
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1

            # Emit a non-unparking usage_update during the grace window -> must NOT reset grace
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "emit", "notifications": [{"sessionUpdate": "usage_update", "used": 500, "size": 100000}]},
                False,
            )

            # Poll 2 fires fallback once, superseding _parked_rpc without session/cancel
            await _await(
                lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2 and not drv.busy,
                timeout=3.0,
                msg=lambda: (_prompt_texts(env, acp_sid), events),
            )
            assert _prompt_texts(env, acp_sid)[1] == expected_prompt
            assert acp_requests(env, acp_sid, "session/cancel") == []

            # No duplicate fallback on subsequent polls
            await asyncio.sleep(0.32)
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 2
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d6_interrupt_parked_clears_oob_grace_and_blocks_wakeup_until_cancel_resolves(agy_bg_env, monkeypatch):
    """D6: interrupt() on a parked turn sets _parked_rpc.interrupted, clears _parked_oob_grace_rpc,
    and prevents _is_idle_for_wakeup() from superseding the interrupted parked turn with an OOB wakeup
    before session/cancel resolves."""
    env, agy_home = agy_bg_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.2)
    monkeypatch.setattr(antigravity, "PARK_SETTLE_SECONDS", 0.05)
    acp_config(env, park_tool_completed=True, park_cancel_hold=True)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-ig1")
            sub2_db = _conv_db_path(agy_home, "sub-ig2")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            await drv.send("park interrupt grace [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in events))

            _write_subagent_meta(sub_dir, "sub-ig1", role="Int Grace One", spawn_step_index=2)
            _write_subagent_meta(sub_dir, "sub-ig2", role="Int Grace Two", spawn_step_index=2)
            _set_agy_steps(sub1_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(sub2_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                db,
                [
                    (1, STEP_USER_INPUT, STATUS_DONE, None),
                    (2, STEP_GENERIC, STATUS_DONE, None),
                    (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None),
                ],
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)
            events.clear()

            # Arm the 1-poll OOB grace on _parked_rpc
            _write_message(
                msg_dir,
                undel_dir,
                "m-sub-ig1",
                priority="MESSAGE_PRIORITY_HIGH",
                sender="sub-ig1",
                content="Sub-ig1 result",
            )
            _set_agy_steps(sub1_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: drv.running_subagents() == ["sub-ig2"],
                timeout=3.0,
            )
            await _await(lambda: drv._parked_oob_grace_rpc is not None, timeout=3.0)
            assert drv._parked_rpc is not None
            assert drv._parked_oob_grace_rpc is drv._parked_rpc

            # Interrupt while parked (cancel reply is held by park_cancel_hold)
            await drv.interrupt()
            await _await(lambda: len(acp_requests(env, acp_sid, "session/cancel")) == 1, timeout=3.0)
            assert drv._parked_rpc is not None
            assert drv._parked_rpc.interrupted is True
            assert drv._parked_oob_grace_rpc is None
            assert drv._is_idle_for_wakeup() is False

            # Across subsequent polls while session/cancel is still pending (with an undelivered
            # HIGH message and all subagents finished), no OOB wakeup supersedes the interrupted turn.
            _set_agy_steps(sub2_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await asyncio.sleep(0.5)
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1, _prompt_texts(env, acp_sid)
            assert drv._parked_rpc is not None and drv._parked_rpc.interrupted is True
            assert drv._parked_oob_grace_rpc is None
            assert drv._is_idle_for_wakeup() is False

            # Release the held cancel reply -> resolves cleanly without error
            (undel_dir / "m-sub-ig1").unlink(missing_ok=True)
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked"})
            await _await(lambda: drv._parked_rpc is None, timeout=5.0)
            assert drv.busy is False
            assert _error_events(events) == []
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d6_lifecycle_interrupt_stop_resume_and_unexpected_exit_while_parked(agy_bg_env):
    """D6: while parked on running subagent(s), interrupt() sends session/cancel with no error on 'cancelled';
    stop(), resume(), and unexpected exit (with superseded RPC pending) clean up with background_tasks: []
    before reload_work: 0 and zero unretrieved-Future loop exceptions."""
    env, agy_home = agy_bg_env

    async def run():
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict] = []
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
        try:
            # 1. interrupt() while parked on subagent -> session/cancel, no error on 'cancelled'
            acp_config(env, park_tool_completed=True)
            ev1: list[dict] = []
            cfg1 = env.config()
            drv1 = AntigravityDriver(ev1.append)
            await drv1.start(cfg1)
            try:
                acp1 = acp_sid_of(env, cfg1.session_id)
                _, _, sub_dir1, _ = _brain_dirs(agy_home, acp1)
                await _await(lambda: IDLE_STATUS in ev1)
                ev1.clear()
                await drv1.send("park int [park_bg]", [])
                await _await(lambda: len(acp_requests(env, acp1, "session/prompt")) == 1)
                await _await(lambda: any(e.get("type") == "delta" for e in ev1))
                _write_subagent_meta(sub_dir1, "sub-int", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-int"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    _conv_db_path(agy_home, acp1),
                    [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None), (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
                )
                await _await(lambda: ev1[-1:] == [IDLE_STATUS], timeout=5.0)
                ev1.clear()

                await drv1.interrupt()
                await _await(lambda: len(acp_requests(env, acp1, "session/cancel")) == 1, timeout=5.0)
                await asyncio.sleep(0.12)
                assert drv1.busy is False
                assert _error_events(ev1) == []
            finally:
                await drv1.stop()

            # 2. stop() while parked on subagent -> background_tasks: [] before reload_work: 0
            ev2: list[dict] = []
            cfg2 = env.config()
            drv2 = AntigravityDriver(ev2.append)
            await drv2.start(cfg2)
            acp2 = acp_sid_of(env, cfg2.session_id)
            _, _, sub_dir2, _ = _brain_dirs(agy_home, acp2)
            await _await(lambda: IDLE_STATUS in ev2)
            ev2.clear()
            await drv2.send("park stop [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp2, "session/prompt")) == 1)
            await _await(lambda: any(e.get("type") == "delta" for e in ev2))
            _write_subagent_meta(sub_dir2, "sub-stop", spawn_step_index=2)
            _set_agy_steps(_conv_db_path(agy_home, "sub-stop"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(
                _conv_db_path(agy_home, acp2),
                [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None), (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
            )
            await _await(lambda: ev2[-1:] == [IDLE_STATUS], timeout=5.0)
            ev2.clear()

            await drv2.stop()
            assert drv2.running_subagents() == []
            assert drv2.background_tasks() == []
            assert _error_events(ev2) == []
            sub_i = next(i for i, e in enumerate(ev2) if e == {"type": "running_subagents", "ids": []})
            rw_i = next(i for i in range(sub_i + 1, len(ev2)) if ev2[i] == {"type": "reload_work", "count": 0})
            assert sub_i < rw_i, ev2

            # 3. resume() while parked on subagent -> restarts cleanly with empty background_tasks
            ev3: list[dict] = []
            cfg3 = env.config()
            drv3 = AntigravityDriver(ev3.append)
            await drv3.start(cfg3)
            try:
                acp3 = acp_sid_of(env, cfg3.session_id)
                _, _, sub_dir3, _ = _brain_dirs(agy_home, acp3)
                await _await(lambda: IDLE_STATUS in ev3)
                ev3.clear()
                await drv3.send("park resume [park_bg]", [])
                await _await(lambda: len(acp_requests(env, acp3, "session/prompt")) == 1)
                await _await(lambda: any(e.get("type") == "delta" for e in ev3))
                _write_subagent_meta(sub_dir3, "sub-res", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-res"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    _conv_db_path(agy_home, acp3),
                    [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None), (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
                )
                await _await(lambda: ev3[-1:] == [IDLE_STATUS], timeout=5.0)
                await drv3.resume(cfg3.session_id)
                assert drv3.running_subagents() == []
                assert drv3.background_tasks() == []
                assert acp_starts(env, cfg3.session_id) == ["new", "resume"]
                ev3.clear()
                await drv3.send("after resume", [])
                await _await(lambda: ev3[-1:] == [IDLE_STATUS], timeout=5.0)
                assert _error_events(ev3) == []
            finally:
                await drv3.stop()

            # 4. Unexpected exit while parked on subagent with a held superseded RPC pending
            acp_config(env, park_tool_completed=True, park_hold_superseded=True)
            ev4: list[dict] = []
            cfg4 = env.config()
            drv4 = AntigravityDriver(ev4.append)
            await drv4.start(cfg4)
            try:
                acp4 = acp_sid_of(env, cfg4.session_id)
                _, _, sub_dir4, _ = _brain_dirs(agy_home, acp4)
                db4 = _conv_db_path(agy_home, acp4)
                await _await(lambda: IDLE_STATUS in ev4)
                ev4.clear()

                await drv4.send("crash t1 [park_bg]", [])
                await _await(lambda: len(acp_requests(env, acp4, "session/prompt")) == 1)
                await _await(lambda: any(e.get("type") == "delta" for e in ev4))
                _write_subagent_meta(sub_dir4, "sub-crash", spawn_step_index=2)
                _set_agy_steps(_conv_db_path(agy_home, "sub-crash"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
                _set_agy_steps(
                    db4,
                    [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None), (3, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
                )
                await _await(lambda: ev4[-1:] == [IDLE_STATUS], timeout=5.0)

                await drv4.send("crash t2 [park_bg]", [])
                await _await(lambda: len(acp_requests(env, acp4, "session/prompt")) == 2)
                await _await(lambda: any(e.get("type") == "delta" and "crash t2" in e.get("text", "") for e in ev4))
                _set_agy_steps(
                    db4,
                    [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None), (4, STEP_PLANNER_RESPONSE, STATUS_DONE, None)],
                )
                await _await(lambda: ev4[-1:] == [IDLE_STATUS], timeout=5.0)
                ev4.clear()

                await asyncio.to_thread(acp_op, env, acp4, {"op": "exit", "code": 1})
                await _await(lambda: any(e.get("type") == "error" and e.get("ended") for e in ev4), timeout=5.0)
                await asyncio.sleep(0.1)
                errs = _error_events(ev4)
                assert len(errs) == 1 and errs[0].get("ended") is True, errs
                assert drv4.running_subagents() == []
                assert drv4.background_tasks() == []
                sub_pos = next(i for i, e in enumerate(ev4) if e == {"type": "running_subagents", "ids": []})
                rw_pos = next(i for i in range(sub_pos + 1, len(ev4)) if ev4[i] == {"type": "reload_work", "count": 0})
                assert sub_pos < rw_pos, ev4
                assert drv4.busy is False and drv4.phase == "idle"
            finally:
                await drv4.stop()

            gc.collect()
            await asyncio.sleep(0.05)
            assert loop_exceptions == [], loop_exceptions
        finally:
            loop.set_exception_handler(prev_handler)

    asyncio.run(run())


# ---- D7: Frontend rendering and end-to-end serve / board / Doing / Starred / Live / Chat


@needs_node
def test_d7_frontend_activity_parts_and_session_status_info_subagents():
    """D7: frontend activityParts and sessionStatusInfo render 1 running subagent and 3 running subagents
    with exact wording and tips (zero frontend source changes)."""
    script = (
        f"const ACTIVITY_TS = {json.dumps(str(SESSIONS_DIR / 'activity.ts'))};\n"
        f"const MODEL_TS = {json.dumps(str(SESSIONS_DIR / 'model.ts'))};\n"
        + NODE_PREAMBLE
        + r"""
const { activityParts } = loadModule(ACTIVITY_TS);
const { sessionStatusInfo } = loadModule(MODEL_TS);

const since = "2026-12-13T10:00:00.000Z";
const now = Date.parse("2026-12-13T10:00:42.000Z");
const idle = { kind: "idle", tool: null, input: null, since, phase: "idle" };

const sub1 = {
  id: "subagent:s1",
  kind: "subagent",
  command: "Pre-LI Full-Name Implementer",
  waits_for: null,
  started_at: since,
};
const sub2 = {
  id: "subagent:s2",
  kind: "subagent",
  command: "Regression Test Writer (test-writer)",
  waits_for: null,
  started_at: since,
};
const sub3 = {
  id: "subagent:s3",
  kind: "subagent",
  command: "Spec Reviewer",
  waits_for: null,
  started_at: since,
};

function makeSess(bgTasks) {
  return {
    name: "agy-w1",
    id: "id-agy-w1",
    driver: "antigravity",
    role: "worker",
    screen: "flotilla_agy-w1",
    dir: "/work/agy-w1",
    started: since,
    running: true,
    status: "idle",
    session_id: "sid-agy-w1",
    capabilities: { streaming: true, images: true, questions: true, subagents: false, delegates: true, interrupt: true },
    harness: { state: "current", behind: 0, since: null, loaded: null },
    usage: {
      busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0,
      tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 },
      cost_usd: null,
    },
    attention: [],
    activity: idle,
    flags: [],
    claude_name: null,
    model: "gemini-2.5-pro",
    effort: null,
    workspaces: [],
    notes: [],
    context: null,
    summary: "",
    compactions: 0,
    background_tasks: bgTasks,
    runs: [],
    parent: null,
    title: null,
    isolated: false,
    notify_parent: false,
  };
}

const info1 = sessionStatusInfo(makeSess([sub1]));
const info3 = sessionStatusInfo(makeSess([sub1, sub2, sub3]));

console.log(JSON.stringify({
  act1: activityParts(idle, now, [sub1]),
  act3: activityParts(idle, now, [sub1, sub2, sub3]),
  info1: { label: info1.label, tips: info1.tips },
  info3: { label: info3.label, tips: info3.tips },
}));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got["act1"] == {"words": "subagent: Pre-LI Full-Name Implementer", "time": "42 s"}, got
    assert got["info1"]["label"] == "idle · waiting on 1 background task", got
    assert got["info1"]["tips"] == ["subagent: Pre-LI Full-Name Implementer"], got

    assert got["act3"] == {"words": "waiting on 3 background tasks", "time": "42 s"}, got
    assert got["info3"]["label"] == "idle · waiting on 3 background tasks", got


@needs_screen
def test_d7_e2e_serve_board_doing_starred_live_chat_and_send_parked_on_subagent(sdk, monkeypatch):
    """D7: end-to-end through flotilla serve, an Antigravity session parked on a running subagent reports
    status=='idle', activity.phase=='idle', and exact subagent background_tasks on /api/board, /doing,
    /starred, and /live; flushed reply appears in /chat with no open tools; POST /send delivers immediately
    (waiting_behind is None) with zero session/cancel requests."""
    agy_home = sdk.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    install_acp_fake(sdk)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    start(
        sdk,
        FLOTILLA_AGY_HOME=str(agy_home),
        FLOTILLA_AGY_DB_POLL_SECONDS="0.1",
        FLOTILLA_AGY_PARK_SETTLE_SECONDS="0.05",
    )

    acp_config(
        sdk,
        park_tool_name="invoke_subagent",
        park_tool_title="Invoke subagent",
        park_tool_kind="other",
        park_tool_input={"Role": "Pre-LI Full-Name Implementer"},
        park_tool_completed=True,
        park_text="Subagent dispatched on e2e board.",
        park_auto_db=[
            [1, STEP_USER_INPUT, STATUS_DONE, None],
            [2, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
            [3, STEP_GENERIC, STATUS_DONE, None],
            [4, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
        ],
    )

    n, sid = sdk_new(sdk, "--driver", "antigravity")
    acp_sid = acp_sid_of(sdk, sid)
    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

    live = Live(sdk, n)
    try:
        assert live.resp.status == 200
        _write_subagent_meta(
            sub_dir,
            "sub-1",
            role="Pre-LI Full-Name Implementer",
            type_name="implementer",
            spawn_step_index=3,
            mtime=FIXED_MTIME,
        )
        _set_agy_steps(_conv_db_path(agy_home, "sub-1"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])

        st_send, body_send = post(sdk, f"/api/sessions/{n}/send", {"text": "dispatch subagent [park_bg]"})
        assert st_send == 200, body_send

        def parked_on_board() -> bool:
            s = sdk.board()["sessions"].get(n) or {}
            act = s.get("activity") or {}
            if not (
                s.get("status") == "idle"
                and act.get("phase") == "subagents"
                and act.get("names") == ["Pre-LI Full-Name Implementer"]
                and s.get("background_tasks") == []
            ):
                return False
            items = sdk.get_json(f"/api/sessions/{n}/chat")["items"]
            return any(
                it.get("kind") == "assistant" and "Subagent dispatched on e2e board." in it.get("text", "")
                for it in items
            )

        assert wait_for(parked_on_board, timeout=15, interval=0.1), sdk.board()["sessions"][n]

        # 1. GET /api/board
        board_sess = sdk.board()["sessions"][n]
        assert board_sess["status"] == "idle"
        assert board_sess["activity"]["phase"] == "subagents"
        assert board_sess["activity"]["names"] == ["Pre-LI Full-Name Implementer"]
        assert board_sess["background_tasks"] == []

        # 2. GET /api/sessions/<name>/doing
        doing_res = sdk.get_json(f"/api/sessions/{n}/doing")
        assert doing_res["activity"]["phase"] == "subagents", doing_res
        assert doing_res["activity"]["names"] == ["Pre-LI Full-Name Implementer"], doing_res
        assert doing_res["background_tasks"] == [], doing_res
        assert [s["id"] for s in doing_res["subagents"]] == ["sub-1"], doing_res
        assert doing_res["subagents"][0]["description"] == "Pre-LI Full-Name Implementer", doing_res

        # 3. GET /api/starred
        starred_res = sdk.get_json("/api/starred")
        card = cards_by_name(starred_res)[n]
        assert card["status"] == "idle", card
        assert card["background_tasks"] == [], card
        assert [s["id"] for s in card["subagents"]] == ["sub-1"], card

        # 4. GET /api/sessions/<name>/live (idle status delivered; zero subagent entries in background_tasks)
        assert wait_for(
            lambda: any(
                isinstance(d, dict) and d.get("type") == "status" and d.get("busy") is False and d.get("phase") == "idle"
                for d in live.data()
            ),
            timeout=10,
            interval=0.1,
        ), live.data()
        bg_live = [d for d in live.data() if isinstance(d, dict) and d.get("type") == "background_tasks"]
        assert all(d.get("tasks") == [] for d in bg_live), bg_live

        # 5. GET /api/sessions/<name>/chat has flushed reply and no open tools
        chat_res = sdk.get_json(f"/api/sessions/{n}/chat")
        items = chat_res["items"]
        assert any(
            it.get("kind") == "assistant" and "Subagent dispatched on e2e board." in it.get("text", "") for it in items
        ), items
        tool_items = [it for it in items if it.get("kind") == "tool"]
        assert len(tool_items) == 1, tool_items
        assert tool_items[0].get("result") is not None and tool_items[0].get("error") is False, tool_items

        # 6. POST /api/sessions/<name>/send delivers immediately (waiting_behind is None, zero session/cancel)
        st2, b2 = post(sdk, f"/api/sessions/{n}/send", {"text": "follow up while subagent parked"})
        assert st2 == 200, b2
        assert wait_for(
            lambda: any(
                it.get("kind") == "assistant" and "ack: follow up while subagent parked" in it.get("text", "")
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


# ---- D8: Property tests (Hypothesis)


_ARB_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40)
_FIELD_VAL = st.one_of(
    _ARB_TEXT,
    st.none(),
    st.integers(-100, 100),
    st.booleans(),
    st.lists(st.text(max_size=5), max_size=3),
)
_DESC_STRATEGY = st.one_of(
    st.none(),
    st.integers(-100, 100),
    st.booleans(),
    _ARB_TEXT,
    st.lists(_FIELD_VAL, max_size=3),
    st.dictionaries(
        keys=st.sampled_from(["role", "typeName", "extra"]),
        values=_FIELD_VAL,
        max_size=3,
    ),
)
_SUB_ID_STRATEGY = st.one_of(
    st.just(""),
    st.text(alphabet=" \t\n\r\x0b\x0c", min_size=1, max_size=8),
    _ARB_TEXT,
)


@given(descriptor=_DESC_STRATEGY, sub_id=_SUB_ID_STRATEGY)
def test_d8_property_format_agy_subagent_label(descriptor, sub_id):
    """D8: format_agy_subagent_label never raises over arbitrary descriptors and sub_ids (including
    whitespace-only), always returns a non-empty single-line trimmed string, never duplicates typeName
    case-insensitively when present in role, and falls back to ' '.join(sub_id.split())[:8].strip() or 'subagent'."""
    out = format_agy_subagent_label(descriptor, sub_id)
    assert isinstance(out, str)
    assert len(out) > 0
    assert "\n" not in out and "\r" not in out
    assert out == out.strip()
    assert out == " ".join(out.split())

    role = ""
    type_name = ""
    if isinstance(descriptor, dict):
        raw_role = descriptor.get("role")
        raw_type = descriptor.get("typeName")
        if isinstance(raw_role, str):
            role = " ".join(raw_role.split())
        if isinstance(raw_type, str):
            type_name = " ".join(raw_type.split())

    if role and type_name:
        if type_name.lower() in role.lower():
            assert out == role
        else:
            assert out == f"{role} ({type_name})"
    elif role:
        assert out == role
    elif type_name:
        assert out == type_name
    else:
        expected_fallback = " ".join(sub_id.split())[:8].strip() or "subagent"
        assert out == expected_fallback


@given(
    transitions=st.lists(
        st.tuples(
            st.integers(0, 3),  # O_extra
            st.integers(0, 3),  # B_db
            st.integers(0, 3),  # B_sub
            st.integers(0, 2),  # D
        ),
        min_size=1,
        max_size=25,
    )
)
def test_d8_property_runner_link_reload_work_conservation(transitions):
    """D8: over arbitrary (O_extra, B_db, B_sub, D) transition sequences (including B_sub finishing into
    O_extra and waking to 0) emitted in background_tasks-before-forced-reload_work order through
    RunnerLink.take, len(link.background_tasks) == B_db + B_sub and
    link.reload_work == O_extra + B_db + B_sub + D >= 0 after every step."""
    # Append a guaranteed B_sub->O_extra->0 lifecycle tail to every generated sequence as well
    full_seq = list(transitions) + [(0, 0, 1, 0), (1, 0, 0, 0), (0, 0, 0, 0)]
    with tempfile.TemporaryDirectory(prefix="agsub-rw-") as td:
        root = Path(td)
        conv_id = "conv-sub-prop"
        server, home = _make_server(root, _stale_events(name="w1", conv_id=conv_id, driver="antigravity"), prefix="srw-")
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
                assert link.background_tasks == []

                prev_o, prev_db, prev_sub, prev_d = 0, 0, 0, 0
                for step_i, (o_new, db_new, sub_new, d_new) in enumerate(full_seq):
                    total = o_new + db_new + sub_new + d_new
                    if db_new != prev_db:
                        tasks = [
                            {
                                "id": f"db-{k}",
                                "kind": "timer",
                                "command": f"timer {k}",
                                "waits_for": "5m",
                                "started_at": FALLBACK_TS,
                            }
                            for k in range(db_new)
                        ]
                        link.take({"type": "background_tasks", "tasks": tasks})
                    if sub_new != prev_sub:
                        link.take({"type": "running_subagents", "ids": [f"s-{k}" for k in range(sub_new)]})
                    if (db_new, sub_new) != (prev_db, prev_sub) or (o_new, d_new) != (prev_o, prev_d):
                        # Forced reload_work immediately after background_tasks / running_subagents
                        link.take({"type": "reload_work", "count": total})

                    assert link.reload_work >= 0, (step_i, link.reload_work)
                    assert len(link.background_tasks) == db_new, (
                        step_i,
                        len(link.background_tasks),
                        db_new,
                    )
                    assert len(link.running_subagents) == sub_new, (
                        step_i,
                        len(link.running_subagents),
                        sub_new,
                    )
                    assert link.reload_work == total, (
                        f"step {step_i}: ({prev_o},{prev_db},{prev_sub},{prev_d})->"
                        f"({o_new},{db_new},{sub_new},{d_new}) got {link.reload_work}, expected {total}"
                    )
                    prev_o, prev_db, prev_sub, prev_d = o_new, db_new, sub_new, d_new

            asyncio.run(run_seq())
        finally:
            shutil.rmtree(home, ignore_errors=True)
