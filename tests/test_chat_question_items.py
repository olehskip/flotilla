"""specs/page-crash.md C1: an AskUserQuestion chat item's questions are always a list of question objects or absent,
and each question's options a list."""

import json

import pytest

from board_fixtures import at
from conftest import needs_screen, wait_for
from ctl_fixtures import assistant, new_idle, now_ts, start

from flotilla.lifecycle.chat import transcript_chat

ASK = "AskUserQuestion"

# The real case from the user's transcript: input.questions is a JSON string, not a list.
REAL_QUESTIONS_TEXT = ("[{\"question\": \"Turn off chunk balancing?\", \"header\": \"Balancer\", \"multiSelect\": false, "
                       "\"options\": [{\"label\": \"Yes\"}, {\"label\": \"No\"}]}]")
REAL_QUESTIONS = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False,
                   "options": [{"label": "Yes"}, {"label": "No"}]}]


def ask_record(questions, uid="toolu_ask1", ts="2026-11-19T10:00:00.000Z"):
    return assistant(ts, "msg_ask1", [{"type": "tool_use", "id": uid, "name": ASK, "input": {"questions": questions}}])


def ask_item(tmp_path, questions):
    """The single chat item transcript_chat gives for one AskUserQuestion call with this input.questions."""
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(ask_record(questions)) + "\n")
    items = [i for i in transcript_chat(path) if i.get("kind") == "tool"]
    assert len(items) == 1, items
    assert items[0]["tool"] == ASK and items[0]["id"] == "toolu_ask1", items[0]
    return items[0]


def test_questions_as_list_is_kept(tmp_path):
    """C1: a well-formed questions list stays exactly as it was."""
    assert ask_item(tmp_path, REAL_QUESTIONS)["questions"] == REAL_QUESTIONS


def test_questions_as_json_string_of_a_list_is_parsed(tmp_path):
    """C1: the real case: input.questions is a JSON string that parses to a list; the item's questions is that list."""
    assert ask_item(tmp_path, REAL_QUESTIONS_TEXT)["questions"] == REAL_QUESTIONS


@pytest.mark.parametrize("questions", [
    "Turn off chunk balancing?",
    "[{\"question\": \"Turn off",
    {"question": "Turn off chunk balancing?", "options": [{"label": "Yes"}]},
    "{\"question\": \"Turn off chunk balancing?\", \"options\": []}",
    42,
], ids=["non-json-string", "truncated-json-string", "object", "json-string-of-an-object", "number"])
def test_questions_not_a_list_gives_no_questions(tmp_path, questions):
    """C1: questions that is not a list and not a JSON string of a list (a string that doesn't parse, an object, a
    JSON string of an object, a number) gives an item without questions: an ordinary tool call."""
    item = ask_item(tmp_path, questions)
    assert "questions" not in item, item["questions"]


def test_options_as_json_string_of_a_list_is_parsed(tmp_path):
    """C1: a question's options given as a JSON string that parses to a list become that list."""
    questions = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False,
                  "options": "[{\"label\": \"Yes\"}, {\"label\": \"No\"}]"}]
    assert ask_item(tmp_path, questions)["questions"] == REAL_QUESTIONS


def test_options_as_json_string_inside_questions_json_string(tmp_path):
    """C1: questions as a JSON string whose question has options as a JSON string: both are parsed."""
    inner = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False,
              "options": "[{\"label\": \"Yes\"}, {\"label\": \"No\"}]"}]
    assert ask_item(tmp_path, json.dumps(inner))["questions"] == REAL_QUESTIONS


@pytest.mark.parametrize("options", [
    "Yes or No",
    {"label": "Yes"},
    "{\"label\": \"Yes\"}",
    7,
    None,
], ids=["non-json-string", "object", "json-string-of-an-object", "number", "null"])
def test_options_not_a_list_give_empty_options(tmp_path, options):
    """C1: a question's options that are not a list and not a JSON string of a list become []."""
    questions = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False,
                  "options": options}]
    assert ask_item(tmp_path, questions)["questions"] == [
        {"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False, "options": []}]


def test_missing_options_give_empty_options(tmp_path):
    """C1: a question without options gets options [] ("else []")."""
    questions = [{"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False}]
    assert ask_item(tmp_path, questions)["questions"] == [
        {"question": "Turn off chunk balancing?", "header": "Balancer", "multiSelect": False, "options": []}]


def test_questions_list_holds_only_question_objects(tmp_path):
    """C1: questions is always a list of question objects or absent: a list with a non-object element never reaches
    the item with that element in it."""
    item = ask_item(tmp_path, [REAL_QUESTIONS[0], "Turn off chunk balancing?", 3])
    if "questions" in item:
        assert isinstance(item["questions"], list) and all(isinstance(q, dict) for q in item["questions"]), item
        for q in item["questions"]:
            assert isinstance(q.get("options"), list), q


@needs_screen
def test_chat_api_shows_json_string_questions_as_list(ctl):
    """C1: through serve's chat API, the real transcript line (questions as a JSON string) gives a tool item whose
    questions is the parsed list, so the page shows a question card."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [ask_record(REAL_QUESTIONS_TEXT, uid="toolu_real", ts=at(t0, 1))])

    def ask_items():
        items = ctl.get_json(f"/api/sessions/{n}/chat")["items"]
        return [i for i in items if i.get("kind") == "tool" and i.get("id") == "toolu_real"]

    assert wait_for(lambda: ask_items() != [], 5), "the AskUserQuestion item did not reach the chat"
    got = ask_items()
    assert len(got) == 1 and got[0]["tool"] == ASK, got
    assert got[0].get("questions") == REAL_QUESTIONS, got[0]
