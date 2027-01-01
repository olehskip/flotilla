"""Tests for specs/live-stream-replay.md (D1-D8): live text/thinking stream replay and reconnect deduplication."""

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
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import post, start
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import emit, fake_op, sdk, sdk_new, stream_event  # noqa: F401
from test_agy_errors import _mount_old_runner
from test_codex_cmd_output_questions import _CaptureWriter, _StubDriver, _wait_async
from test_live_link_connect import make_config, socket_of
from test_r4_serve import Live
from test_sessions_table import TS_DIR
from test_starred import add_session, make_starred_app

from flotilla.api import sdk as api_sdk
from flotilla.drivers.base import SessionConfig
from flotilla.runner import Runner
from flotilla.sdk import (
    LIVE_BLOCK_MAX_CHARS,
    MAX_LIVE_BLOCKS,
    RunnerLink,
    append_live_block,
)
from flotilla.server import Server

FRONTEND = REPO / "frontend"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _strip_at(ev: dict) -> dict:
    if "at" in ev:
        assert isinstance(ev["at"], float), ev
    return {k: v for k, v in ev.items() if k != "at"}


def _drain_queue(queue: asyncio.Queue) -> list[dict]:
    out: list[dict] = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


async def _wait_sync(writer: asyncio.StreamWriter, sse_q: asyncio.Queue, token: str) -> list[dict]:
    """Send an invalid-block delta fence through RunnerLink and drain sse_q up to it."""
    writer.write((json.dumps({"type": "delta", "block": "other", "index": 0, "text": token}) + "\n").encode())
    await writer.drain()
    seen: list[dict] = []
    end = time.monotonic() + 5.0
    while time.monotonic() < end:
        remaining = max(0.05, end - time.monotonic())
        ev = await asyncio.wait_for(sse_q.get(), timeout=remaining)
        if ev.get("type") == "delta" and ev.get("block") == "other" and ev.get("text") == token:
            return seen
        seen.append(ev)
    raise AssertionError(f"did not receive sync fence {token!r}; saw {seen!r}")


# ---- D1: Buffer helper and constants (flotilla/sdk.py)


def test_d1_constants_and_append_live_block():
    """D1: LIVE_BLOCK_MAX_CHARS=65_536, MAX_LIVE_BLOCKS=8, and append_live_block keeps exact trailing chars and
    sets truncated iff characters were dropped (sticky)."""
    assert LIVE_BLOCK_MAX_CHARS == 65_536
    assert MAX_LIVE_BLOCKS == 8

    entry = {"block": "text", "index": 0, "text": "", "truncated": False}
    assert append_live_block(entry, "hello") is None
    assert entry["text"] == "hello"
    assert entry["truncated"] is False

    # Filling to exact LIVE_BLOCK_MAX_CHARS does not truncate
    fill = "a" * (LIVE_BLOCK_MAX_CHARS - len("hello"))
    assert append_live_block(entry, fill) is None
    assert len(entry["text"]) == LIVE_BLOCK_MAX_CHARS
    assert entry["text"] == "hello" + fill
    assert entry["truncated"] is False

    # One more char drops the leading 'h' and sets truncated=True
    assert append_live_block(entry, "Z") is None
    assert len(entry["text"]) == LIVE_BLOCK_MAX_CHARS
    assert entry["text"] == "ello" + fill + "Z"
    assert entry["truncated"] is True

    # Sticky truncated flag: never resets True back to False on short append
    sticky = {"block": "text", "index": 0, "text": "abc", "truncated": True}
    assert append_live_block(sticky, "def") is None
    assert sticky["text"] == "abcdef"
    assert sticky["truncated"] is True

    # Single oversized chunk on a fresh entry keeps exact trailing LIVE_BLOCK_MAX_CHARS
    fresh = {"block": "text", "index": 0, "text": "", "truncated": False}
    assert append_live_block(fresh, "X" * 500 + "Y" * LIVE_BLOCK_MAX_CHARS) is None
    assert fresh["text"] == "Y" * LIVE_BLOCK_MAX_CHARS
    assert fresh["truncated"] is True


# ---- D2: Runner live-block buffering and subscribe replay (flotilla/runner.py)


def test_d2_runner_buffers_valid_deltas_preserves_order_and_ignores_invalid(tmp_path):
    """D2: Runner subscribe returns live_blocks=[], buffers valid text/thinking deltas in first-seen insertion
    order, and ignores invalid/empty deltas in the buffer while still broadcasting them."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        runner = Runner(
            cfg,
            _StubDriver,
            SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"),
        )
        runner.ready.set()
        w = _CaptureWriter()
        init_sub = await runner.answer({"op": "subscribe"}, w)
        assert "live_blocks" in init_sub
        assert init_sub["live_blocks"] == []

        # Valid multi-block sequence in first-seen insertion order
        runner.take({"type": "delta", "block": "thinking", "index": 0, "text": "plan "})
        runner.take({"type": "delta", "block": "thinking", "index": 0, "text": "done"})
        runner.take({"type": "delta", "block": "text", "index": 1, "text": "1. a\n"})
        runner.take({"type": "delta", "block": "text", "index": 1, "text": "2. b"})

        sub = await runner.answer({"op": "subscribe"}, _CaptureWriter())
        expected = [
            {"block": "thinking", "index": 0, "text": "plan done", "truncated": False},
            {"block": "text", "index": 1, "text": "1. a\n2. b", "truncated": False},
        ]
        assert sub["live_blocks"] == expected

        # Invalid or empty deltas do not modify _live_blocks but are still broadcast as before
        w.chunks.clear()
        invalid_deltas = [
            {"type": "delta", "block": "text", "index": 1, "text": ""},
            {"type": "delta", "block": "text", "index": 2, "text": ""},
            {"type": "delta", "block": "other", "index": 3, "text": "bad block"},
            {"type": "delta", "block": "text", "index": True, "text": "bool true"},
            {"type": "delta", "block": "text", "index": False, "text": "bool false"},
            {"type": "delta", "block": "text", "text": "missing index"},
            {"type": "delta", "block": "text", "index": "4", "text": "str index"},
            {"type": "delta", "block": "text", "index": 5, "text": None},
        ]
        for ev in invalid_deltas:
            runner.take(ev)

        sub_after = await runner.answer({"op": "subscribe"}, _CaptureWriter())
        assert sub_after["live_blocks"] == expected
        broadcasted = [c for c in w.chunks if c.get("type") == "delta"]
        assert len(broadcasted) == len(invalid_deltas), broadcasted

    asyncio.run(scenario())


def test_d2_runner_tail_truncates_and_evicts_oldest_past_max_blocks(tmp_path):
    """D2: Runner tail-truncates blocks past LIVE_BLOCK_MAX_CHARS with truncated=True and evicts the oldest entry
    when a 9th distinct (block, index) arrives."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        runner = Runner(
            cfg,
            _StubDriver,
            SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"),
        )
        runner.ready.set()

        # Exceed LIVE_BLOCK_MAX_CHARS
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "H" * 100 + "T" * LIVE_BLOCK_MAX_CHARS})
        sub = await runner.answer({"op": "subscribe"}, _CaptureWriter())
        assert sub["live_blocks"] == [
            {"block": "text", "index": 0, "text": "T" * LIVE_BLOCK_MAX_CHARS, "truncated": True}
        ]

        # Clear and fill 9 distinct (block, index) entries -> oldest evicted, 8 retained in order
        runner.take({"type": "block_end"})
        keys = [
            ("thinking", 0),
            ("text", 1),
            ("thinking", 2),
            ("text", 3),
            ("thinking", 4),
            ("text", 5),
            ("thinking", 6),
            ("text", 7),
            ("text", 8),
        ]
        for block, idx in keys:
            runner.take({"type": "delta", "block": block, "index": idx, "text": f"{block}-{idx}"})

        sub_evict = await runner.answer({"op": "subscribe"}, _CaptureWriter())
        assert len(sub_evict["live_blocks"]) == MAX_LIVE_BLOCKS
        assert [(e["block"], e["index"], e["text"]) for e in sub_evict["live_blocks"]] == [
            (block, idx, f"{block}-{idx}") for block, idx in keys[1:]
        ]

    asyncio.run(scenario())


