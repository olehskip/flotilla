"""Pure tests for flotilla/drivers/agy_transcript.py (specs/agy-loop-fix.md D6-D10 and the Interface section)."""

from pathlib import Path

import pytest

from flotilla.drivers.agy_transcript import item_id, planner_items, result_of, tool_name, transcript_path


def test_interface_transcript_path_is_the_brain_logs_file(tmp_path):
    """Interface: transcript_path is <agy_home>/brain/<acp_sid>/.system_generated/logs/transcript_full.jsonl."""
    assert transcript_path(Path("/h/agy"), "S") == Path("/h/agy/brain/S/.system_generated/logs/transcript_full.jsonl")


def test_d6_item_ids_are_agy_sid_step_and_index():
    """D6: a call's id is agy_<acp_sid>_<step>_<k>, k from 0."""
    assert item_id("S", 1, 0) == "agy_S_1_0"
    assert item_id("S", 1, 1) == "agy_S_1_1"
    assert item_id("acp-9", 12, 3) == "agy_acp-9_12_3"


@pytest.mark.parametrize(
    "name,args,expected",
    [
        ("run_command", {"CommandLine": "git status"}, "git status"),
        ("read_file", {"Path": "/w/docs/x.md"}, "File docs/x.md"),
        ("edit_file", {"Path": "/w/docs/x.md"}, "File docs/x.md"),
        ("write_file", {"Path": "/w/docs/x.md"}, "File docs/x.md"),
        ("read_file", {"Path": "/o/y"}, "File ../o/y"),
        ("manage_task", {}, "Run manage_task"),
        ("manage_task", {"Action": "list"}, "Run manage_task"),
        ("run_command", {}, "Run run_command"),
        ("read_file", {"Path": 5}, "Run read_file"),
    ],
)
def test_d8_stored_names_match_the_acp_titles(name, args, expected):
    """D8: agy's name and args give the stored name, with the cwd as /w and its parent as /."""
    assert tool_name(name, args, "/w") == expected


def test_d7_result_status_and_header_forms():
    """D7: RUNNING is a final result with no error; ERROR and INVALID are errors; leading time headers go, once or
    twice, and other content stays whole."""
    assert result_of({"status": "RUNNING", "content": "Created At: x\nMon"}) == ("Mon", False)
    assert result_of({"status": "ERROR", "content": "Created At: x\nCompleted At: y\nboom"}) == ("boom", True)
    assert result_of({"status": "INVALID", "content": "Created At: x\nCompleted At: y\nboom"}) == ("boom", True)
    assert result_of({"status": "DONE", "content": "Created At: x\nCompleted At: y\nCreated At: x\nCompleted At: y\nMon"}) == (
        "Mon",
        False,
    )
    assert result_of({"status": "DONE", "content": "Mon\nCreated At: keep"}) == ("Mon\nCreated At: keep", False)


def test_d7_empty_content_gives_the_line_error_text():
    """D7: a result with empty content gives its line's error text, else the empty string."""
    assert result_of({"status": "DONE", "content": "Created At: x\nCompleted At: y\n", "error": "boom"})[0] == "boom"
    assert result_of({"status": "DONE", "content": "Created At: x\nCompleted At: y\n"})[0] == ""


def test_d9_error_line_gives_the_warning_and_an_empty_one_gives_nothing():
    """D9: err "bad call" gives the warning text "⚠ bad call"; an empty error gives no warning."""
    text, calls = planner_items({"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": "bad call"})
    assert (text, calls) == ("⚠ bad call", [])
    text, calls = planner_items({"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": ""})
    assert not text and calls == []


def test_d10_other_types_give_nothing():
    """D10: USER_INPUT, SYSTEM_MESSAGE, CHECKPOINT and unknown types give no text and no calls."""
    for t in ("USER_INPUT", "SYSTEM_MESSAGE", "CHECKPOINT", "NEW_KIND"):
        assert planner_items({"step_index": 1, "type": t, "status": "DONE", "content": "x"}) == ("", []), t


def test_d10_each_field_is_judged_alone():
    """D10 (ruling): a non-string content keeps the valid calls; a non-list tool_calls keeps the text; bad elements of
    tool_calls are skipped and the others keep their index; args that are not an object count as {}."""
    rec = {
        "step_index": 1,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "content": 5,
        "tool_calls": [5, {"args": {}}, {"name": "a", "args": "x"}, {"name": "b", "args": {"k": 1}}],
    }
    assert planner_items(rec) == ("", [(2, "a", {}), (3, "b", {"k": 1})])
    rec = {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": " kept \n", "tool_calls": "x"}
    assert planner_items(rec) == ("kept", [])


def test_d8_call_without_args_has_empty_input():
    """D8: a call without args has the input {}."""
    text, calls = planner_items({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "",
                                 "tool_calls": [{"name": "manage_task"}]})
    assert calls == [(0, "manage_task", {})]
