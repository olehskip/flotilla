"""Turn cost (specs/turn-cost.md), read through ChatReader record by record: D1 to D9, D11 (a hypothesis property), D16
(the Overview ticker ignores turn items) and D18 (Codex usageOnly records).

The module under test is flotilla.lifecycle.chat (ChatReader.turn_item and the closing of segments in add).
"""

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from board_fixtures import assistant, at, text, tool_use, usage, user_prompt
from flotilla.lifecycle.chat import ChatReader
from flotilla.usage.prices import cost
from flotilla.usage.usage import total_cost, transcript_usage

T0 = "2026-11-19T10:00:00.000Z"
MODEL = "claude-opus-5-5"
M1_USE = usage(10, 50, 0, 1000)  # input 10, output 50, cache write 0, cache read 1000: context 1010
M2_USE = usage(5, 20, 200, 1100)  # context 1305
PEER = '<flotilla-peer from="lead" kind="ask" id="m12">can you review MR 4?</flotilla-peer>'
ALERT = '<flotilla-alert kind="session">lead stopped.</flotilla-alert>'
TASK_NOTE = ("<task-notification>\n<task-id>b7f3</task-id>\n<status>completed</status>\n"
             "<summary>Background command finished</summary>\n</task-notification>")


def ts(seconds):
    return at(T0, seconds)


def prompt(t, content):
    return {"type": "user", "timestamp": t, "message": {"role": "user", "content": content}}


def call(t, mid, content, u, model=MODEL):
    return assistant(t, mid, content, u, model=model)