def test_d2_runner_clears_and_preserves_live_blocks_on_lifecycle_events(tmp_path):
    """D2: Runner keeps _live_blocks across mid-turn status(busy=True) and subagent messages, and clears it on
    block_end, status(busy=False) (even when already idle), status(busy=True) from False, main-thread
    assistant/thinking messages, and error(ended=True)."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    async def scenario():
        runner = Runner(
            cfg,
            _StubDriver,
            SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"),
        )
        runner.ready.set()

        async def blocks():
            return (await runner.answer({"op": "subscribe"}, _CaptureWriter()))["live_blocks"]

        # Start busy turn and buffer a block
        runner.take({"type": "status", "busy": True, "phase": "model"})
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "in progress"})
        assert len(await blocks()) == 1

        # Mid-turn status(busy=True) while already busy leaves _live_blocks intact
        for phase in ("preparing", "model", "typing"):
            runner.take({"type": "status", "busy": True, "phase": phase})
            assert await blocks() == [{"block": "text", "index": 0, "text": "in progress", "truncated": False}]

        # Subagent assistant/thinking messages leave _live_blocks intact
        runner.take({"type": "message", "message": {"kind": "assistant", "text": "sub reply", "agent": "sub1"}})
        runner.take({"type": "message", "message": {"kind": "thinking", "text": "sub thought", "agent": "sub1"}})
        assert await blocks() == [{"block": "text", "index": 0, "text": "in progress", "truncated": False}]

        # 1. block_end clears
        runner.take({"type": "block_end"})
        assert await blocks() == []

        # 2. status(busy=False) clears while busy
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "turn1"})
        assert len(await blocks()) == 1
        runner.take({"type": "status", "busy": False, "phase": "idle"})
        assert await blocks() == []

        # 3. status(busy=False) clears even when already idle
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "stray-idle"})
        assert len(await blocks()) == 1
        runner.take({"type": "status", "busy": False, "phase": "idle"})
        assert await blocks() == []

        # 4. status(busy=True) transitioning from False -> True clears
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "stale-before-turn"})
        assert len(await blocks()) == 1
        runner.take({"type": "status", "busy": True, "phase": "model"})
        assert await blocks() == []

        # 5. main-thread assistant message clears
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "finalizing"})
        assert len(await blocks()) == 1
        runner.take({"type": "message", "message": {"kind": "assistant", "text": "finalizing", "agent": None}})
        assert await blocks() == []

        # 6. main-thread thinking message clears
        runner.take({"type": "delta", "block": "thinking", "index": 0, "text": "reasoning"})
        assert len(await blocks()) == 1
        runner.take({"type": "message", "message": {"kind": "thinking", "text": "reasoning", "agent": None}})
        assert await blocks() == []

        # 7. error(ended=True) clears
        runner.take({"type": "delta", "block": "text", "index": 0, "text": "before crash"})
        assert len(await blocks()) == 1
        runner.take({"type": "error", "text": "boom", "ended": True})
        assert await blocks() == []

    asyncio.run(scenario())


# ---- D3: RunnerLink buffering, clearing, disconnect, and reconnect subscribe replay (flotilla/sdk.py)


def test_d3_runner_link_initializes_backward_compat_buffers_truncates_and_evicts(tmp_path):
    """D3: RunnerLink initializes live_blocks={}, tolerates subscribe omitting live_blocks, buffers valid incremental
    deltas (tail-capped at 65_536, max 8 with oldest eviction) while publishing them to server.live unmodified."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    _, sid = add_session(server, tmp_path, "s1", running=True)

    async def scenario():
        sock = socket_of(cfg, sid)
        sock.parent.mkdir(parents=True, exist_ok=True)
        writers: list[asyncio.StreamWriter] = []
        subscribed = asyncio.Event()

        srv_stop = asyncio.Event()

        async def handle(reader, writer):
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    req = json.loads(line)
                    if req.get("op") == "subscribe":
                        writers.append(writer)
                        # Intentionally omit "live_blocks" (older runner before Reload)
                        reply = {
                            "type": "reply",
                            "op": "subscribe",
                            "ok": True,
                            "busy": True,
                            "phase": "model",
                            "questions": [],
                            "rate_limits": [],
                            "background_tasks": [],
                            "last_error": None,
                        }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        subscribed.set()
                        await srv_stop.wait()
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
        link = RunnerLink(server, sid)
        try:
            assert link.live_blocks == {}
            await asyncio.wait_for(subscribed.wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected)
            assert link.live_blocks == {}
            _drain_queue(sse_q)

            w = writers[0]
            # Valid deltas accumulate in insertion order and publish unmodified (no replace key)
            w.write((json.dumps({"type": "delta", "block": "thinking", "index": 0, "text": "step 1 "}) + "\n").encode())
            w.write((json.dumps({"type": "delta", "block": "thinking", "index": 0, "text": "step 2"}) + "\n").encode())
            w.write((json.dumps({"type": "delta", "block": "text", "index": 1, "text": "answer"}) + "\n").encode())
            published = await _wait_sync(w, sse_q, "sync-1")

            assert list(link.live_blocks.items()) == [
                (("thinking", 0), {"block": "thinking", "index": 0, "text": "step 1 step 2", "truncated": False}),
                (("text", 1), {"block": "text", "index": 1, "text": "answer", "truncated": False}),
            ]
            pub_deltas = [e for e in published if e.get("type") == "delta"]
            assert [(e["block"], e["index"], e["text"], "replace" in e) for e in pub_deltas] == [
                ("thinking", 0, "step 1 ", False),
                ("thinking", 0, "step 2", False),
                ("text", 1, "answer", False),
            ]

            # Invalid/empty deltas do not modify link.live_blocks
            for bad in (
                {"type": "delta", "block": "text", "index": 1, "text": ""},
                {"type": "delta", "block": "other", "index": 2, "text": "ignored"},
                {"type": "delta", "block": "text", "index": True, "text": "bool"},
                {"type": "delta", "block": "text", "text": "no-index"},
            ):
                w.write((json.dumps(bad) + "\n").encode())
            await _wait_sync(w, sse_q, "sync-2")
            assert list(link.live_blocks.keys()) == [("thinking", 0), ("text", 1)]

            # Tail truncation at LIVE_BLOCK_MAX_CHARS
            w.write((json.dumps({"type": "delta", "block": "text", "index": 1, "text": "A" * 200 + "B" * LIVE_BLOCK_MAX_CHARS}) + "\n").encode())
            await _wait_sync(w, sse_q, "sync-3")
            assert link.live_blocks[("text", 1)] == {
                "block": "text",
                "index": 1,
                "text": "B" * LIVE_BLOCK_MAX_CHARS,
                "truncated": True,
            }

            # Eviction past MAX_LIVE_BLOCKS (8) evicts oldest
            w.write((json.dumps({"type": "block_end"}) + "\n").encode())
            for i in range(MAX_LIVE_BLOCKS + 1):
                w.write((json.dumps({"type": "delta", "block": "text", "index": i, "text": f"blk-{i}"}) + "\n").encode())
            await _wait_sync(w, sse_q, "sync-4")
            assert list(link.live_blocks.keys()) == [("text", i) for i in range(1, MAX_LIVE_BLOCKS + 1)]
        finally:
            srv_stop.set()
            link.stop()
            server.live.pop(sid, None)
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_d3_runner_link_preserves_and_clears_on_lifecycle_events_and_disconnect(tmp_path):
    """D3: RunnerLink preserves live_blocks on mid-turn status(busy=True) and subagent messages; clears on block_end,
    status(busy=False) (with block_end iff already idle), status(busy=True) from False, main-thread assistant/thinking
    messages, error(ended=True) (publishing block_end), and socket disconnect (publishing block_end iff already idle)."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    _, sid = add_session(server, tmp_path, "s2", running=True)

    async def scenario():
        sock = socket_of(cfg, sid)
        sock.parent.mkdir(parents=True, exist_ok=True)
        conn_num = [0]
        writers: list[asyncio.StreamWriter] = []
        sub_events = [asyncio.Event(), asyncio.Event()]
        srv_stop = asyncio.Event()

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
                            "busy": True,
                            "phase": "model",
                            "questions": [],
                            "rate_limits": [],
                            "background_tasks": [],
                            "last_error": None,
                        }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        if idx < len(sub_events):
                            sub_events[idx].set()
                        await srv_stop.wait()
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
        link = RunnerLink(server, sid)
        try:
            await asyncio.wait_for(sub_events[0].wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected and link.busy)
            w0 = writers[0]
            _drain_queue(sse_q)

            # Mid-turn status(busy=True) and subagent message leave live_blocks intact
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "keep"}) + "\n").encode())
            for phase in ("preparing", "model", "typing"):
                w0.write((json.dumps({"type": "status", "busy": True, "phase": phase}) + "\n").encode())
            w0.write((json.dumps({"type": "message", "message": {"kind": "assistant", "text": "sub", "agent": "sub1"}}) + "\n").encode())
            w0.write((json.dumps({"type": "message", "message": {"kind": "thinking", "text": "sub", "agent": "sub1"}}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-1")
            assert link.live_blocks == {("text", 0): {"block": "text", "index": 0, "text": "keep", "truncated": False}}

            # 1. block_end clears
            w0.write((json.dumps({"type": "block_end"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-2")
            assert link.live_blocks == {}

            # 2. status(busy=False) when transitioning True -> False clears without redundant block_end
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "busy-to-idle"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-3")
            w0.write((json.dumps({"type": "status", "busy": False, "phase": "idle"}) + "\n").encode())
            evs_idle_trans = await _wait_sync(w0, sse_q, "lc-4")
            assert link.live_blocks == {} and link.busy is False
            assert any(e.get("type") == "status" and e.get("busy") is False for e in evs_idle_trans), evs_idle_trans
            assert not any(e.get("type") == "block_end" for e in evs_idle_trans), evs_idle_trans

            # 3. status(busy=False) when ALREADY False and live_blocks non-empty clears and publishes block_end
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "idle-stray"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-5")
            assert link.busy is False and len(link.live_blocks) == 1
            w0.write((json.dumps({"type": "status", "busy": False, "phase": "idle"}) + "\n").encode())
            evs_idle_again = await _wait_sync(w0, sse_q, "lc-6")
            assert link.live_blocks == {}
            assert any(_strip_at(e) == {"type": "block_end"} for e in evs_idle_again), evs_idle_again

            # 4. status(busy=True) transitioning False -> True clears
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "pre-turn"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-7")
            w0.write((json.dumps({"type": "status", "busy": True, "phase": "model"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-8")
            assert link.busy is True and link.live_blocks == {}

            # 5. main-thread assistant and thinking messages clear
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "asst"}) + "\n").encode())
            w0.write((json.dumps({"type": "message", "message": {"kind": "assistant", "text": "asst", "agent": None}}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-9")
            assert link.live_blocks == {}

            w0.write((json.dumps({"type": "delta", "block": "thinking", "index": 0, "text": "thk"}) + "\n").encode())
            w0.write((json.dumps({"type": "message", "message": {"kind": "thinking", "text": "thk", "agent": None}}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-10")
            assert link.live_blocks == {}

            # 6. error(ended=True) clears and publishes block_end when non-empty
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "pre-err"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-11")
            w0.write((json.dumps({"type": "error", "text": "crashed", "ended": True}) + "\n").encode())
            evs_err = await _wait_sync(w0, sse_q, "lc-12")
            assert link.live_blocks == {}
            assert any(_strip_at(e) == {"type": "block_end"} for e in evs_err), evs_err

            # 7. Disconnect while busy=False and live_blocks non-empty clears and publishes block_end
            w0.write((json.dumps({"type": "status", "busy": False, "phase": "idle"}) + "\n").encode())
            w0.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "disc-idle"}) + "\n").encode())
            await _wait_sync(w0, sse_q, "lc-13")
            assert link.busy is False and len(link.live_blocks) == 1
            _drain_queue(sse_q)
            w0.close()
            assert await _wait_async(lambda: link.live_blocks == {} and not link.connected)
            evs_disc_idle = _drain_queue(sse_q)
            assert any(_strip_at(e) == {"type": "block_end"} for e in evs_disc_idle), evs_disc_idle

            # 8. Reconnect (busy=True), buffer a block, then disconnect while busy=True -> clears, publishes status(busy=False) without redundant block_end
            link.wake()
            await asyncio.wait_for(sub_events[1].wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected and link.busy)
            w1 = writers[1]
            w1.write((json.dumps({"type": "delta", "block": "text", "index": 0, "text": "disc-busy"}) + "\n").encode())
            await _wait_sync(w1, sse_q, "lc-14")
            assert link.busy is True and len(link.live_blocks) == 1
            _drain_queue(sse_q)
            w1.close()
            assert await _wait_async(lambda: link.live_blocks == {} and not link.connected and not link.busy)
            evs_disc_busy = _drain_queue(sse_q)
            assert any(e.get("type") == "status" and e.get("busy") is False for e in evs_disc_busy), evs_disc_busy
            assert not any(e.get("type") == "block_end" for e in evs_disc_busy), evs_disc_busy
        finally:
            srv_stop.set()
            link.stop()
            server.live.pop(sid, None)
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_d3_runner_link_reconnect_subscribe_resets_validates_and_replays_after_status(tmp_path):
    """D3: On reconnect subscribe containing live_blocks, RunnerLink resets live_blocks, validates entries (honoring
    truncated, LIVE_BLOCK_MAX_CHARS, MAX_LIVE_BLOCKS), and publishes delta(replace=True) after status."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    _, sid = add_session(server, tmp_path, "s3", running=True)

    async def scenario():
        sock = socket_of(cfg, sid)
        sock.parent.mkdir(parents=True, exist_ok=True)
        conn_num = [0]
        writers: list[asyncio.StreamWriter] = []
        sub_events = [asyncio.Event(), asyncio.Event(), asyncio.Event()]
        srv_stop = asyncio.Event()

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
                        if idx == 0:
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
                                "live_blocks": [],
                            }
                        elif idx == 1:
                            reply = {
                                "type": "reply",
                                "op": "subscribe",
                                "ok": True,
                                "busy": True,
                                "phase": "typing",
                                "questions": [],
                                "rate_limits": [],
                                "background_tasks": [],
                                "last_error": None,
                                "live_blocks": [
                                    {"block": "other", "index": 99, "text": "invalid", "truncated": False},
                                    {"block": "text", "index": True, "text": "bool-idx", "truncated": False},
                                    {"block": "text", "index": 0, "text": "", "truncated": False},
                                    {"block": "thinking", "index": 0, "text": "thought", "truncated": True},
                                    {
                                        "block": "text",
                                        "index": 1,
                                        "text": "X" * 100 + "Y" * LIVE_BLOCK_MAX_CHARS,
                                        "truncated": False,
                                    },
                                ],
                            }
                        else:
                            # 10 valid blocks -> capped to MAX_LIVE_BLOCKS (8) and resets prior entries
                            reply = {
                                "type": "reply",
                                "op": "subscribe",
                                "ok": True,
                                "busy": True,
                                "phase": "typing",
                                "questions": [],
                                "rate_limits": [],
                                "background_tasks": [],
                                "last_error": None,
                                "live_blocks": [
                                    {"block": "text", "index": i, "text": f"v{i}", "truncated": False}
                                    for i in range(MAX_LIVE_BLOCKS + 2)
                                ],
                            }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        if idx < len(sub_events):
                            sub_events[idx].set()
                        await srv_stop.wait()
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
        link = RunnerLink(server, sid)
        try:
            await asyncio.wait_for(sub_events[0].wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected)
            # Disconnect and reconnect with subscribe["live_blocks"]
            _drain_queue(sse_q)
            writers[0].close()
            assert await _wait_async(lambda: not link.connected)
            _drain_queue(sse_q)

            link.wake()
            await asyncio.wait_for(sub_events[1].wait(), timeout=5.0)
            assert await _wait_async(lambda: len(link.live_blocks) == 2)
            assert list(link.live_blocks.items()) == [
                (("thinking", 0), {"block": "thinking", "index": 0, "text": "thought", "truncated": True}),
                (("text", 1), {"block": "text", "index": 1, "text": "Y" * LIVE_BLOCK_MAX_CHARS, "truncated": True}),
            ]

            # Wait until replayed deltas are published and verify status precedes delta(replace=True)
            assert await _wait_async(lambda: sse_q.qsize() >= 3)
            repub = _drain_queue(sse_q)
            status_idx = next(i for i, e in enumerate(repub) if e.get("type") == "status" and e.get("busy") is True)
            delta_indices = [i for i, e in enumerate(repub) if e.get("type") == "delta"]
            assert len(delta_indices) == 2 and all(i > status_idx for i in delta_indices), repub
            assert [_strip_at(repub[i]) for i in delta_indices] == [
                {"type": "delta", "block": "thinking", "index": 0, "text": "thought", "truncated": True, "replace": True},
                {
                    "type": "delta",
                    "block": "text",
                    "index": 1,
                    "text": "Y" * LIVE_BLOCK_MAX_CHARS,
                    "truncated": True,
                    "replace": True,
                },
            ]

            # Reconnect again with > MAX_LIVE_BLOCKS entries -> resets old blocks and enforces MAX_LIVE_BLOCKS cap
            writers[1].close()
            assert await _wait_async(lambda: not link.connected)
            _drain_queue(sse_q)
            link.wake()
            await asyncio.wait_for(sub_events[2].wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected and len(link.live_blocks) == MAX_LIVE_BLOCKS)
            assert ("thinking", 0) not in link.live_blocks
            assert len(link.live_blocks) == MAX_LIVE_BLOCKS
        finally:
            srv_stop.set()
            link.stop()
            server.live.pop(sid, None)
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


