"""Tests for specs/agy-out-of-band.md D1-D7: Antigravity out-of-band wakeup sync and idle flush."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from acp_fake import (
    acp_inbox,
    acp_op,
    acp_sid_of,
)
from conftest import wait_for
from test_antigravity_driver import DriverEnv, agy_jsonl, read_jsonl

from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver


@pytest.fixture
def agy_env(tmp_path, monkeypatch):
    """Isolated DriverEnv with temp FLOTILLA_AGY_HOME so real ~/.gemini/antigravity-cli is never touched."""
    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    return env, agy_home


async def _await(pred, timeout: float = 5.0, msg: str = "timed out waiting for condition") -> None:
    ok = await asyncio.to_thread(wait_for, pred, timeout, 0.02)
    assert ok, msg() if callable(msg) else msg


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


def _chat_items_from_jsonl(path: Path) -> list[dict]:
    reader = ChatReader()
    for rec in read_jsonl(path):
        reader.add(rec)
    return reader.items


# ---- Constants


def test_constants_defaults_and_env_overrides():
    """Interface: IDLE_FLUSH_SECONDS (2) and DB_POLL_SECONDS (2) read FLOTILLA_AGY_* env vars; SYNC_TIMEOUT is gone."""
    assert antigravity.IDLE_FLUSH_SECONDS == 2
    assert antigravity.DB_POLL_SECONDS == 2
    assert not hasattr(antigravity, "SYNC_TIMEOUT")

    repo_root = Path(__file__).resolve().parent.parent
    child_env = dict(os.environ)
    child_env["FLOTILLA_AGY_IDLE_FLUSH_SECONDS"] = "0.75"
    child_env["FLOTILLA_AGY_DB_POLL_SECONDS"] = "1.25"
    child_env["PYTHONPATH"] = str(repo_root)
    r = subprocess.run(
        [sys.executable, "-c", "from flotilla.drivers import antigravity; "
         "print(antigravity.IDLE_FLUSH_SECONDS, antigravity.DB_POLL_SECONDS)"],
        capture_output=True, text=True, env=child_env, timeout=10,
    )
    assert r.returncode == 0, r.stderr
    assert [float(x) for x in r.stdout.strip().split()] == [0.75, 1.25]


# ---- D1: Pre-turn flush (no lost text)


def test_d1_pre_turn_flush_preserves_oob_text_before_new_user_record(agy_env, monkeypatch):
    """D1: out-of-band agent_message_chunk buffered while idle is flushed (events + jsonl) before the next send's user
    record when send() runs before IDLE_FLUSH_SECONDS elapses."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("OOB part 1 "), _chunk("OOB part 2")]})
            await _await(
                lambda: "".join(e["text"] for e in events if e.get("type") == "delta") == "OOB part 1 OOB part 2",
                msg=lambda: events,
            )
            assert not any(
                e.get("type") == "message" and e["message"].get("text") == "OOB part 1 OOB part 2" for e in events
            )

            await drv.send("next prompt", [])
            await _await(
                lambda: any(
                    e.get("type") == "message" and e["message"].get("text") == "ack: next prompt" for e in events
                ),
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())

    msg_texts = [
        (i, e["message"].get("text"))
        for i, e in enumerate(events)
        if e.get("type") == "message" and e["message"].get("kind") == "assistant"
    ]
    oob_idx = next((i for i, t in msg_texts if t == "OOB part 1 OOB part 2"), None)
    ack_idx = next((i for i, t in msg_texts if t == "ack: next prompt"), None)
    assert oob_idx is not None and ack_idx is not None and oob_idx < ack_idx, msg_texts
    block_ends_before = [i for i, e in enumerate(events[:ack_idx]) if e.get("type") == "block_end"]
    assert block_ends_before and any(i <= oob_idx + 1 for i in block_ends_before), events[:ack_idx]

    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert [(it["kind"], it.get("text")) for it in items] == [
        ("assistant", "OOB part 1 OOB part 2"),
        ("user", "next prompt"),
        ("assistant", "ack: next prompt"),
    ]


