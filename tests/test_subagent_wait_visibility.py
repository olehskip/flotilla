"""Check native subagent waits in Doing, Agents and live driver scans."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from _driver_builders import _pb_task_details, write_steps
from acp_fake import acp_sid_of
from node_runner import run_node_eval
from test_agy_background_tasks import FRONTEND, _await, needs_node
from test_agy_background_tasks import agy_bg_env as agy_bg_env  # noqa: PLC0414
from test_agy_subagent_bg import _prompt_texts
from test_agy_subagents_tab import (
    FIXED_MTIME,
    FIXED_MTIME_ISO,
    _add_agy_session,
    _empty_tasks,
    _make_app,
    _patch_runner_call,
    _planner,
    _sub_db_path,
    _system_msg,
    _write_sub_json,
    _write_sub_transcript,
)
from test_auto_reload import _fake_link
from test_sessions_table import NODE_PREAMBLE
from test_starred import AUTH

from flotilla import control
from flotilla.drivers.antigravity import SUBAGENT_WAKE_PROMPT, AntigravityDriver

COMMAND = _pb_task_details(task_id="child/task-1", description="sleep 600")
DONE = (1, 15, 3, None)
SLEEP = (2, 132, 2, COMMAND)
UNKNOWN = (3, 132, 1, b"\xff")
COMPLETED = (4, 132, 3, _pb_task_details(description="echo finished"))


@pytest.fixture
def native(tmp_path, monkeypatch):
    """Build a fresh board with an optional live runner reporting the native child."""
    board, _, home = _make_app(tmp_path, monkeypatch)

    def setup(rows, *, live=True, running=True):
        """Install the child before the board first discovers its native files."""
        _, sid = _add_agy_session(
            board, tmp_path, "parent", acp_sid="acp", running=running
        )
        _write_sub_json(
            home, "acp", "child", role="Writer", type_name=None, mtime=FIXED_MTIME
        )
        db = write_steps(_sub_db_path(home, "child"), rows, wal_mode=True)
        link = _fake_link(0, session_id=sid)
        link.running_subagents = ["child"] if live else []
        if running:
            board.runners[sid] = link

        async def tasks(*args, **kwargs):
            """Reply to the runner tasks RPC with the same live membership."""
            return {
                **await _empty_tasks(*args, **kwargs),
                "running": link.running_subagents,
            }

        _patch_runner_call(monkeypatch, tasks)
        return board, db

    yield setup
    board.log.db.close()


@pytest.mark.parametrize(
    "tasks,count,command",
    [
        ([SLEEP], 1, "sleep 600"),
        ([SLEEP, UNKNOWN], 2, "sleep 600"),
        ([UNKNOWN], 1, ""),
    ],
)
def test_waiting_activity(native, tasks, count, command):
    """D6 D7 D8. Count active tasks, preserve identity and refresh on a WAL-only update."""
    board, db = native([DONE, *tasks, COMPLETED])
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        [agent] = asyncio.run(board.doing("parent"))["subagents"]
        assert (agent["id"], agent["description"], agent["since"]) == (
            "child",
            "Writer",
            FIXED_MTIME_ISO,
        )
        activity = agent["last_activity"] or {}
        assert {
            k: activity.get(k) for k in ("kind", "phase", "count", "input", "tool")
        } == {
            "kind": "idle",
            "phase": "background",
            "count": count,
            "input": command,
            "tool": None,
        }
        assert "tool" in activity and "since" in activity
        writer.execute("UPDATE steps SET status=3 WHERE task_details IS NOT NULL")
        writer.commit()
        [updated] = asyncio.run(board.doing("parent"))["subagents"]
        assert (updated["last_activity"] or {}).get("phase") != "background"


@pytest.mark.parametrize(
    "live,running,rows,expected",
    [
        (False, True, [DONE, SLEEP], "finished"),
        (False, True, [DONE, COMPLETED], "finished"),
        (False, True, [(1, None, 3, None)], "finished"),
        (False, False, [DONE, SLEEP], "finished"),
        (True, True, [DONE, SLEEP], "running"),
        (False, True, [SLEEP], "running"),
        (False, True, [DONE, SLEEP, (3, 132, 2, None)], "running"),
        (True, True, [DONE, SLEEP, (3, 132, 2, None)], "running"),
    ],
)
def test_native_fallback(native, live, running, rows, expected):
    """D6 D8 D9. Distinguish stale tasks from a live child and unfinished foreground work."""
    board, _ = native(rows, live=live, running=running)
    [agent] = asyncio.run(control.subagents(board, "parent"))
    assert (agent["id"], agent["state"]) == ("child", expected)
    agents = asyncio.run(board.doing("parent"))["subagents"]
    if not live:
        assert agents == []
    elif len(rows) == 3:
        [active] = agents
        assert (active["last_activity"] or {}).get("phase") != "background"


def test_live_wakeup_after_completion(agy_bg_env):
    """D6 D8. Wake the parent when the child finishes after its command ends."""
    env, home = agy_bg_env
    cfg = env.config()

    async def run():
        """Exercise driver polling with the isolated ACP fake."""
        driver = AntigravityDriver(lambda event: None)
        await driver.start(cfg)
        try:
            parent = acp_sid_of(env, cfg.session_id)
            db = write_steps(_sub_db_path(home, "child"), [DONE, SLEEP])
            _write_sub_json(home, parent, "child")
            await _await(lambda: driver.running_subagents() == ["child"])
            assert await driver.check_reload_work() == 1
            assert _prompt_texts(env, parent) == []
            write_steps(db, [DONE, (2, 132, 3, COMMAND)])
            assert await driver.check_reload_work() == 1
            assert _prompt_texts(env, parent) == []
            write_steps(db, [DONE, (2, 132, 3, COMMAND), (3, 15, 3, None)])
            await _await(
                lambda: (
                    driver.running_subagents() == []
                    and _prompt_texts(env, parent) == [SUBAGENT_WAKE_PROMPT]
                )
            )
        finally:
            await driver.stop()

    asyncio.run(run())


@needs_node
def test_waiting_words():
    """D6 D7. Show the count and optional command in generic activity text."""
    result = run_node_eval(
        NODE_PREAMBLE
        + """
