"""Tests for specs/live-activity-subagents.md (D1-D8): Antigravity running subagents in Subagents,
preparing <Tool> live phase, ThinkingHead live 1-line thought heading, formatting/ranking,
Claude/Codex/Antigravity E2E, and Hypothesis properties."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import acp_config, acp_op, acp_requests, acp_sid_of, install_acp_fake
from agy_transcript_fixtures import live_end, live_start, live_text
from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import StreamEvent
from codex_fake import codex_id, codex_op, release, requests
from conftest import needs_screen, wait_for
from ctl_fixtures import post, start
from hypothesis import example, given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import emit, fake_op, runner_request, sdk, sdk_new, stream_event  # noqa: F401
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
    _pb_task_details,
    _set_agy_steps,
    agy_bg_env,  # noqa: F401
    needs_node,
)
from test_agy_doing_steps import _DOING_SSR_HARNESS
from test_agy_permission_prompts import _perm_question_event
from test_agy_subagent_bg import FIXED_MTIME, STEP_SYSTEM_MESSAGE, _prompt_texts, _write_subagent_meta
from test_agy_subagents_tab import (
    _add_agy_session,
    _add_claude_session,
    _make_app,
    _patch_runner_call,
    _planner,
    _sub_db_path,
    _system_msg,
    _write_sub_db,
    _write_sub_json,
    _write_sub_transcript,
)
from test_agy_wakeup import _brain_dirs, _conv_db_path
from test_auto_reload import _fake_link, _make_server, _setup_eligible_server, _stale_events
from test_codex_driver import board, send  # noqa: F401
from test_live_link_connect import make_config, make_runner, socket_of, subscribe_reply, until
from test_queued_behind import waiting_behind
from test_r4_serve import Live
from test_sessions_table import NODE_PREAMBLE, ROWS_JS
from test_starred import AUTH, add_session, cards_by_name, make_starred_app
from test_typing_status import BLOCK_END, SocketWriter, assert_utc_timestamp, delta, status

from flotilla.coordination import alerts, starred
from flotilla.lifecycle import auto_hibernate, auto_reload, doing
from flotilla import control
from flotilla.telemetry import processes
from flotilla.safety import telegram_commands
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import DriverError, SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.coordination.messages import epoch
from flotilla.sdk import DETAIL_PHASES, THINKING_DETAIL_CHARS, TIMED_PHASES, RunnerLink, ThinkingHead
from flotilla.server import Server
from flotilla.lifecycle.transcripts import SessionTranscripts

TS0 = "2026-12-16T10:00:00.000Z"
TS1 = "2026-12-16T10:00:05.000Z"
TS2 = "2026-12-16T10:00:12.000Z"

DOING_PANEL_TSX = SESSIONS_DIR / "DoingPanel.tsx"


def _stream_ev(event: dict, parent_tool_use_id: str | None = None) -> StreamEvent:
    """Build a Claude SDK StreamEvent."""
    return StreamEvent(
        uuid=str(uuid.uuid4()),
        session_id="s1",
        event=event,
        parent_tool_use_id=parent_tool_use_id,
    )


def _wait_activity(flotilla, name: str, pred, timeout: float = 10.0) -> dict:
    """Wait until board activity for session `name` satisfies `pred` and return it."""

    def check():
        act = (flotilla.board()["sessions"].get(name) or {}).get("activity")
        return act if act and pred(act) else None

    got = wait_for(check, timeout, 0.05)
    assert got, (flotilla.board()["sessions"].get(name) or {}).get("activity")
    return got


# ---- D1: AntigravityDriver.running_subagents(), background_tasks(), and reload_work conservation


@pytest.mark.parametrize(
    ("case_name", "sub_b_rows"),
    [
        ("status_waiting_1", [(1, STEP_PLANNER_RESPONSE, STATUS_WAITING, None)]),
        ("status_running_2", [(1, STEP_GENERIC, STATUS_RUNNING, None)]),
        ("status_generating_8", [(1, STEP_PLANNER_RESPONSE, STATUS_GENERATING, None)]),
        ("empty_table", []),
        ("missing_db", None),
        ("gap_generic_132_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_GENERIC, STATUS_DONE, None)]),
        ("gap_system_101_3", [(1, STEP_USER_INPUT, STATUS_DONE, None), (2, STEP_SYSTEM_MESSAGE, STATUS_DONE, None)]),
        ("gap_user_14_3", [(1, STEP_USER_INPUT, STATUS_DONE, None)]),
    ],
)
def test_d1_antigravity_running_subagents_separation_and_reload_work(agy_bg_env, case_name, sub_b_rows):
    """D1: Antigravity advertises native subagent support,
    running subagents surface sorted in running_subagents() while DB tasks stay in background_tasks(),
    and reload_work() / check_reload_work() equal O_extra + B_db + B_sub with ordered forced events."""
    assert AntigravityDriver.CAPABILITIES["subagents"] is True

    env, agy_home = agy_bg_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            with pytest.raises(DriverError):
                await drv.stop_subagent("sub-a")

            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            db = _conv_db_path(agy_home, acp_sid)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            # Write sub-b before sub-a to prove sorted output; plus 1 DB timer t-1
            _write_subagent_meta(sub_dir, "sub-b", role="Beta", type_name="worker")
            if sub_b_rows is not None:
                _set_agy_steps(_conv_db_path(agy_home, "sub-b"), sub_b_rows)
            _write_subagent_meta(sub_dir, "sub-a", role="Alpha", type_name="worker")
            _set_agy_steps(_conv_db_path(agy_home, "sub-a"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            timer_blob = _pb_task_details(task_id="t-1", description="Timer: 5m, Prompt: tick", is_daemon=False)
            _set_agy_steps(db, [(1, STEP_GENERIC, STATUS_RUNNING, timer_blob)])

            await _await(
                lambda: drv.running_subagents() == ["sub-a", "sub-b"]
                and [t["id"] for t in drv.background_tasks()] == ["t-1"]
                and drv.reload_work() == 3,
                timeout=3.0,
                msg=lambda: (case_name, drv.running_subagents(), drv.background_tasks(), drv.reload_work(), events),
            )
            assert all(t["kind"] != "subagent" for t in drv.background_tasks())
            assert await drv.check_reload_work() == 3

            sub_pos = max(
                i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": ["sub-a", "sub-b"]}
            )
            bg_pos = max(
                i
                for i, e in enumerate(events)
                if e.get("type") == "background_tasks" and [t["id"] for t in e["tasks"]] == ["t-1"]
            )
            rw_pos = max(i for i, e in enumerate(events) if e == {"type": "reload_work", "count": 3})
            assert max(sub_pos, bg_pos) < rw_pos, events

            # stop() clears running_subagents and background_tasks before reload_work: 0
            events.clear()
            await drv.stop()
            assert drv.running_subagents() == []
            assert drv.background_tasks() == []
            clear_sub = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": []})
            clear_bg = next(i for i, e in enumerate(events) if e == {"type": "background_tasks", "tasks": []})
            clear_rw = next(
                i for i in range(max(clear_sub, clear_bg) + 1, len(events)) if events[i] == {"type": "reload_work", "count": 0}
            )
            assert max(clear_sub, clear_bg) < clear_rw, events
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d1_antigravity_3step_lifecycle_and_no_double_count_on_dup_or_corrupt_json(agy_bg_env):
    """D1: 3-step subagent lifecycle emits running_subagents: [] immediately before forced reload_work: 1
    (never 0) when sub-1 finishes before parent wakes, drops to 0 on wakeup, and never double-counts
    duplicate or corrupt .json files."""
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
            sub_db = _conv_db_path(agy_home, "sub-1")
            await _await(lambda: IDLE_STATUS in events)
            events.clear()

            # Step 1: sub-1 running (with duplicate .json pointing to same id) -> 1 running_subagents, 0 bg, rw=1
            _write_subagent_meta(sub_dir, "sub-1", filename="sub-1-a.json", role="One")
            _write_subagent_meta(sub_dir, "sub-1", filename="sub-1-b.json", role="One")
            _set_agy_steps(sub_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(
                lambda: drv.running_subagents() == ["sub-1"] and drv.reload_work() == 1,
                timeout=3.0,
            )
            assert drv.background_tasks() == []
            assert await drv.check_reload_work() == 1

            # Step 2: sub-1 finishes (15, 3) before parent wakes -> running_subagents: [] then forced reload_work: 1
            events.clear()
            _set_agy_steps(parent_db, [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            _set_agy_steps(sub_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: {"type": "running_subagents", "ids": []} in events
                and {"type": "reload_work", "count": 1} in events,
                timeout=3.0,
            )
            sub_i = next(i for i, e in enumerate(events) if e == {"type": "running_subagents", "ids": []})
            rw_i = next(i for i in range(sub_i + 1, len(events)) if events[i] == {"type": "reload_work", "count": 1})
            assert sub_i < rw_i, events
            assert {"type": "reload_work", "count": 0} not in events, events
            assert drv.reload_work() == 1

            # Step 3: parent DB clears -> wakeup consumes sub-1 -> reload_work == 0
            _set_agy_steps(parent_db, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await _await(
                lambda: drv.reload_work() == 0 and not drv.busy and len(_prompt_texts(env, acp_sid)) == 1,
                timeout=3.0,
            )
            assert await drv.check_reload_work() == 0

            # Corrupt .json for a running subagent does not double-count O_extra
            cw_path = _write_subagent_meta(sub_dir, "sub-cw", role="Corrupt")
            _set_agy_steps(_conv_db_path(agy_home, "sub-cw"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
            await _await(lambda: drv.running_subagents() == ["sub-cw"] and drv.reload_work() == 1, timeout=3.0)
            await asyncio.sleep(0.12)
            cw_path.write_text("{corrupt")
            await _await(lambda: drv.running_subagents() == [], timeout=3.0)
            assert drv.reload_work() == 1
            assert await drv.check_reload_work() == 1
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D2: AGENT_TOOLS, call_name, Doing, Now, Starred, Agents tab, auto_reload, auto_hibernate


def test_d2_agent_tools_call_name_alerts_and_starred_formatting(tmp_path, monkeypatch):
    """D2: AGENT_TOOLS includes invoke_subagent / Run invoke_subagent; alerts and starred match it;
    control removes SUBAGENT_CALL_TOOLS; call_name checks description/subagent_type/Role/SubagentType;
    invoke_subagent never raises long_tool and formats as 'started <Role>' / 'started subagent'."""
    expected = ("Agent", "Task", "invoke_subagent", "Run invoke_subagent")
    assert doing.AGENT_TOOLS == expected
    assert set(alerts.SUBAGENT_TOOLS) == set(expected)
    assert set(starred.SUBAGENT_TOOLS) == set(expected)
    assert not hasattr(control, "SUBAGENT_CALL_TOOLS")

    # doing.call_name precedence: description > subagent_type > Role > SubagentType > tool
    assert doing.call_name({"tool": "invoke_subagent", "input": {"description": "D", "subagent_type": "S", "Role": "R", "SubagentType": "ST"}}) == "D"
    assert doing.call_name({"tool": "invoke_subagent", "input": {"description": "", "subagent_type": "S", "Role": "R"}}) == "S"
    assert doing.call_name({"tool": "invoke_subagent", "input": {"Role": "Pre-LI Full-Name Implementer", "SubagentType": "implementer"}}) == "Pre-LI Full-Name Implementer"
    assert doing.call_name({"tool": "Run invoke_subagent", "input": {"Role": "", "SubagentType": "reviewer"}}) == "reviewer"
    assert doing.call_name({"tool": "invoke_subagent", "input": {}}) == "invoke_subagent"

    # Starred activity formatting for invoke_subagent / Run invoke_subagent
    chat = ChatReader()
    chat.add(
        assistant(
            TS0,
            "m1",
            [
                tool_use("c1", "invoke_subagent", {"Role": "Spec Reviewer"}),
                tool_use("c2", "Run invoke_subagent", {}),
            ],
            usage(1, 1, 0, 0),
        )
    )
    acts = starred._extract_activities("s1", chat.items, {"phase": "idle"}, is_active=False)
    assert [a["text"] for a in acts] == ["started Spec Reviewer", "started subagent"], acts

    # Long-running invoke_subagent / Run invoke_subagent do NOT trigger long_tool alerts
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    _, sid = add_session(
        server,
        tmp_path,
        "agy1",
        driver="antigravity",
        running=True,
        transcript_records=[
            assistant(
                TS0,
                "m1",
                [
                    tool_use("call_inv", "invoke_subagent", {"Role": "Long Sub"}),
                    tool_use("call_run_inv", "Run invoke_subagent", {"Role": "Long Sub 2"}),
                ],
                usage(1, 1, 0, 0),
            )
        ],
    )
    st_tr = SessionTranscripts(server.config.claude_home, sid)
    st_tr.update(server.config.harness)
    server.transcripts[sid] = st_tr
    server.runners[sid] = SimpleNamespace(connected=True, busy=True, phase="tool", questions={})

    monkeypatch.setattr("flotilla.coordination.alerts.LONG_TOOL_SECONDS", 30)
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: epoch(TS0) + 120)
    alerts.check_alerts(server)
    assert [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "long_tool"] == []


def test_d2_running_subagents_metas_enrichment_sorting_and_missing_id(tmp_path):
    """D2: doing.running_subagents enriches items with metas (description/agentType and started),
    sorts by (since or '', id), and still omits runner IDs absent from subagents."""
    now = epoch(TS2)
    p1 = tmp_path / "sub-b.jsonl"
    p2 = tmp_path / "sub-a.jsonl"
    p1.write_text("")
    p2.write_text("")
    os.utime(p1, (now - 300, now - 300))
    os.utime(p2, (now - 300, now - 300))

    w1 = doing.SubagentWatch()
    w2 = doing.SubagentWatch()
    subagents = [("sub-b", p1, w1), ("sub-a", p2, w2)]
    metas = {
        "sub-b": {"description": "Beta Worker", "agentType": "worker", "started": TS1},
        "sub-a": {"description": None, "agentType": "reviewer", "started": TS0},
    }
    got = doing.running_subagents(
        subagents,
        now,
        runner_ids=["sub-b", "sub-a", "missing-id"],
        exclude_recent=["sub-b", "sub-a"],
        metas=metas,
    )
    assert got == [
        {"id": "sub-a", "description": "reviewer", "since": TS0, "last_activity": None},
        {"id": "sub-b", "description": "Beta Worker", "since": TS1, "last_activity": None},
    ], got


def test_delegate_prompt_title_skips_frontmatter(tmp_path):
    """The live waiting label uses the first body line of a delegate prompt."""
    watch = doing.SubagentWatch()
    watch.add(user_prompt(TS0, "---\nmodel: sonnet\n---\n\nRead the tests\nMore detail."))
    activity = doing.phase_activity(
        ChatReader(),
        doing.TurnWatch(),
        [("d1", tmp_path / "delegate.jsonl", watch)],
        "idle",
        TS0,
        epoch(TS0),
        runner_subagents=["d1"],
    )
    assert activity["phase"] == "subagents"
    assert activity["names"] == ["Read the tests"]

    empty = doing.SubagentWatch()
    empty.add(user_prompt(TS0, "---\nmodel: sonnet\n---"))
    assert empty.description == ""


def test_d2_phase_activity_runner_subagents_order_dedup_and_fallback(tmp_path):
    """D2: doing.phase_activity preserves deterministic runner_subagents order, enriches from
    subagent_metas, deduplicates matching toolUseId and unmatched toolUseId=None against open
    AGENT_TOOLS calls, and appends unseen runner_subagents IDs when no open AGENT_TOOLS calls exist."""
    now = epoch(TS2)
    p1 = tmp_path / "sub-1.jsonl"
    p1.write_text("")
    os.utime(p1, (now - 300, now - 300))
    w1 = doing.SubagentWatch()
    subs = [("sub-1", p1, w1)]

    # 1. Deterministic order + unseen runner_subagents ID appended when no open AGENT_TOOLS calls exist
    chat_idle = ChatReader()
    chat_idle.add(user_prompt(TS0, "go"))
    turn_done = doing.TurnWatch()
    turn_done.answered = True
    act = doing.phase_activity(
        chat_idle,
        turn_done,
        subs,
        "idle",
        TS2,
        now,
        runner_subagents=["sub-unseen", "sub-1"],
        subagent_metas={"sub-1": {"description": "Pre-LI Full-Name Implementer", "agentType": "implementer"}},
    )
    assert act["phase"] == "subagents", act
    assert set(act["names"]) == {"Pre-LI Full-Name Implementer", "sub-unseen"}, act
    # Unseen runner_subagents IDs preserve deterministic runner_subagents order when no open AGENT_TOOLS calls exist
    act2 = doing.phase_activity(
        chat_idle,
        turn_done,
        [],
        "idle",
        TS2,
        now,
        runner_subagents=["sub-z", "sub-a"],
    )
    assert act2["phase"] == "subagents" and act2["names"] == ["sub-z", "sub-a"], act2

    # 2. Deduplication when open invoke_subagent exists and sub-1 has toolUseId=None (same name)
    chat_open = ChatReader()
    chat_open.add(user_prompt(TS0, "spawn"))
    chat_open.add(
        assistant(
            TS1,
            "m-inv",
            [tool_use("tu-inv-1", "invoke_subagent", {"Role": "Pre-LI Full-Name Implementer"})],
            usage(1, 1, 0, 0),
        )
    )
    act_same = doing.phase_activity(
        chat_open,
        doing.TurnWatch(),
        subs,
        "busy",
        TS1,
        now,
        runner_subagents=["sub-1"],
        subagent_metas={"sub-1": {"description": "Pre-LI Full-Name Implementer", "toolUseId": None}},
    )
    assert act_same["phase"] == "subagents"
    assert act_same["names"] == ["Pre-LI Full-Name Implementer"], act_same

    # 2b. With two open invoke_subagent calls, matching name consumes only the matching open call
    chat_two = ChatReader()
    chat_two.add(user_prompt(TS0, "spawn two"))
    chat_two.add(
        assistant(
            TS1,
            "m-inv2",
            [
                tool_use("tu-inv-a", "invoke_subagent", {"Role": "Other Role"}),
                tool_use("tu-inv-b", "invoke_subagent", {"Role": "Pre-LI Full-Name Implementer"}),
            ],
            usage(1, 1, 0, 0),
        )
    )
    act_two = doing.phase_activity(
        chat_two,
        doing.TurnWatch(),
        subs,
        "busy",
        TS1,
        now,
        runner_subagents=["sub-1"],
        subagent_metas={"sub-1": {"description": "Pre-LI Full-Name Implementer", "toolUseId": None}},
    )
    assert act_two["phase"] == "subagents"
    assert sorted(act_two["names"]) == ["Other Role", "Pre-LI Full-Name Implementer"], act_two

    # 3. Deduplication when open invoke_subagent exists and sub-1 has toolUseId=None (different name -> consumes 1 open call)
    act_diff = doing.phase_activity(
        chat_open,
        doing.TurnWatch(),
        subs,
        "busy",
        TS1,
        now,
        runner_subagents=["sub-1"],
        subagent_metas={"sub-1": {"description": "Different Sub Label", "toolUseId": None}},
    )
    assert act_diff["phase"] == "subagents"
    assert len(act_diff["names"]) == 1, act_diff

    # 4. Deduplication when toolUseId matches open AGENT_TOOLS call
    act_tid = doing.phase_activity(
        chat_open,
        doing.TurnWatch(),
        subs,
        "busy",
        TS1,
        now,
        runner_subagents=["sub-1"],
        subagent_metas={"sub-1": {"description": "Pre-LI Full-Name Implementer", "toolUseId": "tu-inv-1"}},
    )
    assert act_tid["phase"] == "subagents"
    assert act_tid["names"] == ["Pre-LI Full-Name Implementer"], act_tid


def test_d2_server_activity_mock_link_getattr_safety(tmp_path, monkeypatch):
    """D2: server.activity() reads phase_detail and thinking_detail via getattr so minimal mock links do not crash."""
    server, home, _, _, _ = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = server.log.board["sessions"]["w1"]
        path = server.config.claude_home / "projects" / "x" / f"{sess['session_id']}.jsonl"
        path.write_text(json.dumps(user_prompt(TS0, "go")) + "\n")
        asyncio.run(server.read_transcripts(["w1"]))
        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, busy=True, phase="model"))
        act = server.activity("w1", {**sess, "status": "busy"})
        assert act is not None and act["phase"] == "model", act
    finally:
        shutil.rmtree(home)


@pytest.mark.parametrize("transcript_state", ["missing", "recent", "old_gt_60s"])
def test_d2_antigravity_parked_subagent_doing_starred_agents_tab_and_eligibility(
    tmp_path, monkeypatch, transcript_state
):
    """D2/D12/D13: Antigravity session parked on running native sub-1 reports phase=='subagents',
    names==['Pre-LI Full-Name Implementer'], sub-1 in doing/starred subagents (and empty background_tasks),
    state=='running' in /subagents via tasks['running'] and legacy fallback, blocks auto_reload &
    auto_hibernate, and clears immediately upon finish even when transcript_full.jsonl is 1 s old."""
    server, client, agy_home = _make_app(tmp_path, monkeypatch)
    acp_sid = f"acp-d2-{transcript_state}"
    now_epoch = time.time()
    now_mono = time.monotonic()

    # Enable both auto_reload and auto_hibernate globally
    server.log.append({"type": "setting", "key": "auto_reload", "value": True, "ts": TS0})
    server.log.append({"type": "setting", "key": "auto_hibernate", "value": True, "ts": TS0})
    server.log.append({"type": "setting", "key": "auto_hibernate_minutes", "value": 1, "ts": TS0})

    old_ts = "2026-12-16T09:00:00.000Z"
    bid, sid = _add_agy_session(
        server,
        tmp_path,
        "agy_d2",
        acp_sid=acp_sid,
        running=True,
        status="idle",
        ts=old_ts,
        main_records=[
            user_prompt(old_ts, "dispatch subagent"),
            assistant(
                at(old_ts, 1),
                "m-inv",
                [tool_use("tu-1", "invoke_subagent", {"Role": "Pre-LI Full-Name Implementer"})],
                usage(10, 5, 0, 0),
            ),
            tool_result(at(old_ts, 2), "tu-1", "spawned"),
            assistant(at(old_ts, 3), "m-reply", [text("Dispatched.")], usage(10, 5, 0, 0)),
        ],
    )
    # Mark session code stale so auto_reload.eligible can evaluate True once idle & clear
    server.log.append({"type": "serve_revision", "commit": "b" * 40, "code_commit": "b" * 40, "ts": old_ts})
    server.log.append({"type": "runner_revision", "session": bid, "commit": "a" * 40, "code_commit": "a" * 40, "ts": at(old_ts, 4)})

    _write_sub_json(
        agy_home,
        acp_sid,
        "sub-1",
        state="SUBAGENT_STATE_ALIVE",
        role="Pre-LI Full-Name Implementer",
        type_name="implementer",
        mtime=FIXED_MTIME,
    )
    _write_sub_db(agy_home, "sub-1", [(1, STEP_GENERIC, STATUS_RUNNING)])
    if transcript_state != "missing":
        mtime = (now_epoch - 2) if transcript_state == "recent" else (now_epoch - 120)
        _write_sub_transcript(
            agy_home,
            "sub-1",
            [_system_msg(1, acp_sid, "do work"), _planner(2, content="working")],
            mtime=mtime,
        )

    link = _fake_link(now_mono - (auto_reload.IDLE_SECONDS + 1), reload_work=1, session_id=sid)
    link.running_subagents = ["sub-1"]
    link.background_tasks = []
    link.movable_tools = []
    link.context = None
    link.hibernate_safe = True
    link.input_queue = []
    link.add_dirs = None
    monkeypatch.setattr(server, "link", lambda n: link if n == "agy_d2" else None)
    server.runners[sid] = link

    tr = server.chat_source(server.log.board["sessions"]["agy_d2"], sid)
    tr.update(server.config.harness)
    server.transcripts[sid] = tr

    sess = server.log.board["sessions"]["agy_d2"]

    # 1. server.activity() and /doing
    act = server.activity("agy_d2", sess)
    assert act is not None
    assert act["phase"] == "subagents", act
    assert act["names"] == ["Pre-LI Full-Name Implementer"], act

    doing_body = client.get("/api/sessions/agy_d2/doing", auth=AUTH).json()
    assert doing_body["activity"]["phase"] == "subagents", doing_body
    assert doing_body["activity"]["names"] == ["Pre-LI Full-Name Implementer"], doing_body
    assert doing_body["background_tasks"] == [], doing_body
    assert len(doing_body["subagents"]) == 1, doing_body
    assert doing_body["subagents"][0]["id"] == "sub-1"
    assert doing_body["subagents"][0]["description"] == "Pre-LI Full-Name Implementer"
    assert doing_body["subagents"][0]["since"] is not None

    # 2. /api/starred
    card = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_d2"]
    assert [s["id"] for s in card["subagents"]] == ["sub-1"], card
    assert card["background_tasks"] == [], card

    # 3. /api/sessions/<n>/subagents reports state=='running' via tasks['running'] (even if DB is terminal)
    _write_sub_db(agy_home, "sub-1", [(5, STEP_PLANNER_RESPONSE, STATUS_DONE)])

    async def tasks_running_ids(srv, session, request, *args, **kwargs):
        return {"ok": True, "running": ["sub-1"], "running_delegates": [], "background_tasks": []}

    _patch_runner_call(monkeypatch, tasks_running_ids)
    sub_rows = {r["id"]: r for r in client.get("/api/sessions/agy_d2/subagents", auth=AUTH).json()}
    assert sub_rows["sub-1"]["state"] == "running", sub_rows

    # Pre-reload runner fallback: tasks['background_tasks'] with id=='subagent:sub-1' still reports running
    async def tasks_legacy_bg(srv, session, request, *args, **kwargs):
        return {
            "ok": True,
            "running": [],
            "running_delegates": [],
            "background_tasks": [
                {"id": "subagent:sub-1", "kind": "subagent", "command": "Pre-LI", "waits_for": None, "started_at": TS0}
            ],
        }

    _patch_runner_call(monkeypatch, tasks_legacy_bg)
    sub_rows_legacy = {r["id"]: r for r in client.get("/api/sessions/agy_d2/subagents", auth=AUTH).json()}
    assert sub_rows_legacy["sub-1"]["state"] == "running", sub_rows_legacy

    # 4. auto_reload & auto_hibernate blocked while running_subagents non-empty or reload_work > 0
    assert auto_reload.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False
    assert auto_hibernate.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False

    # Even with reload_work == 0, non-empty running_subagents still blocks both
    link.reload_work = 0
    assert auto_reload.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False
    assert auto_hibernate.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False

    # 5. Once sub-1 finishes, even if transcript_full.jsonl was written 1 s ago, sub-1 clears immediately
    p_tr = _write_sub_transcript(
        agy_home,
        "sub-1",
        [_system_msg(1, acp_sid, "do work"), _planner(2, content="done")],
        mtime=now_epoch - 1,
    )
    os.utime(p_tr, (now_epoch - 1, now_epoch - 1))
    db_p = _sub_db_path(agy_home, "sub-1")
    st_db = db_p.stat()
    os.utime(db_p, (st_db.st_atime + 2, st_db.st_mtime + 2))
    link.running_subagents = []
    link.reload_work = 0
    server.transcripts[sid].update(server.config.harness)

    assert server.activity("agy_d2", sess)["phase"] == "idle"
    assert client.get("/api/sessions/agy_d2/doing", auth=AUTH).json()["subagents"] == []
    assert cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy_d2"]["subagents"] == []
    assert auto_reload.eligible(server, "agy_d2", sess, now_mono, now_epoch) is True
    assert auto_hibernate.eligible(server, "agy_d2", sess, now_mono, now_epoch) is True

    async def empty_tasks(srv, session, request, *args, **kwargs):
        """D12: return known empty tasks without legacy background entries."""
        assert request["op"] == "tasks"
        return {"ok": True, "running": [], "running_delegates": [], "background_tasks": []}

    _patch_runner_call(monkeypatch, empty_tasks)
    finished = client.get("/api/sessions/agy_d2/subagents", auth=AUTH).json()
    assert [(row["id"], row["state"]) for row in finished] == [("sub-1", "finished")]

    link.reload_work_known = False
    assert link.tasks_known is True
    assert auto_reload.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False
    assert auto_hibernate.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False
    with pytest.raises(control.Refused, match="^agy_d2: background work is unknown$"):
        asyncio.run(control.stop_for_reload(server, "agy_d2", sess, interrupt=False, check_work=True))

    link.reload_work_known = True
    server.log.append({"type": "subagent_send", "session": bid, "id": "s1", "agent": "sub-1",
                       "text": "continue", "via": "hook", "ts": at(old_ts, 5)})
    assert auto_reload.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False
    assert auto_hibernate.eligible(server, "agy_d2", sess, now_mono, now_epoch) is False


def test_d2_claude_and_legacy_screen_preserve_recent_subagents(tmp_path, monkeypatch):
    """D2: Claude SDK (CAPABILITIES['subagents'] == True) and legacy screen sessions (driver is None)
    keep recent_subagents behavior unchanged."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    now_epoch = time.time()

    _, sid_cl = _add_claude_session(
        server, tmp_path, "cl_rec", driver="claude", kind="sdk", running=True, status="idle", main_records=[user_prompt(TS0, "hi")]
    )
    _, sid_leg = _add_claude_session(
        server, tmp_path, "leg_rec", driver=None, kind="screen", running=True, status="idle", main_records=[user_prompt(TS0, "hi")]
    )
    for sid, sub_id in ((sid_cl, "a1"), (sid_leg, "a2")):
        p = server.config.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{sub_id}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(user_prompt(TS0, "sub")) + "\n")
        os.utime(p, (now_epoch - 2, now_epoch - 2))

    link_cl = _fake_link(time.monotonic() - 200.0, reload_work=0, session_id=sid_cl)
    link_cl.movable_tools = []
    link_cl.context = None
    monkeypatch.setattr(server, "link", lambda n: link_cl if n == "cl_rec" else None)
    server.runners[sid_cl] = link_cl

    for nm, sid in (("cl_rec", sid_cl), ("leg_rec", sid_leg)):
        tr = server.chat_source(server.log.board["sessions"][nm], sid)
        tr.update(server.config.harness)
        server.transcripts[sid] = tr
        assert server.activity(nm, server.log.board["sessions"][nm])["phase"] == "subagents"
        assert len(client.get(f"/api/sessions/{nm}/doing", auth=AUTH).json()["subagents"]) == 1