def tool_result(t, uid):
    return {"type": "user", "timestamp": t, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": uid, "content": "ok"}]}}


def enqueue(t, content):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": t, "content": content}


def queued_command(t, prompt_text):
    return {"type": "attachment", "timestamp": t,
            "attachment": {"type": "queued_command", "prompt": prompt_text}}


def toks(u):
    """The token counts UsageCounter passes to cost, from a usage dict."""
    return {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
            "cache_write_5m": u.get("cache_creation_input_tokens", 0), "cache_write_1h": 0,
            "cache_read": u.get("cache_read_input_tokens", 0)}


def context(u):
    return u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"]


def read(records):
    """A ChatReader fed the records one by one, as the transcript reader does."""
    reader = ChatReader()
    for record in records:
        reader.add(record)
    return reader


def turn_of(calls_and_models, calls, ts_value, ctx, before=0):
    """The expected turn item for these (model, usage) calls; before is the context at the end of the previous turn."""
    return {"kind": "turn", "ts": ts_value, "calls": calls,
            "cost_usd": total_cost([cost(m, toks(u)) for m, u in calls_and_models]), "context": ctx,
            "tokens": sum(sum(toks(u).values()) for _, u in calls_and_models),
            "context_added": ctx + calls_and_models[-1][1].get("output_tokens", 0) - before}


def d1_records():
    """D1 fixture: prompt hi, call m1 (tool_use), its tool_result, call m2 (text done). Closing prompt is added by callers."""
    return [
        prompt(ts(0), "hi"),
        call(ts(1), "m1", [tool_use("u1", "Bash", {"command": "ls"})], M1_USE),
        tool_result(ts(2), "u1"),
        call(ts(3), "m2", [text("done")], M2_USE),
    ]


def d1_turn():
    return turn_of([(MODEL, M1_USE), (MODEL, M2_USE)], 2, ts(3), 1305)


def test_D1_closed_segment_gives_one_turn_item_before_next_prompt():
    """D1: a segment of two calls, closed by the next prompt, gives one turn item {ts of last call, calls 2, cost of both
    calls, context of the last call}; turn_item() is None once it is closed."""
    reader = read(d1_records() + [prompt(ts(4), "next")])
    assert [i["kind"] for i in reader.items] == ["user", "tool", "assistant", "turn", "user"], reader.items
    assert reader.items[3] == d1_turn(), reader.items[3]
    assert reader.turn_item() is None


def test_D2_same_message_id_over_several_records_counts_once():
    """D2: one call written as three assistant records with the same message.id is one call; its last record's
    output_tokens (80) are costed, so the segment has calls 1 and that cost."""
    records = [
        prompt(ts(0), "hi"),
        call(ts(1), "m1", [{"type": "thinking", "thinking": "hmm", "signature": "s"}], usage(10, 1, 0, 1000)),
        call(ts(2), "m1", [text("let me look")], usage(10, 1, 0, 1000)),
        call(ts(3), "m1", [tool_use("u1", "Bash", {"command": "ls"})], usage(10, 80, 0, 1000)),
        tool_result(ts(4), "u1"),
        prompt(ts(5), "next"),
    ]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert turns == [turn_of([(MODEL, usage(10, 80, 0, 1000))], 1, ts(3), 1010)], turns


def test_D3_open_segment_has_no_closed_turn_item_but_turn_item_gives_it():
    """D3: without the closing prompt the kinds are user, tool, assistant (no turn item); turn_item() is the item
    D1's turn item would be."""
    reader = read(d1_records())
    assert [i["kind"] for i in reader.items] == ["user", "tool", "assistant"], reader.items
    assert reader.turn_item() == d1_turn(), reader.turn_item()


def test_D4_prompts_with_no_call_between_give_no_turn_item():
    """D4: two user prompts in a row with no assistant record between them give no turn item, and turn_item() is None."""
    reader = read([prompt(ts(0), "a"), prompt(ts(1), "b")])
    assert [i["kind"] for i in reader.items] == ["user", "user"], reader.items
    assert reader.turn_item() is None


def test_D5_synthetic_record_is_not_a_call():
    """D5: a <synthetic> assistant record between two prompts, with no other call, gives no turn item."""
    records = [prompt(ts(0), "a"), call(ts(1), "s1", [text("x")], usage(0, 0, 0, 0), model="<synthetic>"),
               prompt(ts(2), "b")]
    reader = read(records)
    assert "turn" not in [i["kind"] for i in reader.items], reader.items
    assert reader.turn_item() is None


def test_D5_synthetic_record_beside_one_call_is_not_costed():
    """D5: with one real call and one <synthetic> record in the segment, calls is 1 and only the real call is costed."""
    records = [prompt(ts(0), "a"), call(ts(1), "s1", [text("x")], usage(99, 99, 0, 0), model="<synthetic>"),
               call(ts(2), "m1", [text("y")], M2_USE), prompt(ts(3), "b")]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert turns == [turn_of([(MODEL, M2_USE)], 1, ts(2), 1305)], turns


def test_D5_call_with_all_zero_input_side_still_counts():
    """D5: a call whose input-side usage is all zero still counts as a call (as UsageCounter counts it)."""
    zero_input = usage(0, 50, 0, 0)
    records = [prompt(ts(0), "a"), call(ts(1), "m1", [text("y")], zero_input), prompt(ts(2), "b")]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert turns == [turn_of([(MODEL, zero_input)], 1, ts(1), 0)], turns


@pytest.mark.parametrize("closing, expected_kind", [
    (lambda t: prompt(t, "next"), "user"),
    (lambda t: prompt(t, PEER), "message"),
    (lambda t: prompt(t, [text(ALERT)]), "alert"),
    (lambda t: prompt(t, TASK_NOTE), "notice"),
], ids=["typed", "peer", "alert", "task-notification"])
def test_D6_take_in_closes_segment_before_its_item(closing, expected_kind):
    """D6: a typed prompt, a flotilla peer block, an alert block and a task-notification each close the segment, and the
    turn item comes directly before that prompt's item."""
    records = [prompt(ts(0), "a"), call(ts(1), "m1", [text("reply")], M2_USE), closing(ts(2))]
    items = read(records).items
    assert [i["kind"] for i in items[-2:]] == ["turn", expected_kind], items


def test_D7_queued_prompt_closes_the_segment_when_taken_in():
    """D7: a queued prompt's item is made at enqueue, and a turn item is appended when it is taken in, after the calls
    made before; the next segment is counted from there (calls 2, then calls 1)."""
    m1_empty = {"type": "thinking", "thinking": "", "signature": "s"}
    records = [
        prompt(ts(0), "a"),
        call(ts(1), "m1", [m1_empty], usage(10, 5, 0, 1000)),
        enqueue(ts(2), "b"),
        call(ts(3), "m2", [text("done a")], usage(10, 20, 0, 1000)),
        queued_command(ts(4), "b"),
        call(ts(5), "m3", [text("done b")], usage(10, 30, 0, 1000)),
        prompt(ts(6), "c"),
    ]
    items = read(records).items
    assert [i["kind"] for i in items] == ["user", "user", "assistant", "turn", "assistant", "turn", "user"], items
    assert [items[1]["text"], items[2]["text"], items[4]["text"]] == ["b", "done a", "done b"], items
    first = [(MODEL, usage(10, 5, 0, 1000)), (MODEL, usage(10, 20, 0, 1000))]
    assert items[3] == turn_of(first, 2, ts(3), 1010), items[3]
    end_of_first = 1010 + first[-1][1]["output_tokens"]
    assert items[5] == turn_of([(MODEL, usage(10, 30, 0, 1000))], 1, ts(5), 1010, before=end_of_first), items[5]


def test_D7_queued_prompt_never_taken_in_closes_nothing():
    """D7: a queued prompt that is never taken in closes nothing: its calls stay in the running segment, so the one
    turn item has calls 2."""
    records = [
        prompt(ts(0), "a"),
        call(ts(1), "m1", [{"type": "thinking", "thinking": "", "signature": "s"}], usage(10, 5, 0, 1000)),
        enqueue(ts(2), "b"),
        call(ts(3), "m2", [text("done a")], usage(10, 20, 0, 1000)),
        prompt(ts(4), "c"),
    ]
    items = read(records).items
    assert [i["kind"] for i in items] == ["user", "user", "assistant", "turn", "user"], items
    assert items[3]["calls"] == 2, items[3]


def test_D8_unpriced_model_gives_null_cost_and_counts_calls():
    """D8: a segment whose only call is on claude-unknown-9 has cost_usd None, and calls and context as usual."""
    records = [prompt(ts(0), "a"), call(ts(1), "m1", [text("x")], M1_USE, model="claude-unknown-9"), prompt(ts(2), "b")]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert turns == [{"kind": "turn", "ts": ts(1), "calls": 1, "cost_usd": None, "context": 1010,
                      "tokens": sum(toks(M1_USE).values()),
                      "context_added": 1010 + M1_USE["output_tokens"]}], turns


def test_D8_one_unpriced_call_makes_the_segment_cost_null():
    """D8: a segment with one priced and one unpriced call has cost_usd None."""
    records = [prompt(ts(0), "a"), call(ts(1), "m1", [text("x")], M1_USE),
               call(ts(2), "m2", [text("y")], M2_USE, model="claude-unknown-9"), prompt(ts(3), "b")]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert len(turns) == 1 and turns[0]["cost_usd"] is None and turns[0]["calls"] == 2, turns


def test_D8_several_models_cost_each_call_at_its_own_price_and_context_is_the_last_calls():
    """D8: a segment with one claude-opus-5-5 and one claude-haiku-5-5 call costs the sum of each call at its own
    model's price, and its context is the last call's."""
    haiku_use = usage(3, 7, 0, 2000)  # context 2003
    records = [prompt(ts(0), "a"), call(ts(1), "m1", [text("x")], M1_USE),
               call(ts(2), "m2", [text("y")], haiku_use, model="claude-haiku-5-5"), prompt(ts(3), "b")]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    expected = turn_of([(MODEL, M1_USE), ("claude-haiku-5-5", haiku_use)], 2, ts(2), 2003)
    assert turns == [expected], turns


def test_D9_compaction_inside_a_segment_is_not_a_turn_boundary():
    """D9: a compact_boundary record and its summary between two calls of one segment give no extra turn item; the
    segment counts both calls and its context is the last call's."""
    records = [
        prompt(ts(0), "a"),
        call(ts(1), "m1", [text("one")], M1_USE),
        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted", "timestamp": ts(2)},
        {"type": "user", "timestamp": ts(3), "isCompactSummary": True,
         "message": {"role": "user", "content": "Summary of the chat so far"}},
        call(ts(4), "m2", [text("two")], M2_USE),
        prompt(ts(5), "b"),
    ]
    turns = [i for i in read(records).items if i["kind"] == "turn"]
    assert turns == [turn_of([(MODEL, M1_USE), (MODEL, M2_USE)], 2, ts(4), 1305)], turns


def test_D16_overview_ticker_keeps_a_tool_that_is_in_the_last_40_items(tmp_path, monkeypatch):
    """D16: the Overview's activity ticker (GET /api/starred, last ACTIVITY_TAIL_ITEMS items) leaves turn items out before
    counting: a Read call closed by a prompt gives a turn item, and the Read stays in the ticker although 39 prompts
    follow it (without the leaving-out, the turn item pushes it out of the last 40 items)."""
    from test_starred import AUTH, add_session, cards_by_name, make_starred_app, utc_today_t0

    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    t0 = utc_today_t0()
    records = [
        assistant(at(t0, 1), "m1", [tool_use("u1", "Read", {"file_path": "/repo/runs.py"})], usage(1, 1, 0, 0)),
        tool_result(at(t0, 2), "u1"),
        *[user_prompt(at(t0, 3 + i), f"f{i}") for i in range(39)],
    ]
    add_session(server, tmp_path, "w_tail", running=True, transcript_records=records)
    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    acts = cards_by_name(resp.json())["w_tail"]["activities"]
    assert any("runs.py" in a["text"] for a in acts), acts


def test_D18_codex_usage_only_segment_has_null_calls_and_usage_context():
    """D18: a Codex turn's usageOnly records (cumulative, the last one is the turn's usage) give a turn item with calls
    null, cost of the last usage on that model, and context = usage.context.used of the last usageOnly record."""
    def codex(t, usage_dict):
        return {"type": "assistant", "timestamp": t, "usageOnly": True, "codexTokenTotal": 25440,
                "message": {"id": "codex-usage-thr-1", "model": "gpt-6.2-sol", "content": [], "usage": usage_dict}}

    first = {"input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0, "context": {"used": 500}}
    last = {"input_tokens": 25310, "output_tokens": 130, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "context": {"used": 25440}}
    records = [prompt(ts(0), "hi"), codex(ts(1), first), codex(ts(2), last), prompt(ts(3), "next")]
    items = read(records).items
    expected = {"kind": "turn", "ts": ts(2), "calls": None,
                "cost_usd": cost("gpt-6.2-sol", toks(last)), "context": 25440, "tokens": 25440,
                "context_added": 25440}
    assert items[1] == expected, items


# ---- D11: a property over random sequences of prompts and calls


def build(groups):
    """Records for groups: each group is a prompt followed by calls, a call being (model, input, output, cache write,
    cache read, records written for it); a call's records repeat with the same message id and usage."""
    records, n = [], 0
    for g, calls in enumerate(groups):
        records.append(prompt(ts(n), f"p{g}"))
        n += 1
        for c, (model, i, o, cw, cr, repeats) in enumerate(calls):
            u = usage(i, o, cw, cr)
            for _ in range(repeats):
                records.append(call(ts(n), f"m{g}-{c}", [text("x")], u, model=model))
                n += 1
    return records


call_st = st.tuples(
    st.sampled_from(["claude-opus-5-5", "claude-haiku-5-5"]),
    st.integers(min_value=0, max_value=10**6), st.integers(min_value=0, max_value=10**6),
    st.integers(min_value=0, max_value=10**6), st.integers(min_value=0, max_value=10**6),
    st.integers(min_value=1, max_value=3))
groups_st = st.lists(st.lists(call_st, min_size=0, max_size=5), min_size=0, max_size=6)


@settings(max_examples=60, deadline=None)
@given(groups_st)
def test_D11_turns_calls_and_cost_add_up_to_the_transcript(groups):
    """D11: over any sequence, the turn items plus the open one number the segments with a call; their calls add up to
    the distinct calls; their costs add up to the cost UsageCounter gives for the same records (within 1e-6)."""
    records = build(groups)
    reader = read(records)
    turns = [i for i in reader.items if i["kind"] == "turn"]
    open_item = reader.turn_item()
    segments_with_calls = sum(1 for calls in groups if calls)
    assert len(turns) + (open_item is not None) == segments_with_calls
    all_items = turns + ([open_item] if open_item else [])
    assert sum(i["calls"] for i in all_items) == sum(len(calls) for calls in groups)
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        expected = transcript_usage(path)["cost_usd"] or 0.0
    # each turn's cost is rounded to 6 decimals (total_cost), so the tolerance is 1e-6 per turn item
    assert abs(sum(i["cost_usd"] for i in all_items) - expected) <= 1e-6 * len(all_items) + 1e-9
