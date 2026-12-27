"""specs/flotilla-round4.md: `flotilla runner` on its own, through its socket (docs/design.md), with the fake SDK
claude of sdk_fake.py. flotilla serve is not running here, or is a FakeServe that records the sdk_tool requests."""

import json
import os
import stat
import uuid

import pytest
from contextlib import closing
from _server_fixtures import fake_serve, running_runner
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, new_idle, start
from flotilla.drivers.base import SessionConfig
from flotilla.drivers.claude import QUESTION_TOOL, ClaudeDriver
from sdk_fixtures import (
    RunnerConn,
    call_tool,
    controls,
    emit,
    fake_alive,
    fake_argv,
    fake_op,
    rate_limit_event,
    result_files,
    runner_request,
    runner_sock,
    sdk,  # noqa: F401
    starts,
    tool_text,
    wait_inbox,
)

pytestmark = needs_screen

BOARD_TOOLS = {"whoami", "peers", "tell", "ask", "answer", "ack", "refuse", "inbox", "messages", "ask_user"}
MANAGER_TOOLS = {"board", "workspaces", "session", "task"}


def ok(reply):
    assert reply.get("type") == "reply" and reply.get("ok") is True, reply
    return reply


def value(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def item(line):
    """The chat item of a message event (DR1): under "message", or the event itself."""
    inner = line.get("message")
    return inner if isinstance(inner, dict) else line


def subscribe(flotilla, sid):
    c = RunnerConn(runner_sock(flotilla, sid))
    ok(c.request({"op": "subscribe"}))
    return c


# ---- D1: the client's options


def test_runner_starts_claude_with_session_options(sdk):
    """D1: a new runner starts the claude on PATH with bypassPermissions, the session id, the user/project/local
    setting sources, the model and effort, partial messages, and the prompt file appended; in the runner's folder."""
    prompt = sdk.base / "prompt.md"
    prompt.write_text("CONTRACT-TEXT-1 for this session\n")
    with running_runner(sdk, None, "--model", "claude-opus-5-5", "--effort", "high", "--append-file", str(prompt)) as r:
        argv = fake_argv(sdk, r.sid)
        assert value(argv, "--permission-mode") == "bypassPermissions"
        assert value(argv, "--session-id") == r.sid and value(argv, "--resume") is None
        assert value(argv, "--setting-sources") == "user,project,local"
        assert value(argv, "--model") == "claude-opus-5-5"
        assert value(argv, "--effort") == "high"
        assert "--include-partial-messages" in argv
        assert "CONTRACT-TEXT-1 for this session" in (value(argv, "--append-system-prompt") or "")
        assert (sdk.out / "sdk" / r.sid / "cwd").read_text() == str(r.folder)
        assert starts(sdk, r.sid) == ["new"]


def test_runner_socket_is_mode_600(sdk):
    """D1: the runner listens on state/run/<session id>.sock with mode 600."""
    with running_runner(sdk) as r:
        assert stat.S_IMODE(os.stat(runner_sock(sdk, r.sid)).st_mode) == 0o600


def test_claude_driver_options_disallows_ask_user_question(tmp_path, monkeypatch):
    """D2, D5: ClaudeDriver.options() sets disallowed_tools=[QUESTION_TOOL] (['AskUserQuestion']) for new and resume
    while keeping CAPABILITIES['questions'] intact."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude_bin = bin_dir / "claude"
    claude_bin.write_text("#!/bin/sh\n")
    claude_bin.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    assert QUESTION_TOOL == "AskUserQuestion"
    assert ClaudeDriver.CAPABILITIES["questions"] is True

    drv = ClaudeDriver(lambda _: None)
    for resume in (False, True):
        drv.config = SessionConfig(
            session_id="sid-1", cwd=str(tmp_path), serve_socket=tmp_path / "flotilla.sock", resume=resume
        )
        opts = drv.options()
        assert opts.disallowed_tools == ["AskUserQuestion"]


def test_claude_new_and_reload_pass_disallowed_tools_in_argv(sdk):
    """D2, D5: flotilla new and reload/resume pass '--disallowedTools', 'AskUserQuestion' in the claude subprocess
    argv."""
    start(sdk)
    n, fake = new_idle(sdk)
    sid = fake["session_id"]
    argv_new = fake_argv(sdk, sid)
    assert ("--disallowedTools", "AskUserQuestion") in list(zip(argv_new, argv_new[1:])), argv_new

    r = cli(sdk, "reload", n, "--yes", timeout=60)
    assert r.returncode == 0, r.stderr
    sdk.wait_fake(f"flotilla_{n}", timeout=30, not_pid=fake["pid"])
    assert wait_for(lambda: starts(sdk, sid) == ["new", "resume"], 15, 0.1), starts(sdk, sid)
    argv_res = fake_argv(sdk, sid)
    assert ("--disallowedTools", "AskUserQuestion") in list(zip(argv_res, argv_res[1:])), argv_res
    assert value(argv_res, "--resume") == sid, argv_res


def test_status_reports_session_and_context(sdk):
    """D1, D8: status answers busy, session_id, cwd, model, effort and the context from get_context_usage."""
    with running_runner(sdk, None, "--model", "claude-opus-5-5", "--effort", "low") as r:
        rep = ok(runner_request(sdk, r.sid, {"op": "status"}))
        assert (rep["busy"], rep["session_id"], rep["cwd"], rep["model"], rep["effort"]) == (
            False,
            r.sid,
            str(r.folder),
            "claude-opus-5-5",
            "low",
        )
        assert rep["context"] == {"used": 43210, "window": 200000, "pct": 21.6}


# ---- D1/D2: send, D3: peer and alert blocks, D7: forward


def test_send_is_queried_word_for_word(sdk):
    """D1, D2: send {id, text} is answered with the id once the text is queried; Claude gets the text as a user
    message, word for word."""
    with running_runner(sdk) as r:
        text = 'please run the tests\nand report "all" of them'
        rep = ok(runner_request(sdk, r.sid, {"op": "send", "id": "u7", "text": text}))
        assert rep.get("id") == "u7"
        assert wait_inbox(sdk, r.sid, 1) == [text]


@pytest.mark.parametrize(
    "payload,expected",
    [
        (
            {"op": "peer", "text": "can you review MR 4?", "meta": {"from": "lead", "kind": "ask", "id": "m12"}},
            '<flotilla-peer from="lead" kind="ask" id="m12">can you review MR 4?</flotilla-peer>',
        ),
        (
            {"op": "peer", "text": "lead stopped.", "meta": {"kind": "session"}},
            '<flotilla-alert kind="session">lead stopped.</flotilla-alert>',
        ),
        (
            {"op": "subagent_send", "id": "s1", "agent_id": "a1b2c3", "text": "use the v2 API"},
            '<flotilla-forward to="a1b2c3">use the v2 API</flotilla-forward>',
        ),
    ],
    ids=["peer-with-sender", "alert-without-sender", "forward-to-unseen-agent"],
)
def test_runner_message_envelope(sdk, payload, expected):
    """D3/D7: preserve the exact peer, alert and subagent forwarding envelopes."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, payload))
        assert wait_inbox(sdk, r.sid, 1) == [expected]


def test_send_during_a_turn_is_merged_and_accepted(sdk):
    """D1, D2: a send while a turn runs is accepted (reply ok) and reaches Claude in the running turn."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "long job [hold]"}))
        wait_inbox(sdk, r.sid, 1)
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u2", "text": "and one more thing"}))
        assert wait_inbox(sdk, r.sid, 2) == ["long job [hold]", "and one more thing"]


# ---- D1/D2: interrupt, set_model, stop


def test_interrupt_and_set_model_reach_the_client(sdk):
    """D1, D2: interrupt calls the client's interrupt; set_model {model} calls set_model with that model."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "work [hold]"}))
        wait_inbox(sdk, r.sid, 1)
        ok(runner_request(sdk, r.sid, {"op": "interrupt"}))
        assert wait_for(lambda: controls(sdk, r.sid, "interrupt"), 5, 0.1)
        ok(runner_request(sdk, r.sid, {"op": "set_model", "model": "claude-haiku-5"}))
        assert wait_for(lambda: [c.get("model") for c in controls(sdk, r.sid, "set_model")] == ["claude-haiku-5"], 5)


def test_stop_disconnects_and_exits(sdk):
    """D1, D6: stop is answered, then the client disconnects (Claude ends) and the runner exits."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, {"op": "stop"}))
        assert wait_for(lambda: r.proc.poll() is not None, 10, 0.1), "the runner did not exit after stop"
        assert wait_for(lambda: not fake_alive(sdk, r.sid), 10, 0.1), "claude still runs after stop"


def test_restart_resumes_with_the_prompt_file_read_again(sdk):
    """D1, D5: restart disconnects and connects again with resume = the session id, the prompt file read again;
    the runner keeps answering on the same socket."""
    prompt = sdk.base / "prompt.md"
    prompt.write_text("PROMPT VERSION ONE\n")
    with running_runner(sdk, None, "--append-file", str(prompt)) as r:
        prompt.write_text("PROMPT VERSION TWO\n")
        ok(runner_request(sdk, r.sid, {"op": "restart"}, timeout=30))
        assert wait_for(lambda: starts(sdk, r.sid) == ["new", "resume"], 15, 0.1), starts(sdk, r.sid)
        argv = fake_argv(sdk, r.sid)
        assert value(argv, "--resume") == r.sid and value(argv, "--session-id") is None
        assert "PROMPT VERSION TWO" in (value(argv, "--append-system-prompt") or "")
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "after restart"}))
        assert wait_inbox(sdk, r.sid, 1) == ["after restart"]


def test_restart_interrupts_a_turn_in_progress(sdk):
    """D5: restart during a turn interrupts it first, then resumes."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "busy [hold]"}))
        wait_inbox(sdk, r.sid, 1)
        ok(runner_request(sdk, r.sid, {"op": "restart"}, timeout=30))
        assert controls(sdk, r.sid, "interrupt"), "restart did not interrupt the running turn"
        assert wait_for(lambda: starts(sdk, r.sid) == ["new", "resume"], 15, 0.1)


# ---- D1: subscribers, D8: busy


def test_subscriber_gets_messages_and_busy_changes(sdk):
    """D1, D8 with sdk-only DR1: a subscriber gets the conversation as message events holding chat items (round 3
    shape), and status busy true from the query until the turn ends, then busy false."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "hello [hold]"}))
        assert c.wait_line(lambda l: l.get("type") == "status" and l.get("busy") is True), c.lines
        assert ok(runner_request(sdk, r.sid, {"op": "status"}))["busy"] is True
        fake_op(sdk, r.sid, {"op": "release"})
        a = c.wait_line(lambda l: l.get("type") == "message" and item(l).get("kind") == "assistant")
        assert a is not None, c.lines
        assert c.wait_line(lambda l: l.get("type") == "status" and l.get("busy") is False), c.lines
        assert ok(runner_request(sdk, r.sid, {"op": "status"}))["busy"] is False


# ---- D1: the terminal


def test_terminal_shows_the_conversation_and_typed_lines_are_queries(sdk):
    """D1: the runner prints user and assistant text to its terminal, and a line typed there is a user query."""
    with running_runner(sdk) as r:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "from the board"}))
        assert wait_for(lambda: "ack: from the board" in r.text(), 10, 0.1), r.text()[-800:]
        assert "from the board" in r.text().split("ack: from the board")[0]
        r.type("typed in the terminal")
        assert wait_inbox(sdk, r.sid, 2)[-1] == "typed in the terminal"


# ---- D14: deltas


def test_deltas_and_block_end(sdk):
    """D14: with include_partial_messages, each text and thinking delta goes to subscribers as {"type": "delta",
    "block", "index", "text"}, and the full AssistantMessage sends {"type": "block_end"}."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "go"}))
        want = [
            {"type": "delta", "block": "thinking", "index": 0, "text": "pondering "},
            {"type": "delta", "block": "thinking", "index": 0, "text": "it"},
            {"type": "delta", "block": "text", "index": 1, "text": "ack: "},
            {"type": "delta", "block": "text", "index": 1, "text": "go"},
        ]
        got = []
        for _ in want:
            line = c.wait_line(lambda l: l.get("type") == "delta")
            got.append(line)
        assert got == want
        assert c.wait_line(lambda l: l.get("type") == "block_end") == {"type": "block_end"}


# ---- D15: rate limits


def test_rate_limit_one_line_per_unified_window(sdk):
    """D15: a RateLimitEvent with raw.unifiedWindows gives one rate_limit line per window, with that window's
    status, utilization and resetsAt; the null top-level utilization is not used."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        info = {
            "status": "allowed",
            "rateLimitType": "five_hour",
            "utilization": None,
            "resetsAt": 1795000000,
            "unifiedWindows": {
                "five_hour": {"status": "allowed", "utilization": 0.52, "resetsAt": 1795000000},
                "seven_day": {"status": "allowed_warning", "utilization": 0.73, "resetsAt": 1795500000},
            },
        }
        emit(sdk, r.sid, rate_limit_event(r.sid, info))
        lines = [c.wait_line(lambda l: l.get("type") == "rate_limit") for _ in range(2)]
        got = sorted((l["rate_limit_type"], l["status"], l["utilization"], l["resets_at"]) for l in lines if l)
        assert got == [("five_hour", "allowed", 0.52, 1795000000), ("seven_day", "allowed_warning", 0.73, 1795500000)]


def test_rate_limit_without_windows_uses_its_own_fields(sdk):
    """D15: an event without unifiedWindows gives one line from its own type, status, utilization and resets_at."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        info = {"status": "rejected", "rateLimitType": "seven_day_opus", "utilization": 1.0, "resetsAt": 1795600000}
        emit(sdk, r.sid, rate_limit_event(r.sid, info))
        line = c.wait_line(lambda l: l.get("type") == "rate_limit")
        assert line is not None
        assert (line["rate_limit_type"], line["status"], line["utilization"], line["resets_at"]) == (
            "seven_day_opus",
            "rejected",
            1.0,
            1795600000,
        )
        assert c.wait_line(lambda l: l.get("type") == "rate_limit", timeout=1) is None


# ---- D16: questions

QUESTIONS = [
    {
        "question": "Which database?",
        "header": "DB",
        "multiSelect": False,
        "options": [{"label": "Postgres", "description": "relational"}, {"label": "Mongo", "description": "documents"}],
    }
]


def test_ask_user_question_is_forwarded_and_answered(sdk):
    """D16: AskUserQuestion is forwarded as {"type": "question", "id", "questions"} and waits; answer {id, answers}
    allows the tool with its input plus the answers."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        fake_op(sdk, r.sid, {"op": "ask", "tool_use_id": "toolu_q1", "questions": QUESTIONS}, wait=False)
        q = c.wait_line(lambda l: l.get("type") == "question")
        assert q == {"type": "question", "id": "toolu_q1", "questions": QUESTIONS}
        sub = RunnerConn(runner_sock(sdk, r.sid))
        assert ok(sub.request({"op": "subscribe"})).get("questions") == [q], "an open question is not listed"
        sub.close()
        ok(runner_request(sdk, r.sid, {"op": "answer", "id": "toolu_q1", "answers": {"Which database?": "Postgres"}}))
        res = wait_for(lambda: result_files(sdk, r.sid), 10, 0.1)
        assert res, "the can_use_tool request got no answer"
        body = json.loads(res[0].read_text())["response"]
        assert body["behavior"] == "allow"
        assert body["updatedInput"] == {"questions": QUESTIONS, "answers": {"Which database?": "Postgres"}}


def test_answer_without_open_question_is_refused(sdk):
    """D16: answer for an id that is not an open question is refused (ok false)."""
    with running_runner(sdk) as r:
        rep = runner_request(sdk, r.sid, {"op": "answer", "id": "toolu_none", "answers": {"x": "y"}})
        assert rep.get("ok") is False and rep.get("error"), rep


def test_other_tools_are_allowed_at_once(sdk):
    """D16: any other tool that reaches can_use_tool is allowed at once with its input."""
    with running_runner(sdk) as r, closing(subscribe(sdk, r.sid)) as c:
        resp = fake_op(sdk, r.sid, {"op": "permit", "tool_name": "Bash", "input": {"command": "ls"}}, timeout=5)
        assert resp["response"]["behavior"] == "allow"
        assert resp["response"]["updatedInput"] == {"command": "ls"}
        assert c.wait_line(lambda l: l.get("type") == "question", timeout=1) is None


# ---- D4: board tools, against a stand-in for flotilla serve


def tool_names(flotilla, sid):
    resp = fake_op(flotilla, sid, {"op": "tools"})
    return {t["name"] for t in resp["result"]["tools"]}


def test_board_tools_listed_for_every_session(sdk):
    """D4: an ordinary SDK session has the board tools (round 3 M2 and ask_user, M14) and not the manager's."""
    with running_runner(sdk) as r:
        names = tool_names(sdk, r.sid)
        assert BOARD_TOOLS <= names, names
        assert not (MANAGER_TOOLS & names), names


def test_manager_gets_the_manager_tools(sdk):
    """D4: the session whose role is manager also has board, workspaces, session and task (round 3 M3)."""
    with running_runner(sdk, None, "--role", "manager") as r:
        assert BOARD_TOOLS | MANAGER_TOOLS <= tool_names(sdk, r.sid)


CALLS = [
    ("whoami", {}, {}),
    ("peers", {}, {}),
    ("inbox", {}, {}),
    ("messages", {}, {"sender": None, "receiver": None, "since": None, "until": None, "limit": 50, "cursor": None}),
    ("tell", {"to": "lead", "text": "done with MR 4"}, {"to": "lead", "text": "done with MR 4", "require_ack": False}),
    (
        "tell",
        {"to": "lead", "text": "confirm it", "require_ack": True},
        {"to": "lead", "text": "confirm it", "require_ack": True},
    ),
    ("ask", {"to": "lead", "question": "which branch?"}, {"to": "lead", "text": "which branch?"}),
    ("answer", {"id": "m3", "text": "main"}, {"id": "m3", "text": "main"}),
    ("ack", {"id": "m4"}, {"id": "m4", "text": ""}),
    ("refuse", {"id": "m5", "reason": "not my scope"}, {"id": "m5", "text": "not my scope"}),
    ("ask_user", {"question": "ship it?"}, {"question": "ship it?", "options": None, "multi": False}),
]
MANAGER_CALLS = [
    ("board", {}, {}),
    ("workspaces", {}, {}),
    ("session", {"name": "lead"}, {"name": "lead", "chat_items": 30, "before": None, "q": None}),
    (
        "task",
        {"to": "lead", "card_title": "Fix X", "text": "please fix X"},
        {"to": "lead", "card_title": "Fix X", "text": "please fix X"},
    ),
]


def test_tool_call_is_one_sdk_tool_request(sdk):
    """D4: each board tool call is one {"op": "sdk_tool", "id": FLOTILLA_ID, "tool", "args"} request on
    state/flotilla.sock, args as flotilla mcp sends them; code 0 makes the message the tool's text."""
    fid = f"2026-11-15T00:00:00.000Z/{uuid.uuid4().hex[:6]}"
    with fake_serve(sdk) as serve, running_runner(sdk, None, "--role", "manager", env={"FLOTILLA_ID": fid}) as r:
        want = []
        for tool, arguments, args in CALLS + MANAGER_CALLS:
            is_error, text = tool_text(call_tool(sdk, r.sid, tool, arguments))
            want.append({"op": "sdk_tool", "id": fid, "tool": tool, "args": args})
            assert (is_error, json.loads(text)) == (False, {"tool": tool, "ok": True})
        assert serve.requests == want


def test_refused_tool_call_is_a_tool_error(sdk):
    """D4: a reply with code not 0 ("refused: <reason>") becomes a tool error with the reason."""
    with (
        fake_serve(sdk, reply=lambda req: {"code": 2, "message": "refused: lead is not running"}),
        running_runner(sdk, None, env={"FLOTILLA_ID": "x/1"}) as r,
    ):
        is_error, text = tool_text(call_tool(sdk, r.sid, "tell", {"to": "lead", "text": "hi"}))
        assert is_error is True and "lead is not running" in text


def test_tool_call_without_serve_is_a_tool_error(sdk):
    """D4: with flotilla serve not running, a tool call is the tool error "flotilla serve is not running"."""
    with running_runner(sdk, None, env={"FLOTILLA_ID": "x/1"}) as r:
        is_error, text = tool_text(call_tool(sdk, r.sid, "peers"))
        assert is_error is True and "flotilla serve is not running" in text
