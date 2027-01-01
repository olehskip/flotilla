"""Tests for specs/handoff-orphan-tasks.md D1-D16: Safe compact with handoff, and ClaudeDriver turn ends, for a Claude
conversation that had background tasks when its previous process exited. A resumed CLI first reports those tasks, then
sends an empty result (num_turns 0, origin task-notification) before the answer to the user's message; the fake claude
does this in its orphan prelude mode (tests/sdk_fake.py, `<out>/orphan_tasks.json`).

D4 and D11-D15 are regression checks: they describe behaviour that must not change, and they pass before the fix.
"""

import asyncio
import json
import os
import time
import uuid

from conftest import needs_screen, wait_for
from ctl_fixtures import cli, start
from flotilla.drivers.base import SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from sdk_fixtures import fake_op, inbox, jsonl, runner_request, sdk, sdk_new, starts, wait_inbox, wait_runner
from test_agy_out_of_band import _await
from test_safe_clear import LONG, clear
from test_safe_clear_compact import HANDOFF, expected, new_conversation, send, setup_compact

TASK = "bp8xxliag"
BUSY = {"type": "status", "busy": True, "phase": "model"}
IDLE = {"type": "status", "busy": False, "phase": "idle"}
USAGE = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


# ---- helpers

def orphan_tasks(f, task_ids, gap, turn):
    """Write the fake's orphan prelude mode; it is read at the first user message of the next resumed process."""
    tasks = [{"task_id": t} for t in task_ids]
    (f.out / "orphan_tasks.json").write_text(json.dumps({"tasks": tasks, "gap": gap, "turn": turn}))


def orphans(f):
    """The sessions the fake's orphan prelude ran in, one line each."""
    return jsonl(f.out / "orphans.jsonl")


def statuses(events):
    return [e for e in events if e.get("type") == "status"]


def acks(events, text):
    """The positions of the assistant messages with this text."""
    return [i for i, e in enumerate(events) if e.get("type") == "message" and (e.get("message") or {}).get("text") == text]


def kinds(events, kind):
    return [i for i, e in enumerate(events) if e.get("type") == kind]


def result_line(sid, *, num_turns, text="", is_error=False, origin=None, subtype="success"):
    """A result line as the fake claude emits it, with origin when given."""
    line = {
        "type": "result",
        "subtype": subtype,
        "duration_ms": 5,
        "duration_api_ms": 4,
        "is_error": is_error,
        "num_turns": num_turns,
        "session_id": sid,
        "result": text,
        "usage": USAGE,
        "total_cost_usd": 0.0,
        "uuid": str(uuid.uuid4()),
    }
    if origin is not None:
        line["origin"] = origin
    return line


def claude_cfg(f, sid, resume=False):
    return SessionConfig(session_id=sid, cwd=str(f.base), serve_socket=f.sock, resume=resume)


def run_driver(f, monkeypatch, sid, body, resume=False):
    """Run body(drv, events) on a ClaudeDriver that runs the fake claude; return the events it emitted."""
    monkeypatch.setenv("PATH", f"{f.bin}:{os.environ.get('PATH', '')}")
    events: list[dict] = []

    async def run():
        drv = ClaudeDriver(events.append)
        await drv.start(claude_cfg(f, sid, resume))
        try:
            await body(drv, events)
        finally:
            await drv.stop()

    asyncio.run(run())
    return events


async def ask_and_wait(drv, events, text):
    """Send one ordinary message to the fake and wait for its reply and the idle that ends the turn."""
    events.clear()
    await drv.send(text, [])
    await _await(lambda: IDLE in events and acks(events, f"ack: {text}"), timeout=20.0, msg=lambda: events)


async def emit_while_held(f, sid, drv, events, line):
    """Hold a turn open with a message that contains [hold], then have the fake emit line while it is open."""
    await drv.send("x [hold]", [])
    await _await(lambda: any(e == BUSY for e in events), timeout=10.0, msg=lambda: events)
    await _await(lambda: len(inbox(f, sid)) == 1, timeout=10.0)
    events.clear()
    await asyncio.to_thread(fake_op, f, sid, {"op": "emit", "lines": [line]})
    await _await(lambda: IDLE in events, timeout=10.0, msg=lambda: events)


