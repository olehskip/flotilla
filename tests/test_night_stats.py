"""Usage by day and the stats tab's API (specs/flotilla-night.md D2)."""

import json
from datetime import datetime, timedelta, timezone

from board_fixtures import (MODEL, ZERO_TOKENS, assistant, at, fixture_f, rounded, text, tool_result, tool_use,
                            usage, user_prompt)
from inproc_fixtures import inproc  # noqa: F401
from conftest import needs_screen
from flotilla.usage.usage import transcript_usage
from night_helpers import new_session, wait_get

F_TOKENS = {"input": 16, "output": 45, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 200}


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


# ---- by_day of transcript_usage

def test_by_day_splits_fixture_f_across_midnight(tmp_path):
    """D2: F starting 15 s before midnight UTC: a1 and the Bash call (started before midnight) fall on the first day, b1, c1 and the Reads on the next."""
    t0 = "2026-11-14T23:59:45.000Z"
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", fixture_f(t0))))
    assert got.get("by_day") == {
        "2026-11-14": {"busy_s": 16.0, "model_s": 6.0, "tools_s": 10.0,
                       "tokens": {"input": 10, "output": 30, "cache_write_5m": 100, "cache_write_1h": 0,
                                  "cache_read": 0},
                       "cost_usd": 0.00114},
        "2026-11-15": {"busy_s": 15.0, "model_s": 11.0, "tools_s": 4.0,
                       "tokens": {"input": 6, "output": 15, "cache_write_5m": 0, "cache_write_1h": 0,
                                  "cache_read": 200},
                       "cost_usd": 0.000364},
    }


def test_by_day_of_fixture_f_on_one_day(tmp_path):
    """D2: F inside one UTC day has one by_day entry equal to its totals."""
    got = rounded(transcript_usage(write_jsonl(tmp_path / "f.jsonl", fixture_f())))
    assert got.get("by_day") == {"2026-11-15": {"busy_s": 31.0, "model_s": 17.0, "tools_s": 14.0, "tokens": F_TOKENS,
                                            "cost_usd": 0.001504}}


def test_by_day_empty_for_empty_file(tmp_path):
    """D2: an empty transcript has by_day {}."""
    f = tmp_path / "e.jsonl"
    f.write_text("")
    assert transcript_usage(f).get("by_day") == {}


# ---- /api/stats

def today():
    return datetime.now(timezone.utc).date()


def zero_day(day):
    return {"day": day, "busy_s": 0, "cost_usd": 0, "tokens": ZERO_TOKENS}


def extra_answer(t0, sid):
    """A prompt-less extra assistant message 5 s after F's last prompt: 10 input + 10 output tokens, cost 0.00024."""
    return [assistant(at(t0, 105), "x1", [text("more")], usage(10, 10, 0, 0), sid=sid)]


def grep_subagent(flotilla, sid, t0):
    """A subagent of the session with one Grep call of 30 s."""
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / "agent-g1.jsonl"
    write_jsonl(path, [user_prompt(at(t0, 300), "grep it", sid),
                       assistant(at(t0, 301), "g1", [tool_use("gu1", "Grep", {"pattern": "x"})], usage(1, 1, 0, 0),
                                 sid=sid),
                       tool_result(at(t0, 331), "gu1", sid)])


def two_sessions(flotilla, subagent=False):
    """w1 with F; w2 with F and one more answer (costlier); optionally a Grep subagent under w1."""
    flotilla.start_server()
    w1, f1 = new_session(flotilla)
    w2, f2 = new_session(flotilla)
    flotilla.fake_append(f"flotilla_{w1}", fixture_f(f1["loaded_ts"], f1["session_id"]))
    flotilla.fake_append(f"flotilla_{w2}", fixture_f(f2["loaded_ts"], f2["session_id"]) +
                     extra_answer(f2["loaded_ts"], f2["session_id"]))
    if subagent:
        grep_subagent(flotilla, f1["session_id"], f1["loaded_ts"])
    flotilla.wait_board(lambda b: all(b["sessions"][w]["usage"]["busy_s"] > 0 for w in (w1, w2)))
    return w1, w2


