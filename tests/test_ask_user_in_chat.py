"""specs/ask-user-in-chat.md D1 to D12, D14, D15, D16, D18, D19: an ask_user call is shown in the chat as a card linked to
its question. The transcript items (D1 to D4) and the link (D5 to D10) are pure; the /chat route (D11, D12, D14) runs on
a serve with an SDK fake; the frontend functions (D15, D16, D18, D19) run through node as tests/test_sessions_table.py
does. D13, D17, D20 and D21 are not here (see the report)."""

import json
import shutil
import subprocess

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from board_fixtures import at
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import assistant, events_of, new_idle, now_ts, post, result, start
from mcp_fixtures import mcp_session
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE

from flotilla.lifecycle.chat import ask_user_input, transcript_chat
from flotilla.coordination.questions import chat_user_questions

ASK = "mcp__flotilla__ask_user"
ANTI = "Run mcp_flotilla_ask_user"
LONG_Q = "Q" + "w" * 299  # 300 characters
OPTS = [
    "Start a week ago; new group in faiss-index-updater (reuses the key var)",
    "Start 2025-11-03 (full year catch-up); new group in faiss-index-updater",
]
REAL_QUESTIONS = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False,
                   "options": [{"label": "Yes"}, {"label": "No"}]}]


def clock(hh, mm, ss):
    return f"2026-11-23T{hh:02d}:{mm:02d}:{ss:02d}.000Z"


def tool_use(uid, name, inp):
    return {"type": "tool_use", "id": uid, "name": name, "input": inp}


def transcript(tmp_path, *records):
    """transcript_chat's items for these assistant records, oldest first."""
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return transcript_chat(path)


def call_item(ts, text, res, *, name=ASK, error=False, uid="toolu_c"):
    """A chat tool item of an ask_user call, as transcript_chat gives it (input cut as the page's is)."""
    return {"kind": "tool", "ts": ts, "tool": name, "input": json.dumps({"question": text})[:200],
            "result": res, "result_ts": ts if res is not None else None, "error": error, "id": uid}


def asked_q(qid, text, ts, options=None, multi=False, answer=None, answered_ts=None):
    """An entry of board["questions"] for the session sid-n, as the log holds it."""
    return {"id": qid, "session": "sid-n", "question": text, "options": options, "multi": multi, "ts": ts,
            "answer": answer, "answered_ts": answered_ts, "dismissed_ts": None}


def view(qid, text, options=None, multi=False, answer=None, answered_ts=None):
    return {"id": qid, "question": text, "options": options, "multi": multi, "answer": answer,
            "answered_ts": answered_ts, "dismissed_ts": None}


# ---- D1 to D4: the transcript items (transcript_chat, and ask_user_input for the shapes)


def test_d1_claude_ask_user_has_user_question_with_the_whole_question(tmp_path):
    """D1: a Claude ask_user tool_use gives one tool item, its input cut at 200 as before, and user_question with the
    whole 300 character question, the two option labels, multi False, and id, answer, answered_ts None."""
    inp = {"question": LONG_Q, "options": OPTS, "multi": False}
    [item] = [i for i in transcript(tmp_path, assistant(clock(10, 0, 0), "m1", [tool_use("toolu_a", ASK, inp)]))
              if i.get("kind") == "tool"]
    assert item["tool"] == ASK and len(item["input"]) <= 200, item
    assert {"dismissed_ts": None, **item["user_question"]} == {"id": None, "question": LONG_Q, "options": OPTS, "multi": False,
                                     "answer": None, "answered_ts": None, "dismissed_ts": None}, item


def test_d2_antigravity_ask_user_takes_the_input_and_ignores_tool_summary(tmp_path):
    """D2: an Antigravity ("Run mcp_flotilla_ask_user") call with multi true gives user_question from its input; the
    toolSummary is not in it."""
    inp = {"multi": True, "options": ["Option A (fast)", "Option B (thorough)"], "question": "[test ask_user] Testing",
           "toolSummary": "Test flotilla ask_user tool"}
    [item] = [i for i in transcript(tmp_path, assistant(clock(10, 0, 0), "m1", [tool_use("toolu_b", ANTI, inp)]))
              if i.get("kind") == "tool"]
    assert {"dismissed_ts": None, **item["user_question"]} == {"id": None, "question": "[test ask_user] Testing",
                                     "options": ["Option A (fast)", "Option B (thorough)"], "multi": True,
                                     "answer": None, "answered_ts": None, "dismissed_ts": None}, item