def test_d2_sampler_idle_sessions_excludes_running_subagents(tmp_path, monkeypatch):
    """D2: Sampler.idle_sessions(now) excludes a running idle session while board_running_subagents
    is non-empty (even when board_background_tasks is empty, e.g. parked Antigravity waiting on a
    running native subagent), and includes it once board_running_subagents clears."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    bid, sid = _add_agy_session(
        server,
        tmp_path,
        "agy_proc",
        acp_sid="acp-proc-sub",
        running=True,
        status="idle",
        ts=TS0,
    )
    link = _fake_link(0.0, reload_work=1, session_id=sid)
    link.running_subagents = ["sub-1"]
    link.background_tasks = []
    monkeypatch.setattr(server, "link", lambda n: link if n == "agy_proc" else None)
    server.runners[sid] = link

    sess = server.log.board["sessions"]["agy_proc"]
    assert server.board_background_tasks("agy_proc", sess) == []
    assert server.board_running_subagents("agy_proc", sess) == ["sub-1"]

    sampler = processes.Sampler(server)
    t0 = epoch(TS2)

    # Excluded while running_subagents is non-empty (even with reload_work == 0 and empty background_tasks)
    assert sampler.idle_sessions(t0) == {}
    link.reload_work = 0
    assert sampler.idle_sessions(t0 + 60.0) == {}

    # Included once running_subagents clears, retaining idle_since across subsequent polls
    link.running_subagents = []
    assert server.board_running_subagents("agy_proc", sess) == []
    t_clear = t0 + 120.0
    assert sampler.idle_sessions(t_clear) == {bid: t_clear}
    assert sampler.idle_sessions(t_clear + 30.0) == {bid: t_clear}

    # Re-entering running_subagents excludes the session again and resets idle_since on next clear
    link.running_subagents = ["sub-2"]
    assert sampler.idle_sessions(t_clear + 60.0) == {}
    link.running_subagents = []
    t_clear2 = t_clear + 90.0
    assert sampler.idle_sessions(t_clear2) == {bid: t_clear2}


# ---- D3: Drivers emit status phase: "preparing" with tool name


def test_d3_claude_driver_preparing_transitions_and_guards(tmp_path):
    """D3: ClaudeDriver emits preparing on main-thread content_block_start(tool_use), ignores blank/invalid
    names and subagent events, keeps preparing across input_json_delta/content_block_stop, updates on second
    tool_use, sets model before emitting text/thinking deltas, and clears on AssistantMessage/UserMessage/
    ResultMessage/disconnect."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)
    drv.config = SessionConfig(session_id="s1", cwd=str(tmp_path), serve_socket=tmp_path / "s.sock", handoff=False)

    def statuses():
        return [e for e in events if e.get("type") == "status"]

    async def run():
        # Blank / missing / non-string tool names are ignored (from model phase)
        drv.set_status(True, "model")
        events.clear()
        for bad_block in (
            {"type": "tool_use", "id": "b1", "name": ""},
            {"type": "tool_use", "id": "b2", "name": "   "},
            {"type": "tool_use", "id": "b3", "name": None},
            {"type": "tool_use", "id": "b4", "name": 123},
            {"type": "tool_use", "id": "b5"},
        ):
            await drv.observe(_stream_ev({"type": "content_block_start", "index": 0, "content_block": bad_block}))
        assert statuses() == []
        assert drv.phase == "model"

        # Valid tool_use block -> preparing with trimmed name
        await drv.observe(
            _stream_ev(
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "tool_use", "id": "tu1", "name": "  Edit  "},
                }
            )
        )
        assert statuses() == [{"type": "status", "busy": True, "phase": "preparing", "detail": "Edit"}]

        # input_json_delta, content_block_stop, and subagent StreamEvents preserve preparing
        events.clear()
        await drv.observe(
            _stream_ev(
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"file_path": "a.py"}'},
                }
            )
        )
        await drv.observe(_stream_ev({"type": "content_block_stop", "index": 1}))
        await drv.observe(
            _stream_ev(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "sub_tu", "name": "Read"},
                },
                parent_tool_use_id="tu_parent",
            )
        )
        await drv.observe(
            _stream_ev(
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "sub"}},
                parent_tool_use_id="tu_parent",
            )
        )
        assert statuses() == []
        assert drv.phase == "preparing"

        # Second main-thread tool_use content_block_start updates detail to "Write"
        await drv.observe(
            _stream_ev(
                {
                    "type": "content_block_start",
                    "index": 2,
                    "content_block": {"type": "tool_use", "id": "tu2", "name": "Write"},
                }
            )
        )
        assert statuses() == [{"type": "status", "busy": True, "phase": "preparing", "detail": "Write"}]

        # Helper to re-enter preparing(Edit)
        async def enter_preparing():
            events.clear()
            await drv.observe(
                _stream_ev(
                    {
                        "type": "content_block_start",
                        "index": 3,
                        "content_block": {"type": "tool_use", "id": "tu3", "name": "Edit"},
                    }
                )
            )
            assert drv.phase == "preparing"
            events.clear()

        # 1. Clears to "tool" on main-thread AssistantMessage ending with ToolUseBlock
        await enter_preparing()
        await drv.observe(AssistantMessage(content=[ToolUseBlock(id="tu3", name="Edit", input={})], model="claude"))
        assert statuses() == [{"type": "status", "busy": True, "phase": "tool"}]

        # 2. Clears to "model" on content_block_start(text) and content_block_start(thinking)
        for btype in ("text", "thinking"):
            await enter_preparing()
            await drv.observe(
                _stream_ev({"type": "content_block_start", "index": 4, "content_block": {"type": btype}})
            )
            assert statuses() == [{"type": "status", "busy": True, "phase": "model"}]

        # 3. Clears to "model" BEFORE emitting delta on main-thread text_delta and thinking_delta
        for dtype, key, val in (("text_delta", "text", "Hello"), ("thinking_delta", "thinking", "Hmm")):
            await enter_preparing()
            await drv.observe(
                _stream_ev({"type": "content_block_delta", "index": 5, "delta": {"type": dtype, key: val}})
            )
            st_idx = next(i for i, e in enumerate(events) if e == {"type": "status", "busy": True, "phase": "model"})
            dl_idx = next(i for i, e in enumerate(events) if e.get("type") == "delta")
            assert st_idx < dl_idx, events

        # 4. Clears to "model" on AssistantMessage with no trailing tool_use (including empty content)
        for content in ([TextBlock(text="done")], [ThinkingBlock(thinking="t", signature="s")], []):
            await enter_preparing()
            await drv.observe(AssistantMessage(content=content, model="claude"))
            assert statuses() == [{"type": "status", "busy": True, "phase": "model"}]

        # 5. Clears to "model" on main-thread UserMessage (string, empty string, empty list, tool_result list)
        for content in ("follow up", "", [], [ToolResultBlock(tool_use_id="tu3", content="ok")]):
            await enter_preparing()
            await drv.observe(UserMessage(content=content))
            assert statuses() == [{"type": "status", "busy": True, "phase": "model"}]

        # 6. Clears to "idle" on ResultMessage
        await enter_preparing()
        await drv.observe(
            ResultMessage(
                subtype="success",
                duration_ms=10,
                duration_api_ms=5,
                is_error=False,
                num_turns=1,
                session_id="s1",
            )
        )
        assert statuses()[-1] == IDLE_STATUS

        # 7. Clears to "idle" on disconnect()
        await enter_preparing()
        await drv.disconnect()
        assert statuses()[-1] == IDLE_STATUS

    asyncio.run(run())


