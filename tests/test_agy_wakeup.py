"""Tests for specs/agy-wakeup.md D1-D10: Antigravity out-of-band and subagent wakeups."""

import asyncio
import json
import sqlite3
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest
from acp_fake import (
    acp_config,
    acp_inbox,
    acp_op,
    acp_requests,
    acp_sid_of,
    install_acp_fake,
)
from conftest import needs_screen, wait_for
from ctl_fixtures import start
from hypothesis import given
from hypothesis import strategies as st
from sdk_fixtures import sdk_new
import agy_transcript_fixtures as fx
from test_antigravity_driver import DriverEnv, agy_jsonl, read_jsonl

from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver

EXPECTED_SUBAGENT_WAKE_PROMPT = "Your subagents have finished; check their results."
EXPECTED_OOB_WAKE_PROMPT = "An out-of-band wakeup arrived; check it and continue."


async def _await(pred, timeout: float = 5.0, msg="timed out waiting for condition") -> None:
    ok = await asyncio.to_thread(wait_for, pred, timeout, 0.02)
    assert ok, msg() if callable(msg) else msg


def _brain_dirs(agy_home: Path, acp_sid: str) -> tuple[Path, Path, Path, Path]:
    base = agy_home / "brain" / acp_sid / ".system_generated"
    msg_dir = base / "messages"
    undel_dir = msg_dir / "undelivered"
    sub_dir = base / "subagents"
    conv_dir = agy_home / "conversations"
    return msg_dir, undel_dir, sub_dir, conv_dir


def _conv_db_path(agy_home: Path, conv_id: str) -> Path:
    return agy_home / "conversations" / f"{conv_id}.db"


def _set_db_steps(db_path: Path, rows: list[tuple[int, int]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, status INTEGER)")
        conn.execute("DELETE FROM steps")
        conn.executemany("INSERT INTO steps (idx, status) VALUES (?, ?)", rows)
        conn.commit()


def _write_message(
    msg_dir: Path,
    undel_dir: Path,
    msg_id: str,
    *,
    priority: str = "MESSAGE_PRIORITY_HIGH",
    sender: str = "system",
    content: str = "Wake up.",
    hide_from_user: bool | None = None,
    render_details: dict | None = None,
    undelivered: bool = True,
) -> None:
    msg_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "id": msg_id,
        "priority": priority,
        "sender": sender,
        "content": content,
    }
    if hide_from_user is not None:
        payload["hideFromUser"] = hide_from_user
    if render_details is not None:
        payload["renderDetails"] = render_details
    (msg_dir / f"{msg_id}.json").write_text(json.dumps(payload))
    if undelivered:
        undel_dir.mkdir(parents=True, exist_ok=True)
        (undel_dir / msg_id).write_text("")


def _write_subagent(sub_dir: Path, sub_id: str, state: str = "SUBAGENT_STATE_ALIVE") -> None:
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"{sub_id}.json").write_text(json.dumps({"conversationId": sub_id, "state": state}))


def _prompt_requests(env: DriverEnv, acp_sid: str) -> list[dict]:
    return acp_requests(env, acp_sid, "session/prompt")


def _prompt_texts(env: DriverEnv, acp_sid: str) -> list[str]:
    out = []
    for req in _prompt_requests(env, acp_sid):
        prompt = req["params"].get("prompt") or []
        out.append("".join(b.get("text", "") for b in prompt if isinstance(b, dict) and b.get("type") == "text"))
    return out


def _chat_items_from_jsonl(path: Path) -> list[dict]:
    reader = ChatReader()
    for rec in read_jsonl(path):
        reader.add(rec)
    return reader.items


def _chunk(text: str) -> dict:
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


def _tool_start(call_id: str, title: str = "Bash", raw_input: dict | None = None) -> dict:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "title": title,
        "status": "in_progress",
        "rawInput": raw_input if raw_input is not None else {"command": "echo hi"},
    }


def _tool_end(call_id: str, status: str = "completed", raw_output: str = "hi\n") -> dict:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "status": status,
        "rawOutput": raw_output,
    }


@pytest.fixture
def agy_env(tmp_path, monkeypatch):
    """Isolated DriverEnv with temp FLOTILLA_AGY_HOME so real ~/.gemini/antigravity-cli is never touched."""
    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    return env, agy_home


# ---- Interface constants


def test_interface_wake_prompt_constants():
    """Interface: SUBAGENT_WAKE_PROMPT and OOB_WAKE_PROMPT constants on flotilla.drivers.antigravity."""
    assert antigravity.SUBAGENT_WAKE_PROMPT == EXPECTED_SUBAGENT_WAKE_PROMPT
    assert antigravity.OOB_WAKE_PROMPT == EXPECTED_OOB_WAKE_PROMPT


# ---- D1: Undelivered high-priority wakeup while idle


