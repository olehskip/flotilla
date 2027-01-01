"""Tests for specs/dead-ask-user.md D1-D3: marking unanswered AskUserQuestion items dead and frontend/doc contracts."""

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import assistant, chat_user_text, now_ts, post, result, start
from sdk_fixtures import fake_op, sdk, sdk_new  # noqa: F401

from support.frontend_harness import needs_node, run_react as _run_react
from test_codex_cmd_output_questions import _run_fe_node

from flotilla import control
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts

QUESTIONS = [
    {
        "question": "Which database?",
        "header": "DB",
        "multiSelect": False,
        "options": [
            {"label": "Postgres", "description": "relational"},
            {"label": "Mongo", "description": "documents"},
        ],
    }
]


def ts_offset(seconds: float) -> str:
    t = datetime.now(UTC) + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ask_record(ts: str | None, uid: str = "toolu_ask1", mid: str = "msg_ask1") -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": mid,
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "tool_use", "id": uid, "name": "AskUserQuestion", "input": {"questions": QUESTIONS}}],
            "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        },
    }


def make_server(
    tmp_path: Path,
    *,
    kind: str = "sdk",
    running: bool = True,
    status: str = "idle",
) -> tuple[Server, str, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    server = Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )
    name = "w1"
    claude_sid = str(uuid.uuid4())
    server.log.append({
        "ts": "2026-11-19T00:00:00.000Z",
        "type": "session_new",
        "id": uuid.uuid4().hex,
        "name": name,
        "agent": "claude",
        "screen": f"flotilla_{name}",
        "dir": str(tmp_path / name),
        "session_id": claude_sid,
        "kind": kind,
        "role": "worker",
    })
    server.log.append({
        "ts": "2026-11-19T00:00:01.000Z",
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": status,
        "session_id": claude_sid,
        "cwd": str(tmp_path / name),
    })
    return server, name, claude_sid


def load_main_transcript(server: Server, claude_sid: str, recs: list[dict]) -> SessionTranscripts:
    path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    st = SessionTranscripts(server.config.claude_home, claude_sid)
    st.update(server.config.harness)
    server.transcripts[claude_sid] = st
    return st


def load_subagent_transcript(
    server: Server, claude_sid: str, agent_id: str, main_recs: list[dict], sub_recs: list[dict]
) -> SessionTranscripts:
    main_path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
    main_path.write_text("".join(json.dumps(r) + "\n" for r in main_recs))
    sub_path = server.config.claude_home / "projects" / "x" / claude_sid / "subagents" / f"agent-{agent_id}.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    sub_path.write_text("".join(json.dumps(r) + "\n" for r in sub_recs))
    st = SessionTranscripts(server.config.claude_home, claude_sid)
    st.update(server.config.harness)
    server.transcripts[claude_sid] = st
    return st


def fake_link(*question_ids: str, busy: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        connected=True,
        busy=busy,
        questions={qid: {"id": qid, "questions": QUESTIONS} for qid in question_ids},
    )


def get_chat(server: Server, name: str, after: int | None = None, limit: int = 200, agent: str | None = None) -> dict:
    return asyncio.run(control.chat(server, name, after, limit, agent))


def ask_items_of(page: dict) -> list[dict]:
    return [i for i in page["items"] if i.get("kind") == "tool" and i.get("tool") == "AskUserQuestion"]


# ---- D1: backend dead-question detection


def test_live_unanswered_ask_in_link_questions_is_not_dead(tmp_path):
    """D1 (Boundaries): an unanswered AskUserQuestion in link.questions with no later turn stays live (not dead),
    even when older than 5 seconds."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True, status="busy")
    t_prompt = ts_offset(-610)
    t_ask = ts_offset(-600)
    load_main_transcript(server, claude_sid, [
        chat_user_text(t_prompt, "choose db"),
        ask_record(t_ask, uid="toolu_live"),
    ])
    server.runners[claude_sid] = fake_link("toolu_live", busy=True)

    page = get_chat(server, name)
    [ask] = ask_items_of(page)
    assert not ask.get("dead"), ask
    assert page["cursor"] == "1", page


def test_answered_ask_never_marked_dead(tmp_path):
    """D1 (Boundaries): an AskUserQuestion with result is not None is never marked dead, even when followed by a later
    turn and when the session has stopped."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=False)
    t0 = ts_offset(-60)
    load_main_transcript(server, claude_sid, [
        chat_user_text(t0, "choose db"),
        ask_record(ts_offset(-55), uid="toolu_done"),
        result(ts_offset(-50), "toolu_done", 'Your questions have been answered: "Which database?"="Postgres"'),
        chat_user_text(ts_offset(-40), "continue"),
    ])

    page = get_chat(server, name)
    [ask] = ask_items_of(page)
    assert ask["result"] is not None
    assert "dead" not in ask, ask


