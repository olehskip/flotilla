"""specs/flotilla-round2.md X1 (board context fill) and X2 (GET /api/sessions/<n>/doing)."""

import json
import os
import time

import pytest
from board_fixtures import assistant, text, tool_use, usage, user_prompt
from conftest import needs_screen, wait_for
from ctl_fixtures import new_idle, now_ts, start

from flotilla.lifecycle.doing import claude_context
from flotilla.lifecycle.transcripts import SessionTranscripts

pytestmark = needs_screen

MODELS = ["claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"]


def reply(ts, mid, u, model="claude-opus-5-5"):
    return assistant(ts, mid, [text("ok")], u, model=model)


# ---- X1: the transcript's context, used while the runner is not connected (round 4 D8 takes get_context_usage
# while it is; test_r4_serve covers that)

def transcript_context(tmp_path, records, subagent=None):
    """The context SessionTranscripts reads from a main transcript of these records (and a subagent's, if given)."""
    folder = tmp_path / "projects" / "x"
    folder.mkdir(parents=True)
    (folder / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    if subagent is not None:
        (folder / "s" / "subagents").mkdir(parents=True)
        (folder / "s" / "subagents" / "agent-a1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in subagent))
    transcripts = SessionTranscripts(tmp_path, "s")
    transcripts.update(None)
    return claude_context(transcripts.main.usage.last_usage)


def test_context_null_before_any_assistant_message(tmp_path):
    """X1: a transcript without an assistant message gives context null."""
    assert transcript_context(tmp_path, [user_prompt(now_ts(), "hi")]) is None


def test_context_from_last_assistant_usage(tmp_path):
    """X1: used is input + cache_read + cache_creation + output of the last assistant message; window 1,000,000 for
    claude-opus-5-5; pct is the percentage."""
    records = [reply(now_ts(), "m1", usage(1000, 1000, 48000, 200000)),
               reply(now_ts(), "m2", usage(10, 90, 100000, 399900))]
    assert transcript_context(tmp_path, records) == {"used": 500000, "window": 1000000, "pct": pytest.approx(50)}


@pytest.mark.parametrize("model", MODELS)
def test_context_window_of_every_current_model(tmp_path, model):
    """X1: every current model has a 1,000,000 window; pct is 100 * used / window rounded to 1 decimal."""
    records = [reply(now_ts(), "m1", usage(0, 0, 0, 100001), model=model)]
    assert transcript_context(tmp_path, records) == {"used": 100001, "window": 1000000, "pct": 10.0}


@pytest.mark.parametrize(("cr", "o", "pct"), [(123456, 0, 12.3), (123456, 600, 12.4)])
def test_context_pct_rounded_to_one_decimal(tmp_path, cr, o, pct):
    """X1: pct is rounded to 1 decimal: 123,456 of 1,000,000 gives 12.3, 123,456 + 600 gives 12.4."""
    assert transcript_context(tmp_path, [reply(now_ts(), "m1", usage(0, o, 0, cr))])["pct"] == pct


def test_context_unknown_model_has_null_window_and_pct(tmp_path):
    """X1: an unknown model gives used, with window and pct null."""
    records = [reply(now_ts(), "m1", usage(1, 2, 3, 4), model="claude-mystery-9")]
    assert transcript_context(tmp_path, records) == {"used": 10, "window": None, "pct": None}


def test_context_ignores_subagent_transcripts(tmp_path):
    """X1: only the main transcript counts: a later assistant message in a subagent transcript changes nothing."""
    records = [reply(now_ts(), "m1", usage(0, 0, 0, 100000))]
    subagent = [user_prompt(now_ts(), "check"), reply(now_ts(), "s1", usage(0, 0, 0, 900000))]
    assert transcript_context(tmp_path, records, subagent) == {"used": 100000, "window": 1000000,
                                                               "pct": pytest.approx(10)}


# ---- X2 doing

def doing(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/doing")


def task(tid, subject, status):
    return {"id": tid, "subject": subject, "description": f"about {subject}", "activeForm": f"Doing {subject}",
            "status": status, "blocks": [], "blockedBy": []}


def test_doing_tasks_in_numeric_order_skipping_dot_and_bad_files(ctl):
    """X2: tasks come from <claude home>/tasks/<sessionId>/<n>.json as {"id", "subject", "activeForm", "status"} in
    numeric id order; dot-files and malformed files are skipped; the files are not changed."""
    start(ctl)
    n, fake = new_idle(ctl)
    folder = ctl.claude_home / "tasks" / fake["session_id"]
    folder.mkdir(parents=True)
    files = {"10.json": task("10", "ship", "pending"), "2.json": task("2", "test", "in_progress"),
             "1.json": task("1", "plan", "completed")}
    for name, body in files.items():
        (folder / name).write_text(json.dumps(body))
    (folder / ".lock").write_text("")
    (folder / ".3.json").write_text(json.dumps(task("3", "hidden", "pending")))
    (folder / "4.json").write_text("{not json")
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    got = doing(ctl, n)
    assert got["tasks"] == [{"id": "1", "subject": "plan", "activeForm": "Doing plan", "status": "completed"},
                            {"id": "2", "subject": "test", "activeForm": "Doing test", "status": "in_progress"},
                            {"id": "10", "subject": "ship", "activeForm": "Doing ship", "status": "pending"}]
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_doing_without_tasks_folder(ctl):
    """X2 (and background-work BW8, background-tool D8, tracked-runs D3): with no tasks folder, tasks is []; the reply
    has activity, tasks, subagents, background_tasks, movable_tools, runs, watches and jobs."""
    start(ctl)
    n, _ = new_idle(ctl)
    got = doing(ctl, n)
    assert set(got) == {
        "activity", "tasks", "subagents", "background_tasks", "movable_tools", "runs", "watches", "jobs",
        "mcp_activity", "cache_warmth", "cold_cache_status", "auto_hibernate_status", "auto_reload_status",
    }
    for field in ("tasks", "subagents", "background_tasks", "movable_tools", "runs", "watches"):
        assert got[field] == []


def test_doing_activity_is_the_board_activity(ctl):
    """X2: activity is the current tool and its input, as the board's live activity has it."""
    start(ctl)
    n, _ = new_idle(ctl)
    ctl.fake_append(f"flotilla_{n}", [assistant(now_ts(), "m1", [tool_use("u1", "Bash", {"command": "npm test"})],
                                                usage(1, 1, 0, 0))])
    b = ctl.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("kind") == "tool")
    act = b["sessions"][n]["activity"]
    assert (act or {}).get("tool") == "Bash", act
    assert doing(ctl, n)["activity"] == act


def write_subagent(flotilla, sid, aid, records, age_s=0):
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    if age_s:
        t = time.time() - age_s
        os.utime(path, (t, t))
    return path


def test_doing_subagents_recent_with_description_and_activity(ctl):
    """X2: subagents written in the last 60 s are listed with id, the first line of the first prompt (at most 120
    characters) as description, and last_activity (the open tool, else null); one written 120 s ago is not."""
    start(ctl)
    n, fake = new_idle(ctl)
    sid = fake["session_id"]
    t = now_ts()
    long_line = "review the parser " + "x" * 200
    write_subagent(ctl, sid, "a1", [user_prompt(t, "check the tests\nand the docs"),
                                    assistant(t, "s1", [tool_use("t1", "Bash", {"command": "pytest -q"})],
                                              usage(1, 1, 0, 0))])
    write_subagent(ctl, sid, "b2", [user_prompt(t, long_line), assistant(t, "s2", [text("done")], usage(1, 1, 0, 0))])
    write_subagent(ctl, sid, "c3", [user_prompt(t, "old work")], age_s=120)
    subs = {s["id"]: s for s in wait_for(lambda: doing(ctl, n)["subagents"], 5) or []}
    assert sorted(subs) == ["a1", "b2"]
    assert (subs["a1"]["description"], subs["b2"]["description"]) == ("check the tests", long_line[:120])
    assert "Bash" in json.dumps(subs["a1"]["last_activity"]), subs["a1"]
    assert subs["b2"]["last_activity"] is None, subs["b2"]
    assert [set(s) >= {"id", "description", "last_activity", "since"} for s in subs.values()] == [True, True]


def test_doing_unknown_session_404(ctl):
    """X2 with the night ruling on /api/sessions/{name}/... routes: unknown session gives 404 unknown session <name>."""
    start(ctl)
    status, _, body = ctl.http("/api/sessions/nosuch/doing")
    assert (status, json.loads(body)) == (404, {"detail": "unknown session nosuch"})