def test_d3_antigravity_driver_pending_tool_preparing_and_transitions(agy_bg_env):
    """D3: AntigravityDriver handles pending tool_call/tool_call_update as preparing without creating _Call
    or emitting tool_use, flushes open text on first sight, fills stashed name/rawInput on in_progress or
    terminal status, clears on agent_message_chunk/park/end_turn/idle_flush, and unparks directly to
    preparing without spurious tool status."""
    env, agy_home = agy_bg_env
    acp_config(env, park_tool_completed=True, park_text="Parked.")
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

            # 1. Held bare turn: text chunk -> pending tool_call flushes text, emits preparing, NO tool_use
            await drv.send("work [hold_bare]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1)
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [live_text("About to edit")]})
            await _await(lambda: any(e.get("type") == "delta" and e.get("text") == "About to edit" for e in events))

            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-p1",
                            "title": "Edit app.py",
                            "status": "pending",
                            "rawInput": {"path": "app.py"},
                        }
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": True, "phase": "preparing", "detail": "Edit app.py"} in events,
                timeout=3.0,
            )
            assert any(
                e.get("type") == "message"
                and e["message"].get("kind") == "assistant"
                and "About to edit" in e["message"].get("text", "")
                for e in events
            ), events
            assert not any(
                e.get("type") == "message" and e["message"].get("kind") == "tool_use" for e in events
            ), events

            # 2. Transition tc-p1 to in_progress with omitted title/rawInput -> fills from stash, emits tool_use + tool
            events.clear()
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-p1", "status": "in_progress"}
                    ],
                },
            )
            await _await(lambda: {"type": "status", "busy": True, "phase": "tool"} in events, timeout=3.0)
            tu_msgs = [
                e["message"] for e in events if e.get("type") == "message" and e["message"].get("kind") == "tool_use"
            ]
            assert len(tu_msgs) == 1, tu_msgs
            assert tu_msgs[0]["tool"] == "Edit app.py"
            assert tu_msgs[0]["input"] == {"path": "app.py"}

            # Complete tc-p1 -> model
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [live_end("tc-p1")]})
            await _await(lambda: events[-1:] == [{"type": "status", "busy": True, "phase": "model"}], timeout=3.0)

            # 3. Two pending tools (p2 then p3): terminal status on p2 falls back to preparing(p3), then agent_message_chunk clears to model
            events.clear()
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "tool_call", "toolCallId": "tc-p2", "kind": "edit", "status": "pending"},
                        {"sessionUpdate": "tool_call", "toolCallId": "tc-p3", "name": "Write", "status": "pending"},
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": True, "phase": "preparing", "detail": "Write"} in events,
                timeout=3.0,
            )
            events.clear()
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc-p2",
                            "status": "completed",
                            "rawOutput": "done",
                        }
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": True, "phase": "preparing", "detail": "Write"} in events,
                timeout=3.0,
            )

            # agent_message_chunk clears preparing -> model
            events.clear()
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [live_text("Now typing")]})
            await _await(lambda: {"type": "status", "busy": True, "phase": "model"} in events, timeout=3.0)

            # 4. Direct in_progress tool_call behaves as before (no preparing)
            events.clear()
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "emit", "notifications": [live_start("tc-imm", "Bash", {"command": "ls"})]},
            )
            await _await(lambda: {"type": "status", "busy": True, "phase": "tool"} in events, timeout=3.0)
            assert not any(e.get("phase") == "preparing" for e in events), events
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "emit", "notifications": [live_end("tc-imm")]})

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=3.0)

            # 5. Unparking a parked turn on a pending tool_call goes straight to preparing (no spurious "tool")
            events.clear()
            await drv.send("park then pending [park_bg]", [])
            await _await(lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2)
            await _await(lambda: any(e.get("type") == "delta" for e in events))
            _write_subagent_meta(sub_dir, "sub-unpark", role="Unpark Sub", spawn_step_index=2)
            _set_agy_steps(_conv_db_path(agy_home, "sub-unpark"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])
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

            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-unpark-p",
                            "title": "Read file",
                            "status": "pending",
                        }
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": True, "phase": "preparing", "detail": "Read file"} in events,
                timeout=3.0,
            )
            assert not any(e.get("phase") == "tool" for e in events), events

            _set_agy_steps(_conv_db_path(agy_home, "sub-unpark"), [(1, STEP_PLANNER_RESPONSE, STATUS_DONE, None)])
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "finish_parked", "stop_reason": "end_turn"})
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=5.0)

            # 6. Pending tool_call outside a turn emits preparing and clears on idle flush
            events.clear()
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        {"sessionUpdate": "tool_call", "toolCallId": "tc-oob-p", "status": "pending"}
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": True, "phase": "preparing", "detail": "tool"} in events,
                timeout=3.0,
            )
            await _await(lambda: events[-1:] == [IDLE_STATUS], timeout=3.0)
        finally:
            await drv.stop()

    asyncio.run(run())


