"""specs/background-work.md (BW1-BW8): track and expose a session's active background work."""

import asyncio
import json
import os
import socket
import threading
import time
import uuid

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from conftest import TS_RE, needs_screen, wait_for
from ctl_fixtures import events_of, post, start
from sdk_fixtures import (
    RunnerConn,
    emit,
    fake_op,
    runner_request,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    start_runner,
    task_message,
)
from test_r4_serve import Live, old_screen_session
from test_subagent_direct import fence, subscribe

from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import Driver
from flotilla.drivers.claude import ClaudeDriver


def _started(
    task_id: str,
    task_type: str | None = "local_agent",
    *,
    description: str = "task",
    tool_use_id: str | None = None,
    **data_extra,
) -> TaskStartedMessage:
    data = {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "description": description,
        "uuid": f"u-{task_id}",
        "session_id": "s1",
    }
    if task_type is not None:
        data["task_type"] = task_type
    if tool_use_id is not None:
        data["tool_use_id"] = tool_use_id
    data.update(data_extra)
    return TaskStartedMessage(
        subtype="task_started",
        data=data,
        task_id=task_id,
        description=description,
        uuid=f"u-{task_id}",
        session_id="s1",
        tool_use_id=tool_use_id,
        task_type=task_type,
    )


def _updated(task_id: str, patch: dict) -> TaskUpdatedMessage:
    data = {"type": "system", "subtype": "task_updated", "task_id": task_id, "patch": patch}
    return TaskUpdatedMessage(
        subtype="task_updated",
        data=data,
        task_id=task_id,
        patch=patch,
        status=patch.get("status"),
        session_id="s1",
        uuid=f"u-upd-{task_id}",
    )


def _notified(task_id: str, status: str = "completed") -> TaskNotificationMessage:
    data = {
        "type": "system",
        "subtype": "task_notification",
        "task_id": task_id,
        "status": status,
        "output_file": "",
        "summary": "done",
        "uuid": f"u-not-{task_id}",
        "session_id": "s1",
    }
    return TaskNotificationMessage(
        subtype="task_notification",
        data=data,
        task_id=task_id,
        status=status,
        output_file="",
        summary="done",
        uuid=f"u-not-{task_id}",
        session_id="s1",
    )


def _tool_call(tool_id: str, name: str, tool_input: dict, *, parent_tool_use_id: str | None = None) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id=tool_id, name=name, input=tool_input)],
        model="claude-opus-5-5",
        parent_tool_use_id=parent_tool_use_id,
    )


def _tool_result(
    tool_id: str,
    content: str,
    *,
    is_error: bool = False,
    parent_tool_use_id: str | None = None,
) -> UserMessage:
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=tool_id, content=content, is_error=is_error)],
        parent_tool_use_id=parent_tool_use_id,
    )


def _bg_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "background_tasks"]


def _wire_assistant(sid: str, tool_id: str, name: str, tool_input: dict) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": f"msg-{tool_id}",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}],
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
        "parent_tool_use_id": None,
        "session_id": sid,
        "uuid": str(uuid.uuid4()),
    }


def _wire_tool_result(sid: str, tool_id: str, content: str, *, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": is_error}],
        },
        "parent_tool_use_id": None,
        "session_id": sid,
        "uuid": str(uuid.uuid4()),
    }


def _wire_result(sid: str, text: str = "done") -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 5,
        "duration_api_ms": 4,
        "is_error": False,
        "num_turns": 1,
        "session_id": sid,
        "result": text,
        "usage": {
            "input_tokens": 3,
            "output_tokens": 5,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
        "total_cost_usd": 0.0,
        "uuid": str(uuid.uuid4()),
    }


# ---- BW1: Subagent isolation


