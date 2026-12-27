"""Tests for specs/codex-cmd-output-questions.md (D1-D13): live Codex command output and requestUserInput questions."""

import asyncio
import base64
import json
import re
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest
from _driver_builders import (
    StubDriver,
    CodexDriverEnv,
    DriverEnv as AgyDriverEnv,
    _wait_async,
    events_of_type,
    notify_turn,
    run_codex,
    running_driver,
)
from codex_fake import client_replies, codex_id, codex_op, install_codex_fake, release, requests
from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import post
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import mcp_session
from node_runner import run_node_eval
from sdk_fixtures import sdk_new
from telegram_fixtures import buttons
from test_auto_hibernate import _session_new as _ah_session_new
from test_auto_hibernate import _session_state as _ah_session_state
from test_auto_hibernate import setting as _ah_setting
from test_auto_reload import _fake_link, _make_server, _setup_eligible_server, _stale_events, _ts
from test_codex_driver import board, send  # noqa: F401
from test_live_link_connect import make_config, socket_of
from test_r4_serve import Live
from test_sessions_table import TS_DIR
from test_starred import AUTH, add_session, cards_by_name, make_starred_app
from test_telegram import (
    CHAT,
    TG_WAIT,
    ask_bot,
    board_link,
    deletes_for,
    delivered_id,
    edited_to,
    link,
    saved_card,
    start_tg,
    tg,  # noqa: F401
    tg_quiet,
    wait_deleted,
    wait_sent,
)

from flotilla.coordination import alerts
from flotilla.lifecycle import auto_hibernate, auto_reload, doing
from flotilla import control
from flotilla.lifecycle.chat import ChatReader
from flotilla.control import Refused
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import DriverError, NoQuestion, SessionConfig
from flotilla.drivers.codex import CodexDriver
from flotilla.coordination.messages import epoch
from flotilla.runner import Runner
from flotilla.sdk import MAX_LIVE_TOOL_OUTPUTS, TOOL_OUTPUT_MAX_CHARS, RunnerLink, append_tool_output
from flotilla.server import Server
from flotilla.infra.timing import seconds

FRONTEND = REPO / "frontend"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

TS_BASE = "2026-12-16T10:00:00.000Z"
CMD_ITEM = {
    "type": "commandExecution",
    "id": "cmd_1",
    "status": "inProgress",
    "command": "pytest -q",
    "cwd": "/tmp/proj",
    "commandActions": [],
}


def _spec_env_question(item_id: str = "item_1", *, is_other: bool = False, is_secret: bool = False) -> dict:
    """Return canonical item/tool/requestUserInput params matching the spec."""
    return _question_params(
        item_id,
        [
            {
                "id": "env",
                "header": "Target",
                "question": "Which environment?",
                "isOther": is_other,
                "isSecret": is_secret,
                "options": [{"label": "Staging", "description": "Staging cluster"}, {"label": "Production", "description": "Prod cluster"}],
            }
        ],
    )


def _driver_question_event(
    qid: str = "item_1", *, tool_use_id: str | None = "item_1", ts: str = TS_BASE, questions: list[dict] | None = None
) -> dict:
    """Build a normalized Codex driver question event matching the spec Interface."""
    return {
        "type": "question",
        "id": qid,
        "kind": "question",
        "tool_use_id": tool_use_id,
        "tool": None,
        "ts": ts,
        "questions": questions
        if questions is not None
        else [
            {
                "id": "env",
                "header": "Target",
                "question": "Which environment?",
                "multiSelect": False,
                "allowOther": False,
                "options": [{"label": "Staging", "description": "Staging cluster"}, {"label": "Production", "description": "Prod cluster"}],
            }
        ],
    }


def _tool_output_entries(link_obj) -> list[dict]:
    raw = getattr(link_obj, "tool_outputs", ())
    if isinstance(raw, dict):
        return list(raw.values())
    return list(raw)


class _StubDriver(StubDriver):
    """Minimal driver stub for Runner unit and property tests."""

    CAPABILITIES = {"questions": True}

    def __init__(self, on_event):
        super().__init__(on_event)
        self.open_qs: list[dict] = []
        self.answered: list[tuple[str, dict]] = []

    async def answer(self, question_id, answers):
        self.answered.append((question_id, dict(answers)))

    def open_questions(self):
        return list(self.open_qs)


class _CaptureWriter:
    """In-memory StreamWriter stand-in for Runner subscriber tests."""

    def __init__(self):
        self.chunks: list[dict] = []
        self.transport = SimpleNamespace(get_write_buffer_size=lambda: 0)

    def write(self, data: bytes) -> None:
        for line in data.decode().splitlines():
            if line.strip():
                self.chunks.append(json.loads(line))

    async def drain(self) -> None:
        pass

    def is_closing(self) -> bool:
        return False

    def close(self) -> None:
        pass


def _request_input(env, tid, request_id, params):
    """Send a Codex request with the exact JSON-RPC ID supplied."""
    codex_op(env, tid, {"op": "server_request", "id": request_id, "method": "item/tool/requestUserInput", "params": params})


