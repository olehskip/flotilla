"""Tests for live thinking streaming and transcript persistence in interactive Antigravity sessions."""

import json

from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import SessionConfig
from flotilla.lifecycle.chat import ChatReader
from flotilla.runner import Runner
from flotilla.server import Config


def _make_driver(tmp_path):
    events: list[dict] = []
    driver = AntigravityDriver(events.append)
    driver.config = SessionConfig(
        session_id="sid-agy-think",
        cwd=str(tmp_path),
        serve_socket=tmp_path / "state" / "flotilla.sock",
    )
    driver.active_model = "gemini-4-neon-high"
    driver._in_turn = True
    return driver, events


def test_antigravity_declares_thinking_capability():
    assert AntigravityDriver.CAPABILITIES["thinking"] is True


def test_interactive_thought_chunks_stream_live_thinking_and_persist_jsonl(tmp_path):
    driver, events = _make_driver(tmp_path)

    driver._receive_chunk("agent_thought_chunk", "**Inspecting data**\n")
    driver._receive_chunk("agent_thought_chunk", "Checking FOP records.")
    driver._receive_chunk("agent_message_chunk", "Here is the breakdown.")
    driver._flush_text()

    deltas = [(e["block"], e["index"], e["text"]) for e in events if e["type"] == "delta"]
    assert deltas == [
        ("thinking", 0, "**Inspecting data**\n"),
        ("thinking", 0, "Checking FOP records."),
        ("text", 1, "Here is the breakdown."),
    ], deltas

    block_ends = [i for i, e in enumerate(events) if e["type"] == "block_end"]
    assert len(block_ends) == 2

    messages = [(e["message"]["kind"], e["message"]["text"]) for e in events if e["type"] == "message"]
    assert messages == [
        ("thinking", "**Inspecting data**\nChecking FOP records."),
        ("assistant", "Here is the breakdown."),
    ], messages

    path = tmp_path / "state" / "antigravity" / "sid-agy-think.jsonl"
    reader = ChatReader()
    for line in path.read_text().splitlines():
        reader.add(json.loads(line))
    assert [(i["kind"], i["text"]) for i in reader.items] == [
        ("thinking", "**Inspecting data**\nChecking FOP records."),
        ("assistant", "Here is the breakdown."),
    ]


def test_interactive_thought_drives_runner_thinking_detail_and_flushes_on_tool(tmp_path):
    session = SessionConfig(
        session_id="sid-agy-think",
        cwd=str(tmp_path),
        serve_socket=tmp_path / "state" / "flotilla.sock",
    )
    runner = Runner(
        Config(tmp_path, tmp_path / "claude", None, 0, "127.0.0.1", tmp_path / "dist"),
        AntigravityDriver,
        session,
    )
    driver = runner.driver
    driver.config = session
    driver.active_model = "gemini-4-neon-high"
    driver._in_turn = True
    seen: list[dict] = []
    orig_take = runner.take

    def record(event: dict) -> None:
        seen.append(event)
        orig_take(event)

    driver.emit = record
    runner.take({"type": "status", "busy": True, "phase": "model"})

    driver._receive_chunk("agent_thought_chunk", "**Evaluating filters**\nComparing rule 1 vs rule 2.")
    assert runner.phase == "model"
    assert runner.thinking_detail == "Evaluating filters"

    start = len(seen)
    driver._handle_tool_update(
        {"title": "ls", "status": "in_progress", "rawInput": {"CommandLine": "ls"}},
        "call-1",
        "tool_call",
    )
    assert runner.thinking_detail is None
    assert any(
        e["type"] == "message"
        and e["message"]["kind"] == "thinking"
        and "Evaluating filters" in e["message"]["text"]
        for e in seen[start:]
    )
    assert not driver._thought_parts