@needs_screen
def test_d3_codex_driver_never_emits_preparing(board):  # noqa: F811
    """D3: CodexDriver transitions item/started(commandExecution) directly to tool and never emits preparing."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread = codex_id(board, sid)
    live = Live(board, name)
    try:
        send(board, name, "work [hold] [quiet]")
        assert wait_for(lambda: len(requests(board, "turn/start", thread)) == 1, 5, 0.05)
        codex_op(
            board,
            thread,
            {
                "op": "notify",
                "method": "item/started",
                "params": {
                    "threadId": "__SELF__",
                    "turnId": "__TURN__",
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-1",
                        "command": "echo hi",
                        "cwd": "/work",
                        "status": "inProgress",
                    },
                },
            },
        )
        _wait_activity(board, name, lambda a: a.get("phase") == "tool")
        release(board, thread)
        _wait_activity(board, name, lambda a: a.get("phase") == "idle")
        assert not any(e.get("phase") == "preparing" for e in live.data()), live.data()
    finally:
        live.close()


# ---- D4: Runner, RunnerLink, /live SSE, and phase_activity precedence for preparing


def test_d4_constants_runner_and_link_preparing_lifecycle_and_subscribe(tmp_path, capsys):
    """D4/D7: TIMED_PHASES/DETAIL_PHASES match spec; Runner and RunnerLink preserve phase_since across
    preparing detail updates, omit None detail, log no screen_line, and replay/clear on subscribe/disconnect."""
    assert TIMED_PHASES == ("retrying", "preparing", "typing")
    assert DETAIL_PHASES == ("retrying", "preparing")

    async def scenario():
        runner = make_runner(tmp_path, [])
        runner.ready.set()
        events: list[dict] = []
        writer = SocketWriter(events.append)
        await runner.answer({"op": "subscribe"}, writer)

        events.clear()
        runner.take(status("preparing", detail="Edit"))
        assert events == [status("preparing", detail="Edit", phase_since=runner.phase_since)]
        assert (runner.busy, runner.phase, runner.phase_detail) == (True, "preparing", "Edit")
        since1 = runner.phase_since
        assert_utc_timestamp(since1)

        # Updating detail within preparing preserves phase_since
        events.clear()
        runner.take(status("preparing", detail="Write"))
        assert events == [status("preparing", detail="Write", phase_since=since1)]
        assert (runner.phase, runner.phase_detail, runner.phase_since) == ("preparing", "Write", since1)

        # Subscribe reply carries preparing phase, phase_detail, phase_since
        replay = await runner.answer({"op": "subscribe"}, writer)
        assert (replay["phase"], replay["phase_detail"], replay["phase_since"]) == ("preparing", "Write", since1)

        # None / blank detail omits "detail" from broadcast
        events.clear()
        runner.take(status("preparing", detail=None))
        assert events == [status("preparing", phase_since=since1)]
        assert (runner.phase, runner.phase_detail, runner.phase_since) == ("preparing", None, since1)

        assert "preparing" not in capsys.readouterr().out

        # Real socket subscribe replay + clear on disconnect in RunnerLink
        server = Server(make_config(tmp_path / "srv"))
        sid = str(uuid.uuid4())
        release_peer = asyncio.Event()
        peer_done = asyncio.Event()

        async def handler(reader, sock_writer):
            try:
                while line := await reader.readline():
                    req = json.loads(line)
                    if req["op"] == "subscribe":
                        rep = {
                            **subscribe_reply(),
                            "type": "reply",
                            "busy": True,
                            "phase": "preparing",
                            "phase_detail": "Edit",
                            "phase_since": TS1,
                        }
                        sock_writer.write((json.dumps(rep) + "\n").encode())
                        await sock_writer.drain()
                        await release_peer.wait()
                        return
            finally:
                sock_writer.close()
                await sock_writer.wait_closed()
                peer_done.set()

        listener = await asyncio.start_unix_server(handler, path=str(socket_of(server.config, sid)))
        link = RunnerLink(server, sid)
        try:
            assert await until(lambda: link.connected, 5)
            assert (link.busy, link.phase, link.phase_detail, link.phase_since) == (True, "preparing", "Edit", TS1)
            listener.close()
            release_peer.set()
            assert await until(lambda: not link.connected, 5)
            assert (link.busy, link.phase, link.phase_detail, link.phase_since) == (False, "idle", None, None)
        finally:
            listener.close()
            release_peer.set()
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            await listener.wait_closed()
            await asyncio.wait_for(peer_done.wait(), 5)

    asyncio.run(scenario())


def test_d4_live_sse_initial_status_includes_detail_for_preparing_and_retrying(tmp_path, monkeypatch):
    """D4: GET /api/sessions/{name}/live includes 'detail' in its initial status SSE event when
    link.phase is in DETAIL_PHASES and link.phase_detail is set, and omits it otherwise."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    _, sid = _add_claude_session(server, tmp_path, "c_live", driver="claude", running=True, status="busy")
    link = SimpleNamespace(
        connected=True,
        busy=True,
        phase="preparing",
        phase_detail="Edit",
        phase_since=TS1,
        thinking_detail=None,
        questions={},
        rate_limits=[],
        background_tasks=[],
        running_subagents=[],
        running_delegates=[],
        movable_tools=[],
        tool_outputs={},
        context=None,
    )
    server.runners[sid] = link
    monkeypatch.setattr(server, "link", lambda n: link if n == "c_live" else None)

    async def read_first_status() -> dict:
        status_code = 0
        found: list[dict] = []
        done = asyncio.Event()
        buf = b""

        async def receive():
            await done.wait()
            return {"type": "http.disconnect"}

        async def send_asgi(message):
            nonlocal status_code, buf
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                buf += message.get("body", b"")
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    decoded = line.decode(errors="replace").strip()
                    if decoded.startswith("data:"):
                        ev = json.loads(decoded[5:].strip())
                        if ev.get("type") == "status":
                            found.append(ev)
                            done.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/sessions/c_live/live",
            "raw_path": b"/api/sessions/c_live/live",
            "query_string": b"",
            "headers": [(b"authorization", b"Basic " + base64.b64encode(b"flotilla:pw"))],
            "scheme": "http",
            "server": ("127.0.0.1", 8005),
            "client": ("127.0.0.1", 12345),
        }
        task = asyncio.create_task(client.app(scope, receive, send_asgi))
        try:
            await asyncio.wait_for(done.wait(), timeout=5.0)
        finally:
            done.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        assert status_code == 200
        return found[0]

    assert asyncio.run(read_first_status()) == {
        "type": "status",
        "busy": True,
        "phase": "preparing",
        "detail": "Edit",
    }

    link.phase_detail = None
    assert asyncio.run(read_first_status()) == {
        "type": "status",
        "busy": True,
        "phase": "preparing",
    }

    link.phase = "retrying"
    link.phase_detail = "Reconnecting..."
    assert asyncio.run(read_first_status()) == {
        "type": "status",
        "busy": True,
        "phase": "retrying",
        "detail": "Reconnecting...",
    }

    link.phase = "model"
    link.phase_detail = "ignored"
    assert asyncio.run(read_first_status()) == {
        "type": "status",
        "busy": True,
        "phase": "model",
    }


