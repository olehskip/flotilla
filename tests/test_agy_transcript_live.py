"""Tests for specs/agy-loop-fix.md: the driver reads agy's transcript read-only and never loads or closes a
live conversation from a second process. Driver-level items D1-D7, D9-D12, D13-D21, D23, D24, D27, D34."""

import asyncio
import json
from dataclasses import replace

import pytest
from acp_fake import (
    acp_calls,
    acp_config,
    acp_exits,
    acp_load_calls,
    acp_op,
    acp_requests,
    acp_sid_of,
    acp_usage_calls,
)
from agy_transcript_fixtures import (
    add,
    assistant_texts,
    busy_seen,
    calls,
    chat,
    conv_db,
    delta_text,
    err,
    errors,
    idle_index,
    live_end,
    live_start,
    live_text,
    result,
    set_db,
    tenv,  # noqa: F401  (fixture)
    text,
    tool_by_id,
    tools,
    transcript,
    until,
    user,
)
from test_antigravity_driver import agy_jsonl

from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver


def _find_text(items, s):
    return [it for it in items if it.get("kind") == "assistant" and it.get("text") == s]


# ---- D1: no second process


def test_d1_transcript_lines_show_on_idle_session_without_load_or_second_process(tenv):
    """D1: T lines written on an idle session show within 1.5 s; no session/load, and every session/close comes from the
    session's own pid, also after 10 polls, a turn and stop(). No request sees another live pid."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        db = conv_db(agy_home, sid)
        set_db(db, [(1, 3)])
        await asyncio.sleep(0.05)
        set_db(db, [(1, 3), (2, 3)])
        add(t, text(1, "one"), text(2, "two"))
        assert await until(lambda: assistant_texts(chat(env, cfg.session_id))[:2] == ["one", "two"]), events
        assert acp_load_calls(env) == []
        await asyncio.sleep(0.13)  # 10 polls
        await drv.send("go", [])
        assert await until(lambda: "ack: go" in assistant_texts(chat(env, cfg.session_id))), events
        await drv.stop()

    asyncio.run(run())
    recs = acp_calls(env)
    new_pid = [r["pid"] for r in recs if r["method"] == "session/new"]
    closes = [r for r in recs if r["method"] == "session/close"]
    assert acp_load_calls(env) == []
    assert len(closes) == 1 and closes[0]["pid"] == new_pid[0], recs
    assert all(r["other_live_pid"] is None for r in recs), recs


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable", "cut", "invalid_json", "half_line"])
def test_d2_broken_transcript_gives_no_error_or_load_and_reads_again(tenv, state):
    """D2: T missing, empty, unreadable, cut to 0 bytes, with invalid JSON or ending in a half line: no error, no
    session/load, the next send is answered, and a complete line with a higher step shows once T is readable again."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    half = (json.dumps(text(1, "half"), ensure_ascii=False) + "\n").encode()

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        if state == "empty":
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text("")
        elif state == "unreadable":
            t.parent.mkdir(parents=True, exist_ok=True)
            t.mkdir()  # a folder where the file should be
        elif state == "cut":
            add(t, text(1, "one"))
            assert await until(lambda: _find_text(chat(env, cfg.session_id), "one")), events
            t.write_text("")
        elif state == "invalid_json":
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text("{not json\n")
        elif state == "half_line":
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_bytes(half[:12])
        await asyncio.sleep(0.1)
        assert acp_load_calls(env) == []
        assert errors(events) == [], events
        if state == "unreadable":
            t.rmdir()
        if state == "half_line":
            t.write_bytes(half)
            assert await until(lambda: _find_text(chat(env, cfg.session_id), "half")), events
        add(t, text(5, "back"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "back")), events
        await drv.send("ping", [])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "ack: ping")), events
        assert errors(events) == [], events
        await drv.stop()

    asyncio.run(run())
    assert acp_load_calls(env) == []