def _question_params(item_id, questions):
    """Build a blocking question on the current turn."""
    return {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": item_id, "isBlocking": True, "questions": questions}


def _resolve_request(env, tid, request_id, thread_id="__SELF__"):
    """Resolve a question outside a turn."""
    codex_op(env, tid, {"op": "notify", "method": "serverRequest/resolved", "params": {"threadId": thread_id, "requestId": request_id}})


def _output_delta(env, tid, text):
    """Send an output fragment for the running command."""
    notify_turn(env, tid, "item/commandExecution/outputDelta", itemId="cmd_1", delta=text)


def _terminal_input(env, tid, text):
    """Send a PTY interaction for the running command."""
    notify_turn(env, tid, "item/commandExecution/terminalInteraction", itemId="cmd_1", processId="p1", stdin=text)


def _start_cmd(env, tid, item=None):
    """Emit item/started for a commandExecution item on the active turn."""
    notify_turn(env, tid, "item/started", item=item or dict(CMD_ITEM))


def _complete_cmd(env, tid, item=None, output="done\n", exit_code=0):
    """Emit item/completed for a commandExecution item on the active turn."""
    base = dict(item or CMD_ITEM)
    base.update({"status": "completed", "aggregatedOutput": output, "exitCode": exit_code})
    notify_turn(env, tid, "item/completed", item=base)


def _set_retrying(env, tid, message="Reconnecting... 1/5"):
    """Emit Codex error(willRetry=True) to put CodexDriver into phase='retrying'."""
    notify_turn(env, tid, "error", willRetry=True, error={"message": message})


def _cb_answered(fake, update: dict) -> list[dict]:
    cb_id = update["callback_query"]["id"]
    return [c for c in fake.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb_id]


# ---- D1: item/commandExecution/outputDelta driver streaming


def test_d1_output_delta_emits_tool_output_clears_retrying_and_does_not_write_jsonl(tmp_path, monkeypatch):
    """D1: outputDelta emits tool_output without writing JSONL until item/completed, clears retrying (even on empty
    delta), and ignores deltas after item/completed."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("run tests [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        _start_cmd(env, tid)
        assert await _wait_async(
            lambda: any(
                e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_use" and e["message"].get("id") == "cmd_1"
                for e in events
            )
        )
        jsonl_before = env.jsonl_records(sid)

        _output_delta(env, tid, "line 1\n")
        _output_delta(env, tid, "line 2\n")
        assert await _wait_async(lambda: len(events_of_type(events, "tool_output")) == 2)
        assert env.jsonl_records(sid) == jsonl_before, "outputDelta must not write to state/codex/<id>.jsonl"

        # Empty delta clears retrying back to tool without emitting tool_output
        _set_retrying(env, tid)
        assert await _wait_async(lambda: drv.phase == "retrying")
        _output_delta(env, tid, "")
        assert await _wait_async(lambda: drv.phase == "tool")
        assert len(events_of_type(events, "tool_output")) == 2

        # Non-empty delta also clears retrying and emits tool_output
        _set_retrying(env, tid, "Reconnecting... 2/5")
        assert await _wait_async(lambda: drv.phase == "retrying")
        _output_delta(env, tid, "line 3\n")
        assert await _wait_async(lambda: drv.phase == "tool" and len(events_of_type(events, "tool_output")) == 3)
        assert env.jsonl_records(sid) == jsonl_before

        # item/completed writes tool_result to JSONL; subsequent outputDelta for cmd_1 is ignored
        _complete_cmd(env, tid, output="line 1\nline 2\nline 3\n")
        assert await _wait_async(
            lambda: any(
                e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_result" and e["message"].get("id") == "cmd_1"
                for e in events
            )
        )
        assert len(env.jsonl_records(sid)) > len(jsonl_before)

        _output_delta(env, tid, "late\n")
        release(env, tid)
        assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        return events

    events = run_codex(env, sid, scenario)
    tool_outputs = events_of_type(events, "tool_output")
    assert tool_outputs == [
        {"type": "tool_output", "id": "cmd_1", "text": "line 1\n"},
        {"type": "tool_output", "id": "cmd_1", "text": "line 2\n"},
        {"type": "tool_output", "id": "cmd_1", "text": "line 3\n"},
    ]


def test_d1_output_delta_ignores_mismatched_ids_unknown_item_and_empty_delta(tmp_path, monkeypatch):
    """D1: outputDelta with empty delta, mismatched threadId/turnId, or unknown itemId emits no tool_output."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("filter [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _start_cmd(env, tid)
        assert await _wait_async(lambda: any((e.get("message") or {}).get("id") == "cmd_1" for e in events))

        for bad in (
            {"threadId": "other-thread", "turnId": "__TURN__", "itemId": "cmd_1", "delta": "bad-thread\n"},
            {"threadId": "__SELF__", "turnId": "other-turn", "itemId": "cmd_1", "delta": "bad-turn\n"},
            {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "cmd_unknown", "delta": "bad-item\n"},
            {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "cmd_1", "delta": ""},
        ):
            codex_op(env, tid, {"op": "notify", "method": "item/commandExecution/outputDelta", "params": bad})

        # Valid fence confirms all earlier notifications were processed
        _output_delta(env, tid, "good\n")
        assert await _wait_async(lambda: any(e.get("type") == "tool_output" for e in events))
        release(env, tid)
        assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        return events

    events = run_codex(env, sid, scenario)
    assert events_of_type(events, "tool_output") == [{"type": "tool_output", "id": "cmd_1", "text": "good\n"}]


# ---- D2: item/commandExecution/terminalInteraction driver streaming


def test_d2_terminal_interaction_formats_stdin_clears_retrying_and_filters_invalid(tmp_path, monkeypatch):
    """D2: terminalInteraction prefixes '[stdin] ', ensures trailing newline, clears retrying even on empty stdin PTY
    poll, and ignores mismatched threadId/turnId or unknown/completed itemId."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("pty [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _start_cmd(env, tid)
        assert await _wait_async(lambda: any((e.get("message") or {}).get("id") == "cmd_1" for e in events))

        # 1. With trailing newline and without trailing newline
        _terminal_input(env, tid, "yes\n")
        _terminal_input(env, tid, "y")
        assert await _wait_async(lambda: len(events_of_type(events, "tool_output")) == 2)

        # 2. Empty stdin PTY poll clears retrying and emits no tool_output
        _set_retrying(env, tid)
        assert await _wait_async(lambda: drv.phase == "retrying")
        _terminal_input(env, tid, "")
        assert await _wait_async(lambda: drv.phase == "tool")
        assert len(events_of_type(events, "tool_output")) == 2

        # 3. Ignored invalid cases + valid retrying-clearing fence
        for bad in (
            {"threadId": "wrong", "turnId": "__TURN__", "itemId": "cmd_1", "processId": "p1", "stdin": "x\n"},
            {"threadId": "__SELF__", "turnId": "wrong", "itemId": "cmd_1", "processId": "p1", "stdin": "x\n"},
            {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "unknown", "processId": "p1", "stdin": "x\n"},
        ):
            codex_op(env, tid, {"op": "notify", "method": "item/commandExecution/terminalInteraction", "params": bad})

        _set_retrying(env, tid, "Reconnecting... 2/5")
        assert await _wait_async(lambda: drv.phase == "retrying")
        _terminal_input(env, tid, "ok\n")
        assert await _wait_async(lambda: drv.phase == "tool" and len(events_of_type(events, "tool_output")) == 3)

        # 4. Completed itemId ignored
        _complete_cmd(env, tid)
        assert await _wait_async(lambda: any((e.get("message") or {}).get("kind") == "tool_result" for e in events))
        _terminal_input(env, tid, "after-complete\n")
        release(env, tid)
        assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        return events

    events = run_codex(env, sid, scenario)
    assert events_of_type(events, "tool_output") == [
        {"type": "tool_output", "id": "cmd_1", "text": "[stdin] yes\n"},
        {"type": "tool_output", "id": "cmd_1", "text": "[stdin] y\n"},
        {"type": "tool_output", "id": "cmd_1", "text": "[stdin] ok\n"},
    ]


# ---- D3: Agent-neutral live tool-output pipeline in Runner, RunnerLink, and SSE /live


def test_d3_constants_and_append_tool_output_helper():
    """D3: TOOL_OUTPUT_MAX_CHARS=32_768, MAX_LIVE_TOOL_OUTPUTS=16, and append_tool_output keeps exact trailing chars
    and sets truncated iff characters were dropped."""
    assert TOOL_OUTPUT_MAX_CHARS == 32_768
    assert MAX_LIVE_TOOL_OUTPUTS == 16

    entry = {"id": "c1", "text": "", "truncated": False}
    assert append_tool_output(entry, "hello\n") == "hello\n"
    assert (entry["text"], entry["truncated"]) == ("hello\n", False)

    # Reaching exact limit does not truncate
    exact_fill = "a" * (TOOL_OUTPUT_MAX_CHARS - len("hello\n"))
    assert append_tool_output(entry, exact_fill) == exact_fill
    assert len(entry["text"]) == TOOL_OUTPUT_MAX_CHARS and entry["truncated"] is False

    # One more char truncates from the front
    assert append_tool_output(entry, "Z") == "Z"
    assert len(entry["text"]) == TOOL_OUTPUT_MAX_CHARS
    assert entry["text"].startswith("ello\n") and entry["text"].endswith("Z")
    assert entry["truncated"] is True

    # Single oversized chunk tail-caps both entry["text"] and the returned chunk
    entry2 = {"id": "c2", "text": "", "truncated": False}
    big = "X" * 1000 + "Y" * TOOL_OUTPUT_MAX_CHARS
    returned = append_tool_output(entry2, big)
    assert returned == "Y" * TOOL_OUTPUT_MAX_CHARS
    assert entry2["text"] == "Y" * TOOL_OUTPUT_MAX_CHARS
    assert entry2["truncated"] is True


def test_d3_runner_take_buffers_broadcasts_truncates_evicts_and_clears(tmp_path, capsys):
    """D3: Runner.take stores ACTIVITY_CHARS-capped tool metadata, buffers and broadcasts tool_output without printing
    per-delta screen lines, tail-caps oversized chunks, evicts oldest past 16 tools, replays in subscribe, and clears
    on tool_result, status(busy=False), and error(ended=True)."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        r = Runner(cfg, _StubDriver, SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        r.ready.set()
        w = _CaptureWriter()
        init_sub = await r.answer({"op": "subscribe"}, w)
        assert init_sub["tool_outputs"] == []

        # Main-thread tool_use with normal input and long input (> 200 chars)
        r.take(
            {
                "type": "message",
                "message": {"kind": "tool_use", "id": "cmd_1", "tool": "Bash", "input": {"command": "pytest -q"}, "agent": None},
            }
        )
        r.take(
            {
                "type": "message",
                "message": {"kind": "tool_use", "id": "cmd_long", "tool": "Bash", "input": {"command": "x" * 350}, "agent": None},
            }
        )
        capsys.readouterr()  # clear tool_use screen lines

        r.take({"type": "tool_output", "id": "cmd_1", "text": "a\n"})
        r.take({"type": "tool_output", "id": "cmd_1", "text": "b\n"})
        r.take({"type": "tool_output", "id": "cmd_long", "text": "ok\n"})
        delta_screen = capsys.readouterr().out
        assert "a\n" not in delta_screen and "b\n" not in delta_screen and "ok\n" not in delta_screen, delta_screen

        broadcasts = [c for c in w.chunks if c.get("type") == "tool_output"]
        assert broadcasts[:2] == [
            {"type": "tool_output", "id": "cmd_1", "tool": "Bash", "input": '{"command": "pytest -q"}', "text": "a\n", "truncated": False},
            {"type": "tool_output", "id": "cmd_1", "tool": "Bash", "input": '{"command": "pytest -q"}', "text": "b\n", "truncated": False},
        ]
        assert broadcasts[2]["id"] == "cmd_long" and broadcasts[2]["tool"] == "Bash"
        assert isinstance(broadcasts[2]["input"], str) and len(broadcasts[2]["input"]) <= 200, broadcasts[2]

        sub_w = _CaptureWriter()
        sub = await r.answer({"op": "subscribe"}, sub_w)
        assert sub["tool_outputs"][0] == {
            "id": "cmd_1",
            "tool": "Bash",
            "input": '{"command": "pytest -q"}',
            "text": "a\nb\n",
            "truncated": False,
        }
        assert len(sub["tool_outputs"]) == 2

        # Oversized chunk tail-caps both buffer and broadcast text and sets truncated=True
        oversized = "A" * 500 + "B" * TOOL_OUTPUT_MAX_CHARS
        w.chunks.clear()
        r.take({"type": "tool_output", "id": "cmd_1", "text": oversized})
        [big_bc] = [c for c in w.chunks if c.get("type") == "tool_output"]
        assert big_bc["text"] == "B" * TOOL_OUTPUT_MAX_CHARS and big_bc["truncated"] is True
        sub_big = await r.answer({"op": "subscribe"}, _CaptureWriter())
        cmd1_entry = next(e for e in sub_big["tool_outputs"] if e["id"] == "cmd_1")
        assert cmd1_entry["text"] == "B" * TOOL_OUTPUT_MAX_CHARS and cmd1_entry["truncated"] is True

        # Clear cmd_1 and cmd_long via tool_result, then test eviction at MAX_LIVE_TOOL_OUTPUTS (16)
        r.take({"type": "message", "message": {"kind": "tool_result", "id": "cmd_1", "result": "ok", "agent": None}})
        r.take({"type": "message", "message": {"kind": "tool_result", "id": "cmd_long", "result": "ok", "agent": None}})
        assert (await r.answer({"op": "subscribe"}, _CaptureWriter()))["tool_outputs"] == []

        for i in range(MAX_LIVE_TOOL_OUTPUTS + 1):
            r.take({"type": "tool_output", "id": f"t{i}", "text": f"out-{i}\n"})
        sub_evict = await r.answer({"op": "subscribe"}, _CaptureWriter())
        assert [e["id"] for e in sub_evict["tool_outputs"]] == [f"t{i}" for i in range(1, MAX_LIVE_TOOL_OUTPUTS + 1)]

        # tool_result removes only its own tool id
        r.take({"type": "message", "message": {"kind": "tool_result", "id": "t1", "result": "ok", "agent": None}})
        sub_after_res = await r.answer({"op": "subscribe"}, _CaptureWriter())
        assert [e["id"] for e in sub_after_res["tool_outputs"]] == [f"t{i}" for i in range(2, MAX_LIVE_TOOL_OUTPUTS + 1)]

        # status(busy=False) clears all buffers
        r.take({"type": "status", "busy": False, "phase": "idle"})
        assert (await r.answer({"op": "subscribe"}, _CaptureWriter()))["tool_outputs"] == []

        # error(ended=True) clears all buffers
        r.take({"type": "tool_output", "id": "t_err", "text": "boom\n"})
        assert len((await r.answer({"op": "subscribe"}, _CaptureWriter()))["tool_outputs"]) == 1
        r.take({"type": "error", "text": "crashed", "ended": True})
        assert (await r.answer({"op": "subscribe"}, _CaptureWriter()))["tool_outputs"] == []

    asyncio.run(scenario())


def test_d3_stalled_runner_socket_retains_bounded_tool_output(tmp_path):
    """D3: Bound pending output for a stalled runner subscriber and replay the latest tail to a new subscriber."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        runner = Runner(cfg, _StubDriver, SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        runner.ready.set()
        path = socket_of(cfg, sid)
        server = await asyncio.start_unix_server(runner.handle_client, path)
        async with server, asyncio.timeout(5):
            stalled_reader, stalled_client = await asyncio.open_unix_connection(path, limit=1024)
            try:
                stalled_client.write(b'{"op":"subscribe"}\n')
                assert json.loads(await stalled_reader.readline())["tool_outputs"] == []
                [stalled_writer] = runner.subscribers
                stalled_client.transport.pause_reading()

                padding = "x" * (TOOL_OUTPUT_MAX_CHARS - 4)
                for sequence in range(256):
                    latest = f"{sequence:04}" + padding
                    runner.take({"type": "tool_output", "id": "cmd_1", "text": latest})

                queued_bytes = stalled_writer.transport.get_write_buffer_size()
                max_queued_bytes = 4 * MAX_LIVE_TOOL_OUTPUTS * TOOL_OUTPUT_MAX_CHARS
                assert queued_bytes <= max_queued_bytes, f"stalled runner subscriber queued {queued_bytes:,} bytes"

                reader, client = await asyncio.open_unix_connection(path)
                try:
                    client.write(b'{"op":"subscribe"}\n')
                    reply = json.loads(await reader.readline())
                    assert reply["tool_outputs"] == [{"id": "cmd_1", "tool": None, "input": None, "text": latest, "truncated": True}]
                finally:
                    client.close()
                    await client.wait_closed()
            finally:
                stalled_client.close()
                await stalled_client.wait_closed()

    try:
        asyncio.run(scenario())
    finally:
        shutil.rmtree(cfg.home)


def test_d3_runner_socket_delivers_large_replay_before_incremental_output(tmp_path):
    """D3: Deliver a full multi-tool subscription snapshot before output emitted during its write."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        runner = Runner(cfg, _StubDriver, SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        runner.ready.set()
        text = "😀" * TOOL_OUTPUT_MAX_CHARS
        expected = [{"id": f"cmd_{i}", "tool": None, "input": None, "text": text, "truncated": False} for i in range(MAX_LIVE_TOOL_OUTPUTS)]
        for entry in expected:
            runner.take({"type": "tool_output", "id": entry["id"], "text": entry["text"]})

        path = socket_of(cfg, sid)
        server = await asyncio.start_unix_server(runner.handle_client, path)
        async with server, asyncio.timeout(5):
            reader, client = await asyncio.open_unix_connection(path, limit=16 * 1024 * 1024)
            try:
                client.transport.pause_reading()
                client.write(b'{"op":"subscribe"}\n')
                while not runner.subscribers:
                    await asyncio.sleep(0)
                [writer] = runner.subscribers
                assert writer.transport.get_write_buffer_size() >= TOOL_OUTPUT_MAX_CHARS

                runner.take({"type": "tool_output", "id": "cmd_0", "text": "next\n"})
                client.transport.resume_reading()
                reply_line = await reader.readline()
                assert reply_line.endswith(b"\n"), "runner closed the socket during the subscription replay"
                reply = json.loads(reply_line)
                assert (reply["type"], reply["op"], reply["tool_outputs"]) == ("reply", "subscribe", expected)
                assert json.loads(await reader.readline()) == {
                    "type": "tool_output",
                    "id": "cmd_0",
                    "tool": None,
                    "input": None,
                    "text": "next\n",
                    "truncated": True,
                }
            finally:
                client.close()
                await client.wait_closed()

    try:
        asyncio.run(scenario())
    finally:
        shutil.rmtree(cfg.home)


def test_d3_runner_link_tool_outputs_eviction_idle_clear_disconnect_and_reconnect_replay(tmp_path):
    """D3: RunnerLink defaults missing subscribe tool_outputs to empty, appends incremental chunks, publishes
    tool_output_end on eviction, tool_result, unconditional status(busy=False), and disconnect, and publishes
    replace=True on reconnect replay."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    _, sid = add_session(server, tmp_path, "c1", driver="codex", running=True)

    async def scenario():
        sock = socket_of(cfg, sid)
        sock.parent.mkdir(parents=True, exist_ok=True)
        conn_num = [0]
        writers: list[asyncio.StreamWriter] = []
        sub_events = [asyncio.Event(), asyncio.Event()]

        async def handle(reader, writer):
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    req = json.loads(line)
                    if req.get("op") == "subscribe":
                        idx = conn_num[0]
                        conn_num[0] += 1
                        writers.append(writer)
                        reply = {
                            "type": "reply",
                            "op": "subscribe",
                            "ok": True,
                            "busy": False,
                            "phase": "idle",
                            "questions": [],
                            "rate_limits": [],
                            "background_tasks": [],
                            "last_error": None,
                        }
                        if idx == 1:
                            reply["busy"] = True
                            reply["phase"] = "tool"
                            reply["tool_outputs"] = [
                                {
                                    "id": "cmd_replayed",
                                    "tool": "Bash",
                                    "input": '{"command": "ls"}',
                                    "text": "replayed\n",
                                    "truncated": True,
                                }
                            ]
                        # idx == 0 intentionally omits "tool_outputs" to test older runner compatibility
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        if idx < len(sub_events):
                            sub_events[idx].set()
                        await asyncio.sleep(30)
                        return
                    writer.write((json.dumps({"type": "reply", "op": req.get("op"), "ok": True, "context": None}) + "\n").encode())
                    await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                writer.close()

        srv = await asyncio.start_unix_server(handle, path=str(sock))
        sse_q: asyncio.Queue = asyncio.Queue()
        server.live.setdefault(sid, set()).add(sse_q)
        link_obj = RunnerLink(server, sid)
        try:
            await asyncio.wait_for(sub_events[0].wait(), timeout=5.0)
            assert await _wait_async(lambda: link_obj.connected)
            assert _tool_output_entries(link_obj) == []

            def drain_sse() -> list[dict]:
                out = []
                while not sse_q.empty():
                    out.append(sse_q.get_nowait())
                return out

            drain_sse()
            w0 = writers[0]

            # 1. Incremental deltas accumulate and publish to SSE
            w0.write(
                (
                    json.dumps(
                        {
                            "type": "tool_output",
                            "id": "cmd_0",
                            "tool": "Bash",
                            "input": '{"command": "pytest"}',
                            "text": "a\n",
                            "truncated": False,
                        }
                    )
                    + "\n"
                ).encode()
            )
            w0.write(
                (
                    json.dumps(
                        {
                            "type": "tool_output",
                            "id": "cmd_0",
                            "tool": "Bash",
                            "input": '{"command": "pytest"}',
                            "text": "b\n",
                            "truncated": False,
                        }
                    )
                    + "\n"
                ).encode()
            )
            await w0.drain()
            assert await _wait_async(lambda: any(e["id"] == "cmd_0" and e["text"] == "a\nb\n" for e in _tool_output_entries(link_obj)))
            ev_inc = [e for e in drain_sse() if e.get("type") == "tool_output"]
            assert [(e["id"], e["text"], e.get("replace")) for e in ev_inc] == [("cmd_0", "a\n", None), ("cmd_0", "b\n", None)]

            # 2. Exceeding MAX_LIVE_TOOL_OUTPUTS evicts oldest (cmd_0) and publishes tool_output_end for cmd_0
            for i in range(1, MAX_LIVE_TOOL_OUTPUTS + 1):
                w0.write(
                    (
                        json.dumps(
                            {"type": "tool_output", "id": f"cmd_{i}", "tool": "Bash", "input": None, "text": f"{i}\n", "truncated": False}
                        )
                        + "\n"
                    ).encode()
                )
            await w0.drain()
            assert await _wait_async(
                lambda: (
                    len(_tool_output_entries(link_obj)) == MAX_LIVE_TOOL_OUTPUTS
                    and all(e["id"] != "cmd_0" for e in _tool_output_entries(link_obj))
                )
            )
            ev_evict = drain_sse()
            assert any(e.get("type") == "tool_output_end" and e.get("id") == "cmd_0" for e in ev_evict), ev_evict

            # 3. Main-thread tool_result removes cmd_1 and publishes tool_output_end
            w0.write(
                (
                    json.dumps({"type": "message", "message": {"kind": "tool_result", "id": "cmd_1", "result": "ok", "agent": None}}) + "\n"
                ).encode()
            )
            await w0.drain()
            assert await _wait_async(lambda: all(e["id"] != "cmd_1" for e in _tool_output_entries(link_obj)))
            ev_res = drain_sse()
            assert any(e.get("type") == "tool_output_end" and e.get("id") == "cmd_1" for e in ev_res), ev_res

            # 4. Unconditional clear on status(busy=False) even when link.busy is ALREADY False
            assert link_obj.busy is False
            remaining_ids = {e["id"] for e in _tool_output_entries(link_obj)}
            assert remaining_ids
            w0.write((json.dumps({"type": "status", "busy": False, "phase": "idle"}) + "\n").encode())
            await w0.drain()
            assert await _wait_async(lambda: _tool_output_entries(link_obj) == [])
            ev_idle = drain_sse()
            ended_ids = {e["id"] for e in ev_idle if e.get("type") == "tool_output_end"}
            assert remaining_ids <= ended_ids, (remaining_ids, ended_ids)

            # 5. Disconnect clears buffered tool outputs and publishes tool_output_end
            w0.write(
                (
                    json.dumps({"type": "tool_output", "id": "cmd_disc", "tool": "Bash", "input": None, "text": "x\n", "truncated": False})
                    + "\n"
                ).encode()
            )
            await w0.drain()
            assert await _wait_async(lambda: [e["id"] for e in _tool_output_entries(link_obj)] == ["cmd_disc"])
            drain_sse()
            w0.close()
            assert await _wait_async(lambda: _tool_output_entries(link_obj) == [])
            ev_disc = drain_sse()
            assert any(e.get("type") == "tool_output_end" and e.get("id") == "cmd_disc" for e in ev_disc), ev_disc

            # 6. Reconnect subscribe replays tool_outputs with replace=True
            link_obj.wake()
            await asyncio.wait_for(sub_events[1].wait(), timeout=5.0)
            assert await _wait_async(lambda: [e["id"] for e in _tool_output_entries(link_obj)] == ["cmd_replayed"])
            ev_repub = drain_sse()
            replayed = [e for e in ev_repub if e.get("type") == "tool_output" and e.get("id") == "cmd_replayed"]
            assert len(replayed) == 1 and replayed[0].get("replace") is True, replayed
            assert replayed[0]["text"] == "replayed\n" and replayed[0]["truncated"] is True
        finally:
            link_obj.stop()
            server.live.pop(sid, None)
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_d3_sse_live_handles_stub_link_without_tool_outputs_attr_and_replays_atomically(tmp_path, monkeypatch):
    """D3: GET /api/sessions/{name}/live safely handles a stub link lacking tool_outputs, and queues initial
    snapshots atomically inside events() right before subscribing to live events."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    _, sid = add_session(server, tmp_path, "c1", driver="codex", running=True)
    # Stub link intentionally omits `tool_outputs` attribute
    server.runners[sid] = SimpleNamespace(connected=True, busy=True, phase="tool", phase_detail=None, questions={}, background_tasks=[])

    async def read_initial_sse(expected_count: int) -> tuple[int, list[dict]]:
        status_code = 0
        parsed: list[dict] = []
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
                    text = line.decode(errors="replace").strip()
                    if text.startswith("data:"):
                        parsed.append(json.loads(text[5:].strip()))
                        if len(parsed) >= expected_count:
                            done.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/sessions/c1/live",
            "raw_path": b"/api/sessions/c1/live",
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
        return status_code, parsed

    status1, events1 = asyncio.run(read_initial_sse(1))
    assert status1 == 200
    assert events1[0]["type"] == "status"

    # Now add tool_outputs on link -> SSE replays replace=True before any subsequent live delta
    server.runners[sid].tool_outputs = {
        "cmd_1": {"id": "cmd_1", "tool": "Bash", "input": '{"command": "pytest -q"}', "text": "snap\n", "truncated": False}
    }
    status2, events2 = asyncio.run(read_initial_sse(2))
    assert status2 == 200
    tool_snaps = events_of_type(events2, "tool_output")
    assert len(tool_snaps) == 1
    assert tool_snaps[0]["id"] == "cmd_1" and tool_snaps[0]["text"] == "snap\n" and tool_snaps[0].get("replace") is True


@needs_screen
def test_d3_e2e_live_sse_replays_streams_and_ends_without_persisting_deltas(board):
    """D3: end-to-end Codex outputDelta -> Runner -> RunnerLink -> SSE /live replays with replace=True, streams
    subsequent incremental deltas in order, emits tool_output_end on item/completed, and writes no tool_output to
    flotilla.db or state/codex/<sid>.jsonl."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "run suite [hold] [quiet]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)

    _start_cmd(board, tid)
    _output_delta(board, tid, "first\n")
    # Wait briefly so RunnerLink buffers "first\n" before opening /live
    time.sleep(0.2)

    live = Live(board, name)
    try:
        assert live.resp.status == 200
        replayed = wait_for(
            lambda: next(
                (d for d in live.data() if isinstance(d, dict) and d.get("type") == "tool_output" and d.get("id") == "cmd_1"), None
            ),
            10,
            0.05,
        )
        assert replayed is not None and replayed["text"] == "first\n" and replayed.get("replace") is True, replayed

        _output_delta(board, tid, "second\n")
        inc = wait_for(
            lambda: next(
                (
                    d
                    for d in live.data()
                    if isinstance(d, dict) and d.get("type") == "tool_output" and d.get("id") == "cmd_1" and d.get("text") == "second\n"
                ),
                None,
            ),
            10,
            0.05,
        )
        assert inc is not None and not inc.get("replace"), inc

        _complete_cmd(board, tid, output="first\nsecond\n")
        ended = wait_for(
            lambda: next(
                (d for d in live.data() if isinstance(d, dict) and d.get("type") == "tool_output_end" and d.get("id") == "cmd_1"), None
            ),
            10,
            0.05,
        )
        assert ended is not None, live.data()
    finally:
        live.close()
        release(board, tid)

    assert not any(e.get("type") in ("tool_output", "tool_output_end") for e in board.events())
    jsonl = board.state / "codex" / f"{sid}.jsonl"
    if jsonl.exists():
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]
        assert not any(r.get("type") == "tool_output" for r in records), records


def test_d3_antigravity_driver_does_not_emit_tool_output(tmp_path, monkeypatch):
    """D3: AntigravityDriver does not emit tool_output events; existing turn behaviour is unchanged."""
    env = AgyDriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def scenario():
        drv = AntigravityDriver(events.append)
        async with running_driver(drv, cfg):
            await drv.send("hello", [])
            assert await _wait_async(lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"})

    asyncio.run(scenario())
    assert events_of_type(events, "tool_output") == []


# ---- D4: Property — bounded tool-output buffer invariant


_TOOL_IDS = st.sampled_from([f"tool_{i}" for i in range(24)])
_UTF8_PATTERN = st.text(alphabet="abcXYZ0123\n\tλ🎉", min_size=1, max_size=7)
_CHUNK = st.one_of(
    st.just(""),
    st.text(alphabet="abc\nλ🎉", min_size=0, max_size=64),
    st.builds(lambda pat, n: (pat * ((n // len(pat)) + 1))[:n], _UTF8_PATTERN, st.integers(1, 40_000)),
)
_BUFFER_OP = st.one_of(
    st.tuples(st.just("write"), _TOOL_IDS, _CHUNK),
    st.tuples(st.just("write"), _TOOL_IDS, _CHUNK),
    st.tuples(st.just("write"), _TOOL_IDS, _CHUNK),
    st.tuples(st.just("tool_result"), _TOOL_IDS),
    st.tuples(st.just("idle")),
)


@given(ops=st.lists(_BUFFER_OP, min_size=1, max_size=45))
def test_d4_property_bounded_tool_output_buffer_invariant(ops):
    """D4: across arbitrary writes (0..40,000 UTF-8 chars over up to 24 tool IDs), tool_result clears, and idle clears,
    every buffer entry stays within (0, 32_768], equals the exact tail since last clear/eviction, sets truncated iff
    total length exceeded 32_768, and keeps <= 16 concurrent buffers."""
    with tempfile.TemporaryDirectory(prefix="d4buf-") as tmp:
        root = Path(tmp)
        cfg = make_config(root)
        sid = str(uuid.uuid4())

        async def run_sequence():
            runner = Runner(cfg, _StubDriver, SessionConfig(session_id=sid, cwd=str(root), serve_socket=cfg.state / "flotilla.sock"))
            runner.ready.set()
            model: OrderedDict[str, tuple[str, bool]] = OrderedDict()

            for op in ops:
                kind = op[0]
                if kind == "write":
                    _, tid, chunk = op
                    runner.take({"type": "tool_output", "id": tid, "text": chunk})
                    if chunk:
                        if tid in model:
                            prev_text, prev_trunc = model[tid]
                            combined = prev_text + chunk
                            trunc = prev_trunc or len(combined) > TOOL_OUTPUT_MAX_CHARS
                            model[tid] = (combined[-TOOL_OUTPUT_MAX_CHARS:], trunc)
                        else:
                            if len(model) >= MAX_LIVE_TOOL_OUTPUTS:
                                model.popitem(last=False)
                            trunc = len(chunk) > TOOL_OUTPUT_MAX_CHARS
                            model[tid] = (chunk[-TOOL_OUTPUT_MAX_CHARS:], trunc)
                elif kind == "tool_result":
                    _, tid = op
                    runner.take({"type": "message", "message": {"kind": "tool_result", "id": tid, "result": "ok", "agent": None}})
                    model.pop(tid, None)
                else:
                    runner.take({"type": "status", "busy": False, "phase": "idle"})
                    model.clear()

                w = _CaptureWriter()
                reply = await runner.answer({"op": "subscribe"}, w)
                runner.subscribers.clear()
                actual = reply["tool_outputs"]

                assert len(actual) <= MAX_LIVE_TOOL_OUTPUTS
                assert [e["id"] for e in actual] == list(model.keys())
                for entry in actual:
                    expected_text, expected_trunc = model[entry["id"]]
                    assert 0 < len(entry["text"]) <= TOOL_OUTPUT_MAX_CHARS
                    assert entry["text"] == expected_text
                    assert entry["truncated"] is expected_trunc

        asyncio.run(run_sequence())


# ---- D6: Codex questions capability, board exposure, and frontend mock


def test_d6_codex_questions_capability_board_and_mock(tmp_path, monkeypatch):
    """D6: CodexDriver declares questions=True, GET /api/board exposes capabilities.questions=True for codex, and
    frontend/dev/mock.ts sets codex.questions: true."""
    assert CodexDriver.CAPABILITIES["questions"] is True
    assert CodexDriver.capabilities()["questions"] is True

    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "cx1", driver="codex", running=True)
    resp = client.get("/api/board", auth=AUTH)
    assert resp.status_code == 200, resp.text
    caps = resp.json()["sessions"]["cx1"]["capabilities"]
    assert caps["questions"] is True, caps

    mock_src = (FRONTEND / "dev" / "mock.ts").read_text(encoding="utf-8")
    assert re.search(r"\bcodex\s*:\s*\{[^}]*\bquestions\s*:\s*true\b", mock_src, re.S), (
        "frontend/dev/mock.ts must set codex.questions: true"
    )


# ---- D7: item/tool/requestUserInput ingestion, normalization, and rejection


def test_d7_request_user_input_emits_exact_event_clears_retrying_and_open_questions_copies(tmp_path, monkeypatch):
    """D7: item/tool/requestUserInput clears retrying, stays open without replying, emits exact normalized question
    event, and open_questions() returns shallow copies in arrival order."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("deploy [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _set_retrying(env, tid)
        assert await _wait_async(lambda: drv.phase == "retrying")

        _request_input(env, tid, 101, _spec_env_question("item_1"))
        q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
        assert q is not None, events
        assert drv.phase != "retrying"
        await asyncio.sleep(0.1)
        assert client_replies(env, 101) == [], "question must remain open until answered or cancelled"

        assert isinstance(q.get("ts"), str) and TS_RE.match(q["ts"]), q
        assert {k: v for k, v in q.items() if k != "ts"} == {
            "type": "question",
            "id": "item_1",
            "kind": "question",
            "tool_use_id": "item_1",
            "tool": None,
            "questions": [
                {
                    "id": "env",
                    "header": "Target",
                    "question": "Which environment?",
                    "multiSelect": False,
                    "allowOther": False,
                    "options": [
                        {"label": "Staging", "description": "Staging cluster"},
                        {"label": "Production", "description": "Prod cluster"},
                    ],
                }
            ],
        }

        # open_questions returns shallow copies
        snap = drv.open_questions()
        assert snap == [q]
        snap[0]["id"] = "mutated"
        assert drv.open_questions()[0]["id"] == "item_1"

    run_codex(env, sid, scenario)


def test_d7_qid_allocation_req_id_zero_and_int_vs_str_distinction(tmp_path, monkeypatch):
    """D7: qid uses item_1 -> item_1:q:<n> on reuse and q_<req_id> / q_<n> on blank itemId; req_id=0 and int vs str
    req_ids (1 vs '1') remain distinct."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):

        # 1. req_id=0 with blank itemId -> q_0
        _request_input(env, tid, 0, _spec_env_question(""))
        assert await _wait_async(lambda: len(drv.open_questions()) == 1)
        assert drv.open_questions()[0]["id"] == "q_0"

        # 2. First item_1 -> item_1, reused item_1 -> item_1:q:<n>
        _request_input(env, tid, 1, _spec_env_question("item_1"))
        _request_input(env, tid, "1", _spec_env_question("item_1"))
        assert await _wait_async(lambda: len(drv.open_questions()) == 3)
        open_qs = drv.open_questions()
        assert open_qs[1]["id"] == "item_1"
        assert re.match(r"^item_1:q:\d+$", open_qs[2]["id"]), open_qs[2]
        qid_str_1 = open_qs[2]["id"]

        # 3. Colliding blank itemId when q_dup already exists -> q_<n>
        _request_input(env, tid, "seed", _spec_env_question("q_dup"))
        _request_input(env, tid, "dup", _spec_env_question(""))
        assert await _wait_async(lambda: len(drv.open_questions()) == 5)
        q_col = drv.open_questions()[4]
        assert q_col["id"] != "q_dup" and q_col["id"].startswith("q_"), q_col

        # Answer req_id=0, int 1, and str "1" -> exact ID types preserved on wire
        await drv.answer("q_0", {"Which environment?": "Staging"})
        await drv.answer("item_1", {"Which environment?": "Staging"})
        await drv.answer(qid_str_1, {"Which environment?": "Production"})

        r0 = await _wait_async(lambda: client_replies(env, 0))
        r_int = await _wait_async(lambda: client_replies(env, 1))
        r_str = await _wait_async(lambda: client_replies(env, "1"))
        assert r0 and type(r0[0]["id"]) is int and r0[0]["id"] == 0, r0
        assert r_int and type(r_int[0]["id"]) is int and r_int[0]["id"] == 1, r_int
        assert r_str and type(r_str[0]["id"]) is str and r_str[0]["id"] == "1", r_str
        assert r_int[0]["result"] == {"answers": {"env": {"answers": ["Staging"]}}}
        assert r_str[0]["result"] == {"answers": {"env": {"answers": ["Production"]}}}

    run_codex(env, sid, scenario)


def test_d7_normalization_edge_cases(tmp_path, monkeypatch):
    """D7: skips malformed/duplicate sub-questions and options, maps null/empty options to allowOther=True, includes
    isSecret only when True, omits blank header/description, and disambiguates duplicate option labels and question
    texts."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        _request_input(
            env,
            tid,
            77,
            _question_params(
                "norm_1",
                [
                    "not-a-dict",
                    {"id": "", "question": "Empty id"},
                    {"id": 123, "question": "Int id"},
                    {"id": "missing_q", "question": "   "},
                    {"id": "q_free", "header": "   ", "question": "API token?", "isSecret": True, "options": None},
                    {"id": "q_free", "header": "Duplicate", "question": "Should be ignored", "options": []},
                    {
                        "id": "q_dup_a",
                        "header": "Pick A",
                        "question": "Same text?",
                        "isOther": True,
                        "isSecret": False,
                        "options": [
                            "bad-opt",
                            {"label": ""},
                            {"label": "Yes", "description": ""},
                            {"label": "Yes", "description": "Second yes"},
                            {"label": "Yes (2)", "description": "Third"},
                        ],
                    },
                    {"id": "q_dup_b", "header": "Pick B", "question": "Same text?", "options": []},
                ],
            ),
        )
        q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
        assert q is not None, events
        qs = q["questions"]
        assert [sub["id"] for sub in qs] == ["q_free", "q_dup_a", "q_dup_b"], qs

        # q_free: blank header omitted, options=None -> [] + allowOther=True, isSecret=True
        q0 = qs[0]
        assert "header" not in q0 and q0["options"] == [] and q0["allowOther"] is True and q0["isSecret"] is True, q0

        # q_dup_a: isSecret omitted when False, allowOther=True, empty description omitted, duplicate labels unique
        q1 = qs[1]
        assert "isSecret" not in q1 and q1["allowOther"] is True, q1
        labels = [o["label"] for o in q1["options"]]
        assert len(labels) == 3 and len(set(labels)) == 3, q1["options"]
        assert labels[0] == "Yes" and "description" not in q1["options"][0]
        assert labels[1] == "Yes (2)" and q1["options"][1]["description"] == "Second yes"

        # q_dup_a and q_dup_b have distinct disambiguated question texts
        q2 = qs[2]
        assert q1["question"] != q2["question"], (q1["question"], q2["question"])
        assert q2["options"] == [] and q2["allowOther"] is True

        # Answering by disambiguated question text is lossless for all 3 sub-questions
        await drv.answer("norm_1", {q0["question"]: "tok-123", q1["question"]: labels[1], q2["question"]: "custom-b"})
        [rep] = await _wait_async(lambda: client_replies(env, 77))
        assert rep == {
            "id": 77,
            "result": {
                "answers": {"q_free": {"answers": ["tok-123"]}, "q_dup_a": {"answers": [labels[1]]}, "q_dup_b": {"answers": ["custom-b"]}}
            },
        }

    run_codex(env, sid, scenario)


def test_d7_rejection_cases_handoff_bad_params_wrong_thread_empty_stopping_and_unknown(tmp_path, monkeypatch):
    """D7: rejects handoff, non-dict params, wrong threadId, empty questions, and unknown methods with -32601;
    rejects while stopping with -32000; preserves req_id=0; emits nothing."""
    env = CodexDriverEnv(tmp_path, monkeypatch)

    async def scenario():
        # 1. Normal driver: bad params, wrong threadId, empty questions, unknown method, req_id=0, and stopping=True
        sid = str(uuid.uuid4())
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)
            cases = [
                (0, "item/tool/requestUserInput", []),
                ("p-str", "item/tool/requestUserInput", "not-a-dict"),
                ("p-none", "item/tool/requestUserInput", None),
                ("p-thread", "item/tool/requestUserInput", {**_spec_env_question(), "threadId": "wrong-tid"}),
                ("p-empty", "item/tool/requestUserInput", {**_spec_env_question(), "questions": []}),
                ("p-all-bad", "item/tool/requestUserInput", {**_spec_env_question(), "questions": [{"id": "", "question": ""}]}),
                ("p-unk", "custom/unknownMethod", {"foo": 1}),
            ]
            for req_id, method, params in cases:
                codex_op(env, tid, {"op": "server_request", "id": req_id, "method": method, "params": params})

            for req_id, _, _ in cases:
                reps = await _wait_async(lambda rid=req_id: client_replies(env, rid))
                assert reps, f"missing reply for {req_id!r}"
                assert reps[0]["id"] == req_id and type(reps[0]["id"]) is type(req_id)
                assert reps[0]["error"]["code"] == -32601, reps[0]
            assert drv.open_questions() == []
            assert events_of_type(events, "question") == []

            # stopping=True replies -32000 Cancelled
            drv.stopping = True
            _request_input(env, tid, "p-stopping", _spec_env_question("stop_item"))
            reps_stop = await _wait_async(lambda: client_replies(env, "p-stopping"))
            assert reps_stop == [{"id": "p-stopping", "error": {"code": -32000, "message": "Cancelled"}}]
            assert drv.open_questions() == []
            drv.stopping = False

        # 2. Handoff driver rejects valid requestUserInput with -32601
        h_sid = str(uuid.uuid4())
        h_events: list[dict] = []
        h_drv = CodexDriver(h_events.append)
        async with running_driver(h_drv, env.config(h_sid, handoff=True)):
            h_tid = codex_id(env, h_sid)
            _request_input(env, h_tid, "p-handoff", _spec_env_question("h_item"))
            reps_h = await _wait_async(lambda: client_replies(env, "p-handoff"))
            assert reps_h == [{"id": "p-handoff", "error": {"code": -32601, "message": "Unsupported by flotilla"}}]
            assert h_drv.open_questions() == []
            assert events_of_type(h_events, "question") == []

    asyncio.run(scenario())


# ---- D8: CodexDriver.answer and secret redaction


def test_d8_answer_lookup_resolution_free_text_and_multi_summary(tmp_path, monkeypatch):
    """D8: answer looks up by question/id/1-entry value, validates closed options (exact/unique-CI/1-based index),
    accepts free-text when allowOther=True or options=[], sends exact wire payload, and computes single/multi summary."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):

        # 1. Closed single question: invalid answers raise DriverError (not NoQuestion) and leave it open
        _request_input(env, tid, 10, _spec_env_question("q_closed"))
        assert await _wait_async(lambda: len(drv.open_questions()) == 1)
        for bad in (
            {"Which environment?": "unknown"},
            {"Which environment?": "   "},
            {"Which environment?": "0"},
            {"Which environment?": "3"},
            {},
        ):
            with pytest.raises(DriverError) as exc:
                await drv.answer("q_closed", bad)
            assert not isinstance(exc.value, NoQuestion)
            assert len(drv.open_questions()) == 1

        # Case-insensitive lookup via 1-entry sole value
        await drv.answer("q_closed", {"any_key": "  staging  "})
        assert drv.open_questions() == []
        [rep10] = await _wait_async(lambda: client_replies(env, 10))
        assert rep10 == {"id": 10, "result": {"answers": {"env": {"answers": ["Staging"]}}}}
        assert events[-1] == {"type": "question_closed", "id": "q_closed", "reason": "answered", "answer": "Staging"}

        # 2. Closed single question answered by 1-based index via Codex sub-question id
        _request_input(env, tid, "11", _spec_env_question("q_idx"))
        assert await _wait_async(lambda: len(drv.open_questions()) == 1)
        await drv.answer("q_idx", {"env": "2"})
        [rep11] = await _wait_async(lambda: client_replies(env, "11"))
        assert rep11 == {"id": "11", "result": {"answers": {"env": {"answers": ["Production"]}}}}
        assert events[-1] == {"type": "question_closed", "id": "q_idx", "reason": "answered", "answer": "Production"}

        # 3. allowOther=True accepts custom text verbatim, rejects empty
        _request_input(env, tid, 12, _spec_env_question("q_other", is_other=True))
        assert await _wait_async(lambda: len(drv.open_questions()) == 1)
        with pytest.raises(DriverError):
            await drv.answer("q_other", {"env": "   "})
        await drv.answer("q_other", {"env": "  canary-eu  "})
        [rep12] = await _wait_async(lambda: client_replies(env, 12))
        assert rep12 == {"id": 12, "result": {"answers": {"env": {"answers": ["canary-eu"]}}}}
        assert events[-1] == {"type": "question_closed", "id": "q_other", "reason": "answered", "answer": "canary-eu"}

        # 4. Multi-question: summary joins "header or id: ans" with "; "
        _request_input(
            env,
            tid,
            13,
            _question_params(
                "q_multi",
                [
                    {
                        "id": "env",
                        "header": "Target",
                        "question": "Which environment?",
                        "options": [{"label": "Staging", "description": ""}, {"label": "Prod", "description": ""}],
                    },
                    {"id": "region", "header": "", "question": "Which region?", "options": []},
                ],
            ),
        )
        assert await _wait_async(lambda: len(drv.open_questions()) == 1)
        await drv.answer("q_multi", {"Which environment?": "staging", "region": "eu-west"})
        [rep13] = await _wait_async(lambda: client_replies(env, 13))
        assert rep13 == {"id": 13, "result": {"answers": {"env": {"answers": ["Staging"]}, "region": {"answers": ["eu-west"]}}}}
        assert events[-1] == {
            "type": "question_closed",
            "id": "q_multi",
            "reason": "answered",
            "answer": "Target: Staging; region: eu-west",
        }

    run_codex(env, sid, scenario)


def test_d8_secret_redaction_in_driver_and_runner_screen_line(tmp_path, monkeypatch, capsys):
    """D8: isSecret=True omits 'answer' from question_closed (even in multi-question) while still delivering the real
    secret to Codex, and Runner.answer replaces secret values with '[secret]' in screen_line for every key form."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    events: list[dict] = []

    async def driver_part():
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)
            # Multi-question where only one sub-question is isSecret=True -> whole question_closed omits "answer"
            _request_input(
                env,
                tid,
                20,
                _question_params(
                    "q_sec",
                    [
                        {"id": "user", "header": "User", "question": "Username?", "options": []},
                        {"id": "pw", "header": "Pass", "question": "Password?", "isSecret": True, "options": []},
                    ],
                ),
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            await drv.answer("q_sec", {"Username?": "alice", "Password?": "super-secret-pw"})
            [rep] = await _wait_async(lambda: client_replies(env, 20))
            assert rep == {"id": 20, "result": {"answers": {"user": {"answers": ["alice"]}, "pw": {"answers": ["super-secret-pw"]}}}}
            closed = [e for e in events if e.get("type") == "question_closed" and e["id"] == "q_sec"]
            assert closed == [{"type": "question_closed", "id": "q_sec", "reason": "answered"}]
            assert "answer" not in closed[0]

    asyncio.run(driver_part())

    # Runner.answer redacts secret values in screen_line regardless of keying (question, id, or sole 1-entry key)
    cfg = make_config(tmp_path / "runner")
    r_sid = str(uuid.uuid4())
    secret_ev = _driver_question_event(
        "q_sec_r",
        questions=[
            {"id": "api_key", "question": "Enter API key?", "multiSelect": False, "allowOther": True, "isSecret": True, "options": []}
        ],
    )

    async def runner_part():
        r = Runner(cfg, _StubDriver, SessionConfig(session_id=r_sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        r.ready.set()
        r.driver.open_qs = [secret_ev]
        capsys.readouterr()

        for payload in ({"Enter API key?": "tok-by-question"}, {"api_key": "tok-by-id"}, {"sole_key": "tok-by-sole"}):
            res = await r.answer({"op": "answer", "id": "q_sec_r", "answers": payload}, _CaptureWriter())
            assert res["ok"] is True

        assert [ans for _, ans in r.driver.answered] == [
            {"Enter API key?": "tok-by-question"},
            {"api_key": "tok-by-id"},
            {"sole_key": "tok-by-sole"},
        ]

    asyncio.run(runner_part())
    printed = capsys.readouterr().out
    assert "[secret]" in printed, printed
    for leaked in ("tok-by-question", "tok-by-id", "tok-by-sole"):
        assert leaked not in printed, printed


def test_d8_answer_errors_unknown_stopped_and_write_failure(tmp_path, monkeypatch):
    """D8: unknown qid raises NoQuestion, stopped driver raises DriverError('Codex is not running'), and write failure
    emits question_closed(reason='cancelled') and raises DriverError."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    events: list[dict] = []

    async def scenario():
        drv = CodexDriver(events.append)
        # Stopped/unstarted driver raises DriverError
        with pytest.raises(DriverError, match="not running"):
            await drv.answer("any", {"q": "a"})

        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)
            with pytest.raises(NoQuestion, match="no open question missing"):
                await drv.answer("missing", {"q": "a"})

            _request_input(env, tid, 31, _spec_env_question("q_fail"))
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)

            async def fail_write(_payload):
                raise DriverError("broken pipe")

            monkeypatch.setattr(drv, "write", fail_write)
            with pytest.raises(DriverError):
                await drv.answer("q_fail", {"Which environment?": "Staging"})
            assert drv.open_questions() == []
            assert {"type": "question_closed", "id": "q_fail", "reason": "cancelled"} in events
            monkeypatch.undo()

        with pytest.raises(DriverError, match="not running"):
            await drv.answer("q_fail", {"q": "a"})

    asyncio.run(scenario())


# ---- D9: Codex question lifecycle cancellation


def test_d9_server_request_resolved_matches_exact_type_and_works_without_turn(tmp_path, monkeypatch):
    """D9: serverRequest/resolved (no turnId) runs before turn filter, matches exact (type, id) so int 1 != str '1',
    sends no reply back to Codex, ignores wrong threadId and duplicates, and emits question_closed(reason='cancelled')."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        assert isinstance(drv._write_lock, asyncio.Lock)
        # Out-of-turn (drv.turn is None): open int 1 and str "1"
        assert drv.turn is None
        _request_input(env, tid, 1, _spec_env_question("q_int"))
        _request_input(env, tid, "1", _spec_env_question("q_str"))
        assert await _wait_async(lambda: len(drv.open_questions()) == 2)

        # Resolve int 1 -> only q_int closes; q_str stays open; no JSON-RPC reply sent
        _resolve_request(env, tid, 1)
        assert await _wait_async(lambda: [q["id"] for q in drv.open_questions()] == ["q_str"])
        await asyncio.sleep(0.05)
        assert client_replies(env, 1) == []

        # Duplicate, unknown, and wrong threadId are no-ops
        _resolve_request(env, tid, 1)
        _resolve_request(env, tid, 999)
        _resolve_request(env, tid, "1", thread_id="wrong-tid")

        # Resolve str "1"
        _resolve_request(env, tid, "1")
        assert await _wait_async(lambda: drv.open_questions() == [])
        assert client_replies(env, "1") == []
        return events

    events = run_codex(env, sid, scenario)
    closed = events_of_type(events, "question_closed")
    assert closed == [
        {"type": "question_closed", "id": "q_int", "reason": "cancelled"},
        {"type": "question_closed", "id": "q_str", "reason": "cancelled"},
    ]


def test_d9_interrupt_turn_completed_resume_stop_and_eof_cancel_open_questions(tmp_path, monkeypatch):
    """D9: interrupt (even with turn is None), turn/completed, resume, stop, and unexpected EOF cancel every open
    request, sending -32000 when alive and emitting question_closed(reason='cancelled') once (and before error on EOF)."""
    env = CodexDriverEnv(tmp_path, monkeypatch)

    async def scenario():
        sid = str(uuid.uuid4())
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)

            # 1. interrupt() when turn is None cancels open request
            assert drv.turn is None
            _request_input(env, tid, "c-int-idle", _spec_env_question("q_int_idle"))
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            await drv.interrupt()
            assert drv.open_questions() == []
            assert await _wait_async(lambda: client_replies(env, "c-int-idle")) == [
                {"id": "c-int-idle", "error": {"code": -32000, "message": "Cancelled"}}
            ]
            assert [e for e in events if e.get("type") == "question_closed" and e["id"] == "q_int_idle"] == [
                {"type": "question_closed", "id": "q_int_idle", "reason": "cancelled"}
            ]

            # 2. turn/completed cancels stray open request
            await drv.send("work [hold] [quiet]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
            _request_input(env, tid, "c-done", _spec_env_question("q_done"))
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            release(env, tid)
            assert await _wait_async(lambda: drv.open_questions() == [] and drv.turn is None)
            assert await _wait_async(lambda: client_replies(env, "c-done")) == [
                {"id": "c-done", "error": {"code": -32000, "message": "Cancelled"}}
            ]
            assert [e for e in events if e.get("type") == "question_closed" and e["id"] == "q_done"] == [
                {"type": "question_closed", "id": "q_done", "reason": "cancelled"}
            ]

            # 3. resume() cancels open request
            _request_input(env, tid, "c-res", _spec_env_question("q_res"))
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            await asyncio.wait_for(drv.resume(sid), timeout=10.0)
            assert drv.open_questions() == []
            assert await _wait_async(lambda: client_replies(env, "c-res")) == [
                {"id": "c-res", "error": {"code": -32000, "message": "Cancelled"}}
            ]
            assert [e for e in events if e.get("type") == "question_closed" and e["id"] == "q_res"] == [
                {"type": "question_closed", "id": "q_res", "reason": "cancelled"}
            ]

            # 4. stop() cancels open request before closing stdin
            _request_input(env, tid, "c-stop", _spec_env_question("q_stop"))
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            await asyncio.wait_for(drv.stop(), timeout=10.0)
            assert drv.open_questions() == []
            assert await _wait_async(lambda: client_replies(env, "c-stop")) == [
                {"id": "c-stop", "error": {"code": -32000, "message": "Cancelled"}}
            ]
            assert [e for e in events if e.get("type") == "question_closed" and e["id"] == "q_stop"] == [
                {"type": "question_closed", "id": "q_stop", "reason": "cancelled"}
            ]

        # 5. Unexpected EOF emits question_closed strictly before error(ended=True)
        sid_eof = str(uuid.uuid4())
        eof_events: list[dict] = []
        drv_eof = CodexDriver(eof_events.append)
        async with running_driver(drv_eof, env.config(sid_eof)):
            tid_eof = codex_id(env, sid_eof)
            await drv_eof.send("crash [hold] [quiet]", [])
            assert await _wait_async(lambda: drv_eof.turn is not None and drv_eof.turn.id is not None)
            _request_input(env, tid_eof, "c-eof", _spec_env_question("q_eof"))
            assert await _wait_async(lambda: len(drv_eof.open_questions()) == 1)
            codex_op(env, tid_eof, {"op": "exit"}, wait=False)
            assert await _wait_async(lambda: any(e.get("type") == "error" and e.get("ended") is True for e in eof_events))
            assert drv_eof.open_questions() == []
            q_idx = next(i for i, e in enumerate(eof_events) if e == {"type": "question_closed", "id": "q_eof", "reason": "cancelled"})
            err_idx = next(i for i, e in enumerate(eof_events) if e.get("type") == "error" and e.get("ended") is True)
            assert q_idx < err_idx, (q_idx, err_idx, eof_events)

    asyncio.run(scenario())


# ---- D10: Agent-neutral board, activity, alerts, starred, auto-reload, and auto-hibernate


def test_d10_alerts_runner_link_board_activity_starred_auto_reload_and_auto_hibernate(tmp_path, monkeypatch):
    """D10: kind='question' driver alerts create DRIVER_SOURCE records, survive tool_result, set waiting_permission=(None, ts),
    activity waiting_input(tool=None), board attention='waiting'/status='busy', Starred waiting+open_questions, and block
    auto_reload and auto_hibernate."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    bid, sid = add_session(server, tmp_path, "cx1", driver="codex", running=True, status="idle")
    ev = _driver_question_event("item_1", tool_use_id="item_1", ts=TS_BASE)

    created = alerts.ensure_driver_question_alert(server, bid, ev)
    assert created is not None
    assert created["kind"] == "question" and created["data"]["source"] == alerts.DRIVER_SOURCE
    assert created["data"]["kind"] == "question" and created["data"]["driver_question_id"] == "item_1"
    # Idempotent
    again = alerts.ensure_driver_question_alert(server, bid, ev)
    assert again is not None and again["id"] == created["id"]

    # RunnerLink.take_item skips kind=="question" on tool_result while still popping legacy AskUserQuestion
    async def _check_take_item():
        link_real = RunnerLink(server, sid)
        try:
            link_real.questions["item_1"] = ev
            link_real.questions["ask_legacy"] = {"type": "question", "id": "ask_legacy", "questions": [{"question": "Q?"}]}
            link_real.take_item({"kind": "tool_result", "id": "item_1", "result": "ok", "agent": None})
            link_real.take_item({"kind": "tool_result", "id": "ask_legacy", "result": "ok", "agent": None})
            assert "item_1" in link_real.questions
            assert "ask_legacy" not in link_real.questions
        finally:
            link_real.stop()

    asyncio.run(_check_take_item())

    link_stub = SimpleNamespace(
        connected=True,
        busy=False,
        phase="idle",
        phase_detail=None,
        phase_since=None,
        idle_since=None,
        context=None,
        last_error=None,
        stop_for_compact=False,
        questions={"item_1": ev},
        background_tasks=[],
        running_subagents=[],
        running_delegates=[],
        movable_tools=[],
        tool_outputs={},
    )
    server.runners[sid] = link_stub

    # Server.waiting_permission returns (None, ts) for kind=="question"
    sess = server.log.board["sessions"]["cx1"]
    assert server.waiting_permission("cx1", sess) == (None, TS_BASE)
    assert server.board_status("cx1", sess) == "busy"
    act_unit = doing.phase_activity(ChatReader(), doing.TurnWatch(), [], "busy", TS_BASE, epoch(TS_BASE) + 5, waiting=(None, TS_BASE))
    assert act_unit["phase"] == "waiting_input" and act_unit["tool"] is None and act_unit["since"] == TS_BASE

    board_live = client.get("/api/board", auth=AUTH).json()
    s_live = board_live["sessions"]["cx1"]
    assert s_live["status"] == "busy"
    assert s_live["activity"]["phase"] == "waiting_input"
    assert s_live["activity"]["tool"] is None
    assert "waiting" in s_live["attention"]

    card = cards_by_name(client.get("/api/starred", auth=AUTH).json())["cx1"]
    assert card["status"] == "waiting" and card["needs_user"] is True
    assert len(card["open_questions"]) == 1

    # auto_reload holds off while kind=="question" is open
    ar_server, ar_home, ar_link, now_mono, now_epoch = _setup_eligible_server(
        tmp_path / "ar", monkeypatch, events=_stale_events(conv_id="conv-ar")
    )
    try:
        ar_sess = ar_server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is True
        ar_link.questions = {"item_1": ev}
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is False
        ar_link.questions = {}
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is True
    finally:
        shutil.rmtree(ar_home, ignore_errors=True)

    # auto_hibernate holds off while kind=="question" is open
    minute = seconds("FLOTILLA_MINUTE_SECONDS", 60)
    ah_events = [
        _ah_session_new(),
        _ah_session_state(),
        _ah_setting("auto_hibernate", True, 3),
        _ah_setting("auto_hibernate_minutes", 1, 4),
    ]
    ah_server, ah_home = _make_server(tmp_path / "ah", ah_events, prefix="ah-q-")
    try:
        ah_now_mono = 1000.0
        ah_now_epoch = epoch(_ts(5)) + 2 * minute
        ah_link = _fake_link(ah_now_mono - 2 * minute)
        ah_link.hibernate_safe = True
        ah_link.input_queue = []
        ah_link.add_dirs = None
        monkeypatch.setattr(ah_server, "link", lambda name: ah_link if name == "w1" else None)
        ah_sess = ah_server.log.board["sessions"]["w1"]
        assert auto_hibernate.eligible(ah_server, "w1", ah_sess, ah_now_mono, ah_now_epoch) is True
        ah_link.questions = {"item_1": ev}
        assert auto_hibernate.eligible(ah_server, "w1", ah_sess, ah_now_mono, ah_now_epoch) is False
        ah_link.questions = {}
        assert auto_hibernate.eligible(ah_server, "w1", ah_sess, ah_now_mono, ah_now_epoch) is True
    finally:
        shutil.rmtree(ah_home, ignore_errors=True)


def test_d10_control_answer_question_validation_summary_secret_and_cancel(tmp_path, monkeypatch):
    """D10: control.answer_question validates closed kind='question' options, accepts free-text allowOther/empty
    options, computes single/multi summaries, forces answer=None for isSecret, and question_closed(cancelled) records
    resolution={'reason': 'cancelled'}."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    bid, sid = add_session(server, tmp_path, "cx1", driver="codex", running=True, status="idle")
    calls: list[dict] = []

    async def fake_runner_call(server, session, request, seconds=15, *, interrupts=False):
        assert interrupts is False
        calls.append(request)
        return {"ok": True}

    monkeypatch.setattr(control, "runner_call", fake_runner_call)

    # 1. Closed options (allowOther=False): invalid refused, valid resolves with canonical label
    ev_closed = _driver_question_event("q1")
    a1 = alerts.ensure_driver_question_alert(server, bid, ev_closed)
    server.runners[sid] = SimpleNamespace(connected=True, busy=True, phase="tool", questions={"q1": ev_closed})
    with pytest.raises(Refused):
        asyncio.run(control.answer_question(server, "cx1", "q1", {"Which environment?": "invalid"}))
    assert calls == []
    assert server.log.board["user_alerts"][a1["id"]].get("resolved_ts") is None

    asyncio.run(control.answer_question(server, "cx1", "q1", {"Which environment?": "staging"}))
    r1 = server.log.board["user_alerts"][a1["id"]]
    assert r1["resolution"] == {"reason": "answered", "answer": "Staging"}, r1

    # 2. Free-text (options=[] and allowOther=True): arbitrary text accepted
    ev_free = _driver_question_event(
        "q2", questions=[{"id": "note", "question": "Release note?", "multiSelect": False, "allowOther": True, "options": []}]
    )
    a2 = alerts.ensure_driver_question_alert(server, bid, ev_free)
    server.runners[sid].questions = {"q2": ev_free}
    asyncio.run(control.answer_question(server, "cx1", "q2", {"Release note?": "Ship v2.1"}))
    assert server.log.board["user_alerts"][a2["id"]]["resolution"] == {"reason": "answered", "answer": "Ship v2.1"}

    # 3. Multi-question summary
    ev_multi = _driver_question_event(
        "q3",
        questions=[
            {
                "id": "env",
                "header": "Target",
                "question": "Env?",
                "multiSelect": False,
                "allowOther": False,
                "options": [{"label": "Staging"}],
            },
            {"id": "region", "question": "Region?", "multiSelect": False, "allowOther": True, "options": []},
        ],
    )
    a3 = alerts.ensure_driver_question_alert(server, bid, ev_multi)
    server.runners[sid].questions = {"q3": ev_multi}
    asyncio.run(control.answer_question(server, "cx1", "q3", {"Env?": "Staging", "Region?": "eu-west"}))
    assert server.log.board["user_alerts"][a3["id"]]["resolution"] == {"reason": "answered", "answer": "Target: Staging; region: eu-west"}

    # 4. isSecret=True forces answer=None (never persists secret in flotilla.db!)
    ev_secret = _driver_question_event(
        "q4", questions=[{"id": "tok", "question": "Token?", "multiSelect": False, "allowOther": True, "isSecret": True, "options": []}]
    )
    a4 = alerts.ensure_driver_question_alert(server, bid, ev_secret)
    server.runners[sid].questions = {"q4": ev_secret}
    asyncio.run(control.answer_question(server, "cx1", "q4", {"Token?": "ultra-secret-value"}))
    r4 = server.log.board["user_alerts"][a4["id"]]
    assert r4["resolved_ts"] is not None
    assert r4["resolution"].get("reason") == "answered"
    assert r4["resolution"].get("answer") is None
    assert "ultra-secret-value" not in json.dumps(server.log.events)

    assert len(calls) == 4

    # 5. Cancelled alert records resolution={"reason": "cancelled"}
    ev_cancel = _driver_question_event("q5")
    a5 = alerts.ensure_driver_question_alert(server, bid, ev_cancel)
    alerts.resolve_driver_question_alert(server, bid, "q5", reason="cancelled")
    assert server.log.board["user_alerts"][a5["id"]]["resolution"] == {"reason": "cancelled"}


# ---- D11: Telegram integration for kind="question" driver prompts


@needs_screen
def test_d11_telegram_single_choice_allow_other_free_text_and_secret(tg, monkeypatch):
    """Supergroup D9/D15. D11: Telegram formats single-question [question] cards with numbered option descriptions, option buttons (no
    Dismiss), Other -> force_reply when allowOther=True, no buttons + reply hint when options=[] (never Allow/Deny),
    validates closed replies, and redacts isSecret answers in edits and flotilla.db."""
    monkeypatch.setenv("CODEX_HOME", str(tg.user_home / ".codex"))
    install_codex_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "codex")
    tid = codex_id(tg, sid)

    # 1. Closed single question with descriptions -> numbered options, option buttons, no Other/Dismiss, invalid reply rejected
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(tg, tid, "tg-q1", _spec_env_question("q_tg1"))
    [c1] = wait_sent(tg.telegram, lambda t: "Which environment?" in t, after=before_s)
    assert c1["params"]["message_thread_id"] == 101
    txt1 = c1["params"]["text"]
    assert txt1.startswith(f"[question] {name}\n"), txt1
    assert "1. Staging — Staging cluster" in txt1 and "2. Production — Prod cluster" in txt1, txt1
    assert board_link(tg, name) in txt1
    btns1 = buttons(c1)
    assert [lbl for lbl, _ in btns1] == ["Staging", "Production"], btns1
    mid1 = delivered_id(tg.telegram, lambda t: "Which environment?" in t, after=before_d)
    saved_card(tg, mid1)

    before_inv = len(tg.telegram.sent(CHAT))
    tg.telegram.message(CHAT, "invalid-opt", reply_to=mid1)
    assert wait_sent(tg.telegram, lambda t: "Invalid choice. Valid options:" in t and "Staging" in t, after=before_inv)
    assert client_replies(tg, "tg-q1") == []

    upd1 = tg.telegram.press(CHAT, mid1, dict(btns1)["Staging"])
    assert wait_for(lambda: _cb_answered(tg.telegram, upd1), TG_WAIT, 0.03)
    [rep1] = wait_for(lambda: client_replies(tg, "tg-q1"), TG_WAIT, 0.03)
    assert rep1 == {"id": "tg-q1", "result": {"answers": {"env": {"answers": ["Staging"]}}}}
    assert wait_for(lambda: edited_to(tg.telegram, mid1), TG_WAIT, 0.03)
    assert edited_to(tg.telegram, mid1)[-1].endswith("\n\nAnswered: Staging")

    # 2. allowOther=True -> includes Other button, pressing Other sends force_reply and routes reply to Codex
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(
        tg,
        tid,
        "tg-q2",
        _question_params(
            "q_tg2",
            [
                {
                    "id": "branch",
                    "header": "Branch",
                    "question": "Which branch?",
                    "isOther": True,
                    "options": [{"label": "main", "description": ""}, {"label": "dev", "description": ""}],
                }
            ],
        ),
    )
    [c2] = wait_sent(tg.telegram, lambda t: "Which branch?" in t, after=before_s)
    assert c2["params"]["message_thread_id"] == 101
    btns2 = buttons(c2)
    assert [lbl for lbl, _ in btns2] == ["main", "dev", "Other"], btns2
    mid2 = delivered_id(tg.telegram, lambda t: "Which branch?" in t, after=before_d)
    saved_card(tg, mid2)

    before_other_d = len(tg.telegram.delivered)
    tg.telegram.press(CHAT, mid2, dict(btns2)["Other"])
    assert wait_for(
        lambda: any(p.get("text", "").startswith("Your answer to: ") for p, _ in tg.telegram.delivered[before_other_d:]), TG_WAIT, 0.03
    )
    prompt_mid = delivered_id(tg.telegram, lambda t: t.startswith("Your answer to: "), after=before_other_d)
    saved_card(tg, prompt_mid)
    tg.telegram.message(CHAT, "release/v3", reply_to=prompt_mid)
    [rep2] = wait_for(lambda: client_replies(tg, "tg-q2"), TG_WAIT, 0.03)
    assert rep2 == {"id": "tg-q2", "result": {"answers": {"branch": {"answers": ["release/v3"]}}}}
    assert wait_for(lambda: any(t.endswith("\n\nAnswered: release/v3") for t in edited_to(tg.telegram, mid2)), TG_WAIT, 0.03)

    # 3. Empty options -> NO inline buttons (no Allow/Deny synthesized!), reply hint present, free-text reply works
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(
        tg, tid, "tg-q3", _question_params("q_tg3", [{"id": "note", "header": "Note", "question": "Commit summary?", "options": []}])
    )
    [c3] = wait_sent(tg.telegram, lambda t: "Commit summary?" in t, after=before_s)
    assert c3["params"]["message_thread_id"] == 101
    assert buttons(c3) == [], f"empty options must not synthesize buttons: {buttons(c3)}"
    assert "reply" in c3["params"]["text"].lower()
    mid3 = delivered_id(tg.telegram, lambda t: "Commit summary?" in t, after=before_d)
    saved_card(tg, mid3)

    tg.telegram.message(CHAT, "Add streaming output", reply_to=mid3)
    [rep3] = wait_for(lambda: client_replies(tg, "tg-q3"), TG_WAIT, 0.03)
    assert rep3 == {"id": "tg-q3", "result": {"answers": {"note": {"answers": ["Add streaming output"]}}}}
    assert wait_for(lambda: any(t.endswith("\n\nAnswered: Add streaming output") for t in edited_to(tg.telegram, mid3)), TG_WAIT, 0.03)

    # 4. isSecret=True -> Codex gets plaintext, Telegram edit shows "\n\nAnswered" without secret, flotilla.db has no secret
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(
        tg,
        tid,
        "tg-q4",
        _question_params("q_tg4", [{"id": "tok", "header": "Secret", "question": "Deploy token?", "isSecret": True, "options": []}]),
    )
    wait_sent(tg.telegram, lambda t: "Deploy token?" in t, after=before_s)
    mid4 = delivered_id(tg.telegram, lambda t: "Deploy token?" in t, after=before_d)
    saved_card(tg, mid4)

    tg.telegram.message(CHAT, "s3cr3t-deploy-key", reply_to=mid4)
    [rep4] = wait_for(lambda: client_replies(tg, "tg-q4"), TG_WAIT, 0.03)
    assert rep4 == {"id": "tg-q4", "result": {"answers": {"tok": {"answers": ["s3cr3t-deploy-key"]}}}}
    assert wait_for(lambda: edited_to(tg.telegram, mid4), TG_WAIT, 0.03)
    assert edited_to(tg.telegram, mid4)[-1].endswith("\n\nAnswered"), edited_to(tg.telegram, mid4)
    assert "s3cr3t-deploy-key" not in edited_to(tg.telegram, mid4)[-1]
    assert "s3cr3t-deploy-key" not in tg.export()


@needs_screen
def test_d11_telegram_multi_question_list_cleanup_secret_fallback_and_id_separation(tg, monkeypatch):
    """Supergroup D9/D16. D11: multi-question driver prompt sends board link without buttons, rejects text reply with board-link hint,
    appears in /questions alongside ask_user, deletes on board answer even when muted, renders 'Answered' (not
    'Cancelled') on secret delete-failure fallback, and preserves strict ID-space separation with ask_user."""
    monkeypatch.setenv("CODEX_HOME", str(tg.user_home / ".codex"))
    install_codex_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "codex")
    tid = codex_id(tg, sid)
    _, _, client = mcp_session(tg)

    # 1. ask_user gets id "q1"
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    ask_qid = client.call("ask_user", question="Legacy ask_user q1?", options=["Yes", "No"])["id"]
    assert ask_qid == "q1"
    [c_ask] = wait_sent(tg.telegram, lambda t: "Legacy ask_user q1?" in t, after=before_s)
    mid_ask = delivered_id(tg.telegram, lambda t: "Legacy ask_user q1?" in t, after=before_d)
    saved_card(tg, mid_ask)

    # 2. Multi-question Codex driver prompt ALSO uses itemId "q1"
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(
        tg,
        tid,
        "tg-multi",
        _question_params(
            "q1",
            [
                {"id": "env", "header": "Target", "question": "Multi Env?", "options": [{"label": "Staging", "description": ""}]},
                {"id": "reg", "header": "Region", "question": "Multi Region?", "options": []},
            ],
        ),
    )
    [c_multi] = wait_sent(tg.telegram, lambda t: "Multi Env?" in t, after=before_s)
    assert c_multi["params"]["message_thread_id"] == 101
    assert c_multi["params"]["text"].startswith(f"[question] {name}\n")
    assert "Multi Region?" in c_multi["params"]["text"] and board_link(tg, name) in c_multi["params"]["text"]
    assert buttons(c_multi) == []
    mid_multi = delivered_id(tg.telegram, lambda t: "Multi Env?" in t, after=before_d)
    saved_card(tg, mid_multi)

    # Replying with text to multi-question card gets board-link hint and does not answer Codex
    before_hint = len(tg.telegram.sent(CHAT))
    tg.telegram.message(CHAT, "Staging", reply_to=mid_multi)
    assert wait_sent(tg.telegram, lambda t: board_link(tg, name) in t, after=before_hint)
    assert client_replies(tg, "tg-multi") == []

    # /questions lists both ask_user and kind="question" driver prompt
    q_list = ask_bot(tg, "/questions")
    assert any("Legacy ask_user q1?" in c["params"].get("text", "") for c in q_list), q_list
    assert any("Multi Env?" in c["params"].get("text", "") for c in q_list), q_list

    def _reply_markup(call):
        rm = call["params"].get("reply_markup")
        return json.loads(rm) if isinstance(rm, str) else rm

    # Answering ask_user "q1" edits ONLY mid_ask in place with empty keyboard; Codex "q1" remains open
    assert tg.post_json("/api/user-questions/q1/answer", {"answer": "Yes"})[0] == 200
    expected_ask = c_ask["params"]["text"] + "\n\nAnswered on board: Yes"
    assert wait_for(lambda: expected_ask in edited_to(tg.telegram, mid_ask), TG_WAIT, 0.05), edited_to(tg.telegram, mid_ask)
    ask_edits = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid_ask]
    assert _reply_markup(ask_edits[-1]) == {"inline_keyboard": []}
    tg_quiet()
    assert deletes_for(tg.telegram, mid_ask) == []
    assert deletes_for(tg.telegram, mid_multi) == edited_to(tg.telegram, mid_multi) == []

    # 3. Secret question answered on board -> edit in place renders "\n\nAnswered on board" (never "Cancelled" or secret value)
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    _request_input(
        tg,
        tid,
        "tg-sec-del",
        _question_params("q_sec_fb", [{"id": "pw", "header": "PW", "question": "Secret fallback?", "isSecret": True, "options": []}]),
    )
    assert wait_sent(tg.telegram, lambda t: "Secret fallback?" in t, after=before_s)
    mid_sec = wait_for(
        lambda: next((mid for params, mid in tg.telegram.delivered[before_d:] if "Secret fallback?" in params.get("text", "")), None),
        TG_WAIT,
        0.03,
    )
    assert mid_sec is not None
    saved_card(tg, mid_sec)

    assert post(tg, f"/api/sessions/{name}/questions/q_sec_fb/answer", {"answers": {"Secret fallback?": "hidden-val"}})[0] == 200
    assert wait_for(lambda: edited_to(tg.telegram, mid_sec), TG_WAIT, 0.05)
    edit_sec = edited_to(tg.telegram, mid_sec)[-1]
    assert edit_sec.endswith("\n\nAnswered on board"), edit_sec
    assert "Cancelled" not in edit_sec and "hidden-val" not in edit_sec
    sec_edits = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid_sec]
    assert _reply_markup(sec_edits[-1]) == {"inline_keyboard": []}
    assert deletes_for(tg.telegram, mid_sec) == []

    # 4. Mute Telegram, then answer multi-question on board -> still edits mid_multi in place with empty keyboard
    tg.telegram.message(CHAT, "/mute 1h")
    assert wait_for(lambda: tg.get_json("/api/telegram").get("muted_until"), TG_WAIT, 0.05)
    assert (
        post(tg, f"/api/sessions/{name}/questions/q1/answer", {"answers": {"Multi Env?": "Staging", "Multi Region?": "us-east"}})[0] == 200
    )
    assert wait_for(
        lambda: any(t.startswith(c_multi["params"]["text"] + "\n\nAnswered on board") for t in edited_to(tg.telegram, mid_multi)),
        TG_WAIT,
        0.05,
    ), edited_to(tg.telegram, mid_multi)
    multi_edits = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid_multi]
    assert _reply_markup(multi_edits[-1]) == {"inline_keyboard": []}
    assert deletes_for(tg.telegram, mid_multi) == []


