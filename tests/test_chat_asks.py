"""specs/chat-asks.md A1 to A4: the ask_user cards move after the turn's later assistant text; a turn still running keeps a
card where it is; a user message in the serve answer format is an answer card; the text sent to the agent does not
change.

The order (A1, A2) and the answer format (A3) run through node on frontend/src/entities/sessions/ChatItems.tsx, as
tests/test_ask_user_in_chat.py does: toBlocks gives the blocks, and a block's key is the index of its first item in the
whole chat, as the existing D15 test shows. The answer text (A4) runs on a serve with an SDK fake, through the board
tools and the answer route, as tests/test_r3_ask_user.py does.

The answer-message parser (A3) is ANSWER_PARSER, exported from ChatItems.tsx as QuestionAnswer {id, line, answer}.
"""

import json
import subprocess

import pytest

from conftest import needs_screen
from mcp_fixtures import mcp_session
from node_runner import run_node_eval
from test_ask_user_in_chat import CHAT_FILE, FRONTEND, ITEMS_FILE, USERQ_FILE, needs_node
from test_sessions_table import NODE_PREAMBLE
from ctl_fixtures import post, start

ASK = "mcp__flotilla__ask_user"
ANSWER_PARSER = "parseAnswer"
CHAT_FROM = 10  # the index of the first item in the whole chat, so every item's key is CHAT_FROM plus its position


# ---- chat items, built the way transcript_chat gives them (see test_ask_user_in_chat.py)


def at(sec):
    return f"2026-11-23T10:00:{sec:02d}.000Z"


def user(sec, text):
    return {"kind": "user", "ts": at(sec), "text": text}


def asst(sec, text):
    return {"kind": "assistant", "ts": at(sec), "text": text}


def turn(sec):
    return {"kind": "turn", "ts": at(sec), "calls": 1, "cost_usd": 0.01, "context": 10, "tokens": 10,
            "context_added": 10, "open": False}


def read(sec, uid):
    return {"kind": "tool", "ts": at(sec), "tool": "Read", "input": "", "result": "{}", "result_ts": at(sec),
            "error": False, "id": uid}


def ask(sec, uid, qid, text="Which?"):
    """An ask_user call linked to the asked question qid, with the view the chat gives it (ask-user-in-chat D11)."""
    view = {"id": qid, "question": text, "options": None, "multi": False, "answer": None, "answered_ts": None,
            "dismissed_ts": None}
    return {"kind": "tool", "ts": at(sec), "tool": ASK, "input": "", "result": '{"id": "%s"}' % qid,
            "result_ts": at(sec), "error": False, "id": uid, "user_question": view}


# ---- node: toBlocks, shown as (key, what it holds)

NODE_HEAD = r"""
const items = loadModule(ITEMS_FILE);
const uq = loadModule(USERQ_FILE);
const show = (b) => (b.userQuestion ? { key: b.key, card: b.userQuestion.id }
  : b.tools ? { key: b.key, tools: b.tools.map((t) => t.tool) } : { key: b.key, item: b.item.kind });
"""