def test_d1_undelivered_high_priority_wakeup_while_idle(agy_env, monkeypatch):
    """D1: undelivered MESSAGE_PRIORITY_HIGH file wakes idle driver once with OOB_WAKE_PROMPT, records notice, returns idle."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events)
            events.clear()

            _write_message(
                msg_dir,
                undel_dir,
                "m1",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-3370",
                render_details={"messageTitle": "25s timer: Timer has expired"},
                content="Check tests.",
            )

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: (f"prompts={_prompt_requests(env, acp_sid)}", f"events={events}"),
            )

            # Even if undel_dir / "m1" stays on disk, no second prompt fires over 0.25 s
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 1
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())

    assert antigravity.OOB_WAKE_PROMPT == EXPECTED_OOB_WAKE_PROMPT
    reqs = _prompt_requests(env, acp_sid)
    assert len(reqs) == 1
    assert reqs[0]["params"]["prompt"] == [{"type": "text", "text": antigravity.OOB_WAKE_PROMPT}]

    records = read_jsonl(agy_jsonl(env.state, cfg.session_id))
    expected_notif = f"<task-notification><summary>{antigravity.OOB_WAKE_PROMPT}</summary></task-notification>"
    assert any(
        r.get("type") == "user"
        and (r.get("message") or {}).get("content") == [{"type": "text", "text": expected_notif}]
        for r in records
    ), records

    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert any(it.get("kind") == "notice" and it.get("text") == antigravity.OOB_WAKE_PROMPT for it in items), items
    assert events[-1] == {"type": "status", "busy": False, "phase": "idle"}


# ---- D2: Coalescing and priority filtering


def test_d2_coalesces_simultaneous_high_messages_and_ignores_low(agy_env, monkeypatch):
    """D2: two simultaneous HIGH messages (hideFromUser false/true) + one LOW message send exactly one OOB_WAKE_PROMPT."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)

            _write_message(
                msg_dir,
                undel_dir,
                "m_timer",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-1",
                content="Timer done",
                hide_from_user=False,
                undelivered=False,
            )
            _write_message(
                msg_dir,
                undel_dir,
                "m_swarm",
                priority="MESSAGE_PRIORITY_HIGH",
                sender="peer-worker",
                content="Swarm msg",
                hide_from_user=True,
                undelivered=False,
            )
            _write_message(
                msg_dir,
                undel_dir,
                "m_cancel",
                priority="MESSAGE_PRIORITY_LOW",
                sender="system",
                content="Cancelled",
                hide_from_user=True,
                undelivered=False,
            )
            undel_dir.mkdir(parents=True, exist_ok=True)
            for mid in ("m_cancel", "m_swarm", "m_timer"):
                (undel_dir / mid).write_text("")

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) >= 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: _prompt_requests(env, acp_sid),
            )
            await asyncio.sleep(0.25)
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [antigravity.OOB_WAKE_PROMPT]


def test_d2_low_priority_only_sends_zero_prompts(agy_env, monkeypatch):
    """D2: when undel_dir contains only MESSAGE_PRIORITY_LOW files, drv sends zero prompts."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()

    async def run():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
            _write_message(
                msg_dir,
                undel_dir,
                "m_cancel",
                priority="MESSAGE_PRIORITY_LOW",
                sender="system",
                content="Command cancelled",
                hide_from_user=True,
            )
            _write_message(
                msg_dir,
                undel_dir,
                "m_info",
                priority="MESSAGE_PRIORITY_LOW",
                sender=f"{acp_sid}/task-2",
                content="Low priority note",
                hide_from_user=False,
            )
            await asyncio.sleep(0.25)
            assert _prompt_requests(env, acp_sid) == []
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D3: Subagent completion wakeup when none is still running


@pytest.mark.parametrize("sub2_initial", ["active_status_1", "missing", "empty"])
def test_d3_subagent_completion_wakes_only_when_none_still_running(agy_env, monkeypatch, sub2_initial):
    """D3: finishing sub-1 while sub-2 is active/missing/empty sends zero prompts; finishing sub-2 sends one SUBAGENT_WAKE_PROMPT."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-1")
            sub2_db = _conv_db_path(agy_home, "sub-2")

            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub1_db, [(1, 2)])
            _write_subagent(sub_dir, "sub-2", "SUBAGENT_STATE_ALIVE")
            if sub2_initial == "active_status_1":
                _set_db_steps(sub2_db, [(1, 1)])
            elif sub2_initial == "empty":
                _set_db_steps(sub2_db, [])

            await asyncio.sleep(0.15)
            assert _prompt_requests(env, acp_sid) == []

            # Step 1: finish sub-1 while sub-2 is still running
            _set_db_steps(sub1_db, [(1, 3)])
            await asyncio.sleep(0.25)
            assert _prompt_requests(env, acp_sid) == []

            # Step 2: finish sub-2 -> exactly one SUBAGENT_WAKE_PROMPT within 1.0 s
            _set_db_steps(sub2_db, [(1, 3)])
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: (_prompt_requests(env, acp_sid), events),
            )
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 1
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert antigravity.SUBAGENT_WAKE_PROMPT == EXPECTED_SUBAGENT_WAKE_PROMPT
    assert _prompt_texts(env, acp_sid) == [antigravity.SUBAGENT_WAKE_PROMPT]
    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert any(it.get("kind") == "notice" and it.get("text") == antigravity.SUBAGENT_WAKE_PROMPT for it in items), items


# ---- D4: Immediate send_message/timer vs deferred has gone idle