@pytest.mark.parametrize("tool_input, want", [
    ({"question": "Go?"},
     {"id": None, "question": "Go?", "options": None, "multi": False, "answer": None, "answered_ts": None, "dismissed_ts": None}),
    ({"question": "Go?", "options": "A, B", "multi": "yes"},
     {"id": None, "question": "Go?", "options": None, "multi": False, "answer": None, "answered_ts": None, "dismissed_ts": None}),
    ({"question": "Go?", "options": ["A", 3], "multi": True},
     {"id": None, "question": "Go?", "options": None, "multi": True, "answer": None, "answered_ts": None, "dismissed_ts": None}),
], ids=["question-only", "options-string-multi-string", "options-not-all-strings"])
def test_d3_options_only_a_list_of_strings_and_multi_only_true(tool_input, want):
    """D3: options is kept only when it is a list of strings, and multi only when it is true; otherwise options null and
    multi false (multi true still counts when the options are not a string list)."""
    assert {"dismissed_ts": None, **ask_user_input(tool_input)} == want


@pytest.mark.parametrize("tool_input", [{"options": ["A"]}, {"question": 5}],
                         ids=["no-string-question", "question-not-a-string"])
def test_d3_no_string_question_gives_no_user_question(tool_input):
    """D3: an ask_user input without a string question gives no user_question (ask_user_input gives None)."""
    assert ask_user_input(tool_input) is None


def test_d3_tell_gives_no_user_question_while_ask_user_does(tmp_path):
    """D3: a tool named mcp__flotilla__tell gives no user_question key; the ask_user call with the same input does."""
    inp = {"question": "Go?"}
    chat = transcript(tmp_path,
                      assistant(clock(10, 0, 0), "m1", [tool_use("toolu_a", ASK, inp)]),
                      assistant(clock(10, 0, 5), "m2", [tool_use("toolu_t", "mcp__flotilla__tell", inp)]))
    by_id = {i.get("id"): i for i in chat}
    assert "user_question" in by_id["toolu_a"], by_id["toolu_a"]
    assert all("user_question" not in i for i in chat if i.get("id") == "toolu_t"), by_id.get("toolu_t")


def test_d4_ask_user_question_keeps_its_questions_and_gets_no_user_question(tmp_path):
    """D4: an AskUserQuestion item keeps its questions and gets no user_question key, while an ask_user call next to it
    does get one."""
    chat = transcript(
        tmp_path,
        assistant(clock(10, 0, 0), "m1", [tool_use("toolu_ask1", "AskUserQuestion", {"questions": REAL_QUESTIONS})]),
        assistant(clock(10, 0, 5), "m2", [tool_use("toolu_a", ASK, {"question": "Go?"})]),
    )
    by_id = {i.get("id"): i for i in chat if i.get("kind") == "tool"}
    assert by_id["toolu_ask1"]["questions"] == REAL_QUESTIONS, by_id["toolu_ask1"]
    assert "user_question" not in by_id["toolu_ask1"], by_id["toolu_ask1"]
    assert "user_question" in by_id["toolu_a"], by_id["toolu_a"]


# ---- D5 to D10: the link to the event log (chat_user_questions on dicts)


@pytest.mark.parametrize("name", [ASK, ANTI], ids=["claude", "antigravity"])
@pytest.mark.parametrize("result_text", ['{"id": "q74"}', '{"id":"q74"}'], ids=["spaced", "compact"])
def test_d5_result_id_links_the_call_and_the_asked_question_gives_the_view(name, result_text):
    """D5: an ask_user call whose result is {"id": "q74"} (any spacing) links to asked q74; the view's question, options
    and multi come from the asked question, not from the call's input."""
    opts = ["Start a week ago", "Start 2025-11-03", "Start from scratch", "Ask me again"]
    q = "mainface_upda_test: start point and Nomad setup?"
    items = [call_item(clock(10, 0, 0), "something else", result_text, name=name)]
    asked = [asked_q("q74", q, clock(10, 0, 1), options=opts)]
    assert chat_user_questions(items, asked) == {0: view("q74", q, opts)}


