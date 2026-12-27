"""Tests for specs/codex-steer-visibility.md (D1-D16): Codex turn/steer, retry visibility, and reasoning summaries."""

import asyncio
import base64
import json
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from _driver_builders import StubDriver, CodexDriverEnv, _wait_async, events_of_type, running_driver, write_jsonl, notify_turn, run_codex
from codex_fake import chat, codex_id, codex_op, observations, release, requests, token_breakdown
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import RunnerConn, runner_sock, sdk_new
from test_auto_reload import _setup_eligible_server
from test_codex_driver import board, send  # noqa: F401
from test_live_link_connect import make_config, socket_of
from test_queued_behind import waiting_behind
from test_r3_images import png
from test_r3_uploads import upload
from test_r4_serve import Live
from test_sessions_table import NODE_PREAMBLE, ROWS_JS, TS_DIR
from test_starred import add_session

from flotilla.lifecycle import auto_reload, doing
from flotilla.coordination import starred
from flotilla.safety import telegram_commands
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import codex as codex_mod
from flotilla.drivers.base import DriverError, SessionConfig
from flotilla.drivers.claude import peer_block
from flotilla.drivers.codex import DEFAULT_REASONING_SUMMARY, ERROR_DETAIL_CHARS, CodexDriver, RpcError, Turn, format_error_detail
from flotilla.drivers.codex_usage import ThreadUsage
from flotilla.coordination.messages import epoch
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink
from flotilla.server import Server
from flotilla.usage.usage import UsageCounter

FRONTEND = REPO / "frontend"
SESSIONS_DIR = FRONTEND / "src" / "entities" / "sessions"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

TS_BASE = "2026-12-12T10:00:00.000Z"


def _input_text(req: dict) -> str:
    return "".join(p.get("text", "") for p in req["params"]["input"] if p.get("type") == "text")


# ---- D1: turn/start requests "summary": "detailed" on normal turns, omits it on handoffs


def test_d1_turn_start_summary_detailed_normal_controls_resume_reload_and_omitted_on_handoff(tmp_path, monkeypatch):
    """D1: normal turns (including after set_model, set_effort, Stop/Resume, Reload) send summary='detailed'; handoff omits summary."""
    assert DEFAULT_REASONING_SUMMARY == "detailed"
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            thread_id = codex_id(env, sid)
            await drv.send("hello", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))

            await drv.set_model("gpt-5.2-codex")
            await drv.set_effort("high")
            events.clear()
            await drv.send("after controls", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))

            # Reload via driver.resume
            await drv.resume(sid)
            events.clear()
            await drv.send("after reload", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))

        # Stop/Resume via fresh driver with resume=True
        events2: list[dict] = []
        drv2 = CodexDriver(events2.append)
        async with running_driver(drv2, env.config(sid, resume=True)):
            await drv2.send("after stop resume", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events2))

        # Handoff mode omits summary
        handoff_sid = str(uuid.uuid4())
        events3: list[dict] = []
        drv3 = CodexDriver(events3.append)
        async with running_driver(drv3, env.config(handoff_sid, handoff=True)):
            handoff_tid = codex_id(env, handoff_sid)
            await drv3.send("summarize handoff", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events3))

        return thread_id, handoff_tid

    thread_id, handoff_tid = asyncio.run(scenario())

    normal_starts = requests(env, "turn/start", thread_id)
    assert [_input_text(r) for r in normal_starts] == ["hello", "after controls", "after reload", "after stop resume"]
    for req in normal_starts:
        assert req["params"].get("summary") == "detailed", req["params"]

    settings_rows = [r for r in observations(env, "turn-settings") if r["thread"] == thread_id]
    assert [r.get("summary") for r in settings_rows] == ["detailed"] * 4

    [handoff_start] = requests(env, "turn/start", handoff_tid)
    assert "summary" not in handoff_start["params"], handoff_start["params"]


# ---- D2: Single-part and multi-part reasoning summary streaming and persistence


def _reasoning(env, tid, item_id, parts, summary, *, announce=False, raw=None):
    """Stream ordered reasoning parts and an independently supplied completion."""
    item = {"type": "reasoning", "id": item_id, "summary": [], "content": []}
    notify_turn(env, tid, "item/started", item=item)
    for index, deltas in enumerate(parts):
        if announce:
            notify_turn(env, tid, "item/reasoning/summaryPartAdded", itemId=item_id, summaryIndex=index)
        for delta in deltas:
            notify_turn(env, tid, "item/reasoning/summaryTextDelta", itemId=item_id, summaryIndex=index, delta=delta)
    if raw is not None:
        notify_turn(env, tid, "item/reasoning/textDelta", itemId=item_id, contentIndex=0, delta=raw)
    notify_turn(env, tid, "item/completed", item={**item, "summary": summary, "content": [raw] if raw is not None else []})