def test_d4_1_defers_system_idle_notice_until_all_subagents_finish(agy_env, monkeypatch):
    """D4.1: system 'has gone idle' notice for finished sub-1 defers while sub-2 runs, then sends one SUBAGENT_WAKE_PROMPT."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-1")
            sub2_db = _conv_db_path(agy_home, "sub-2")

            _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub1_db, [(1, 2)])
            _write_subagent(sub_dir, "sub-2", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub2_db, [(1, 2)])
            await asyncio.sleep(0.15)

            _set_db_steps(sub1_db, [(1, 3)])
            _write_message(
                msg_dir,
                undel_dir,
                "idle-sub-1",
                priority="MESSAGE_PRIORITY_HIGH",
                sender="system",
                content="Subagent sub-1 has gone idle and finished.",
            )
            await asyncio.sleep(0.25)
            assert _prompt_requests(env, acp_sid) == []

            _set_db_steps(sub2_db, [(1, 3)])
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: _prompt_requests(env, acp_sid),
            )
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 1
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [antigravity.SUBAGENT_WAKE_PROMPT]


@pytest.mark.parametrize("kind", ["subagent_send_message", "schedule_timer"])
def test_d4_2_explicit_message_or_timer_wakes_immediately_then_remaining_subagent(agy_env, monkeypatch, kind):
    """D4.2: explicit subagent message or timer wakes immediately with OOB_WAKE_PROMPT; later silent sub-2 finishes with SUBAGENT_WAKE_PROMPT."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub1_db = _conv_db_path(agy_home, "sub-1")
            sub2_db = _conv_db_path(agy_home, "sub-2")

            if kind == "subagent_send_message":
                _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
                _set_db_steps(sub1_db, [(1, 2)])
            _write_subagent(sub_dir, "sub-2", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub2_db, [(1, 2)])
            await asyncio.sleep(0.15)

            if kind == "subagent_send_message":
                _set_db_steps(sub1_db, [(1, 3)])
                sender = "sub-1"
                content = "Direct subagent finding."
            else:
                sender = f"{acp_sid}/task-1"
                content = "25s timer: Timer has expired"

            _write_message(
                msg_dir,
                undel_dir,
                "immediate-1",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=sender,
                content=content,
            )

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: _prompt_requests(env, acp_sid),
            )
            await asyncio.sleep(0.2)
            assert len(_prompt_requests(env, acp_sid)) == 1

            _set_db_steps(sub2_db, [(1, 3)])
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 2
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
                msg=lambda: _prompt_requests(env, acp_sid),
            )
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 2
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [
        antigravity.OOB_WAKE_PROMPT,
        antigravity.SUBAGENT_WAKE_PROMPT,
    ]


# ---- D5: Pre-existing, killed, in-turn-delivered, and revival


