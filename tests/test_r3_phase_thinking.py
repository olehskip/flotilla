"""specs/flotilla-round3.md V1 (the activity's phase and since) and V3 (thinking chat items)."""

import json

from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from conftest import needs_screen, wait_for
from ctl_fixtures import new_idle, now_ts, post, start

from flotilla.lifecycle.chat import transcript_chat

pytestmark = needs_screen


def activity(flotilla, n, phase, timeout=5.0):
    """The board activity of n, waiting until its phase is the one given."""
    b = flotilla.wait_board(lambda b: (b["sessions"].get(n, {}).get("activity") or {}).get("phase") == phase, timeout)
    return b["sessions"][n].get("activity") or {}


def api_request(ts):
    return {"type": "api-request", "timestamp": ts, "querySource": "repl_main_thread",
            "params": {"model": "claude-opus-5-5", "output_config": {"effort": "high"}}}


def agent_input(subagent_type, prompt, description=None):
    """An Agent/Task call's input, with a description only when one is given."""
    inp = {"subagent_type": subagent_type, "prompt": prompt}
    if description is not None:
        inp["description"] = description
    return inp


def busy_session(ctl, *, before_reply=False):
    """A session whose runner holds a turn open, so the board shows it busy (round 4 D8); the held prompt is in the
    transcript before the test appends its records."""
    start(ctl)
    n, fake = new_idle(ctl)
    if before_reply:
        limit_config = ctl.sdk_dir(fake["session_id"]) / "limit.json"
        limit_config.write_text(json.dumps({"times": 0, "hold_next": True}))
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "work [hold]"})[0] == 200
    s = ctl.wait_session(n, {"status": "busy"}, timeout=10)
    assert s["status"] == "busy", s
    assert wait_for(lambda: [i for i in ctl.get_json(f"/api/sessions/{n}/chat")["items"]
                             if i.get("text") == "work [hold]"], 10, 0.1)
    return n, fake


# ---- V1 phases

def test_phase_tool_with_input_and_since(ctl):
    """V1: an open tool_use gives phase tool with the tool, its input and since = the call's time."""
    n, _ = busy_session(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [user_prompt(at(t0, 0), "run the tests"),
                                      assistant(at(t0, 1), "a1", [tool_use("u1", "Bash", {"command": "npm test"})],
                                                usage(1, 1, 0, 0))])
    a = activity(ctl, n, "tool")
    assert (a.get("phase"), a.get("tool"), "npm test" in str(a.get("input")), a.get("since")) == (
        "tool", "Bash", True, at(t0, 1)), a


def test_phase_subagents_from_open_agent_and_task_calls(ctl):
    """V1: open Agent and Task calls give phase subagents with names: each call's description, or else its
    subagent_type; since is when the first one opened."""
    n, _ = busy_session(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(at(t0, 0), "build it"),
        assistant(at(t0, 1), "a1",
                  [tool_use("u1", "Agent", agent_input("test-writer", "write the tests", "Write parser tests"))],
                  usage(1, 1, 0, 0)),
        assistant(at(t0, 2), "a1", [tool_use("u2", "Task", agent_input("implementer", "write the code"))],
                  usage(1, 1, 0, 0))])
    a = activity(ctl, n, "subagents")
    assert (a.get("phase"), sorted(a.get("names") or []), a.get("since")) == (
        "subagents", ["Write parser tests", "implementer"], at(t0, 1)), a


def test_phase_subagents_from_recent_subagent_transcript(ctl):
    """V1: a subagent transcript written in the last 60 s gives phase subagents even with no open Agent call."""
    n, fake = busy_session(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [user_prompt(at(t0, 0), "go"),
                                      assistant(at(t0, 1), "a1", [text("starting helpers")], usage(1, 1, 0, 0))])
    path = ctl.claude_home / "projects" / "x" / fake["session_id"] / "subagents" / "agent-h1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(user_prompt(now_ts(), "check the docs")) + "\n")
    assert activity(ctl, n, "subagents").get("phase") == "subagents"


