"""specs/flotilla-round2.md J1-J2 (chat search, around and since) and H1 (GET /api/stats/hourly)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from board_fixtures import assistant, at, text, tool_result, tool_use, usage, user_prompt
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import new_idle, now_ts, start, user_blocks

pytestmark = [needs_screen, warm_serve]


def chat(flotilla, n, query):
    return flotilla.get_json(f"/api/sessions/{n}/chat?{query}")


def prompts(t0, count, word=lambda i: f"p{i}"):
    return [user_prompt(at(t0, i), word(i)) for i in range(count)]


def loaded(flotilla, n, count):
    """Wait until the session's chat has count items; return them all."""
    wait_for(lambda: len(chat(flotilla, n, "limit=1000")["items"]) == count, 10)
    items = chat(flotilla, n, "limit=1000")["items"]
    assert len(items) == count
    return items


# ---- J1 search

def test_search_matches_newest_first_with_full_list_index(ctl):
    """J1: q is a case-insensitive substring match on the text; matches are newest first, with index (the position in
    the full list), ts and kind."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    recs = [user_prompt(at(t0, 0), "look at the Parser"), user_prompt(at(t0, 1), "nothing here"),
            assistant(at(t0, 2), "a1", [text("the PARSER is fixed")], usage(1, 1, 0, 0)),
            user_prompt(at(t0, 3), "thanks")]
    ctl.fake_append(f"flotilla_{n}", recs)
    # the call of a1 is closed by "thanks" (a turn item at index 3); the indexes of the matches are the full list's
    loaded(ctl, n, 5)
    got = chat(ctl, n, "q=parser")
    assert [(m["index"], m["ts"], m["kind"]) for m in got["matches"]] == [(2, at(t0, 2), "assistant"),
                                                                          (0, at(t0, 0), "user")]
    assert chat(ctl, n, "q=zebra") == {"matches": []}


def test_search_covers_whole_conversation_and_caps_at_200(ctl):
    """J1: the search covers the whole conversation, not the loaded page: 250 matching items among 500 give the 200
    newest, newest first, with their full-list indexes."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", prompts(t0, 500, lambda i: f"needle {i}" if i % 2 else f"hay {i}"))
    loaded(ctl, n, 500)
    got = chat(ctl, n, "q=NEEDLE&limit=10")["matches"]
    assert [m["index"] for m in got] == list(range(499, 99, -2))
    assert len(got) == 200


def test_search_matches_tool_input_and_result(ctl):
    """J1: for tool items the search also looks at the input and the result."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(at(t0, 0), "go"),
        assistant(at(t0, 1), "a1", [tool_use("u1", "Bash", {"command": "grep FooBar src"})], usage(1, 1, 0, 0)),
        {**tool_result(at(t0, 2), "u1"), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "u1", "content": "found BazQux in a.py"}]}},
    ])
    loaded(ctl, n, 3)  # the user prompt, the tool, and the open turn item (the tail) after it
    by_input = chat(ctl, n, "q=foobar")["matches"]
    by_result = chat(ctl, n, "q=bazqux")["matches"]
    assert [(m["index"], m["kind"]) for m in by_input] == [(1, "tool")]
    assert [(m["index"], m["kind"]) for m in by_result] == [(1, "tool")]


def test_search_snippet_at_most_160_around_first_match(ctl):
    """J1: the snippet is at most 160 characters and holds the first match, also deep inside a long text."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    long_text = "a" * 1000 + " the Marker word " + "b" * 1000 + " marker again"
    ctl.fake_append(f"flotilla_{n}", [user_blocks(at(t0, 0), long_text)])
    loaded(ctl, n, 1)
    [m] = chat(ctl, n, "q=marker")["matches"]
    assert len(m["snippet"]) <= 160, m
    assert "the Marker word" in m["snippet"], m
    assert set(m) == {"index", "ts", "kind", "snippet"}


# ---- J2 around and since

def test_around_returns_page_centred_on_item(ctl):
    """J2: around=50&limit=11 returns items 45..55 with from 45."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", prompts(t0, 101))
    loaded(ctl, n, 101)
    got = chat(ctl, n, "around=50&limit=11")
    assert (got.get("from"), [i["text"] for i in got["items"]]) == (45, [f"p{i}" for i in range(45, 56)])


def test_since_starts_at_first_item_at_or_after(ctl):
    """J2: since=<ts> returns the page from the first item with ts at or after it, with from: an exact ts starts at
    that item, a time between items at the next one."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", prompts(t0, 101))
    loaded(ctl, n, 101)
    exact = chat(ctl, n, f"since={at(t0, 30)}&limit=5")
    between = chat(ctl, n, f"since={at(t0, 30.5)}&limit=5")
    assert (exact.get("from"), [i["text"] for i in exact["items"]]) == (30, [f"p{i}" for i in range(30, 35)])
    assert (between.get("from"), [i["text"] for i in between["items"]]) == (31, [f"p{i}" for i in range(31, 36)])