@pytest.mark.parametrize("resume", [False, True])
def test_d5_1_preexisting_undelivered_and_subagents_trigger_zero_wakeups(agy_env, monkeypatch, resume):
    """D5.1: pre-existing undel_dir and finished/stale subagents at start(resume=False/True) trigger zero wakeups."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()

    async def run():
        if resume:
            drv1 = AntigravityDriver(lambda _: None)
            await drv1.start(cfg)
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv1.stop()
        else:
            acp_sid = "acp-preexisting"
            acp_config(env, fixed_acp_sid=acp_sid)

        msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
        _write_message(
            msg_dir,
            undel_dir,
            "old-high",
            priority="MESSAGE_PRIORITY_HIGH",
            sender=f"{acp_sid}/task-0",
            content="Old timer",
        )
        _write_subagent(sub_dir, "sub-done", "SUBAGENT_STATE_ALIVE")
        _set_db_steps(_conv_db_path(agy_home, "sub-done"), [(1, 3)])
        _write_subagent(sub_dir, "sub-stale", "SUBAGENT_STATE_ALIVE")
        _set_db_steps(_conv_db_path(agy_home, "sub-stale"), [(1, 2)])

        drv2 = AntigravityDriver(lambda _: None)
        await drv2.start(replace(cfg, resume=resume))
        try:
            await asyncio.sleep(0.25)
            assert _prompt_requests(env, acp_sid) == []
        finally:
            await drv2.stop()

    asyncio.run(run())


def test_d5_2_killed_subagent_removed_and_triggers_no_wakeup(agy_env, monkeypatch):
    """D5.2: a subagent transitioning to SUBAGENT_STATE_KILLED is removed from awaited subagents and triggers no wakeup."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            kill_db = _conv_db_path(agy_home, "sub-kill")
            other_db = _conv_db_path(agy_home, "sub-other")

            _write_subagent(sub_dir, "sub-kill", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(kill_db, [(1, 2)])
            await asyncio.sleep(0.15)

            # Kill sub-kill and mark its DB finished -> no wakeup
            _write_subagent(sub_dir, "sub-kill", "SUBAGENT_STATE_KILLED")
            _set_db_steps(kill_db, [(1, 3)])
            await asyncio.sleep(0.25)
            assert _prompt_requests(env, acp_sid) == []

            # Also verify killed sub-kill does not block sub-other from waking when sub-other finishes
            _write_subagent(sub_dir, "sub-other", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(other_db, [(1, 2)])
            await asyncio.sleep(0.15)
            _set_db_steps(other_db, [(1, 3)])
            await _await(lambda: len(_prompt_requests(env, acp_sid)) == 1, timeout=1.0)
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [antigravity.SUBAGENT_WAKE_PROMPT]


@pytest.mark.parametrize("variant", ["sender_sub_id_no_read_json", "sender_system_read_true"])
def test_d5_3_subagent_delivered_during_turn_triggers_zero_extra_wakeups(agy_env, monkeypatch, variant):
    """D5.3: subagent spawned and finished during a turn with HIGH message already delivered triggers zero extra wakeups."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

            await drv.send("delegate [hold]", [])
            await _await(lambda: len(_prompt_requests(env, acp_sid)) == 1)

            _write_subagent(sub_dir, "sub-inturn", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-inturn"), [(1, 3)])
            if variant == "sender_sub_id_no_read_json":
                _write_message(
                    msg_dir,
                    undel_dir,
                    "m-inturn",
                    priority="MESSAGE_PRIORITY_HIGH",
                    sender="sub-inturn",
                    content="Finished in turn.",
                    undelivered=False,
                )
            else:
                _write_message(
                    msg_dir,
                    undel_dir,
                    "m-inturn",
                    priority="MESSAGE_PRIORITY_HIGH",
                    sender="system",
                    content="Subagent sub-inturn has gone idle.",
                    undelivered=False,
                )
                (msg_dir / "read.json").write_text(json.dumps({"m-inturn": True}))

            events.clear()
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events)
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 1
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d5_4_revived_subagent_wakes_once_for_new_completion(agy_env, monkeypatch):
    """D5.4: a previously woken subagent revived to [(1, 3), (2, 1)] and finished at [(1, 3), (2, 3)] wakes once."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub_db = _conv_db_path(agy_home, "sub-revive")

            _write_subagent(sub_dir, "sub-revive", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub_db, [(1, 2)])
            await asyncio.sleep(0.15)
            _set_db_steps(sub_db, [(1, 3)])

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
            )

            # Revive with a new running step
            _set_db_steps(sub_db, [(1, 3), (2, 1)])
            await asyncio.sleep(0.2)
            assert len(_prompt_requests(env, acp_sid)) == 1

            # Finish revived step
            _set_db_steps(sub_db, [(1, 3), (2, 3)])
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 2
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=1.0,
            )
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 2
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [
        antigravity.SUBAGENT_WAKE_PROMPT,
        antigravity.SUBAGENT_WAKE_PROMPT,
    ]


# ---- D6: Busy turns, outside-turn flush, and send/peer precedence


def test_d6_1_busy_turn_and_queued_prompts_defer_wakeup_until_idle(agy_env, monkeypatch):
    """D6.1: arrivals during _in_turn or while prompts are queued wait until idle, then wake once."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)

            await drv.send("first [hold]", [])
            await _await(lambda: len(_prompt_requests(env, acp_sid)) == 1)
            await drv.send("queued second", [])

            _write_message(
                msg_dir,
                undel_dir,
                "m-busy",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-5",
                content="Arrived while busy",
            )
            await asyncio.sleep(0.2)
            assert len(_prompt_requests(env, acp_sid)) == 1

            events.clear()
            acp_op(env, acp_sid, {"op": "release"})
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 3
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=2.0,
                msg=lambda: (_prompt_texts(env, acp_sid), events),
            )
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 3
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [
        "first [hold]",
        "queued second",
        antigravity.OOB_WAKE_PROMPT,
    ]


def test_d6_1_outside_turn_idle_flush_defers_wakeup_until_flushed(agy_env, monkeypatch):
    """D6.1: arrivals while _idle_flush_task / _open_tools is active do not wake until flush completes."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.35)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)

            acp_op(
                env,
                acp_sid,
                {"op": "emit", "notifications": [_chunk("oob text"), _tool_start("tc-open", "Bash")]},
            )
            await _await(lambda: any(e.get("type") == "delta" and e.get("text") == "oob text" for e in events))

            _write_message(
                msg_dir,
                undel_dir,
                "m-flush",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-6",
                content="Arrived during idle flush",
            )
            await asyncio.sleep(0.15)
            assert _prompt_requests(env, acp_sid) == []

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and events
                and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=2.0,
                msg=lambda: (_prompt_texts(env, acp_sid), events),
            )
            await asyncio.sleep(0.2)
            assert len(_prompt_requests(env, acp_sid)) == 1
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert _prompt_texts(env, acp_sid) == [antigravity.OOB_WAKE_PROMPT]


