"""Usage of a transcript and of a session (D1-D5), prices (D4)."""

import json

import pytest

from board_fixtures import (MODEL, T0, ZERO_TOKENS, ZERO_USAGE, assistant, at, fixture_f, rounded,
                            session_with_subagents_expected, subagent_files, text, tool_result, tool_use,
                            usage, usage_f, user_prompt)
from flotilla.usage.prices import cost
from flotilla.usage.usage import UsageCounter, session_usage, transcript_usage


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def test_transcript_usage_of_fixture_f(tmp_path):
    """D1: transcript_usage(F) returns the exact times, tools, slowest calls, tokens and cost."""
    f = write_jsonl(tmp_path / "f.jsonl", fixture_f())
    assert rounded(transcript_usage(f)) == usage_f()


def test_open_tool_use_counts_call_but_no_seconds(tmp_path):
    """D2: a tool_use with no tool_result yet counts in calls, adds no seconds and is not in slowest."""
    records = fixture_f()[:3]  # prompt, a1 text, a1 Bash tool_use; no result yet
    f = write_jsonl(tmp_path / "f.jsonl", records)
    got = transcript_usage(f)
    assert got["tools"] == {"Bash": {"calls": 1, "seconds": 0}}
    assert (got["tools_s"], got["slowest"]) == (0, [])


def test_open_tool_use_next_to_closed_ones(tmp_path):
    """D2: in F without record 7 (u3 never answered), Read has 2 calls but only u2's 1 s, and u3 is not in slowest."""
    records = [r for i, r in enumerate(fixture_f(), 1) if i not in (7, 8, 9)]
    f = write_jsonl(tmp_path / "f.jsonl", records)
    got = rounded(transcript_usage(f))
    assert got["tools"] == {"Bash": {"calls": 1, "seconds": 10.0}, "Read": {"calls": 2, "seconds": 1.0}}
    assert got["tools_s"] == 11.0
    assert got["slowest"] == [{"tool": "Bash", "seconds": 10.0, "at": at(T0, 6)},
                              {"tool": "Read", "seconds": 1.0, "at": at(T0, 20)}]


def test_empty_file_gives_zero_usage(tmp_path):
    """D2: an empty file gives all numbers 0, empty tools, slowest and by_model, and cost_usd 0."""
    f = tmp_path / "empty.jsonl"
    f.write_text("")
    assert transcript_usage(f) == ZERO_USAGE


def test_missing_file_gives_zero_usage(tmp_path):
    """D2: a missing file gives all numbers 0, empty tools, slowest and by_model, and cost_usd 0."""
    assert transcript_usage(tmp_path / "nope.jsonl") == ZERO_USAGE


def test_unknown_model_has_null_cost(tmp_path):
    """D3: a model missing from the price table shows its tokens with cost_usd null, and the total cost is null."""
    records = fixture_f()[:2] + [
        assistant(at(T0, 8), "x1", [text("hi")], usage(7, 9, 0, 3), model="claude-unknown-9"),
    ]
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", records)))
    assert got["by_model"] == {
        MODEL: {"input": 10, "output": 20, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 0,
                "cost_usd": 0.00094},
        "claude-unknown-9": {"input": 7, "output": 9, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 3,
                             "cost_usd": None},
    }
    assert got["tokens"] == {"input": 17, "output": 29, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 3}
    assert got["cost_usd"] is None


def test_synthetic_records_are_ignored(tmp_path):
    """D3: records with model <synthetic> are ignored: F plus a synthetic record gives F's usage."""
    records = fixture_f()
    records.insert(8, assistant(at(T0, 31), "syn1", [text("API Error")], usage(1000, 1000, 0, 0), model="<synthetic>"))
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", records)))
    assert got == usage_f()


def test_wall_ignores_records_other_than_user_and_assistant(tmp_path):
    """D1 (+ Rulings): wall_s uses only user and assistant records; later attachment and queue records do not count."""
    records = fixture_f() + [
        {"type": "attachment", "timestamp": at(T0, 150), "attachment": {"type": "instructions", "files": []}},
        {"type": "queue-operation", "operation": "enqueue", "timestamp": at(T0, 160), "sessionId": "s",
         "content": "typed later"},
    ]
    records.insert(0, {"type": "attachment", "timestamp": at(T0, -20), "attachment": {"type": "instructions", "files": []}})
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", records)))
    assert got == usage_f()