# ---- D1-D4: Safe compact with handoff

@needs_screen
def test_d1_one_orphaned_task_still_gives_the_handoff_answer(sdk):
    """D1: a handoff whose helper first reports one orphaned task still returns its answer, and the prompt follows it."""
    w = setup_compact(sdk)
    orphan_tasks(sdk, [TASK], gap=1.0, turn=True)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == expected(w)

    startup = wait_inbox(sdk, new_conversation(w), 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert startup[0].rstrip().endswith("Start clean"), startup
    assert w.session()["compact"] == "handoff"
    [line] = orphans(sdk)
    assert line["session_id"] != w.s1, line


@needs_screen
def test_d2_three_orphaned_tasks_with_no_gap_still_give_the_handoff_answer(sdk):
    """D2: the three-task, zero-gap shape of the faiss repro gives the same handoff outcome as D1."""
    w = setup_compact(sdk)
    orphan_tasks(sdk, ["bpdtbf66s", "bra1ygsux", "b75w912c4"], gap=0, turn=True)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == expected(w)

    startup = wait_inbox(sdk, new_conversation(w), 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert startup[0].rstrip().endswith("Start clean"), startup
    assert w.session()["compact"] == "handoff"
    [line] = orphans(sdk)
    assert line["session_id"] != w.s1, line


@needs_screen
def test_d3_orphan_turn_without_a_second_response_fails_at_the_handoff_timeout(sdk):
    """D3: when the helper never answers after the orphan prelude, the handoff fails at HANDOFF_SECONDS with its reason."""
    w = setup_compact(sdk, FLOTILLA_HANDOFF_SECONDS="4")
    orphan_tasks(sdk, [TASK], gap=0, turn=False)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}, timeout=40) == expected(w, missing=True)

    assert wait_inbox(sdk, new_conversation(w), 1) == ["Start clean"]
    s = sdk.wait_session(w.name, {"compact": "missing"}, timeout=15)
    assert (s["compact"], s.get("compact_reason")) == ("missing", "no handoff within 4s"), s


@needs_screen
def test_d4_empty_answer_without_orphan_tasks_still_fails_at_once(sdk):
    """D4: a genuinely empty handoff answer with no orphaned tasks still fails at once, with its own reason."""
    w = setup_compact(sdk, "success", " \t ", FLOTILLA_HANDOFF_SECONDS="60")
    assert not (sdk.out / "orphan_tasks.json").exists()
    began = time.monotonic()

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == expected(w, missing=True)

    assert time.monotonic() - began < 60, "the empty answer waited for the handoff timeout"
    assert wait_inbox(sdk, new_conversation(w), 1) == ["Start clean"]
    s = sdk.wait_session(w.name, {"compact": "missing"}, timeout=15)
    assert s.get("compact_reason") == "the agent's answer was empty", s


# ---- D5-D10: ClaudeDriver with a query pending