@pytest.mark.parametrize("db_state", ["missing", "corrupt", "unchanged", "active"])
def test_d4_idle_text_shows_without_any_db_change(tenv, db_state):
    """D4: idle, text(1, " hello\\n") gives one delta "hello", a block end and assistant "hello", with no busy status and
    no prompt, whatever the conversation DB is (missing, corrupt, unchanged or with active steps)."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        db = conv_db(agy_home, sid)
        if db_state == "corrupt":
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b"not a sqlite file")
        elif db_state == "unchanged":
            set_db(db, [(1, 3)])
        elif db_state == "active":
            set_db(db, [(1, 1)])
        events.clear()
        add(transcript(agy_home, sid), text(1, " hello\n"))
        assert await until(lambda: any(e.get("type") == "block_end" for e in events)), events
        await asyncio.sleep(0.05)
        assert delta_text(events) == "hello", events
        assert sum(1 for e in events if e.get("type") == "delta") == 1, events
        assert not busy_seen(events), events
        assert acp_requests(env, sid, "session/prompt") == []
        assert _find_text(chat(env, cfg.session_id), "hello")
        await drv.stop()

    asyncio.run(run())


# ---- D5 to D7: calls and results from T


def test_d5_open_call_shows_at_its_line_and_result_closes_it(tenv):
    """D5: a call line gives a tool item id agy_S_1_0 named date, without a result and without busy status; the result
    line then gives one result "Mon", not an error. The open call does not hold back idle."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"})]))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        tool = tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")
        assert tool["tool"] == "date", tool
        assert tool["result"] is None, tool
        assert "date" in str(tool["input"]), tool
        await asyncio.sleep(0.08)
        assert not busy_seen(events), events
        add(t, result(2, "Mon"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    tool = tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")
    assert tool["result"] == "Mon" and tool["error"] is False, tool
    assert len(tools(chat(env, cfg.session_id))) == 1


def test_d6_text_and_calls_on_one_line_keep_their_order_and_ids(tenv):
    """D6: a line with content "look" and calls a, b gives look, a, b in that order with ids agy_S_1_0 and agy_S_1_1;
    result lines at 2 and 3 close a and b in turn."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"}), ("run_command", {"CommandLine": "git status"})], "look"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_1") is not None), events
        items = chat(env, cfg.session_id)
        assert [(it["kind"], it.get("text") or it.get("id")) for it in items] == [
            ("assistant", "look"),
            ("tool", "agy_S_1_0"),
            ("tool", "agy_S_1_1"),
        ], items
        assert [it["tool"] for it in tools(items)] == ["date", "git status"]
        add(t, result(2, "Mon"), result(3, "clean"))
        assert await until(
            lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_1")["result"] == "clean"
        ), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert tool_by_id(items, "agy_S_1_0")["result"] == "Mon"
    assert tool_by_id(items, "agy_S_1_1")["result"] == "clean"


@pytest.mark.parametrize("status,expected_error", [("RUNNING", False), ("DONE", False), ("ERROR", True), ("INVALID", True)])
def test_d7_result_status_forms_running_is_final_and_error_statuses_are_errors(tenv, status, expected_error):
    """D7: a RUNNING result is final and no error; ERROR and INVALID are errors; the result text is the body after
    its headers."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"})]), result(2, "body-x", status))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    tool = tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")
    assert tool["result"] == "body-x", tool
    assert tool["error"] is expected_error, tool


@pytest.mark.parametrize(
    "content,expected",
    [
        ("Created At: x\nCompleted At: y\nCreated At: x\nCompleted At: y\nMon", "Mon"),
        ("Mon\nCreated At: keep", "Mon\nCreated At: keep"),
    ],
)
def test_d7_leading_time_headers_are_removed_other_content_kept_whole(tenv, content, expected):
    """D7: every leading Created At / Completed At line is removed, the pair twice here; other content is kept whole."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        rec = {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": content}
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]), rec)
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    assert tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] == expected


@pytest.mark.parametrize("error,expected", [("boom", "boom"), (None, "")])
def test_d7_empty_result_content_gives_the_line_error_text_else_empty(tenv, error, expected):
    """D7: a result whose content is empty gives the line's error text, else the empty string."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        rec = {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
               "content": "Created At: x\nCompleted At: y\n"}
        if error is not None:
            rec["error"] = error
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]), rec)
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    assert tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] == expected


def test_d7_call_without_its_line_is_closed_ended_only_after_a_higher_step(tenv):
    """D7: a call at step 1 with no line at 2 stays open until a line of a higher step (3) appears, then is closed
    with error "ended"."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"})]))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        await asyncio.sleep(0.13)
        assert tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is None, events
        add(t, text(3, "next"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    tool = tool_by_id(chat(env, cfg.session_id), "agy_S_1_0")
    assert tool["result"] == "ended" and tool["error"] is True, tool


# ---- D9 to D11: warnings, ignored lines, halves and steps


def test_d9_error_line_shows_warning_text_and_survives_a_retry(tenv):
    """D9: err(1, "bad call") gives assistant "⚠ bad call", and it still shows when agy retries afterwards (text(2))."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, err(1, "bad call"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "⚠ bad call")), events
        add(t, text(2, "retry ok"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "retry ok")), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert len(_find_text(items, "⚠ bad call")) == 1, items
    assert errors(events) == ["bad call"], events