def test_phase_model_after_prompt_tool_result_and_api_request(ctl):
    """V1: with the last main record a user prompt, a tool result or an api-request and no assistant record after it,
    the phase is model, since = that record's time."""
    n, _ = busy_session(ctl, before_reply=True)
    t0 = now_ts()
    # an answer to the held prompt first, so the phase starts again at the next prompt
    ctl.fake_append(f"flotilla_{n}", [assistant(at(t0, 0), "a0", [text("on it")], usage(1, 1, 0, 0)),
                                      user_prompt(at(t0, 0), "think about it")])
    a = ctl.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("since") == at(t0, 0))["sessions"][n]
    a = a.get("activity") or {}
    assert (a.get("phase"), a.get("since")) == ("model", at(t0, 0)), a
    ctl.fake_append(f"flotilla_{n}", [assistant(at(t0, 1), "a1", [tool_use("u1", "Read", {"file_path": "/a"})],
                                                usage(1, 1, 0, 0)),
                                      tool_result(at(t0, 2), "u1")])
    a = ctl.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("since") == at(t0, 2))["sessions"][n]
    assert ((a.get("activity") or {}).get("phase"), (a.get("activity") or {}).get("since")) == ("model", at(t0, 2)), a
    ctl.fake_append(f"flotilla_{n}", [assistant(at(t0, 3), "a2", [text("one more look")], usage(1, 1, 0, 0)),
                                      api_request(at(t0, 4))])
    a = ctl.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("since") == at(t0, 4))["sessions"][n]
    assert ((a.get("activity") or {}).get("phase"), (a.get("activity") or {}).get("since")) == ("model", at(t0, 4)), a


def test_phase_idle_since_last_record(ctl):
    """V1: an idle session whose last record is an assistant text has phase idle, since = that record's time."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [user_prompt(at(t0, 0), "hi"),
                                      assistant(at(t0, 1), "a1", [text("hello")], usage(1, 1, 0, 0))])
    a = ctl.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("since") == at(t0, 1))["sessions"][n]
    assert ((a.get("activity") or {}).get("phase"), (a.get("activity") or {}).get("since")) == ("idle", at(t0, 1)), a


# ---- V3 thinking

def thinking(t):
    return {"type": "thinking", "thinking": t, "signature": "sig"}


def thinking_records(t0):
    return [
        user_prompt(at(t0, 0), "plan the parser"),
        assistant(at(t0, 1), "a1", [thinking("First idea: a Pratt parser."), thinking(""),
                                    text("I will write a Pratt parser.")], usage(1, 1, 0, 0)),
        assistant(at(t0, 2), "a2", [thinking("Check the grammar file.")], usage(1, 1, 0, 0)),
        assistant(at(t0, 3), "a2", [thinking("")], usage(1, 1, 0, 0)),
        assistant(at(t0, 4), "a2", [text("Grammar checked.")], usage(1, 1, 0, 0)),
        assistant(at(t0, 5), "a3", [thinking(""), tool_use("u1", "Bash", {"command": "ls"})], usage(1, 1, 0, 0)),
        tool_result(at(t0, 6), "u1"),
    ]


def kinds(items):
    return [(i["kind"], i.get("ts"), i.get("text")) for i in items if i["kind"] in ("thinking", "assistant", "user")]


WANT = lambda t0: [  # noqa: E731
    ("user", at(t0, 0), "plan the parser"),
    ("thinking", at(t0, 1), "First idea: a Pratt parser."),
    ("assistant", at(t0, 1), "I will write a Pratt parser."),
    ("thinking", at(t0, 2), "Check the grammar file."),
    ("assistant", at(t0, 4), "Grammar checked."),
]


def test_thinking_items_non_empty_only_before_the_text(ctl):
    """V3: each non-empty thinking block is a chat item {"kind": "thinking", "ts", "text"}, before the text of the same
    message (also when the blocks are in separate records); empty blocks give no item."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", thinking_records(t0))
    wait_for(lambda: len(ctl.get_json(f"/api/sessions/{n}/chat")["items"]) >= 6, 5)
    items = ctl.get_json(f"/api/sessions/{n}/chat")["items"]
    assert kinds(items) == WANT(t0)
    assert [set(i) for i in items if i["kind"] == "thinking"] == [{"kind", "ts", "text"}] * 2


def test_thinking_in_subagent_transcript(tmp_path):
    """V3: a subagent transcript's chat gets thinking items the same way."""
    t0 = now_ts()
    recs = [{**r, "isSidechain": True, "agentId": "h1"} for r in thinking_records(t0)]
    path = tmp_path / "agent-h1.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    assert kinds(transcript_chat(path)) == WANT(t0)


def test_search_matches_thinking(ctl):
    """V3 with J1: the chat search also matches thinking text, as a match of kind thinking."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", thinking_records(t0))
    wait_for(lambda: len(ctl.get_json(f"/api/sessions/{n}/chat")["items"]) >= 6, 5)
    got = ctl.get_json(f"/api/sessions/{n}/chat?q=pratt")["matches"]
    assert sorted((m["kind"], m["ts"]) for m in got) == sorted([("thinking", at(t0, 1)), ("assistant", at(t0, 1))])
    only = ctl.get_json(f"/api/sessions/{n}/chat?q=grammar%20file")["matches"]
    assert [(m["kind"], m["ts"]) for m in only] == [("thinking", at(t0, 2))]