@pytest.mark.parametrize("name", [ASK, ANTI], ids=["claude", "antigravity"])
@pytest.mark.parametrize("res", ["", None, "Done."], ids=["empty", "open", "text"])
def test_d6_result_without_id_links_by_text_and_time(name, res):
    """D6: with no id in the result, the call links to the first unlinked asked question of the same text whose ts is no
    earlier than the call's ts minus 60 s; two calls "Proceed?" link to q3 and q5 in order."""
    items = [call_item(clock(10, 0, 0), "Proceed?", res, name=name, uid="a"),
             call_item(clock(10, 5, 0), "Proceed?", res, name=name, uid="b")]
    asked = [asked_q("q3", "Proceed?", clock(10, 0, 1)), asked_q("q5", "Proceed?", clock(10, 5, 1))]
    got = chat_user_questions(items, asked)
    assert {k: v["id"] for k, v in got.items()} == {0: "q3", 1: "q5"}, got


@pytest.mark.parametrize("asked_ts, linked", [(clock(10, 0, 0), True), (clock(9, 59, 59), False)],
                         ids=["exactly-60s-before", "61s-before"])
def test_d6_asked_ts_no_earlier_than_60_seconds_before_the_call(asked_ts, linked):
    """D6: an asked question 60 s before the call's ts still links; 61 s before does not."""
    items = [call_item(clock(10, 1, 0), "Proceed?", "")]
    asked = [asked_q("q3", "Proceed?", asked_ts)]
    assert (0 in chat_user_questions(items, asked)) is linked


def test_d7_id_links_are_taken_before_any_text_fallback():
    """D7: call B names q3 in its result, so it links to q3; call A (no id) links to the other asked "Proceed?", q4."""
    items = [call_item(clock(10, 0, 0), "Proceed?", "", uid="a"),
             call_item(clock(10, 0, 5), "Proceed?", '{"id": "q3"}', uid="b")]
    asked = [asked_q("q3", "Proceed?", clock(10, 0, 6)), asked_q("q4", "Proceed?", clock(10, 0, 7))]
    got = chat_user_questions(items, asked)
    assert {k: v["id"] for k, v in got.items()} == {0: "q4", 1: "q3"}, got


@pytest.mark.parametrize("items, asked", [
    pytest.param([call_item(clock(10, 0, 0), "Proceed?", "")],
                 [asked_q("q1", "Proceed?", clock(9, 50, 0))], id="asked-long-before"),
    pytest.param([call_item(clock(10, 0, 0), "Proceed?", "empty question", error=True)],
                 [asked_q("q2", "Proceed?", clock(10, 0, 1))], id="refused-error-call"),
    pytest.param([call_item(clock(10, 0, 0), "Proceed?", '{"id": "q9"}')],
                 [asked_q("q1", "Something else", clock(10, 0, 1))], id="unknown-id-no-text-match"),
])
def test_d8_calls_not_linked_are_absent_from_the_result(items, asked):
    """D8: a call with no asked question close enough in time, a refused call (error true), or a call whose id is not
    asked and whose text matches nothing gives no entry."""
    assert chat_user_questions(items, asked) == {}


@pytest.mark.parametrize("answer, multi", [("2025-11-03", False), (["A", "my own"], True)],
                         ids=["string", "list"])
def test_d9_answer_as_logged_and_answered_ts_from_the_answer(answer, multi):
    """D9: an answered question gives its answer exactly as logged (string or list) and answered_ts as the answer's ts."""
    opts = ["A", "A week ago", "2025-11-03"]
    items = [call_item(clock(10, 0, 0), "Start point?", '{"id": "q1"}')]
    asked = [asked_q("q1", "Start point?", clock(10, 0, 1), options=opts, multi=multi, answer=answer,
                     answered_ts=clock(10, 5, 0))]
    assert chat_user_questions(items, asked) == {
        0: view("q1", "Start point?", opts, multi, answer, clock(10, 5, 0))}


TEXTS = ["Proceed?", "Go?", "Stop?"]