def test_d2_multipart_reasoning_summary_streams_and_persists_with_single_separator(tmp_path, monkeypatch):
    """D2: summaryPartAdded + summaryTextDelta across parts 0 and 1 emit single '\\n\\n' separator and persist exact text."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("plan [hold] [quiet]", [])
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 1)
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        _reasoning(env, tid, "r1", [["**Plan**"], ["Step 1", " and step 2"]], ["**Plan**", "Step 1 and step 2"], announce=True)
        release(env, tid)
        assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        return events

    events = run_codex(env, sid, scenario)
    thinking_deltas = [e for e in events if e.get("type") == "delta" and e.get("block") == "thinking"]
    assert "".join(e["text"] for e in thinking_deltas) == "**Plan**\n\nStep 1 and step 2", thinking_deltas
    # block_end follows the thinking deltas
    last_delta_idx = max(i for i, e in enumerate(events) if e.get("type") == "delta" and e.get("block") == "thinking")
    assert any(e.get("type") == "block_end" for e in events[last_delta_idx + 1 :]), events[last_delta_idx:]

    thinking_msgs = [
        e["message"]["text"] for e in events if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "thinking"
    ]
    assert thinking_msgs == ["**Plan**\n\nStep 1 and step 2"], thinking_msgs

    chat_thinking = [i["text"] for i in env.chat_items(sid) if i["kind"] == "thinking"]
    assert chat_thinking == ["**Plan**\n\nStep 1 and step 2"], chat_thinking


def test_d2_reasoning_omitted_part_added_empty_parts_and_fallback(tmp_path, monkeypatch):
    """D2: omitted summaryPartAdded still inserts '\\n\\n'; empty parts + raw textDelta emit nothing; empty completed summary falls back to streamed parts."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):

        # Turn 1: summaryPartAdded omitted, only summaryTextDelta index 0 -> 1
        await drv.send("turn1 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _reasoning(env, tid, "r-no-part-added", [["**Plan**"], ["Step 1"]], ["**Plan**", "Step 1"])
        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        ev1 = list(events)
        events.clear()

        # Turn 2: summaryPartAdded(0) + summaryPartAdded(1) + raw textDelta, NO summaryTextDelta, summary=[]
        await drv.send("turn2 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _reasoning(env, tid, "r-empty", [[], []], [], announce=True, raw="raw secret")
        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        ev2 = list(events)
        events.clear()

        # Turn 3: summaryTextDelta streamed parts 0 & 1, but item/completed has summary=[] -> fallback
        await drv.send("turn3 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        _reasoning(env, tid, "r-fallback", [["**Plan**"], ["Step 1", " and step 2"]], [])
        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        ev3 = list(events)
        return ev1, ev2, ev3

    ev1, ev2, ev3 = run_codex(env, sid, scenario)

    # Turn 1 checks
    d1 = [e["text"] for e in ev1 if e.get("type") == "delta" and e.get("block") == "thinking"]
    assert "".join(d1) == "**Plan**\n\nStep 1", d1
    m1 = [e["message"]["text"] for e in ev1 if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "thinking"]
    assert m1 == ["**Plan**\n\nStep 1"], m1

    # Turn 2 checks: nothing emitted for empty summary / raw reasoning
    assert [e for e in ev2 if e.get("type") == "delta" and e.get("block") == "thinking"] == []
    assert [e for e in ev2 if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "thinking"] == []

    # Turn 3 checks: fallback to streamed parts
    d3 = [e["text"] for e in ev3 if e.get("type") == "delta" and e.get("block") == "thinking"]
    assert "".join(d3) == "**Plan**\n\nStep 1 and step 2", d3
    m3 = [e["message"]["text"] for e in ev3 if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "thinking"]
    assert m3 == ["**Plan**\n\nStep 1 and step 2"], m3

    # Persisted chat items: exactly turn 1 and turn 3 (no record from turn 2)
    chat_thinking = [i["text"] for i in env.chat_items(sid) if i["kind"] == "thinking"]
    assert chat_thinking == ["**Plan**\n\nStep 1", "**Plan**\n\nStep 1 and step 2"], chat_thinking


def test_d2_two_reasoning_items_in_one_turn_stream_distinct_indices_and_persist_in_order(tmp_path, monkeypatch):
    """D2: two distinct reasoning items in one turn (separated by a tool call) stream indices 0 and 1 and persist as two thinking items."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("two thoughts [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        # reasoning-1 (two summary parts)
        _reasoning(env, tid, "reasoning-1", [["First A"], ["First B"]], ["First A", "First B"])

        # tool call in between
        cmd = {
            "type": "commandExecution",
            "id": "cmd-1",
            "status": "inProgress",
            "command": "ls",
            "cwd": str(env.cwd),
            "commandActions": [],
        }
        notify_turn(env, tid, "item/started", item=cmd)
        notify_turn(env, tid, "item/completed", item={**cmd, "status": "completed", "aggregatedOutput": "ok", "exitCode": 0})

        # reasoning-2 (two summary parts, fresh summaryIndex 0)
        _reasoning(env, tid, "reasoning-2", [["Second A"], ["Second B"]], ["Second A", "Second B"])

        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        return events

    events = run_codex(env, sid, scenario)
    by_index: dict[int, list[str]] = {}
    for e in events:
        if e.get("type") == "delta" and e.get("block") == "thinking":
            by_index.setdefault(e["index"], []).append(e["text"])
    assert sorted(by_index) == [0, 1], by_index
    assert "".join(by_index[0]) == "First A\n\nFirst B", by_index
    assert "".join(by_index[1]) == "Second A\n\nSecond B", by_index

    chat_thinking = [i["text"] for i in env.chat_items(sid) if i["kind"] == "thinking"]
    assert chat_thinking == ["First A\n\nFirst B", "Second A\n\nSecond B"], chat_thinking


def test_aborted_codex_streams_close_without_saving_and_interrupted_tail_flushes(tmp_path):
    """Only a stream with no successor can fall back to its partial text at turn end."""

    async def scenario():
        events = []
        driver = CodexDriver(events.append)
        driver.config = SessionConfig(session_id="session", cwd=str(tmp_path), serve_socket=tmp_path / "serve.sock")
        transcript = driver.state_path(".jsonl")
        transcript.parent.mkdir()
        driver.thread_id = "thread"
        loop = asyncio.get_running_loop()
        turn = driver.turn = Turn(loop.create_future(), id="steered")

        def observe(method, **params):
            driver.observe(method, {"threadId": "thread", "turnId": driver.turn.id, **params})

        def delta(item_id, text):
            observe("item/agentMessage/delta", itemId=item_id, delta=text)

        first_steer = {"type": "userMessage", "id": "steer-1", "content": []}
        second_steer = {"type": "userMessage", "id": "steer-2", "content": []}
        delta("aborted-1", "The full regression")
        observe("item/started", item=first_steer)
        assert turn.index == 1
        assert events[-1] == {"type": "block_end"}
        observe("item/completed", item=first_steer)
        delta("aborted-2", "The")
        observe("item/completed", item=second_steer)
        assert turn.index == 2
        assert events[-1] == {"type": "block_end"}

        observe("item/reasoning/summaryTextDelta", itemId="aborted-thinking", delta="Plan fragment")
        delta("final", "Final reply")
        assert turn.index == 3
        assert turn.reasoning_parts == {}
        assert events[-2:] == [{"type": "block_end"}, {"type": "delta", "block": "text", "index": 3, "text": "Final reply"}]
        observe("item/completed", item=second_steer)  # A duplicate cannot close the final stream.
        delta("aborted-1", "late fragment")
        assert turn.index == 3
        assert set(turn.streams) == {"final"}
        final = {"type": "agentMessage", "id": "final", "text": "Final reply"}
        observe("item/completed", item=final)
        observe("turn/completed", turn={"id": turn.id, "items": [first_steer, second_steer, final]})
        assert turn.index == 4
        assert turn.done.done()
        assert not turn.streams
        assert [event["message"]["text"] for event in events if event["type"] == "message"] == ["Final reply"]

        tail = driver.turn = Turn(loop.create_future(), id="interrupted")
        observe("item/completed", item=first_steer)
        delta("tail", "Interrupted tail")
        observe("turn/completed", turn={"id": tail.id, "status": "interrupted", "items": [first_steer]})
        assert tail.index == 1
        assert tail.done.done()
        assert not tail.streams
        assert [event["message"]["text"] for event in events if event["type"] == "message"] == ["Final reply", "Interrupted tail"]
        assert [
            (record["message"]["id"], record["message"]["content"][0]["text"])
            for record in map(json.loads, transcript.read_text().splitlines())
        ] == [("final", "Final reply"), ("tail", "Interrupted tail")]

    asyncio.run(scenario())


def test_background_subagent_and_superseded_completed_agent_messages_persist(tmp_path):
    """Background items do not drop live streams, and a later item/completed still saves."""

    async def scenario():
        events = []
        driver = CodexDriver(events.append)
        driver.config = SessionConfig(session_id="session", cwd=str(tmp_path), serve_socket=tmp_path / "serve.sock")
        transcript = driver.state_path(".jsonl")
        transcript.parent.mkdir()
        driver.thread_id = "thread"
        loop = asyncio.get_running_loop()
        turn = driver.turn = Turn(loop.create_future(), id="commentary-race")

        def observe(method, **params):
            driver.observe(method, {"threadId": "thread", "turnId": driver.turn.id, **params})

        # 1. Background SubAgentActivity arrives while commentary agentMessage is streaming.
        observe("item/agentMessage/delta", itemId="msg-1", delta="Cautiously ")
        subagent = {"type": "SubAgentActivity", "id": "subagent-completed-1"}
        observe("item/started", item=subagent)
        observe("item/completed", item=subagent)
        assert "msg-1" in turn.streams
        assert not any(event["type"] == "block_end" for event in events)
        observe("item/agentMessage/delta", itemId="msg-1", delta="optimistic.")
        msg1 = {"type": "agentMessage", "id": "msg-1", "text": "Cautiously optimistic."}
        observe("item/completed", item=msg1)

        # 2. Even if a main-thread steer closes a live stream early, a genuine item/completed still saves once.
        observe("item/agentMessage/delta", itemId="msg-2", delta="Overlapped")
        steer = {"type": "userMessage", "id": "steer-1", "content": []}
        observe("item/started", item=steer)
        assert "msg-2" not in turn.streams
        assert "msg-2" in turn.dropped_streams
        observe("item/agentMessage/delta", itemId="msg-2", delta=" late")
        assert not [e for e in events if e.get("text") == " late"]
        msg2 = {"type": "agentMessage", "id": "msg-2", "text": "Overlapped final."}
        observe("item/completed", item=msg2)
        observe("item/completed", item=msg2)  # Duplicate still ignored.

        # 3. Late item/completed for a dropped stream must not kill a newer active stream.
        observe("item/reasoning/summaryTextDelta", itemId="r-late", delta="Thinking")
        observe("item/agentMessage/delta", itemId="msg-3", delta="Hello ")
        assert "r-late" in turn.dropped_streams
        observe("item/completed", item={"type": "reasoning", "id": "r-late", "summary": ["Thinking"]})
        assert "msg-3" in turn.streams
        assert "msg-3" not in turn.dropped_streams
        observe("item/agentMessage/delta", itemId="msg-3", delta="world!")
        observe("turn/completed", turn={"id": turn.id, "status": "interrupted", "items": [msg1, steer, msg2]})

        assert [e["message"]["text"] for e in events if e["type"] == "message"] == [
            "Cautiously optimistic.",
            "Overlapped final.",
            "Thinking",
            "Hello world!",
        ]
        assert [
            (
                record["message"]["id"],
                record["message"]["content"][0]["text"]
                if "text" in record["message"]["content"][0]
                else record["message"]["content"][0]["thinking"],
            )
            for record in map(json.loads, transcript.read_text().splitlines())
        ] == [("msg-1", "Cautiously optimistic."), ("msg-2", "Overlapped final."), ("r-late", "Thinking"), ("msg-3", "Hello world!")]

    asyncio.run(scenario())


# ---- D3: Mid-turn user text and image follow-ups steer the active turn


@needs_screen
def test_d3_mid_turn_user_text_steers_active_turn_without_queue_or_duplicate(board):
    """D3: mid-turn user send calls turn/steer immediately with expectedTurnId, no interrupt, no waiting_behind, immediate non-duplicated chat."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "first [hold]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    st, sent = post(board, f"/api/sessions/{name}/send", {"text": "follow up"})
    assert st == 200, sent

    steers = wait_for(lambda: requests(board, "turn/steer", tid), 10, 0.05)
    assert steers and len(steers) == 1, steers
    steer_params = steers[0]["params"]
    assert steer_params["threadId"] == tid
    assert isinstance(steer_params["expectedTurnId"], str) and steer_params["expectedTurnId"]
    assert steer_params["input"] == [{"type": "text", "text": "follow up"}]
    assert requests(board, "turn/interrupt", tid) == []
    assert len(requests(board, "turn/start", tid)) == 1

    # Not queued behind active turn
    q_items = board.get_json(f"/api/sessions/{name}/queue")
    assert waiting_behind(q_items, sent["id"]) is None, q_items

    # Chat already shows follow up while turn is still running, without duplication
    assert wait_for(
        lambda: (
            [i["text"] for i in board.get_json(f"/api/sessions/{name}/chat")["items"] if i["kind"] == "user"]
            == ["first [hold]", "follow up"]
        ),
        10,
        0.05,
    ), board.get_json(f"/api/sessions/{name}/chat")["items"]
    assert board.board()["sessions"][name]["status"] == "busy"

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"
    user_texts = [i["text"] for i in board.get_json(f"/api/sessions/{name}/chat")["items"] if i["kind"] == "user"]
    assert user_texts == ["first [hold]", "follow up"], user_texts


@needs_screen
def test_d3_mid_turn_user_image_steers_and_unlinks_upload(board):
    """D3: mid-turn user send with image steers data URL part, unlinks uploaded file immediately, and records image in JSONL."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "first [hold]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    img_bytes = png((12, 34, 56))
    up_status, up_body = upload(board, name, img_bytes, "shot.png")
    assert up_status == 200, up_body
    up_path = Path(up_body["path"])
    assert up_path.exists()

    st, sent = post(board, f"/api/sessions/{name}/send", {"text": f"check this\n[image: {up_path}]"})
    assert st == 200, sent

    steers = wait_for(lambda: requests(board, "turn/steer", tid), 10, 0.05)
    assert steers and len(steers) == 1, steers
    expected_url = f"data:image/png;base64,{base64.b64encode(img_bytes).decode()}"
    assert steers[0]["params"]["input"] == [{"type": "text", "text": "check this"}, {"type": "image", "url": expected_url}], steers[0][
        "params"
    ]["input"]

    # Runner unlinks upload once send_with_ref returns
    assert wait_for(lambda: not up_path.exists(), 5, 0.05), f"upload {up_path} was not unlinked"

    # Chat/JSONL immediately shows steered user message with image, once
    def steered_user_items():
        return [i for i in board.get_json(f"/api/sessions/{name}/chat")["items"] if i["kind"] == "user"]

    assert wait_for(lambda: len(steered_user_items()) == 2, 10, 0.05), steered_user_items()
    users = steered_user_items()
    assert users[1]["text"] == "check this"
    assert len(users[1].get("images") or []) == 1

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"
    assert len(steered_user_items()) == 2


# ---- D4: Mid-turn peer messages and board alerts steer the active turn


def test_d4_mid_turn_peer_and_alert_steer_active_turn(tmp_path, monkeypatch):
    """D4: mid-turn peer() and alert call turn/steer with peer_block, record user blocks for ChatReader, and do not queue."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("work [hold]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        t1 = drv.turn.id
        events.clear()

        peer_meta = {"from": "lead", "kind": "ask", "id": "m12"}
        alert_meta = {"kind": "session"}
        await drv.peer("check CI", peer_meta)
        await drv.peer("lead stopped.", alert_meta)

        steers = requests(env, "turn/steer", tid)
        assert len(steers) == 2, steers
        assert steers[0]["params"] == {
            "threadId": tid,
            "expectedTurnId": t1,
            "input": [{"type": "text", "text": peer_block("check CI", peer_meta)}],
        }
        assert steers[1]["params"] == {
            "threadId": tid,
            "expectedTurnId": t1,
            "input": [{"type": "text", "text": peer_block("lead stopped.", alert_meta)}],
        }
        assert not any(e.get("type") == "input_queue" and e.get("items") for e in events), events

        # Rendered by ChatReader while turn is still open
        items = env.chat_items(sid)
        msgs = [i for i in items if i["kind"] == "message"]
        alerts = [i for i in items if i["kind"] == "alert"]
        assert len(msgs) == 1 and msgs[0]["text"] == "check CI" and msgs[0]["from"] == "lead" and msgs[0]["id"] == "m12", msgs
        assert len(alerts) == 1 and alerts[0]["text"] == "lead stopped." and alerts[0]["alert"] == "session", alerts

        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)

    run_codex(env, sid, scenario)


# ---- D5: Mid-turn send arriving while turn/start is still in flight; concurrent sends


@pytest.mark.parametrize(
    "start_signal, first, second",
    [
        pytest.param(None, "first [hold]", "second during start", id="steer"),
        pytest.param("fail-next-turn-start", "will fail", "second recovers [hold]", id="recover"),
        pytest.param("exit-on-turn-start", "first", "second", id="worker-dies"),
    ],
)
def test_d5_send_while_turn_start_in_flight(tmp_path, monkeypatch, start_signal, first, second):
    """D5: a concurrent send steers, recovers from start failure, or reports worker death."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        events.clear()
        hold_start = env.codex_out() / f"{tid}.hold-turn-start"
        hold_start.touch()
        if start_signal:
            (env.codex_out() / f"{tid}.{start_signal}").touch()

        await drv.send(first, [])
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 1)
        if not start_signal:
            assert drv.turn is not None and drv.turn.id is None
        second_task = asyncio.create_task(drv.send(second, []))
        await asyncio.sleep(0.05)
        if start_signal == "exit-on-turn-start":
            hold_start.unlink()
            with pytest.raises(DriverError, match="Codex is not running"):
                await asyncio.wait_for(second_task, timeout=5.0)
            return

        assert not second_task.done()
        hold_start.unlink()
        await asyncio.wait_for(second_task, timeout=5.0)
        if start_signal:
            assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 2)
            assert not any(e.get("type") == "status" and e.get("busy") is False for e in events), events
            assert not any(e.get("type") == "compact_context" for e in events), events
            assert requests(env, "turn/steer", tid) == []
        else:
            steers = requests(env, "turn/steer", tid)
            assert len(steers) == 1, steers
            assert steers[0]["params"]["expectedTurnId"] == drv.turn.id
            assert _input_text(steers[0]) == "second during start"
            assert len(requests(env, "turn/start", tid)) == 1

        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        if start_signal:
            assert any(e.get("type") == "status" and e.get("busy") is False and e.get("phase") == "idle" for e in events)

    run_codex(env, sid, scenario)


def test_d5_concurrent_sends_serialized_by_send_lock(tmp_path, monkeypatch):
    """D5: concurrent send() calls are serialized by _send_lock so turn/steer RPCs never overlap and fallback enqueues stay ordered."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("work [hold]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        # Delay each steer reply briefly so concurrent unsynchronized calls would overlap on wire
        (env.codex_out() / f"{tid}.steer-delay").write_text("0.08")
        t1 = asyncio.create_task(drv.send("steer-A", []))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(drv.send("steer-B", []))
        await asyncio.gather(t1, t2)

        assert observations(env, "steer-overlaps") == []
        steers = requests(env, "turn/steer", tid)
        assert [_input_text(r) for r in steers] == ["steer-A", "steer-B"]
        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)

    run_codex(env, sid, scenario)


# ---- D6: Multiple mid-turn steers and token usage accounting across steers


def test_d6_thread_usage_advance_segment_and_unsteered_id(tmp_path):
    """D6: ThreadUsage.advance_segment writes distinct id with incremental deltas per steer, resets on new turn, keeps unsteered id unchanged."""
    path = tmp_path / "codex-session.jsonl"
    usage = ThreadUsage(path)

    # Pre-steer update on turn t1
    usage.update(
        {
            "turnId": "t1",
            "tokenUsage": {"total": token_breakdown(1000, 800, 30), "last": token_breakdown(900, 700, 30), "modelContextWindow": 2000},
        },
        active=True,
        thread_id="th1",
        model="gpt-5.2-codex",
    )

    # Steer 1 -> advance_segment -> post-steer update on same turnId t1
    usage.advance_segment()
    usage.update(
        {
            "turnId": "t1",
            "tokenUsage": {"total": token_breakdown(1500, 1100, 80), "last": token_breakdown(1100, 800, 50), "modelContextWindow": 2000},
        },
        active=True,
        thread_id="th1",
        model="gpt-5.2-codex",
    )

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 2, records
    assert records[0]["message"]["id"] == "codex-usage-th1-t1"
    assert records[0]["message"]["usage"]["input_tokens"] == 200
    assert records[0]["message"]["usage"]["cache_read_input_tokens"] == 800
    assert records[0]["message"]["usage"]["output_tokens"] == 30

    assert records[1]["message"]["id"] == "codex-usage-th1-t1-1"
    assert records[1]["message"]["usage"]["input_tokens"] == 200
    assert records[1]["message"]["usage"]["cache_read_input_tokens"] == 300
    assert records[1]["message"]["usage"]["output_tokens"] == 50

    counter = UsageCounter()
    for rec in records:
        counter.add(rec)
    assert counter.result()["tokens"] == {"input": 400, "output": 80, "cache_read": 1100, "cache_write_5m": 0, "cache_write_1h": 0}

    # New unsteered turn t2 resets segment counter back to 0 (no '-1' suffix)
    usage.update(
        {
            "turnId": "t2",
            "tokenUsage": {"total": token_breakdown(1700, 1200, 100), "last": token_breakdown(500, 300, 20), "modelContextWindow": 2000},
        },
        active=True,
        thread_id="th1",
        model="gpt-5.2-codex",
    )
    all_records = [json.loads(line) for line in path.read_text().splitlines()]
    assert all_records[2]["message"]["id"] == "codex-usage-th1-t2"


@needs_screen
def test_d6_multiple_steers_and_usage_api_zero_double_counting(board):
    """D6: two mid-turn steers arrive in order, record both in JSONL, and GET /usage + /chat match native cumulative total with zero double-counting."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "work [hold]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    # Pre-steer usage total=(1000, 800, 30)
    codex_op(board, tid, {"op": "usage", "total": [1000, 800, 30], "last": [900, 700, 30]})
    expected_pre = {"input": 200, "cache_read": 800, "output": 30, "cache_write_5m": 0, "cache_write_1h": 0}
    assert wait_for(lambda: board.get_json(f"/api/sessions/{name}/usage")["total"]["tokens"] == expected_pre, 10, 0.05), board.get_json(
        f"/api/sessions/{name}/usage"
    )

    # Steer 1
    send(board, name, "steer one")
    assert wait_for(lambda: len(requests(board, "turn/steer", tid)) == 1, 10, 0.05)

    # Post-steer usage total=(1500, 1100, 80)
    codex_op(board, tid, {"op": "usage", "total": [1500, 1100, 80], "last": [1100, 800, 50]})

    # Steer 2
    send(board, name, "steer two")
    assert wait_for(lambda: len(requests(board, "turn/steer", tid)) == 2, 10, 0.05)

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"

    steers = requests(board, "turn/steer", tid)
    assert [_input_text(r) for r in steers] == ["steer one", "steer two"]

    expected_total = {"input": 400, "cache_read": 1100, "output": 80, "cache_write_5m": 0, "cache_write_1h": 0}
    assert wait_for(lambda: board.get_json(f"/api/sessions/{name}/usage")["total"]["tokens"] == expected_total, 10, 0.05), board.get_json(
        f"/api/sessions/{name}/usage"
    )

    items = board.get_json(f"/api/sessions/{name}/chat")["items"]
    assert [i["text"] for i in items if i["kind"] == "user"] == ["work [hold]", "steer one", "steer two"]
    turns = [i for i in items if i["kind"] == "turn"]
    assert len(turns) == 2, turns
    assert [t["tokens"] for t in turns] == [1030, 550], turns


# ---- D7: Fallback to queue when turn/steer is rejected; transport failure raises DriverError


@pytest.mark.parametrize("rpc_msg", ["no active turn to steer", "expected active turn t1", "turn mismatch"])
def test_d7_steer_race_with_turn_completion_falls_back_cleanly(tmp_path, monkeypatch, rpc_msg):
    """D7: turn/steer race error (no active turn / expected active turn / turn mismatch) emits no error or spurious idle and delivers in a new turn/start."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("first [hold]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        events.clear()

        (env.codex_out() / f"{tid}.steer-error.json").write_text(
            json.dumps({"code": -32600, "message": rpc_msg, "complete_first": True, "once": True})
        )

        await drv.send_with_ref("race followup [hold]", [], "u2")
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 2)

        assert not any(e.get("type") == "error" for e in events), events
        # Busy stayed True through the fallback (no spurious idle or compact_context before Turn 2 releases)
        assert not any(e.get("type") == "status" and e.get("busy") is False for e in events), events
        assert not any(e.get("type") == "compact_context" for e in events), events
        assert any(e.get("type") == "input_queue" and e.get("items") == [{"kind": "user", "ref": "u2"}] for e in events), events
        assert [_input_text(r) for r in requests(env, "turn/start", tid)] == ["first [hold]", "race followup [hold]"]

        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)

    run_codex(env, sid, scenario)