# ---- D5 & D12: Frontend LiveBubble, QuestionForm, ChatTab, notify/model, Toasts, NotifyDrawer


_FE_PREAMBLE = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const realReact = require("react");
const realJsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

let hookIdx = 0;
const hookStates = [];
let pendingEffects = [];
const resetHooks = () => { hookIdx = 0; pendingEffects = []; };
const clearHooks = () => { hookIdx = 0; hookStates.length = 0; pendingEffects = []; };
const flushEffects = () => {
  const run = pendingEffects.slice();
  pendingEffects = [];
  for (const fn of run) fn();
};

// Deterministic fake timers for LiveBubble throttle & ENDED_KEPT_MS removal tests
let fakeNow = 1_700_000_000_000;
let nextTimerId = 1;
const timers = new Map();
const fakeSetTimeout = (fn, ms = 0) => {
  const id = nextTimerId++;
  timers.set(id, { id, fn, at: fakeNow + Math.max(0, Number(ms) || 0) });
  return id;
};
const fakeClearTimeout = (id) => {
  timers.delete(id);
};
const advanceTimers = (ms) => {
  const target = fakeNow + ms;
  while (true) {
    let earliest = null;
    for (const t of timers.values()) {
      if (t.at <= target && (!earliest || t.at < earliest.at || (t.at === earliest.at && t.id < earliest.id))) {
        earliest = t;
      }
    }
    if (!earliest) break;
    timers.delete(earliest.id);
    fakeNow = earliest.at;
    earliest.fn();
  }
  fakeNow = target;
};