def test_d5_orphan_prelude_keeps_the_query_busy_until_its_reply(sdk, monkeypatch):
    """D5: the empty result a resumed CLI sends first does not end the pending query; busy stays until ack: hello."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=1.0, turn=True)

    async def body(drv, events):
        assert starts(sdk, sid) == ["resume"], starts(sdk, sid)
        await ask_and_wait(drv, events, "hello")
        [ack] = acks(events, "ack: hello")
        assert statuses(events) == [BUSY, IDLE], events
        assert events.index(IDLE) > ack, events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d6_orphan_prelude_reports_one_usage_after_the_reply_and_no_orphan_cost(sdk, monkeypatch):
    """D6: after the reply exactly one usage event comes, and the prelude's total_cost_usd (76.93) never reaches one."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=1.0, turn=True)

    async def body(drv, events):
        await ask_and_wait(drv, events, "hello")
        await _await(lambda: kinds(events, "usage"), timeout=10.0, msg=lambda: events)
        [ack] = acks(events, "ack: hello")
        assert len(kinds(events, "usage")) == 1 and kinds(events, "usage")[0] > ack, events
        assert all(i > ack for i in kinds(events, "compact_context")) and len(kinds(events, "compact_context")) <= 1, events
        assert 76.93 not in [e.get("cost_usd") for e in events if e.get("type") == "usage"], events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d7_orphan_prelude_emits_no_background_tasks_and_no_error(sdk, monkeypatch):
    """D7: the prelude's task_notification emits no background_tasks event (the new client has no tasks) and no error."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=1.0, turn=True)

    async def body(drv, events):
        await ask_and_wait(drv, events, "hello")
        assert [e for e in events if e.get("type") in ("background_tasks", "error")] == [], events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d8_second_response_that_never_comes_keeps_busy_until_interrupt(sdk, monkeypatch):
    """D8: with no second response the driver stays busy, and an interrupt ends the turn idle without an error."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=0, turn=False)

    async def body(drv, events):
        events.clear()
        await drv.send("hello", [])
        await asyncio.sleep(3.0)
        assert drv.busy is True, events
        assert [e for e in statuses(events) if e.get("busy") is False] == [], events
        await drv.interrupt()
        await _await(lambda: IDLE in events, timeout=10.0, msg=lambda: events)
        assert [e for e in events if e.get("type") == "error"] == [], events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d8_disconnect_ends_busy_when_the_second_response_never_comes(sdk, monkeypatch):
    """D8: a reload (disconnect) ends a turn that waits for a second response that never comes."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=0, turn=False)

    async def body(drv, events):
        await drv.send("hello", [])
        await _await(lambda: drv.busy is True, timeout=10.0, msg=lambda: events)
        await asyncio.sleep(1.0)
        assert drv.busy is True, events  # the turn is still pending before the reload
        await drv.disconnect()
        assert drv.busy is False, events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d9_interrupt_during_the_gap_ends_the_turn_and_the_message_never_runs(sdk, monkeypatch):
    """D9: an interrupt during the gap ends the turn once, with no error and no answer; the gap's result is ignored."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=3.0, turn=True)

    async def body(drv, events):
        events.clear()
        await drv.send("hello", [])
        await _await(lambda: orphans(sdk), timeout=10.0, msg=lambda: events)
        await drv.interrupt()
        await _await(lambda: IDLE in events, timeout=10.0, msg=lambda: events)
        await asyncio.sleep(4.0)  # past the gap: the message's turn must not run now
        assert [e for e in events if e == IDLE] == [IDLE], events
        assert [e for e in events if e.get("type") == "error"] == [], events
        assert acks(events, "ack: hello") == [], events

    run_driver(sdk, monkeypatch, sid, body, resume=True)


def test_d10_only_the_first_response_is_affected_and_the_prelude_runs_once(sdk, monkeypatch):
    """D10: a second message after the orphan reply behaves as with no prelude; the fake emits one prelude per process."""
    sid = str(uuid.uuid4())
    orphan_tasks(sdk, [TASK], gap=1.0, turn=True)

    async def body(drv, events):
        await ask_and_wait(drv, events, "hello")
        await ask_and_wait(drv, events, "again")
        assert statuses(events) == [BUSY, IDLE], events
        assert events.index(IDLE) > acks(events, "ack: again")[0], events
        assert len(orphans(sdk)) == 1, orphans(sdk)

    run_driver(sdk, monkeypatch, sid, body, resume=True)


# ---- D11-D15: results that must not change (regression checks)

def test_d11_a_result_with_no_origin_and_no_turns_ends_the_turn(sdk, monkeypatch):
    """D11: a result with num_turns 0 and no origin (a local slash command) ends a held turn."""
    sid = str(uuid.uuid4())

    async def body(drv, events):
        await emit_while_held(sdk, sid, drv, events, result_line(sid, num_turns=0))
        await _await(lambda: kinds(events, "usage"), timeout=10.0, msg=lambda: events)
        assert [e for e in events if e == IDLE] == [IDLE], events
        assert len(kinds(events, "usage")) == 1, events

    run_driver(sdk, monkeypatch, sid, body)