def test_bw1_running_subagents_excludes_non_subagent_and_ambient_tasks():
    """BW1: ClaudeDriver.running_subagents() returns only subagent (None or local_agent) task ids; non-subagent and
    ambient tasks never enter running_agents or running_subagents()."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_none", None, description="subagent without type"))
        await drv.observe(_started("sub_local", "local_agent", description="subagent"))
        await drv.observe(_started("bash_1", "local_bash", description="sleep 10"))
        await drv.observe(_started("mon_mcp", "monitor_mcp", description="watch mcp"))
        await drv.observe(_started("mon_ws", "monitor_ws", description="watch ws"))
        await drv.observe(_started("cron_1", "cron", description="every 5m"))
        await drv.observe(_started("wf_1", "local_workflow", description="workflow"))
        await drv.observe(_started("amb_sub", "local_agent", description="ambient", ambient=True))
        await drv.observe(_started("dream_1", "dream", description="dreaming"))
        assert drv.running_agents == {"sub_none", "sub_local"}
        assert drv.running_subagents() == ["sub_local", "sub_none"]

    asyncio.run(run())


# ---- BW2: Background shell tasks


def test_bw2_background_shell_from_bash_tool_use_and_ends_on_notification():
    """BW2: local_bash with linked Bash ToolUseBlock and omitted is_backgrounded records a shell task with command,
    waits_for=None, started_at UTC ISO, emits background_tasks, and clears on TaskNotificationMessage."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_tool_call("tu_b1", "Bash", {"command": "until grep -q DONE run.log; do sleep 5; done"}))
        await drv.observe(
            _started(
                "b1",
                "local_bash",
                tool_use_id="tu_b1",
                description="fallback description",
            )
        )
        tasks = drv.background_tasks()
        assert len(tasks) == 1, tasks
        task = tasks[0]
        assert (task["id"], task["kind"], task["command"], task["waits_for"]) == (
            "b1",
            "shell",
            "until grep -q DONE run.log; do sleep 5; done",
            None,
        )
        assert TS_RE.match(task["started_at"]), task["started_at"]
        assert _bg_events(events) == [{"type": "background_tasks", "tasks": tasks}]

        await drv.observe(_notified("b1", "completed"))
        assert drv.background_tasks() == []
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

    asyncio.run(run())


def test_bw2_shell_command_fallbacks_and_explicit_is_backgrounded_true():
    """BW2: shell task command falls back from Bash ToolUseBlock input to data['command'] to description, and works
    with is_backgrounded=True."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _started(
                "b_data",
                "local_bash",
                description="desc fallback",
                is_backgrounded=True,
                command="python worker.py",
            )
        )
        await drv.observe(
            _started(
                "b_desc",
                "local_bash",
                description="run nightly backup",
            )
        )
        by_id = {t["id"]: t for t in drv.background_tasks()}
        assert by_id["b_data"]["command"] == "python worker.py"
        assert by_id["b_data"]["kind"] == "shell" and by_id["b_data"]["waits_for"] is None
        assert by_id["b_desc"]["command"] == "run nightly backup"
        assert by_id["b_desc"]["kind"] == "shell" and by_id["b_desc"]["waits_for"] is None

    asyncio.run(run())


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "stopped", "killed"])
def test_bw2_shell_ends_on_terminal_task_updated_not_non_terminal(terminal_status):
    """BW2: non-terminal TaskUpdatedMessage keeps the shell task active; terminal statuses remove it and emit."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("b1", "local_bash", command="sleep 60"))
        assert len(drv.background_tasks()) == 1
        before_count = len(_bg_events(events))

        await drv.observe(_updated("b1", {"status": "running"}))
        assert [t["id"] for t in drv.background_tasks()] == ["b1"]

        await drv.observe(_updated("b1", {"status": terminal_status}))
        assert drv.background_tasks() == []
        bg = _bg_events(events)
        assert len(bg) > before_count and bg[-1] == {"type": "background_tasks", "tasks": []}

    asyncio.run(run())