def test_d4_phase_activity_strict_precedence_pre_transcript_and_eligibility(tmp_path, monkeypatch):
    """D4: doing.phase_activity enforces waiting_input > retrying > tool > preparing > subagents >
    typing > model > idle; pre-transcript server.activity() surfaces preparing (yielding to waiting_input);
    auto_reload and auto_hibernate return False while link.phase == 'preparing'."""
    chat = ChatReader()
    chat.add(user_prompt(TS0, "go"))
    turn = doing.TurnWatch()
    turn.call_start = TS0
    turn.answered = True  # after a prior thinking record

    def act(st="busy", **kw):
        return doing.phase_activity(chat, turn, [], st, TS2, epoch(TS2), **kw)

    # Idle ignores preparing
    assert act("idle", preparing=("Edit", TS1))["phase"] == "idle"

    # Preparing wins over model, typing, and subagents (even with turn.answered=True)
    p = act(preparing=("Edit", TS1), typing=True, typing_since=TS0, runner_subagents=["sub-1"])
    assert (p["phase"], p["tool"], p["since"]) == ("preparing", "Edit", TS1), p

    # Empty tool becomes None; timestamp fallback since -> turn.call_start -> base['since']
    p_none = act(preparing=("", None))
    assert (p_none["phase"], p_none["tool"], p_none["since"]) == ("preparing", None, TS0), p_none
    turn.call_start = None
    p_base = act(preparing=("Edit", None))
    assert (p_base["phase"], p_base["since"]) == ("preparing", act()["since"]), p_base

    # Open AGENT_TOOLS call (subagents) yields to preparing
    chat.add(assistant(TS1, "m-ag", [tool_use("tu-ag", "Agent", {})], usage(1, 1, 0, 0)))
    assert act(preparing=("Edit", TS1))["phase"] == "preparing"

    # Open non-agent tool yields only to retrying and waiting_input; tool beats preparing
    chat.add(assistant(TS1, "m-sh", [tool_use("tu-sh", "Bash", {"command": "ls"})], usage(1, 1, 0, 0)))
    assert act(preparing=("Edit", TS1))["phase"] == "tool"
    assert act(retry=("Reconnecting...", TS1), preparing=("Edit", TS1))["phase"] == "retrying"
    assert act("waiting", retry=("Reconnecting...", TS1), preparing=("Edit", TS1))["phase"] == "waiting_input"

    # Pre-transcript server.activity() and auto_reload / auto_hibernate eligibility
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        server.log.append({"type": "setting", "key": "auto_hibernate", "value": True, "ts": TS0})
        server.log.append({"type": "setting", "key": "auto_hibernate_minutes", "value": 1, "ts": TS0})
        link.hibernate_safe = True
        link.input_queue = []
        link.add_dirs = None
        link.movable_tools = []
        link.context = None
        link.stop_for_compact = False
        sess = server.log.board["sessions"]["w1"]

        link.busy = True
        link.phase = "preparing"
        link.phase_detail = "Edit"
        link.phase_since = TS1
        assert auto_reload.eligible(server, "w1", sess, now_mono, now_epoch) is False
        assert auto_hibernate.eligible(server, "w1", sess, now_mono, now_epoch) is False

        pre = server.activity("w1", {**sess, "status": "busy"})
        assert pre == {
            "kind": "idle",
            "tool": "Edit",
            "input": None,
            "since": TS1,
            "names": [],
            "phase": "preparing",
        }, pre

        # Yields to waiting_input when permission prompt is open
        link.questions = {"call_1": _perm_question_event(ts=TS2)}
        pre_q = server.activity("w1", {**sess, "status": "waiting"})
        assert pre_q is not None and pre_q["phase"] == "waiting_input", pre_q
    finally:
        shutil.rmtree(home)


# ---- D5: ThinkingHead derivation in Runner & RunnerLink, subscribe replay, and phase_activity


def test_d5_thinking_head_extraction_rules_and_edge_cases():
    """D5: ThinkingHead extracts ATX and **/__ headings, preserves heading across body prose,
    updates on newer heading, streams incrementally, handles plain prose, splits only on '\\n',
    iteratively strips nested **/__ markers, ignores blank/marker-only/None, caps at 72 chars, and seeds/resets."""
    assert THINKING_DETAIL_CHARS == 72

    # Bold heading + body prose -> heading stays; newer heading wins
    th = ThinkingHead()
    th.feed("**Inspecting original suite**\n\nI am checking the test file...")
    assert th.detail == "Inspecting original suite"
    th.feed("\n\n**Checking runner transitions**\n\nVerifying link...")
    assert th.detail == "Checking runner transitions"

    # Streaming partial bold heading
    th2 = ThinkingHead()
    th2.feed("**Inspect")
    assert th2.detail == "Inspect"
    th2.feed("ing**")
    assert th2.detail == "Inspecting"

    # ATX heading (# through ######) and __ heading
    th3 = ThinkingHead()
    th3.feed("### Checking tests")
    assert th3.detail == "Checking tests"
    th3.feed("\n__Underscore heading__\nbody")
    assert th3.detail == "Underscore heading"

    # Plain prose without headings -> newest non-empty line, retained across trailing \n
    th4 = ThinkingHead()
    th4.feed("Let me check the suite.\nNow reading doing.py")
    assert th4.detail == "Now reading doing.py"
    th4.feed("\n")
    assert th4.detail == "Now reading doing.py"

    # Split ONLY on "\n": chunk split across \r + \n matches single feed
    a, b = ThinkingHead(), ThinkingHead()
    a.feed("first line\r\nsecond line")
    b.feed("first line\r")
    b.feed("\nsecond line")
    assert a.detail == b.detail == "second line"

    # Nested markers *__* and _**_ leave no residual ** or __ in headings or prose
    for sample in ("** *__*nested*__* **", "plain _**_text_**_ here", "*__*only*__*"):
        t = ThinkingHead()
        t.feed(sample)
        assert t.detail is not None
        assert "**" not in t.detail and "__" not in t.detail, (sample, t.detail)

    # Whitespace-only, marker-only, non-string -> None
    for empty in ("", " ", "\n\n", "**", "__", "### ", None, 123):
        t = ThinkingHead()
        t.feed(empty)
        assert t.detail is None, (empty, t.detail)

    # 100-char heading or line truncated to <= 72 chars with no trailing whitespace
    long_line = "**" + ("word " * 25) + "**"
    tl = ThinkingHead()
    tl.feed(long_line)
    assert tl.detail is not None and len(tl.detail) <= 72 and tl.detail == tl.detail.rstrip(), tl.detail

    # seed() fallback and reset()
    ts_head = ThinkingHead()
    ts_head.seed("Seeded heading")
    assert ts_head.detail == "Seeded heading"
    ts_head.feed("   ")
    assert ts_head.detail == "Seeded heading"
    ts_head.feed("Live line")
    assert ts_head.detail == "Live line"
    ts_head.reset()
    assert ts_head.detail is None