const reactStub = {
  ...realReact,
  useId: () => "test-id",
  useState: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = typeof init === "function" ? init() : init;
    const setState = (val) => {
      hookStates[i] = typeof val === "function" ? val(hookStates[i]) : val;
    };
    return [hookStates[i], setState];
  },
  useRef: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = { current: init };
    return hookStates[i];
  },
  useEffect: (fn, deps) => {
    const i = hookIdx++;
    const prev = hookStates[i];
    const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length || deps.some((d, k) => !Object.is(d, prev.deps[k]));
    if (changed) {
      pendingEffects.push(() => {
        if (prev && typeof prev.cleanup === "function") prev.cleanup();
        const cleanup = fn();
        hookStates[i] = { deps, cleanup };
      });
    }
  },
  useLayoutEffect: (fn, deps) => reactStub.useEffect(fn, deps),
  useMemo: (fn) => fn(),
  useCallback: (fn) => fn,
  useSyncExternalStore: (_sub, getSnap, getServerSnap) => (getServerSnap || getSnap)(),
};

const captured = {
  buttons: [],
  tags: [],
  flexes: [],
  radios: [],
  radioGroups: [],
  checkboxGroups: [],
  textAreas: [],
  passwords: [],
  icons: [],
  questionForms: [],
  fetchCalls: [],
  eventSources: [],
  sessionStorageWrites: [],
};
const resetCaptured = () => {
  for (const k of Object.keys(captured)) captured[k].length = 0;
};