def test_usage_without_cache_creation_object_is_5m_write(tmp_path):
    """D1 (+ Rulings): usage without a cache_creation object counts cache_creation_input_tokens as cache_write_5m."""
    records = [user_prompt(at(T0, 0), "hi"),
               assistant(at(T0, 2), "z1", [text("ok")], usage(1, 2, 50, 0)),
               assistant(at(T0, 4), "z2", [text("ok")], usage(1, 2, 30, 0, 10, 20))]
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", records)))
    assert got["tokens"] == {"input": 2, "output": 4, "cache_write_5m": 60, "cache_write_1h": 20, "cache_read": 0}


PRICES = {  # D4: input, output, cache read per million tokens
    "claude-opus-5-5": (4, 20, 0.20),
    "claude-opus-5": (5, 25, 0.50),
    "claude-opus-4-8": (5, 25, 0.50),
    "claude-opus-4-7": (5, 25, 0.50),
    "claude-opus-4-6": (5, 25, 0.50),
    "claude-sonnet-5-5": (2, 10, 0.10),
    "claude-sonnet-5": (2, 10, 0.20),
    "claude-sonnet-4-6": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1, 5, 0.10),
    "claude-fable-5-2": (8, 40, 0.20),
    "claude-fable-5-1": (10, 50, 0.25),
    "claude-fable-5": (10, 50, 1.00),
}
M = 1_000_000


def one(kind):
    return {**ZERO_TOKENS, kind: M}