# ---- D4: GET /api/sessions/{name}/live atomic snapshot replay (flotilla/api/sdk.py)


def test_d4_sse_live_handles_missing_and_stub_link_and_replays_atomically_in_order(tmp_path, monkeypatch):
    """D4: /live succeeds when link is None or lacks live_blocks; queues delta(replace=True) in insertion order
    after status/questions/background_tasks/tool_outputs atomically before adding queue to server.live; streams
    subsequent incremental deltas without replace; and replays zero deltas after clear."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    _, sid = add_session(server, tmp_path, "s4", running=True)

    async def read_asgi_sse(expected_count: int) -> tuple[int, list[dict]]:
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
            "path": "/api/sessions/s4/live",
            "raw_path": b"/api/sessions/s4/live",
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

    # 1. server.link(name) is None -> HTTP 200, initial status event
    server.runners.pop(sid, None)
    st_none, ev_none = asyncio.run(read_asgi_sse(1))
    assert st_none == 200
    assert ev_none[0]["type"] == "status"

    # 2. Stub link lacking live_blocks attribute -> HTTP 200, initial status event
    server.runners[sid] = SimpleNamespace(
        connected=True,
        busy=True,
        phase="typing",
        phase_detail=None,
        questions={},
        background_tasks=[],
        tool_outputs={},
    )
    st_stub, ev_stub = asyncio.run(read_asgi_sse(1))
    assert st_stub == 200
    assert ev_stub[0]["type"] == "status"

    # 3. Full ordering + atomicity (snapshot queued BEFORE server.live[sid].add(queue)) + live delta after
    async def check_order_and_atomicity():
        server.runners[sid] = SimpleNamespace(
            connected=True,
            busy=True,
            phase="typing",
            phase_detail=None,
            questions={"q1": {"type": "question", "id": "q1", "questions": []}},
            background_tasks=[{"task_id": "bg1", "status": "running"}],
            tool_outputs={"t1": {"id": "t1", "tool": "Bash", "input": None, "text": "out\n", "truncated": False}},
            live_blocks={
                ("thinking", 0): {"block": "thinking", "index": 0, "text": "plan", "truncated": False},
                ("text", 1): {"block": "text", "index": 1, "text": "hello ", "truncated": True},
            },
        )

        # Observe queue contents at the exact moment server.live[sid].add(queue) runs
        snapshot_at_add: list[list[dict]] = []

        class _InspectSet(set):
            def add(self, q):
                # Peek internal deque of asyncio.Queue without consuming
                snapshot_at_add.append(list(q._queue))
                super().add(q)

        server.live[sid] = _InspectSet()
        resp = await api_sdk.get_live("s4")
        stream = resp.body_iterator
        try:
            first = json.loads((await anext(stream)).removeprefix("data: "))
            assert first["type"] == "status"
            # At add(q) time, all snapshot events including both delta(replace=True) must already be queued
            assert len(snapshot_at_add) == 1
            queued_types = [e.get("type") for e in snapshot_at_add[0]]
            assert queued_types == ["status", "question", "background_tasks", "tool_output", "delta", "delta"], queued_types

            # Now publish a live incremental delta after subscribing
            for q in list(server.live[sid]):
                q.put_nowait({"type": "delta", "block": "text", "index": 1, "text": "world"})

            rest = [json.loads((await anext(stream)).removeprefix("data: ")) for _ in range(6)]
            all_events = [first, *rest]
            assert [e["type"] for e in all_events] == [
                "status",
                "question",
                "background_tasks",
                "tool_output",
                "delta",
                "delta",
                "delta",
            ]
            assert all_events[4] == {
                "type": "delta",
                "block": "thinking",
                "index": 0,
                "text": "plan",
                "truncated": False,
                "replace": True,
            }
            assert all_events[5] == {
                "type": "delta",
                "block": "text",
                "index": 1,
                "text": "hello ",
                "truncated": True,
                "replace": True,
            }
            assert all_events[6] == {"type": "delta", "block": "text", "index": 1, "text": "world"}
            assert "replace" not in all_events[6]
        finally:
            await stream.aclose()
            server.live.pop(sid, None)

        # 4. After block_end / idle clears live_blocks, a new /live subscriber gets zero delta events in snapshot
        server.runners[sid].live_blocks = {}
        server.runners[sid].questions = {}
        server.runners[sid].background_tasks = []
        server.runners[sid].tool_outputs = {}
        server.runners[sid].busy = False
        server.runners[sid].phase = "idle"
        snapshot_idle: list[list[dict]] = []

        class _InspectIdleSet(set):
            def add(self, q):
                snapshot_idle.append(list(q._queue))
                super().add(q)

        server.live[sid] = _InspectIdleSet()
        stream2 = (await api_sdk.get_live("s4")).body_iterator
        try:
            ev0 = json.loads((await anext(stream2)).removeprefix("data: "))
            assert ev0["type"] == "status" and ev0["busy"] is False
            assert len(snapshot_idle) == 1
            assert not any(e.get("type") == "delta" for e in snapshot_idle[0]), snapshot_idle[0]
        finally:
            await stream2.aclose()
            server.live.pop(sid, None)

    asyncio.run(check_order_and_atomicity())


# ---- D5: End-to-end live session replay across mid-stream open and serve restart


@needs_screen
def test_d5_e2e_mid_stream_open_and_serve_restart_replay_without_persisting(sdk):
    """D5: Mid-stream /live open replays full buffered thinking+text prefix with replace=True followed by incremental
    deltas and block_end; flotilla serve restart mid-stream recovers live_blocks from runner subscribe; post-idle
    /live replays zero deltas; neither flotilla.db nor transcript JSONL stores live deltas."""
    start(sdk)
    n, sid = sdk_new(sdk)

    early = Live(sdk, n)
    try:
        assert early.resp.status == 200
        assert wait_for(lambda: any(isinstance(d, dict) and d.get("type") == "status" for d in early.data()), 10, 0.05)

        assert post(sdk, f"/api/sessions/{n}/send", {"text": "list [hold]"})[0] == 200
        assert wait_for(
            lambda: any(
                isinstance(d, dict) and d.get("type") == "delta" and d.get("text") == "list [hold]"
                for d in early.data()
            ),
            15,
            0.05,
        ), early.data()

        prefix_list = "\n1. first\n2. second (a method).\n"
        emit(
            sdk,
            sid,
            stream_event(
                sid,
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": prefix_list}},
            ),
        )
        assert wait_for(
            lambda: any(
                isinstance(d, dict) and d.get("type") == "delta" and d.get("text") == prefix_list
                for d in early.data()
            ),
            10,
            0.05,
        ), early.data()
    finally:
        early.close()

    # 1. Mid-stream /live open replays buffered thinking(0) + text(1) with replace=True, then streams remainder
    expected_prefix_text = "ack: list [hold]" + prefix_list
    suffix_list = "3. third\n4. fourth"
    mid = Live(sdk, n)
    try:
        assert mid.resp.status == 200
        replayed = wait_for(
            lambda: [d for d in mid.data() if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True]
            if len([d for d in mid.data() if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True]) >= 2
            else None,
            10,
            0.05,
        )
        assert replayed is not None, mid.data()
        assert [(d["block"], d["index"], d["text"], d["truncated"], d["replace"]) for d in replayed[:2]] == [
            ("thinking", 0, "pondering it", False, True),
            ("text", 1, expected_prefix_text, False, True),
        ]

        emit(
            sdk,
            sid,
            stream_event(
                sid,
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": suffix_list}},
            ),
        )
        inc = wait_for(
            lambda: next(
                (
                    d
                    for d in mid.data()
                    if isinstance(d, dict) and d.get("type") == "delta" and d.get("text") == suffix_list
                ),
                None,
            ),
            10,
            0.05,
        )
        assert inc is not None and "replace" not in inc, inc
        assert replayed[1]["text"] + inc["text"] == expected_prefix_text + suffix_list
    finally:
        mid.close()

    # 2. Restart flotilla serve mid-stream -> RunnerLink recovers buffered blocks from Runner subscribe["live_blocks"]
    assert sdk.stop_server() == 0
    start(sdk)
    assert sdk.wait_session(n, {"status": "busy"}, timeout=15)["status"] == "busy"

    tail_chunk = "\n5. fifth"
    after_restart = Live(sdk, n)
    try:
        assert after_restart.resp.status == 200
        recovered = wait_for(
            lambda: [
                d
                for d in after_restart.data()
                if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True
            ]
            if len(
                [
                    d
                    for d in after_restart.data()
                    if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True
                ]
            )
            >= 2
            else None,
            10,
            0.05,
        )
        assert recovered is not None, after_restart.data()
        assert [(d["block"], d["index"], d["text"], d["truncated"], d["replace"]) for d in recovered[:2]] == [
            ("thinking", 0, "pondering it", False, True),
            ("text", 1, expected_prefix_text + suffix_list, False, True),
        ]

        emit(
            sdk,
            sid,
            stream_event(
                sid,
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": tail_chunk}},
            ),
        )
        inc2 = wait_for(
            lambda: next(
                (
                    d
                    for d in after_restart.data()
                    if isinstance(d, dict) and d.get("type") == "delta" and d.get("text") == tail_chunk
                ),
                None,
            ),
            10,
            0.05,
        )
        assert inc2 is not None and "replace" not in inc2, inc2
        assert recovered[1]["text"] + inc2["text"] == expected_prefix_text + suffix_list + tail_chunk

        fake_op(sdk, sid, {"op": "release"})
        assert wait_for(
            lambda: any(isinstance(d, dict) and d.get("type") == "block_end" for d in after_restart.data()),
            10,
            0.05,
        ), after_restart.data()
    finally:
        after_restart.close()

    assert sdk.wait_session(n, {"status": "idle"}, timeout=10)["status"] == "idle"

    # 3. Opening /live after block_end / idle replays zero delta events
    post_idle = Live(sdk, n)
    try:
        assert post_idle.resp.status == 200
        assert wait_for(lambda: any(line.startswith(":") for line in post_idle.lines), 5, 0.05), post_idle.lines
        assert [d for d in post_idle.data() if isinstance(d, dict) and d.get("type") == "delta"] == []
    finally:
        post_idle.close()

    # 4. Neither flotilla.db nor transcript JSONL contains live delta / live_blocks records
    db_events = sdk.events()
    assert not any(e.get("type") == "delta" or "live_blocks" in e for e in db_events), db_events
    transcript = sdk.claude_home / "projects" / "x" / f"{sid}.jsonl"
    assert transcript.exists()
    records = [json.loads(line) for line in transcript.read_text().splitlines() if line.strip()]
    assert not any(r.get("type") in ("delta", "stream_event") or "live_blocks" in r for r in records), records


@needs_screen
def test_d5_e2e_old_runner_without_subscribe_live_blocks_replays_from_runner_link(sdk):
    """D5: With an older runner omitting live_blocks in subscribe, RunnerLink buffers incremental deltas and /live
    mid-stream open replays them with replace=True followed by remaining deltas and block_end."""
    name, _sid, _board_id, mock = _mount_old_runner(sdk, busy=True)
    try:
        early = Live(sdk, name)
        try:
            assert early.resp.status == 200
            assert wait_for(lambda: any(isinstance(d, dict) and d.get("type") == "status" for d in early.data()), 10, 0.05)
            mock.emit({"type": "delta", "block": "thinking", "index": 0, "text": "plan "})
            mock.emit({"type": "delta", "block": "thinking", "index": 0, "text": "done"})
            mock.emit({"type": "delta", "block": "text", "index": 1, "text": "1. first\n2. second (a method).\n"})
            assert wait_for(
                lambda: any(
                    isinstance(d, dict)
                    and d.get("type") == "delta"
                    and d.get("text") == "1. first\n2. second (a method).\n"
                    for d in early.data()
                ),
                10,
                0.05,
            ), early.data()
        finally:
            early.close()

        mid = Live(sdk, name)
        try:
            assert mid.resp.status == 200
            replayed = wait_for(
                lambda: [
                    d for d in mid.data() if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True
                ]
                if len(
                    [d for d in mid.data() if isinstance(d, dict) and d.get("type") == "delta" and d.get("replace") is True]
                )
                >= 2
                else None,
                10,
                0.05,
            )
            assert replayed is not None, mid.data()
            assert [(d["block"], d["index"], d["text"], d["truncated"], d["replace"]) for d in replayed[:2]] == [
                ("thinking", 0, "plan done", False, True),
                ("text", 1, "1. first\n2. second (a method).\n", False, True),
            ]

            mock.emit({"type": "delta", "block": "text", "index": 1, "text": "3. third\n4. fourth"})
            mock.emit({"type": "block_end"})
            mock.emit({"type": "status", "busy": False, "phase": "idle"})

            assert wait_for(
                lambda: any(isinstance(d, dict) and d.get("type") == "block_end" for d in mid.data()),
                10,
                0.05,
            ), mid.data()
            inc = [
                d
                for d in mid.data()
                if isinstance(d, dict) and d.get("type") == "delta" and not d.get("replace")
            ]
            assert len(inc) == 1 and inc[0]["text"] == "3. third\n4. fourth"
            assert replayed[1]["text"] + inc[0]["text"] == "1. first\n2. second (a method).\n3. third\n4. fourth"
        finally:
            mid.close()

        assert sdk.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"
        after = Live(sdk, name)
        try:
            assert after.resp.status == 200
            assert wait_for(lambda: any(line.startswith(":") for line in after.lines), 5, 0.05), after.lines
            assert [d for d in after.data() if isinstance(d, dict) and d.get("type") == "delta"] == []
        finally:
            after.close()

        assert not any(e.get("type") == "delta" or "live_blocks" in e for e in sdk.events())
    finally:
        mock.close()


# ---- D6: Properties (hypothesis)


_BLOCKS = st.sampled_from(["text", "thinking"])
_INDICES_WIDE = st.integers(min_value=0, max_value=11)
_UTF8_PAT = st.text(alphabet="abcXYZ0123\n\tλ🎉", min_size=1, max_size=7)
_DELTA_CHUNK = st.one_of(
    st.just(""),
    st.text(alphabet="abc\nλ🎉", min_size=0, max_size=64),
    st.builds(lambda pat, n: (pat * ((n // len(pat)) + 1))[:n], _UTF8_PAT, st.integers(1, 70_000)),
)
_LIVE_BUFFER_OP = st.one_of(
    st.tuples(st.just("delta"), _BLOCKS, _INDICES_WIDE, _DELTA_CHUNK),
    st.tuples(st.just("delta"), _BLOCKS, _INDICES_WIDE, _DELTA_CHUNK),
    st.tuples(st.just("delta"), _BLOCKS, _INDICES_WIDE, _DELTA_CHUNK),
    st.tuples(st.just("block_end"),),
    st.tuples(st.just("status_idle"),),
    st.tuples(st.just("status_prep"),),
    st.tuples(st.just("msg_main"), st.sampled_from(["assistant", "thinking"])),
    st.tuples(st.just("msg_sub"),),
    st.tuples(st.just("error_ended"),),
)


@given(ops=st.lists(_LIVE_BUFFER_OP, min_size=1, max_size=30))
def test_d6_property_bounded_live_blocks_buffer_invariant(ops):
    """D6: Over arbitrary delta/lifecycle operations, both Runner (subscribe['live_blocks']) and RunnerLink.live_blocks
    maintain <= 8 entries in insertion order, 0 < len(text) <= 65_536, exact trailing substring, and exact truncated flag."""
    with tempfile.TemporaryDirectory(prefix="d6buf-") as tmp:
        root = Path(tmp)
        cfg = make_config(root)
        server = Server(cfg)
        _, sid = add_session(server, root, "prop1", running=True)

        async def run_sequence():
            runner = Runner(
                cfg,
                _StubDriver,
                SessionConfig(session_id=sid, cwd=str(root), serve_socket=cfg.state / "flotilla.sock"),
            )
            runner.ready.set()

            sock = socket_of(cfg, sid)
            sock.parent.mkdir(parents=True, exist_ok=True)
            writers: list[asyncio.StreamWriter] = []
            subscribed = asyncio.Event()
            srv_stop = asyncio.Event()

            async def handle(reader, writer):
                try:
                    while True:
                        line = await reader.readline()
                        if not line:
                            return
                        req = json.loads(line)
                        if req.get("op") == "subscribe":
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
                                "live_blocks": [],
                            }
                            writer.write((json.dumps(reply) + "\n").encode())
                            await writer.drain()
                            subscribed.set()
                            await srv_stop.wait()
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
            link = RunnerLink(server, sid)
            try:
                await asyncio.wait_for(subscribed.wait(), timeout=5.0)
                assert await _wait_async(lambda: link.connected)
                _drain_queue(sse_q)
                w = writers[0]

                model: OrderedDict[tuple[str, int], tuple[str, bool]] = OrderedDict()
                busy = False

                for step, op in enumerate(ops):
                    kind = op[0]
                    if kind == "delta":
                        _, block, idx, chunk = op
                        ev = {"type": "delta", "block": block, "index": idx, "text": chunk}
                        if chunk:
                            key = (block, idx)
                            if key in model:
                                prev_text, prev_trunc = model[key]
                                combined = prev_text + chunk
                                trunc = prev_trunc or len(combined) > LIVE_BLOCK_MAX_CHARS
                                model[key] = (combined[-LIVE_BLOCK_MAX_CHARS:], trunc)
                            else:
                                if len(model) >= MAX_LIVE_BLOCKS:
                                    model.popitem(last=False)
                                trunc = len(chunk) > LIVE_BLOCK_MAX_CHARS
                                model[key] = (chunk[-LIVE_BLOCK_MAX_CHARS:], trunc)
                    elif kind == "block_end":
                        ev = {"type": "block_end"}
                        model.clear()
                    elif kind == "status_idle":
                        ev = {"type": "status", "busy": False, "phase": "idle"}
                        model.clear()
                        busy = False
                    elif kind == "status_prep":
                        ev = {"type": "status", "busy": True, "phase": "preparing"}
                        if not busy:
                            model.clear()
                        busy = True
                    elif kind == "msg_main":
                        ev = {"type": "message", "message": {"kind": op[1], "text": "m", "agent": None}}
                        model.clear()
                    elif kind == "msg_sub":
                        ev = {"type": "message", "message": {"kind": "assistant", "text": "s", "agent": "sub1"}}
                    else:
                        ev = {"type": "error", "text": "err", "ended": True}
                        model.clear()

                    runner.take(ev)
                    w.write((json.dumps(ev) + "\n").encode())
                    await _wait_sync(w, sse_q, f"p-{step}")

                    expected_list = [
                        {"block": b, "index": i, "text": t, "truncated": tr}
                        for (b, i), (t, tr) in model.items()
                    ]

                    sub_reply = await runner.answer({"op": "subscribe"}, _CaptureWriter())
                    runner.subscribers.clear()
                    actual_runner = sub_reply["live_blocks"]
                    actual_link = list(link.live_blocks.values())

                    for label, actual in (("Runner", actual_runner), ("RunnerLink", actual_link)):
                        assert len(actual) <= MAX_LIVE_BLOCKS, (label, len(actual))
                        assert actual == expected_list, (label, actual, expected_list)
                        for entry in actual:
                            assert 0 < len(entry["text"]) <= LIVE_BLOCK_MAX_CHARS
            finally:
                srv_stop.set()
                link.stop()
                server.live.pop(sid, None)
                srv.close()
                await srv.wait_closed()

        asyncio.run(run_sequence())


_SPLIT_CHUNKS = st.lists(
    st.tuples(
        _BLOCKS,
        st.integers(min_value=0, max_value=3),
        st.text(alphabet="abcdef0123 \n.-λ", min_size=1, max_size=256),
    ),
    min_size=1,
    max_size=30,
)


@given(data=st.data())
def test_d6_property_split_point_replay_invariant(data):
    """D6: For any sequence of non-empty deltas (per-block total <= 65_536) and any split index 0 <= k <= len(chunks),
    a new /live subscriber joining after chunk k receives replayed delta(replace=True) followed by live incremental
    deltas yielding the exact concatenation for every (block, index) in arrival order."""
    chunks = data.draw(_SPLIT_CHUNKS)
    k = data.draw(st.integers(min_value=0, max_value=len(chunks)))

    # Compute exact reference concatenation in arrival order
    expected: OrderedDict[tuple[str, int], str] = OrderedDict()
    for block, idx, text in chunks:
        key = (block, idx)
        expected[key] = expected.get(key, "") + text
    assert all(len(v) <= LIVE_BLOCK_MAX_CHARS for v in expected.values())

    with tempfile.TemporaryDirectory(prefix="d6split-") as tmp, pytest.MonkeyPatch.context() as mp:
        root = Path(tmp)
        server, _, _ = make_starred_app(root, mp)
        _, sid = add_session(server, root, "split1", running=True)

        async def run_split():
            sock = socket_of(server.config, sid)
            sock.parent.mkdir(parents=True, exist_ok=True)
            writers: list[asyncio.StreamWriter] = []
            subscribed = asyncio.Event()
            srv_stop = asyncio.Event()

            async def handle(reader, writer):
                try:
                    while True:
                        line = await reader.readline()
                        if not line:
                            return
                        req = json.loads(line)
                        if req.get("op") == "subscribe":
                            writers.append(writer)
                            reply = {
                                "type": "reply",
                                "op": "subscribe",
                                "ok": True,
                                "busy": True,
                                "phase": "typing",
                                "questions": [],
                                "rate_limits": [],
                                "background_tasks": [],
                                "last_error": None,
                                "live_blocks": [],
                            }
                            writer.write((json.dumps(reply) + "\n").encode())
                            await writer.drain()
                            subscribed.set()
                            await srv_stop.wait()
                            return
                        writer.write((json.dumps({"type": "reply", "op": req.get("op"), "ok": True, "context": None}) + "\n").encode())
                        await writer.drain()
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    writer.close()

            srv = await asyncio.start_unix_server(handle, path=str(sock))
            probe_q: asyncio.Queue = asyncio.Queue()
            server.live.setdefault(sid, set()).add(probe_q)
            link = RunnerLink(server, sid)
            server.runners[sid] = link
            try:
                await asyncio.wait_for(subscribed.wait(), timeout=5.0)
                assert await _wait_async(lambda: link.connected)
                _drain_queue(probe_q)
                w = writers[0]

                # Send prefix chunks 0..k-1 before subscriber connects
                for block, idx, text in chunks[:k]:
                    w.write((json.dumps({"type": "delta", "block": block, "index": idx, "text": text}) + "\n").encode())
                await _wait_sync(w, probe_q, "before-split")

                # Connect /live subscriber at split point k
                stream = (await api_sdk.get_live("split1")).body_iterator
                try:
                    # Advance first event so /live snapshots and registers its queue in server.live[sid]
                    first_ev = json.loads((await anext(stream)).removeprefix("data: "))
                    assert first_ev["type"] == "status"

                    # Send suffix chunks k..end and final block_end sentinel
                    for block, idx, text in chunks[k:]:
                        w.write((json.dumps({"type": "delta", "block": block, "index": idx, "text": text}) + "\n").encode())
                    w.write((json.dumps({"type": "block_end"}) + "\n").encode())
                    await w.drain()

                    # Consume until block_end, reconstructing blocks via replace / append rules
                    reconstructed: OrderedDict[tuple[str, int], str] = OrderedDict()
                    saw_non_replace = False
                    async with asyncio.timeout(5):
                        async for raw in stream:
                            if not raw.startswith("data: "):
                                continue
                            ev = json.loads(raw.removeprefix("data: "))
                            if ev.get("type") == "block_end":
                                break
                            if ev.get("type") == "delta" and ev.get("block") in ("text", "thinking"):
                                key = (ev["block"], ev["index"])
                                if ev.get("replace"):
                                    assert not saw_non_replace, "replace=True delta arrived after incremental delta"
                                    reconstructed[key] = ev["text"]
                                else:
                                    saw_non_replace = True
                                    reconstructed[key] = reconstructed.get(key, "") + ev["text"]

                    assert list(reconstructed.items()) == list(expected.items()), (
                        k,
                        list(reconstructed.items()),
                        list(expected.items()),
                    )
                finally:
                    await stream.aclose()
            finally:
                srv_stop.set()
                link.stop()
                server.live.pop(sid, None)
                server.runners.pop(sid, None)
                srv.close()
                await srv.wait_closed()

        asyncio.run(run_split())


# ---- D7 & D8: Frontend LiveBubble.tsx tests (Node + TypeScript + real react-markdown/remark-gfm)


_FE_LIVE_PREAMBLE = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { pathToFileURL } = require("url");
const ts = require("typescript");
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
const resetTimers = () => {
  fakeNow = 1_700_000_000_000;
  nextTimerId = 1;
  timers.clear();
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
    const changed =
      !prev ||
      !deps ||
      !prev.deps ||
      deps.length !== prev.deps.length ||
      deps.some((d, k) => !Object.is(d, prev.deps[k]));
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
  eventSources: [],
  icons: [],
};
const resetCaptured = () => {
  captured.eventSources.length = 0;
  captured.icons.length = 0;
};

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

const makeEl = (tag) => (props = {}) => realReact.createElement(
  tag,
  { className: props.className, title: typeof props.title === "string" ? props.title : undefined },
  props.children
);

const antdStub = new Proxy({
  Flex: (props = {}) => realReact.createElement("div", { className: props.className }, props.children),
  Typography: { Text: makeEl("span"), Title: makeEl("span"), Paragraph: makeEl("p"), Link: makeEl("a") },
  Button: makeEl("button"),
  Tooltip: makeEl("span"),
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
  formatTimestamp: (ts) => String(ts || ""),
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

let currentThinkingMode = "full";
const loaded = new Map();

function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function createLoader(esmModules = {}) {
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
      if (spec in esmModules) return esmModules[spec];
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
        location: { origin: "http://127.0.0.1:8005", pathname: "/", search: "", hash: "" },
        matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
      },
      document: { title: "", visibilityState: "visible", hidden: false, addEventListener: () => {}, removeEventListener: () => {} },
      localStorage: { getItem: () => null, setItem: () => {} },
    });
    return mod.exports;
  }
  return loadModule;
}
"""