@settings(max_examples=300, deadline=None)
@given(
    calls=st.lists(st.tuples(st.sampled_from(TEXTS), st.integers(0, 600),
                             st.sampled_from(["empty", "none", "id"]), st.integers(1, 6)), max_size=6),
    asked_specs=st.lists(st.tuples(st.sampled_from(TEXTS), st.integers(0, 600)), max_size=6),
)
def test_d10_no_asked_question_linked_twice_and_id_links_hold(calls, asked_specs):
    """D10: over random calls and asked questions, no asked question is linked to two calls, and every call whose
    result id is asked is linked to that id."""

    def at_s(sec):
        return f"2026-11-23T10:{sec // 60:02d}:{sec % 60:02d}.000Z"

    asked = [asked_q(f"q{i + 1}", text, at_s(sec)) for i, (text, sec) in enumerate(asked_specs)]
    asked_ids = {a["id"] for a in asked}
    used, items, named = set(), [], {}
    for k, (text, sec, kind, ref) in enumerate(calls):
        qid = f"q{ref}"
        if kind == "id" and qid not in used:
            res = json.dumps({"id": qid})
            used.add(qid)
            if qid in asked_ids:
                named[k] = qid
        else:
            res = None if kind == "none" else ""
        items.append(call_item(at_s(sec), text, res, uid=f"t{k}"))
    got = chat_user_questions(items, asked)
    linked_ids = [v["id"] for v in got.values()]
    assert len(linked_ids) == len(set(linked_ids)), got
    for k, qid in named.items():
        assert got.get(k, {}).get("id") == qid, (k, qid, got)


# ---- D11, D12, D14: the /chat route, on a serve with an SDK fake

QUESTION = "Start point?"
INPUT = {"question": QUESTION, "options": ["A week ago", "2025-11-03"], "multi": False}
VIEW = {"id": "q1", "question": QUESTION, "options": ["A week ago", "2025-11-03"], "multi": False, "answer": None,
        "answered_ts": None, "dismissed_ts": None}


def page(ctl, n, query=""):
    return ctl.get_json(f"/api/sessions/{n}/chat{query}")


def find(p, uid):
    """(index in the whole chat, item) of the item with this id, or (None, None)."""
    for pos, item in enumerate(p["items"]):
        if item.get("id") == uid:
            return p.get("from", 0) + pos, item
    return None, None


def has_result(p, uid):
    _, item = find(p, uid)
    return item is not None and item.get("result") is not None


def ask_session(ctl):
    """An SDK session that asked q1 through its board tools, and whose transcript then carries the call and its result
    (the fake appends them, as the CLI writes them)."""
    start(ctl)
    n, fake, client = mcp_session(ctl)
    assert client.call("ask_user", question=QUESTION, options=INPUT["options"], multi=False) == {"id": "q1"}
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        assistant(at(t0, 1), "m_q1", [tool_use("toolu_q1", ASK, INPUT)]),
        result(at(t0, 2), "toolu_q1", [{"type": "text", "text": '{"id": "q1"}'}]),
    ])
    assert wait_for(lambda: has_result(page(ctl, n), "toolu_q1"), 10), "the call's result did not reach the chat"
    return n, fake, t0


@needs_screen
def test_d11_chat_gives_the_view_on_the_item_and_as_an_update(ctl):
    """D11: GET /chat gives the call toolu_q1 the user_question view of q1, and user_question_updates lists it at its index."""
    n, _, _ = ask_session(ctl)
    p = page(ctl, n)
    idx, item = find(p, "toolu_q1")
    assert item["user_question"] == VIEW, item
    assert p["user_question_updates"] == [{"index": idx, "user_question": VIEW}], p


@needs_screen
def test_d12_answer_moves_the_view_and_the_cursor_passes_the_item(ctl):
    """D12: after the answer, GET /chat?after=<cursor> has no item at the call's index, its update carries the answer and
    the user_answer's ts, and a fresh GET /chat shows the same view on the item."""
    n, _, _ = ask_session(ctl)
    first = page(ctl, n)
    idx, _ = find(first, "toolu_q1")
    cursor = str(first["cursor"])
    status, _ = post(ctl, "/api/user-questions/q1/answer", {"answer": "2025-11-03"})
    assert status == 200
    answered = [e["ts"] for e in events_of(ctl, "user_answer")]
    assert len(answered) == 1, answered
    want = {**VIEW, "answer": "2025-11-03", "answered_ts": answered[0]}
    after = page(ctl, n, f"?after={cursor}")
    assert idx not in [after.get("from", 0) + k for k in range(len(after["items"]))], after
    assert after["user_question_updates"] == [{"index": idx, "user_question": want}], after
    fresh = page(ctl, n)
    assert find(fresh, "toolu_q1")[1]["user_question"] == want, fresh