@pytest.mark.parametrize(
    "later_kind",
    [
        "user",
        "compaction",
        "message",
        "alert",
        "notice",
        "assistant_diff_ts",
        "thinking_diff_ts",
        "tool_diff_ts",
        "after_tool_result_same_ts",
    ],
)
def test_later_turn_marks_unanswered_ask_dead_even_on_live_runner(tmp_path, later_kind):
    """D1: any later turn item (user, compaction, message, alert, notice, or later assistant/thinking/tool block with a
    different ts or after a tool result) marks an unanswered AskUserQuestion dead, even when running=True and in link.questions."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True, status="busy")
    t_ask = now_ts()
    t_later = ts_offset(2)
    recs = [
        chat_user_text(ts_offset(-1), "start"),
        ask_record(t_ask, uid="toolu_superseded"),
    ]
    if later_kind == "user":
        recs.append(chat_user_text(t_later, "never mind, do X"))
    elif later_kind == "compaction":
        recs.append({
            "type": "system",
            "subtype": "compact_boundary",
            "content": "Conversation compacted",
            "timestamp": t_later,
            "level": "info",
            "compactMetadata": {"trigger": "auto", "preTokens": 100000, "durationMs": 1000},
        })
    elif later_kind == "message":
        recs.append(chat_user_text(t_later, '<flotilla-peer from="lead" kind="info" id="m1">update</flotilla-peer>'))
    elif later_kind == "alert":
        recs.append(chat_user_text(t_later, '<flotilla-alert kind="session">lead stopped.</flotilla-alert>'))
    elif later_kind == "notice":
        recs.append(chat_user_text(t_later, '<flotilla-forward to="sub1">go on</flotilla-forward>'))
    elif later_kind == "assistant_diff_ts":
        recs.append(assistant(t_later, "m_later", [{"type": "text", "text": "moving on"}]))
    elif later_kind == "thinking_diff_ts":
        recs.append(assistant(t_later, "m_later", [{"type": "thinking", "thinking": "next step", "signature": "s"}]))
    elif later_kind == "tool_diff_ts":
        recs.append(assistant(t_later, "m_later", [{"type": "tool_use", "id": "u_later", "name": "Bash", "input": {"command": "ls"}}]))
    elif later_kind == "after_tool_result_same_ts":
        recs.extend([
            assistant(t_ask, "m_bash", [{"type": "tool_use", "id": "u_bash", "name": "Bash", "input": {"command": "ls"}}]),
            result(t_ask, "u_bash", "ok"),
            assistant(t_ask, "m_after", [{"type": "text", "text": "continued at same ts"}]),
        ])

    load_main_transcript(server, claude_sid, recs)
    server.runners[claude_sid] = fake_link("toolu_superseded", busy=True)

    page = get_chat(server, name)
    [ask] = ask_items_of(page)
    assert ask.get("dead") is True, (later_kind, ask)


def test_parallel_block_at_same_ts_without_tool_result_not_later_turn(tmp_path):
    """D1: a parallel tool_use or assistant text block at the same ts with no tool result is not a later turn."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True, status="busy")
    t_ask = now_ts()
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-1), "start"),
        ask_record(t_ask, uid="toolu_parallel"),
        assistant(t_ask, "m_par", [{"type": "tool_use", "id": "u_par", "name": "Read", "input": {"file_path": "/a"}}]),
    ])
    server.runners[claude_sid] = fake_link("toolu_parallel", busy=True)

    page = get_chat(server, name)
    [ask] = ask_items_of(page)
    assert not ask.get("dead"), ask