@pytest.mark.parametrize(
    "err_cfg",
    [
        {
            "code": -32600,
            "message": "active turn is not steerable",
            "data": {"codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}}},
        },
        {"code": -32600, "message": "cannot steer a review turn"},
        {"code": -32601, "message": "Method not found"},
    ],
    ids=["activeTurnNotSteerable", "cannot_steer_msg", "method_not_found"],
)
def test_d7_non_steerable_or_unsupported_queues_fifo_preserves_phase_and_resets_next_turn(tmp_path, monkeypatch, err_cfg):
    """D7: non-steerable/unsupported turn/steer flips turn.steerable=False, keeps phase, queues FIFO without second steer, drains cleanly, and resets steerable=True next turn."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("first [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        # Put active turn into retrying phase to prove fallback enqueue does not clobber phase/detail
        notify_turn(env, tid, "error", willRetry=True, error={"message": "Reconnecting... 1/5"})
        assert await _wait_async(lambda: drv.phase == "retrying")

        err_file = env.codex_out() / f"{tid}.steer-error.json"
        err_file.write_text(json.dumps(err_cfg))

        await drv.send_with_ref("q1", [], "u2")
        assert drv.turn.steerable is False
        assert drv.phase == "retrying" and drv.phase_detail == "Reconnecting... 1/5"
        assert not any(e.get("type") == "error" for e in events), events

        # Second send while same turn active does NOT call turn/steer again
        await drv.send_with_ref("q2", [], "u3")
        assert len(requests(env, "turn/steer", tid)) == 1

        q_events = [e["items"] for e in events if e.get("type") == "input_queue"]
        assert q_events[-1] == [{"kind": "user", "ref": "u2"}, {"kind": "user", "ref": "u3"}], q_events

        # Verify drain_queued_inputs() returns and clears FIFO
        drained = drv.drain_queued_inputs()
        assert drained == [{"kind": "user", "ref": "u2"}, {"kind": "user", "ref": "u3"}], drained
        assert drv.drain_queued_inputs() == []

        # Re-queue two new items to verify sequential delivery & steerable=True reset on next turn
        await drv.send_with_ref("next [hold]", [], "u4")
        await drv.send_with_ref("after next", [], "u5")
        assert len(requests(env, "turn/steer", tid)) == 1

        err_file.unlink()
        release(env, tid)
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 2)
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        assert drv.turn.steerable is True

        # Queue still has u5, so let u4 finish and u5 start, then verify a turn with empty queue steers!
        release(env, tid)
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 3)
        assert await _wait_async(lambda: drv.busy is False)

        # Turn 4 (fresh steerable turn): mid-turn send DOES steer
        await drv.send("fresh [hold]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        await drv.send("steered on fresh", [])
        assert len(requests(env, "turn/steer", tid)) == 2
        assert _input_text(requests(env, "turn/steer", tid)[1]) == "steered on fresh"
        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)

    run_codex(env, sid, scenario)


@needs_screen
def test_d7_non_steerable_board_queue_and_upload_preservation(board):
    """D7: queued sends behind a non-steerable Codex turn expose waiting_behind on GET /queue and keep upload files until popped."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "compact [hold] [non-steerable]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    st1, u1 = post(board, f"/api/sessions/{name}/send", {"text": "queued first"})
    assert st1 == 200, u1

    up_st, up_body = upload(board, name, png((99, 88, 77)), "queued.png")
    assert up_st == 200, up_body
    up_path = Path(up_body["path"])
    st2, u2 = post(board, f"/api/sessions/{name}/send", {"text": f"queued img\n[image: {up_path}]"})
    assert st2 == 200, u2

    assert wait_for(lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), u2["id"]) == [("user", u1["id"])], 10, 0.05), (
        board.get_json(f"/api/sessions/{name}/queue")
    )
    # Upload file stays on disk while queued behind active turn
    assert up_path.exists()
    assert len(requests(board, "turn/steer", tid)) == 1

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"
    assert wait_for(lambda: not up_path.exists(), 5, 0.05)
    assert [_input_text(r) for r in requests(board, "turn/start", tid)] == ["compact [hold] [non-steerable]", "queued first", "queued img"]


