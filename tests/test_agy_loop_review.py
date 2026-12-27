"""Tests for specs/agy-loop-fix.md from review findings 1 and 2: the D14 bullet "never a piece of another text", and the
coverage gaps the review listed (D2/D3, D13, D15, D20, D21, D23, D24, D25)."""

import asyncio
from dataclasses import replace

import pytest
from acp_fake import acp_calls, acp_load_calls, acp_op, acp_sid_of
from agy_transcript_fixtures import (  # noqa: F401
    add,
    assistant_texts,
    busy_seen,
    calls,
    chat,
    err,
    errors,
    live_end,
    live_start,
    live_text,
    result,
    tenv,
    text,
    tool_by_id,
    tools,
    transcript,
    until,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from test_agy_transcript_more import hyp_env
from test_antigravity_driver import agy_jsonl

from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver


def _find(items, s):
    return [it for it in items if it.get("kind") == "assistant" and it.get("text") == s]


def _texts(env, session_id):
    """The assistant texts of the chat, without the fake agy's prompt acknowledgements."""
    return [x for x in assistant_texts(chat(env, session_id)) if not x.startswith("ack: ")]


def _emit(env, sid, *chunks):
    acp_op(env, sid, {"op": "emit", "notifications": [live_text(c) for c in chunks]})


def _idle_count(events):
    return sum(1 for e in events if e == {"type": "status", "busy": False, "phase": "idle"})


def _pid_gone(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
        return state in ("Z", "X")
    except OSError:
        return True


def _new_pids(env):
    return [r["pid"] for r in acp_calls(env) if r["method"] == "session/new"]


# ---- D14: "never a piece of another text" (review finding 1)

PAIRS = [
    ("I will wait", "Sure, I", ["Sure,", " I"], False),
    ("OK", "OKAY fine", ["OKAY", " fine"], False),
    ("timeout", "⚠ agent executor error: timeout", ["⚠ agent executor error:", " timeout"], True),
]


# Pairwise coverage of context, order and chunking per ordinary text pair; keep
# the full warning matrix because it has the additional error side effect.
@pytest.mark.parametrize(
    "line,live,split,warn,chunked,order,ctx",
    [
        pytest.param(*PAIRS[0], False, "t_first", "idle", id="wait-sure-one-chunk-t_first-idle"),
        pytest.param(*PAIRS[0], True, "live_first", "idle", id="wait-sure-two-chunks-live_first-idle"),
        pytest.param(*PAIRS[0], True, "t_first", "turn", id="wait-sure-two-chunks-t_first-turn"),
        pytest.param(*PAIRS[0], False, "live_first", "turn", id="wait-sure-one-chunk-live_first-turn"),
        pytest.param(*PAIRS[1], True, "t_first", "idle", id="ok-okay-two-chunks-t_first-idle"),
        pytest.param(*PAIRS[1], False, "live_first", "idle", id="ok-okay-one-chunk-live_first-idle"),
        pytest.param(*PAIRS[1], False, "t_first", "turn", id="ok-okay-one-chunk-t_first-turn"),
        pytest.param(*PAIRS[1], True, "live_first", "turn", id="ok-okay-two-chunks-live_first-turn"),
        *[
            pytest.param(*PAIRS[2], chunked, order, ctx, id=f"timeout-warning-{chunk_id}-{order}-{ctx}")
            for chunked, chunk_id in ((False, "one-chunk"), (True, "two-chunks"))
            for order in ("t_first", "live_first")
            for ctx in ("idle", "turn")
        ],
    ],
)
def test_review_d14_text_from_t_and_live_text_that_differ_at_their_ends_stay_whole(tenv, line, live, split, warn, chunked, order, ctx):
    """D8 / D14 (never a piece of another text): a text shown from T and a live text that differ at an end stay whole in
    either order, idle and in a turn; the live text in one chunk, or in two chunks split inside it; a live warning gives
    one error."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    chunks = split if chunked else [live]

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        if ctx == "idle":
            if order == "t_first":
                add(t, text(1, line))
                await asyncio.sleep(0.04)  # the live text starts within the window after the line is shown
                _emit(env, sid, *chunks)
                await asyncio.sleep(0.2)
            else:
                _emit(env, sid, *chunks)
                await asyncio.sleep(0.16)  # flushed by the idle window
                add(t, text(1, line))
                await asyncio.sleep(0.16)
        else:
            if order == "t_first":
                add(t, text(1, line))
                await asyncio.sleep(0.04)
            await drv.send("[hold_bare] go", [])
            assert await until(lambda: busy_seen(events)), events
            _emit(env, sid, *chunks)
            await asyncio.sleep(0.16)
            if order == "live_first":
                add(t, text(1, line))
                await asyncio.sleep(0.08)
            acp_op(env, sid, {"op": "release"})
            assert await until(lambda: _idle_count(events) >= 1, 3.0), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    texts = _texts(env, cfg.session_id)
    assert sorted(texts) == sorted([line, live]), texts
    assert len(errors(events)) == (1 if warn else 0), events


# ---- D13: the bounds of matching a live call


def test_review_d13_live_call_whose_result_was_shown_past_the_window_is_a_new_call(tenv):
    """D13: a call and its result shown from T while idle, then a turn whose prompt is sent; once the window after that
    prompt has passed, a live call with the same input is a new call, not the T call (the replay bound is over)."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]), result(2, "Mon"))
        assert await until(lambda: (tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") or {}).get("result") == "Mon"), events
        await drv.send("[hold_bare] go", [])
        assert await until(lambda: busy_seen(events)), events
        await asyncio.sleep(0.16)  # past the window after the prompt
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_start("tc-late", "Run run_command", {"CommandLine": "date"}),
            live_end("tc-late", "completed", "Mon"),
        ]})
        await asyncio.sleep(0.08)
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: _idle_count(events) >= 1, 3.0), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert sorted(it["id"] for it in tools(items)) == ["agy_S_1_0", "tc-late"], items