def test_later_turn_after_page_boundary_still_marks_ask_dead(tmp_path):
    """D1: control.chat() checks full items before paging, so a later turn past the page boundary marks the question dead."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True, status="busy")
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-3), "first"),
        ask_record(ts_offset(-2), uid="toolu_paged"),
        chat_user_text(ts_offset(-1), "later turn after page end"),
    ])
    server.runners[claude_sid] = fake_link("toolu_paged", busy=True)

    first_slice = get_chat(server, name, after=0, limit=2)
    assert len(first_slice["items"]) == 2
    assert first_slice["items"][1]["id"] == "toolu_paged"
    assert first_slice["items"][1].get("dead") is True, first_slice

    single_slice = get_chat(server, name, after=1, limit=1)
    assert [i["id"] for i in single_slice["items"]] == ["toolu_paged"]
    assert single_slice["items"][0].get("dead") is True, single_slice


@pytest.mark.parametrize("kind", ["sdk", "screen"])
def test_stopped_session_marks_unanswered_ask_dead(tmp_path, kind):
    """D1: when session['running'] is False, an unanswered AskUserQuestion is marked dead even if recent with no later turn."""
    server, name, claude_sid = make_server(tmp_path, kind=kind, running=False)
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-1), "ask me"),
        ask_record(now_ts(), uid="toolu_stopped"),
    ])

    page = get_chat(server, name)
    [ask] = ask_items_of(page)
    assert ask.get("dead") is True, ask


@pytest.mark.parametrize(("age", "dead"), [(0, False), (6, True), (None, True)])
def test_sdk_missing_link_respects_grace_and_marks_dead_after_5s(tmp_path, age, dead):
    """D1: Keep fresh unanswered questions live and expire stale or undated ones without a runner."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True)
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-8), "ask me"),
        ask_record(None if age is None else ts_offset(-age), uid="toolu_nolink"),
    ])
    [question] = ask_items_of(get_chat(server, name))
    assert question["id"] == "toolu_nolink"
    assert question.get("dead", False) is dead


def test_sdk_question_not_in_link_respects_5s_grace(tmp_path):
    """D1: on a running SDK session with a link, a question absent from link.questions stays live within 5s grace
    and turns dead at >= 5s (or when ts is missing)."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True)
    server.runners[claude_sid] = fake_link()

    # Within 5s grace: not dead yet.
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-1), "recent"),
        ask_record(now_ts(), uid="toolu_fresh"),
    ])
    [fresh] = ask_items_of(get_chat(server, name))
    assert not fresh.get("dead"), fresh

    # Past 5s grace (10s old) and still not in link.questions (e.g. after runner reload/restart): dead.
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-12), "stale"),
        ask_record(ts_offset(-10), uid="toolu_stale"),
    ])
    [stale] = ask_items_of(get_chat(server, name))
    assert stale.get("dead") is True, stale

    # Missing ts and not in link.questions: dead.
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-1), "no ts"),
        ask_record(None, uid="toolu_nots"),
    ])
    [no_ts] = ask_items_of(get_chat(server, name))
    assert no_ts.get("dead") is True, no_ts


def test_subagent_dead_question_uses_running_or_later_turn(tmp_path):
    """D1: for a subagent (agent is not None), runner_ended is True iff not session['running'] or has_later_turn;
    while running with no later turn it is not marked dead even with link is None and age >= 5s."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=True)
    agent_id = "sub1"
    load_subagent_transcript(
        server,
        claude_sid,
        agent_id,
        [chat_user_text(ts_offset(-40), "main prompt")],
        [
            chat_user_text(ts_offset(-35), "sub prompt"),
            ask_record(ts_offset(-30), uid="toolu_sub"),
        ],
    )

    [live_sub] = ask_items_of(get_chat(server, name, agent=agent_id))
    assert not live_sub.get("dead"), live_sub

    # Stopping the session marks the subagent question dead.
    server.log.board["sessions"][name]["running"] = False
    [stopped_sub] = ask_items_of(get_chat(server, name, agent=agent_id))
    assert stopped_sub.get("dead") is True, stopped_sub

    # Running session with a later turn in the subagent transcript marks it dead.
    server.log.board["sessions"][name]["running"] = True
    load_subagent_transcript(
        server,
        claude_sid,
        agent_id,
        [chat_user_text(ts_offset(-40), "main prompt")],
        [
            chat_user_text(ts_offset(-35), "sub prompt"),
            ask_record(ts_offset(-30), uid="toolu_sub"),
            chat_user_text(ts_offset(-20), "later sub turn"),
        ],
    )
    [superseded_sub] = ask_items_of(get_chat(server, name, agent=agent_id))
    assert superseded_sub.get("dead") is True, superseded_sub