def test_d9_empty_error_line_gives_no_warning_item(tenv):
    """D9: an ERROR_MESSAGE with an empty error gives nothing; a later valid line still shows."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, {"step_index": 1, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "content": "Error: ", "error": ""})
        add(t, text(2, "after"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "after")), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["text"] for it in items if it.get("kind") == "assistant"] == ["after"], items
    assert errors(events) == [], events


def test_d10_lines_that_give_nothing_leave_valid_lines_and_polling_intact(tenv):
    """D10: USER_INPUT, SYSTEM_MESSAGE, CHECKPOINT, empty content, unknown types, non-object and bad JSON lines, lines
    without an integer step and a GENERIC line at no call's slot give no item and no error. Each field is judged alone:
    a non-string content keeps the line's valid calls, a non-list tool_calls keeps its text; a call element that is not
    an object or has no name is skipped and the others keep their index."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    ignored = [
        user(1, "typed"),
        {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "[Notice] x"},
        {"step_index": 3, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp"},
        {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": ""},
        {"step_index": 5, "source": "MODEL", "type": "NEW_KIND", "status": "DONE", "content": "unknown type"},
        "[1, 2, 3]\n",
        "{oops\n",
        {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "no step"},
        {"step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": 5,
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "kept"}}]},
        {"step_index": 7, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "kept text",
         "tool_calls": "not a list"},
        {"step_index": 8, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "",
         "tool_calls": [5, {"args": {}}, {"name": "run_command", "args": "not an object"}]},
        result(9, "stray"),
    ]

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, *ignored)
        add(t, text(12, "valid"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "valid")), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [(it["kind"], it.get("text")) for it in items if it.get("kind") in ("user", "assistant")] == [
        ("assistant", "kept text"),
        ("assistant", "valid"),
    ], items
    assert [it["id"] for it in tools(items)] == ["agy_S_6_0", "agy_S_8_2"], items
    assert tool_by_id(items, "agy_S_8_2")["tool"] == "Run run_command", items
    assert errors(events) == [], events


def test_d11_line_written_in_two_halves_shows_once_after_the_second(tenv):
    """D11: a line cut inside a multi-byte character gives nothing after its first half and its exact text once after
    the second; a line whose step is not above the highest read gives nothing (steps 1-3 rewritten, only 4 is new)."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    line = (json.dumps(text(1, "héllo ✓"), ensure_ascii=False) + "\n").encode("utf-8")
    cut = line.index("é".encode("utf-8")) + 1

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        t.parent.mkdir(parents=True, exist_ok=True)
        with open(t, "wb") as fh:
            fh.write(line[:cut])
        await asyncio.sleep(0.08)
        assert _find_text(chat(env, cfg.session_id), "héllo ✓") == [], events
        with open(t, "ab") as fh:
            fh.write(line[cut:])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "héllo ✓")), events
        await asyncio.sleep(0.05)
        assert len(_find_text(chat(env, cfg.session_id), "héllo ✓")) == 1
        add(t, text(2, "a"), text(3, "b"), text(4, "c"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "c")), events
        t.write_text("".join(json.dumps(text(i, s), ensure_ascii=False) + "\n" for i, s in [(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e")]))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "e")), events
        await asyncio.sleep(0.05)
        await drv.stop()

    asyncio.run(run())
    texts = assistant_texts(chat(env, cfg.session_id))
    assert texts == ["héllo ✓", "a", "b", "c", "e"], texts


# ---- D12 to D16: live items and lines


def test_d12_live_items_then_their_lines_keep_one_call_and_one_text(tenv):
    """D12: a live call (title Run manage_task, input {"Action": "list"}) with its result, and live text OK, then their
    lines in T: one call (id call_x, live title and result) and one OK."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_start("call_x", "Run manage_task", {"Action": "list"}),
            live_end("call_x", "completed", "listed"),
            live_text("OK"),
        ]})
        assert await until(lambda: delta_text(events) == "OK"), events
        add(transcript(agy_home, sid), calls(1, [("manage_task", {"Action": "list"})]), result(2, "listed"), text(3, "OK"),
            text(4, "marker"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "marker")), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["call_x"], items
    assert tool_by_id(items, "call_x")["tool"] == "Run manage_task"
    assert tool_by_id(items, "call_x")["result"] == "listed"
    assert len(_find_text(items, "OK")) == 1, items