def _run_fe_live(body: str) -> dict:
    script = f"const FRONTEND = {json.dumps(str(FRONTEND))};\n" + _FE_LIVE_PREAMBLE + "\n" + body
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d7_frontend_live_bubble_mid_stream_replay_markdown_ol_and_active_replace():
    """D7: Mid-stream open with replayed thinking(0) + text(1) followed by incremental text renders one 'writing…'
    bubble with thinking before text and a single parsed <ol> with items 1-4; active replace=true replaces the
    matching (block, index) block without doubling text."""
    got = _run_fe_live(
        r"""
return (async () => {
  const rmMod = await import(pathToFileURL(require.resolve("react-markdown")).href);
  const gfmMod = await import(pathToFileURL(require.resolve("remark-gfm")).href);
  const loadModule = createLoader({
    "react-markdown": { __esModule: true, default: rmMod.default, defaultUrlTransform: rmMod.defaultUrlTransform },
    "remark-gfm": { __esModule: true, default: gfmMod.default },
  });

  const mdRendererPath = path.join(FRONTEND, "src", "ui", "MarkdownRenderer.tsx");
  const mdTextPath = path.join(FRONTEND, "src", "ui", "MarkdownText.tsx");
  const mdCodePath = path.join(FRONTEND, "src", "ui", "MarkdownCode.tsx");
  const thinkingBlockPath = path.join(FRONTEND, "src", "entities", "sessions", "ThinkingBlock.tsx");
  const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");

  const { MarkdownRenderer } = loadModule(mdRendererPath, {
    [mdCodePath]: { MarkdownCode: ({ children }) => realReact.createElement("code", null, children) },
  });

  const overrides = {
    [mdTextPath]: {
      MarkdownText: (props) => realReact.createElement(MarkdownRenderer, props),
    },
    [thinkingBlockPath]: {
      ThinkingBlock: ({ item }) =>
        currentThinkingMode === "off"
          ? null
          : realReact.createElement("div", { className: "flotilla-thinking", "data-thinking": "true" }, item.text),
    },
  };

  const { LiveBubble } = loadModule(liveBubblePath, overrides);
  const render = (items = []) => {
    resetHooks();
    const html = ReactDOMServer.renderToStaticMarkup(
      realReact.createElement(LiveBubble, {
        name: "s1",
        sessions: new Set(),
        conversation: "conv-1",
        enabled: true,
        items,
      })
    );
    flushEffects();
    return html;
  };

  clearHooks();
  resetCaptured();
  resetTimers();
  currentThinkingMode = "full";
  render();
  const es = captured.eventSources[0];

  // 1. Mid-stream replay: thinking(0) + text(1) with replace=true, then incremental text(1)
  es.emitMessage({ type: "delta", block: "thinking", index: 0, text: "plan", replace: true, truncated: false });
  es.emitMessage({ type: "delta", block: "text", index: 1, text: "1. first\n2. second (a method).\n", replace: true, truncated: false });
  es.emitMessage({ type: "delta", block: "text", index: 1, text: "3. third\n4. fourth" });
  advanceTimers(200);
  const htmlMid = render();

  // 2. Active replace=true replaces matching (block, index) rather than appending (never doubles)
  es.emitMessage({ type: "delta", block: "text", index: 1, text: "1. first\n2. second (a method).\n3. third\n4. fourth", replace: true, truncated: false });
  advanceTimers(200);
  const htmlActiveReplace = render();

  console.log(JSON.stringify({ htmlMid, htmlActiveReplace }));
})();
"""
    )
    html_mid = got["htmlMid"]
    assert html_mid.count("writing…") == 1, html_mid
    assert html_mid.index("plan") < html_mid.index("<ol>"), html_mid
    assert html_mid.count("<ol>") == 1, html_mid
    items = re.findall(r"<li>(.*?)</li>", html_mid)
    assert items == ["first", "second (a method).", "third", "fourth"], (items, html_mid)

    # Active replace=true did not double the list
    html_rep = got["htmlActiveReplace"]
    assert html_rep.count("<ol>") == 1, html_rep
    assert re.findall(r"<li>(.*?)</li>", html_rep) == ["first", "second (a method).", "third", "fourth"], html_rep