def test_d7_steer_transport_timeout_and_disconnect_raise_driver_error_and_idle(tmp_path, monkeypatch):
    """D7: transport timeout or disconnect during turn/steer raises DriverError, and if Turn 1 already finished with empty queue, transitions to idle."""
    monkeypatch.setattr(codex_mod, "RPC_SECONDS", 0.3)

    # Case 1: timeout after Turn 1 finishes -> raises DriverError AND transitions cleanly to idle
    env1 = CodexDriverEnv(tmp_path / "timeout", monkeypatch)
    sid1 = str(uuid.uuid4())

    async def timeout_case():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env1.config(sid1)):
            tid = codex_id(env1, sid1)
            await drv.send("first [hold]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

            (env1.codex_out() / f"{tid}.steer-error.json").write_text(json.dumps({"complete_first": True, "hang": True, "once": True}))

            with pytest.raises(DriverError) as exc_info:
                await drv.send("lost steer", [])
            assert not isinstance(exc_info.value, RpcError)
            assert await _wait_async(lambda: drv.busy is False and drv.phase == "idle")
            assert any(e.get("type") == "status" and e.get("busy") is False and e.get("phase") == "idle" for e in events)

    asyncio.run(timeout_case())

    # Case 2: app-server disconnects during turn/steer -> raises DriverError
    env2 = CodexDriverEnv(tmp_path / "disconnect", monkeypatch)
    sid2 = str(uuid.uuid4())

    async def disconnect_case():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env2.config(sid2)):
            tid = codex_id(env2, sid2)
            await drv.send("first [hold]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

            (env2.codex_out() / f"{tid}.steer-error.json").write_text(json.dumps({"disconnect": True, "once": True}))

            with pytest.raises(DriverError) as exc_info:
                await drv.send("disconnected steer", [])
            assert not isinstance(exc_info.value, RpcError)

    asyncio.run(disconnect_case())


# ---- D8: interrupt() disables steering on the interrupted turn


def test_d8_interrupt_disables_steering_so_followup_queues_for_next_turn(tmp_path, monkeypatch):
    """D8: interrupt() sets turn.steerable=False before sending turn/interrupt so a send during interrupt queues for the next turn/start."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):
        await drv.send("work [hold]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        hold_int = env.codex_out() / f"{tid}.hold-interrupt"
        hold_int.touch()

        int_task = asyncio.create_task(drv.interrupt())
        assert await _wait_async(lambda: len(requests(env, "turn/interrupt", tid)) == 1)
        assert drv.turn is not None and drv.turn.steerable is False

        await drv.send("after interrupt", [])
        assert requests(env, "turn/steer", tid) == []

        hold_int.unlink()
        await asyncio.wait_for(int_task, timeout=5.0)
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 2)
        assert await _wait_async(lambda: drv.busy is False)

        assert requests(env, "turn/steer", tid) == []
        assert [_input_text(r) for r in requests(env, "turn/start", tid)] == ["work [hold]", "after interrupt"]

    run_codex(env, sid, scenario)


# ---- D9: Boundary inputs: empty send, stopped worker, handoff mode


def test_d9_empty_send_stopped_worker_and_handoff_mode(tmp_path, monkeypatch):
    """D9: empty send is a no-op; send before start or after stop raises DriverError('Codex is not running'); handoff never calls turn/steer."""
    env = CodexDriverEnv(tmp_path, monkeypatch)

    async def scenario():
        # Not started -> DriverError
        unstarted = CodexDriver(lambda _: None)
        with pytest.raises(DriverError, match="Codex is not running"):
            await unstarted.send("hi", [])

        # Empty send (idle and mid-turn) -> no-op
        sid = str(uuid.uuid4())
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)
            before_idle_records = len(env.jsonl_records(sid))
            await drv.send("", [])
            assert requests(env, "turn/start", tid) == []
            assert len(env.jsonl_records(sid)) == before_idle_records
            assert not any(e.get("type") == "input_queue" for e in events)

            await drv.send("work [hold]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
            before_records = len(env.jsonl_records(sid))
            events.clear()
            await drv.send("", [])
            assert requests(env, "turn/steer", tid) == []
            assert len(env.jsonl_records(sid)) == before_records
            assert not any(e.get("type") == "input_queue" for e in events)

            release(env, tid)
            assert await _wait_async(lambda: drv.busy is False)

        # After stop -> DriverError
        with pytest.raises(DriverError, match="Codex is not running"):
            await drv.send("hi", [])

        # Handoff mode -> never calls turn/steer
        h_sid = str(uuid.uuid4())
        h_events: list[dict] = []
        h_drv = CodexDriver(h_events.append)
        async with running_driver(h_drv, env.config(h_sid, handoff=True)):
            h_tid = codex_id(env, h_sid)
            await h_drv.send("handoff [hold]", [])
            assert await _wait_async(lambda: h_drv.turn is not None and h_drv.turn.id is not None)
            await h_drv.send("extra during handoff", [])
            assert requests(env, "turn/steer", h_tid) == []
            release(env, h_tid)
            assert await _wait_async(lambda: len(requests(env, "turn/start", h_tid)) == 2)
            assert await _wait_async(lambda: h_drv.busy is False)
            assert requests(env, "turn/steer", h_tid) == []

    asyncio.run(scenario())


# ---- D11: Codex error notification with willRetry: true emits status phase: "retrying"


def test_d11_format_error_detail_rules():
    """D11: format_error_detail collapses whitespace, appends unique details/HTTP code, ignores bool status, truncates to max_chars, and applies fallbacks."""
    assert ERROR_DETAIL_CHARS == 200

    # Message + additionalDetails containing status code -> no duplicate (HTTP 502)
    assert (
        format_error_detail(
            {
                "message": "Reconnecting... 1/5",
                "additionalDetails": "upstream 502",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 502}},
            }
        )
        == "Reconnecting... 1/5: upstream 502"
    )

    # Status code not yet in text -> appended as " (HTTP 502)"
    assert (
        format_error_detail(
            {
                "message": "Reconnecting... 1/5",
                "additionalDetails": "connection reset",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 502}},
            }
        )
        == "Reconnecting... 1/5: connection reset (HTTP 502)"
    )

    # Direct httpStatusCode on codexErrorInfo
    assert format_error_detail({"message": "Rate limited", "codexErrorInfo": {"httpStatusCode": 429}}) == "Rate limited (HTTP 429)"

    # Bool httpStatusCode ignored
    assert format_error_detail({"message": "Weird status", "codexErrorInfo": {"httpStatusCode": True}}) == "Weird status"

    # additionalDetails already a substring of message -> not duplicated
    assert format_error_detail({"message": "Upstream timeout occurred", "additionalDetails": "timeout"}) == "Upstream timeout occurred"

    # Blank message falls back to codexErrorInfo string or first dict key, else fallback
    assert format_error_detail({"message": "  ", "codexErrorInfo": "responseStreamDisconnected"}) == "responseStreamDisconnected"
    assert (
        format_error_detail({"message": "", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}})
        == "httpConnectionFailed (HTTP 503)"
    )
    assert format_error_detail({"message": ""}) == "retrying"
    assert format_error_detail(None) == "retrying"
    assert format_error_detail({}, fallback="Codex error") == "Codex error"
    assert format_error_detail({}, fallback="") == ""

    # Whitespace/newlines collapsed and truncated to max_chars
    long_msg = "line1\n\tline2\r\n" + ("x" * 300)
    res = format_error_detail({"message": long_msg})
    assert "\n" not in res and "\r" not in res and "\t" not in res
    assert len(res) <= ERROR_DETAIL_CHARS
    assert res.startswith("line1 line2 ")
    assert len(format_error_detail({"message": "a" * 50}, max_chars=20)) <= 20


def test_d11_retrying_error_notification_emits_status_only_and_filters_ids(tmp_path, monkeypatch):
    """D11: error(willRetry=true) emits status phase='retrying' with formatted detail, no error/notice, accepts turn.id=None, and ignores mismatched threadId/turnId."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):

        # While turn.id is None (turn/start in flight), error(willRetry=true) is accepted
        hold_start = env.codex_out() / f"{tid}.hold-turn-start"
        hold_start.touch()
        await drv.send("work [hold] [quiet]", [])
        assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 1)
        assert drv.turn is not None and drv.turn.id is None

        notify_turn(env, tid, "error", turnId=None, willRetry=True, error={"message": "Connecting... 1/5"})
        assert await _wait_async(lambda: drv.phase == "retrying" and drv.phase_detail == "Connecting... 1/5")

        # Release turn/start; now turn.id is assigned
        hold_start.unlink()
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

        # Matching threadId & turnId
        notify_turn(
            env,
            tid,
            "error",
            willRetry=True,
            error={
                "message": "Reconnecting... 1/5",
                "additionalDetails": "upstream 502",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 502}},
            },
        )
        assert await _wait_async(lambda: drv.phase_detail == "Reconnecting... 1/5: upstream 502")

        # Second retry notification updates detail
        notify_turn(env, tid, "error", willRetry=True, error={"message": "Reconnecting... 2/5"})
        assert await _wait_async(lambda: drv.phase_detail == "Reconnecting... 2/5")

        # Mismatched threadId and mismatched turnId are ignored
        before_count = len(events)
        notify_turn(env, tid, "error", threadId="other-thread", willRetry=True, error={"message": "wrong thread"})
        notify_turn(env, tid, "error", turnId="other-turn", willRetry=True, error={"message": "wrong turn"})
        await asyncio.sleep(0.05)
        assert len(events) == before_count
        assert drv.phase_detail == "Reconnecting... 2/5"

        release(env, tid)
        assert await _wait_async(lambda: drv.busy is False)
        return events

    events = run_codex(env, sid, scenario)
    assert not any(e.get("type") == "error" for e in events), events
    assert not any(i["kind"] == "notice" for i in env.chat_items(sid))

    retrying_statuses = [e for e in events if e.get("type") == "status" and e.get("phase") == "retrying"]
    assert retrying_statuses == [
        {"type": "status", "busy": True, "phase": "retrying", "detail": "Connecting... 1/5"},
        {"type": "status", "busy": True, "phase": "retrying", "detail": "Reconnecting... 1/5: upstream 502"},
        {"type": "status", "busy": True, "phase": "retrying", "detail": "Reconnecting... 2/5"},
    ], retrying_statuses