@pytest.mark.parametrize("method", ["send", "peer"])
def test_d6_2_send_or_peer_before_poll_marks_finished_subagents_handled(agy_env, monkeypatch, method):
    """D6.2: starting send() or peer() after a subagent finished before the next poll marks it handled with no follow-up wake."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.3)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)
            sub_db = _conv_db_path(agy_home, "sub-race")

            _write_subagent(sub_dir, "sub-race", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(sub_db, [(1, 2)])
            # Wait past first poll (0.3 s) so sub-race is awaited, leaving ~0.2 s before next poll at 0.6 s
            await asyncio.sleep(0.4)

            events.clear()
            _set_db_steps(sub_db, [(1, 3)])
            if method == "send":
                await drv.send("user turn", [])
            else:
                await drv.peer("peer turn", {"from": "lead", "kind": "ask", "id": "m1"})

            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 1
                and {"type": "status", "busy": False, "phase": "idle"} in events,
                timeout=2.0,
            )
            await asyncio.sleep(0.45)
            assert len(_prompt_requests(env, acp_sid)) == 1
            return acp_sid
        finally:
            await drv.stop()

    acp_sid = asyncio.run(run())
    assert len(_prompt_requests(env, acp_sid)) == 1


# ---- D7: Existing parent DB sync preserved without false prompts


def test_d7_parent_transcript_lines_show_with_zero_prompts(agy_env, monkeypatch):
    """D7: a text and a failed call written to T while idle show with zero session/prompt calls and no busy status."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events)
            events.clear()
            fx.add(
                fx.transcript(agy_home, acp_sid),
                fx.text(1, "parent oob reply"),
                fx.calls(2, [("run_command", {"CommandLine": "false"})]),
                fx.result(3, "exit 1", "ERROR"),
            )
            await _await(
                lambda: any(it.get("kind") == "tool" and it.get("id") == "agy_S_2_0"
                            for it in fx.chat(env, cfg.session_id)),
                timeout=3.0,
                msg=lambda: events,
            )
            await asyncio.sleep(0.25)
            assert drv.busy is False and drv.phase == "idle"
            assert not any(e.get("type") == "status" and e.get("busy") is True for e in events), events
            assert acp_inbox(env, cfg.session_id) == []
            assert _prompt_requests(env, acp_sid) == []
        finally:
            await drv.stop()

    asyncio.run(run())
    items = fx.chat(env, cfg.session_id)
    assert any(it.get("kind") == "assistant" and it.get("text") == "parent oob reply" for it in items), items
    tool = next(it for it in items if it.get("kind") == "tool" and it.get("id", "").endswith("_2_0"))
    assert tool["error"] is True, tool