@needs_node
def test_d7_frontend_live_bubble_reconnect_revival_timer_cancellation_and_replaceable_rules():
    """D7: Reconnect replace=true revives onerror- or status(busy=false)-ended messages in place (resetting stale
    blocks and cancelling the 8s timer), handles multi-block reconnect replay, does not replace on incremental delta
    or block_end-ended messages, and second onerror leaves replaceable=false intact."""
    got = _run_fe_live(
        r"""
const loadModule = createLoader();
const mdTextPath = path.join(FRONTEND, "src", "ui", "MarkdownText.tsx");
const thinkingBlockPath = path.join(FRONTEND, "src", "entities", "sessions", "ThinkingBlock.tsx");
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");

const overrides = {
  [mdTextPath]: {
    MarkdownText: ({ text }) => realReact.createElement("div", { className: "flotilla-message-text" }, text),
  },
  [thinkingBlockPath]: {
    ThinkingBlock: ({ item }) =>
      currentThinkingMode === "off"
        ? null
        : realReact.createElement("div", { className: "flotilla-thinking" }, item.text),
  },
};
const { LiveBubble } = loadModule(liveBubblePath, overrides);

function runScenario(fn) {
  clearHooks();
  resetCaptured();
  resetTimers();
  currentThinkingMode = "full";
  const render = (items = []) => {
    resetHooks();
    const html = ReactDOMServer.renderToStaticMarkup(
      realReact.createElement(LiveBubble, {
        name: "s1",
        sessions: new Set(),
        conversation: "conv-1",
        enabled: true,
        items,
      })
    );
    flushEffects();
    return html;
  };
  render();
  const es = captured.eventSources[0];
  return fn(es, render);
}

// 1. onerror -> 2s -> status(busy=true) + delta(text, 0, replace=true) -> stale blocks gone, timer cancelled past 10s
const s1 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "thinking", index: 0, text: "old-thought" });
  es.emitMessage({ type: "delta", block: "text", index: 1, text: "part1" });
  advanceTimers(200);
  render();

  es.emitError();
  advanceTimers(2000);
  render();

  es.emitMessage({ type: "status", busy: true });
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "new-or-continued", replace: true, truncated: false });
  advanceTimers(200);
  const rightAfter = render();

  advanceTimers(10_000);
  const past10s = render();
  return { rightAfter, past10s };
});

// 2. Multi-block reconnect replay (thinking:0 then text:1, both replace=true) revives cleanly into one bubble
const s2 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "stale-before-drop" });
  advanceTimers(200);
  render();

  es.emitError();
  advanceTimers(2000);
  render();

  es.emitMessage({ type: "status", busy: true });
  es.emitMessage({ type: "delta", block: "thinking", index: 0, text: "replayed-think", replace: true, truncated: false });
  es.emitMessage({ type: "delta", block: "text", index: 1, text: "replayed-body", replace: true, truncated: false });
  advanceTimers(10_000);
  return render();
});

// 3. status(busy=false) without block_end -> replaceable revival on replace=true, survives past 10s
const s3 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "before-disconnect" });
  advanceTimers(200);
  render();

  es.emitMessage({ type: "status", busy: false });
  advanceTimers(2000);
  render();

  es.emitMessage({ type: "status", busy: true });
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "revived-after-idle", replace: true, truncated: false });
  advanceTimers(10_000);
  return render();
});

// 4. Normal incremental delta (without replace=true) after status(busy=false) starts a NEW message
const s4 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "first-ended-msg" });
  advanceTimers(200);
  render();

  es.emitMessage({ type: "status", busy: false });
  advanceTimers(200);
  render();

  es.emitMessage({ type: "delta", block: "text", index: 0, text: "second-new-msg" });
  advanceTimers(200);
  return render();
});

// 5. block_end marks replaceable=false -> later replace=true appends a new message instead of replacing
const s5 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "completed-msg" });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  render();

  es.emitMessage({ type: "delta", block: "text", index: 0, text: "next-turn-replay", replace: true, truncated: false });
  advanceTimers(200);
  return render();
});

// 6. Second onerror does NOT flip replaceable on already-ended block_end message
const s6 = runScenario((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "done-before-err" });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  render();

  es.emitError();
  advanceTimers(200);
  render();

  es.emitMessage({ type: "delta", block: "text", index: 0, text: "fresh-after-err", replace: true, truncated: false });
  advanceTimers(200);
  return render();
});

console.log(JSON.stringify({ s1, s2, s3, s4, s5, s6 }));
"""
    )
    # 1. onerror revival & timer cancellation
    assert "new-or-continued" in got["s1"]["rightAfter"]
    assert "old-thought" not in got["s1"]["rightAfter"] and "part1" not in got["s1"]["rightAfter"]
    assert got["s1"]["past10s"].count("writing…") == 1, got["s1"]["past10s"]
    assert got["s1"]["past10s"].count("new-or-continued") == 1, got["s1"]["past10s"]
    assert "old-thought" not in got["s1"]["past10s"] and "part1" not in got["s1"]["past10s"]

    # 2. Multi-block reconnect revival
    assert got["s2"].count("writing…") == 1, got["s2"]
    assert "stale-before-drop" not in got["s2"]
    assert "replayed-think" in got["s2"] and "replayed-body" in got["s2"]
    assert got["s2"].index("replayed-think") < got["s2"].index("replayed-body")

    # 3. status(busy=false) revival
    assert got["s3"].count("writing…") == 1, got["s3"]
    assert "revived-after-idle" in got["s3"] and "before-disconnect" not in got["s3"]

    # 4. Incremental delta after status(busy=false) starts a new message (both visible within 8s)
    assert "first-ended-msg" in got["s4"] and "second-new-msg" in got["s4"], got["s4"]
    assert got["s4"].count("flotilla-chat-live") == 2, got["s4"]

    # 5. block_end is NOT replaced by later replace=true
    assert "completed-msg" in got["s5"] and "next-turn-replay" in got["s5"], got["s5"]
    assert got["s5"].count("flotilla-chat-live") == 2, got["s5"]

    # 6. onerror after block_end keeps replaceable=false
    assert "done-before-err" in got["s6"] and "fresh-after-err" in got["s6"], got["s6"]
    assert got["s6"].count("flotilla-chat-live") == 2, got["s6"]