def test_d12_live_call_with_its_line_stays_open_through_idle_flush_turn_and_turn_end(tenv):
    """D12: a live call whose planner line is in T without a result stays open through the idle flush, a turn and its
    end, and does not hold back the turn; the result line then closes it."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_start("call_y", "Run run_command", {"CommandLine": "sleep 1"})]})
        await asyncio.sleep(0.08)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "sleep 1"})]))
        await asyncio.sleep(0.16)
        assert tool_by_id(chat(env, cfg.session_id), "call_y")["result"] is None, events
        await drv.send("next", [])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "ack: next")), events
        assert tool_by_id(chat(env, cfg.session_id), "call_y")["result"] is None, events
        add(t, result(2, "slept"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "call_y")["result"] is not None), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["call_y"], items
    assert tool_by_id(items, "call_y")["result"] == "slept"
    assert tool_by_id(items, "call_y")["error"] is False


def test_d12_forced_close_of_a_call_with_no_line_is_not_replaced_by_its_late_line(tenv):
    """D12: a live call with no line is closed ended at the idle flush; its line later adds neither a second call nor a
    second result."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_start("call_z", "Run run_command", {"CommandLine": "ls"})]})
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "call_z") is not None), events
        await asyncio.sleep(0.16)
        assert tool_by_id(chat(env, cfg.session_id), "call_z")["result"] is not None, events
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "ls"})]), result(2, "late"))
        await asyncio.sleep(0.16)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert len(tools(items)) == 1, items
    assert tool_by_id(items, "call_z")["error"] is True, items


def test_d13_items_shown_from_transcript_are_not_shown_again_by_the_next_turns_replay(tenv, monkeypatch):
    """D13: two calls, a warning shown from T by a poll; then a wait longer than the window and a send whose stream begins
    with the same three: each item is in the chat once, with one error."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    cwd = str(env.cwd)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"}), ("read_file", {"Path": f"{cwd}/x.md"})]),
            result(2, "Mon"), result(3, "no file", "ERROR"), err(4, "bad call"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "⚠ bad call")), events
        await asyncio.sleep(0.16)
        acp_config(env, prompt_prefix_updates=[
            live_start("tc-r1", "Run run_command", {"CommandLine": "date"}),
            live_end("tc-r1", "completed", "Mon\n"),
            live_start("tc-r2", "Run read_file", {"Path": f"{cwd}/x.md"}),
            live_end("tc-r2", "failed", "no file"),
            live_text("⚠ bad call"),
        ])
        await drv.send("again", [])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "ack: again")), events
        await asyncio.sleep(0.13)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["agy_S_1_0", "agy_S_1_1"], items
    assert [it["tool"] for it in tools(items)] == ["date", "File x.md"], items
    assert len(_find_text(items, "⚠ bad call")) == 1, items
    assert errors(events) == ["bad call"], events


def test_d13_warning_shown_from_transcript_is_a_new_item_when_the_turn_starts_after_the_window(tenv, monkeypatch):
    """D13: a warning shown from T while idle, and the same one streamed in a turn that starts later than the window
    after its prompt, are two items and two errors."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), err(1, "same"))
        assert await until(lambda: errors(events) == ["same"]), events
        acp_config(env, prompt_prefix_updates=[live_text("⚠ same")], prompt_prefix_delay=0.8)
        await drv.send("[hold_bare] go", [])
        assert await until(lambda: delta_text(events) == "⚠ same", 3.0), events
        await asyncio.sleep(0.13)
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: sum(1 for e in events if e == {"type": "status", "busy": False, "phase": "idle"}) >= 2, 3.0), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == ["same", "same"], events
    assert len(_find_text(chat(env, cfg.session_id), "⚠ same")) == 2


def test_d13_turn_start_replay_matches_the_live_item_and_keeps_the_transcript_line_as_shown(tenv):
    """D13: the line of a call shown from T, with its live update streamed in the next turn, gives one call (the T id)
    with one result, the live terminal update closing it."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), calls(1, [("run_command", {"CommandLine": "date"})]), text(2, "OK"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_1_0") is not None), events
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "OK")), events
        acp_config(env, prompt_prefix_updates=[
            live_start("tc-x", "Run run_command", {"CommandLine": "date"}),
            live_end("tc-x", "completed", "Mon"),
            live_text("OK"),
        ])
        await drv.send("again", [])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "ack: again")), events
        await asyncio.sleep(0.1)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["agy_S_1_0"], items
    assert tool_by_id(items, "agy_S_1_0")["result"] == "Mon", items
    assert len(_find_text(items, "OK")) == 1, items


@pytest.mark.parametrize(
    "order,live,lines,joined,count",
    [
        ("live_first", ["part 1 ", "part 2"], [text(1, "part 1 part 2")], "part1part2", 1),
        ("t_first", ["part 1 ", "part 2"], [text(1, "part 1 part 2")], "part1part2", 1),
        ("t_first", ["A", "B"], [text(1, "A"), text(2, "B")], "AB", 2),
        ("live_first", ["A", "B"], [text(1, "A"), text(2, "B")], "AB", 1),
        ("t_first", ["hi there"], [text(1, "hi  there\n")], "hithere", 1),
    ],
)
def test_d14_split_or_joined_text_in_either_order_adds_nothing(tenv, order, live, lines, joined, count):
    """D14: live text split or joined against lines, in either arrival order, adds nothing."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)

        async def emit():
            acp_op(env, sid, {"op": "emit", "notifications": [live_text(s) for s in live]})
            await asyncio.sleep(0.05)

        if order == "live_first":
            await emit()
            await asyncio.sleep(0.16)
            add(t, *lines)
        else:
            add(t, *lines)
            await asyncio.sleep(0.08)
            await emit()
        add(t, text(20, "marker"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "marker")), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    texts = [x for x in assistant_texts(items) if x != "marker"]
    assert "".join(texts).replace(" ", "").replace("\n", "") == joined.replace(" ", "").replace("\n", ""), texts
    assert len(texts) == count, texts


