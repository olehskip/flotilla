"""Tests for specs/agy-loop-fix.md items D5, D13, D17, D19, D20 (closed stdout, a poll cut short), D3 with interrupts
and D23 in full: 0-12 items with polls, turns and stop + resume anywhere."""

import asyncio
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from acp_fake import acp_calls, acp_load_calls, acp_op, acp_requests, acp_sid_of
from agy_transcript_fixtures import (  # noqa: F401
    add,
    assistant_texts,
    busy_seen,
    calls,
    chat,
    conv_db,
    delta_text,
    errors,
    live_end,
    live_start,
    live_text,
    set_db,
    tenv,
    text,
    tool_by_id,
    tools,
    transcript,
    until,
)
from hypothesis import example, given, settings
from hypothesis import strategies as st
from test_antigravity_driver import DriverEnv
from test_agy_wakeup import _brain_dirs, _write_message

from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver


def _has(items, s):
    return [it for it in items if it.get("kind") == "assistant" and it.get("text") == s]


def _pid_gone(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
        return state in ("Z", "X")
    except OSError:
        return True


# ---- D5: an open call does not hold back a wakeup


def test_d5_a_call_still_open_does_not_hold_back_a_wakeup(tenv):
    """D5: a call whose line is in T with no result yet does not hold back a wakeup: an undelivered high-priority
    message still sends one prompt, and the call stays open (its line showed when written)."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        assert await until(lambda: any(e == {"type": "status", "busy": False, "phase": "idle"} for e in events))
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "sleep 30"})]))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, sid)
        _write_message(
            msg_dir, undel_dir, "m5", priority="MESSAGE_PRIORITY_HIGH", sender=f"{sid}/task-5",
            render_details={"messageTitle": "Timer"}, content="Check.",
        )
        assert await until(lambda: len(acp_requests(env, sid, "session/prompt")) == 1, 3.0), events
        await asyncio.sleep(0.08)
        assert len(acp_requests(env, sid, "session/prompt")) == 1
        assert tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is None
        await drv.stop()

    asyncio.run(run())


# ---- D13: a second live OK with its own line


def test_d13_a_further_live_ok_with_its_own_line_is_a_second_item(tenv):
    """D13: after a T line "OK" was shown and a live "OK" matched it, a further T line "OK" is shown as a second item."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, text(1, "OK"))
        assert await until(lambda: len(_has(chat(env, cfg.session_id), "OK")) == 1), events
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("OK")]})
        await asyncio.sleep(0.16)
        add(t, text(2, "OK"))
        assert await until(lambda: len(_has(chat(env, cfg.session_id), "OK")) == 2, 3.0), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    assert len(_has(chat(env, cfg.session_id), "OK")) == 2


# ---- D17: an open call at turn start


def test_d17_open_call_from_transcript_gets_its_live_terminal_update_at_turn_start(tenv):
    """D17: a call whose line is in T with no result stays open at turn start, and its live terminal update gives the
    result; the chat keeps one call with that result."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        await drv.send("[hold] keep", [])
        assert await until(lambda: busy_seen(events)), events
        assert tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is None
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_start("tc-open", "Run run_command", {"CommandLine": "date"}),
            live_end("tc-open", "completed", "Mon"),
        ]})
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] == "Mon"), events
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: any(e == {"type": "status", "busy": False, "phase": "idle"} for e in events), 3.0)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["agy_S_1_0"], items
    assert tool_by_id(items, "agy_S_1_0")["result"] == "Mon"


# ---- D19: a late line for a streamed item


def test_d19_a_line_written_after_the_turn_for_a_streamed_item_adds_nothing(tenv):
    """D19: a line written only after the turn ended, for an item that was streamed in it, adds nothing before the
    end of the next turn; a marker line written with it shows, which proves the transcript was read."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        events.clear()
        await drv.send("[hold_bare] s", [])
        assert await until(lambda: busy_seen(events)), events
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("streamed")]})
        assert await until(lambda: delta_text(events) == "streamed"), events
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: any(e == {"type": "status", "busy": False, "phase": "idle"} for e in events), 3.0)
        add(transcript(agy_home, sid), text(1, "streamed"), text(2, "marker"))
        assert await until(lambda: _has(chat(env, cfg.session_id), "marker")), events
        await drv.send("next", [])
        assert await until(lambda: _has(chat(env, cfg.session_id), "ack: next")), events
        await drv.stop()

    asyncio.run(run())
    texts = assistant_texts(chat(env, cfg.session_id))
    assert texts.count("streamed") == 1, texts
    assert "marker" in texts, texts