const sessionStore = new Map();
const sessionStorageStub = {
  getItem: (k) => (sessionStore.has(k) ? sessionStore.get(k) : null),
  setItem: (k, v) => {
    captured.sessionStorageWrites.push({ key: String(k), value: String(v) });
    sessionStore.set(String(k), String(v));
  },
  removeItem: (k) => sessionStore.delete(String(k)),
  clear: () => sessionStore.clear(),
};

let fetchResponder = async () => ({
  ok: true,
  status: 200,
  headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
  json: async () => ({ id: "item_1", answered: true }),
  text: async () => JSON.stringify({ id: "item_1", answered: true }),
});

const makeEl = (tag) => (props = {}) => realReact.createElement(
  tag,
  { className: props.className, title: typeof props.title === "string" ? props.title : undefined },
  typeof props.title === "object" && props.title !== null ? props.title : null,
  props.extra || null,
  props.children
);

const RadioComp = Object.assign(
  (props = {}) => {
    captured.radios.push(props);
    return realReact.createElement("label", null, realReact.createElement("input", { type: "radio", value: props.value }), props.children);
  },
  {
    Group: (props = {}) => {
      captured.radioGroups.push(props);
      return realReact.createElement("div", { "data-radio-group": "true" }, props.children);
    },
  }
);