@needs_screen
def test_d11_retrying_creates_no_session_error_alert_attention_or_notice_and_preserves_since(board):
    """D11: transient retries update live activity without logging session_error, user alerts, attention error tag, or chat notice, and keep phase_since."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "work [hold] [quiet]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    notify_turn(board, tid, "error", willRetry=True, error={"message": "Reconnecting... 1/5"})
    b1 = board.wait_board(lambda b: (b["sessions"][name].get("activity") or {}).get("phase") == "retrying", timeout=10)
    act1 = b1["sessions"][name]["activity"]
    assert act1["detail"] == "Reconnecting... 1/5", act1
    first_since = act1["since"]
    assert first_since, act1

    time.sleep(0.05)
    notify_turn(board, tid, "error", willRetry=True, error={"message": "Reconnecting... 2/5"})
    b2 = board.wait_board(lambda b: (b["sessions"][name].get("activity") or {}).get("detail") == "Reconnecting... 2/5", timeout=10)
    act2 = b2["sessions"][name]["activity"]
    assert act2["phase"] == "retrying"
    assert act2["since"] == first_since, (act1, act2)

    # No session_error, no user alert, no error attention tag, no notice in chat
    assert events_of(board, "session_error") == []
    assert events_of(board, "user_alert") == []
    assert not any(tag.get("kind") == "error" for tag in b2["sessions"][name].get("attention") or [])
    assert not any(i["kind"] == "notice" for i in board.get_json(f"/api/sessions/{name}/chat")["items"])

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"


# ---- D12: Clearing phase: "retrying" on progress, turn start, or completion; tool phase tracking


def test_d12_retrying_clears_on_every_forward_progress_notification_and_tracks_tool_phase(tmp_path, monkeypatch):
    """D12: all 7 forward-progress notifications clear retrying to model (or tool when open); tools emit tool/model; mid-turn send preserves phase; completion/interrupt/stop go idle."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            tid = codex_id(env, sid)
            await drv.send("work [hold] [quiet]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)

            async def enter_retrying(msg: str):
                notify_turn(env, tid, "error", willRetry=True, error={"message": msg})
                assert await _wait_async(lambda: drv.phase == "retrying" and drv.phase_detail == msg)

            # 1. Each of the 7 forward-progress notifications clears retrying -> model (no open tools)
            progress_ops = [
                (
                    "agent_delta",
                    {
                        "op": "notify",
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "a-prog", "delta": "hi"},
                    },
                ),
                (
                    "summary_part_added",
                    {
                        "op": "notify",
                        "method": "item/reasoning/summaryPartAdded",
                        "params": {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "r-prog", "summaryIndex": 0},
                    },
                ),
                (
                    "summary_text_delta",
                    {
                        "op": "notify",
                        "method": "item/reasoning/summaryTextDelta",
                        "params": {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "r-prog", "summaryIndex": 0, "delta": "step"},
                    },
                ),
                (
                    "raw_text_delta",
                    {
                        "op": "notify",
                        "method": "item/reasoning/textDelta",
                        "params": {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": "r-prog", "contentIndex": 0, "delta": "raw"},
                    },
                ),
                (
                    "item_started",
                    {
                        "op": "notify",
                        "method": "item/started",
                        "params": {
                            "threadId": "__SELF__",
                            "turnId": "__TURN__",
                            "item": {"type": "agentMessage", "id": "a-prog2", "text": ""},
                        },
                    },
                ),
                (
                    "item_completed",
                    {
                        "op": "notify",
                        "method": "item/completed",
                        "params": {
                            "threadId": "__SELF__",
                            "turnId": "__TURN__",
                            "item": {"type": "agentMessage", "id": "a-prog2", "text": "ok"},
                        },
                    },
                ),
                ("token_usage", {"op": "usage", "total": [100, 0, 10], "last": [100, 0, 10]}),
            ]
            for label, op in progress_ops:
                await enter_retrying(f"retry-{label}")
                events.clear()
                codex_op(env, tid, op)
                assert await _wait_async(lambda: drv.phase == "model" and drv.phase_detail is None), label
                statuses = events_of_type(events, "status")
                assert statuses[-1] == {"type": "status", "busy": True, "phase": "model"}, (label, statuses)
                assert "detail" not in statuses[-1]

            # 2. Tool phase tracking: start_tool -> tool, retrying during open tool -> progress restores tool, finish_tool -> model
            events.clear()
            cmd = {
                "type": "commandExecution",
                "id": "cmd-track",
                "status": "inProgress",
                "command": "echo hi",
                "cwd": str(env.cwd),
                "commandActions": [],
            }
            notify_turn(env, tid, "item/started", item=cmd)
            assert await _wait_async(lambda: drv.phase == "tool")
            assert {"type": "status", "busy": True, "phase": "tool"} in events

            # Mid-turn send while in tool phase must NOT clobber phase back to model
            await drv.send("steer during tool", [])
            assert drv.phase == "tool"

            await enter_retrying("retry-during-tool")
            # Mid-turn send while retrying must NOT clobber phase back to model
            await drv.send("steer during retry", [])
            assert drv.phase == "retrying" and drv.phase_detail == "retry-during-tool"

            # Forward progress while tool is still open restores phase="tool"
            events.clear()
            codex_op(env, tid, {"op": "usage", "total": [200, 0, 20], "last": [100, 0, 10]})
            assert await _wait_async(lambda: drv.phase == "tool" and drv.phase_detail is None)
            statuses = events_of_type(events, "status")
            assert statuses[-1] == {"type": "status", "busy": True, "phase": "tool"}, statuses

            # Finishing tool restores phase="model"
            events.clear()
            notify_turn(env, tid, "item/completed", item={**cmd, "status": "completed", "aggregatedOutput": "hi", "exitCode": 0})
            assert await _wait_async(lambda: drv.phase == "model")
            assert {"type": "status", "busy": True, "phase": "model"} in events

            # 3. Completion clears to idle
            await enter_retrying("retry-before-complete")
            release(env, tid)
            assert await _wait_async(lambda: drv.busy is False and drv.phase == "idle" and drv.phase_detail is None)

            # 4. Interrupt clears to idle
            await drv.send("interrupt me [hold] [quiet]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
            await enter_retrying("retry-before-interrupt")
            await drv.interrupt()
            assert await _wait_async(lambda: drv.busy is False and drv.phase == "idle" and drv.phase_detail is None)

            # 5. Stale phase reset at start of next turn (queue while retrying, finish -> new turn resets to model)
            await drv.send("nonsteer [hold] [quiet] [non-steerable]", [])
            assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
            await enter_retrying("retry-before-queued-turn")
            await drv.send("queued next [hold] [quiet]", [])
            release(env, tid)
            assert await _wait_async(lambda: len(requests(env, "turn/start", tid)) == 4)
            assert await _wait_async(lambda: drv.phase == "model" and drv.phase_detail is None)

        assert drv.busy is False and drv.phase == "idle" and drv.phase_detail is None

    asyncio.run(scenario())


# ---- D13: Codex error notification with willRetry: false


def test_d13_non_retryable_error_in_turn_deduped_and_outside_turn_immediate(tmp_path, monkeypatch):
    """D13: willRetry=false during turn stores error_text without emitting until turn/completed(failed) emits one error; outside turn emits immediately."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())

    async def scenario(drv, tid, events):

        # Case 1: in-turn error(willRetry=false) + turn/completed(failed, error=None) -> single error using turn.error_text
        await drv.send("fail1 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        notify_turn(env, tid, "error", willRetry=False, error={"message": "context limit exceeded"})
        await asyncio.sleep(0.05)
        assert events_of_type(events, "error") == []
        codex_op(env, tid, {"op": "fail_turn", "error": None})
        assert await _wait_async(lambda: drv.busy is False)
        errs1 = events_of_type(events, "error")
        assert errs1 == [{"type": "error", "text": "context limit exceeded"}], errs1
        events.clear()

        # Case 2: in-turn error(willRetry=false) + turn/completed(failed, error={"message": "final error"}) -> single error using completed error
        await drv.send("fail2 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        notify_turn(env, tid, "error", willRetry=False, error={"message": "earlier detail"})
        await asyncio.sleep(0.03)
        codex_op(env, tid, {"op": "fail_turn", "error": {"message": "final error"}})
        assert await _wait_async(lambda: drv.busy is False)
        errs2 = events_of_type(events, "error")
        assert errs2 == [{"type": "error", "text": "final error"}], errs2
        events.clear()

        # Case 3: turn/completed(failed, error=None) with no prior error -> "Codex turn failed"
        await drv.send("fail3 [hold] [quiet]", [])
        assert await _wait_async(lambda: drv.turn is not None and drv.turn.id is not None)
        codex_op(env, tid, {"op": "fail_turn", "error": None})
        assert await _wait_async(lambda: drv.busy is False)
        errs3 = events_of_type(events, "error")
        assert errs3 == [{"type": "error", "text": "Codex turn failed"}], errs3
        events.clear()

        # Case 4: outside an active turn (self.turn is None) -> emits immediately, empty dict falls back to "Codex error"
        assert drv.turn is None
        codex_op(
            env,
            tid,
            {
                "op": "notify",
                "method": "error",
                "params": {"threadId": "__SELF__", "willRetry": False, "error": {"message": "auth expired"}},
            },
        )
        assert await _wait_async(lambda: len(events_of_type(events, "error")) == 1)
        assert events_of_type(events, "error") == [{"type": "error", "text": "auth expired"}]

        events.clear()
        codex_op(env, tid, {"op": "notify", "method": "error", "params": {"threadId": "__SELF__", "willRetry": False, "error": {}}})
        assert await _wait_async(lambda: len(events_of_type(events, "error")) == 1)
        assert events_of_type(events, "error") == [{"type": "error", "text": "Codex error"}]

    run_codex(env, sid, scenario)


# ---- D14: Agent-neutral propagation through Runner, RunnerLink, SSE /live, doing.phase_activity, Server.activity, auto_reload


def test_d14_doing_phase_activity_retry_override_and_idle_waiting_guards():
    """D14: doing.phase_activity returns retrying phase/detail/since when busy, falls back since to turn.call_start/base, and ignores retry on idle/waiting."""
    chat_reader = ChatReader()
    chat_reader.add({"type": "user", "timestamp": TS_BASE, "message": {"content": [{"type": "text", "text": "go"}]}})
    turn = doing.TurnWatch()
    turn.call_start = "2026-12-12T10:00:02.000Z"
    now = epoch("2026-12-12T10:00:10.000Z")
    retry_since = "2026-12-12T10:00:05.000Z"

    busy_act = doing.phase_activity(chat_reader, turn, [], "busy", TS_BASE, now, retry=("Reconnecting... 1/5", retry_since))
    assert busy_act["phase"] == "retrying", busy_act
    assert busy_act["detail"] == "Reconnecting... 1/5", busy_act
    assert busy_act["since"] == retry_since, busy_act

    # Fallback since -> turn.call_start when retry[1] is None
    busy_fallback = doing.phase_activity(chat_reader, turn, [], "busy", TS_BASE, now, retry=("Reconnecting... 2/5", None))
    assert busy_fallback["phase"] == "retrying"
    assert busy_fallback["detail"] == "Reconnecting... 2/5"
    assert busy_fallback["since"] == turn.call_start

    # Idle ignores retry
    idle_act = doing.phase_activity(chat_reader, turn, [], "idle", TS_BASE, now, retry=("Reconnecting... 1/5", retry_since))
    assert idle_act["phase"] == "idle", idle_act

    # Waiting keeps waiting_input
    waiting_act = doing.phase_activity(chat_reader, turn, [], "waiting", TS_BASE, now, retry=("Reconnecting... 1/5", retry_since))
    assert waiting_act["phase"] == "waiting_input", waiting_act


def test_d14_runner_link_subscribe_status_updates_and_backwards_compat(tmp_path):
    """D14: RunnerLink restores phase/phase_detail/phase_since from subscribe (defaulting older runners), preserves phase_since across retrying updates, and publishes detail to SSE."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    sid_new = str(uuid.uuid4())
    sid_old = str(uuid.uuid4())

    async def scenario():
        # 1. Modern runner with retrying subscribe + status updates + disconnect
        sock1 = socket_of(cfg, sid_new)
        writer_holder: list[asyncio.StreamWriter] = []
        sub_done = asyncio.Event()

        async def subscribe(reader, writer, ready, **fields):
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    req = json.loads(line)
                    if req.get("op") == "subscribe":
                        writer_holder.append(writer)
                        reply = {
                            "type": "reply",
                            "op": "subscribe",
                            "ok": True,
                            "busy": True,
                            "questions": [],
                            "rate_limits": [],
                            "background_tasks": [],
                            "last_error": None,
                            **fields,
                        }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        ready.set()
                        await asyncio.sleep(30)
                        return
                    reply = {"type": "reply", "op": req.get("op"), "ok": True, "context": None}
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                writer.close()

        async def handle_modern(reader, writer):
            await subscribe(reader, writer, sub_done, phase="retrying", phase_detail="Reconnecting... 1/5", phase_since=TS_BASE)

        srv1 = await asyncio.start_unix_server(handle_modern, path=str(sock1))
        sse_q: asyncio.Queue = asyncio.Queue()
        server.live.setdefault(sid_new, set()).add(sse_q)
        link = RunnerLink(server, sid_new)
        try:
            await asyncio.wait_for(sub_done.wait(), timeout=5.0)
            assert await _wait_async(lambda: link.connected), "RunnerLink did not connect"
            assert link.phase == "retrying", (link.phase, getattr(link, "phase_detail", None))
            assert link.phase_detail == "Reconnecting... 1/5"
            assert link.phase_since == TS_BASE

            # Drain any initial listener events
            while not sse_q.empty():
                sse_q.get_nowait()

            # Second retrying status preserves phase_since and publishes detail to SSE
            w = writer_holder[0]
            w.write((json.dumps({"type": "status", "busy": True, "phase": "retrying", "detail": "Reconnecting... 2/5"}) + "\n").encode())
            await w.drain()
            ev1 = await asyncio.wait_for(sse_q.get(), timeout=5.0)
            assert ev1["type"] == "status" and ev1["phase"] == "retrying" and ev1["detail"] == "Reconnecting... 2/5", ev1
            assert link.phase_detail == "Reconnecting... 2/5"
            assert link.phase_since == TS_BASE

            # Leaving retrying clears phase_detail & phase_since and omits detail on SSE
            w.write((json.dumps({"type": "status", "busy": True, "phase": "model"}) + "\n").encode())
            await w.drain()
            ev2 = await asyncio.wait_for(sse_q.get(), timeout=5.0)
            assert ev2["type"] == "status" and ev2["phase"] == "model" and "detail" not in ev2, ev2
            assert link.phase == "model" and link.phase_detail is None and link.phase_since is None

            # Re-enter retrying then disconnect -> clears phase_detail & phase_since
            w.write((json.dumps({"type": "status", "busy": True, "phase": "retrying", "detail": "Retry again"}) + "\n").encode())
            await w.drain()
            assert await _wait_async(lambda: link.phase == "retrying" and link.phase_detail == "Retry again")
            w.close()
            assert await _wait_async(lambda: not link.connected and link.phase_detail is None and link.phase_since is None)
        finally:
            link.stop()
            server.live.pop(sid_new, None)
            srv1.close()

        # 2. Older runner omitting phase/phase_detail/phase_since on subscribe
        sock2 = socket_of(cfg, sid_old)
        sub_old_done = asyncio.Event()

        async def handle_old(reader, writer):
            await subscribe(reader, writer, sub_old_done)

        srv2 = await asyncio.start_unix_server(handle_old, path=str(sock2))
        link2 = RunnerLink(server, sid_old)
        try:
            await asyncio.wait_for(sub_old_done.wait(), timeout=5.0)
            assert await _wait_async(lambda: link2.connected)
            assert link2.phase == "model"
            assert link2.phase_detail is None
            assert link2.phase_since is None
        finally:
            link2.stop()
            srv2.close()

    asyncio.run(scenario())


def test_d14_runner_prints_retrying_screen_line_and_normalizes_subscribe_fields(tmp_path, capsys):
    """D14: Runner tracks phase/phase_detail/phase_since, prints screen_line('retrying', detail) on new detail, and exposes them in subscribe reply."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())

    class _DummyWriter:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            pass

        def is_closing(self) -> bool:
            return False

        def close(self) -> None:
            pass

    async def scenario():
        r = Runner(cfg, StubDriver, SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        r.ready.set()
        r.take({"type": "status", "busy": True, "phase": "retrying", "detail": "Reconnecting... 1/5"})
        assert r.phase == "retrying"
        assert r.phase_detail == "Reconnecting... 1/5"
        first_since = r.phase_since
        assert isinstance(first_since, str) and first_since

        sub1 = await r.answer({"op": "subscribe"}, _DummyWriter())
        assert sub1["phase"] == "retrying"
        assert sub1["phase_detail"] == "Reconnecting... 1/5"
        assert sub1["phase_since"] == first_since

        # Second retrying detail preserves phase_since
        r.take({"type": "status", "busy": True, "phase": "retrying", "detail": "Reconnecting... 2/5"})
        assert r.phase_detail == "Reconnecting... 2/5"
        assert r.phase_since == first_since

        # Leaving retrying clears phase_detail & phase_since even if detail was passed
        r.take({"type": "status", "busy": True, "phase": "model", "detail": "ignored"})
        assert r.phase == "model" and r.phase_detail is None and r.phase_since is None

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "retrying" in out and "Reconnecting... 1/5" in out and "Reconnecting... 2/5" in out, out


def test_d14_server_activity_and_auto_reload_retrying_and_link_stubs(tmp_path, monkeypatch):
    """D14: Server.activity passes retry only when running & connected & phase=='retrying', tolerates stubs lacking .phase, and auto_reload skips retrying sessions."""
    from test_auto_reload import _stale_events

    conv_id = str(uuid.uuid4())
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch, events=_stale_events(conv_id=conv_id))
    link.session_id = conv_id
    try:
        tpath = server.config.claude_home / "projects" / "x" / f"{conv_id}.jsonl"
        write_jsonl(tpath, [{"type": "user", "timestamp": TS_BASE, "message": {"content": [{"type": "text", "text": "go"}]}}])
        asyncio.run(server.read_transcripts(["w1"]))
        sess = server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(server, "w1", sess, now_mono, now_epoch) is True

        # Retrying link -> auto_reload refuses
        link.phase = "retrying"
        link.busy = True
        link.phase_detail = "Reconnecting... 1/5"
        link.phase_since = TS_BASE
        assert auto_reload.eligible(server, "w1", sess, now_mono, now_epoch) is False

        # Server.activity returns retrying when running & connected & phase=='retrying'
        sess["status"] = "busy"
        act = server.activity("w1", sess)
        assert act is not None and act["phase"] == "retrying", act
        assert act["detail"] == "Reconnecting... 1/5", act
        assert act["since"] == TS_BASE, act

        # Stopped session does not report retrying
        stopped = {**sess, "running": False}
        assert (server.activity("w1", stopped) or {}).get("phase") != "retrying"

        # Link stub lacking .phase does not raise
        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, busy=True) if name == "w1" else None)
        stub_act = server.activity("w1", sess)
        assert stub_act is not None and stub_act["phase"] != "retrying"
    finally:
        shutil.rmtree(home, ignore_errors=True)


@needs_screen
def test_d14_board_doing_and_live_sse_retrying_e2e(board):
    """D14: retrying status propagates end-to-end through Runner subscribe, GET /api/board, GET /api/sessions/{name}/doing, and GET /api/sessions/{name}/live initial status."""
    name, sid = sdk_new(board, "--driver", "codex")
    tid = codex_id(board, sid)

    send(board, name, "work [hold] [quiet]")
    assert wait_for(lambda: len(requests(board, "turn/start", tid)) == 1, 10, 0.05)
    assert board.wait_session(name, {"status": "busy"}, timeout=10)["status"] == "busy"

    notify_turn(board, tid, "error", willRetry=True, error={"message": "Reconnecting... 1/5", "additionalDetails": "upstream 502"})

    b = board.wait_board(lambda bd: (bd["sessions"][name].get("activity") or {}).get("phase") == "retrying", timeout=10)
    board_act = b["sessions"][name]["activity"]
    assert board_act["phase"] == "retrying"
    assert board_act["detail"] == "Reconnecting... 1/5: upstream 502"
    assert board_act["since"]

    # Runner subscribe reply exposes phase, phase_detail, phase_since
    conn = RunnerConn(runner_sock(board, sid))
    try:
        sub = conn.request({"op": "subscribe"})
        assert sub["phase"] == "retrying", sub
        assert sub["phase_detail"] == "Reconnecting... 1/5: upstream 502", sub
        assert sub["phase_since"] == board_act["since"], sub
    finally:
        conn.close()

    # GET /api/sessions/{name}/doing exposes activity.phase/detail/since
    doing_body = board.get_json(f"/api/sessions/{name}/doing")
    doing_act = doing_body["activity"]
    assert doing_act["phase"] == "retrying", doing_act
    assert doing_act["detail"] == "Reconnecting... 1/5: upstream 502", doing_act
    assert doing_act["since"] == board_act["since"], doing_act

    # GET /api/sessions/{name}/live includes detail on initial status event
    live = Live(board, name)
    try:
        assert live.resp.status == 200
        initial_status = wait_for(
            lambda: next((d for d in live.data() if isinstance(d, dict) and d.get("type") == "status"), None), 10, 0.05
        )
        assert initial_status is not None, live.lines
        assert initial_status["busy"] is True
        assert initial_status["phase"] == "retrying"
        assert initial_status.get("detail") == "Reconnecting... 1/5: upstream 502", initial_status
    finally:
        live.close()

    release(board, tid)
    assert board.wait_session(name, {"status": "idle"}, timeout=10)["status"] == "idle"


# ---- D15: All display surfaces for phase: "retrying"


def test_d15_starred_extract_activities_retrying():
    """D15: starred._extract_activities appends live retrying entry with detail (or bare 'retrying') and duration_s=None."""
    with_detail = starred._extract_activities(
        "s1", [], {"phase": "retrying", "detail": "Reconnecting... 2/5", "since": TS_BASE}, is_active=True
    )
    assert len(with_detail) == 1, with_detail
    assert with_detail[0]["text"] == "retrying: Reconnecting... 2/5"
    assert with_detail[0]["duration_s"] is None

    for empty_detail in (None, ""):
        without_detail = starred._extract_activities(
            "s1", [], {"phase": "retrying", "detail": empty_detail, "since": TS_BASE}, is_active=True
        )
        assert len(without_detail) == 1, without_detail
        assert without_detail[0]["text"] == "retrying"
        assert without_detail[0]["duration_s"] is None


def test_d15_telegram_phase_text_retrying():
    """D15: telegram_commands.phase_text formats retrying with/without detail and elapsed time."""
    now = epoch(TS_BASE) + 42
    assert (
        telegram_commands.phase_text({"phase": "retrying", "detail": "Reconnecting... 2/5", "since": TS_BASE}, now)
        == "retrying: Reconnecting... 2/5 · 42 s"
    )

    assert telegram_commands.phase_text({"phase": "retrying", "detail": None, "since": TS_BASE}, now) == "retrying · 42 s"

    assert telegram_commands.phase_text({"phase": "retrying", "detail": "", "since": TS_BASE}, now) == "retrying · 42 s"

    assert (
        telegram_commands.phase_text({"phase": "retrying", "detail": "Reconnecting... 2/5", "since": None}, now)
        == "retrying: Reconnecting... 2/5"
    )

    assert telegram_commands.phase_text({"phase": "retrying", "detail": None, "since": None}, now) == "retrying"


@needs_node
def test_d15_frontend_activity_parts_and_activity_rank_retrying():
    """D15: activityParts returns 'retrying: <detail>' / 'retrying' with time; sessionColumns activityRank ranks retrying as WORKING (3)."""
    script = (
        f"const ACTIVITY_TS = {json.dumps(str(SESSIONS_DIR / 'activity.ts'))};\n"
        f"const COLUMNS_TSX = {json.dumps(str(SESSIONS_DIR / 'sessionColumns.tsx'))};\n"
        + NODE_PREAMBLE
        + ROWS_JS
        + r"""
const { activityParts } = loadModule(ACTIVITY_TS);
const { sortRows } = loadModule(COLUMNS_TSX);

const since = "2026-12-12T10:00:00.000Z";
const now = Date.parse("2026-12-12T10:00:42.000Z");

const withDetail = activityParts({ kind: "idle", tool: null, input: null, since, phase: "retrying", detail: "Reconnecting... 2/5" }, now);
const withNull = activityParts({ kind: "idle", tool: null, input: null, since, phase: "retrying", detail: null }, now);
const withEmpty = activityParts({ kind: "idle", tool: null, input: null, since, phase: "retrying", detail: "" }, now);

const rows = [
  row("w-wait", { activity: act("waiting_input", at("09:50")) }),
  row("c-retrying", { activity: { kind: "idle", tool: null, input: null, since: at("05:00"), phase: "retrying", detail: "Reconnecting... 2/5" } }),
  row("a-model", { activity: act("model", at("10:00")) }),
  row("b-tool", { activity: act("tool", at("10:10")) }),
  row("z-idle", { activity: act("idle", at("09:59")) }),
];
const desc = names(sortRows(rows, "-activity"));
const asc = names(sortRows(rows, "activity"));

console.log(JSON.stringify({ withDetail, withNull, withEmpty, desc, asc }));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got.get("withDetail") == {"words": "retrying: Reconnecting... 2/5", "time": "42 s"}, got
    assert got.get("withNull") == {"words": "retrying", "time": "42 s"}, got
    assert got.get("withEmpty") == {"words": "retrying", "time": "42 s"}, got
    # WORKING (rank 3) comes first on -activity (alphabetical by name: a-model, b-tool, c-retrying), then waiting, then idle
    assert got["desc"] == ["a-model", "b-tool", "c-retrying", "w-wait", "z-idle"], got["desc"]
    # Ascending: idle, waiting, then WORKING (alphabetical by name: a-model, b-tool, c-retrying)
    assert got["asc"] == ["z-idle", "w-wait", "a-model", "b-tool", "c-retrying"], got["asc"]


@needs_node
def test_d15_frontend_working_line_and_activity_cell_retrying():
    """D15: WorkingLine renders <Badge status='warning' aria-label='retrying' /> and warning WorkingButton for retrying (keeping Spin for model); ActivityCell passes warning={activity.phase === 'retrying'}."""
    script = (
        f"const SESSIONS_DIR = {json.dumps(str(SESSIONS_DIR))};\n"
        + r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const jsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

const badgeCalls = [];
const spinCalls = [];
const textCalls = [];

const makeEl = (tag) => (props = {}) => React.createElement(tag, { className: props.className, title: props.title }, props.children);
const antdStub = {
  Badge: (props = {}) => {
    badgeCalls.push(props);
    return React.createElement("span", { "data-badge": props.status, "aria-label": props["aria-label"] });
  },
  Spin: (props = {}) => {
    spinCalls.push(props);
    return React.createElement("span", { "data-spin": props.size || "default", className: props.className });
  },
  Flex: makeEl("div"),
  Tooltip: makeEl("span"),
  Tag: makeEl("span"),
  Button: makeEl("button"),
  Typography: {
    Text: (props = {}) => {
      textCalls.push(props);
      return React.createElement("span", { "data-text-type": props.type || "" }, props.children);
    },
  },
};

const boardUiStub = new Proxy({
  EmptyValue: () => React.createElement("span", null, "-"),
  useAction: () => ({
    pending: () => false,
    error: () => null,
    clearError: () => {},
    run: async (_key, fn) => {
      if (fn) await fn(new AbortController().signal);
      return { status: "ok" };
    },
  }),
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("span");
  },
});

function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

const loaded = new Map();
const nowFixed = Date.parse("2026-12-12T10:00:42.000Z");

function loadModule(abs) {
  if (loaded.has(abs)) return loaded.get(abs).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  loaded.set(abs, mod);
  const req = (id) => {
    if (id === "react") return React;
    if (id === "react/jsx-runtime") return jsxRuntime;
    if (id === "antd") return antdStub;
    if (id === "#board-ui") return boardUiStub;
    if (id.startsWith(".")) {
      const target = resolveFile(path.dirname(abs), id);
      if (target.endsWith("shared/time.ts") || target.endsWith("shared/useNow.ts")) {
        return { useNow: () => nowFixed, formatElapsed: (s) => `${Math.max(0, Math.floor(s))} s` };
      }
      if (target === path.join(SESSIONS_DIR, "board.tsx")) {
        return { useBoard: () => ({ refresh: async () => {} }) };
      }
      return loadModule(target);
    }
    return new Proxy(() => null, {
      get: (_t, p) => (p === "__esModule" ? true : () => null),
    });
  };
  vm.runInNewContext(outputText, {
    window: { addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) },
    exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
    JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp,
  });
  return mod.exports;
}

const { WorkingLine } = loadModule(path.join(SESSIONS_DIR, "WorkingLine.tsx"));
const { ActivityCell } = loadModule(path.join(SESSIONS_DIR, "cells.tsx"));

const since = "2026-12-12T10:00:00.000Z";
const baseSession = {
  name: "w1", id: "id1", driver: "codex", role: "worker", screen: "flotilla_w1", dir: "/work",
  started: since, running: true, status: "busy", session_id: "s1",
  attention: [], flags: [], workspaces: [], notes: [], background_tasks: [], runs: [],
};

// 1. WorkingLine with retrying activity
badgeCalls.length = 0; spinCalls.length = 0; textCalls.length = 0;
const wlRetryHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(WorkingLine, {
    session: { ...baseSession, activity: { kind: "idle", tool: null, input: null, since, phase: "retrying", detail: "Reconnecting... 2/5" } },
  })
);
const wlRetryState = { badges: [...badgeCalls], spins: [...spinCalls], textTypes: textCalls.map((t) => t.type || null), html: wlRetryHtml };