# ---- D20: closed-stdout exit, and a poll cut short by stop


def test_d20_exit_with_closed_stdout_ends_the_process_before_stop_returns(tenv):
    """D20: an agy that closes only its stdout is an unexpected exit: an error is raised, the agy process is ended, and
    stop() returns only once its pid is gone."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        await drv.send("[close_stdout]", [])
        assert await until(lambda: errors(events) != [], 5.0), events
        await asyncio.wait_for(drv.stop(), 15.0)
        return sid

    sid = asyncio.run(run())
    new_pids = [r["pid"] for r in acp_calls(env) if r["method"] == "session/new"]
    assert new_pids, acp_calls(env)
    assert _pid_gone(new_pids[0]), new_pids
    assert errors(events) != [], events


def test_d20_stop_cut_short_a_poll_and_loses_no_line(tenv):
    """D20: a poll that stop() cuts short loses no line: 1500 lines appended right before stop() all show, once each."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    n = 1500

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), *[text(i, f"line {i}") for i in range(1, n + 1)])
        await drv.stop()

    asyncio.run(run())
    texts = assistant_texts(chat(env, cfg.session_id))
    assert sorted(texts) == sorted(f"line {i}" for i in range(1, n + 1)), (len(texts), texts[:5])


# ---- D3 with interrupts, and D23 in full: properties


@contextmanager
def hyp_env():
    """A fresh env per hypothesis example (no function-scoped fixtures)."""
    root = Path(tempfile.mkdtemp(prefix="agyt-"))
    saved_env = {k: os.environ.get(k) for k in ("PATH", "FLOTILLA_AGY_HOME", "HOME")}
    saved_consts = (antigravity.DB_POLL_SECONDS, antigravity.IDLE_FLUSH_SECONDS)
    try:
        env = DriverEnv(root, None)
        agy_home = root / "agy_home"
        agy_home.mkdir()
        os.environ["PATH"] = f"{env.bin}:/usr/bin:/bin"
        os.environ["FLOTILLA_AGY_HOME"] = str(agy_home)
        os.environ["HOME"] = str(env.home)
        antigravity.DB_POLL_SECONDS = 0.02
        antigravity.IDLE_FLUSH_SECONDS = 0.08
        yield env, agy_home
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        antigravity.DB_POLL_SECONDS, antigravity.IDLE_FLUSH_SECONDS = saved_consts
        shutil.rmtree(root, ignore_errors=True)


ACTIONS = ["send", "poll", "interrupt", "db_count", "db_active", "db_missing", "db_corrupt",
           "t_missing", "t_empty", "t_append", "stop_start"]


async def _d3_run(env, agy_home, actions):
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    sid = acp_sid_of(env, cfg.session_id)
    t = transcript(agy_home, sid)
    db = conv_db(agy_home, sid)
    step = 1
    for i, a in enumerate(actions):
        if a == "send":
            await drv.send(f"msg {i}", [])
        elif a == "poll":
            await asyncio.sleep(0.04)
        elif a == "interrupt":
            await drv.send(f"[hold] i{i}", [])
            await asyncio.sleep(0.08)
            await drv.interrupt()
            await asyncio.sleep(0.06)
        elif a == "db_count":
            set_db(db, [(1, 3), (2, 3)])
        elif a == "db_active":
            set_db(db, [(1, 1)])
        elif a == "db_missing":
            db.unlink(missing_ok=True)
        elif a == "db_corrupt":
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b"junk")
        elif a == "t_missing":
            t.unlink(missing_ok=True)
        elif a == "t_empty":
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text("")
        elif a == "t_append":
            add(t, text(step, f"line {step}"))
            step += 1
        elif a == "stop_start":
            await drv.stop()
            drv = AntigravityDriver(events.append)
            await drv.start(replace(cfg, resume=True))
    await drv.stop()