def test_d14_warning_split_across_live_and_transcript_gives_one_error_in_either_order(tenv):
    """D14: live "Working...\\n⚠ agent executor error: X" against text "Working..." gives one Working... and one warning,
    as one text when live came first and as the added warning when T came first; one error in both."""
    env, agy_home = tenv
    results = {}
    for order in ("live_first", "t_first"):
        cfg = env.config()
        events: list[dict] = []

        async def run(order=order, cfg=cfg, events=events):
            drv = AntigravityDriver(events.append)
            await drv.start(cfg)
            sid = acp_sid_of(env, cfg.session_id)
            t = transcript(agy_home, sid)
            if order == "live_first":
                acp_op(env, sid, {"op": "emit", "notifications": [live_text("Working...\n⚠ agent executor error: X")]})
                assert await until(lambda: delta_text(events).endswith("X")), events
                await asyncio.sleep(0.16)
                add(t, text(1, "Working..."), text(2, "marker"))
            else:
                add(t, text(1, "Working..."), text(2, "marker"))
                await asyncio.sleep(0.08)
                acp_op(env, sid, {"op": "emit", "notifications": [live_text("Working...\n⚠ agent executor error: X")]})
            assert await until(lambda: _find_text(chat(env, cfg.session_id), "marker")), events
            await asyncio.sleep(0.2)
            await drv.stop()

        asyncio.run(run())
        results[order] = (errors(events), "".join(x for x in assistant_texts(chat(env, cfg.session_id)) if x != "marker").replace(" ", "").replace("\n", ""))
    for order, (errs, joined) in results.items():
        assert len(errs) == 1, (order, errs)
        assert joined == "Working...⚠agentexecutorerror:X", (order, joined)


def test_d14_live_ab_after_a_shown_from_transcript_adds_b(tenv):
    """D14: live "AB" after only text A was shown from T adds B."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, "A"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "A")), events
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("A"), live_text("B")]})
        await asyncio.sleep(0.16)
        await drv.stop()

    asyncio.run(run())
    assert assistant_texts(chat(env, cfg.session_id)) == ["A", "B"]


def test_d15_live_text_cut_short_adds_only_the_rest(tenv):
    """D15: live "part 1 " flushed while quiet, then text(1, "part 1 part 2") adds only "part 2"."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("part 1 ")]})
        await asyncio.sleep(0.16)
        add(transcript(agy_home, sid), text(1, "part 1 part 2"))
        await asyncio.sleep(0.13)
        await drv.stop()

    asyncio.run(run())
    assert assistant_texts(chat(env, cfg.session_id)) == ["part 1 ", "part 2"]