@needs_screen
def test_dismissal_updates_a_linked_question_after_the_chat_cursor(ctl):
    """D4: Chat updates a passed ask_user card with dismissal and no answer."""
    n, _, _ = ask_session(ctl)
    first = page(ctl, n)
    idx, _ = find(first, "toolu_q1")
    assert post(ctl, "/api/user-questions/q1/dismiss")[0] == 200
    [event] = events_of(ctl, "user_question_dismissed")
    want = {**VIEW, "dismissed_ts": event["ts"]}
    after = page(ctl, n, f'?after={first["cursor"]}')
    assert idx not in [after["from"] + offset for offset in range(len(after["items"]))]
    assert after["user_question_updates"] == [{"index": idx, "user_question": want}]
    assert find(page(ctl, n), "toolu_q1")[1]["user_question"] == want


@needs_screen
def test_d14_chat_with_no_linked_call_has_no_updates(ctl):
    """D14: a chat with no linked call gives user_question_updates [] and no item with a user_question."""
    start(ctl)
    n, _ = new_idle(ctl)
    p = page(ctl, n)
    assert p["user_question_updates"] == [], p
    assert all("user_question" not in i for i in p["items"]), p


@needs_screen
def test_d14_around_and_since_pages_carry_the_views_too(ctl):
    """D14: a page with around or since gets the views on its items and the updates of the whole chat."""
    n, _, t0 = ask_session(ctl)
    idx, _ = find(page(ctl, n), "toolu_q1")
    around = page(ctl, n, f"?around={idx}&limit=3")
    a_idx, a_item = find(around, "toolu_q1")
    assert a_item is not None and a_item.get("user_question") == VIEW, around
    assert around["user_question_updates"] == [{"index": idx, "user_question": VIEW}], around
    since = page(ctl, n, f"?since={at(t0, 1)}")
    s_idx, s_item = find(since, "toolu_q1")
    assert s_item is not None and s_item.get("user_question") == VIEW, since
    assert since["user_question_updates"] == [{"index": idx, "user_question": VIEW}], since


@needs_screen
def test_d14_subagent_chat_links_against_the_parent_asked_questions(ctl):
    """D14: a subagent's ask_user call whose result is {"id": "q1"} links to q1 asked by the parent session, including D4 dismissal updates."""
    start(ctl)
    n, fake, client = mcp_session(ctl)
    assert client.call("ask_user", question=QUESTION, options=INPUT["options"], multi=False) == {"id": "q1"}
    t0 = now_ts()
    recs = [
        {**assistant(at(t0, 1), "s1", [tool_use("toolu_s1", ASK, INPUT)]), "isSidechain": True, "agentId": "h1"},
        {**result(at(t0, 2), "toolu_s1", [{"type": "text", "text": '{"id": "q1"}'}]),
         "isSidechain": True, "agentId": "h1"},
    ]
    path = ctl.claude_home / "projects" / "x" / fake["session_id"] / "subagents" / "agent-h1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))

    def sub_page():
        return ctl.get_json(f"/api/sessions/{n}/subagents/h1/chat")

    assert wait_for(lambda: has_result(sub_page(), "toolu_s1"), 10), "the subagent's call did not reach the chat"
    p = sub_page()
    idx, item = find(p, "toolu_s1")
    assert item["user_question"] == VIEW, item
    assert p["user_question_updates"] == [{"index": idx, "user_question": VIEW}], p
    assert post(ctl, "/api/user-questions/q1/dismiss")[0] == 200
    [event] = events_of(ctl, "user_question_dismissed")
    want = {**VIEW, "dismissed_ts": event["ts"]}
    updated = ctl.get_json(f'/api/sessions/{n}/subagents/h1/chat?after={p["cursor"]}')
    assert updated["user_question_updates"] == [{"index": idx, "user_question": want}]