def test_d5_runner_and_link_thinking_detail_no_extra_status_resets_and_subscribe(tmp_path):
    """D5: thinking deltas emit zero extra status events, feed after typing->model transition,
    survive no-op (True,'model')->(True,'model'), reset on block_end/phase-leave/new-turn/disconnect,
    and replay via subscribe (with legacy runner omitting thinking_detail still populating live)."""

    async def scenario():
        runner = make_runner(tmp_path, [])
        runner.ready.set()
        events: list[dict] = []
        writer = SocketWriter(events.append)
        await runner.answer({"op": "subscribe"}, writer)

        # Enter model, feed thinking deltas -> zero extra status events
        runner.take(status("model"))
        events.clear()
        runner.take(delta("**Inspecting", "thinking"))
        runner.take(delta(" suite**\nBody line", "thinking"))
        assert runner.thinking_detail == "Inspecting suite"
        assert [e for e in events if e.get("type") == "status"] == []

        # No-op (True, "model") -> (True, "model") does NOT reset thinking_detail
        runner.take(status("model"))
        assert runner.thinking_detail == "Inspecting suite"

        # subscribe reply includes thinking_detail
        replay = await runner.answer({"op": "subscribe"}, writer)
        assert replay["thinking_detail"] == "Inspecting suite"

        # typing -> model on thinking delta runs ThinkingHead.feed AFTER stream_phase
        runner.take(delta("Hello", "text"))
        assert runner.phase == "typing" and runner.thinking_detail is None
        events.clear()
        runner.take(delta("**Next step**", "thinking"))
        assert runner.phase == "model"
        assert runner.thinking_detail == "Next step"
        assert [e for e in events if e.get("type") == "status"] == [status("model")]

        # Resets on block_end, leaving model, and new turn (False -> True)
        runner.take(BLOCK_END)
        assert runner.thinking_detail is None

        for leave_ev in (status("preparing", detail="Edit"), status("tool"), status("retrying", detail="r"), status("idle")):
            runner.take(status("model"))
            runner.take(delta("**Active**", "thinking"))
            assert runner.thinking_detail == "Active"
            runner.take(leave_ev)
            assert runner.thinking_detail is None

        # RunnerLink: seeded from subscribe when busy & model; legacy subscribe omits key -> populates live; disconnect clears
        server = Server(make_config(tmp_path / "srv"))
        for omit_key in (False, True):
            sid = str(uuid.uuid4())
            release_peer = asyncio.Event()
            peer_done = asyncio.Event()

            async def handler(reader, sock_writer, omit=omit_key):
                try:
                    while line := await reader.readline():
                        req = json.loads(line)
                        if req["op"] == "subscribe":
                            rep = {**subscribe_reply(), "type": "reply", "busy": True, "phase": "model"}
                            if not omit:
                                rep["thinking_detail"] = "Seeded from runner"
                            sock_writer.write((json.dumps(rep) + "\n").encode())
                            await sock_writer.drain()
                            await release_peer.wait()
                            return
                finally:
                    sock_writer.close()
                    await sock_writer.wait_closed()
                    peer_done.set()

            listener = await asyncio.start_unix_server(handler, path=str(socket_of(server.config, sid)))
            link = RunnerLink(server, sid)
            try:
                assert await until(lambda: link.connected, 5)
                if omit_key:
                    assert link.thinking_detail is None
                    link.take(delta("**Live fallback**", "thinking"))
                    assert link.thinking_detail == "Live fallback"
                else:
                    assert link.thinking_detail == "Seeded from runner"
                listener.close()
                release_peer.set()
                assert await until(lambda: not link.connected, 5)
                assert link.thinking_detail is None
            finally:
                listener.close()
                release_peer.set()
                link.stop()
                await asyncio.gather(link.task, return_exceptions=True)
                await listener.wait_closed()
                await asyncio.wait_for(peer_done.wait(), 5)

    asyncio.run(scenario())


def test_d5_phase_activity_thinking_detail():
    """D5: doing.phase_activity includes 'detail' on model phase iff thinking_detail is non-empty
    (even when turn.answered is True), omits 'detail' when empty/None, and ignores it when idle."""
    chat = ChatReader()
    chat.add(user_prompt(TS0, "go"))
    turn = doing.TurnWatch()
    turn.call_start = TS1
    turn.answered = True

    act = doing.phase_activity(chat, turn, [], "busy", TS2, epoch(TS2), thinking_detail="Inspecting original suite")
    assert act["phase"] == "model"
    assert act["since"] == TS1
    assert act["detail"] == "Inspecting original suite"

    turn.answered = False
    for empty in (None, ""):
        act_empty = doing.phase_activity(chat, turn, [], "busy", TS2, epoch(TS2), thinking_detail=empty)
        assert act_empty["phase"] == "model"
        assert "detail" not in act_empty

    act_idle = doing.phase_activity(chat, turn, [], "idle", TS2, epoch(TS2), thinking_detail="Ignored")
    assert act_idle["phase"] == "idle"
    assert "detail" not in act_idle


# ---- D6: Frontend activity.ts, sessionColumns.tsx, DoingPanel.tsx, telegram_commands.py, starred.py