// 2. WorkingLine with non-retrying busy activity (model)
badgeCalls.length = 0; spinCalls.length = 0; textCalls.length = 0;
ReactDOMServer.renderToStaticMarkup(
  React.createElement(WorkingLine, {
    session: { ...baseSession, activity: { kind: "text", tool: null, input: null, since, phase: "model" } },
  })
);
const wlModelState = { badges: [...badgeCalls], spins: [...spinCalls], textTypes: textCalls.map((t) => t.type || null) };

// 3. ActivityCell with retrying activity
textCalls.length = 0;
const acRetryHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(ActivityCell, {
    activity: { kind: "idle", tool: null, input: null, since, phase: "retrying", detail: "Reconnecting... 2/5" },
  })
);
const acRetryTypes = textCalls.map((t) => t.type || null);

// 4. ActivityCell with model activity
textCalls.length = 0;
ReactDOMServer.renderToStaticMarkup(
  React.createElement(ActivityCell, {
    activity: { kind: "text", tool: null, input: null, since, phase: "model" },
  })
);
const acModelTypes = textCalls.map((t) => t.type || null);

console.log(JSON.stringify({ wlRetryState, wlModelState, acRetryHtml, acRetryTypes, acModelTypes }));
"""
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])

    # WorkingLine retrying: warning Badge with aria-label='retrying', no Spin, warning text/button
    wl_retry = got["wlRetryState"]
    assert any(b.get("status") == "warning" and b.get("aria-label") == "retrying" for b in wl_retry["badges"]), wl_retry
    assert wl_retry["spins"] == [], wl_retry
    assert "warning" in wl_retry["textTypes"], wl_retry
    assert "retrying: Reconnecting... 2/5" in wl_retry["html"], wl_retry["html"]

    # WorkingLine model: <Spin size="small" />, no retrying Badge
    wl_model = got["wlModelState"]
    assert wl_model["badges"] == [], wl_model
    assert any(s.get("size") == "small" and not s.get("className") for s in wl_model["spins"]), wl_model
    assert "warning" not in wl_model["textTypes"], wl_model

    # ActivityCell retrying: warning=true -> Typography.Text gets type='warning'
    assert "retrying: Reconnecting... 2/5" in got["acRetryHtml"]
    assert got["acRetryTypes"] and all(t == "warning" for t in got["acRetryTypes"]), got["acRetryTypes"]
    assert "warning" not in got["acModelTypes"], got["acModelTypes"]


# ---- D16: Properties — Hypothesis


_ERROR_INFO_STRATEGY = st.one_of(
    st.none(),
    st.text(min_size=0, max_size=80),
    st.dictionaries(
        keys=st.text(min_size=0, max_size=40),
        values=st.one_of(
            st.none(),
            st.booleans(),
            st.integers(-1000, 10000),
            st.text(max_size=60),
            st.fixed_dictionaries({"httpStatusCode": st.one_of(st.integers(100, 599), st.booleans(), st.text(max_size=10), st.none())}),
        ),
        max_size=4,
    ),
)

_ERROR_OBJ_STRATEGY = st.one_of(
    st.none(),
    st.text(max_size=600),
    st.integers(),
    st.fixed_dictionaries(
        {},
        optional={
            "message": st.one_of(st.none(), st.text(max_size=600)),
            "additionalDetails": st.one_of(st.none(), st.text(max_size=600)),
            "codexErrorInfo": _ERROR_INFO_STRATEGY,
        },
    ),
)


@given(error=_ERROR_OBJ_STRATEGY)
def test_d16_property_format_error_detail(error):
    """D16: format_error_detail always returns a non-empty single-line string of at most ERROR_DETAIL_CHARS (200) chars."""
    result = format_error_detail(error)
    assert isinstance(result, str)
    assert len(result) > 0
    assert "\n" not in result and "\r" not in result
    assert len(result) <= ERROR_DETAIL_CHARS


_ACTION_STRATEGY = st.lists(
    st.one_of(
        st.tuples(st.just("input"), st.sampled_from(["user", "user_image", "peer", "alert"])),
        st.tuples(st.just("steer_mode"), st.sampled_from(["accept", "non_steerable", "race"])),
        st.tuples(st.just("error_notify"), st.booleans()),
        st.tuples(st.just("release"), st.none()),
    ),
    min_size=1,
    max_size=12,
)


@given(actions=_ACTION_STRATEGY)
def test_d16_property_queue_steer_delivery_invariants(actions):
    """D16: across arbitrary interleaved user/image/peer/alert sends, steer accept/refuse/race, error notifications, and turn completions, every input delivers once in exact order, input_queue always matches unstarted queued items, and final state is idle/empty."""
    img_bytes = png((7, 14, 21))

    with tempfile.TemporaryDirectory(prefix="codex-prop-") as td:
        root = Path(td)
        with pytest.MonkeyPatch.context() as mp:
            env = CodexDriverEnv(root, mp)
            sid = str(uuid.uuid4())

            async def run_sequence():
                events: list[dict] = []
                drv = CodexDriver(events.append)
                async with running_driver(drv, env.config(sid)):
                    tid = codex_id(env, sid)
                    submitted_tokens: list[str] = []
                    submitted_queue_items: dict[str, dict] = {}
                    seq = 0

                    def current_delivered_tokens() -> list[str]:
                        out: list[str] = []
                        for entry in observations(env, "delivered"):
                            if entry.get("thread") != tid:
                                continue
                            txt = "".join(p.get("text", "") for p in entry["input"] if p.get("type") == "text")
                            for tok in submitted_tokens:
                                if tok in txt:
                                    out.append(tok)
                                    break
                        return out

                    def last_input_queue() -> list[dict]:
                        q_evs = [e["items"] for e in events if e.get("type") == "input_queue"]
                        return q_evs[-1] if q_evs else []

                    err_file = env.codex_out() / f"{tid}.steer-error.json"
                    non_steer_file = env.codex_out() / f"{tid}.non-steerable"

                    for kind, arg in actions:
                        if kind == "steer_mode":
                            err_file.unlink(missing_ok=True)
                            non_steer_file.unlink(missing_ok=True)
                            if arg == "non_steerable":
                                non_steer_file.touch()
                            elif arg == "race":
                                err_file.write_text(
                                    json.dumps({"code": -32600, "message": "no active turn to steer", "complete_first": True, "once": True})
                                )
                        elif kind == "error_notify":
                            if drv.turn is not None and drv.turn.id is not None:
                                notify_turn(env, tid, "error", willRetry=bool(arg), error={"message": f"notify-{seq}"})
                        elif kind == "release":
                            if drv.turn is not None:
                                prev_turn = drv.turn
                                release(env, tid)
                                await _wait_async(lambda: drv.turn is not prev_turn, timeout=3.0)
                                # If queued items remained, wait for the next turn/start to launch or idle
                                await _wait_async(
                                    lambda: drv.busy is False or (drv.turn is not None and drv.turn.id is not None), timeout=3.0
                                )
                        elif kind == "input":
                            seq += 1
                            tok = f"TOK{seq:03d}"
                            # Always include [hold] so turns stay open until explicitly released (or raced)
                            text = f"{tok} [hold]"
                            submitted_tokens.append(tok)
                            if arg == "user":
                                ref = f"u{seq}"
                                submitted_queue_items[tok] = {"kind": "user", "ref": ref}
                                await drv.send_with_ref(text, [], ref)
                            elif arg == "user_image":
                                ref = f"u{seq}"
                                submitted_queue_items[tok] = {"kind": "user", "ref": ref}
                                await drv.send_with_ref(text, [("image/png", img_bytes)], ref)
                            elif arg == "peer":
                                mid = f"m{seq}"
                                submitted_queue_items[tok] = {"kind": "peer", "ref": mid}
                                await drv.peer(text, {"from": "lead", "kind": "ask", "id": mid})
                            elif arg == "alert":
                                submitted_queue_items[tok] = {"kind": "alert", "ref": None}
                                await drv.peer(text, {"kind": "session"})

                            # Wait briefly for a freshly started turn to emit turn/start on wire if idle was kicked off
                            await _wait_async(lambda: (drv.turn is not None and drv.turn.id is not None) or drv.busy is False, timeout=3.0)

                            # Invariant 2: last emitted input_queue matches exact unstarted queued inputs
                            delivered = current_delivered_tokens()
                            expected_waiting = [submitted_queue_items[t] for t in submitted_tokens if t not in delivered]
                            assert await _wait_async(lambda: last_input_queue() == expected_waiting, timeout=2.0), (
                                last_input_queue(),
                                expected_waiting,
                                delivered,
                                submitted_tokens,
                            )

                    # Drain all remaining held turns to completion
                    err_file.unlink(missing_ok=True)
                    non_steer_file.unlink(missing_ok=True)
                    for _ in range(len(submitted_tokens) + 2):
                        if not drv.busy:
                            break
                        prev_turn = drv.turn
                        release(env, tid)
                        await _wait_async(lambda: drv.turn is not prev_turn or not drv.busy, timeout=3.0)

                    assert await _wait_async(lambda: drv.busy is False, timeout=5.0)

                    # Invariant 1: every submitted input delivered exactly once in exact submission order
                    delivered = current_delivered_tokens()
                    assert delivered == submitted_tokens, (delivered, submitted_tokens)

                    # Invariant 3: final state is idle, phase_detail=None, input_queue=[]
                    assert drv.busy is False
                    assert drv.phase == "idle"
                    assert drv.phase_detail is None
                    assert last_input_queue() == []

            asyncio.run(run_sequence())
