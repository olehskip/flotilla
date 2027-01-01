"""flotilla.lifecycle.chat.transcript_chat (C9), called directly."""

import json

from ctl_fixtures import chat_records, expected_chat, without_input

from flotilla.lifecycle.chat import transcript_chat

# ---- transcript_chat (C9)

def write(path, recs):
    path.write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    return path


def test_transcript_chat_items_oldest_first(tmp_path):
    """C9: user (string and text blocks), assistant text, tool joined with its result, cross-session message;
    a non-empty thinking block is a thinking item (round3 V3); tool results as user records, attachments and bad lines
    give no item."""
    items = transcript_chat(write(tmp_path / "t.jsonl", chat_records()))
    assert without_input(items) == expected_chat()


def test_transcript_chat_tool_input_is_one_line_of_at_most_200(tmp_path):
    """C9: a tool item's input is one line of at most 200 characters, also for a multi-line 420-character command."""
    items = transcript_chat(write(tmp_path / "t.jsonl", chat_records()))
    tools = [i for i in items if i.get("kind") == "tool"]
    assert [t["id"] for t in tools] == ["u1", "u2"]
    bash = tools[0]["input"]
    assert isinstance(bash, str) and "\n" not in bash and 0 < len(bash) <= 200, bash
    assert "echo start" in bash
    assert "/a" in tools[1]["input"] and "\n" not in tools[1]["input"]