const CheckboxComp = Object.assign(
  (props = {}) => realReact.createElement("label", null, realReact.createElement("input", { type: "checkbox", value: props.value }), props.children),
  {
    Group: (props = {}) => {
      captured.checkboxGroups.push(props);
      return realReact.createElement("div", { "data-checkbox-group": "true" }, props.children);
    },
  }
);

const InputComp = Object.assign(makeEl("input"), {
  TextArea: (props = {}) => {
    captured.textAreas.push(props);
    return realReact.createElement("textarea", { "data-textarea": "true", value: props.value || "", placeholder: props.placeholder || "" });
  },
  Password: (props = {}) => {
    captured.passwords.push(props);
    return realReact.createElement("input", { type: "password", "data-password": "true", value: props.value || "", placeholder: props.placeholder || "" });
  },
});

const antdStub = new Proxy({
  Button: (props = {}) => {
    captured.buttons.push(props);
    return realReact.createElement("button", { type: "button", disabled: !!props.disabled }, props.children);
  },
  Tag: (props = {}) => {
    captured.tags.push(props);
    return realReact.createElement("span", { "data-tag-color": props.color || "", className: props.className }, props.children);
  },
  Flex: (props = {}) => {
    captured.flexes.push(props);
    return realReact.createElement("div", { className: props.className }, props.children);
  },
  Radio: RadioComp,
  Checkbox: CheckboxComp,
  Input: InputComp,
  Alert: (props = {}) => realReact.createElement("div", { "data-alert-type": props.type || "" }, props.message, props.description),
  Drawer: (props = {}) => (props.open ? realReact.createElement("div", { "data-drawer-title": typeof props.title === "string" ? props.title : "" }, props.title, props.children) : null),
  Space: makeEl("div"),
  Tooltip: makeEl("span"),
  Spin: () => realReact.createElement("span", { "data-spin": "true" }),
  Badge: makeEl("span"),
  Typography: { Text: makeEl("span"), Title: makeEl("span"), Paragraph: makeEl("p"), Link: makeEl("a") },
  Grid: { useBreakpoint: () => ({ lg: true }) },
  theme: { useToken: () => ({ token: { colorPrimary: "#1677ff", colorWarning: "#faad4f", colorError: "#ff4d4f", colorTextSecondary: "#8c8c8c", colorTextTertiary: "#999", colorBorder: "#d9d9d9", colorBgContainer: "#fff" } }) },
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

const iconProxy = new Proxy({}, {
  get: (_t, prop) => {
    if (prop === "__esModule") return true;
    return (props = {}) => {
      captured.icons.push(String(prop));
      return realReact.createElement("span", { "data-icon": String(prop), className: props.className });
    };
  },
});

const boardUiStub = new Proxy({
  EmptyValue: () => realReact.createElement("span", null, "-"),
  formatTimestamp: (ts) => String(ts || ""),
  useAction: (hookOpts = {}) => {
    const [errs, setErrs] = reactStub.useState({});
    return {
      pending: () => false,
      error: (k) => (k === undefined ? Object.values(errs)[0] || null : errs[k] || null),
      clearError: (k) => setErrs((prev) => { const n = { ...prev }; if (k !== undefined) delete n[k]; return n; }),
      run: async (k, fn, runOpts = {}) => {
        try {
          const val = fn ? await fn(new AbortController().signal) : undefined;
          if (typeof runOpts.onSuccess === "function") await runOpts.onSuccess(val);
          if (typeof hookOpts.onSuccess === "function") await hookOpts.onSuccess(val);
          return { status: "ok", ok: true, value: val, data: val };
        } catch (e) {
          const msg = e && e.message ? e.message : String(e);
          setErrs((prev) => ({ ...prev, [k]: msg }));
          return { status: "error", error: e };
        }
      },
    };
  },
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.closed = false;
    captured.eventSources.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  emitMessage(payload) {
    const ev = { data: JSON.stringify(payload) };
    if (typeof this.onmessage === "function") this.onmessage(ev);
    for (const fn of this.listeners.get("message") || []) fn(ev);
  }
  emitError() {
    const ev = {};
    if (typeof this.onerror === "function") this.onerror(ev);
    for (const fn of this.listeners.get("error") || []) fn(ev);
  }
  close() {
    this.closed = true;
  }
}

const FakeDate = new Proxy(Date, {
  get(target, prop) {
    if (prop === "now") return () => fakeNow;
    return target[prop];
  },
});

const loaded = new Map();
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function loadModule(absPath, overrides = {}) {
  if (overrides[absPath]) return overrides[absPath];
  const cacheKey = absPath + "::" + Object.keys(overrides).sort().join(",");
  if (loaded.has(cacheKey)) return loaded.get(cacheKey).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(absPath, "utf8"), {
    fileName: absPath,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  loaded.set(cacheKey, mod);
  const req = (spec) => {
    if (spec.startsWith("node:")) return require(spec);
    if (spec === "react") return reactStub;
    if (spec === "react/jsx-runtime") return realJsxRuntime;
    if (spec === "react-dom/server") return ReactDOMServer;
    if (spec === "react-dom") return { flushSync: (fn) => fn() };
    if (spec === "antd") return antdStub;
    if (spec === "#board-ui") return boardUiStub;
    if (spec === "@ant-design/icons") return iconProxy;
    if (spec.endsWith(".css")) return {};
    if (spec.startsWith(".")) return loadModule(resolveFile(path.dirname(absPath), spec), overrides);
    return new Proxy(() => null, { get: (_t, p) => (p === "__esModule" ? true : () => null) });
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports,
    module: mod,
    require: req,
    __FLOTILLA_VERSION__: { build: "test", commit: "test" },
    console, Date: FakeDate, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean, RegExp, Error,
    TypeError, RangeError, Symbol, Proxy, Promise, URL, URLSearchParams, AbortController, Buffer,
    EventSource: FakeEventSource,
    fetch: async (url, init = {}) => {
      captured.fetchCalls.push({ url: String(url), method: init.method || "GET", body: init.body });
      return fetchResponder(url, init);
    },
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    performance: { now: () => fakeNow },
    requestAnimationFrame: (fn) => fakeSetTimeout(fn, 0),
    cancelAnimationFrame: fakeClearTimeout,
    window: {
      addEventListener: () => {},
      removeEventListener: () => {},
      EventSource: FakeEventSource,
      setTimeout: fakeSetTimeout,
      clearTimeout: fakeClearTimeout,
      setInterval: () => 0,
      clearInterval: () => {},
      requestAnimationFrame: (fn) => fakeSetTimeout(fn, 0),
      cancelAnimationFrame: fakeClearTimeout,
      sessionStorage: sessionStorageStub,
      location: { origin: "http://127.0.0.1:8005", pathname: "/", search: "", hash: "" },
      matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    },
    document: { title: "", visibilityState: "visible", hidden: false, addEventListener: () => {}, removeEventListener: () => {} },
    localStorage: { getItem: () => null, setItem: () => {} },
    sessionStorage: sessionStorageStub,
  });
  return mod.exports;
}
"""


def _run_fe_node(body: str) -> dict:
    script = f"const FRONTEND = {json.dumps(str(FRONTEND))};\n" + _FE_PREAMBLE + "\n" + body
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d5_frontend_live_bubble_tool_output_stream_truncate_reconnect_cap_hide_and_css():
    """D5: LiveBubble appends/replaces tool_output, ORs truncated flag and tail-caps at 32_768 chars, caps concurrent
    tools at 16, cancels pending removal timer on reconnect replay, marks ended on tool_output_end/status(busy=false)/
    onerror, renders fallback header + LoadingOutlined + .flotilla-live-output, hides when tool_result arrives in items,
    and fires onLayout."""
    got = _run_fe_node(
        r"""
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");
const { LiveBubble } = loadModule(liveBubblePath);
let layoutCalls = 0;
const render = (items = []) => {
  resetHooks();
  captured.icons.length = 0;
  const html = ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(LiveBubble, {
      name: "cx1",
      conversation: "conv-1",
      active: true,
      running: true,
      enabled: true,
      live: true,
      items,
      thinking: "off",
      onLayout: () => { layoutCalls += 1; },
    })
  );
  flushEffects();
  return { html, icons: captured.icons.slice() };
};

clearHooks();
resetCaptured();
render();
const es = captured.eventSources[0];

// 1. Incremental tool_output + fallback header + LoadingOutlined + onLayout
const layoutBefore = layoutCalls;
es.emitMessage({ type: "tool_output", id: "cmd_1", tool: "Bash", input: '{"command": "pytest -q"}', text: "line 1\n", truncated: false });
es.emitMessage({ type: "tool_output", id: "cmd_1", tool: "Bash", input: '{"command": "pytest -q"}', text: "line 2\n", truncated: false });
es.emitMessage({ type: "tool_output", id: "cmd_anon", tool: null, input: null, text: "anon\n", truncated: false });
advanceTimers(200);
const r1 = render();
const layoutAfterDelta = layoutCalls;

// 2. Reconnect timer cancellation: tool_output_end schedules removal, then replace=true cancels it so entry survives past 10s
es.emitMessage({ type: "tool_output_end", id: "cmd_1" });
advanceTimers(200);
const rEnded = render();
es.emitMessage({ type: "tool_output", id: "cmd_1", tool: "Bash", input: '{"command": "pytest -q"}', text: "replayed-after-reconnect\n", truncated: false, replace: true });
advanceTimers(10_000);
const rAfterReconnect = render();

// 3. Normal tool_output_end removal after ENDED_KEPT_MS
es.emitMessage({ type: "tool_output_end", id: "cmd_anon" });
advanceTimers(10_000);
const rAnonGone = render();

// 4. Truncation sticky OR: server truncated=true stays true on subsequent truncated=false delta; client tail-cap > 32_768 sets truncated
es.emitMessage({ type: "tool_output", id: "cmd_t1", tool: "Bash", input: null, text: "head\n", truncated: true });
es.emitMessage({ type: "tool_output", id: "cmd_t1", tool: "Bash", input: null, text: "tail\n", truncated: false });
es.emitMessage({ type: "tool_output", id: "cmd_t2", tool: "Bash", input: null, text: "A".repeat(40_000), truncated: false });
advanceTimers(200);
const rTrunc = render();

// 5. Hide when items contains matching kind='tool' with result !== null (keep when result === null)
const rHidden = render([
  { kind: "tool", id: "cmd_1", tool: "Bash", input: {}, result: "ok", is_error: false },
  { kind: "tool", id: "cmd_t1", tool: "Bash", input: {}, result: null, is_error: false },
]);

// 6. status(busy=false) and onerror mark entries ended
es.emitMessage({ type: "status", busy: false, phase: "idle" });
advanceTimers(200);
const rIdleEnded = render();

es.emitMessage({ type: "tool_output", id: "cmd_err", tool: "Bash", input: null, text: "before-err\n", truncated: false });
advanceTimers(200);
const rBeforeErr = render();
es.emitError();
advanceTimers(200);
const rAfterErr = render();

// 7. Cap concurrent live tool entries to 16
advanceTimers(10_000);
for (let i = 0; i < 18; i++) {
  es.emitMessage({ type: "tool_output", id: `cap_${i}`, tool: "Bash", input: null, text: `MARKER_${i}_END\n`, truncated: false });
}
advanceTimers(200);
const rCap = render();

const css = fs.readFileSync(path.join(FRONTEND, "src", "styles.css"), "utf8");
console.log(JSON.stringify({
  r1Html: r1.html,
  r1Icons: r1.icons,
  layoutIncreased: layoutAfterDelta > layoutBefore,
  rEndedHtml: rEnded.html,
  rAfterReconnectHtml: rAfterReconnect.html,
  rAnonGoneHtml: rAnonGone.html,
  rTruncHtml: rTrunc.html,
  rHiddenHtml: rHidden.html,
  rIdleEndedHtml: rIdleEnded.html,
  rBeforeErrIcons: rBeforeErr.icons,
  rAfterErrHtml: rAfterErr.html,
  rCapHas0: rCap.html.includes("MARKER_0_END"),
  rCapHas1: rCap.html.includes("MARKER_1_END"),
  rCapHas2: rCap.html.includes("MARKER_2_END"),
  rCapHas17: rCap.html.includes("MARKER_17_END"),
  cssHasLiveOutput: /\.flotilla-live-output\b[^{]*\{[^}]*max-height\s*:/.test(css)
    && /\.flotilla-live-output\b[^{]*\{[^}]*overflow-y\s*:\s*auto/.test(css),
}));
"""
    )
    assert "flotilla-chat-live" in got["r1Html"]
    assert "flotilla-live-output" in got["r1Html"]
    assert "LoadingOutlined" in got["r1Icons"]
    assert "line 1\nline 2\n" in got["r1Html"]
    assert "running Bash" in got["r1Html"] and "pytest -q" in got["r1Html"]
    assert "running tool" in got["r1Html"] and "running null" not in got["r1Html"]
    assert got["layoutIncreased"] is True

    # Ended header drops "running " prefix
    assert "running Bash" not in got["rEndedHtml"] and "Bash" in got["rEndedHtml"]
    # Reconnect replay cancelled old removal timer -> still visible after 10s with replaced text
    assert "replayed-after-reconnect\n" in got["rAfterReconnectHtml"]
    assert "line 1" not in got["rAfterReconnectHtml"]
    # Un-renewed ended entry removed after 10s
    assert "anon\n" not in got["rAnonGoneHtml"]

    # Truncation note present and client buffer tail-capped (no 40,000 A's)
    assert "… earlier output truncated" in got["rTruncHtml"]
    assert "A" * 33_000 not in got["rTruncHtml"]

    # Hidden once tool_result appears in items (while result===null stays visible)
    assert "replayed-after-reconnect" not in got["rHiddenHtml"]
    assert "head\ntail\n" in got["rHiddenHtml"]

    # status(busy=false) and onerror mark live tool outputs ended
    assert "running Bash" not in got["rIdleEndedHtml"]
    assert "LoadingOutlined" in got["rBeforeErrIcons"]
    assert "running Bash" not in got["rAfterErrHtml"]

    # Capped to 16 concurrent entries (cap_0 and cap_1 evicted; cap_2..cap_17 retained)
    assert (got["rCapHas0"], got["rCapHas1"], got["rCapHas2"], got["rCapHas17"]) == (False, False, True, True)
    assert got["cssHasLiveOutput"] is True


@needs_node
def test_d12_frontend_question_form_options_descriptions_empty_secret_and_no_session_storage():
    """D12: QuestionForm keeps singleChoice direct buttons for description-less closed questions, uses Radio+Submit
    without Other when options carry descriptions, omits Radio/Checkbox groups when options=[], renders Input.Password
    for isSecret=True, and never writes secret drafts to sessionStorage."""
    got = _run_fe_node(
        r"""
return (async () => {
  const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
  const notifyProviderPath = path.join(FRONTEND, "src", "entities", "notify", "NotifyProvider.tsx");
  const overrides = {
    [boardPath]: {
      useBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
      useOptionalBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
    },
    [notifyProviderPath]: {
      useNotify: () => ({ alerts: [], refresh: async () => {}, refreshAlerts: async () => {} }),
    },
  };
  const { QuestionForm } = loadModule(path.join(FRONTEND, "src", "entities", "sessions", "QuestionForm.tsx"), overrides);
  const baseProps = (id, questions) => ({
    session: "cx1", name: "cx1", id, questionId: id, toolUseId: id,
    questions, answer: null, answerable: true, dead: false,
    onAnswered: () => {}, onDone: () => {},
  });

  // 1. Description-less closed single-choice -> direct buttons (singleChoice preserved)
  clearHooks(); resetCaptured();
  const htmlDirect = ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, baseProps("q_dir", [{
    question: "Continue?", header: "Confirm", multiSelect: false, allowOther: false,
    options: [{ label: "Yes" }, { label: "No" }],
  }])));
  const directMeta = { radios: captured.radioGroups.length, buttons: captured.buttons.map((b) => String(b.children)) };

  // 2. Closed single-choice WITH descriptions -> Radio + Submit (no direct buttons, no Other)
  clearHooks(); resetCaptured();
  const htmlDesc = ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, baseProps("q_desc", [{
    question: "Which environment?", header: "Target", multiSelect: false, allowOther: false,
    options: [
      { label: "Staging", description: "Staging cluster" },
      { label: "Production", description: "Prod cluster" },
    ],
  }])));
  const descMeta = {
    radioGroups: captured.radioGroups.length,
    radioLabels: captured.radios.map((r) => String(r.value)),
    hasOther: htmlDesc.includes("Other"),
    hasStagingDesc: htmlDesc.includes("Staging cluster"),
    hasProdDesc: htmlDesc.includes("Prod cluster"),
    buttons: captured.buttons.map((b) => String(b.children)),
  };

  // 3. Empty options (non-secret) -> no Radio.Group, no Checkbox.Group, renders TextArea
  clearHooks(); resetCaptured();
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, baseProps("q_empty", [{
    question: "Release note?", header: "Note", multiSelect: false, allowOther: true, options: [],
  }])));
  const emptyMeta = {
    radioGroups: captured.radioGroups.length,
    checkboxGroups: captured.checkboxGroups.length,
    textAreas: captured.textAreas.length,
    passwords: captured.passwords.length,
  };

  // 4. Secret single question -> renders Input.Password (not TextArea), typing updates local state with ZERO sessionStorage writes
  clearHooks(); resetCaptured(); sessionStore.clear();
  const secProps = baseProps("q_sec", [{
    question: "API key?", header: "Secret", multiSelect: false, allowOther: true, isSecret: true, options: [],
  }]);
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, secProps));
  flushEffects();
  const secRenderMeta = {
    radioGroups: captured.radioGroups.length,
    checkboxGroups: captured.checkboxGroups.length,
    textAreas: captured.textAreas.length,
    passwords: captured.passwords.length,
  };
  if (captured.passwords[0] && typeof captured.passwords[0].onChange === "function") {
    captured.passwords[0].onChange({ target: { value: "my-secret-token" } });
  }
  resetHooks();
  captured.buttons.length = 0;
  captured.passwords.length = 0;
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, secProps));
  flushEffects();
  const secValueAfterType = captured.passwords[0] ? captured.passwords[0].value : null;
  const secStorageWrites = captured.sessionStorageWrites.slice();

  // 5. Multi-question with ONE secret sub-question -> zero sessionStorage writes even when typing into the non-secret field
  clearHooks(); resetCaptured(); sessionStore.clear();
  const multiSecProps = baseProps("q_msec", [
    { question: "Username?", header: "User", multiSelect: false, allowOther: true, options: [] },
    { question: "Password?", header: "Pass", multiSelect: false, allowOther: true, isSecret: true, options: [] },
  ]);
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, multiSecProps));
  flushEffects();
  if (captured.textAreas[0] && typeof captured.textAreas[0].onChange === "function") {
    captured.textAreas[0].onChange({ target: { value: "alice" } });
  }
  if (captured.passwords[0] && typeof captured.passwords[0].onChange === "function") {
    captured.passwords[0].onChange({ target: { value: "pw-123" } });
  }
  resetHooks();
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm, multiSecProps));
  flushEffects();
  const multiSecStorageWrites = captured.sessionStorageWrites.slice();

  console.log(JSON.stringify({
    directMeta,
    descMeta,
    emptyMeta,
    secRenderMeta,
    secValueAfterType,
    secStorageWrites,
    multiSecStorageWrites,
  }));
})();
"""
    )
    assert got["directMeta"]["radios"] == 0
    assert got["directMeta"]["buttons"] == ["Yes", "No"]

    assert got["descMeta"]["radioGroups"] == 1
    assert got["descMeta"]["hasStagingDesc"] is True and got["descMeta"]["hasProdDesc"] is True
    assert got["descMeta"]["hasOther"] is False
    assert any("Submit" in b or "Send" in b or "Answer" in b for b in got["descMeta"]["buttons"]), got["descMeta"]["buttons"]
    assert "Staging" not in got["descMeta"]["buttons"] and "Production" not in got["descMeta"]["buttons"]

    assert got["emptyMeta"] == {"radioGroups": 0, "checkboxGroups": 0, "textAreas": 1, "passwords": 0}
    assert got["secRenderMeta"] == {"radioGroups": 0, "checkboxGroups": 0, "textAreas": 0, "passwords": 1}
    assert got["secValueAfterType"] == "my-secret-token"
    assert got["secStorageWrites"] == [], f"secret draft leaked to sessionStorage: {got['secStorageWrites']}"
    assert got["multiSecStorageWrites"] == [], f"multi-question secret form leaked to sessionStorage: {got['multiSecStorageWrites']}"


@needs_node
def test_d12_frontend_model_toasts_notify_drawer_and_chat_tab_for_kind_question():
    """D12: notify/model askQuestions preserves isSecret, Toasts tags kind='question' as QUESTION (vs PERMISSION),
    NotifyDrawer opens 'Question from <name>' with driver_question_id, and ChatTab handles kind='question' alongside
    kind='permission'."""
    got = _run_fe_node(
        r"""