def test_dead_marking_does_not_mutate_cached_transcript_items(tmp_path):
    """D1: marking a dead item returns a shallow copy with dead=True and never mutates cached transcript.chat.items."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=False)
    st = load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-2), "ask"),
        ask_record(now_ts(), uid="toolu_copy"),
    ])
    cached = st.main.chat.items[1]
    assert "dead" not in cached

    page_dead = get_chat(server, name)
    assert page_dead["items"][1].get("dead") is True
    assert page_dead["items"][1] is not cached
    assert "dead" not in cached
    assert "dead" not in st.main.chat.items[1]

    # If the runner is later live with the question in link.questions, cached item remains clean.
    server.log.board["sessions"][name]["running"] = True
    server.runners[claude_sid] = fake_link("toolu_copy")
    page_live = get_chat(server, name)
    assert not page_live["items"][1].get("dead")


def test_chat_page_cursor_does_not_pin_on_dead_question(tmp_path):
    """D1: chat_page cursor advances past a dead AskUserQuestion (even when recent or busy), while still pinning
    on a following live open non-dead tool."""
    server, name, claude_sid = make_server(tmp_path, kind="sdk", running=False, status="busy")
    load_main_transcript(server, claude_sid, [
        chat_user_text(ts_offset(-2), "ask"),
        ask_record(now_ts(), uid="toolu_dead_cursor"),
    ])
    page = get_chat(server, name)
    assert page["items"][1].get("dead") is True
    assert page["cursor"] == "2", page

    # Direct chat_page check with dead=True and busy=True.
    user_item = {"kind": "user", "ts": ts_offset(-2), "text": "ask"}
    dead_ask = {
        "kind": "tool",
        "ts": now_ts(),
        "tool": "AskUserQuestion",
        "input": "{}",
        "result": None,
        "result_ts": None,
        "error": False,
        "id": "toolu_dead_direct",
        "questions": QUESTIONS,
        "dead": True,
    }
    direct = control.chat_page([user_item, dead_ask], None, True, None, 200)
    assert direct["cursor"] == "2", direct

    # A following live open tool still pins the cursor at its own index (2), not at the dead question (1).
    live_bash = {
        "kind": "tool",
        "ts": now_ts(),
        "tool": "Bash",
        "input": '{"command": "sleep 5"}',
        "result": None,
        "result_ts": None,
        "error": False,
        "id": "toolu_bash_open",
    }
    with_open_bash = control.chat_page([user_item, dead_ask, live_bash], None, True, None, 200)
    assert with_open_bash["cursor"] == "2", with_open_bash


@needs_screen
def test_e2e_chat_api_marks_ask_dead_after_stop(sdk):
    """D1: through serve's GET /api/sessions/<n>/chat, an open AskUserQuestion is live while waiting and becomes dead
    with unpinned cursor once the session stops."""
    start(sdk)
    n, sid = sdk_new(sdk)
    fake_op(sdk, sid, {"op": "ask", "tool_use_id": "toolu_e2e", "questions": QUESTIONS}, wait=False)

    def live_ask():
        page = sdk.get_json(f"/api/sessions/{n}/chat")
        asks = ask_items_of(page)
        return page if asks and asks[0]["id"] == "toolu_e2e" else None

    live_page = wait_for(live_ask, 10, 0.2)
    assert live_page, "AskUserQuestion did not appear in chat"
    [live_item] = ask_items_of(live_page)
    assert not live_item.get("dead"), live_item

    status, body = post(sdk, f"/api/sessions/{n}/stop")
    assert status == 200, body
    stopped = sdk.wait_session(n, {"running": False}, timeout=15)
    assert stopped and stopped["running"] is False, stopped

    def dead_ask():
        page = sdk.get_json(f"/api/sessions/{n}/chat")
        asks = ask_items_of(page)
        return page if asks and asks[0].get("dead") is True else None

    dead_page = wait_for(dead_ask, 10, 0.2)
    assert dead_page, sdk.get_json(f"/api/sessions/{n}/chat")
    [dead_item] = ask_items_of(dead_page)
    assert dead_item["dead"] is True
    assert dead_item["result"] is None
    # the cursor is the index of the open turn item at the end of the page (turn-cost D13), where the old check was
    # the item count
    assert dead_page["items"][-1]["kind"] == "turn", dead_page
    assert dead_page["cursor"] == str(dead_page["from"] + len(dead_page["items"]) - 1), dead_page


# ---- D2: frontend contract


def test_chat_ts_declares_dead_on_tool_item():
    """D2: frontend/src/entities/sessions/chat.ts declares dead?: boolean on the tool ChatItem variant."""
    src = (REPO / "frontend" / "src" / "entities" / "sessions" / "chat.ts").read_text()
    m = re.search(r"\|\s*\{\s*kind:\s*'tool';(.*?)\n\s*\}", src, re.DOTALL)
    assert m, "could not find tool variant on ChatItem in chat.ts"
    assert re.search(r"\bdead\?:\s*boolean\b", m.group(1)), m.group(1)


@needs_node
def test_chat_items_passes_dead_and_gates_answerable():
    """D2: Pass dead status through chat and disable answers only for expired prompts."""
    got = _run_react(
        r"""