@needs_node
def test_d7_frontend_live_bubble_truncation_notice_and_backward_compat():
    """D7: Truncated text block keeps sticky truncated=True across incremental deltas, renders the truncation span
    above MarkdownText, clears on replace=true+truncated=false; truncated thinking block never leaks the notice
    outside ThinkingBlock; props, ChatTab usage, question forwarding, tool_output, and legacy index-less deltas work."""
    got = _run_fe_live(
        r"""
const loadModule = createLoader();
const mdTextPath = path.join(FRONTEND, "src", "ui", "MarkdownText.tsx");
const thinkingBlockPath = path.join(FRONTEND, "src", "entities", "sessions", "ThinkingBlock.tsx");
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");

const overrides = {
  [mdTextPath]: {
    MarkdownText: ({ text }) => realReact.createElement("div", { className: "flotilla-message-text" }, text),
  },
  [thinkingBlockPath]: {
    ThinkingBlock: ({ item }) =>
      currentThinkingMode === "off"
        ? null
        : realReact.createElement("div", { className: "flotilla-thinking" }, item.text),
  },
};
const { LiveBubble } = loadModule(liveBubblePath, overrides);

const forwarded = [];
clearHooks();
resetCaptured();
resetTimers();
currentThinkingMode = "full";
const render = (items = []) => {
  resetHooks();
  const html = ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(LiveBubble, {
      name: "s1",
      sessions: new Set(),
      conversation: "conv-1",
      enabled: true,
      items,
      onQuestionEvent: (ev) => forwarded.push(ev),
    })
  );
  flushEffects();
  return html;
};
render();
const es = captured.eventSources[0];

// 1. Truncated text block + sticky OR on incremental delta
es.emitMessage({ type: "delta", block: "text", index: 0, text: "tail", replace: true, truncated: true });
es.emitMessage({ type: "delta", block: "text", index: 0, text: " more" });
advanceTimers(200);
const htmlTrunc = render();

// 2. replace=true with truncated=false clears notice
es.emitMessage({ type: "delta", block: "text", index: 0, text: "full", replace: true, truncated: false });
advanceTimers(200);
const htmlCleared = render();

// 3. Truncated thinking block never renders notice outside ThinkingBlock (in off or full mode)
es.emitMessage({ type: "block_end" });
advanceTimers(10_000);
es.emitMessage({ type: "delta", block: "thinking", index: 0, text: "deep thought", replace: true, truncated: true });
advanceTimers(200);
currentThinkingMode = "off";
const htmlThinkOff = render();
currentThinkingMode = "full";
const htmlThinkFull = render();

// 4. Legacy delta omitting index + question/question_closed forwarding + tool_output
es.emitMessage({ type: "block_end" });
advanceTimers(10_000);
es.emitMessage({ type: "delta", block: "text", text: "legacy-no-index" });
es.emitMessage({ type: "question", id: "q1", kind: "question", questions: [] });
es.emitMessage({ type: "question_closed", id: "q1", reason: "answered" });
es.emitMessage({ type: "tool_output", id: "cmd1", tool: "Bash", input: null, text: "tool-line\n", truncated: false });
advanceTimers(200);
const htmlCompat = render();

const chatTabSrc = fs.readFileSync(path.join(FRONTEND, "src", "entities", "sessions", "ChatTab.tsx"), "utf8");

console.log(JSON.stringify({
  htmlTrunc,
  htmlCleared,
  htmlThinkOff,
  htmlThinkFull,
  htmlCompat,
  forwarded: forwarded.map((e) => [e.type, e.id]),
  chatTabUsesLiveBubble: chatTabSrc.includes("<LiveBubble"),
}));
"""
    )
    notice = '<span class="pk-text-secondary">… earlier text truncated</span>'
    assert notice in got["htmlTrunc"], got["htmlTrunc"]
    assert "tail more" in got["htmlTrunc"], got["htmlTrunc"]
    assert got["htmlTrunc"].index(notice) < got["htmlTrunc"].index("tail more"), got["htmlTrunc"]

    assert "… earlier text truncated" not in got["htmlCleared"], got["htmlCleared"]
    assert "full" in got["htmlCleared"], got["htmlCleared"]

    assert "… earlier text truncated" not in got["htmlThinkOff"], got["htmlThinkOff"]
    assert "deep thought" not in got["htmlThinkOff"], got["htmlThinkOff"]
    assert "… earlier text truncated" not in got["htmlThinkFull"], got["htmlThinkFull"]
    assert "deep thought" in got["htmlThinkFull"], got["htmlThinkFull"]

    assert "legacy-no-index" in got["htmlCompat"], got["htmlCompat"]
    assert "tool-line\n" in got["htmlCompat"], got["htmlCompat"]
    assert got["forwarded"] == [["question", "q1"], ["question_closed", "q1"]]
    assert got["chatTabUsesLiveBubble"] is True