@needs_node
def test_d6_frontend_activity_parts_rank_and_doing_panel():
    """D6: activityParts/activityText format preparing and model detail; activityRank ranks preparing as
    WORKING (3); DoingPanel omits 'since ... ago' when agent.since is null/empty and keeps BackgroundTaskLine
    subagent: click link."""
    script = (
        NODE_PREAMBLE
        + ROWS_JS
        + r"""
const dir = path.join(__dirname, "src/entities/sessions");
const { activityParts, activityText } = loadModule(path.join(dir, "activity.ts"));
const { sortRows } = loadModule(path.join(dir, "sessionColumns.tsx"));
const now = Date.parse("2026-12-16T10:00:12.000Z");
const TS0 = "2026-12-16T10:00:00.000Z";

const prepEdit = { kind: "idle", tool: "Edit", input: null, since: TS0, phase: "preparing" };
const prepNoSince = { kind: "idle", tool: "Edit", input: null, since: null, phase: "preparing" };
const prepNoTool = { kind: "idle", tool: null, input: null, since: TS0, phase: "preparing" };
const modelDetail = { kind: "text", tool: null, input: null, since: TS0, phase: "model", detail: "Inspecting original suite" };
const modelNull = { kind: "text", tool: null, input: null, since: TS0, phase: "model", detail: null };
const modelOmit = { kind: "text", tool: null, input: null, since: TS0, phase: "model" };

const rows = [
  row("z-idle", { activity: act("idle", null) }),
  row("y-waiting", { activity: act("waiting_input", TS0) }),
  row("b-preparing", { activity: prepEdit }),
  row("a-model", { activity: modelOmit }),
];

console.log(JSON.stringify({
  prepEdit: { parts: activityParts(prepEdit, now), text: activityText(prepEdit, now) },
  prepNoSince: { parts: activityParts(prepNoSince, now), text: activityText(prepNoSince, now) },
  prepNoTool: { parts: activityParts(prepNoTool, now), text: activityText(prepNoTool, now) },
  modelDetail: { parts: activityParts(modelDetail, now), text: activityText(modelDetail, now) },
  modelNull: { parts: activityParts(modelNull, now), text: activityText(modelNull, now) },
  modelOmit: { parts: activityParts(modelOmit, now), text: activityText(modelOmit, now) },
  sorted: names(sortRows(rows, "-activity")),
}));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\n{proc.stdout}\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got["prepEdit"] == {"parts": {"words": "preparing Edit", "time": "12 s"}, "text": "preparing Edit · 12 s"}
    assert got["prepNoSince"] == {"parts": {"words": "preparing Edit", "time": None}, "text": "preparing Edit"}
    assert got["prepNoTool"] == {"parts": {"words": "preparing tool", "time": "12 s"}, "text": "preparing tool · 12 s"}
    assert got["modelDetail"] == {
        "parts": {"words": "thinking: Inspecting original suite", "time": "12 s"},
        "text": "thinking: Inspecting original suite · 12 s",
    }
    assert got["modelNull"] == {"parts": {"words": "thinking", "time": "12 s"}, "text": "thinking · 12 s"}
    assert got["modelOmit"] == {"parts": {"words": "thinking", "time": "12 s"}, "text": "thinking · 12 s"}
    # a-model and b-preparing both rank 3 (WORKING), sorted above y-waiting (2) and z-idle (0)
    assert got["sorted"] == ["a-model", "b-preparing", "y-waiting", "z-idle"], got["sorted"]

    # DoingPanel.tsx: DoingBody omits 'since ... ago' for null/empty agent.since, keeps it when present
    panel_script = (
        f"const DOING_PANEL = {json.dumps(str(DOING_PANEL_TSX))};\n"
        + _DOING_SSR_HARNESS
        + r"""
const mod = loadDoingPanel(
  DOING_PANEL,
  "\nexports.__DoingBody = typeof DoingBody !== 'undefined' ? DoingBody : null;\n"
);
const DoingBody = mod.__DoingBody;
if (typeof DoingBody !== "function") throw new Error("DoingBody not found");
const bodyParams = getFnParams(DOING_PANEL, "DoingBody");
const NOW = Date.parse("2026-12-16T10:01:00.000Z");

function renderBody(subagents) {
  resetHooks();
  const collapsed = { now: false, runs: false, jobs: false, tasks: false, subagents: false, background: false };
  const doingData = { activity: null, tasks: [], subagents, background_tasks: [], movable_tools: [], runs: [], jobs: [] };
  const vals = {
    d: doingData, doing: doingData, data: doingData, now: NOW, name: "agy-1",
    session: { name: "agy-1", running: true, driver: "antigravity", status: "idle", activity: null, capabilities: {} },
    running: true, phase: "idle", status: "idle", activity: null, tasks: [], runs: [], jobs: [],
    subagents, background_tasks: [], movable_tools: [], collapsed,
    prefs: { hidden: false, sideHidden: false, phoneCollapseLevel: 0, collapsed },
    loading: false, error: null, moving: () => false,
  };
  let el;
  if (bodyParams && bodyParams.length === 1 && bodyParams[0].kind === "object") {
    const props = {};
    for (const k of bodyParams[0].keys) {
      if (k in vals) props[k] = vals[k];
      else if (k.startsWith("on") || k.startsWith("set") || k.startsWith("toggle")) props[k] = () => {};
    }
    el = fakeReact.createElement(DoingBody, props);
  } else {
    el = fakeReact.createElement(DoingBody, vals);
  }
  return { html: renderTree(el), text: flatText(el) };
}

const withNull = renderBody([{ id: "s1", description: "Alpha Agent", since: null }]);
const withEmpty = renderBody([{ id: "s2", description: "Beta Agent", since: "" }]);
const withSince = renderBody([{ id: "s3", description: "Timed Agent", since: "2026-12-16T10:00:00.000Z" }]);
console.log(JSON.stringify({ withNull, withEmpty, withSince }));
"""
    )
    proc2 = run_node_eval(panel_script, FRONTEND)
    assert proc2.returncode == 0, f"node failed:\n{proc2.stdout}\n{proc2.stderr}"
    got2 = json.loads(proc2.stdout.strip().splitlines()[-1])

    assert "Alpha Agent" in got2["withNull"]["text"]
    assert "since" not in got2["withNull"]["text"].lower() and "ago" not in got2["withNull"]["text"].lower(), got2["withNull"]
    assert "Beta Agent" in got2["withEmpty"]["text"]
    assert "since" not in got2["withEmpty"]["text"].lower() and "ago" not in got2["withEmpty"]["text"].lower(), got2["withEmpty"]
    assert "Timed Agent" in got2["withSince"]["text"] and "ago" in got2["withSince"]["text"].lower(), got2["withSince"]

def test_d6_telegram_phase_text_preparing_and_thinking_detail():
    """D6: telegram_commands.phase_text formats preparing and model detail accurately."""
    now = epoch(TS2)
    assert telegram_commands.phase_text({"phase": "preparing", "tool": "Edit", "since": TS0}, now) == "preparing Edit · 12 s"
    assert telegram_commands.phase_text({"phase": "preparing", "tool": None, "since": None}, now) == "preparing tool"
    assert (
        telegram_commands.phase_text(
            {"phase": "model", "detail": "Inspecting original suite", "since": TS0}, now
        )
        == "thinking: Inspecting original suite · 12 s"
    )
    assert telegram_commands.phase_text({"phase": "model", "detail": None, "since": TS0}, now) == "thinking · 12 s"
    assert telegram_commands.phase_text({"phase": "model", "since": TS0}, now) == "thinking · 12 s"


def test_d6_starred_extract_activities_preparing_and_thinking_detail():
    """D6: starred._extract_activities formats preparing (stripping mcp prefix, falling back to tool,
    omitted when inactive) and model detail (deduplicating plain open thinking)."""
    chat = ChatReader()
    chat.add(
        assistant(
            TS0,
            "m1",
            [{"type": "thinking", "thinking": "hmm", "signature": "sig"}],
            usage(1, 1, 0, 0),
        )
    )

    prep_act = {"phase": "preparing", "tool": "mcp__flotilla__tell", "since": TS1}
    inactive = starred._extract_activities("s1", chat.items, prep_act, is_active=False)
    assert [(a["text"], a["duration_s"]) for a in inactive] == [("thinking", None)]

    active_prep = starred._extract_activities("s1", chat.items, prep_act, is_active=True)
    assert active_prep[-1] == {
        "id": f"s1:live:preparing:{TS1}",
        "text": "preparing tell",
        "started_ts": TS1,
        "duration_s": None,
    }

    active_prep_none = starred._extract_activities(
        "s1", [], {"phase": "preparing", "tool": None, "since": TS1}, is_active=True
    )
    assert active_prep_none == [
        {
            "id": f"s1:live:preparing:{TS1}",
            "text": "preparing tool",
            "started_ts": TS1,
            "duration_s": None,
        }
    ]

    active_model_detail = starred._extract_activities(
        "s1", [], {"phase": "model", "detail": "Inspecting original suite", "since": TS1}, is_active=True
    )
    assert active_model_detail == [
        {
            "id": f"s1:live:model:{TS1}",
            "text": "thinking: Inspecting original suite",
            "started_ts": TS1,
            "duration_s": None,
        }
    ]

    # Without detail, plain "thinking" deduplicates against an open thinking entry
    active_model_plain = starred._extract_activities("s1", chat.items, {"phase": "model", "since": TS1}, is_active=True)
    assert [a["text"] for a in active_model_plain] == ["thinking"]


# ---- D7: End-to-end across Claude, Codex, and Antigravity


@needs_screen
def test_d7_claude_e2e_thinking_detail_and_preparing(sdk):  # noqa: F811
    """D7: Claude E2E — thinking delta surfaces model+detail on board/doing/starred; content_block_start(tool_use,
    Edit) surfaces preparing+Edit on board/doing/starred/live/subscribe; tool transitions to tool; release to idle."""
    start(sdk)
    name, sid = sdk_new(sdk)
    send(sdk, name, "work [hold]")
    assert sdk.wait_session(name, {"status": "busy"})

    # 1. Thinking delta -> model + detail
    emit(
        sdk,
        sid,
        stream_event(
            sid,
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "thinking_delta", "thinking": "Checking tests"},
            },
        ),
    )
    act_think = _wait_activity(sdk, name, lambda a: a.get("phase") == "model" and a.get("detail") == "Checking tests")
    assert sdk.get_json(f"/api/sessions/{name}/doing")["activity"] == act_think
    card_t = cards_by_name(sdk.get_json("/api/starred"))[name]
    assert any(a["text"] == "thinking: Checking tests" for a in card_t["activities"]), card_t["activities"]

    # 2. content_block_start(tool_use, name="Edit") -> preparing + Edit across all surfaces
    emit(
        sdk,
        sid,
        stream_event(
            sid,
            {
                "type": "content_block_start",
                "index": 3,
                "content_block": {"type": "tool_use", "id": "toolu_edit", "name": "Edit", "input": {}},
            },
        ),
    )
    act_prep = _wait_activity(sdk, name, lambda a: a.get("phase") == "preparing" and a.get("tool") == "Edit")
    assert sdk.get_json(f"/api/sessions/{name}/doing")["activity"] == act_prep
    card_p = cards_by_name(sdk.get_json("/api/starred"))[name]
    assert any(a["text"] == "preparing Edit" for a in card_p["activities"]), card_p["activities"]

    replay = runner_request(sdk, sid, {"op": "subscribe"})
    assert (replay["phase"], replay["phase_detail"]) == ("preparing", "Edit"), replay

    live = Live(sdk, name)
    try:
        assert live.resp.status == 200
        initial = wait_for(
            lambda: next((e for e in live.data() if e.get("type") == "status"), None),
            5,
            0.05,
        )
        assert initial is not None
        assert {k: v for k, v in initial.items() if k != "at"} == {
            "type": "status",
            "busy": True,
            "phase": "preparing",
            "detail": "Edit",
        }
    finally:
        live.close()

    # 3. Tool execution -> phase == "tool", then release -> "idle"
    fake_op(sdk, sid, {"op": "tool", "tool_use_id": "toolu_edit", "name": "Edit", "input": {"file_path": "a.py"}})
    _wait_activity(sdk, name, lambda a: a.get("phase") == "tool")
    fake_op(sdk, sid, {"op": "tool_end", "tool_use_id": "toolu_edit", "output": "ok"})
    fake_op(sdk, sid, {"op": "release"})
    _wait_activity(sdk, name, lambda a: a.get("phase") == "idle")


@needs_screen
def test_d7_codex_e2e_thinking_detail_and_transitions(board):  # noqa: F811
    """D7: Codex E2E — reasoning summaryTextDelta updates model+detail across summaryIndex parts on
    board/doing/starred; agentMessage/delta transitions to typing and clears detail; commandExecution -> tool;
    turn/completed -> idle."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread = codex_id(board, sid)
    send(board, name, "work [hold] [quiet]")
    assert wait_for(lambda: len(requests(board, "turn/start", thread)) == 1, 5, 0.05)

    def notify(method, **params):
        codex_op(
            board,
            thread,
            {
                "op": "notify",
                "method": method,
                "params": {"threadId": "__SELF__", "turnId": "__TURN__", **params},
            },
        )

    reasoning = {"type": "reasoning", "id": "r1", "summary": [], "content": []}
    notify("item/started", item=reasoning)
    notify("item/reasoning/summaryPartAdded", itemId="r1", summaryIndex=0)
    notify(
        "item/reasoning/summaryTextDelta",
        itemId="r1",
        summaryIndex=0,
        delta="**Inspecting original suite**\n\nReading files",
    )
    act1 = _wait_activity(
        board, name, lambda a: a.get("phase") == "model" and a.get("detail") == "Inspecting original suite"
    )
    assert board.get_json(f"/api/sessions/{name}/doing")["activity"] == act1
    card1 = cards_by_name(board.get_json("/api/starred"))[name]
    assert any(a["text"] == "thinking: Inspecting original suite" for a in card1["activities"]), card1["activities"]

    # Next summaryIndex updates detail
    notify("item/reasoning/summaryPartAdded", itemId="r1", summaryIndex=1)
    notify("item/reasoning/summaryTextDelta", itemId="r1", summaryIndex=1, delta="**Checking runner**")
    _wait_activity(board, name, lambda a: a.get("phase") == "model" and a.get("detail") == "Checking runner")

    # agentMessage/delta transitions to typing and clears detail
    notify("item/completed", item={**reasoning, "summary": ["Inspecting original suite", "Checking runner"]})
    notify("item/started", item={"type": "agentMessage", "id": "a1", "text": ""})
    notify("item/agentMessage/delta", itemId="a1", delta="Hello")
    act_typ = _wait_activity(board, name, lambda a: a.get("phase") == "typing")
    assert "detail" not in act_typ, act_typ

    # commandExecution -> tool, then turn/completed -> idle
    notify(
        "item/started",
        item={"type": "commandExecution", "id": "c1", "command": "pwd", "cwd": "/work", "status": "inProgress"},
    )
    _wait_activity(board, name, lambda a: a.get("phase") == "tool")
    release(board, thread)
    _wait_activity(board, name, lambda a: a.get("phase") == "idle")


@needs_screen
def test_d7_antigravity_e2e_preparing_and_parked_subagent(sdk, monkeypatch):  # noqa: F811
    """D7: Antigravity E2E — (1) pending tool_call surfaces preparing across board/doing/starred/live then
    transitions in_progress->tool->completed->model; (2) parked turn with running native invoke_subagent
    surfaces idle+phase=='subagents' across board/doing/starred/subagents with empty background_tasks and
    delivers follow-up POST /send immediately without session/cancel."""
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
        park_text="Dispatched subagent.",
        park_auto_db=[
            [1, STEP_USER_INPUT, STATUS_DONE, None],
            [2, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
            [3, STEP_GENERIC, STATUS_DONE, None],
            [4, STEP_PLANNER_RESPONSE, STATUS_DONE, None],
        ],
    )

    name, sid = sdk_new(sdk, "--driver", "antigravity")
    acp_sid = acp_sid_of(sdk, sid)
    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

    # Part 1: pending tool_call -> preparing -> in_progress -> tool -> completed -> model -> release -> idle
    send(sdk, name, "edit something [hold_bare]")
    _wait_activity(sdk, name, lambda a: a.get("phase") == "model")

    acp_op(
        sdk,
        acp_sid,
        {
            "op": "emit",
            "notifications": [
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-agy-prep",
                    "title": "Edit app.py",
                    "status": "pending",
                    "rawInput": {"path": "app.py"},
                }
            ],
        },
    )
    act_prep = _wait_activity(sdk, name, lambda a: a.get("phase") == "preparing" and a.get("tool") == "Edit app.py")
    assert sdk.get_json(f"/api/sessions/{name}/doing")["activity"] == act_prep
    card_p = cards_by_name(sdk.get_json("/api/starred"))[name]
    assert any(a["text"] == "preparing Edit app.py" for a in card_p["activities"]), card_p["activities"]

    live = Live(sdk, name)
    try:
        assert live.resp.status == 200
        init_st = wait_for(lambda: next((e for e in live.data() if e.get("type") == "status"), None), 5, 0.05)
        assert init_st is not None
        assert {k: v for k, v in init_st.items() if k != "at"} == {
            "type": "status",
            "busy": True,
            "phase": "preparing",
            "detail": "Edit app.py",
        }
    finally:
        live.close()

    acp_op(
        sdk,
        acp_sid,
        {
            "op": "emit",
            "notifications": [{"sessionUpdate": "tool_call_update", "toolCallId": "tc-agy-prep", "status": "in_progress"}],
        },
    )
    _wait_activity(sdk, name, lambda a: a.get("phase") == "tool")
    acp_op(sdk, acp_sid, {"op": "emit", "notifications": [live_end("tc-agy-prep")]})
    _wait_activity(sdk, name, lambda a: a.get("phase") == "model")
    acp_op(sdk, acp_sid, {"op": "release"})
    _wait_activity(sdk, name, lambda a: a.get("phase") == "idle")

    # Part 2: parked turn with running native invoke_subagent sub-1
    _write_subagent_meta(
        sub_dir,
        "sub-1",
        role="Pre-LI Full-Name Implementer",
        type_name="implementer",
        spawn_step_index=3,
        mtime=FIXED_MTIME,
    )
    _set_agy_steps(_conv_db_path(agy_home, "sub-1"), [(1, STEP_GENERIC, STATUS_RUNNING, None)])

    st_p, b_p = post(sdk, f"/api/sessions/{name}/send", {"text": "spawn [park_bg]"})
    assert st_p == 200, b_p

    def parked_ok() -> bool:
        s = sdk.board()["sessions"].get(name) or {}
        act = s.get("activity") or {}
        return (
            s.get("status") == "idle"
            and act.get("phase") == "subagents"
            and act.get("names") == ["Pre-LI Full-Name Implementer"]
            and s.get("background_tasks") == []
        )

    assert wait_for(parked_ok, timeout=15, interval=0.1), sdk.board()["sessions"][name]

    doing_body = sdk.get_json(f"/api/sessions/{name}/doing")
    assert doing_body["background_tasks"] == [], doing_body
    assert [s["id"] for s in doing_body["subagents"]] == ["sub-1"], doing_body

    card = cards_by_name(sdk.get_json("/api/starred"))[name]
    assert card["background_tasks"] == [], card
    assert [s["id"] for s in card["subagents"]] == ["sub-1"], card

    subs = {r["id"]: r for r in sdk.get_json(f"/api/sessions/{name}/subagents")}
    assert subs["sub-1"]["state"] == "running", subs

    st2, b2 = post(sdk, f"/api/sessions/{name}/send", {"text": "follow up now"})
    assert st2 == 200, b2
    assert wait_for(
        lambda: any(
            it.get("kind") == "assistant" and "ack: follow up now" in it.get("text", "")
            for it in sdk.get_json(f"/api/sessions/{name}/chat")["items"]
        ),
        timeout=15,
        interval=0.1,
    )
    q_body = sdk.get_json(f"/api/sessions/{name}/queue")
    assert waiting_behind(q_body, b2["id"]) is None, q_body
    assert acp_requests(sdk, acp_sid, "session/cancel") == []