def test_d15_exact_match_wins_over_prefix_and_bound_holds(tenv):
    """D15: lines OK (never streamed) and OKAY fine (streamed, its line in T) give both once each; live OK that never gets
    a line, a turn ends, then text(9, "OKAY fine") adds OKAY fine whole."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, text(1, "OK"), text(2, "OKAY fine"))
        assert await until(lambda: len(assistant_texts(chat(env, cfg.session_id))) == 2), events
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("OKAY fine")]})
        await asyncio.sleep(0.16)
        await drv.stop()
        # second part (its own session): a live OK with no line, two turns end, then the line for OKAY fine
        cfg2 = env.config()
        drv2 = AntigravityDriver(events.append)
        await drv2.start(cfg2)
        sid2 = acp_sid_of(env, cfg2.session_id)
        acp_op(env, sid2, {"op": "emit", "notifications": [live_text("OK")]})
        await asyncio.sleep(0.16)
        await drv2.send("t1", [])
        assert await until(lambda: _find_text(chat(env, cfg2.session_id), "ack: t1")), events
        await drv2.send("t2", [])
        assert await until(lambda: _find_text(chat(env, cfg2.session_id), "ack: t2")), events
        add(transcript(agy_home, sid2), text(9, "OKAY fine"))
        assert await until(lambda: _find_text(chat(env, cfg2.session_id), "OKAY fine")), events
        await asyncio.sleep(0.08)
        await drv2.stop()
        seen_part2.extend(assistant_texts(chat(env, cfg2.session_id)))

    seen_part2: list[str] = []
    asyncio.run(run())
    ours = [x for x in assistant_texts(chat(env, cfg.session_id)) if x in ("OK", "OKAY fine")]
    assert ours == ["OK", "OKAY fine"], ours
    ours2 = [x for x in seen_part2 if x in ("OK", "OKAY fine", " fine")]
    assert ours2 == ["OK", "OKAY fine"], seen_part2


def test_d16_repeats_show_twice_and_a_live_call_with_a_repeat_line(tenv):
    """D16: two calls with the same input in T show twice, and so do two OK texts; a call seen live matches its one line
    while the repeat line shows as a second call."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, calls(1, [("run_command", {"CommandLine": "date"})]), result(2, "a"),
            calls(3, [("run_command", {"CommandLine": "date"})]), result(4, "b"), text(5, "OK"), text(6, "OK"))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_3_0") is not None), events
        assert await until(lambda: len(_find_text(chat(env, cfg.session_id), "OK")) == 2), events
        await drv.stop()
        cfg2 = env.config()
        drv2 = AntigravityDriver(events.append)
        await drv2.start(cfg2)
        sid2 = acp_sid_of(env, cfg2.session_id)
        acp_op(env, sid2, {"op": "emit", "notifications": [live_start("live1", "Run run_command", {"CommandLine": "pwd"}),
                                                           live_end("live1", "completed", "/x\n")]})
        assert await until(lambda: tool_by_id(chat(env, cfg2.session_id), "live1") is not None), events
        add(transcript(agy_home, sid2), calls(11, [("run_command", {"CommandLine": "pwd"})]), result(12, "/x"),
            calls(13, [("run_command", {"CommandLine": "pwd"})]), result(14, "/y"))
        assert await until(lambda: tool_by_id(chat(env, cfg2.session_id), "agy_S_13_0") is not None), events
        await asyncio.sleep(0.1)
        await drv2.stop()
        seen_part2.extend(tools(chat(env, cfg2.session_id)))

    seen_part2: list[dict] = []
    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert [it["id"] for it in tools(items)] == ["agy_S_1_0", "agy_S_3_0"], items
    assert len(_find_text(items, "OK")) == 2
    assert [it["id"] for it in seen_part2] == ["live1", "agy_S_13_0"], seen_part2


# ---- D17 to D19: turn start, before a live item, turn end


def test_d17_unseen_lines_and_buffered_live_text_come_before_the_turn_user_record(tenv, monkeypatch):
    """D17: an unseen T line, then a buffered live text, then a send right after the append: the line, the live text and
    the user record come in that order."""
    env, agy_home = tenv
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("later")]})
        assert await until(lambda: delta_text(events) == "later"), events
        add(transcript(agy_home, sid), text(1, "earlier"))
        await drv.send("next", [])
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "ack: next")), events
        await drv.stop()

    asyncio.run(run())
    kinds = [(it["kind"], it.get("text")) for it in chat(env, cfg.session_id) if it.get("kind") in ("user", "assistant")]
    assert kinds.index(("assistant", "earlier")) < kinds.index(("assistant", "later")) < kinds.index(("user", "next")), kinds


def test_d18_unseen_line_comes_before_a_live_item_while_idle(tenv):
    """D18: an unseen T line, then a live text with no earlier item: the line comes first."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, "earlier"))
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("now")]})
        assert await until(lambda: len(assistant_texts(chat(env, cfg.session_id))) == 2), events
        await drv.stop()

    asyncio.run(run())
    assert assistant_texts(chat(env, cfg.session_id)) == ["earlier", "now"]


def test_d19_in_a_turn_no_poll_adds_items_and_turn_end_adds_them_before_idle(tenv):
    """D19: a line written during a turn is not shown by polls; at the turn's end it is added before the idle status."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        events.clear()
        await drv.send("[hold_bare] wait", [])
        assert await until(lambda: busy_seen(events)), events
        assert await until(lambda: acp_requests(env, sid, "session/prompt")), events  # the turn-start read is done
        add(transcript(agy_home, sid), text(1, "during turn"))
        await asyncio.sleep(0.16)
        assert _find_text(chat(env, cfg.session_id), "during turn") == [], events
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events)), events
        await drv.stop()

    asyncio.run(run())
    msg_idx = [i for i, e in enumerate(events) if e.get("type") == "message" and e["message"].get("text") == "during turn"]
    assert msg_idx and msg_idx[0] < idle_index(events), events
    assert len(_find_text(chat(env, cfg.session_id), "during turn")) == 1