def _node(body, args):
    script = (
        f"const CHAT_FILE = {json.dumps(str(CHAT_FILE))};\n"
        f"const ITEMS_FILE = {json.dumps(str(ITEMS_FILE))};\n"
        f"const USERQ_FILE = {json.dumps(str(USERQ_FILE))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + NODE_PREAMBLE + "\n" + NODE_HEAD + "\n" + body
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def blocks(chat):
    """The blocks toBlocks makes of the chat items, from CHAT_FROM, shown as (key, what it holds)."""
    return _node("console.log(JSON.stringify(items.toBlocks(ARGS.chat, ARGS.from).map(show)));",
                 {"chat": chat, "from": CHAT_FROM})


def K(pos):
    """The key of the item at this position in the chat."""
    return str(CHAT_FROM + pos)


# ---- A1: the card moves after the turn's later assistant text


@needs_node
def test_a1_card_moves_after_the_turns_later_text():
    """A1: an ask_user card of a turn is shown after the turn's assistant text that follows it, just before the turn
    line: the card (position 1) comes after the text (position 2), and keeps its own key."""
    got = blocks([user(0, "prompt"), ask(1, "a1", "q1"), asst(2, "let me explain"), turn(3)])
    assert got == [{"key": K(0), "item": "user"}, {"key": K(2), "item": "assistant"},
                   {"key": K(1), "card": "a1"}, {"key": K(3), "item": "turn"}], got


@needs_node
def test_a1_several_cards_of_one_turn_keep_their_order_after_the_text():
    """A1: two ask_user cards of one turn both move after the turn's text, in the order they were asked."""
    got = blocks([user(0, "prompt"), ask(1, "a1", "q1"), ask(2, "a2", "q2"), asst(3, "explanation"), turn(4)])
    assert got == [{"key": K(0), "item": "user"}, {"key": K(3), "item": "assistant"},
                   {"key": K(1), "card": "a1"}, {"key": K(2), "card": "a2"}, {"key": K(4), "item": "turn"}], got


@needs_node
def test_a1_other_tools_do_not_move():
    """A1: a Read call stays where it is, between the turn's two texts; the card goes after the last text of the turn."""
    got = blocks([user(0, "prompt"), ask(1, "a1", "q1"), asst(2, "first text"), read(3, "r1"),
                  asst(4, "last text"), turn(5)])
    assert got == [{"key": K(0), "item": "user"}, {"key": K(2), "item": "assistant"},
                   {"key": K(3), "tools": ["Read"]}, {"key": K(4), "item": "assistant"},
                   {"key": K(1), "card": "a1"}, {"key": K(5), "item": "turn"}], got


@needs_node
def test_a1_card_moves_only_within_its_own_turn():
    """A1: a turn runs from a user message to the next user message; a card of the first turn does not pass the second
    turn's user message."""
    got = blocks([user(0, "first prompt"), ask(1, "a1", "q1"), asst(2, "explanation"), user(3, "second prompt"),
                  asst(4, "second answer"), turn(5)])
    assert got == [{"key": K(0), "item": "user"}, {"key": K(2), "item": "assistant"},
                   {"key": K(1), "card": "a1"}, {"key": K(3), "item": "user"},
                   {"key": K(4), "item": "assistant"}, {"key": K(5), "item": "turn"}], got


@needs_node
def test_a1_a_moved_card_keeps_the_key_of_its_own_index():
    """A1: a hit on a moved card still finds it: its block key is the index of its own item in the whole chat, not the
    index of the place it is shown at."""
    got = blocks([user(0, "prompt"), ask(1, "a1", "q1"), asst(2, "explanation"), turn(3)])
    card = [b for b in got if "card" in b]
    assert card == [{"key": K(1), "card": "a1"}], got


# ---- A2: a running turn keeps the card where it is; text that arrives later moves it


@needs_node
def test_a2_running_turn_with_no_later_text_keeps_the_card_where_it_is():
    """A2: while the turn runs and no text has come after the card, the card stays at its place, before the tool
    call that follows it."""
    got = blocks([user(0, "prompt"), ask(1, "a1", "q1"), read(2, "r1")])
    assert got == [{"key": K(0), "item": "user"}, {"key": K(1), "card": "a1"},
                   {"key": K(2), "tools": ["Read"]}], got


@needs_node
def test_a2_text_arriving_after_the_card_moves_the_card_below_it():
    """A2: the card is first shown at its place; once text arrives after it, the same card (same key) is shown below
    that text, and the later tool call stays where it is."""
    before = blocks([user(0, "prompt"), ask(1, "a1", "q1")])
    assert before == [{"key": K(0), "item": "user"}, {"key": K(1), "card": "a1"}], before
    after = blocks([user(0, "prompt"), ask(1, "a1", "q1"), asst(2, "the explanation"), read(3, "r1")])
    assert after == [{"key": K(0), "item": "user"}, {"key": K(2), "item": "assistant"},
                     {"key": K(1), "card": "a1"}, {"key": K(3), "tools": ["Read"]}], after


# ---- A3: a user message in the serve answer format is an answer card


ANSWER_CASES = [
    ('Answer to your question q170 ("Which databases should the tests cover?"): postgres, sqlite',
     "q170", "Which databases should the tests cover?", "postgres, sqlite"),
    ('Answer to your question q7 ("Ship it?"): yes', "q7", "Ship it?", "yes"),
    ('Answer to your question q9 ("Plan?"): first line\nsecond line\n\nthird line',
     "q9", "Plan?", "first line\nsecond line\n\nthird line"),
]

NEAR_MISSES = [
    ' Answer to your question q170 ("Which?"): yes',
    'Answer to your question q170 (Which?): yes',
    'Answer to your question q170 "Which?": yes',
    'Answer to your question abc ("Which?"): yes',
    'answer to your question q170 ("Which?"): yes',
    'Answer to your question q170 ("Which?") yes',
    'Answer to your question q170 ("Which?")',
    'Sure.\nAnswer to your question q170 ("Which?"): yes',
]


def parse_answers(texts):
    """The parser's result for each text, None where it gives none."""
    return _node(
        "const parse = items[ARGS.name];\n"
        "if (typeof parse !== 'function') throw new Error(ARGS.name + ' is not exported from ChatItems.tsx');\n"
        "console.log(JSON.stringify(ARGS.texts.map((t) => parse(t) ?? null)));",
        {"name": ANSWER_PARSER, "texts": texts},
    )


@needs_node
def test_a3_the_answer_format_gives_its_id_first_line_and_answer():
    """A3: a user text in the exact serve format gives its question id, the question's first line and the answer, the
    answer kept whole, multi-line included."""
    got = parse_answers([text for text, *_ in ANSWER_CASES])
    for parsed, (text, qid, line, answer) in zip(got, ANSWER_CASES):
        assert parsed is not None, f"not recognised: {text!r}"
        assert parsed == {"id": qid, "line": line, "answer": answer}, (text, parsed)


@needs_node
def test_a3_near_misses_of_the_answer_format_stay_normal_messages():
    """A3: a text that is close to the answer format but not the whole format (a missing quote or colon, an id that
    is not q plus digits, lower case, a prefix before it, a leading space) gives no answer card."""
    got = parse_answers(NEAR_MISSES)
    assert got == [None] * len(NEAR_MISSES), list(zip(NEAR_MISSES, got))


# ---- A4: the text sent to the agent does not change


@pytest.fixture
def sdk_session(ctl):
    """An SDK session with its board tools: (session number, the tools' client)."""
    start(ctl)
    n, _, client = mcp_session(ctl)
    return n, client


@needs_screen
def test_a4_answer_text_sent_to_the_agent_is_the_serve_format_unchanged(ctl, sdk_session):
    """A4: the answer reaches the agent as the serve format, with the question's first line in quotes and the answer
    after the colon, multi-line question first line only, the same text as before the chat change."""
    n, client = sdk_session
    qid = client.call("ask_user", question="ship it?\nor wait", options=["yes", "no"])["id"]
    assert post(ctl, f"/api/user-questions/{qid}/answer", {"answer": "yes"})[0] == 200
    [item] = ctl.get_json(f"/api/sessions/{n}/queue")
    assert item["text"] == f'Answer to your question {qid} ("ship it?"): yes', item


@needs_screen
@pytest.mark.parametrize("answer, sent", [
    (["postgres", "sqlite"], "postgres, sqlite"),
    ("first line\nsecond line", "first line\nsecond line"),
], ids=["list", "multi-line"])
def test_a4_list_and_multi_line_answers_are_sent_unchanged(ctl, sdk_session, answer, sent):
    """A4: a list answer is sent as the comma-joined text, and a multi-line answer keeps its line breaks."""
    n, client = sdk_session
    qid = client.call("ask_user", question="Which databases?", options=["postgres", "sqlite"], multi=True)["id"]
    assert post(ctl, f"/api/user-questions/{qid}/answer", {"answer": answer})[0] == 200
    [item] = ctl.get_json(f"/api/sessions/{n}/queue")
    assert item["text"] == f'Answer to your question {qid} ("Which databases?"): {sent}', item