const model = loadModule(path.join(FRONTEND, "src", "entities", "notify", "model.ts"));
const toasts = loadModule(path.join(FRONTEND, "src", "entities", "notify", "Toasts.tsx"));
const notifyProviderPath = path.join(FRONTEND, "src", "entities", "notify", "NotifyProvider.tsx");
const qFormPath = path.join(FRONTEND, "src", "entities", "sessions", "QuestionForm.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const alertTitle = toasts.alertTitle || model.alertTitle;

const qAlert = {
  id: "ua_q1",
  kind: "question",
  session: "cx1",
  text: "API key?",
  data: {
    source: "driver",
    kind: "question",
    driver_question_id: "item_1",
    tool_use_id: "item_1",
    tool: null,
    questions: [{
      id: "tok",
      header: "Secret",
      question: "API key?",
      multiSelect: false,
      allowOther: true,
      isSecret: true,
      options: [],
    }],
  },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-16T10:00:00Z",
};
const parsed = model.readAlert(qAlert, (name) => name);
const askQs = model.askQuestions(parsed);

const session = { name: "cx1", session_id: "s1", kind: "sdk", driver: "codex", running: true, capabilities: { questions: true } };
const boardState = { board: { data: { sessions: { cx1: session } } }, refresh: async () => {} };
const drawerOverrides = {
  [notifyProviderPath]: {
    useNotify: () => ({
      alerts: [parsed], missed: [], messages: new Map(), drawer: { type: "alert", id: parsed.id },
      telegram: { data: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null } },
      refresh: async () => {}, refreshAlerts: async () => {}, refreshTelegram: async () => {},
      clearMissed: () => {}, markSeen: async () => {}, markAllSeen: async () => {},
      openDrawer: () => {}, closeDrawer: () => {}, drawerOpen: true, setDrawerOpen: () => {},
    }),
  },
  [qFormPath]: {
    QuestionForm: (props) => {
      captured.questionForms.push(props);
      return realReact.createElement("div", { "data-qform-id": props.questionId || props.id || props.toolUseId || "" });
    },
    QuestionContext: realReact.createContext({}),
  },
  [boardPath]: {
    useBoard: () => boardState,
    useOptionalBoard: () => boardState,
  },
};
const drawerMod = loadModule(path.join(FRONTEND, "src", "entities", "notify", "NotifyDrawer.tsx"), drawerOverrides);
const NotifyDrawer = drawerMod.NotifyDrawer || drawerMod.default;
clearHooks();
resetCaptured();
const drawerHtml = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(NotifyDrawer)
);