def test_review_d13_live_call_unmatched_before_the_next_turn_end_is_not_matched_by_a_later_line(tenv):
    """D13: an unmatched live call can match lines only until the end of the next turn; a line of the same call after
    that turn ended is a new item."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_start("tc-u", "Run run_command", {"CommandLine": "uniq"}),
        ]})
        await asyncio.sleep(0.1)
        await drv.send("again", [])
        assert await until(lambda: _find(chat(env, cfg.session_id), "ack: again")), events
        assert await until(lambda: _idle_count(events) >= 1), events
        await asyncio.sleep(0.08)
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "uniq"})]), result(2, "out"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert sorted(it["id"] for it in tools(items)) == ["agy_S_1_0", "tc-u"], items


# ---- D15: an exact line wins over a prefix; the bound of a live text with no line


def test_review_d15_exact_line_wins_over_a_prefix_line_strictly(tenv):
    """D15: lines OK (never streamed) and OKAY fine (streamed, its line in T): the chat has exactly OK and OKAY fine."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, "OK"), text(2, "OKAY fine"))
        assert await until(lambda: len(assistant_texts(chat(env, cfg.session_id))) == 2), events
        _emit(env, sid, "OKAY fine")
        await asyncio.sleep(0.16)
        await drv.stop()

    asyncio.run(run())
    assert _texts(env, cfg.session_id) == ["OK", "OKAY fine"], chat(env, cfg.session_id)


def test_review_d15_live_text_with_no_line_does_not_take_a_later_longer_line(tenv):
    """D15: live OK that never gets a line, the next turn ends, then text(9, "OKAY fine") adds OKAY fine whole."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        _emit(env, sid, "OK")
        await asyncio.sleep(0.16)
        await drv.send("t1", [])
        assert await until(lambda: _find(chat(env, cfg.session_id), "ack: t1")), events
        assert await until(lambda: _idle_count(events) >= 1), events
        add(transcript(agy_home, sid), text(9, "OKAY fine"))
        assert await until(lambda: _find(chat(env, cfg.session_id), "OKAY fine")), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    assert _texts(env, cfg.session_id) == ["OK", "OKAY fine"], chat(env, cfg.session_id)


# ---- D2 and D21: a transcript unreadable at a start with resume; D3 with broken transcripts across resume


def test_review_d21_transcript_unreadable_at_a_start_with_resume_its_first_read_is_history(tenv):
    """D21 (and D2): T cannot be read at a start with resume; what it holds at its first successful read is history,
    and a line appended after that read shows."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv1 = AntigravityDriver(events.append)
        await drv1.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, text(1, "a"))
        assert await until(lambda: _find(chat(env, cfg.session_id), "a")), events
        await drv1.stop()
        t.unlink()
        t.mkdir()  # T exists but cannot be read
        drv2 = AntigravityDriver(events.append)
        await drv2.start(replace(cfg, resume=True))
        await asyncio.sleep(0.1)
        t.rmdir()
        add(t, text(3, "old"))  # held at the first successful read: history
        await asyncio.sleep(0.1)
        add(t, text(4, "new"))
        assert await until(lambda: _find(chat(env, cfg.session_id), "new")), events
        await asyncio.sleep(0.05)
        await drv2.stop()

    asyncio.run(run())
    assert assistant_texts(chat(env, cfg.session_id)) == ["a", "new"], chat(env, cfg.session_id)


