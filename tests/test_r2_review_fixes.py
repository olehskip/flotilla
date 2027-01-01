"""Round 2 review fixes (scratchpad review-r2.md, findings 1, 2 and 4): absorbed prompts and notices in the chat (C9,
Q5), hourly prompts (H1) and control-characters-only sends (Q1). Findings 3 and 5 were about typing into screens and
went with it (sdk-only DR5)."""

import json

from board_fixtures import assistant, at, text, usage, user_prompt
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import new_idle, now_ts, post, start

pytestmark = [needs_screen, warm_serve]

# ---- transcript records as Claude writes them

def enqueue(ts, content):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": ts, "content": content}


def remove(ts, reason):
    return {"type": "queue-operation", "operation": "remove", "timestamp": ts, "reason": reason}


def queued_command(ts, prompt):
    return {"type": "attachment", "timestamp": ts, "attachment": {"type": "queued_command", "prompt": prompt}}


def task_notification(ts):
    body = ("<task-notification>\n<task-id>b7f3</task-id>\n<status>completed</status>\n"
            "<summary>Background command finished</summary>\n</task-notification>")
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": body}}


def compact_summary(ts):
    body = ("This session is being continued from a previous conversation that ran out of context. "
            "The conversation is summarized below:\nAnalysis: ...")
    return {"type": "user", "timestamp": ts, "isCompactSummary": True, "message": {"role": "user", "content": body}}


def chat_items(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/chat")["items"]


def user_texts(items):
    return [i["text"] for i in items if i.get("kind") == "user"]


# ---- finding 1: prompts absorbed mid-turn

def test_absorbed_prompt_is_one_user_item(ctl):
    """C9/Q5 (finding 1): a prompt enqueued, then removed with reason absorbed_mid_turn, then recorded as an attachment
    queued_command, shows as one user chat item with its text."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(at(t0, 0), "first prompt"),
        assistant(at(t0, 1), "a1", [text("working")], usage(1, 1, 0, 0)),
        enqueue(at(t0, 2), "also check the lexer"),
        remove(at(t0, 3), "absorbed_mid_turn"),
        queued_command(at(t0, 3), "also check the lexer"),
        assistant(at(t0, 4), "a2", [text("done both")], usage(1, 1, 0, 0)),
    ])
    wait_for(lambda: len(chat_items(ctl, n)) >= 4, 5)
    items = chat_items(ctl, n)
    # the queued prompt's item is made at enqueue; its take-in closes the segment of "working" (turn-cost D7)
    assert [(i["kind"], i.get("text")) for i in items] == [
        ("user", "first prompt"), ("assistant", "working"), ("user", "also check the lexer"), ("turn", None),
        ("assistant", "done both"), ("turn", None)]


def test_enqueued_prompt_later_recorded_as_user_is_shown_once(ctl):
    """C9 (finding 1): a prompt enqueued and later written as a user record is one user item, not two."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        enqueue(at(t0, 0), "run the tests"),
        remove(at(t0, 1), "delivered_to_agent"),
        user_prompt(at(t0, 1), "run the tests"),
        assistant(at(t0, 2), "a1", [text("ok")], usage(1, 1, 0, 0)),
    ])
    wait_for(lambda: len(chat_items(ctl, n)) >= 2, 5)
    assert user_texts(chat_items(ctl, n)) == ["run the tests"]


# ---- finding 2: notices are not user items

def test_task_notification_and_compact_summary_are_notices(ctl):
    """C9 (finding 2): a <task-notification> user record and the compaction summary are {"kind": "notice"} items, not
    user items."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(at(t0, 0), "typed prompt"),
        task_notification(at(t0, 1)),
        compact_summary(at(t0, 2)),
        assistant(at(t0, 4), "a1", [text("ok")], usage(1, 1, 0, 0)),
    ])
    wait_for(lambda: any(i.get("kind") == "assistant" for i in chat_items(ctl, n)), 5)
    items = chat_items(ctl, n)
    assert user_texts(items) == ["typed prompt"]
    assert [i["ts"] for i in items if i.get("kind") == "notice"] == [at(t0, 1), at(t0, 2)]


# ---- finding 2: hourly prompts

DAY = "2026-11-10"


def hour(h, minute):
    return f"{DAY}T{h:02d}:{minute:02d}:00.000Z"


def test_hourly_prompts_exclude_notices_and_include_absorbed(ctl):
    """H1 (finding 2): prompts counts a typed prompt and an absorbed prompt, not a task notification, the compaction
    summary."""
    start(ctl)
    n, _ = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(hour(1, 0), "typed"),
        task_notification(hour(1, 5)),
        compact_summary(hour(1, 10)),
        enqueue(hour(1, 20), "absorbed one"),
        remove(hour(1, 21), "absorbed_mid_turn"),
        queued_command(hour(1, 21), "absorbed one"),
        assistant(hour(1, 40), "a1", [text("ok")], usage(5, 1, 0, 0)),
    ])

    def hours():
        status, _, body = ctl.http(f"/api/stats/hourly?from={DAY}T01:00:00.000Z&to={DAY}T01:59:59.999Z&session={n}")
        assert status == 200, body[:300]
        return json.loads(body)["hours"]
    wait_for(lambda: hours()[0]["input"] == 5, 10)
    assert [(h["input"], h["prompts"]) for h in hours()] == [(5, 2)]


def queue(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/queue")


# ---- finding 4: control characters only

def test_control_characters_only_is_empty_text(ctl):
    """Q1 (finding 4): a text of control characters only (with or without whitespace) gives 409 empty text and nothing
    is queued."""
    start(ctl)
    n, _ = new_idle(ctl)
    got = [post(ctl, f"/api/sessions/{n}/send", {"text": t}) for t in ("\x01", "\x07\x1b", " \x01\n\x02 ")]
    assert got == [(409, {"detail": "empty text"})] * 3
    assert queue(ctl, n) == []