const qFormIds = captured.questionForms.map((p) => p.id);
const chatSrc = fs.readFileSync(path.join(FRONTEND, "src", "entities", "sessions", "ChatTab.tsx"), "utf8");
const { useChatQuestions } = loadModule(
  path.join(FRONTEND, "src", "entities", "sessions", "chat", "useChatQuestions.tsx"), drawerOverrides
);
clearHooks();
const renderChat = () => {
  resetHooks();
  const chat = useChatQuestions(session, [], async () => {}, async () => {});
  flushEffects();
  return chat;
};
renderChat().onQuestionEvent({
  type: "question", kind: "permission", id: "perm_1",
  questions: [{ question: "Allow?", options: [{ label: "Allow" }], allowOther: false }],
});
const chat = renderChat();
const chatCards = realReact.Children.toArray(chat.cards().props.children);
const chatTypesSrc = fs.readFileSync(path.join(FRONTEND, "src", "entities", "sessions", "chat.ts"), "utf8");

// LiveBubble forwards kind='question' and question_closed events through its callback prop
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");
const forwarded = [];
const { LiveBubble } = loadModule(liveBubblePath);
clearHooks();
resetCaptured();
ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(LiveBubble, {
    name: "cx1", sessions: new Set(["cx1"]), conversation: "s1", enabled: true, items: [],
    onQuestionEvent: (ev) => forwarded.push(ev),
  })
);
flushEffects();
if (captured.eventSources[0]) {
  captured.eventSources[0].emitMessage({ type: "question", id: "item_1", kind: "question", questions: [] });
  captured.eventSources[0].emitMessage({ type: "question_closed", id: "item_1", reason: "answered", answer: "Staging" });
}

console.log(JSON.stringify({
  askQs,
  title: alertTitle(parsed),
  drawerHtml,
  qFormIds,
  forwarded: forwarded.map((e) => [e.type, e.id, e.kind || null, e.reason || null]),
  chatUsesQuestions: chatSrc.includes("useChatQuestions"),
  chatCards: chatCards.map(card => [card.props.id, card.props.questions[0].isSecret]),
  chatNoEventSource: !/new\s+EventSource\b/.test(chatSrc),
  chatTypesHasIsSecret: chatTypesSrc.includes("isSecret"),
}));
"""
    )
    assert got["askQs"] == [
        {"header": "Secret", "question": "API key?", "multiSelect": False, "allowOther": True, "isSecret": True, "options": []}
    ] or (
        len(got["askQs"]) == 1
        and got["askQs"][0].get("isSecret") is True
        and got["askQs"][0].get("allowOther") is True
        and got["askQs"][0].get("options") == []
    ), got["askQs"]
    assert got["title"] == "QUESTION", got["title"]
    assert "Question from cx1" in got["drawerHtml"]
    assert "Permission for cx1" not in got["drawerHtml"], got["drawerHtml"]
    assert got["qFormIds"] == ["item_1"], got["drawerHtml"]
    assert got["forwarded"] == [["question", "item_1", "question", None], ["question_closed", "item_1", None, "answered"]], got["forwarded"]
    assert got["chatUsesQuestions"] is True
    assert sorted(got["chatCards"]) == [["item_1", True], ["perm_1", None]]
    assert got["chatNoEventSource"] is True
    assert got["chatTypesHasIsSecret"] is True


# ---- D13: Documentation


def test_d13_docs_document_tool_output_and_codex_questions():
    """D13: docs/behaviour.md, docs/drivers.md, docs/api.md, and docs/design.md document tool_output / tool_output_end,
    Codex questions: yes, item/tool/requestUserInput, and serverRequest/resolved."""
    behaviour = (REPO / "docs" / "behaviour.md").read_text(encoding="utf-8")
    drivers = (REPO / "docs" / "drivers.md").read_text(encoding="utf-8")
    api = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
    design = (REPO / "docs" / "design.md").read_text(encoding="utf-8")
    combined = "\n".join((behaviour, drivers, api, design))

    assert "tool_output" in api and "tool_output_end" in api
    assert "tool_output" in design
    assert "item/tool/requestUserInput" in combined
    assert "serverRequest/resolved" in combined
    assert re.search(r"questions.*yes", drivers, re.I)


def test_d3_stalled_sse_client_retains_bounded_tool_output(tmp_path, monkeypatch):
    """D3: A stalled SSE client cannot retain the command's full output history."""
    from flotilla.api.sdk import get_live

    async def scenario():
        server, _, _ = make_starred_app(tmp_path, monkeypatch)
        _, sid = add_session(server, tmp_path, "codex1", driver="codex")
        runner = RunnerLink(server, sid)
        runner.connected = True
        server.runners[sid] = runner
        stream = (await get_live("codex1")).body_iterator
        try:
            assert json.loads((await anext(stream)).removeprefix("data: "))["type"] == "status"
            sent_chunks = 1024
            padding = "x" * (TOOL_OUTPUT_MAX_CHARS - 4)
            for sequence in range(sent_chunks):
                newest = f"{sequence:04}" + padding
                runner.take_tool_output({"id": "cmd_1", "text": newest})

            pending_chars = 0
            for queue in server.live.get(sid, ()):
                while not queue.empty():
                    event = queue.get_nowait()
                    if event["type"] == "tool_output":
                        pending_chars += len(event["text"])

            replay = (await get_live("codex1")).body_iterator
            try:
                async with asyncio.timeout(2):
                    async for line in replay:
                        snapshot = json.loads(line.removeprefix("data: "))
                        if snapshot["type"] == "tool_output":
                            break
            finally:
                await replay.aclose()
            assert (snapshot["id"], snapshot["text"], snapshot["replace"], snapshot["truncated"]) == ("cmd_1", newest, True, True)
            assert pending_chars < sent_chunks * TOOL_OUTPUT_MAX_CHARS // 2, (
                f"stalled SSE client retained {pending_chars:,} output characters"
            )
        finally:
            await stream.aclose()
            runner.stop()

    asyncio.run(scenario())


@needs_screen
@pytest.mark.parametrize("use_other", [False, True], ids=["free-text", "other"])
def test_d11_telegram_forwards_absolute_path_as_question_reply(tg, monkeypatch, use_other):
    """D11: Forward slash-prefixed text verbatim from either driver-question reply path."""
    monkeypatch.setenv("CODEX_HOME", str(tg.user_home / ".codex"))
    install_codex_fake(tg)
    start_tg(tg)
    link(tg)
    _, sid = sdk_new(tg, "--driver", "codex")
    tid = codex_id(tg, sid)
    params = _spec_env_question("target_dir", is_other=use_other)
    params["questions"] = [
        {
            "id": "directory",
            "question": "Which directory?",
            "isOther": use_other,
            "options": [{"label": "Current directory"}] if use_other else [],
        }
    ]
    _request_input(tg, tid, 29, params)
    [card] = wait_sent(tg.telegram, lambda text: "Which directory?" in text)
    reply_to = delivered_id(tg.telegram, lambda text: "Which directory?" in text)
    saved_card(tg, reply_to)
    if use_other:
        after = len(tg.telegram.delivered)
        tg.telegram.press(CHAT, reply_to, dict(buttons(card))["Other"])
        assert wait_for(
            lambda: any(params.get("text", "").startswith("Your answer to: ") for params, _ in tg.telegram.delivered[after:]), TG_WAIT, 0.03
        )
        reply_to = delivered_id(tg.telegram, lambda text: text.startswith("Your answer to: "), after=after)
        saved_card(tg, reply_to)

    sent_before_reply = len(tg.telegram.sent(CHAT))
    tg.telegram.message(CHAT, "/tmp/build", reply_to=reply_to)
    wait_for(
        lambda: client_replies(tg, 29) or any("/help" in call["params"]["text"] for call in tg.telegram.sent(CHAT)[sent_before_reply:]),
        TG_WAIT,
        0.03,
    )
    assert client_replies(tg, 29) == [{"id": 29, "result": {"answers": {"directory": {"answers": ["/tmp/build"]}}}}]


def test_d8_codex_answers_preserve_distinct_opaque_question_ids(tmp_path, monkeypatch):
    """D7, D8: Keep distinct Codex question IDs and send each answer keyed by the original ID."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    config = env.config()

    async def scenario():
        driver = CodexDriver(lambda _event: None)
        async with running_driver(driver, config):
            tid = codex_id(env, config.session_id)
            await driver.send("Select targets [hold] [quiet]", [])
            assert await _wait_async(lambda: driver.turn is not None and driver.turn.id)
            params = _spec_env_question("targets")
            params["questions"] = [{"id": "target", "question": "Primary target?"}, {"id": " target ", "question": "Secondary target?"}]
            _request_input(env, tid, 29, params)
            assert await _wait_async(driver.open_questions)
            await driver.answer("targets", {"Primary target?": "build", "Secondary target?": "docs"})
            reply = await _wait_async(lambda: client_replies(env, 29))
            assert reply == [{"id": 29, "result": {"answers": {"target": {"answers": ["build"]}, " target ": {"answers": ["docs"]}}}}]

    asyncio.run(scenario())


def test_d9_resolving_repeated_codex_request_closes_its_only_question(tmp_path, monkeypatch):
    """D7, D9: Repeating a pending wire request does not create another question."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    config = env.config()
    events = []

    async def scenario():
        driver = CodexDriver(events.append)
        async with running_driver(driver, config):
            tid = codex_id(env, config.session_id)
            await driver.send("Select an environment [hold] [quiet]", [])
            assert await _wait_async(lambda: driver.turn is not None and driver.turn.id)
            request = {"op": "server_request", "id": 29, "method": "item/tool/requestUserInput", "params": _spec_env_question("ask")}
            codex_op(env, tid, request)
            assert await _wait_async(driver.open_questions)
            codex_op(env, tid, request)
            _resolve_request(env, tid, 29)
            assert await _wait_async(lambda: any(e["type"] == "question_closed" for e in events))
            assert [q["id"] for q in driver.open_questions()] == []
            assert [e["id"] for e in events if e["type"] == "question"] == ["ask"]
            assert [e for e in events if e["type"] == "question_closed"] == [
                {"type": "question_closed", "id": "ask", "reason": "cancelled"}
            ]
            assert client_replies(env, 29) == []

    asyncio.run(scenario())


@needs_node
def test_d5_live_tool_output_truncates_at_unicode_character_boundary():
    """D5: Render a Unicode replay intact and retain the exact character tail after a delta."""
    got = _run_fe_node(
        r"""
const { LiveBubble } = loadModule(path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx"));
const render = () => {
  resetHooks();
  const html = ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(LiveBubble, {
      name: "codex1",
      conversation: "conv-1",
      active: true,
      running: true,
      enabled: true,
      live: true,
      items: [],
      thinking: "off",
    })
  );
  flushEffects();
  return {
    text: html.match(/<pre[^>]*>([\s\S]*?)<\/pre>/)?.[1],
    truncated: html.includes("… earlier output truncated"),
  };
};

clearHooks();
resetCaptured();
render();
const es = captured.eventSources[0];
es.emitMessage({
  type: "tool_output", id: "cmd_1", text: "😀".repeat(16_384) + "a",
  replace: true, truncated: false,
});
advanceTimers(200);
const replay = render();
es.emitMessage({ type: "tool_output", id: "cmd_1", text: "🚀".repeat(16_384) });
advanceTimers(200);
console.log(JSON.stringify({ replay, appended: render() }));
"""
    )
    assert got["replay"]["truncated"] is False
    assert got["replay"]["text"] == "😀" * 16_384 + "a"
    assert got["appended"]["truncated"] is True
    assert got["appended"]["text"] == "😀" * 16_383 + "a" + "🚀" * 16_384