def test_review_d3_unreadable_invalid_and_half_line_transcripts_across_resume_never_load_or_close_foreign(tenv):
    """D3: with T unreadable, then invalid JSON, then a half line, sends are answered, a resume() follows, and no
    session/load happens; every session/close comes from a process that did new or resume, and no other pid is live."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv1 = AntigravityDriver(events.append)
        await drv1.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        t.parent.mkdir(parents=True, exist_ok=True)
        t.mkdir()
        await drv1.send("a", [])
        assert await until(lambda: _find(chat(env, cfg.session_id), "ack: a")), events
        await asyncio.sleep(0.05)
        t.rmdir()
        t.write_text("{not json\n")
        await asyncio.sleep(0.08)
        t.write_text('{"step_index": 2, "type": "PLANNER_RES')
        await asyncio.sleep(0.08)
        await drv1.send("b", [])
        assert await until(lambda: _find(chat(env, cfg.session_id), "ack: b")), events
        await drv1.stop()
        drv2 = AntigravityDriver(events.append)
        await drv2.start(replace(cfg, resume=True))
        await drv2.send("c", [])
        assert await until(lambda: _find(chat(env, cfg.session_id), "ack: c")), events
        await drv2.stop()

    asyncio.run(run())
    assert acp_load_calls(env) == []
    assert errors(events) == [], events
    recs = acp_calls(env)
    starters = {r["pid"] for r in recs if r["method"] in ("session/new", "session/resume")}
    for r in recs:
        if r["method"] == "session/close":
            assert r["pid"] in starters, recs
        assert r["other_live_pid"] is None, recs


# ---- D24 and D25: warnings at a turn start, and one occurrence from both sources


def test_review_d24_unseen_warning_line_is_read_at_turn_start_and_raises_while_the_turn_runs(tenv, monkeypatch):
    """D24: an unseen warning line is read at the turn start and raises its error during that turn, before any idle
    status; with the poll set far apart, only the turn-start read can show it."""
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 5.0)
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, "⚠ oob crash"))
        await drv.send("[hold_bare] go", [])
        assert await until(lambda: busy_seen(events)), events
        assert await until(lambda: errors(events) != [], 2.0), events
        i0 = next(i for i, e in enumerate(events) if e.get("type") == "status" and e.get("busy"))
        assert not any(e.get("type") == "status" and not e.get("busy") for e in events[i0:]), events  # no idle yet
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: _idle_count(events) >= 1, 3.0), events
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == ["oob crash"], events


def test_review_d25_warning_read_by_a_poll_then_the_same_live_warning_in_the_window_is_one_error(tenv):
    """D25: a warning line shown by a poll, then the same warning streamed live within the window: one item, one error."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), err(1, "bad call"))
        assert await until(lambda: _find(chat(env, cfg.session_id), "⚠ bad call")), events
        _emit(env, sid, "⚠ bad call")
        await asyncio.sleep(0.2)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert len(_find(items, "⚠ bad call")) == 1, items
    assert errors(events) == ["bad call"], events


def test_review_d25_live_warning_flushed_at_idle_then_its_line_is_one_error_and_one_item(tenv):
    """D25: a live-only warning flushed at idle raises its error; its line read later is the same occurrence: no second
    error and no second item."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        _emit(env, sid, "⚠ bad call")
        await asyncio.sleep(0.16)
        add(transcript(agy_home, sid), err(1, "bad call"))
        await asyncio.sleep(0.2)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert len(_find(items, "⚠ bad call")) == 1, items
    assert errors(events) == ["bad call"], events


def test_review_d25_further_update_of_a_shown_call_after_a_live_warning_is_the_same_call(tenv, monkeypatch):
    """Matching rule "counts as activity after a warning": a further update of a call already shown, after a live
    warning and within the window, is that same call (no second item, its result is the update's) and the warning text
    is shown once. Whether the warning's error then comes or not is not read from the spec, so it is not asserted here."""
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.6)
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_start("c1", "Run run_command", {"CommandLine": "date"})]})
        await asyncio.sleep(0.03)
        _emit(env, sid, "⚠ bad call")
        await asyncio.sleep(0.08)
        acp_op(env, sid, {"op": "emit", "notifications": [live_end("c1", "completed", "Mon")]})  # same call, no input
        await asyncio.sleep(0.2)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["c1"], items
    assert tool_by_id(items, "c1")["result"] == "Mon", items
    assert len(_find(items, "⚠ bad call")) == 1, items