def test_bw2_background_tasks_sorted_by_started_at_then_id():
    """BW2: background_tasks() returns active tasks sorted by (started_at, id)."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("z_task", "local_bash", command="cmd z"))
        await drv.observe(_started("a_task", "local_bash", command="cmd a"))
        tasks = drv.background_tasks()
        assert len(tasks) == 2
        assert tasks == sorted(tasks, key=lambda t: (t["started_at"], t["id"]))

    asyncio.run(run())


# ---- BW3: Foreground to background promotion


def test_bw3_foreground_shell_promoted_by_task_updated_then_ends():
    """BW3: local_bash with is_backgrounded=False is omitted until TaskUpdatedMessage(patch['is_backgrounded']=True)
    promotes it (emitting background_tasks), then clears on terminal update or notification."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_tool_call("tu_fg", "Bash", {"command": "sleep 30"}))
        await drv.observe(
            _started(
                "fg1",
                "local_bash",
                tool_use_id="tu_fg",
                description="sleep",
                is_backgrounded=False,
            )
        )
        assert drv.background_tasks() == []
        assert drv.running_subagents() == []
        assert _bg_events(events) == []

        await drv.observe(_updated("fg1", {"is_backgrounded": True}))
        tasks = drv.background_tasks()
        assert len(tasks) == 1
        assert (tasks[0]["id"], tasks[0]["kind"], tasks[0]["command"], tasks[0]["waits_for"]) == (
            "fg1",
            "shell",
            "sleep 30",
            None,
        )
        assert TS_RE.match(tasks[0]["started_at"])
        assert _bg_events(events) == [{"type": "background_tasks", "tasks": tasks}]

        await drv.observe(_notified("fg1", "completed"))
        assert drv.background_tasks() == []
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

    asyncio.run(run())


def test_bw3_foreground_shell_ending_before_promotion_never_appears():
    """BW3: a foreground task that ends before promotion never enters background_tasks and cannot be promoted later."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("fg1", "local_bash", command="echo hi", is_backgrounded=False))
        await drv.observe(_notified("fg1", "completed"))
        assert drv.background_tasks() == []
        assert _bg_events(events) == []

        await drv.observe(_updated("fg1", {"is_backgrounded": True}))
        assert drv.background_tasks() == []
        assert _bg_events(events) == []

    asyncio.run(run())


# ---- BW4: Monitor watchers


def test_bw4_monitor_from_tool_use_command_and_ws():
    """BW4: Monitor ToolUseBlock on local_bash records kind='monitor', command from input['command'] or input['ws'],
    and waits_for from input['description']."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _tool_call("tu_m1", "Monitor", {"command": "tail -f app.log", "description": "ERROR line"})
        )
        await drv.observe(_started("m1", "local_bash", tool_use_id="tu_m1", description="fallback desc"))

        await drv.observe(
            _tool_call("tu_m2", "Monitor", {"ws": "wss://ws.test/jobs", "description": "job completion"})
        )
        await drv.observe(_started("m2", "local_bash", tool_use_id="tu_m2", description="ws desc"))

        by_id = {t["id"]: t for t in drv.background_tasks()}
        assert (by_id["m1"]["kind"], by_id["m1"]["command"], by_id["m1"]["waits_for"]) == (
            "monitor",
            "tail -f app.log",
            "ERROR line",
        )
        assert (by_id["m2"]["kind"], by_id["m2"]["command"], by_id["m2"]["waits_for"]) == (
            "monitor",
            "wss://ws.test/jobs",
            "job completion",
        )

    asyncio.run(run())


def test_bw4_monitor_from_data_kind_and_monitor_task_types():
    """BW4: data['kind']=='monitor' and task_type in ('monitor_mcp', 'monitor_ws') record kind='monitor', command
    from data['command']/data['url']/description, and waits_for from description (or None if empty)."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _started("m_data", "local_bash", description="queue empty", kind="monitor", command="watch q")
        )
        await drv.observe(_started("m_mcp", "monitor_mcp", description="MCP event", command="mcp://watch"))
        await drv.observe(_started("m_ws", "monitor_ws", description="", url="wss://stream.test"))

        by_id = {t["id"]: t for t in drv.background_tasks()}
        assert (by_id["m_data"]["kind"], by_id["m_data"]["command"], by_id["m_data"]["waits_for"]) == (
            "monitor",
            "watch q",
            "queue empty",
        )
        assert (by_id["m_mcp"]["kind"], by_id["m_mcp"]["command"], by_id["m_mcp"]["waits_for"]) == (
            "monitor",
            "mcp://watch",
            "MCP event",
        )
        assert (by_id["m_ws"]["kind"], by_id["m_ws"]["command"], by_id["m_ws"]["waits_for"]) == (
            "monitor",
            "wss://stream.test",
            None,
        )

    asyncio.run(run())


# ---- BW5: CronCreate / CronDelete


def test_bw5_cron_create_and_cron_delete_recurring():
    """BW5: non-error main-thread CronCreate ToolResultBlock records a cron task with command and '<cron> (recurring)';
    firing it does not remove it; CronDelete removes it and emits background_tasks."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _tool_call("tu_c1", "CronCreate", {"cron": "*/5 * * * *", "prompt": "check CI", "recurring": True})
        )
        assert drv.background_tasks() == []

        await drv.observe(_tool_result("tu_c1", "Scheduled recurring job c_abc12 (every 5 minutes)"))
        tasks = drv.background_tasks()
        assert len(tasks) == 1
        assert (tasks[0]["id"], tasks[0]["kind"], tasks[0]["command"], tasks[0]["waits_for"]) == (
            "c_abc12",
            "cron",
            "check CI",
            "*/5 * * * * (recurring)",
        )
        assert TS_RE.match(tasks[0]["started_at"])
        assert _bg_events(events) == [{"type": "background_tasks", "tasks": tasks}]

        # Recurring cron firing does not remove the job
        await drv.observe(UserMessage(content="[cron:c_abc12] check CI", parent_tool_use_id=None))
        assert [t["id"] for t in drv.background_tasks()] == ["c_abc12"]

        await drv.observe(_tool_call("tu_d1", "CronDelete", {"id": "c_abc12"}))
        await drv.observe(_tool_result("tu_d1", "Deleted job c_abc12"))
        assert drv.background_tasks() == []
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

    asyncio.run(run())