const captured = [];
const form = {
  QuestionForm: ({ dead, answerable }) => { captured.push({ dead, answerable }); return null; },
};
const dir = path.join(FRONTEND, "src/entities/sessions");
const env = makeReactEnv({ moduleOverrides: { [path.join(dir, "QuestionForm.tsx")]: form } });
const R = env.ReactStub;
form.QuestionContext = R.createContext({ name: "worker", answerable: true });
const { toBlocks, ChatBlockView } = env.loadModule(path.join(dir, "ChatItems.tsx"));
for (const dead of [false, true]) {
  const item = { kind: "tool", id: "q1", tool: "AskUserQuestion", ts: "2026-01-01T00:00:00Z",
                 input: JSON.stringify(ARGS), questions: ARGS.questions, result: null, dead };
  const block = toBlocks([item], 0)[0];
  env.renderTree(R.createElement(ChatBlockView, { block, sessions: new Set() }));
}
console.log(JSON.stringify(captured));
""",
        {"questions": QUESTIONS},
    )
    assert got == [{"dead": False, "answerable": True}, {"dead": True, "answerable": False}]


@needs_node
def test_question_form_renders_dead_card_without_submit():
    """D2: Keep expired questions readable, mark them unanswered and omit the submit button."""
    got = _run_fe_node(
        f"const questions = {json.dumps(QUESTIONS)};\n"
        + r"""
const dir = path.join(FRONTEND, "src/entities/sessions");
const { QuestionForm } = loadModule(path.join(dir, "QuestionForm.tsx"), {
  [path.join(dir, "board.tsx")]: { useBoard: () => ({ board: { data: { sessions: {} } } }) },
  [path.join(dir, "../notify/NotifyProvider.tsx")]: { useNotify: () => ({ alerts: [] }), useOptionalNotify: () => ({ alerts: [] }) },
});
const html = ReactDOMServer.renderToStaticMarkup(realReact.createElement(QuestionForm,
  { name: "worker", id: "q1", questions, answer: null, answerable: true, dead: true }));
console.log(JSON.stringify({ html, buttons: captured.buttons.map(b => b.children) }));
"""
    )
    assert "flotilla-question-dead" in got["html"]
    assert "Which database?" in got["html"]
    assert 'data-tag-color="default">not answered (the session restarted)' in got["html"]
    assert "Submit" not in got["buttons"]


def test_styles_css_and_panel_ui_doc_define_dead_question_class():
    """D2: styles.css defines .flotilla-question-dead and frontend/docs/panel-ui.md documents it under ## Local classes."""
    css = (REPO / "frontend" / "src" / "styles.css").read_text()
    assert re.search(r"\.flotilla-question-dead\b", css), "styles.css must define .flotilla-question-dead"

    doc = (REPO / "frontend" / "docs" / "panel-ui.md").read_text()
    m = re.search(r"## Local classes\n(.*?)(?:\n## |\Z)", doc, re.DOTALL)
    assert m, "frontend/docs/panel-ui.md must have ## Local classes"
    assert ".flotilla-question-dead" in m.group(1), "panel-ui.md must document .flotilla-question-dead under ## Local classes"


# ---- D3: docs


def test_roadmap_removes_dead_ask_user_bug():
    """D3: docs/roadmap.md removes 'Bug: a dead AskUserQuestion still shows \"waiting for you\"'."""
    roadmap = (REPO / "docs" / "roadmap.md").read_text()
    assert 'Bug: a dead AskUserQuestion still shows "waiting for you"' not in roadmap
    assert "dead AskUserQuestion" not in roadmap