# ---- D15, D16, D18, D19: the frontend functions, through node

needs_node = pytest.mark.skipif(
    shutil.which("node") is None or not (REPO / "frontend" / "node_modules" / "typescript").exists(),
    reason="node or frontend typescript missing",
)
FRONTEND = REPO / "frontend"
SESSIONS = FRONTEND / "src" / "entities" / "sessions"
CHAT_FILE = SESSIONS / "chat.ts"
ITEMS_FILE = SESSIONS / "ChatItems.tsx"
USERQ_FILE = SESSIONS / "userQuestions.ts"

# The helpers every body uses: the modules, a tool item (user_question optional), a view and a block description.
BODY_HEAD = r"""
const chat = loadModule(CHAT_FILE);
const items = loadModule(ITEMS_FILE);
const uq = loadModule(USERQ_FILE);
const ASK_NAME = "mcp__flotilla__ask_user";
const tool = (id, name, q) => ({
  kind: "tool", ts: "2026-11-23T10:00:00.000Z", tool: name, input: "", result: "{}",
  result_ts: "2026-11-23T10:00:00.000Z", error: false, id, ...(q === undefined ? {} : { user_question: q }),
});
const view = (qid, answer = null, answered_ts = null) => ({
  id: qid, question: "Start point?", options: ["A week ago", "2025-11-03"], multi: false, answer, answered_ts, dismissed_ts: null,
});
const describe = (b) => (b.userQuestion ? { key: b.key, userQuestion: b.userQuestion.id }
  : b.tools ? { key: b.key, tools: b.tools.map((t) => t.tool) } : { key: b.key, item: b.item.kind });
"""