def test_bw5_cron_fallbacks_and_error_and_subagent_ignored():
    """BW5: error ToolResultBlock and subagent CronCreate are ignored; missing job id falls back to tool_use_id,
    missing prompt falls back to schedule, and missing cron gives '(one-shot)' / '(recurring)'."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _tool_call("tu_err", "CronCreate", {"cron": "* * * * *", "prompt": "fail", "recurring": True})
        )
        await drv.observe(_tool_result("tu_err", "invalid cron", is_error=True))

        await drv.observe(
            _tool_call(
                "tu_sub",
                "CronCreate",
                {"cron": "* * * * *", "prompt": "subagent", "recurring": True},
                parent_tool_use_id="sub_1",
            )
        )
        await drv.observe(
            _tool_result("tu_sub", "Scheduled recurring job sub_job", parent_tool_use_id="sub_1")
        )
        assert drv.background_tasks() == []
        assert _bg_events(events) == []

        await drv.observe(_tool_call("tu_fb", "CronCreate", {"cron": "0 * * * *", "recurring": True}))
        await drv.observe(_tool_result("tu_fb", "Created"))

        await drv.observe(_tool_call("tu_nocron", "CronCreate", {"prompt": "once", "recurring": False}))
        await drv.observe(_tool_result("tu_nocron", "Scheduled one-shot task once_1"))

        by_id = {t["id"]: t for t in drv.background_tasks()}
        assert (by_id["tu_fb"]["command"], by_id["tu_fb"]["waits_for"]) == ("0 * * * *", "0 * * * * (recurring)")
        assert (by_id["once_1"]["command"], by_id["once_1"]["waits_for"]) == ("once", "(one-shot)")

        # Error CronDelete does not remove
        await drv.observe(_tool_call("tu_derr", "CronDelete", {"id": "once_1"}))
        await drv.observe(_tool_result("tu_derr", "delete failed", is_error=True))
        assert set(by_id) == {"tu_fb", "once_1"}
        assert {t["id"] for t in drv.background_tasks()} == {"tu_fb", "once_1"}

    asyncio.run(run())


def test_bw5_one_shot_cron_removed_when_fired_by_id_or_prompt():
    """BW5: non-recurring (recurring=False) cron job is removed on main-thread UserMessage containing '[cron:<id>' or
    matching its prompt text, and emits background_tasks; subagent UserMessage does not remove it."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(
            _tool_call("tu_o1", "CronCreate", {"cron": "10 12 * * *", "prompt": "ping build", "recurring": False})
        )
        await drv.observe(_tool_result("tu_o1", "Scheduled one-shot task once_1"))
        await drv.observe(
            _tool_call("tu_o2", "CronCreate", {"cron": "15 12 * * *", "prompt": "summarize log", "recurring": False})
        )
        await drv.observe(_tool_result("tu_o2", "Scheduled one-shot task once_2"))
        assert [t["waits_for"] for t in drv.background_tasks()] == [
            "10 12 * * * (one-shot)",
            "15 12 * * * (one-shot)",
        ]

        # Subagent message must not clear main-thread one-shot cron
        await drv.observe(UserMessage(content="[cron:once_1] ping build", parent_tool_use_id="sub_1"))
        assert {t["id"] for t in drv.background_tasks()} == {"once_1", "once_2"}

        # Main-thread fire matching [cron:<id>
        await drv.observe(UserMessage(content="[cron:once_1] ping build", parent_tool_use_id=None))
        assert [t["id"] for t in drv.background_tasks()] == ["once_2"]
        assert _bg_events(events)[-1]["tasks"] == drv.background_tasks()

        # Main-thread fire matching exact prompt text
        await drv.observe(UserMessage(content="summarize log", parent_tool_use_id=None))
        assert drv.background_tasks() == []
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

    asyncio.run(run())