# ---- D8: Properties (Hypothesis)


_THINK_ATOMS = st.one_of(
    st.sampled_from(["**", "__", "*__*", "_**_", "#", "## ", "### ", "\n", "\r", "\r\n", " ", "\t"]),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=0, max_size=18),
)


@given(chunks=st.lists(_THINK_ATOMS, min_size=1, max_size=30))
@example(["**Inspect", "ing**\r", "\nBody *__*nested*__*"])
@example(["**", "*__*", "**", "\n", "plain _**_line_**_"])
def test_d8_property_thinking_head_chunk_split_invariance_and_bounds(chunks):
    """D8: feeding arbitrary multi-line Unicode text chunk-by-chunk yields the exact same ThinkingHead.detail
    as feeding the concatenated text at once, and detail satisfies single-line/length/marker bounds."""
    whole_text = "".join(chunks)

    whole = ThinkingHead()
    whole.feed(whole_text)

    split = ThinkingHead()
    for part in chunks:
        split.feed(part)

    assert split.detail == whole.detail, (chunks, split.detail, whole.detail)
    detail = whole.detail
    if detail is not None:
        assert isinstance(detail, str) and len(detail) > 0
        assert len(detail) <= THINKING_DETAIL_CHARS
        assert detail == detail.strip()
        assert "\n" not in detail and "\r" not in detail
        assert "**" not in detail and "__" not in detail


_LIVE_EVENTS = st.one_of(
    st.sampled_from([status("idle"), status("model"), status("tool"), BLOCK_END]),
    st.builds(
        lambda d: status("preparing", detail=d),
        st.sampled_from([None, "", "Edit", "Write", "Bash"]),
    ),
    st.builds(
        lambda d: status("retrying", detail=d),
        st.sampled_from([None, "", "Reconnecting... 1/5", "Reconnecting... 2/5"]),
    ),
    st.builds(
        delta,
        st.sampled_from(["", " ", "\n\n", "a", "**Plan**", "**Step", " two**\nbody", "### Head", "plain\n"]),
        st.sampled_from(["text", "thinking"]),
        st.integers(0, 1),
    ),
)


@given(sequence=st.lists(_LIVE_EVENTS, min_size=1, max_size=50))
@example(
    [
        status("model"),
        delta("**Inspect**", "thinking"),
        delta("hi", "text"),
        delta("**Next**", "thinking"),
        status("preparing", detail="Edit"),
        status("preparing", detail="Write"),
        BLOCK_END,
    ]
)
def test_d8_property_runner_and_link_live_state_equivalence(sequence):
    """D8: over arbitrary status/delta/block_end sequences, updated Runner+RunnerLink and legacy-stream
    RunnerLink agree on (busy, phase, phase_detail, thinking_detail), never emit consecutive duplicate
    SSE status events, and always keep thinking_detail is None when not busy or phase != 'model'."""

    async def scenario(tmp_path: Path):
        runner = make_runner(tmp_path, [])
        server = Server(runner.config)
        new, old = (RunnerLink(server, str(uuid.uuid4())) for _ in range(2))
        queues = [asyncio.Queue(), asyncio.Queue()]
        for link, queue in zip((new, old), queues, strict=True):
            server.live.setdefault(link.session_id, set()).add(queue)
        runner.ready.set()
        await runner.answer({"op": "subscribe"}, SocketWriter(new.take))
        # Legacy subscribe reply omits thinking_detail and preparing replay fields
        old.take(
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
        last_statuses: list[dict | None] = [None, None]
        try:
            for event in sequence:
                runner.take(event)
                old.take(event)

                expected = (runner.busy, runner.phase, runner.phase_detail, runner.thinking_detail)
                for state in (runner, new, old):
                    assert (state.busy, state.phase, state.phase_detail, state.thinking_detail) == expected
                    if not state.busy or state.phase != "model":
                        assert state.thinking_detail is None
                    assert state.phase_detail is None or state.phase in DETAIL_PHASES

                for idx, queue in enumerate(queues):
                    while not queue.empty():
                        emitted = queue.get_nowait()
                        if emitted["type"] == "status":
                            cur = {k: v for k, v in emitted.items() if k != "at"}
                            assert cur != last_statuses[idx], (idx, cur, last_statuses[idx])
                            last_statuses[idx] = cur
        finally:
            new.stop()
            old.stop()
            await asyncio.gather(new.task, old.task, return_exceptions=True)

    with tempfile.TemporaryDirectory(prefix="las-live-") as td:
        asyncio.run(scenario(Path(td)))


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
    """D8: over arbitrary (O_extra, B_db, B_sub, D) transitions (including B_sub -> O_extra -> 0),
    emitting background_tasks (len B_db), running_subagents (len B_sub), and forced reload_work
    preserves len(link.background_tasks) == B_db, len(link.running_subagents) == B_sub, and
    link.reload_work == O_extra + B_db + B_sub + D >= 0."""
    full_seq = list(transitions) + [(0, 0, 1, 0), (1, 0, 0, 0), (0, 0, 0, 0)]
    with tempfile.TemporaryDirectory(prefix="las-rw-") as td:
        root = Path(td)
        conv_id = "conv-las-rw"
        server, home = _make_server(root, _stale_events(name="w1", conv_id=conv_id, driver="antigravity"), prefix="lrw-")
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
                prev_o, prev_db, prev_sub, prev_d = 0, 0, 0, 0
                for step_i, (o_new, db_new, sub_new, d_new) in enumerate(full_seq):
                    total = o_new + db_new + sub_new + d_new
                    if db_new != prev_db:
                        link.take(
                            {
                                "type": "background_tasks",
                                "tasks": [
                                    {
                                        "id": f"db-{k}",
                                        "kind": "timer",
                                        "command": f"timer {k}",
                                        "waits_for": "5m",
                                        "started_at": FALLBACK_TS,
                                    }
                                    for k in range(db_new)
                                ],
                            }
                        )
                    if sub_new != prev_sub:
                        link.take({"type": "running_subagents", "ids": [f"s-{k}" for k in range(sub_new)]})
                    if (db_new, sub_new) != (prev_db, prev_sub) or (o_new, d_new) != (prev_o, prev_d):
                        link.take({"type": "reload_work", "count": total})

                    assert link.reload_work >= 0, (step_i, link.reload_work)
                    assert len(link.background_tasks) == db_new, (step_i, link.background_tasks, db_new)
                    assert len(link.running_subagents) == sub_new, (step_i, link.running_subagents, sub_new)
                    assert link.reload_work == total, (step_i, link.reload_work, total)
                    prev_o, prev_db, prev_sub, prev_d = o_new, db_new, sub_new, d_new

            asyncio.run(run_seq())
        finally:
            shutil.rmtree(home, ignore_errors=True)