@pytest.mark.parametrize("model", sorted(PRICES))
def test_price_table(model):
    """D4: per million tokens, input, output and cache read as listed; cache writes input x 1.25 (5 min) and x 2 (1 h)."""
    i, o, r = PRICES[model]
    got = [cost(model, one(k)) for k in ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")]
    assert got == [pytest.approx(v, abs=1e-9) for v in (i, o, r, i * 1.25, i * 2)]


def test_cost_example_rounded():
    """D4: cost of F's tokens on claude-opus-5-5 is 0.001504, rounded to 6 decimals."""
    tokens = {"input": 16, "output": 45, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 200}
    assert cost("claude-opus-5-5", tokens) == 0.001504


def test_cost_rounds_to_6_decimals():
    """D4: the cost is rounded to 6 decimals: 7 input tokens on claude-haiku-5-5 cost 0.0000007, shown as 0.000001."""
    assert cost("claude-haiku-5-5", {**ZERO_TOKENS, "input": 7}) == 0.000001


@pytest.mark.parametrize("model,base", [("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
                                        ("claude-opus-5-20260301", "claude-opus-5"),
                                        ("claude-opus-5-5-20261001", "claude-opus-5-5")])
def test_date_suffix_matches_base_id(model, base):
    """D4: a model id with a date suffix matches its base id."""
    tokens = {"input": 16, "output": 45, "cache_write_5m": 100, "cache_write_1h": 10, "cache_read": 200}
    assert cost(model, tokens) == cost(base, tokens)
    assert cost(model, tokens) is not None


def test_unknown_model_cost_is_none():
    """D3/D4: a model missing from the price table has no price."""
    assert cost("claude-unknown-9", one("input")) is None


# ---- D5 at the function level

def claude_home_with_subagents(tmp_path, sid="5e55"):
    home = tmp_path / "ch"
    project = home / "projects" / "-home-x-proj"
    write_jsonl(project / f"{sid}.jsonl", fixture_f())
    for aid, records in subagent_files().items():
        write_jsonl(project / sid / "subagents" / f"agent-{aid}.jsonl", records)
    return home, sid


def test_session_usage_with_subagents(tmp_path):
    """D5: session_usage gives the main transcript's usage, each subagent (by first record time, description cut to 120) and the total."""
    home, sid = claude_home_with_subagents(tmp_path)
    assert rounded(session_usage(home, sid)) == session_with_subagents_expected()


def test_session_usage_total_cost_null_if_a_part_is_null(tmp_path):
    """D5: the total cost is null if any part's cost is null (a subagent on an unpriced model)."""
    home, sid = claude_home_with_subagents(tmp_path)
    path = home / "projects" / "-home-x-proj" / sid / "subagents" / "agent-ccc.jsonl"
    write_jsonl(path, [user_prompt(at(T0, 300), "odd one"),
                       assistant(at(T0, 301), "sc1", [text("ok")], usage(1, 1, 0, 0), model="claude-unknown-9")])
    got = rounded(session_usage(home, sid))
    assert [s["id"] for s in got["subagents"]] == ["bbb", "aaa", "ccc"]
    assert got["subagents"][2]["cost_usd"] is None
    assert got["total"]["cost_usd"] is None
    assert got["total"]["by_model"]["claude-unknown-9"] == {
        "input": 1, "output": 1, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0, "cost_usd": None}
    assert got["total"]["by_model"][MODEL]["cost_usd"] == 0.00164


def test_session_usage_slowest_reranked_and_capped(tmp_path):
    """D5 / D1: the total's slowest is re-ranked across parts, longest first, at most 5 entries."""
    home, sid = claude_home_with_subagents(tmp_path)
    path = home / "projects" / "-home-x-proj" / sid / "subagents" / "agent-ddd.jsonl"
    recs = [user_prompt(at(T0, 400), "grep things")]
    for k, secs in enumerate((7, 12, 2)):
        start = 401 + 20 * k
        recs += [assistant(at(T0, start), f"sd{k}", [tool_use(f"g{k}", "Grep", {"pattern": "x"})], usage(1, 1, 0, 0)),
                 tool_result(at(T0, start + secs), f"g{k}")]
    write_jsonl(path, recs)
    got = rounded(session_usage(home, sid))
    assert got["total"]["slowest"] == [
        {"tool": "Grep", "seconds": 12.0, "at": at(T0, 421)},
        {"tool": "Bash", "seconds": 10.0, "at": at(T0, 6)},
        {"tool": "Grep", "seconds": 7.0, "at": at(T0, 401)},
        {"tool": "Read", "seconds": 3.0, "at": at(T0, 20)},
        {"tool": "Grep", "seconds": 2.0, "at": at(T0, 441)},
    ]
    assert got["total"]["tools"] == {"Bash": {"calls": 1, "seconds": 10.0}, "Read": {"calls": 2, "seconds": 4.0},
                                     "Grep": {"calls": 3, "seconds": 21.0}}


def test_session_usage_without_transcript(tmp_path):
    """D5: a session without a transcript has zero usage and no subagents."""
    home = tmp_path / "ch"
    (home / "projects" / "x").mkdir(parents=True)
    assert session_usage(home, "no-such-session") == {"session": ZERO_USAGE, "subagents": [], "total": ZERO_USAGE}


def test_sequential_assistant_blocks_count_model_time_once():
    """D4: count one continuous model interval across reasoning and answer blocks."""
    counter = UsageCounter()
    for record in (
        user_prompt(T0, "Explain the result"),
        {
            **assistant(
                at(T0, 1),
                "reasoning",
                [{"type": "thinking", "thinking": "Check the result."}],
                usage(0, 0, 0, 0),
            ),
            "sequentialModelTime": True,
        },
        {
            **assistant(at(T0, 2), "answer", [text("The result is correct.")], usage(0, 0, 0, 0)),
            "sequentialModelTime": True,
        },
    ):
        counter.add(record)
    result = counter.result()
    assert (result["model_s"], result["tools_s"], result["wall_s"]) == (2, 0, 2)


def test_sequential_assistant_blocks_exclude_tool_time():
    """D4: stop the model interval during a tool call and resume on its result."""
    counter = UsageCounter()
    for record in (
        user_prompt(T0, "Check the current directory"),
        {
            **assistant(at(T0, 1), "preamble", [text("Checking.")], usage(0, 0, 0, 0)),
            "sequentialModelTime": True,
        },
        {
            **assistant(
                at(T0, 2),
                "command",
                [tool_use("pwd", "Bash", {"command": "pwd"})],
                usage(0, 0, 0, 0),
            ),
            "sequentialModelTime": True,
        },
        tool_result(at(T0, 5), "pwd"),
        {
            **assistant(at(T0, 6), "answer", [text("Done.")], usage(0, 0, 0, 0)),
            "sequentialModelTime": True,
        },
    ):
        counter.add(record)
    result = counter.result()
    assert (result["model_s"], result["tools_s"], result["wall_s"]) == (3, 3, 6)
