"""Turn cost through serve (specs/turn-cost.md): D10 (images keep their prompt's index), D12 (the tail item on the
chat page), D13 (the cursor on the tail and the closed turn), D14 (subagents of a turn), D14b (live subagent cost in
turn_updates), D15 (the subagent chat's turns and tail). D17 is the page and has no Python test.
"""

import json
import os
import time

import pytest

from board_fixtures import assistant, at, text, tool_use, usage
from conftest import needs_screen, wait_for
from ctl_fixtures import held_turn, now_ts
from flotilla.usage.prices import cost
from flotilla.usage.usage import total_cost
from sdk_fixtures import fake_op, sdk, sdk_new, start  # noqa: F401
from test_r3_images import RED, image_block, user_with_images

pytestmark = needs_screen

MODEL = "claude-opus-5-5"
SUBAGENT_SECONDS = 60  # doing.SUBAGENT_SECONDS
AGENT_USE = usage(10, 50, 0, 1000)  # the main call that starts a subagent: context 1010
M2_USE = usage(5, 20, 200, 1100)  # context 1305


def prompt(t, content):
    return {"type": "user", "timestamp": t, "message": {"role": "user", "content": content}}


def tool_result(t, uid):
    return {"type": "user", "timestamp": t, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": uid, "content": "ok"}]}}


def toks(u):
    return {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
            "cache_write_5m": u.get("cache_creation_input_tokens", 0), "cache_write_1h": 0,
            "cache_read": u.get("cache_read_input_tokens", 0)}


def chat(flotilla, n, query="limit=1000", base=""):
    return flotilla.get_json(f"/api/sessions/{n}{base}/chat?{query}")


def abs_index(page, pos):
    """The absolute index of the page's item at position pos."""
    return page["from"] + pos


def item_at(page, index):
    """The page's item at absolute index, or None if the page does not hold it."""
    pos = index - page["from"]
    return page["items"][pos] if 0 <= pos < len(page["items"]) else None


def subagent_dir(flotilla, sid):
    return flotilla.claude_home / "projects" / "x" / sid / "subagents"


def write_subagent(flotilla, sid, aid, records, meta=None, age=None):
    """A subagent transcript (and its meta file when meta is given); age seconds ago it was last written."""
    d = subagent_dir(flotilla, sid)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"agent-{aid}.jsonl"
    path.write_text("".join(json.dumps({**r, "isSidechain": True, "agentId": aid}) + "\n" for r in records))
    if meta is not None:
        (d / f"agent-{aid}.meta.json").write_text(json.dumps(meta))
    if age is not None:
        t = time.time() - age
        os.utime(path, (t, t))


def sub_call(t, mid, content, u):
    return assistant(t, mid, content, u)


def append(flotilla, sid, records):
    fake_op(flotilla, sid, {"op": "append", "records": records})


# ---- D10: an image on a prompt that closes a segment keeps the prompt's index


def test_D10_image_route_serves_the_prompt_item_index_not_the_turn_index(sdk):
    """D10: a segment closed by a user prompt with an image: the turn item takes its own index before the prompt item,
    and the image is served at the prompt item's index (GET .../chat/{index}/images/0), not the turn item's."""
    start(sdk)
    n, sid = sdk_new(sdk)
    t = now_ts()
    append(sdk, sid, [
        prompt(at(t, 0), "first"),
        assistant(at(t, 1), "m1", [text("reply")], usage(1, 1, 0, 0)),
        user_with_images(at(t, 2), "pic", image_block(RED)),
    ])
    wait_for(lambda: len(chat(sdk, n)["items"]) >= 3, 10)
    items = chat(sdk, n)["items"]
    assert [i["kind"] for i in items] == ["user", "assistant", "turn", "user"], items
    status, _, body = sdk.http(f"/api/sessions/{n}/chat/3/images/0")
    assert (status, body == RED) == (200, True)
    assert sdk.http(f"/api/sessions/{n}/chat/2/images/0")[0] == 404


# ---- D12: the tail item at the end of the chat page


def closed_segment_records(t):
    """prompt hi, call m1 (tool_use Bash), its tool_result, call m2 (text done): one open segment of two calls."""
    return [
        prompt(at(t, 0), "hi"),
        assistant(at(t, 1), "m1", [tool_use("u1", "Bash", {"command": "ls"})], M2_USE),
        tool_result(at(t, 2), "u1"),
        assistant(at(t, 3), "m2", [text("done")], M2_USE),
    ]


def test_D12_tail_item_is_last_on_the_end_page_and_open_is_false_when_idle(sdk):
    """D12: GET .../chat ends with the open segment's turn item at index len(closed items), with open false while idle;
    a page that stops before the end (after=0&limit=2) and limit=0 have no turn item."""
    start(sdk)
    n, sid = sdk_new(sdk)
    append(sdk, sid, closed_segment_records(now_ts()))
    wait_for(lambda: any(i.get("text") == "done" for i in chat(sdk, n)["items"]), 10)
    page = chat(sdk, n)
    tail = page["items"][-1]
    assert tail["kind"] == "turn" and tail["open"] is False, page["items"]
    closed = [i for i in page["items"] if i["kind"] != "turn"]
    assert abs_index(page, len(page["items"]) - 1) == len(closed), page["from"]
    assert tail["calls"] == 2 and tail["context"] == 1305, tail
    partial = chat(sdk, n, "after=0&limit=2")
    assert not any(i["kind"] == "turn" for i in partial["items"]), partial
    assert not any(i["kind"] == "turn" for i in chat(sdk, n, "limit=0")["items"])


def test_D12_tail_item_is_open_while_the_session_is_busy(sdk):
    """D12: while the session is busy, the tail item has open true and holds the open segment's calls."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)
    t = now_ts()
    append(sdk, sid, [assistant(at(t, 1), "m1", [text("working")], M2_USE)])
    wait_for(lambda: any(i.get("text") == "working" for i in chat(sdk, n)["items"]), 10)
    page = chat(sdk, n)
    tail = page["items"][-1]
    assert tail["kind"] == "turn" and tail["open"] is True, page["items"]
    assert tail["calls"] == 1 and tail["context"] == 1305, tail


# ---- D13: the cursor and the closed turn keep the same index


def test_D13_cursor_stays_on_the_tail_and_the_closed_turn_takes_its_index(sdk):
    """D13: the page's cursor is at most the tail item's index; a poll with after=cursor returns it, and after a take-in
    the closed turn item (open false) takes the same index, followed by the new prompt."""
    start(sdk)
    n, sid = sdk_new(sdk)
    t = now_ts()
    append(sdk, sid, closed_segment_records(t))
    wait_for(lambda: any(i.get("text") == "done" for i in chat(sdk, n)["items"]), 10)
    page = chat(sdk, n)
    tail_index = abs_index(page, len(page["items"]) - 1)
    assert page["items"][-1]["kind"] == "turn", page["items"]
    cursor = int(page["cursor"])  # the API gives the cursor as a string
    assert cursor <= tail_index, (cursor, tail_index)
    append(sdk, sid, [prompt(at(t, 4), "next")])
    wait_for(lambda: any(i.get("text") == "next" for i in chat(sdk, n, f"after={cursor}")["items"]), 10)
    polled = chat(sdk, n, f"after={cursor}&limit=1000")
    closed = item_at(polled, tail_index)
    assert closed is not None and closed["kind"] == "turn" and closed["open"] is False, polled
    assert closed["calls"] == 2, closed
    assert item_at(polled, tail_index + 1)["kind"] == "user", polled


# ---- D14, D14b: subagents of a turn, and their live cost


def agent_session(flotilla, sid_t, age=None, meta=True):
    """Main records: a turn with an Agent call (toolu_ag1) closed by 'next', and a second turn with none, closed by
    'end'; the subagent ab1 with a meta file (toolUseId toolu_ag1), and zz9 with no meta; both written age seconds ago."""
    t = sid_t
    return [
        prompt(at(t, 0), "go"),
        assistant(at(t, 1), "m1", [tool_use("toolu_ag1", "Agent", {"prompt": "review"})], AGENT_USE),
        tool_result(at(t, 2), "toolu_ag1"),
        assistant(at(t, 3), "m2", [text("done")], M2_USE),
        prompt(at(t, 4), "next"),
        assistant(at(t, 5), "m3", [text("second")], usage(1, 1, 0, 0)),
        prompt(at(t, 6), "end"),
    ]


def sub_records(t):
    return [sub_call(at(t, 1), "s1", [text("looking")], usage(2, 3, 0, 0))]


def sub_cost():
    return total_cost([cost(MODEL, {"input": 2, "output": 3, "cache_write_5m": 0, "cache_write_1h": 0,
                                    "cache_read": 0})])


def test_D14_turn_with_an_agent_call_counts_its_subagents(sdk):
    """D14: a turn whose segment holds an Agent tool item gets subagents N (the subagents whose meta toolUseId is that
    item's id; a missing meta does not match) and subagents_cost_usd (total_cost of their whole runs); a turn with no
    such subagent has neither key."""
    start(sdk)
    n, sid = sdk_new(sdk)
    t = now_ts()
    append(sdk, sid, agent_session(sdk, t))
    write_subagent(sdk, sid, "ab1", sub_records(t), meta={"toolUseId": "toolu_ag1", "agentType": "x"}, age=300)
    write_subagent(sdk, sid, "zz9", sub_records(t), meta=None, age=300)
    wait_for(lambda: any(i.get("text") == "second" for i in chat(sdk, n)["items"]), 10)
    items = chat(sdk, n)["items"]
    turns = [i for i in items if i["kind"] == "turn"]
    assert len(turns) == 2, items
    assert turns[0]["subagents"] == 1, turns[0]
    assert turns[0]["subagents_cost_usd"] == sub_cost(), turns[0]
    assert "subagents" not in turns[1] and "subagents_cost_usd" not in turns[1], turns[1]


@pytest.mark.parametrize("age, live", [(None, True), (300, False)], ids=["recent", "old"])
def test_D14b_turn_updates_lists_a_turn_whose_subagent_was_written_recently(sdk, age, live):
    """D14b: every chat reply has turn_updates with an entry for each closed turn whose subagent was written in the last
    SUBAGENT_SECONDS (here: a write now gives an entry, a write 300 s ago gives []); the entry keeps its turn's index and
    the subagent values; the same holds on a page after=N; a subagent chat has no turn_updates key."""
    start(sdk)
    n, sid = sdk_new(sdk)
    t = now_ts()
    append(sdk, sid, agent_session(sdk, t))
    write_subagent(sdk, sid, "ab1", sub_records(t), meta={"toolUseId": "toolu_ag1"}, age=age)
    wait_for(lambda: any(i.get("text") == "second" for i in chat(sdk, n)["items"]), 10)
    page = chat(sdk, n)
    turn_indexes = [i for i, item in enumerate(page["items"]) if item["kind"] == "turn"]
    assert len(turn_indexes) == 2, page["items"]
    turn_index = turn_indexes[0]
    updates = page["turn_updates"]
    if live:
        assert updates == [{"index": turn_index, "subagents": 1, "subagents_cost_usd": sub_cost()}], updates
        later = chat(sdk, n, f"after={turn_index}")
        assert later["turn_updates"] == updates, later.get("turn_updates")
    else:
        assert updates == [], updates
    sub = sdk.get_json(f"/api/sessions/{n}/subagents/ab1/chat?limit=1000")
    assert "turn_updates" not in sub, sub.keys()


# ---- D15: the subagent chat's turns and tail


def sub_session(t):
    """A subagent: task prompt, call s1, a typed follow-up prompt that closes the first turn, call s2 (the tail)."""
    return [
        prompt(at(t, 0), "task: review"),
        sub_call(at(t, 1), "s1", [text("looking")], usage(5, 20, 0, 0)),
        prompt(at(t, 2), "also check X"),
        sub_call(at(t, 3), "s2", [text("ok")], usage(7, 9, 0, 0)),
    ]


@pytest.mark.parametrize("age, open_tail", [(None, True), (300, False)], ids=["running", "finished"])
def test_D15_subagent_chat_has_turns_and_a_tail_open_while_it_runs(sdk, age, open_tail):
    """D15: the subagent chat gets its closed turn item and the tail item (open true while the subagent is running, as
    doing.running_subagents decides, false otherwise), with no subagents keys."""
    start(sdk)
    n, sid = sdk_new(sdk)
    t = now_ts()
    write_subagent(sdk, sid, "ab1", sub_session(t), meta={"toolUseId": "toolu_x"}, age=age)
    wait_for(lambda: len(sdk.get_json(f"/api/sessions/{n}/subagents/ab1/chat?limit=1000")["items"]) >= 5, 10)
    page = sdk.get_json(f"/api/sessions/{n}/subagents/ab1/chat?limit=1000")
    items = page["items"]
    assert [i["kind"] for i in items] == ["user", "assistant", "turn", "user", "assistant", "turn"], items
    closed, tail = items[2], items[5]
    assert closed["open"] is False and closed["calls"] == 1 and closed["context"] == 5, closed
    assert closed["cost_usd"] == cost(MODEL, toks(usage(5, 20, 0, 0))), closed
    assert tail["open"] is open_tail and tail["calls"] == 1 and tail["context"] == 7, tail
    assert not any("subagents" in i for i in items), items