def test_d26_lines_and_wakeup_in_one_poll_lines_come_first_and_one_prompt_is_sent(agy_env, monkeypatch):
    """D26: one poll that finds new T lines and an undelivered high-priority message: the lines come before the
    task-notification record, and one prompt is sent."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events)
            events.clear()
            _write_message(
                msg_dir,
                undel_dir,
                "m2",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-1",
                render_details={"messageTitle": "Timer"},
                content="Check tests.",
            )
            fx.add(fx.transcript(agy_home, acp_sid), fx.text(1, "seen first"))
            await _await(lambda: len(_prompt_requests(env, acp_sid)) == 1, timeout=3.0, msg=lambda: events)
            await asyncio.sleep(0.25)
            assert len(_prompt_requests(env, acp_sid)) == 1
        finally:
            await drv.stop()

    asyncio.run(run())
    items = fx.chat(env, cfg.session_id)
    kinds = [(it.get("kind"), it.get("text")) for it in items]
    i_seen = kinds.index(("assistant", "seen first"))
    wake = [i for i, it in enumerate(items) if "task-notification" in str(it.get("text", "")) or it.get("kind") == "notice"]
    assert wake and min(wake) > i_seen, kinds


# ---- D8: Resilience and shutdown cleanup


def test_d8_1_resilience_missing_corrupt_locked_files_and_delayed_json(agy_env, monkeypatch):
    """D8.1: missing brain/, missing/corrupt message JSON (retried when JSON appears), corrupt subagent JSON, and
    corrupt/locked subagent DB emit no error event and keep drv.send working."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

            # 1. Missing brain/<acp_id>/
            await asyncio.sleep(0.15)
            assert not any(e.get("type") == "error" for e in events)

            # 2. undel_dir file with missing .json, then .json appears later and wakes once
            undel_dir.mkdir(parents=True, exist_ok=True)
            (undel_dir / "delayed").write_text("")
            await asyncio.sleep(0.15)
            assert _prompt_requests(env, acp_sid) == []
            _write_message(
                msg_dir,
                undel_dir,
                "delayed",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-9",
                content="Appeared later",
                undelivered=False,
            )
            await _await(lambda: len(_prompt_requests(env, acp_sid)) == 1, timeout=1.0)

            # 3. Corrupt message JSON in undel_dir
            (msg_dir / "bad-msg.json").write_text("{corrupt")
            (undel_dir / "bad-msg").write_text("")

            # 4. Corrupt subagent JSON
            sub_dir.mkdir(parents=True, exist_ok=True)
            (sub_dir / "bad-sub.json").write_text("{corrupt")

            # 5. Corrupt subagent DB
            _write_subagent(sub_dir, "sub-corrupt", "SUBAGENT_STATE_ALIVE")
            corrupt_db = _conv_db_path(agy_home, "sub-corrupt")
            corrupt_db.parent.mkdir(parents=True, exist_ok=True)
            corrupt_db.write_bytes(b"not sqlite")

            # 6. Locked subagent DB
            _write_subagent(sub_dir, "sub-locked", "SUBAGENT_STATE_ALIVE")
            locked_db = _conv_db_path(agy_home, "sub-locked")
            _set_db_steps(locked_db, [(1, 3)])
            lock_conn = sqlite3.connect(locked_db, isolation_level=None)
            lock_conn.execute("BEGIN EXCLUSIVE")
            try:
                await asyncio.sleep(0.2)
            finally:
                lock_conn.rollback()
                lock_conn.close()

            await drv.send("still alive", [])
            await _await(
                lambda: any(
                    e.get("type") == "message" and e["message"].get("text") == "ack: still alive" for e in events
                ),
                timeout=3.0,
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    assert not any(e.get("type") == "error" for e in events), events


@pytest.mark.parametrize("how", ["stop", "unexpected_exit"])
def test_d8_2_stop_and_unexpected_exit_cancel_db_watch_and_send_no_wakeups(agy_env, monkeypatch, how):
    """D8.2: stop() and unexpected ACP subprocess exit cancel and await _db_watch_task without sending wakeups afterwards."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)

        if how == "stop":
            await drv.stop()
        else:
            acp_op(env, acp_sid, {"op": "exit", "code": 1}, wait=False)
            await _await(
                lambda: any(e.get("type") == "error" and e.get("ended") for e in events)
                and not drv.busy
                and (drv._db_watch_task is None or drv._db_watch_task.done()),
                timeout=3.0,
                msg=lambda: events,
            )

        assert drv._db_watch_task is None or drv._db_watch_task.done()

        _write_message(
            msg_dir,
            undel_dir,
            "after-exit",
            priority="MESSAGE_PRIORITY_HIGH",
            sender=f"{acp_sid}/task-99",
            content="Too late",
        )
        await asyncio.sleep(0.2)
        assert _prompt_requests(env, acp_sid) == []

        if how == "unexpected_exit":
            await drv.stop()

    asyncio.run(run())


def test_shutdown_cancels_worker_during_park_waiter_cleanup(agy_env):
    """D8 (overnight reduction): propagate shutdown cancellation as the prompt finishes."""
    env, _ = agy_env
    cfg = env.config()

    async def run():
        cleaning_up = asyncio.Event()
        release = asyncio.Event()

        class ParkEvent(asyncio.Event):
            async def wait(self):
                """Hold the cancelled park waiter until shutdown reaches the worker."""
                try:
                    return await super().wait()
                finally:
                    cleaning_up.set()
                    await release.wait()

        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        worker = drv._worker_task
        try:
            drv._park_event = ParkEvent()
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("finish at shutdown", [])
            await asyncio.wait_for(cleaning_up.wait(), timeout=5)
            drv._stopping = True
            worker.cancel()
            release.set()
            done, _ = await asyncio.wait({worker}, timeout=1)
            assert done == {worker}, "worker swallowed shutdown cancellation"
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert drv._active_rpc is None
            assert drv._parked_rpc is None
            assert _prompt_texts(env, acp_sid) == ["finish at shutdown"]
        finally:
            release.set()
            if not worker.done():
                worker.cancel()
            await drv.stop()

    asyncio.run(run())


# ---- D9: Property (idempotent, at-most-once wakeups)


_MSG_SPEC = st.tuples(
    st.integers(min_value=0, max_value=4),
    st.sampled_from(["MESSAGE_PRIORITY_HIGH", "MESSAGE_PRIORITY_LOW"]),
    st.booleans(),  # True -> system idle notice, False -> timer/direct message
)
_SUB_OP = st.tuples(
    st.integers(min_value=0, max_value=3),
    st.sampled_from(["missing", "running", "finished", "killed"]),
)
_POLL_STEP = st.tuples(
    st.lists(_MSG_SPEC, min_size=0, max_size=3),
    st.lists(_SUB_OP, min_size=0, max_size=3),
)


@given(steps=st.lists(_POLL_STEP, min_size=1, max_size=4))
def test_d9_property_idempotent_at_most_once_wakeups(steps):
    """D9: over arbitrary HIGH/LOW undel_dir messages and missing/running/finished/killed subagents across 1..4 polls:
    (a) LOW and KILLED never wake; (b) each msg_id wakes at most once; (c) each finished (sub_id, db_sig) wakes at
    most once; (d) SUBAGENT_WAKE_PROMPT never fires while any awaited subagent is still running."""
    with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory() as td:
        mp.setattr(antigravity, "DB_POLL_SECONDS", 0.03)
        root = Path(td)
        env = DriverEnv(root, mp)
        agy_home = root / "agy_home"
        agy_home.mkdir(parents=True, exist_ok=True)
        mp.setenv("FLOTILLA_AGY_HOME", str(agy_home))
        cfg = env.config()
        events: list[dict] = []

        async def run():
            drv = AntigravityDriver(events.append)
            await drv.start(cfg)
            try:
                acp_sid = acp_sid_of(env, cfg.session_id)
                msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

                seen_msgs: dict[str, tuple[str, bool]] = {}  # msg_id -> (priority, is_idle_notice)
                woken_msgs: set[str] = set()
                deferred_idle_msgs: set[str] = set()

                sub_states: dict[str, str] = {}  # sub_id -> missing/running/finished/killed
                sub_steps: dict[str, list[tuple[int, int]]] = {}
                woken_sub_sigs: set[tuple[str, tuple[int, int]]] = set()
                prev_prompt_count = 0

                for msg_ops, sub_ops in steps:
                    # Apply message operations
                    for mid_idx, priority, is_idle_notice in msg_ops:
                        mid = f"m-{mid_idx}"
                        if mid in seen_msgs:
                            continue
                        seen_msgs[mid] = (priority, is_idle_notice)
                        if is_idle_notice:
                            _write_message(
                                msg_dir,
                                undel_dir,
                                mid,
                                priority=priority,
                                sender="system",
                                content=f"Subagent sub-0 has gone idle ({mid}).",
                            )
                        else:
                            _write_message(
                                msg_dir,
                                undel_dir,
                                mid,
                                priority=priority,
                                sender=f"{acp_sid}/task-{mid_idx}",
                                content=f"Wake {mid}",
                            )
                        if priority == "MESSAGE_PRIORITY_HIGH":
                            if is_idle_notice:
                                deferred_idle_msgs.add(mid)

                    # Apply subagent state transitions
                    for sid_idx, target in sub_ops:
                        sub_id = f"sub-{sid_idx}"
                        prev_state = sub_states.get(sub_id)
                        if prev_state == "killed":
                            continue
                        sub_db = _conv_db_path(agy_home, sub_id)
                        if target == "killed":
                            sub_states[sub_id] = "killed"
                            _write_subagent(sub_dir, sub_id, "SUBAGENT_STATE_KILLED")
                        elif target == "missing":
                            if prev_state is None:
                                sub_states[sub_id] = "missing"
                                _write_subagent(sub_dir, sub_id, "SUBAGENT_STATE_ALIVE")
                        elif target == "running":
                            sub_states[sub_id] = "running"
                            _write_subagent(sub_dir, sub_id, "SUBAGENT_STATE_ALIVE")
                            cur = sub_steps.get(sub_id, [])
                            if not cur or all(st_val == 3 for _, st_val in cur):
                                cur = [(idx, 3) for idx, _ in cur] + [(len(cur) + 1, 1)]
                                sub_steps[sub_id] = cur
                                _set_db_steps(sub_db, cur)
                        elif target == "finished":
                            sub_states[sub_id] = "finished"
                            _write_subagent(sub_dir, sub_id, "SUBAGENT_STATE_ALIVE")
                            cur = sub_steps.get(sub_id, [])
                            if not cur:
                                cur = [(1, 3)]
                            else:
                                cur = [(idx, 3) for idx, _ in cur]
                            sub_steps[sub_id] = cur
                            _set_db_steps(sub_db, cur)

                    # Wait for at least one poll and any resulting turn to settle idle
                    await asyncio.sleep(0.12)
                    await _await(
                        lambda: not drv.busy,
                        timeout=2.0,
                        msg=lambda: events,
                    )

                    all_prompts = _prompt_texts(env, acp_sid)
                    new_prompts = all_prompts[prev_prompt_count:]
                    prev_prompt_count = len(all_prompts)

                    any_running = any(s in ("missing", "running") for s in sub_states.values())
                    unwoken_direct_high = {
                        mid
                        for mid, (prio, is_idle) in seen_msgs.items()
                        if prio == "MESSAGE_PRIORITY_HIGH" and not is_idle and mid not in woken_msgs
                    }
                    unwoken_idle_high = {
                        mid
                        for mid in deferred_idle_msgs
                        if mid not in woken_msgs
                    }
                    unwoken_finished_subs = {
                        (sid, (len(sub_steps[sid]), sub_steps[sid][-1][0]))
                        for sid, s in sub_states.items()
                        if s == "finished"
                        and (sid, (len(sub_steps[sid]), sub_steps[sid][-1][0])) not in woken_sub_sigs
                    }

                    # (d) SUBAGENT_WAKE_PROMPT never fires while any awaited subagent is still running
                    if any_running:
                        assert EXPECTED_SUBAGENT_WAKE_PROMPT not in new_prompts

                    # (a), (b), (c): classify expected vs forbidden wakeups
                    has_immediate_msg = bool(unwoken_direct_high) or (bool(unwoken_idle_high) and not any_running)
                    has_subagent_wake = bool(unwoken_finished_subs) and not any_running

                    if not has_immediate_msg and not has_subagent_wake:
                        assert new_prompts == [], f"unexpected wakeup: {new_prompts}"
                    elif has_immediate_msg:
                        expected_prompt = (
                            EXPECTED_SUBAGENT_WAKE_PROMPT
                            if (not unwoken_direct_high and unwoken_idle_high and not any_running)
                            else EXPECTED_OOB_WAKE_PROMPT
                        )
                        assert new_prompts == [expected_prompt]
                        woken_msgs |= unwoken_direct_high
                        if not any_running:
                            woken_msgs |= unwoken_idle_high
                            woken_sub_sigs |= unwoken_finished_subs
                    else:
                        assert new_prompts == [EXPECTED_SUBAGENT_WAKE_PROMPT]
                        woken_msgs |= unwoken_idle_high
                        woken_sub_sigs |= unwoken_finished_subs
            finally:
                await drv.stop()

        asyncio.run(run())


# ---- D10: Board / runner integration and ordinary_input


def _runner_ordinary_input(ctl, sid: str) -> bool:
    import socket

    sock_path = ctl.state / "run" / f"{sid}.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(str(sock_path))
        s.sendall(b'{"op": "subscribe"}\n')
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            assert chunk, "runner closed socket before replying to subscribe"
            buf += chunk
    reply = json.loads(buf.split(b"\n", 1)[0])
    assert reply.get("ok") is True, reply
    return bool(reply["ordinary_input"])


@needs_screen
@pytest.mark.parametrize("trigger", ["undelivered_high_timer", "finished_subagent"])
def test_d10_board_runner_wakeup_chat_and_ordinary_input_false(ctl, trigger):
    """D10: real flotilla serve + antigravity runner wakes on undelivered HIGH timer or finished subagent,
    shows notice + reply in /api/sessions/<name>/chat, and leaves Runner.ordinary_input False."""
    install_acp_fake(ctl)
    agy_home = ctl.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(
        ctl,
        FLOTILLA_AGY_HOME=str(agy_home),
        FLOTILLA_AGY_DB_POLL_SECONDS="0.1",
        FLOTILLA_AGY_IDLE_FLUSH_SECONDS="0.15",
    )

    name, sid = sdk_new(ctl, "--driver", "antigravity")
    ctl.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)
    acp_sid = acp_sid_of(ctl, sid)
    msg_dir, undel_dir, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

    if trigger == "undelivered_high_timer":
        expected_prompt = EXPECTED_OOB_WAKE_PROMPT
        _write_message(
            msg_dir,
            undel_dir,
            "timer-1",
            priority="MESSAGE_PRIORITY_HIGH",
            sender=f"{acp_sid}/task-1",
            content="25s timer: Timer has expired",
        )
    else:
        expected_prompt = EXPECTED_SUBAGENT_WAKE_PROMPT
        sub_db = _conv_db_path(agy_home, "sub-board-1")
        _write_subagent(sub_dir, "sub-board-1", "SUBAGENT_STATE_ALIVE")
        _set_db_steps(sub_db, [(1, 2)])
        time.sleep(0.3)
        _set_db_steps(sub_db, [(1, 3)])

    def has_notice_and_reply():
        items = ctl.get_json(f"/api/sessions/{name}/chat")["items"]
        has_notice = any(it.get("kind") == "notice" and it.get("text") == expected_prompt for it in items)
        has_reply = any(it.get("kind") == "assistant" and it.get("text") == f"ack: {expected_prompt}" for it in items)
        return has_notice and has_reply

    assert wait_for(has_notice_and_reply, 10.0, 0.1), ctl.get_json(f"/api/sessions/{name}/chat")
    ctl.wait_session(name, {"status": "idle"}, timeout=10)
    assert _runner_ordinary_input(ctl, sid) is False
    assert not any(
        e.get("type") == "ordinary_input" and e.get("session_id") == sid for e in ctl.events()
    )


@pytest.mark.parametrize("notice", ["late", "together", "startup", "unrelated"])
def test_delegate_idle_notice_after_completion(agy_env, notice):
    """D7, D8, D11. Coalesce only a matching notice for a completion that already woke the delegate."""
    from test_agy_midturn_queue import _make_delegate_client

    from flotilla.drivers.antigravity.subagents import _scan_oob_wakeups_sync, _snapshot_startup_sync

    env, home = agy_env
    sid = "parent"
    driver, _, _ = _make_delegate_client(env, acp_session_id=sid)
    messages, pending, children, _ = _brain_dirs(home, sid)
    db = _conv_db_path(home, "sub-1")

    def scan():
        """Apply one snapshot before publishing any more input."""
        return driver._apply_oob_scan(_scan_oob_wakeups_sync(home, sid, driver._wake.snapshot()))

    def idle(child):
        """Publish the automatic high-priority system notice."""
        _write_message(messages, pending, f"idle-{child}", content=f"Subagent {child} has gone idle and finished.")

    _write_subagent(children, "sub-1")
    if notice == "startup":
        _set_db_steps(db, [(1, 3)])
        driver._wake = _snapshot_startup_sync(home, sid)
        idle("sub-1")
        assert scan() == EXPECTED_SUBAGENT_WAKE_PROMPT
        assert scan() is None
        return

    _set_db_steps(db, [(1, 1)])
    assert scan() is None
    _set_db_steps(db, [(1, 3)])
    if notice == "together":
        idle("sub-1")
    assert scan() == EXPECTED_SUBAGENT_WAKE_PROMPT
    if notice == "late":
        idle("sub-1")
    if notice == "unrelated":
        idle("sub-10")
        assert scan() == EXPECTED_SUBAGENT_WAKE_PROMPT
        assert scan() is None
        _write_message(messages, pending, "result", sender="sub-1", content="result")
        assert scan() == EXPECTED_OOB_WAKE_PROMPT
        assert scan() is None
        _set_db_steps(db, [(1, 3), (2, 1)])
        assert scan() is None
        _set_db_steps(db, [(1, 3), (2, 3)])
        assert scan() == EXPECTED_SUBAGENT_WAKE_PROMPT
    assert scan() is None
    assert scan() is None