@settings(deadline=None, max_examples=12)
@example(["db_corrupt", "send", "stop_start"])
@given(st.lists(st.sampled_from(ACTIONS), min_size=1, max_size=8))
def test_d3_property_with_interrupts_no_load_and_closes_from_the_own_process(actions):
    """D3: for any sequence of sends, interrupts, polls, DB and T states and stop + start: no session/load, every
    session/close comes from the process that did that session's new or resume, and no request sees another live pid."""
    with hyp_env() as (env, agy_home):
        asyncio.run(_d3_run(env, agy_home, actions))
        recs = acp_calls(env)
        assert acp_load_calls(env) == [], recs
        starters = {(r["sessionId"], r["pid"]) for r in recs if r["method"] in ("session/new", "session/resume")}
        for r in recs:
            if r["method"] == "session/close":
                assert (r["sessionId"], r["pid"]) in starters, recs
            assert r["other_live_pid"] is None, recs
        assert {r["pid"] for r in recs} <= {p for _, p in starters}, recs


WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima"]
MODES = ["t", "live", "live_first", "t_first"]
ITEM = st.tuples(st.sampled_from(WORDS), st.sampled_from(MODES), st.booleans(), st.booleans(), st.booleans())


async def _d23_run(env, agy_home, items):
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    sid = acp_sid_of(env, cfg.session_id)
    t = transcript(agy_home, sid)
    async def release_turn():
        before = len(events)
        acp_op(env, sid, {"op": "release"})
        assert await until(
            lambda: any(
                e == {"type": "status", "busy": False, "phase": "idle"}
                for e in events[before:]
            ),
            3.0,
        ), events

    def word_in_chat(target: str) -> bool:
        return any(target in x for x in assistant_texts(chat(env, cfg.session_id)))

    turn = False
    step = 1
    for word, mode, in_turn, resume_after, poll_after in items:
        if in_turn and not turn:
            prompts = len(acp_requests(env, sid, "session/prompt"))
            await drv.send("[hold_bare] turn", [])
            assert await until(
                lambda: len(acp_requests(env, sid, "session/prompt")) > prompts, 3.0
            ), events
            turn = True
        if not in_turn and turn:
            await release_turn()
            turn = False
        if mode == "t":
            add(t, text(step, word))
            if not in_turn:
                assert await until(lambda: word_in_chat(word), 1.5), events
            else:
                await asyncio.sleep(0.09)
        elif mode == "live":
            acp_op(env, sid, {"op": "emit", "notifications": [live_text(word)]})
            if not in_turn:
                assert await until(lambda: word_in_chat(word), 1.5), events
            else:
                await asyncio.sleep(0.16)
        elif mode == "live_first":
            acp_op(env, sid, {"op": "emit", "notifications": [live_text(word)]})
            if not in_turn:
                assert await until(lambda: word_in_chat(word), 1.5), events
            else:
                await asyncio.sleep(0.16)
            add(t, text(step, word))
            await asyncio.sleep(0.09)
        else:  # t_first
            add(t, text(step, word))
            if not in_turn:
                assert await until(lambda: word_in_chat(word), 1.5), events
            acp_op(env, sid, {"op": "emit", "notifications": [live_text(word)]})
            await asyncio.sleep(0.16)
        step += 1
        if poll_after:
            await asyncio.sleep(0.04)
        if resume_after and not turn:
            await drv.stop()
            drv = AntigravityDriver(events.append)
            await drv.start(replace(cfg, resume=True))
    if turn:
        await release_turn()
    await asyncio.sleep(0.1)
    await drv.stop()
    return cfg


@settings(deadline=None, max_examples=12)
@given(st.lists(ITEM, max_size=12, unique_by=lambda x: x[0]))
def test_d23_property_polls_turns_and_stop_resume_anywhere_each_item_once(items):
    """D23: 0-12 items, each only in T, only live, live first or T first, inside or outside turns, with polls and
    stop + resume between them: every item is in the chat exactly once, and no session/load happens."""
    with hyp_env() as (env, agy_home):
        cfg = asyncio.run(_d23_run(env, agy_home, items))
        # a text streamed into one block counts inside that block: each word once, and nothing else
        rest = "".join(assistant_texts(chat(env, cfg.session_id))).replace(" ", "").replace("\n", "")
        for word, *_ in items:
            assert rest.count(word) == 1, (items, rest)
            rest = rest.replace(word, "", 1)
        assert rest == "", (items, rest)
        assert acp_load_calls(env) == []