# ---- D20: stop and an unexpected exit


def test_review_d20_stop_after_a_turn_whose_chat_write_failed_returns_and_ends_the_process(tenv):
    """D20: a chat write that failed in an earlier turn does not fail stop(): idle is emitted, stop() returns, and the
    agy process has ended."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        jsonl = agy_jsonl(env.state, cfg.session_id)
        if jsonl.exists():
            jsonl.unlink()
        jsonl.mkdir(parents=True)  # every chat write fails
        add(transcript(agy_home, sid), text(1, "x"))
        await drv.send("again", [])
        assert await until(lambda: _idle_count(events) >= 1, 5.0), events
        await asyncio.wait_for(drv.stop(), 10.0)

    asyncio.run(run())
    pids = _new_pids(env)
    assert pids and all(_pid_gone(p) for p in pids), (pids, acp_calls(env))


def test_review_d20_closed_stdout_agy_is_ended_when_its_exit_is_seen_not_only_at_stop(tenv):
    """D20: an agy that closes only its stdout is ended at the unexpected exit: its pid is gone before stop() is called."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        await drv.send("[close_stdout]", [])
        assert await until(lambda: errors(events) != [], 5.0), events
        pids = _new_pids(env)
        assert pids, acp_calls(env)
        assert await until(lambda: _pid_gone(pids[0]), 5.0), ("agy still alive after its exit was seen", pids)
        await asyncio.wait_for(drv.stop(), 15.0)

    asyncio.run(run())


# ---- D23 in full: calls, repeats and multi-word texts


CONTENT = [
    ("text", "alpha bravo"),
    ("text", "charlie"),
    ("text", "delta echo foxtrot"),
    ("text", "golf"),
    ("call", "date"),
    ("call", "pwd"),
    ("call", "ls -l"),
    ("call", "{}"),
]
MODES23 = ["t", "live", "live_first", "t_first"]
ITEM23 = st.tuples(st.sampled_from(CONTENT), st.sampled_from(MODES23), st.booleans(), st.booleans(), st.booleans())


async def _d23_full_run(env, agy_home, items):
    cfg = env.config()
    events: list[dict] = []
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    sid = acp_sid_of(env, cfg.session_id)
    t = transcript(agy_home, sid)
    turn = False
    step = 1
    expected_texts: list[str] = []
    expected_calls = 0

    async def release_turn():
        """Wait for the idle event from this release."""
        before_release = len(events)
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: _idle_count(events[before_release:]) >= 1, 3.0), events

    for (kind, content), mode, in_turn, resume_after, poll_after in items:
        if in_turn and not turn:
            before_send = len(events)
            await drv.send("[hold_bare] turn", [])
            assert await until(lambda: busy_seen(events[before_send:])), events
            turn = True
        if not in_turn and turn:
            await release_turn()
            turn = False
        # In a turn, queue the live copy before yielding so fake ACP latency cannot consume the matching window.
        if kind == "text":
            s = content if mode != "live" else f"zulu{step:02d} yankee"  # an only-live item: no other content contains it
            expected_texts.append(s)
            if mode == "t":
                add(t, text(step, s))
                await asyncio.sleep(0.09)
            elif mode == "live":
                _emit(env, sid, s)
                await asyncio.sleep(0.16)
            elif mode == "live_first":
                _emit(env, sid, s)
                await asyncio.sleep(0.16)
                add(t, text(step, s))
                await asyncio.sleep(0.09)
            else:
                add(t, text(step, s))
                if not in_turn:
                    await asyncio.sleep(0.04)
                _emit(env, sid, s)
                await asyncio.sleep(0.16)
            step += 1
        else:
            if content == "{}":
                inp = {"Tok": f"{step:02d}"} if mode == "live" else {}
            else:
                inp = {"CommandLine": content if mode != "live" else f"zulu{step:02d}"}
            cid = f"c{step}"
            start = live_start(cid, "Run run_command", inp)
            end = live_end(cid, "completed", "out")
            line = calls(step, [("run_command", inp)])
            res = result(step + 1, "out")
            if mode == "t":
                add(t, line, res)
                await asyncio.sleep(0.09)
            elif mode == "live":
                acp_op(env, sid, {"op": "emit", "notifications": [start, end]})
                await asyncio.sleep(0.16)
            elif mode == "live_first":
                acp_op(env, sid, {"op": "emit", "notifications": [start, end]})
                await asyncio.sleep(0.16)
                add(t, line, res)
                await asyncio.sleep(0.09)
            else:
                add(t, line, res)
                if not in_turn:
                    await asyncio.sleep(0.04)
                acp_op(env, sid, {"op": "emit", "notifications": [start, end]})
                await asyncio.sleep(0.16)
            step += 2
            expected_calls += 1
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
    return cfg, events, expected_texts, expected_calls