def wait_stats(flotilla, query, predicate):
    return wait_get(flotilla, f"/api/stats{query}", predicate)


@needs_screen
def test_stats_days_cover_the_range_oldest_first(flotilla):
    """D2: /api/stats?days=3 lists the last 3 UTC days oldest first, zeros on empty days, today's busy, cost and tokens."""
    flotilla.start_server()
    w1, f1 = new_session(flotilla)
    flotilla.fake_append(f"flotilla_{w1}", fixture_f(f1["loaded_ts"], f1["session_id"]))
    day = f1["loaded_ts"][:10]
    stats = wait_stats(flotilla, "?days=3", lambda s: s.get("days") and s["days"][-1].get("busy_s"))
    days = rounded(stats["days"])
    assert all(isinstance(d.get("messages"), int) for d in days), days
    assert [{k: v for k, v in d.items() if k != "messages"} for d in days] == [
        zero_day(str(today() - timedelta(days=2))), zero_day(str(today() - timedelta(days=1))),
        {"day": day, "busy_s": 31.0, "cost_usd": 0.001504, "tokens": F_TOKENS}]
    assert [d["messages"] for d in days[:2]] == [0, 0]


def test_stats_default_is_14_days(inproc):
    """D2: without days, /api/stats covers 14 days ending today."""
    inproc.start_server()
    days = inproc.get_json("/api/stats")["days"]
    assert [d["day"] for d in days] == [str(today() - timedelta(days=k)) for k in range(13, -1, -1)]


@needs_screen
def test_stats_sessions_by_cost(flotilla):
    """D2: sessions lists name, driver, cost, busy time and tokens for all time, cost descending."""
    w1, w2 = two_sessions(flotilla)
    stats = wait_stats(flotilla, "", lambda s: len(s.get("sessions", [])) == 2 and s["sessions"][0]["cost_usd"])
    assert rounded(stats["sessions"]) == [
        {"name": w2, "driver": "claude", "cost_usd": 0.001744, "busy_s": 36.0,
         "tokens": {"input": 26, "output": 55, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 200}},
        {"name": w1, "driver": "claude", "cost_usd": 0.001504, "busy_s": 31.0, "tokens": F_TOKENS}]


@needs_screen
def test_stats_tools_over_sessions_and_subagents(flotilla):
    """D2: tools sums calls and seconds over all sessions and subagents, seconds descending."""
    two_sessions(flotilla, subagent=True)
    stats = wait_stats(flotilla, "", lambda s: any(t.get("tool") == "Grep" for t in s.get("tools", [])))
    assert rounded(stats["tools"]) == [{"tool": "Grep", "calls": 1, "seconds": 30.0},
                                       {"tool": "Bash", "calls": 2, "seconds": 20.0},
                                       {"tool": "Read", "calls": 4, "seconds": 8.0}]


@needs_screen
def test_stats_models(flotilla):
    """D2: models gives tokens and cost per model over all sessions."""
    flotilla.start_server()
    w1, f1 = new_session(flotilla)
    w2, f2 = new_session(flotilla)
    flotilla.fake_append(f"flotilla_{w1}", fixture_f(f1["loaded_ts"], f1["session_id"]))
    t0, sid = f2["loaded_ts"], f2["session_id"]
    flotilla.fake_append(f"flotilla_{w2}", [user_prompt(at(t0, 0), "hi", sid),
                                    assistant(at(t0, 2), "s1", [text("ok")], usage(1000, 100, 0, 0),
                                              model="claude-sonnet-5-5", sid=sid)])
    stats = wait_stats(flotilla, "", lambda s: len(s.get("models", [])) >= 2)
    sonnet = {"input": 1000, "output": 100, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0}
    assert sorted(rounded(stats["models"]), key=lambda m: m["model"]) == [
        {"model": MODEL, "tokens": F_TOKENS, "cost_usd": 0.001504},
        {"model": "claude-sonnet-5-5", "tokens": sonnet, "cost_usd": 0.003}]