@needs_node
def test_d8_frontend_live_bubble_deduplication_exact_partial_and_truncated():
    """D8: Exact match hides active/ended blocks across newest 40 matching-kind items; active blocks are never hidden
    by partial match (even when truncated); ended truncated blocks hide on any non-empty endsWith; ended non-truncated
    blocks hide on endsWith/startsWith iff trimmed length >= 24 (PARTIAL_MATCH_MIN_CHARS); short ended blocks (<24)
    stay visible on partial match and hide on exact match or after ENDED_KEPT_MS (8s)."""
    got = _run_fe_live(
        r"""
const loadModule = createLoader();
const mdTextPath = path.join(FRONTEND, "src", "ui", "MarkdownText.tsx");
const thinkingBlockPath = path.join(FRONTEND, "src", "entities", "sessions", "ThinkingBlock.tsx");
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");

const overrides = {
  [mdTextPath]: {
    MarkdownText: ({ text }) => realReact.createElement("div", { className: "flotilla-message-text" }, text),
  },
  [thinkingBlockPath]: {
    ThinkingBlock: ({ item }) => realReact.createElement("div", { className: "flotilla-thinking" }, item.text),
  },
};
const { LiveBubble } = loadModule(liveBubblePath, overrides);

function runCase(fn) {
  clearHooks();
  resetCaptured();
  resetTimers();
  currentThinkingMode = "full";
  const render = (items = []) => {
    resetHooks();
    const html = ReactDOMServer.renderToStaticMarkup(
      realReact.createElement(LiveBubble, {
        name: "s1",
        sessions: new Set(),
        conversation: "conv-1",
        enabled: true,
        items,
      })
    );
    flushEffects();
    return html;
  };
  render();
  return fn(captured.eventSources[0], render);
}

const itemTs = "2026-12-20T10:00:00Z";
const filler40 = Array.from({ length: 40 }, (_, i) => ({ kind: "assistant", ts: itemTs, text: `filler-${i}` }));

// 1. Exact match: hides active and ended matching kind in newest 40, ignores wrong kind & items older than 40
const cExact = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "Exact answer." });
  advanceTimers(200);
  const wrongKind = render([{ kind: "thinking", ts: itemTs, text: "Exact answer." }]);
  const tooOld = render([{ kind: "assistant", ts: itemTs, text: "Exact answer." }, ...filler40]);
  const activeMatch = render([{ kind: "assistant", ts: itemTs, text: "  Exact answer.  " }]);
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  const endedMatch = render([{ kind: "assistant", ts: itemTs, text: "Exact answer." }]);
  return { wrongKind, tooOld, activeMatch, endedMatch };
});

// 2. Active streaming block is NEVER hidden by partial prefix/suffix match, even when truncated=true or len >= 24
const seg24 = "123456789012345678901234"; // length 24
const cActivePartial = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: seg24, replace: true, truncated: true });
  advanceTimers(200);
  const truncSuffix = render([{ kind: "assistant", ts: itemTs, text: `earlier prefix ${seg24}` }]);
  const truncPrefix = render([{ kind: "assistant", ts: itemTs, text: `${seg24} later suffix` }]);
  es.emitMessage({ type: "delta", block: "text", index: 0, text: seg24, replace: true, truncated: false });
  advanceTimers(200);
  const nonTruncSuffix = render([{ kind: "assistant", ts: itemTs, text: `earlier prefix ${seg24}` }]);
  const nonTruncPrefix = render([{ kind: "assistant", ts: itemTs, text: `${seg24} later suffix` }]);
  return { truncSuffix, truncPrefix, nonTruncSuffix, nonTruncPrefix };
});

// 3. Ended truncated block hides on endsWith of ANY non-empty trimmed length (< 24), matching kind & newest 40 only
const cEndedTrunc = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "short tail.", replace: true, truncated: true });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  const wrongKind = render([{ kind: "thinking", ts: itemTs, text: "long prefix short tail." }]);
  const tooOld = render([{ kind: "assistant", ts: itemTs, text: "long prefix short tail." }, ...filler40]);
  const endsWithMatch = render([{ kind: "assistant", ts: itemTs, text: "long prefix short tail." }]);
  return { wrongKind, tooOld, endsWithMatch };
});

// 4. Ended non-truncated partial block: length 24 hides on endsWith and startsWith (both text & thinking); length 23 does NOT
const seg23 = "12345678901234567890123"; // length 23
const cEndedPartial24 = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "thinking", index: 0, text: seg24 });
  es.emitMessage({ type: "delta", block: "text", index: 1, text: seg24 });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  const hideByEndsWith = render([
    { kind: "thinking", ts: itemTs, text: `head ${seg24}` },
    { kind: "assistant", ts: itemTs, text: `head ${seg24}` },
  ]);
  const hideByStartsWith = render([
    { kind: "thinking", ts: itemTs, text: `${seg24} tail` },
    { kind: "assistant", ts: itemTs, text: `${seg24} tail` },
  ]);
  const wrongKindNoHide = render([
    { kind: "assistant", ts: itemTs, text: `head ${seg24}` },
  ]);
  return { hideByEndsWith, hideByStartsWith, wrongKindNoHide };
});

const cEndedPartial23 = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: seg23 });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  const notHiddenEndsWith = render([{ kind: "assistant", ts: itemTs, text: `head ${seg23}` }]);
  const notHiddenStartsWith = render([{ kind: "assistant", ts: itemTs, text: `${seg23} tail` }]);
  return { notHiddenEndsWith, notHiddenStartsWith };
});

// 5. Short ended non-truncated block ("Done.") stays visible on partial match, hides on exact match or after 8s
const cShortDone = runCase((es, render) => {
  es.emitMessage({ type: "delta", block: "text", index: 0, text: "Done." });
  es.emitMessage({ type: "block_end" });
  advanceTimers(200);
  const partialEndsWith = render([{ kind: "assistant", ts: itemTs, text: "Everything is Done." }]);
  const partialStartsWith = render([{ kind: "assistant", ts: itemTs, text: "Done. More details." }]);
  const exactMatch = render([{ kind: "assistant", ts: itemTs, text: "Done." }]);
  advanceTimers(8500);
  const afterExpiry = render([{ kind: "assistant", ts: itemTs, text: "Everything is Done." }]);
  return { partialEndsWith, partialStartsWith, exactMatch, afterExpiry };
});

console.log(JSON.stringify({
  cExact,
  cActivePartial,
  cEndedTrunc,
  cEndedPartial24,
  cEndedPartial23,
  cShortDone,
}));
"""
    )
    # 1. Exact match
    assert "Exact answer." in got["cExact"]["wrongKind"]
    assert "Exact answer." in got["cExact"]["tooOld"]
    assert "Exact answer." not in got["cExact"]["activeMatch"]
    assert "Exact answer." not in got["cExact"]["endedMatch"]

    # 2. Active streaming block never hidden by partial match
    for k in ("truncSuffix", "truncPrefix", "nonTruncSuffix", "nonTruncPrefix"):
        assert "123456789012345678901234" in got["cActivePartial"][k], (k, got["cActivePartial"][k])

    # 3. Ended truncated block hides on endsWith for short text (< 24)
    assert "short tail." in got["cEndedTrunc"]["wrongKind"]
    assert "short tail." in got["cEndedTrunc"]["tooOld"]
    assert "short tail." not in got["cEndedTrunc"]["endsWithMatch"], got["cEndedTrunc"]["endsWithMatch"]

    # 4. Ended non-truncated partial block: 24 hides on endsWith & startsWith, 23 does not
    assert "123456789012345678901234" not in got["cEndedPartial24"]["hideByEndsWith"], got["cEndedPartial24"]["hideByEndsWith"]
    assert "123456789012345678901234" not in got["cEndedPartial24"]["hideByStartsWith"], got["cEndedPartial24"]["hideByStartsWith"]
    # When only assistant matches, thinking block stays visible
    assert "flotilla-thinking" in got["cEndedPartial24"]["wrongKindNoHide"]
    assert "flotilla-message-text" not in got["cEndedPartial24"]["wrongKindNoHide"]

    assert "12345678901234567890123" in got["cEndedPartial23"]["notHiddenEndsWith"]
    assert "12345678901234567890123" in got["cEndedPartial23"]["notHiddenStartsWith"]

    # 5. Short "Done." stays on partial, hides on exact or 8s expiry
    assert "Done." in got["cShortDone"]["partialEndsWith"]
    assert "Done." in got["cShortDone"]["partialStartsWith"]
    assert "Done." not in got["cShortDone"]["exactMatch"]
    assert "Done." not in got["cShortDone"]["afterExpiry"]