# ---- BW6: Ambient filtering, disconnect, and base Driver


@pytest.mark.parametrize(
    "task_type,extra",
    [
        ("local_bash", {"ambient": True}),
        ("local_agent", {"ambient": True}),
        ("dream", {}),
        ("auto_mode_scan", {}),
        ("local_memory_import", {}),
        ("post_turn_memory", {}),
    ],
)
def test_bw6_ambient_tasks_ignored(task_type, extra):
    """BW6: ambient tasks (data['ambient'] truthy or internal dream/auto_mode_scan/local_memory_import/post_turn_memory)
    are ignored completely."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("amb1", task_type, description="housekeeping", **extra))
        assert drv.background_tasks() == []
        assert drv.running_subagents() == []
        assert _bg_events(events) == []

    asyncio.run(run())


def test_bw6_claude_driver_disconnect_clears_and_emits_only_when_non_empty():
    """BW6: ClaudeDriver.disconnect() clears all tracked background/foreground tasks and emits empty background_tasks
    if and only if background tasks were active."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        # Foreground-only task: disconnect clears it and does NOT emit background_tasks
        await drv.observe(_started("fg1", "local_bash", command="sleep 10", is_backgrounded=False))
        await drv.disconnect()
        assert drv.background_tasks() == []
        assert _bg_events(events) == []
        await drv.observe(_updated("fg1", {"is_backgrounded": True}))
        assert drv.background_tasks() == []

        # Active background task + subagent + one-shot cron: disconnect clears all and emits empty
        await drv.observe(_started("sub1", "local_agent"))
        await drv.observe(_started("b1", "local_bash", command="sleep 20"))
        await drv.observe(_tool_call("tu_o", "CronCreate", {"cron": "0 0 * * *", "prompt": "p", "recurring": False}))
        await drv.observe(_tool_result("tu_o", "Scheduled one-shot task o1"))
        assert len(drv.background_tasks()) == 2
        assert drv.running_subagents() == ["sub1"]

        await drv.disconnect()
        assert drv.background_tasks() == []
        assert drv.running_subagents() == []
        assert _bg_events(events)[-1] == {"type": "background_tasks", "tasks": []}

        # One-shot cron fire after disconnect does nothing
        await drv.observe(UserMessage(content="[cron:o1] p", parent_tool_use_id=None))
        assert drv.background_tasks() == []

    asyncio.run(run())


def test_bw6_non_claude_drivers_inherit_empty_background_tasks():
    """BW6: Driver.background_tasks() defaults to [] and AntigravityDriver inherits it."""
    drv = AntigravityDriver(lambda _: None)
    assert drv.background_tasks() == []
    assert Driver.background_tasks(drv) == []


# ---- BW7: Runner & RunnerLink