@settings(deadline=None, max_examples=10)
@given(st.lists(ITEM23, max_size=12))
def test_review_d23_property_with_calls_repeats_and_multi_word_texts_each_once(items):
    """D23: 0-12 items of texts (one or several words) and calls (with {} too), repeats allowed, each only in T, only
    live, live first or T first, in or out of turns, with polls and stop + resume anywhere: every text and call is in
    the chat once, each call with its result, and no session/load happens."""
    with hyp_env() as (env, agy_home):
        cfg, events, expected_texts, expected_calls = asyncio.run(_d23_full_run(env, agy_home, items))
        items_chat = chat(env, cfg.session_id)
        norm = lambda s: s.replace(" ", "").replace("\n", "")  # noqa: E731
        got = "".join(norm(x) for x in _texts(env, cfg.session_id))
        want = "".join(norm(x) for x in expected_texts)
        assert sorted(got) == sorted(want), (items, _texts(env, cfg.session_id))
        assert len(tools(items_chat)) == expected_calls, (items, items_chat)
        assert all(it.get("result") == "out" for it in tools(items_chat)), (items, items_chat)
        assert errors(events) == [], (items, events)
        assert acp_load_calls(env) == [], acp_calls(env)


# ---- D14, last sentence: a live text found only inside a text from T is not a piece of it


REVERSE = [
    ("The check failed with ⚠ agent executor error: timeout", "⚠ agent executor error: timeout", True),
    ("All tests OK now", "OK", False),
]


@pytest.mark.parametrize("ctx", ["idle", "turn"])
@pytest.mark.parametrize("line,live,warn", REVERSE, ids=["warning-inside", "ok-inside"])
def test_review_d14_live_text_inside_a_text_from_t_is_a_second_item_whole(tenv, line, live, warn, ctx):
    """D14 (last sentence of "never a piece of another text"): a text shown from T, then a live text that is only inside
    it, not from its start, gives both whole, and one error for a warning; idle and in a turn."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, line))
        assert await until(lambda: _find(chat(env, cfg.session_id), line)), events
        if ctx == "idle":
            _emit(env, sid, live)
            await asyncio.sleep(0.2)
        else:
            await drv.send("[hold_bare] go", [])
            assert await until(lambda: busy_seen(events)), events
            _emit(env, sid, live)
            await asyncio.sleep(0.16)
            acp_op(env, sid, {"op": "release"})
            assert await until(lambda: _idle_count(events) >= 1, 3.0), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    texts = _texts(env, cfg.session_id)
    assert sorted(texts) == sorted([line, live]), texts
    assert len(errors(events)) == (1 if warn else 0), events


# ---- D13: a call's live update within the window after its result from T is the same call


def test_review_d13_live_call_updated_within_the_window_after_its_result_from_t_is_the_same_call(tenv):
    """D13 (a call's window, the side inside the bound): a call and its result shown from T while idle; a live update of
    that call with a new id, within the window after the result, is the same call: one call, the T result."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]), result(2, "Mon"))
        assert await until(lambda: (tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") or {}).get("result") == "Mon"), events
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_start("tc-in", "Run run_command", {"CommandLine": "date"}),
            live_end("tc-in", "completed", "Tue\n"),
        ]})
        await asyncio.sleep(0.16)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["agy_S_1_0"], items
    assert tool_by_id(items, "agy_S_1_0")["result"] == "Mon", items


# ---- D15: an exact line before a prefix line, live first


def test_review_d15_exact_line_wins_over_a_prefix_line_live_first(tenv):
    """D15 (exact match before a prefix, live first): live "OKAY fine" is streamed before any line; then lines OK (never
    streamed) and OKAY fine are added: the chat has exactly OK and OKAY fine, once each."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        _emit(env, sid, "OKAY fine")
        await asyncio.sleep(0.16)
        add(transcript(agy_home, sid), text(1, "OK"), text(2, "OKAY fine"))
        assert await until(lambda: len(_texts(env, cfg.session_id)) == 2), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    assert sorted(_texts(env, cfg.session_id)) == ["OK", "OKAY fine"], chat(env, cfg.session_id)