# ---- D20: stop and exit read the transcript once more


def test_d20_stop_reads_the_transcript_once_more_closes_calls_and_drops_a_half_line(tenv):
    """D20: lines not yet shown are added before stop() returns; result lines close their calls; a call still without a
    result is closed "ended"; a half line is dropped; a second stop() adds nothing."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, text(1, "last"), calls(2, [("run_command", {"CommandLine": "date"})]), result(3, "Mon"),
            calls(4, [("run_command", {"CommandLine": "ls"})]))
        t.parent.mkdir(parents=True, exist_ok=True)
        with open(t, "a", encoding="utf-8") as fh:
            fh.write('{"step_index": 5, "type": "PLANNER_RES')
        await drv.stop()
        before = chat(env, cfg.session_id)
        await drv.stop()
        assert chat(env, cfg.session_id) == before

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert assistant_texts(items) == ["last"], items
    assert tool_by_id(items, "agy_S_2_0")["result"] == "Mon", items
    assert tool_by_id(items, "agy_S_4_0")["result"] == "ended", items
    assert tool_by_id(items, "agy_S_4_0")["error"] is True, items


def test_d20_stop_during_a_turn_flushes_buffered_text_and_cancels_an_open_call(tenv, monkeypatch):
    """D20: a stop during a turn flushes the buffered live text and closes a live call with no line as cancelled."""
    env, agy_home = tenv
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        await drv.send("[hold_bare] go", [])
        assert await until(lambda: busy_seen(events)), events
        acp_op(env, sid, {"op": "emit", "notifications": [
            live_text("buffered"),
            live_start("call_hold", "Run run_command", {"CommandLine": "sleep 9"}),
        ]})
        assert await until(lambda: delta_text(events) == "buffered"), events
        await asyncio.sleep(0.05)
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert "buffered" in assistant_texts(items), items
    assert tool_by_id(items, "call_hold")["error"] is True, items
    assert tool_by_id(items, "call_hold")["result"] == "cancelled", items


def test_d20_idle_stop_leaves_buffered_live_text_unrecorded_unless_the_transcript_has_it(tenv, monkeypatch):
    """D20: live text still buffered at an idle stop stays unrecorded."""
    env, agy_home = tenv
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("unrecorded")]})
        assert await until(lambda: delta_text(events) == "unrecorded"), events
        await drv.stop()

    asyncio.run(run())
    assert assistant_texts(chat(env, cfg.session_id)) == []


def test_d20_unexpected_exit_reads_the_transcript_and_flushes_live_text(tenv, monkeypatch):
    """D20: an exit during a turn adds the unshown transcript lines and flushes the buffered live text."""
    env, agy_home = tenv
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 10.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        acp_op(env, sid, {"op": "emit", "notifications": [live_text("pending")]})
        assert await until(lambda: delta_text(events) == "pending"), events
        add(transcript(agy_home, sid), text(1, "tail"))
        await drv.send("[eof]", [])
        assert await until(lambda: errors(events) != [] or any(e.get("type") == "status" and not e.get("busy") for e in events), 3.0), events
        await drv.stop()

    asyncio.run(run())
    items = chat(env, cfg.session_id)
    assert "tail" in assistant_texts(items) and "pending" in assistant_texts(items), items


def test_d20_failed_write_of_the_chat_file_does_not_fail_stop(tenv):
    """D20: a stop whose transcript read and chat write fail still returns, and the agy process has ended."""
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
        jsonl.mkdir(parents=True)  # a folder where the chat file should be: writes fail
        add(transcript(agy_home, sid), text(1, "lost"))
        await asyncio.wait_for(drv.stop(), 10.0)
        return sid

    sid = asyncio.run(run())
    pids = {r["pid"] for r in acp_calls(env) if r["method"] == "session/new"}
    exited = {r["pid"] for r in acp_exits(env)}
    assert pids and pids <= exited, (pids, exited)


# ---- D21: start with resume


def test_d21_resume_shows_only_lines_written_after_the_start_once_each(tenv):
    """D21: a text shown and one appended just before stop are kept once; lines written while no runner ran are not
    copied; a line agy appends during session/resume and one written just after it show once."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv1 = AntigravityDriver(events.append)
        await drv1.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        t = transcript(agy_home, sid)
        add(t, text(1, "a"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "a")), events
        add(t, text(2, "b"))
        await drv1.stop()
        add(t, text(3, "d"))  # no runner ran: not copied
        acp_config(env, resume_append=[text(4, "during resume")])
        drv2 = AntigravityDriver(events.append)
        await drv2.start(replace(cfg, resume=True))
        add(t, text(5, "c"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "c")), events
        await asyncio.sleep(0.1)
        await drv2.stop()

    asyncio.run(run())
    texts = assistant_texts(chat(env, cfg.session_id))
    assert texts == ["a", "b", "during resume", "c"], texts