def test_d12_a_task_notification_turn_with_turns_ends_the_turn(sdk, monkeypatch):
    """D12: a result with origin task-notification and num_turns 1 (a real turn) ends a held turn."""
    sid = str(uuid.uuid4())
    line = result_line(sid, num_turns=1, text="notified", origin={"kind": "task-notification"})

    async def body(drv, events):
        await emit_while_held(sdk, sid, drv, events, line)
        await _await(lambda: kinds(events, "usage"), timeout=10.0, msg=lambda: events)
        assert [e for e in events if e == IDLE] == [IDLE], events
        assert len(kinds(events, "usage")) == 1, events

    run_driver(sdk, monkeypatch, sid, body)


def test_d13_a_task_notification_error_result_emits_its_error_before_idle(sdk, monkeypatch):
    """D13: a task-notification result with is_error true emits its error before the idle status, as today."""
    sid = str(uuid.uuid4())
    line = result_line(sid, num_turns=0, text="boom", is_error=True, origin={"kind": "task-notification"},
                       subtype="error_during_execution")

    async def body(drv, events):
        await emit_while_held(sdk, sid, drv, events, line)
        assert [e for e in events if e.get("type") == "error"] == [{"type": "error", "text": "boom"}], events
        assert events.index({"type": "error", "text": "boom"}) < events.index(IDLE), events
        assert [e for e in events if e == IDLE] == [IDLE], events

    run_driver(sdk, monkeypatch, sid, body)


def test_d14_a_scheduled_trigger_result_while_idle_changes_nothing(sdk, monkeypatch):
    """D14: an empty task-notification result with no query pending emits no status and one usage event."""
    sid = str(uuid.uuid4())
    line = result_line(sid, num_turns=0, origin={"kind": "task-notification", "subkind": "scheduled-trigger"})

    async def body(drv, events):
        events.clear()
        await asyncio.to_thread(fake_op, sdk, sid, {"op": "emit", "lines": [line]})
        await _await(lambda: kinds(events, "usage"), timeout=10.0, msg=lambda: events)
        assert statuses(events) == [], events
        assert len(kinds(events, "usage")) == 1, events

    run_driver(sdk, monkeypatch, sid, body)


def test_d15_a_human_turn_result_ends_the_turn(sdk, monkeypatch):
    """D15: a result with origin human and num_turns 1 ends a held turn."""
    sid = str(uuid.uuid4())
    line = result_line(sid, num_turns=1, text="typed", origin={"kind": "human"})

    async def body(drv, events):
        await emit_while_held(sdk, sid, drv, events, line)
        await _await(lambda: kinds(events, "usage"), timeout=10.0, msg=lambda: events)
        assert [e for e in events if e == IDLE] == [IDLE], events
        assert len(kinds(events, "usage")) == 1, events

    run_driver(sdk, monkeypatch, sid, body)


# ---- D16: a live session through the runner and serve

@needs_screen
def test_d16_a_live_session_is_busy_while_the_orphan_turn_waits(sdk):
    """D16: on a reloaded live session, the runner reports busy and the board says busy until the reply lands."""
    start(sdk)
    name, sid = sdk_new(sdk)
    reload = cli(sdk, "reload", name, "--yes", timeout=LONG)
    assert reload.returncode == 0, (reload.stdout, reload.stderr)
    assert wait_runner(sdk, sid), "the runner does not answer after reload"
    assert starts(sdk, sid)[-1] == "resume", starts(sdk, sid)
    sdk.wait_session(name, {"status": "idle"}, timeout=15)

    orphan_tasks(sdk, [TASK], gap=3.0, turn=True)
    send(sdk, name, "hello")
    assert wait_for(lambda: orphans(sdk), 15), "the orphan prelude never ran"
    time.sleep(0.5)

    reply = runner_request(sdk, sid, {"op": "status"})
    assert reply.get("busy") is True, reply
    assert sdk.wait_session(name, {"status": "busy"}, timeout=5)["status"] == "busy"

    transcript = sdk.claude_home / "projects" / "x" / f"{sid}.jsonl"
    assert wait_for(lambda: transcript.exists() and "ack: hello" in transcript.read_text(), 15), "no ack: hello"
    assert sdk.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"