def test_thought_flushes_before_new_planner_transcript_records(tmp_path):
    driver, events = _make_driver(tmp_path)
    driver._receive_chunk("agent_thought_chunk", "Planning next step")
    driver._held_records = [
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "Final answer from transcript",
            "tool_calls": [],
        }
    ]

    driver._poll_transcript()
    assert not driver._thought_parts
    kinds = [e["message"]["kind"] for e in events if e["type"] == "message"]
    assert kinds == ["thinking", "assistant"]


def test_end_session_flushes_or_clears_buffered_thinking(tmp_path):
    driver, events = _make_driver(tmp_path)
    driver._started = True
    driver._receive_chunk("agent_thought_chunk", "**Diagnosing crash**\nChecking logs.")
    driver._end_session(True, "antigravity ended", "antigravity ended")
    assert not driver._thought_parts
    assert any(e["type"] == "block_end" for e in events)
    assert any(
        e["type"] == "message" and e["message"]["kind"] == "thinking" for e in events
    )
    path = tmp_path / "state" / "antigravity" / "sid-agy-think.jsonl"
    assert path.exists() and "Diagnosing crash" in path.read_text()

    # When record_text is False, thinking is discarded cleanly with block_end and no stale buffer.
    driver2, events2 = _make_driver(tmp_path / "d2")
    driver2._started = True
    driver2._receive_chunk("agent_thought_chunk", "Ephemeral thought")
    driver2._end_session(False, "stopped", "stopped")
    assert not driver2._thought_parts
    assert any(e["type"] == "block_end" for e in events2)
    assert not any(
        e["type"] == "message" and e["message"]["kind"] == "thinking" for e in events2
    )


def test_park_turn_flushes_thinking_and_is_idle_for_wakeup_checks_thought_parts(tmp_path):
    import asyncio
    import time
    from collections import Counter

    from flotilla.drivers.antigravity.driver import _ActiveRpc
    from flotilla.drivers.antigravity.subagents import (
        STEP_STATUS_DONE,
        STEP_TYPE_PLANNER_RESPONSE,
        _ParentDbState,
    )

    async def scenario():
        driver, events = _make_driver(tmp_path)
        driver._started = driver._in_turn = driver._prompted = True
        driver._active_rpc = _ActiveRpc(
            "r1", asyncio.get_running_loop().create_future(), Counter(), False
        )
        driver._turn_start_max_idx = 0
        driver._receive_chunk("agent_thought_chunk", "**Pre-park thought**\nWaiting.")
        driver._in_turn = False
        assert not driver._is_idle_for_wakeup()
        driver._in_turn = True
        driver._last_update_mono = time.monotonic() - 10.0
        db_state = _ParentDbState(
            6, 5, False, (5, STEP_TYPE_PLANNER_RESPONSE, STEP_STATUS_DONE), ()
        )
        driver._park_turn(db_state, [(2, {"id": "bg1"}, False)], {}, driver._activity_seq)
        assert driver._parked_rpc is not None
        assert not driver._thought_parts
        assert any(e["type"] == "block_end" for e in events)
        path = tmp_path / "state" / "antigravity" / "sid-agy-think.jsonl"
        assert path.exists() and "Pre-park thought" in path.read_text()

    asyncio.run(scenario())


def test_tool_completion_on_already_seen_call_flushes_open_thinking(tmp_path):
    driver, events = _make_driver(tmp_path)
    driver._handle_tool_update(
        {"title": "ls", "status": "in_progress", "rawInput": {"CommandLine": "ls"}},
        "call-1",
        "tool_call",
    )
    driver._receive_chunk("agent_thought_chunk", "Mid-tool thought")
    start = len(events)
    driver._handle_tool_update(
        {"title": "ls", "status": "completed", "rawOutput": {"output": "ok"}},
        "call-1",
        "tool_call_update",
    )
    assert not driver._thought_parts
    kinds = [e["message"]["kind"] for e in events[start:] if e["type"] == "message"]
    assert kinds == ["thinking", "tool_result"]