const { activityParts } = loadModule(path.join(__dirname, "src/entities/sessions/activity.ts"));
console.log(JSON.stringify([[1, "sleep 600"], [2, "sleep 600"], [1, ""]].map(
  ([count, input]) => activityParts({kind:"idle", phase:"background", count, input, since:null, tool:null}, 0)?.words
)));
""",
        FRONTEND,
    )
    assert result.returncode == 0, result.stderr
    single, multiple, unknown = json.loads(result.stdout.strip().splitlines()[-1])
    assert unknown == "Waiting for 1 background task"
    assert unknown in single and "sleep 600" in single
    assert "Waiting for 2 background tasks" in multiple and "sleep 600" in multiple


@pytest.mark.parametrize(
    "state,reported,expected_open",
    [
        ("SUBAGENT_STATE_ALIVE", False, False),
        ("SUBAGENT_STATE_ALIVE", True, True),
        ("SUBAGENT_STATE_KILLED", True, False),
    ],
)
def test_historical_chat_tail(tmp_path, monkeypatch, state, reported, expected_open):
    """D8 D9. Open the waiting chat only for a reported child that is still alive."""
    board, client, home = _make_app(tmp_path, monkeypatch)
    try:
        _, sid = _add_agy_session(board, tmp_path, "parent", acp_sid="acp")
        link = _fake_link(0, session_id=sid)
        link.running_subagents = ["child"] if reported else []
        board.runners[sid] = link

        async def tasks(*args, **kwargs):
            """Return the same membership through the runner RPC."""
            return {
                **await _empty_tasks(*args, **kwargs),
                "running": link.running_subagents,
            }

        _patch_runner_call(monkeypatch, tasks)
        _write_sub_json(home, "acp", "child", state=state)
        _write_sub_transcript(
            home,
            "child",
            [_system_msg(1, "acp", "do work"), _planner(2, "All done.", 100, 20)],
        )
        write_steps(_sub_db_path(home, "child"), [DONE, SLEEP])
        response = client.get(
            "/api/sessions/parent/subagents/child/chat?limit=100", auth=AUTH
        )
        assert response.status_code == 200
        tail = response.json()["items"][-1]
        assert (tail["kind"], tail["open"]) == ("turn", expected_open)
    finally:
        board.log.db.close()