def test_d1_pre_turn_flush_closes_open_tool_and_flushes_on_peer(agy_env, monkeypatch):
    """D1: _run_turn closes any lingering outside-turn open tool before the new user record, and peer() also
    cancels idle flush and flushes buffered OOB text before the peer record."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            # Lingering open tool outside turn followed by send()
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_tool_start("tc-oob-open", "Bash", {"command": "ls"})]})
            await _await(
                lambda: any(
                    e.get("type") == "message" and e["message"].get("id") == "tc-oob-open" for e in events
                ),
                msg=lambda: events,
            )
            await drv.send("after open tool", [])
            await _await(
                lambda: any(
                    e.get("type") == "message" and e["message"].get("text") == "ack: after open tool" for e in events
                ),
                msg=lambda: events,
            )

            # Buffered OOB text followed by peer()
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("oob before peer")]})
            await _await(
                lambda: any(e.get("type") == "delta" and e.get("text") == "oob before peer" for e in events),
                msg=lambda: events,
            )
            await drv.peer("please check", {"from": "lead", "kind": "ask", "id": "m7"})
            await _await(lambda: len(acp_inbox(env, cfg.session_id)) == 2)
            await _await(
                lambda: any(
                    e.get("type") == "message" and "ack:" in str(e["message"].get("text")) and "please check" in str(e["message"].get("text"))
                    for e in events
                ),
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())

    # Raw JSONL must place tool_result for tc-oob-open BEFORE the "after open tool" user record
    records = read_jsonl(agy_jsonl(env.state, cfg.session_id))
    tr_idx = next(
        (
            i
            for i, r in enumerate(records)
            if r.get("type") == "user"
            and isinstance((r.get("message") or {}).get("content"), list)
            and any(
                isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") == "tc-oob-open"
                for b in r["message"]["content"]
            )
        ),
        None,
    )
    user_idx = next(
        (
            i
            for i, r in enumerate(records)
            if r.get("type") == "user" and (r.get("message") or {}).get("content") == [{"type": "text", "text": "after open tool"}]
            or (r.get("type") == "user" and "after open tool" in str((r.get("message") or {}).get("content")))
        ),
        None,
    )
    assert tr_idx is not None and user_idx is not None and tr_idx < user_idx, records

    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    summary = [(it["kind"], it.get("id") or it.get("text")) for it in items]
    assert summary[0] == ("tool", "tc-oob-open")
    assert items[0]["error"] is True
    assert summary[1] == ("user", "after open tool")
    assert summary[2] == ("assistant", "ack: after open tool")
    assert summary[3] == ("assistant", "oob before peer")
    assert items[4]["kind"] == "message" and items[4]["text"] == "please check"


# ---- D2: Outside-turn idle debounce


def test_d2_idle_debounce_waits_for_quiet_period_then_flushes(agy_env, monkeypatch):
    """D2: outside-turn chunks reset the IDLE_FLUSH_SECONDS debounce timer and flush once quiet."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.3)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            for part in ("chunk 1 ", "chunk 2 ", "chunk 3"):
                acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk(part)]})
                await asyncio.sleep(0.12)
                assert not any(
                    e.get("type") == "message" and e["message"].get("kind") == "assistant" for e in events
                ), events
                assert not any(e.get("type") == "block_end" for e in events), events

            await _await(
                lambda: any(
                    e.get("type") == "message"
                    and e["message"].get("kind") == "assistant"
                    and e["message"].get("text") == "chunk 1 chunk 2 chunk 3"
                    for e in events
                ),
                timeout=3.0,
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())

    assert {"type": "block_end"} in events
    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert [(it["kind"], it.get("text")) for it in items] == [("assistant", "chunk 1 chunk 2 chunk 3")]


def test_d2_idle_flush_closes_open_tools_clears_seen_tools_and_emits_idle(agy_env, monkeypatch):
    """D2: idle flush closes open tools (is_error=True, reason='ended'), clears _turn_seen_tools, and emits idle."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.2)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            events.clear()
            acp_op(
                env,
                acp_sid,
                {"op": "emit", "notifications": [_tool_start("tc-reused", "Bash", {"command": "sleep 5"})]},
            )
            await _await(
                lambda: any(e.get("type") == "message" and e["message"].get("kind") == "tool_result" for e in events),
                timeout=3.0,
                msg=lambda: events,
            )
            await _await(
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                timeout=2.0,
                msg=lambda: events,
            )
            assert drv._turn_seen_tools == set()

            # Because _turn_seen_tools was cleared, a later tool_call with the same toolCallId is accepted again
            events.clear()
            acp_op(
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        _tool_start("tc-reused", "Bash", {"command": "echo second"}),
                        _tool_end("tc-reused", "completed", "second\n"),
                    ],
                },
            )
            await _await(
                lambda: any(
                    e.get("type") == "message"
                    and e["message"].get("kind") == "tool_result"
                    and e["message"].get("error") is False
                    for e in events
                ),
                timeout=3.0,
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())

    items = _chat_items_from_jsonl(agy_jsonl(env.state, cfg.session_id))
    assert len(items) == 2
    assert items[0]["id"] == "tc-reused" and items[0]["error"] is True and "ended" in str(items[0]["result"])
    assert items[1]["id"] == "tc-reused" and items[1]["error"] is False and "second" in str(items[1]["result"])


def test_d2_idle_timer_does_not_flush_during_active_turn(agy_env, monkeypatch):
    """D2: chunks arriving during an active turn (_in_turn=True) do not flush on IDLE_FLUSH_SECONDS, while OOB chunks
    after the turn do flush on IDLE_FLUSH_SECONDS."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.15)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            events.clear()
            await drv.send("job [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: job [hold]" in e.get("text", "") for e in events),
                msg=lambda: events,
            )
            await asyncio.sleep(0.35)
            assert not any(e.get("type") == "message" and e["message"].get("kind") == "assistant" for e in events)
            assert not any(e == {"type": "status", "busy": False, "phase": "idle"} for e in events)

            acp_op(env, acp_sid, {"op": "release"})
            await _await(
                lambda: any(e == {"type": "status", "busy": False, "phase": "idle"} for e in events),
                msg=lambda: events,
            )

            # Confirm IDLE_FLUSH_SECONDS=0.15 actually flushes once outside a turn
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("post-turn oob")]})
            await _await(
                lambda: any(
                    e.get("type") == "message" and e["message"].get("text") == "post-turn oob" for e in events
                ),
                timeout=2.0,
                msg=lambda: events,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    msgs = [e["message"]["text"] for e in events if e.get("type") == "message" and e["message"].get("kind") == "assistant"]
    assert msgs == ["working: job [hold] done", "post-turn oob"]