@needs_screen
def test_bw7_runner_subscribe_tasks_and_live_events(sdk):
    """BW7: Runner.answer includes background_tasks on subscribe and tasks (preserving running); subscribers receive
    live background_tasks events on start, end, and restart/disconnect."""
    r = start_runner(sdk)
    c = subscribe(sdk, r.sid)
    try:
        sub_reply = c.request({"op": "subscribe"})
        assert sub_reply.get("background_tasks") == [], sub_reply

        tasks_reply = runner_request(sdk, r.sid, {"op": "tasks"})
        assert (tasks_reply.get("ok"), tasks_reply.get("running"), tasks_reply.get("background_tasks")) == (
            True,
            [],
            [],
        ), tasks_reply

        # Start 1 subagent and 1 background shell task
        task_message(sdk, r.sid, "task_started", "sub_1")
        emit(sdk, r.sid, _wire_assistant(r.sid, "tu_b1", "Bash", {"command": "tail -f run.log"}))
        task_message(
            sdk,
            r.sid,
            "task_started",
            "bash_1",
            task_type="local_bash",
            tool_use_id="tu_b1",
            description="tail",
        )
        ev = c.wait_line(lambda l: l.get("type") == "background_tasks" and len(l.get("tasks") or []) == 1, 10)
        assert ev is not None, c.lines
        task = ev["tasks"][0]
        assert (task["id"], task["kind"], task["command"], task["waits_for"]) == (
            "bash_1",
            "shell",
            "tail -f run.log",
            None,
        )

        # Late subscriber sees current background_tasks in subscribe reply
        c2 = RunnerConn(runner_sock(sdk, r.sid))
        try:
            sub2 = c2.request({"op": "subscribe"})
            assert sub2.get("background_tasks") == [task], sub2
        finally:
            c2.close()

        # tasks op returns both running subagents and background_tasks
        tasks_reply = runner_request(sdk, r.sid, {"op": "tasks"})
        assert (tasks_reply.get("ok"), tasks_reply.get("running"), tasks_reply.get("background_tasks")) == (
            True,
            ["sub_1"],
            [task],
        ), tasks_reply

        # Ending bash_1 emits empty background_tasks while keeping sub_1 in running
        task_message(sdk, r.sid, "task_notification", "bash_1", "completed")
        ev_end = c.wait_line(lambda l: l.get("type") == "background_tasks" and l.get("tasks") == [], 10)
        assert ev_end is not None, c.lines
        tasks_reply = runner_request(sdk, r.sid, {"op": "tasks"})
        assert (tasks_reply.get("running"), tasks_reply.get("background_tasks")) == (["sub_1"], []), tasks_reply

        # Restart triggers disconnect(), clearing an active background task and emitting []
        task_message(sdk, r.sid, "task_started", "bash_2", task_type="local_bash", description="sleep 99")
        assert c.wait_line(lambda l: l.get("type") == "background_tasks" and len(l.get("tasks") or []) == 1, 10)
        assert runner_request(sdk, r.sid, {"op": "restart"}, timeout=30).get("ok") is True
        assert c.wait_line(lambda l: l.get("type") == "background_tasks" and l.get("tasks") == [], 15) is not None
    finally:
        c.close()
        r.stop()


class _LegacySubscribeProxy:
    """Proxies a runner socket and strips background_tasks from subscribe replies to emulate an older runner."""

    def __init__(self, path, real):
        self.path, self.real = path, real
        self.subscribes = 0
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(str(path))
        os.chmod(path, 0o600)
        self.s.listen(16)
        self.s.settimeout(0.2)
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.running:
            try:
                conn, _ = self.s.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.connect(str(self.real))
            lock = threading.Lock()
            threading.Thread(target=self._pump, args=(conn, up, lock, False), daemon=True).start()
            threading.Thread(target=self._pump, args=(up, conn, lock, True), daemon=True).start()

    def _pump(self, src, dst, lock, strip_subscribe):
        buf = b""
        while True:
            try:
                chunk = src.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if strip_subscribe:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        msg = None
                    if isinstance(msg, dict) and msg.get("type") == "reply" and msg.get("op") == "subscribe":
                        self.subscribes += 1
                        msg.pop("background_tasks", None)
                        line = json.dumps(msg).encode()
                with lock:
                    try:
                        dst.sendall(line + b"\n")
                    except OSError:
                        break
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self):
        self.running = False
        self.s.close()