def test_since_later_than_every_item_returns_last_page(ctl):
    """J2: a since later than every item returns the last page, with from."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", prompts(t0, 101))
    loaded(ctl, n, 101)
    got = chat(ctl, n, f"since={at(t0, 3600)}&limit=5")
    assert (got.get("from"), [i["text"] for i in got["items"]]) == (96, [f"p{i}" for i in range(96, 101)])


# ---- H1 hourly

DAY = "2026-11-10"


def hour(h, minute=15):
    return f"{DAY}T{h:02d}:{minute:02d}:00.000Z"


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def hourly(flotilla, start_h, end_h, session=None, expect=200):
    """Hours start_h..end_h of DAY (to is the last millisecond of end_h, so the count does not depend on whether to is
    inclusive)."""
    q = f"from={DAY}T{start_h:02d}:00:00.000Z&to={DAY}T{end_h:02d}:59:59.999Z"
    if session:
        q += f"&session={session}"
    status, _, body = flotilla.http(f"/api/stats/hourly?{q}")
    assert status == expect, body[:300]
    return json.loads(body)


def write_subagent(flotilla, sid, aid, records):
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def session_records():
    """Hour 01: message m1 in two records (counted once: 10 in, 20 out, 30 cache write, 40 cache read), a string
    prompt, a text-block prompt and a tool result; hour 03: message m2 (1 in, 2 out)."""
    return [
        user_prompt(hour(1, 0), "first prompt"),
        assistant(hour(1, 1), "m1", [text("part one")], usage(10, 20, 30, 40)),
        assistant(hour(1, 1), "m1", [tool_use("t1", "Bash", {"command": "ls"})], usage(10, 20, 30, 40)),
        tool_result(hour(1, 2), "t1"),
        user_blocks(hour(1, 30), "second prompt"),
        assistant(hour(3, 0), "m2", [text("later")], usage(1, 2, 0, 0)),
    ]


def test_hourly_zero_filled_once_per_message_with_subagents_and_prompts(ctl):
    """H1: one item per UTC hour, oldest first, zeros for empty hours; tokens counted once per message.id, subagents
    included; prompts count the prompts typed into the session (main transcript), not tool results and not a
    subagent's prompt."""
    start(ctl)
    n, fake = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", session_records())
    write_subagent(ctl, fake["session_id"], "s1", [user_prompt(hour(3, 5), "sub task"),
                                                   assistant(hour(3, 6), "s1", [text("ok")], usage(100, 200, 0, 0))])
    wait_for(lambda: [h["input"] for h in hourly(ctl, 0, 5)["hours"]][1:4:2] == [10, 101], 10)
    hours = hourly(ctl, 0, 5)["hours"]
    assert [parse(h["hour"]) for h in hours] == [datetime(2026, 11, 10, i, tzinfo=timezone.utc) for i in range(6)]
    assert [set(h) for h in hours] == [{"hour", "input", "output", "cache_read", "cache_write", "cost_usd", "prompts"}] * 6
    counts = [(h["input"], h["output"], h["cache_read"], h["cache_write"], h["prompts"]) for h in hours]
    assert counts == [(0, 0, 0, 0, 0), (10, 20, 40, 30, 2), (0, 0, 0, 0, 0), (101, 202, 0, 0, 0), (0, 0, 0, 0, 0),
                      (0, 0, 0, 0, 0)]
    assert [h["cost_usd"] for h in hours if h["hour"] not in (hours[1]["hour"], hours[3]["hour"])] == [0, 0, 0, 0]


def test_hourly_cost_matches_usage(ctl):
    """H1: the hourly cost uses the same per-message numbers as the usage: the day's hours sum to the usage total's
    cost for that day."""
    start(ctl)
    n, fake = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", session_records())
    write_subagent(ctl, fake["session_id"], "s1", [user_prompt(hour(3, 5), "sub task"),
                                                   assistant(hour(3, 6), "s1", [text("ok")], usage(100, 200, 0, 0))])
    wait_for(lambda: hourly(ctl, 0, 23)["hours"][3]["input"] == 101, 10)
    day_cost = sum(h["cost_usd"] for h in hourly(ctl, 0, 23)["hours"])
    total = ctl.get_json(f"/api/sessions/{n}/usage")["total"]["by_day"][DAY]["cost_usd"]
    assert total > 0
    assert day_cost == pytest.approx(total, abs=1e-9)


def test_hourly_session_filter(ctl):
    """H1: session=<name> limits the reply to that session; without it, all sessions are summed."""
    start(ctl)
    a, _ = new_idle(ctl)
    b, _ = new_idle(ctl)
    ctl.fake_append(f"flotilla_{a}", [assistant(hour(2), "ma", [text("a")], usage(5, 0, 0, 0))])
    ctl.fake_append(f"flotilla_{b}", [assistant(hour(2), "mb", [text("b")], usage(7, 0, 0, 0))])
    wait_for(lambda: hourly(ctl, 2, 2)["hours"][0]["input"] == 12, 10)
    assert [hourly(ctl, 2, 2, s)["hours"][0]["input"] for s in (None, a, b)] == [12, 5, 7]


def test_hourly_range_cap(ctl):
    """H1: at most 24 x 62 = 1,488 hours: 62 days give 1,488 items, one hour more gives 409."""
    start(ctl)
    status, _, body = ctl.http("/api/stats/hourly?from=2026-09-01T00:00:00.000Z&to=2026-11-01T23:59:59.999Z")
    assert status == 200, body[:300]
    hours = json.loads(body)["hours"]
    assert (len(hours), parse(hours[0]["hour"]), parse(hours[-1]["hour"])) == (
        1488, datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 11, 1, 23, tzinfo=timezone.utc))
    status, _, _ = ctl.http("/api/stats/hourly?from=2026-09-01T00:00:00.000Z&to=2026-11-02T00:59:59.999Z")
    assert status == 409
    assert parse(hours[1]["hour"]) - parse(hours[0]["hour"]) == timedelta(hours=1)