def _run_node(body, args=None):
    """Run a node script: the module paths, the loader, BODY_HEAD, then `body`, which prints one JSON line."""
    script = (
        f"const CHAT_FILE = {json.dumps(str(CHAT_FILE))};\n"
        f"const ITEMS_FILE = {json.dumps(str(ITEMS_FILE))};\n"
        f"const USERQ_FILE = {json.dumps(str(USERQ_FILE))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_PREAMBLE + "\n" + BODY_HEAD + "\n" + body
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d15_linked_call_is_its_own_block_between_the_tool_groups():
    """D15: toBlocks of [Read, Bash, ask_user call linked to q1, Grep] from 10 gives tools [Read, Bash] key 10, a user
    question block key 12 for the call, and tools [Grep] key 13."""
    got = _run_node(r"""
const blocks = items.toBlocks([tool("t1", "Read"), tool("t2", "Bash"), tool("t3", ASK_NAME, view("q1")),
  tool("t4", "Grep")], 10);
console.log(JSON.stringify(blocks.map(describe)));
""")
    assert got == [{"key": "10", "tools": ["Read", "Bash"]}, {"key": "12", "userQuestion": "t3"},
                   {"key": "13", "tools": ["Grep"]}], got


@needs_node
def test_d15_ask_user_call_without_a_user_question_or_with_null_id_stays_in_its_tool_group():
    """D15: an ask_user call whose user_question is missing, or has id null, stays in its tool group as today."""
    got = _run_node(r"""
const missing = items.toBlocks([tool("t1", "Read"), tool("t3", ASK_NAME), tool("t4", "Grep")], 10);
const nullId = items.toBlocks([tool("t1", "Read"), tool("t3", ASK_NAME, view(null)), tool("t4", "Grep")], 10);
console.log(JSON.stringify({ missing: missing.map(describe), nullId: nullId.map(describe) }));
""")
    want = [{"key": "10", "tools": ["Read", "mcp__flotilla__ask_user", "Grep"]}]
    assert got == {"missing": want, "nullId": want}, got


ANSWER_CASES = [
    (["A", "B", "C"], False, "B"),
    (["A", "B"], False, "do X"),
    (["A", "B", "C"], True, ["A", "C"]),
    (["A", "B"], True, ["A", "my own"]),
    (["A", "B", "C"], True, "A, C"),
    (["A", "B"], True, "A, something"),
    (["x, y", "z"], True, "x, y"),
    (None, False, "yes"),
    (["A", "B"], False, None),
    (["A", "B"], True, None),
    (["A", "B", "C"], True, ["C", "A"]),
]
ANSWER_WANT = [
    {"picked": ["B"], "other": None},
    {"picked": [], "other": "do X"},
    {"picked": ["A", "C"], "other": None},
    {"picked": ["A"], "other": "my own"},
    {"picked": ["A", "C"], "other": None},
    {"picked": ["A"], "other": "something"},
    {"picked": ["x, y"], "other": None},
    {"picked": [], "other": "yes"},
    {"picked": [], "other": None},
    {"picked": [], "other": None},
    {"picked": ["A", "C"], "other": None},
]
_marks = {}


def answer_marks():
    """answerMarks run on every case, once for all the parametrized checks below."""
    if not _marks:
        _marks["got"] = _run_node(
            r"""
console.log(JSON.stringify(ARGS.cases.map(([o, m, a]) => uq.answerMarks(o, m, a))));
""",
            {"cases": [list(c) for c in ANSWER_CASES]},
        )
    return _marks["got"]


@needs_node
@pytest.mark.parametrize("index", range(len(ANSWER_CASES)))
def test_d16_answer_marks(index):
    """D16: answerMarks(options, multi, answer) gives the picked options in option order and the Other text; a whole
    answer that equals an option wins over the comma split; an open answer picks nothing."""
    assert answer_marks()[index] == ANSWER_WANT[index], (ANSWER_CASES[index], answer_marks()[index])


@needs_node
def test_d18_apply_updates_sets_the_view_at_each_index_held():
    """D18: applyUserQuestionUpdates sets user_question on the held item at each update's index; an index outside the
    held items is skipped; the held items are not mutated; with no updates the items come back as they were."""
    got = _run_node(r"""
const held = [{ kind: "user", ts: "2026-11-23T10:00:00.000Z", text: "hi" }, tool("t11", ASK_NAME),
  tool("t12", "Read")];
const updates = [{ index: 11, user_question: view("q1") }, { index: 9, user_question: view("q9") },
  { index: 13, user_question: view("q2") }];
const out = chat.applyUserQuestionUpdates(held, 10, updates);
const kept = [{ kind: "user", ts: "2026-11-23T10:00:00.000Z", text: "hi" }, tool("t11", ASK_NAME, view("q1"))];
const same = chat.applyUserQuestionUpdates(kept, 10, [{ index: 11, user_question: view("q1") }]);
const none = chat.applyUserQuestionUpdates(held, 10, undefined);
console.log(JSON.stringify({
  linked: out[1].user_question,
  length: out.length,
  onlyLinkedHasView: out.filter((x) => x.user_question !== undefined).length,
  otherKind: out[0].kind,
  heldUnmutated: held[1].user_question === undefined,
  keepsObject: same[1] === kept[1],
  noUpdates: JSON.stringify(none) === JSON.stringify(held),
}));
""")
    assert got == {
        "linked": view("q1", "Start point?", ["A week ago", "2025-11-03"]), "length": 3, "onlyLinkedHasView": 1, "otherKind": "user",
        "heldUnmutated": True, "keepsObject": True, "noUpdates": True,
    }, got


@needs_node
def test_d19_unplaced_questions_drops_alerts_whose_call_is_held_keeps_the_rest():
    """D19: unplacedQuestions keeps open question alerts of this session, newest first, and drops those whose question_id
    is the user_question id of an item held: with q1's call held only q2 is left; with no items both are left."""
    got = _run_node(r"""
const al = (id, qid, ts, o = {}) => ({
  id, kind: "question", session: "n", text: "Start point?", ts, seen: false, seen_ts: null, resolved: false,
  resolved_ts: null, data: { source: "flotilla", question_id: qid, options: ["A", "B"], multi: false },
  questions: [{ question: "Start point?", options: ["A", "B"], multiSelect: false }], ...o,
});
const alerts = [al("a1", "q1", "2026-11-23T10:00:00.000Z"), al("a2", "q2", "2026-11-23T10:01:00.000Z")];
const held = [tool("t1", ASK_NAME, view("q1"))];
const ids = (xs) => xs.map((a) => a.data.question_id);
console.log(JSON.stringify({ withHeld: ids(uq.unplacedQuestions(alerts, "n", held)),
  noItems: ids(uq.unplacedQuestions(alerts, "n", [])) }));
""")
    assert got == {"withHeld": ["q2"], "noItems": ["q2", "q1"]}, got


@needs_node
def test_d19_unplaced_questions_keeps_the_todays_filter():
    """D19: the filter stays: a resolved question, another session's question and a non-question alert are left out."""
    got = _run_node(r"""
const al = (id, qid, ts, o = {}) => ({
  id, kind: "question", session: "n", text: "Start point?", ts, seen: false, seen_ts: null, resolved: false,
  resolved_ts: null, data: { source: "flotilla", question_id: qid, options: ["A", "B"], multi: false },
  questions: [{ question: "Start point?", options: ["A", "B"], multiSelect: false }], ...o,
});
const alerts = [
  al("a1", "q1", "2026-11-23T10:00:00.000Z"),
  al("a2", "q2", "2026-11-23T10:01:00.000Z"),
  al("a3", "q3", "2026-11-23T10:02:00.000Z", { resolved: true, resolved_ts: "2026-11-23T10:03:00.000Z" }),
  al("a4", "q4", "2026-11-23T10:02:30.000Z", { session: "m" }),
  { ...al("a5", "q5", "2026-11-23T10:02:40.000Z"), kind: "usage" },
];
console.log(JSON.stringify(uq.unplacedQuestions(alerts, "n", []).map((a) => a.data.question_id)));
""")
    assert got == ["q2", "q1"], got


@needs_node
def test_dismissal_only_update_replaces_an_already_linked_chat_item():
    """D4: An incremental update whose only change is dismissed_ts replaces the open view."""
    stamp = clock(10, 2, 0)
    got = _run_node(
        r"""
const original = tool("t1", ASK_NAME, view("q1"));
const update = { ...original.user_question, dismissed_ts: ARGS.stamp };
const [item] = chat.applyUserQuestionUpdates([original], 10, [{ index: 10, user_question: update }]);
console.log(JSON.stringify({ view: item.user_question, previous: original.user_question.dismissed_ts }));
""",
        {"stamp": stamp},
    )
    assert got == {
        "view": {**view("q1", QUESTION, INPUT["options"]), "dismissed_ts": stamp},
        "previous": None,
    }


def test_antigravity_call_mcp_tool_ask_user_links_in_place_and_keeps_dismissed_card():
    """Antigravity Run call_mcp_tool(flotilla, ask_user) attaches user_question and links by result id."""
    from flotilla.lifecycle.chat import ChatReader
    from flotilla.coordination.questions import chat_user_questions

    long_options = [
        f"Option {i}: " + ("detail " * 12) for i in range(3)
    ]
    reader = ChatReader()
    reader.add(
        {
            "type": "assistant",
            "timestamp": clock(10, 0, 0),
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "agy_1",
                        "name": "Run call_mcp_tool",
                        "input": {
                            "Arguments": {
                                "question": "Which button did click new refer to?",
                                "options": long_options,
                            },
                            "ServerName": "flotilla",
                            "ToolName": "ask_user",
                        },
                    }
                ],
            },
        }
    )
    reader.add(
        {
            "type": "user",
            "timestamp": clock(10, 0, 1),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "agy_1",
                        "content": '{"id": "q528"}',
                        "is_error": False,
                    }
                ],
            },
        }
    )
    assert len(reader.items) == 1
    assert reader.items[0]["user_question"]["question"] == "Which button did click new refer to?"
    assert reader.items[0]["user_question"]["options"] == long_options

    asked = [
        {
            "id": "q528",
            "ts": clock(10, 0, 0),
            "question": "Which button did click new refer to?",
            "options": long_options,
            "multi": False,
            "answer": None,
            "answered_ts": None,
            "dismissed_ts": clock(10, 1, 0),
        }
    ]
    linked = chat_user_questions(reader.items, asked)
    assert linked == {
        0: {
            "id": "q528",
            "question": "Which button did click new refer to?",
            "options": long_options,
            "multi": False,
            "answer": None,
            "answered_ts": None,
            "dismissed_ts": clock(10, 1, 0),
        }
    }