@needs_screen
def test_bw7_runner_link_compatible_with_old_runner_omitting_background_tasks(sdk):
    """BW7: RunnerLink accepts a subscribe reply without background_tasks (defaulting to []) and stays healthy."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert sdk.stop_server() == 0
    path = runner_sock(sdk, sid)
    real = path.with_name(f"{sid}-real")
    os.rename(path, real)
    proxy = _LegacySubscribeProxy(path, real)
    try:
        start(sdk)
        assert sdk.wait_session(n, {"running": True}, timeout=20).get("running") is True
        assert wait_for(lambda: proxy.subscribes >= 1, 20, 0.2), "serve did not subscribe to the runner"
        board = sdk.board()
        assert board["sessions"][n]["background_tasks"] == []
        assert post(sdk, f"/api/sessions/{n}/send", {"text": "ping"})[0] == 200
        assert wait_for(lambda: (sdk.board()["sessions"][n].get("status") == "idle"), 10, 0.2)
    finally:
        proxy.close()


# ---- BW7 & BW8: Server /api/board & /api/sessions/{name}/doing


@needs_screen
def test_bw7_bw8_serve_board_doing_live_historical_and_disconnect(sdk):
    """BW7, BW8: Server.board() and Server.doing(name) reflect live background_tasks (preserving status), publish
    updates on /live, return [] on historical ?at=, non-SDK sessions, and after runner disconnect."""
    scr_n = old_screen_session(sdk)
    start(sdk)
    n, sid = sdk_new(sdk)
    c = subscribe(sdk, sid)
    live = Live(sdk, n)
    try:
        assert live.resp.status == 200

        # Initial empty state for both SDK and screen session
        board0 = sdk.board()
        assert board0["sessions"][n]["background_tasks"] == []
        assert board0["sessions"][scr_n]["background_tasks"] == []
        doing0 = sdk.get_json(f"/api/sessions/{n}/doing")
        assert set(doing0) == {
            "activity", "tasks", "subagents", "background_tasks", "movable_tools", "runs", "watches", "jobs",
            "mcp_activity", "cache_warmth", "cold_cache_status", "auto_hibernate_status", "auto_reload_status",
        }
        assert doing0["background_tasks"] == []
        assert doing0["watches"] == []
        assert sdk.get_json(f"/api/sessions/{scr_n}/doing")["background_tasks"] == []

        # Start a monitor watcher and a cron job on the SDK session
        emit(
            sdk,
            sid,
            _wire_assistant(
                sid,
                "tu_m1",
                "Monitor",
                {"command": "until grep -q DONE run.log; do sleep 5; done", "description": "DONE in run.log"},
            ),
        )
        task_message(sdk, sid, "task_started", "mon_1", task_type="local_bash", tool_use_id="tu_m1")

        emit(
            sdk,
            sid,
            _wire_assistant(
                sid,
                "tu_c1",
                "CronCreate",
                {"cron": "*/10 * * * *", "prompt": "check queue", "recurring": True},
            ),
            _wire_tool_result(sid, "tu_c1", "Scheduled recurring job job_99"),
            _wire_result(sid),
        )
        fence(sdk, sid, c)

        def board_tasks():
            b = sdk.board()
            return b["sessions"][n].get("background_tasks") or []

        assert wait_for(lambda: len(board_tasks()) == 2, 10, 0.2), board_tasks()
        assert sdk.wait_session(n, {"status": "idle"}, timeout=10)["status"] == "idle"
        board_live = sdk.board()["sessions"][n]
        assert board_live["status"] == "idle"
        by_id = {t["id"]: t for t in board_live["background_tasks"]}
        assert (by_id["mon_1"]["kind"], by_id["mon_1"]["command"], by_id["mon_1"]["waits_for"]) == (
            "monitor",
            "until grep -q DONE run.log; do sleep 5; done",
            "DONE in run.log",
        )
        assert (by_id["job_99"]["kind"], by_id["job_99"]["command"], by_id["job_99"]["waits_for"]) == (
            "cron",
            "check queue",
            "*/10 * * * * (recurring)",
        )

        # Doing matches live board background_tasks
        assert sdk.get_json(f"/api/sessions/{n}/doing")["background_tasks"] == board_live["background_tasks"]

        # /live published background_tasks events
        assert wait_for(
            lambda: any(
                isinstance(d, dict) and d.get("type") == "background_tasks" and len(d.get("tasks") or []) == 2
                for d in live.data()
            ),
            10,
            0.2,
        ), live.data()

        # Runner disconnect (stop) clears RunnerLink.background_tasks to [] on board and doing
        assert post(sdk, f"/api/sessions/{n}/stop", timeout=30)[0] == 200
        assert sdk.wait_session(n, {"running": False}, timeout=15)["running"] is False
        assert sdk.board()["sessions"][n]["background_tasks"] == []
        assert sdk.get_json(f"/api/sessions/{n}/doing")["background_tasks"] == []
    finally:
        live.close()
        c.close()