# ---- D24: warnings


@pytest.mark.parametrize("kind", ["text", "err"])
def test_d24_last_unstreamed_warning_line_raises_one_error_when_idle(tenv, kind):
    """D24: an unstreamed warning line read by a poll while idle raises its error (oob crash, bad call), once."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []
    line = text(1, "⚠ oob crash") if kind == "text" else err(1, "bad call")
    expected = "oob crash" if kind == "text" else "bad call"

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), line)
        assert await until(lambda: errors(events) != []), events
        await asyncio.sleep(0.1)
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == [expected], events


def test_d24_warning_at_turn_end_comes_before_the_idle_status(tenv):
    """D24: a warning line left unstreamed in a turn raises its error at the turn's end, before the idle status."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        events.clear()
        await drv.send("[hold_bare] w", [])
        assert await until(lambda: busy_seen(events)), events
        add(transcript(agy_home, sid), text(1, "⚠ turn end"))
        await asyncio.sleep(0.1)
        acp_op(env, sid, {"op": "release"})
        assert await until(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events)), events
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == ["turn end"], events
    err_i = next(i for i, e in enumerate(events) if e.get("type") == "error")
    assert err_i < idle_index(events), events


def test_d24_warning_followed_by_a_call_in_the_same_read_raises_nothing(tenv):
    """D24: a ⚠ text followed in the same read by a call raises no error."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), text(1, "⚠ recovered"), calls(2, [("run_command", {"CommandLine": "date"})]))
        assert await until(lambda: tool_by_id(chat(env, cfg.session_id), "agy_S_2_0") is not None), events
        await asyncio.sleep(0.1)
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == [], events


def test_d24_three_line_error_raises_nothing(tenv):
    """D24: a three-line err does not raise: its last line has no ⚠."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), err(1, "a\nb\nc"), text(2, "marker"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "marker")), events
        await asyncio.sleep(0.08)
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == [], events


@pytest.mark.parametrize("live,expected", [("recovered", []), ("⚠ bad call", ["bad call"])])
def test_d24_d25_unseen_warning_then_live_item_decides(tenv, live, expected):
    """D24/D25: an unseen err(1, "bad call") then a live "recovered" raises none; the same line then a live
    "⚠ bad call" raises one error."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        add(transcript(agy_home, sid), err(1, "bad call"))
        acp_op(env, sid, {"op": "emit", "notifications": [live_text(live)]})
        add(transcript(agy_home, sid), text(2, "marker"))
        assert await until(lambda: _find_text(chat(env, cfg.session_id), "marker")), events
        await asyncio.sleep(0.13)
        await drv.stop()

    asyncio.run(run())
    assert errors(events) == expected, events


# ---- D27 and D34: paths that start, stop or resume agy; the usage probe


def test_d27_start_send_peer_model_stop_resume_and_resume_by_name_never_load(tenv):
    """D27: new, send, peer, set_model, stop, a start with resume, resume() and interrupt send no session/load; resume
    sends session/resume from a process that no other live pid shares."""
    env, agy_home = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        await drv.send("one", [])
        await drv.peer("peer note", {"kind": "session"})
        await drv.set_model("gemini-2.5-flash")
        await drv.stop()
        drv2 = AntigravityDriver(events.append)
        await drv2.start(replace(cfg, resume=True))
        await drv2.resume(cfg.session_id)
        await drv2.interrupt()
        await drv2.stop()

    asyncio.run(run())
    recs = acp_calls(env)
    assert acp_load_calls(env) == []
    resumes = [r for r in recs if r["method"] == "session/resume"]
    assert len(resumes) == 2, recs
    assert all(r["other_live_pid"] is None for r in recs), recs


def test_d34_usage_probe_is_still_the_plain_usage_command(tenv):
    """D34: the usage probe is `agy -p /usage --output-format json`, with no session id."""
    env, _ = tenv
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        assert await until(lambda: acp_usage_calls(env) != [], 5.0), events
        await drv.stop()

    asyncio.run(run())
    calls_ = acp_usage_calls(env)
    assert calls_ and calls_[0]["args"] == ["-p", "/usage", "--output-format", "json"], calls_
    assert not any(a for a in calls_[0]["args"] if "session" in a.lower()), calls_
