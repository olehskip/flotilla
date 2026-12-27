"""Board, delivery and driver contracts for native subagent spawning."""

import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager, closing

import pytest
from _driver_builders import CodexDriverEnv, running_driver
from acp_fake import acp_op, acp_op_async, acp_sid_of
from board_fixtures import at
from codex_fake import observations as codex_observations
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, events_of, post
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import SdkTools
from sdk_fixtures import (
    FakeServe,
    RunnerConn,
    fake_op,
    result_files,
    run_hook,
    runner_sock,
    sdk_new,
    start_runner,
)
from sdk_fixtures import sdk as sdk_fixture
from telegram_fixtures import buttons
from test_agy_permission_prompts import (
    _read_reply,
    _spec_permission_params,
    _wait_async,
)
from test_agy_subagent_send import agy_bg_env as agy_fixture
from test_agy_subagent_send import children
from test_antigravity_driver import DriverEnv
from test_codebase_memory import _parse_codex_c_args
from test_general_delegate import raw_answer, start_all
from test_guardrails import HEADERS, T0, _install_all_driver_fakes, _session_new
from test_live_link_connect import make_config, socket_of, subscribe_reply
from test_live_link_connect import remove_short_homes as cleanup_fixture
from test_overdue_actions import _make_app
from test_starred import AUTH, add_session
from test_telegram import (
    CHAT,
    TG_WAIT,
    deletes_for,
    delivered_id,
    expect_edit,
    link,
    saved_card,
    start_tg,
    wait_sent,
)
from test_telegram import tg as tg_fixture

from flotilla import log
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import NoQuestion
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.sdk import RunnerLink

sdk = sdk_fixture
tg = tg_fixture
agy_bg_env = agy_fixture
remove_short_homes = cleanup_fixture

MODES = ("allow", "ask", "off")
OFF = "Spawning native subagents is turned off for this session by the user."
DELEGATE_GUIDANCE = "Native subagents are disabled by board policy; use Flotilla's delegate(...) tool instead."
DETAILS = "\nRole: Audit\nType: reviewer\nPrompt: Check tests"
CLAUDE_ARGS = {"description": "Audit", "subagent_type": "reviewer", "prompt": "Check tests"}
AGY_ARGS = {"Role": "Audit", "SubagentType": "reviewer", "Prompt": "Check tests"}
OPTIONS = [
    {"optionId": "always", "kind": "allow_always", "name": "Allow forever"},
    {"optionId": "no-1", "kind": "reject_once", "name": "No"},
    {"optionId": "yes-1", "kind": "allow_once", "name": "Yes"},
]


def deny(reason=OFF):
    """Build the exact Claude hook refusal."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def endpoint(name):
    """Return the override URL."""
    return f"/api/sessions/{name}/native-spawn-settings"


def test_old_board_and_stopped_overrides(tmp_path, monkeypatch):
    """D1–D5. Preserve raw overrides, old defaults and history for stopped sessions."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    server.log.append({**_session_new("alpha", "a", str(tmp_path)), "role": "manager"})
    add_session(server, tmp_path, "beta", driver="antigravity", running=False, ts=at(T0, 1))
    add_session(server, tmp_path, "other", driver="codex", running=False, ts=at(T0, 3))
    count = len(server.log.events)
    settings = client.get("/api/settings", auth=AUTH).json()
    board = client.get("/api/board", auth=AUTH).json()
    assert "native_spawn" in settings and "native_spawn" in board
    assert settings["native_spawn"] == board["native_spawn"] == "allow"
    for driver, name in (("claude", "alpha"), ("antigravity", "beta"), ("codex", "other")):
        row = board["sessions"][name]
        assert row["native_spawn"] is None
        assert board["driver_capabilities"][driver]["native_spawn"] is True
        assert row["capabilities"]["native_spawn"] is True
    assert len(server.log.events) == count
    assert log.NAME_FIELDS["session_native_spawn_settings"] == ()
    from flotilla.safety.native_spawn import effective_mode

    for name, mode, expected in [
        (None, "ask", ("ask", "ask")),
        ("alpha", "allow", ("allow", "ask")),
        (None, "off", ("allow", "off")),
        ("alpha", None, ("off", "off")),
        ("alpha", "off", ("off", "off")),
        (None, "allow", ("off", "allow")),
    ]:
        body = {"native_spawn": mode}
        response = client.post(endpoint(name) if name else "/api/settings", json=body, auth=AUTH, headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.json() == (body if name else settings | body)
        event = server.log.events[-1]
        if name:
            assert (event["type"], event["session"], event["native_spawn"]) == (
                "session_native_spawn_settings",
                "a",
                mode,
            )
        else:
            assert (event["type"], event["key"], event["value"]) == ("setting", "native_spawn", mode)
        for current in (server.log.board, log.fold(server.log.events)):
            assert tuple(effective_mode(current, current["sessions"][n]) for n in ("alpha", "beta")) == expected


def test_rejected_settings_are_atomic(tmp_path, monkeypatch):
    """D4. Validate at both entry points without persisting invalid requests."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "alpha", running=False)
    add_session(server, tmp_path, "legacy", kind="screen")
    add_session(server, tmp_path, "other", driver="codex", running=False)
    before = list(server.log.events)
    for path in ("/api/settings", endpoint("alpha")):
        for bad in ("observe", "Allow", "", False, 0, [], {}):
            response = client.post(path, json={"native_spawn": bad}, auth=AUTH, headers=HEADERS)
            assert response.status_code == 422, (path, bad, response.text)
    for path, body in (("/api/settings", {"native_spawn": None}), (endpoint("alpha"), {})):
        assert client.post(path, json=body, auth=AUTH, headers=HEADERS).status_code == 422
    for name in ("missing", "legacy"):
        response = client.post(endpoint(name), json={"native_spawn": "ask"}, auth=AUTH, headers=HEADERS)
        assert response.status_code == (404 if name == "missing" else 409)
        assert response.json()["detail"] == (
            "unknown session missing"
            if name == "missing"
            else f"{name}: Native subagent spawning needs a supported runner session"
        )
    assert server.log.events == before
    response = client.post(endpoint("other"), json={"native_spawn": "ask"}, auth=AUTH, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"native_spawn": "ask"}
    for body in ({"native_spawn": "ask"}, {"auto_reload": True}):
        assert client.post("/api/settings", json=body, auth=AUTH, headers=HEADERS).json()["native_spawn"] == "ask"


@given(
    st.lists(
        st.one_of(
            st.tuples(st.just("board"), st.sampled_from(MODES)),
            st.tuples(st.sampled_from(("a", "b")), st.sampled_from((*MODES, None))),
        ),
        max_size=30,
    )
)
def test_replay_last_value_by_identity(changes):
    """D2–D3. Compare arbitrary policy histories with independent last-write state."""
    events = [_session_new("alpha", "a", "/alpha"), _session_new("beta", "b", "/beta", driver="antigravity")]
    values = {"board": "allow", "a": None, "b": None}
    for i, (target, value) in enumerate(changes, 1):
        values[target] = value
        event = (
            {"type": "setting", "key": "native_spawn", "value": value}
            if target == "board"
            else {"type": "session_native_spawn_settings", "session": target, "native_spawn": value}
        )
        events.append({**event, "ts": at(T0, i)})
    board = log.fold(events)
    assert board["settings"]["native_spawn"] == values["board"]
    from flotilla.safety.native_spawn import effective_mode

    for row in board["sessions"].values():
        raw = values[row["id"]]
        assert row["native_spawn"] == raw
        assert effective_mode(board, row) == (raw or values["board"])


@pytest.mark.parametrize("rollback", [True, False])
def test_switch_rename_and_reuse(rollback):
    """D3. Restore a stable override across driver switches and rollback."""
    events = [
        _session_new("alpha", "a", "/alpha"),
        {"type": "session_native_spawn_settings", "session": "a", "native_spawn": "ask", "ts": at(T0, 1)},
        {"type": "session_rename", "old": "alpha", "new": "renamed", "ts": at(T0, 2)},
        _session_new("alpha", "b", "/new", ts=at(T0, 3)),
    ]
    for i, (source, target, previous, sid) in enumerate(
        [
            ("claude", "codex", "conv-a", "codex-chat"),
            ("codex", "claude", "codex-chat", "conv-a" if rollback else "new-chat"),
        ],
        4,
    ):
        events.append(
            {
                "type": "session_driver",
                "ts": at(T0, i),
                "session": "a",
                "from_driver": source,
                "driver": target,
                "previous": previous,
                "session_id": sid,
                "model": None,
                "effort": None,
                "rollback": rollback and i == 5,
            }
        )
        rows = log.fold(events)["sessions"]
        assert rows["alpha"]["native_spawn"] is None
        assert (rows["renamed"]["driver"], rows["renamed"]["native_spawn"]) == (target, "ask")


@pytest.mark.parametrize("driver", ["claude", "antigravity"])
def test_launch_and_subscribe(sdk, driver):
    """D6–D8. Enforce launch mode before subscription and validate live setters."""
    from acp_fake import install_acp_fake

    install_acp_fake(sdk)
    runner = start_runner(sdk, env={"FLOTILLA_NATIVE_SPAWN": "off"}, pre=("--driver", driver))

    def check(mode):
        """Check the next tool through its registered hook."""
        if driver == "claude":
            assert run_hook(sdk, runner.sid, "PreToolUse", {"tool_name": "Task", "tool_input": {}})["outputs"] == [
                deny() if mode == "off" else {}
            ]
        else:
            result = acp_op(
                sdk, acp_sid_of(sdk, runner.sid), {"op": "pre_tool_use", "tool_name": "invoke_subagent"}
            )
            assert [r["parsed"] for r in result["calls"]] == [
                {"decision": "deny", "reason": DELEGATE_GUIDANCE} if mode == "off" else {"decision": "allow"}
            ]

    try:
        check("off")
        with closing(RunnerConn(runner_sock(sdk, runner.sid))) as conn:
            assert conn.request({"op": "subscribe"})["native_spawn"] == "off"
            check("off")
        with closing(RunnerConn(runner_sock(sdk, runner.sid))) as conn:
            assert conn.request({"op": "subscribe", "native_spawn": "allow"})["native_spawn"] == "allow"
            check("allow")
            assert conn.request({"op": "set_native_spawn", "mode": "off"}) == {
                "type": "reply",
                "op": "set_native_spawn",
                "ok": True,
            }
            for bad in ("bad", False, None, []):
                assert conn.request({"op": "set_native_spawn", "mode": bad}) == {
                    "type": "reply",
                    "op": "set_native_spawn",
                    "ok": False,
                    "error": f"invalid native spawn mode {bad!r}",
                }
            check("off")
    finally:
        runner.stop()


def assert_permission(question, tool, text):
    """Check the shared board permission contract."""
    assert question["kind"] == "permission"
    assert question["tool"] == tool
    assert question["id"] and question["ts"]
    [item] = question["questions"]
    assert item["question"] == text
    assert item["header"] == "Permission"
    assert item["multiSelect"] is item["allowOther"] is False
    assert [o["label"] for o in item["options"]] == ["Allow", "Deny"]


@pytest.mark.parametrize("guardrails", ["off", "observe", "ask"])
def test_claude_owner_child_and_reverse_answers(tmp_path, monkeypatch, guardrails):
    """D7–D8, D11–D13. Run registered hooks, isolate concurrent asks and never call the host."""
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    from flotilla.drivers.base import SessionConfig

    events = []
    drv = ClaudeDriver(events.append)
    drv.config = SessionConfig(
        session_id="test", cwd=str(tmp_path), serve_socket=tmp_path / "s.sock", flotilla_id="a"
    )
    drv.client = object()
    opts = drv.options()
    assert opts.permission_mode == "bypassPermissions"
    [matcher] = opts.hooks["PreToolUse"]
    [hook] = matcher.hooks
    assert getattr(drv, "native_spawn_mode", None) == "allow"
    drv.set_guardrails(guardrails)

    async def run():
        """Resolve the same tool IDs under different policies."""
        for child in ({}, {"agent_id": "nested"}):
            for mode in MODES:
                drv.set_native_spawn(mode)
                calls = []
                for name in ("Agent", "Task"):
                    payload = {"tool_name": name, "tool_input": CLAUDE_ARGS, **child}
                    if mode != "ask":
                        assert await asyncio.wait_for(hook(payload, "same", {}), 1) == (
                            deny() if mode == "off" else {}
                        )
                    else:
                        calls.append(asyncio.create_task(hook(payload, "same", {})))
                if not calls:
                    continue
                assert await _wait_async(lambda: len(drv.open_questions()) == 2)
                questions = {q["tool"]: q for q in drv.open_questions()}
                drv.set_native_spawn("off")
                assert await hook(payload, "next", {}) == deny()
                for name, choice in (("Task", "Deny"), ("Agent", "Allow")):
                    text = f"Spawn native subagent ({name})?" + DETAILS
                    q = questions[name]
                    assert_permission(q, name, text)
                    assert q["tool_use_id"] == "same"
                    await drv.answer(q["id"], {text: choice})
                assert await asyncio.gather(*calls) == [
                    {},
                    deny("Denied by user: Spawn native subagent (Task)?" + DETAILS),
                ]
        ids = [e["id"] for e in events if e["type"] == "question"]
        assert len(set(ids)) == len(ids) == 4
        assert sorted(e["id"] for e in events if e["type"] == "question_closed") == sorted(ids)
        assert drv.open_questions() == []

    with closing(FakeServe(drv.config.serve_socket)) as host:
        asyncio.run(run())
        assert host.requests == []


@pytest.mark.parametrize("guardrails", ["off", "observe", "ask"])
def test_acp_matching_and_stop_precedence(agy_bg_env, guardrails):
    """D9–D10, D13. Match exact tools and deny all stopped-child calls through the plugin."""
    env, _ = agy_bg_env

    async def run():
        """Exercise both payload shapes and the live socket with idle children."""
        async with children(agy_bg_env) as (drv, parent, events):
            assert getattr(drv, "native_spawn_mode", None) == "allow"
            drv.set_guardrails(guardrails)
            await drv.stop_subagent("a")
            for mode in MODES:
                drv.set_native_spawn(mode)
                for child in ("a", "b", parent):
                    for name, args in [
                        ("read_file", {}),
                        ("invoke_subagent", AGY_ARGS),
                        ("swarm", {"action": "add"}),
                        ("run_workflow", {}),
                    ]:
                        result = await asyncio.to_thread(
                            acp_op,
                            env,
                            parent,
                            {
                                "op": "pre_tool_use",
                                "conversationId": child,
                                "tool_name": name,
                                "args": args,
                                "tool_call_id": str(uuid.uuid4()),
                            },
                        )
                        expected = {"decision": "allow"}
                        if child == "a":
                            expected = {"decision": "deny", "reason": "Stopped by user from flotilla board."}
                        elif name != "read_file" and mode == "off":
                            expected = {
                                "decision": "deny",
                                "reason": DELEGATE_GUIDANCE if name == "invoke_subagent" else OFF,
                            }
                        elif name != "read_file" and mode == "ask":
                            expected = {
                                "decision": "force_ask",
                                "reason": f"Spawn native subagent ({name})?"
                                + (DETAILS if name == "invoke_subagent" else ""),
                            }
                        assert [c["parsed"] for c in result["calls"]] == [expected]
            drv.set_native_spawn("ask")
            for name, args in [
                ("swarm", {}),
                *(("swarm", {"action": a}) for a in ("Add", "list", "remove", None, False, [], {})),
                *(
                    (n, {})
                    for n in (
                        "Run invoke_subagent",
                        "invoke_subagent_v2",
                        "mcp__other__swarm",
                        "grep_search",
                        "read_file",
                    )
                ),
            ]:
                assert await drv._handle_pre_tool_use(
                    {"conversationId": parent, "tool_name": name, "tool_input": args}
                ) == {"decision": "allow"}
            for name in ("invoke_subagent", "run_workflow"):
                for fields in (
                    {},
                    {"tool_input": False},
                    {"tool_input": "bad"},
                    {"tool_input": {"Prompt": 1, "Role": [], "extra": "private"}},
                ):
                    assert await drv._handle_pre_tool_use(
                        {"conversationId": parent, "tool_name": name, **fields}
                    ) == {"decision": "force_ask", "reason": f"Spawn native subagent ({name})?"}
            for field in ("description", "instructions"):
                result = await drv._handle_pre_tool_use(
                    {
                        "conversationId": parent,
                        "tool_name": "run_workflow",
                        "tool_input": {field: "Review changes", "hidden": "private"},
                    }
                )
                assert result["decision"] == "force_ask"
                assert "Review changes" in result["reason"] and "private" not in result["reason"]
            assert [e for e in events if e["type"] == "question"] == []
            assert "b" in drv.running_subagents()

    asyncio.run(run())


def request_acp(env, sid, rid, tid, tool="invoke_subagent", options=OPTIONS):
    """Deliver an ACP permission request with independent request and tool IDs."""
    params = _spec_permission_params(
        sid, tool_call_id=tid, name=tool, title=f"Run {tool}", kind="other", raw_input={}, options=options
    )
    return acp_op_async(
        env, sid, {"op": "server_request", "id": rid, "method": "session/request_permission", "params": params}
    )


async def force_ask(drv, sid, tid, role="Audit"):
    """Request a one-shot approval without waiting for human input."""
    payload = {
        "conversationId": sid,
        "tool_name": "invoke_subagent",
        "tool_input": {"role": role, "subagent_type": "reviewer", "prompt": "Check tests", "ignore": "hidden"},
    }
    if tid is not None:
        payload["toolCallId"] = tid
    text = "Spawn native subagent (invoke_subagent)?" + DETAILS.replace("Audit", role)
    assert await asyncio.wait_for(drv._handle_pre_tool_use(payload), 1) == {
        "decision": "force_ask",
        "reason": text,
    }
    return text


@asynccontextmanager
async def spawn_approvals(tmp_path, monkeypatch):
    """Run the ACP fake with native Ask and ordinary permissions enabled."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events = []
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    try:
        drv.set_native_spawn("ask")
        yield drv, env, acp_sid_of(env, cfg.session_id), events
    finally:
        await drv.stop()


@pytest.mark.parametrize("first_tool", ["invoke_subagent", "read_file"])
def test_acp_duplicate_rpc_with_write(tmp_path, monkeypatch, first_tool):
    """D12. Cancel a spawn RPC collision without changing ordinary permission handling."""

    async def run():
        """Inject the duplicate at dispatch because the fake indexes reply waiters by RPC ID."""
        async with spawn_approvals(tmp_path, monkeypatch) as (drv, env, sid, events):
            if first_tool == "invoke_subagent":
                await force_ask(drv, sid, "first")
            path = request_acp(env, sid, 7, "first", first_tool)
            assert await _wait_async(drv.open_questions)
            [first] = drv.open_questions()
            write = _spec_permission_params(
                sid,
                tool_call_id="write",
                name="write_file",
                kind="edit",
                title="Write file",
                raw_input={"Path": "/work/result.txt"},
                options=OPTIONS,
            )
            await drv._on_server_request(7, "session/request_permission", write)
            if first_tool == "read_file":
                assert [q["id"] for q in drv.open_questions()] == ["first", "write"]
                assert not path.exists()
                return

            assert [q["tool"] for q in drv.open_questions()] == []
            assert (await asyncio.to_thread(_read_reply, path))["result"] == {"outcome": {"outcome": "cancelled"}}
            assert {"type": "question_closed", "id": first["id"], "reason": "cancelled"} in events
            for qid in (first["id"], "write"):
                with pytest.raises(NoQuestion):
                    await drv.answer(qid, {first["questions"][0]["question"]: "Allow"})

    asyncio.run(run())


@pytest.mark.parametrize("interleave_write", [False, True])
def test_acp_nameless_update_uses_pending_spawn_id(tmp_path, monkeypatch, interleave_write):
    """D9, D12. Match a nameless tool update by ID without consuming it for an explicit write."""

    async def run():
        """Keep the original prompt and offer only the provider's one-shot choices."""
        async with spawn_approvals(tmp_path, monkeypatch) as (drv, env, sid, _):
            text = await force_ask(drv, sid, "spawn")
            if interleave_write:
                write = request_acp(env, sid, 6, "spawn", "write_file")
                assert await _wait_async(lambda: drv.open_questions() or write.exists())
                [ordinary] = drv.open_questions()
                assert ordinary["tool"] == "write_file"
                item = ordinary["questions"][0]
                assert "Spawn native" not in item["question"]
                assert [o["optionId"] for o in item["options"]] == ["always", "no-1", "yes-1"]
                await drv.answer(ordinary["id"], {item["question"]: "No"})
                assert (await asyncio.to_thread(_read_reply, write))["result"]["outcome"] == {
                    "outcome": "selected",
                    "optionId": "no-1",
                }
            params = {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "spawn",
                    "kind": "other",
                    "title": "Run invoke_subagent",
                    "rawInput": {"Role": "Audit"},
                },
                "options": OPTIONS,
            }
            path = acp_op_async(
                env,
                sid,
                {"op": "server_request", "id": 8, "method": "session/request_permission", "params": params},
            )
            assert await _wait_async(lambda: drv.open_questions() or path.exists())
            [q] = drv.open_questions()
            assert [o["optionId"] for o in q["questions"][0]["options"]] == ["yes-1", "no-1"]
            assert_permission(q, "invoke_subagent", text)
            assert q["tool_use_id"] == "spawn"
            await drv.answer(q["id"], {text: "Allow"})
            assert (await asyncio.to_thread(_read_reply, path))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "yes-1",
            }

    asyncio.run(run())


async def acp_update_question(drv, env, sid, rid, update):
    """Send the provider's partial tool update without filling in missing fields."""
    params = {"sessionId": sid, "toolCall": update, "options": OPTIONS}
    path = acp_op_async(
        env, sid, {"op": "server_request", "id": rid, "method": "session/request_permission", "params": params}
    )
    assert await _wait_async(lambda: drv.open_questions() or path.exists())
    assert not path.exists(), json.loads(path.read_text())
    [question] = drv.open_questions()
    return question, path


@pytest.mark.parametrize(
    "tool, args, update",
    [
        (
            "invoke_subagent",
            {"Role": "Audit"},
            {"kind": "execute", "title": "Run invoke_subagent", "rawInput": {"Role": "Audit"}},
        ),
        ("swarm", {"action": "add"}, {"kind": "other", "name": "swarm", "title": "Run tool"}),
    ],
    ids=["nameless-execute", "swarm-without-raw-input"],
)
def test_acp_partial_update_preserves_spawn_approval(tmp_path, monkeypatch, tool, args, update):
    """D9, D12. Keep one-shot choices when a matching update omits the tool name or arguments."""

    async def run():
        """Correlate the provider update with the identified hook."""
        async with spawn_approvals(tmp_path, monkeypatch) as (drv, env, sid, _):
            call = {"name": tool, "toolCallId": "spawn", "args": args}
            hook = await drv._handle_pre_tool_use({"conversationId": sid, "toolCall": call})
            assert hook["decision"] == "force_ask"
            q, path = await acp_update_question(drv, env, sid, 12, {"toolCallId": "spawn", **update})
            assert [o["optionId"] for o in q["questions"][0]["options"]] == ["yes-1", "no-1"]
            assert_permission(q, tool, hook["reason"])
            assert q["tool_use_id"] == "spawn"
            await drv.answer(q["id"], {hook["reason"]: "Allow"})
            assert (await asyncio.to_thread(_read_reply, path))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "yes-1",
            }

    asyncio.run(run())


@pytest.mark.parametrize("pending_spawn", [False, True], ids=["ordinary", "anonymous-pending"])
def test_acp_identified_generic_permission_bypasses_anonymous_spawn(tmp_path, monkeypatch, pending_spawn):
    """D12. Leave the anonymous spawn pending while an unrelated identified request resolves."""

    async def run():
        """Verify both the ordinary permission reply and the later FIFO match."""
        async with spawn_approvals(tmp_path, monkeypatch) as (drv, env, sid, _):
            if pending_spawn:
                text = await force_ask(drv, sid, None)
            update = {"toolCallId": "unrelated", "kind": "other", "title": "Read settings"}
            q, path = await acp_update_question(drv, env, sid, 10, update)
            assert q["id"] == "unrelated"
            [item] = q["questions"]
            assert "Spawn native" not in item["question"]
            assert [o["optionId"] for o in item["options"]] == ["always", "no-1", "yes-1"]
            await drv.answer(q["id"], {item["question"]: "No"})
            assert (await asyncio.to_thread(_read_reply, path))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "no-1",
            }

            if not pending_spawn:
                return
            spawn = request_acp(env, sid, 11, None)
            assert await _wait_async(lambda: drv.open_questions() or spawn.exists())
            [pending] = drv.open_questions()
            assert_permission(pending, "invoke_subagent", text)
            await drv.answer(pending["id"], {text: "Allow"})
            assert (await asyncio.to_thread(_read_reply, spawn))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "yes-1",
            }

    asyncio.run(run())


def test_acp_swarm_without_action_keeps_ordinary_permission(tmp_path, monkeypatch):
    """D9, D12. A swarm call without add follows the ordinary permission flow."""

    async def run():
        """Check both the hook decision and the following ACP request."""
        async with spawn_approvals(tmp_path, monkeypatch) as (drv, env, sid, _):
            payload = {"conversationId": sid, "toolCall": {"name": "swarm", "toolCallId": "swarm", "args": {}}}
            assert await drv._handle_pre_tool_use(payload) == {"decision": "allow"}
            path = request_acp(env, sid, 9, "swarm", "swarm")
            assert await _wait_async(lambda: drv.open_questions() or path.exists())
            assert not path.exists(), json.loads(path.read_text())
            [q] = drv.open_questions()
            assert (q["id"], q["tool"]) == ("swarm", "swarm")
            item = q["questions"][0]
            assert "Spawn native" not in item["question"]
            assert [o["optionId"] for o in item["options"]] == ["always", "no-1", "yes-1"]
            await drv.answer(q["id"], {item["question"]: "Yes"})
            assert (await asyncio.to_thread(_read_reply, path))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "yes-1",
            }

    asyncio.run(run())


def test_acp_one_shot_correlation(tmp_path, monkeypatch):
    """D9, D11–D12. Preserve one-shot IDs, write reasons, FIFO isolation and cancellations."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    cfg.flotilla_id = "a"
    events = []
    drv = AntigravityDriver(events.append)

    def respond(req):
        """Return a distinct reason for the interleaved file write."""
        assert req["op"] == "guardrail_check" and req["tool"] == "write_file"
        return {
            "code": 0,
            "message": json.dumps(
                {"action": "ask", "rule": "cross_worktree_write", "reason": "writing into beta", "detail": {}}
            ),
        }

    async def run():
        """Use actual ACP server requests to observe permission outcomes."""
        await drv.start(cfg)
        try:
            sid = acp_sid_of(env, cfg.session_id)
            assert getattr(drv, "native_spawn_mode", None) == "allow"
            drv.set_native_spawn("ask")
            drv.set_guardrails("ask")
            texts = [await force_ask(drv, sid, str(i), role) for i, role in enumerate(("Audit", "Review"))]
            assert await drv._handle_pre_tool_use(
                {
                    "conversationId": sid,
                    "toolCall": {"name": "write_file", "args": {"Path": "/beta/x"}, "toolCallId": "w"},
                }
            ) == {"decision": "force_ask", "reason": "writing into beta"}
            paths = [
                request_acp(env, sid, "r0", "0"),
                request_acp(env, sid, "rw", "w", "write_file", None),
                request_acp(env, sid, "r1", "1"),
            ]
            assert await _wait_async(lambda: len(drv.open_questions()) == 3)
            qs = {q["tool_use_id"]: q for q in drv.open_questions()}
            assert len({q["id"] for q in qs.values()}) == 3
            drv.set_native_spawn("off")
            for tid, choice, path, oid in (
                ("1", "Deny", paths[2], "no-1"),
                ("w", "Deny", paths[1], "deny"),
                ("0", "Allow", paths[0], "yes-1"),
            ):
                q = qs[tid]
                text = q["questions"][0]["question"]
                if tid == "w":
                    assert text.startswith("Guardrail (cross_worktree_write): writing into beta\n")
                else:
                    assert_permission(q, "invoke_subagent", texts[int(tid)])
                    assert [o["optionId"] for o in q["questions"][0]["options"]] == ["yes-1", "no-1"]
                await drv.answer(q["id"], {text: choice})
                assert (await asyncio.to_thread(_read_reply, path))["result"] == {
                    "outcome": {"outcome": "selected", "optionId": oid}
                }
            drv.set_native_spawn("ask")
            fifo = [await force_ask(drv, sid, None, role) for role in ("First", "Second")]
            normal = request_acp(env, sid, "normal", "read", "read_file", None)
            assert await _wait_async(drv.open_questions)
            [q] = drv.open_questions()
            assert q["id"] == "read"
            text = q["questions"][0]["question"]
            assert "Spawn native" not in text
            await drv.answer(q["id"], {text: "Deny"})
            assert (await asyncio.to_thread(_read_reply, normal))["result"]["outcome"]["optionId"] == "deny"
            for i, text in enumerate(fifo):
                path = request_acp(env, sid, f"fifo{i}", None)
                assert await _wait_async(drv.open_questions)
                [q] = drv.open_questions()
                assert_permission(q, "invoke_subagent", text)
                await drv.answer(q["id"], {text: "Allow"})
                assert (await asyncio.to_thread(_read_reply, path))["result"]["outcome"]["optionId"] == "yes-1"
            await force_ask(drv, sid, "stale")
            await force_ask(drv, sid, "cancel")
            path = request_acp(env, sid, "cancel", "cancel")
            assert await _wait_async(drv.open_questions)
            [q] = drv.open_questions()
            await drv.interrupt()
            assert (await asyncio.to_thread(_read_reply, path))["result"] == {"outcome": {"outcome": "cancelled"}}
            assert drv.open_questions() == []
            with pytest.raises(NoQuestion):
                await drv.answer(q["id"], {q["questions"][0]["question"]: "Allow"})
            normal = request_acp(env, sid, "fresh", "stale", "read_file", None)
            assert await _wait_async(drv.open_questions)
            [q] = drv.open_questions()
            assert q["id"] == "stale"
            text = q["questions"][0]["question"]
            assert "Spawn native" not in text
            await drv.answer(q["id"], {text: "Deny"})
            assert (await asyncio.to_thread(_read_reply, normal))["result"]["outcome"]["optionId"] == "deny"
        finally:
            await drv.stop()

    with closing(FakeServe(cfg.serve_socket, reply=respond)) as host:
        asyncio.run(run())
        assert [r["tool"] for r in host.requests] == ["write_file"]


@pytest.mark.parametrize("tool_id", [None, "reused"], ids=["no-id", "reused-id"])
def test_late_acp_permission_cannot_claim_newer_spawn(tmp_path, monkeypatch, tool_id):
    """D12. Cancel a late permission instead of offering a newer task for approval."""
    import time

    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events = []
    drv = AntigravityDriver(events.append)

    async def run():
        """Delay the first ACP request until a second hook follows the expiry."""
        await drv.start(cfg)
        try:
            sid = acp_sid_of(env, cfg.session_id)
            drv.set_native_spawn("ask")
            await force_ask(drv, sid, tool_id, "Expired task")
            now = time.monotonic
            monkeypatch.setattr(time, "monotonic", lambda: now() + 60)
            await force_ask(drv, sid, tool_id, "Newer task")

            path = request_acp(env, sid, "late-rpc", tool_id)
            assert await _wait_async(lambda: path.exists() or drv.open_questions())
            assert [e["questions"][0]["question"] for e in events if e["type"] == "question"] == []
            assert (await asyncio.to_thread(_read_reply, path))["result"] == {"outcome": {"outcome": "cancelled"}}
        finally:
            await drv.stop()

    asyncio.run(run())


def test_acp_unsafe_metadata_cancels(tmp_path, monkeypatch):
    """D12. Never offer an ambiguous, stale or persistent approval."""
    import time

    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    drv = AntigravityDriver(lambda _: None)

    async def run():
        """Require one unambiguous hook and two valid one-shot choices."""
        await drv.start(cfg)
        try:
            sid = acp_sid_of(env, cfg.session_id)
            assert getattr(drv, "native_spawn_mode", None) == "allow"
            drv.set_native_spawn("ask")
            for i, options in enumerate(
                [
                    OPTIONS[:2],
                    OPTIONS[::2],
                    [OPTIONS[1], {"kind": "allow_once", "name": "ok"}],
                    [OPTIONS[2], {**OPTIONS[1], "optionId": ""}],
                    [OPTIONS[2], {**OPTIONS[1], "optionId": "yes-1"}],
                    OPTIONS,
                    OPTIONS,
                ]
            ):
                tid = f"unsafe-{i}"
                await force_ask(drv, sid, tid)
                if i == 5:
                    await force_ask(drv, sid, tid, "Different")
                if i == 6:
                    now = time.monotonic
                    monkeypatch.setattr(time, "monotonic", lambda now=now: now() + 60)
                path = request_acp(env, sid, tid, tid, options=options)
                assert (await asyncio.to_thread(_read_reply, path))["result"] == {
                    "outcome": {"outcome": "cancelled"}
                }
                assert drv.open_questions() == []
        finally:
            await drv.stop()

    asyncio.run(run())


@needs_screen
@pytest.mark.parametrize("driver", ["claude", "antigravity"])
def test_spawn_board_and_telegram(tg, monkeypatch, driver):
    """Supergroup D10. D1–D3, D6, D7, D11. Resolve either way, reject stale answers after reload and reuse tool IDs."""
    _install_all_driver_fakes(tg, monkeypatch)
    start_tg(tg)
    link(tg)
    assert post(tg, "/api/settings", {"native_spawn": "off"})[1]["native_spawn"] == "off"
    name, sid = sdk_new(tg, "--driver", driver, "--role", "manager", name="alpha")
    assert tg.get_json("/api/board")["sessions"][name]["native_spawn"] is None
    assert post(tg, endpoint(name), {"native_spawn": "ask"}) == (200, {"native_spawn": "ask"})
    tool = "Agent" if driver == "claude" else "invoke_subagent"
    text = f"Spawn native subagent ({tool})?" + DETAILS
    old = []
    for i, choice in enumerate(("Deny", "Allow", "Allow", "Deny")):
        if i == 1:
            assert cli(tg, "rename", name, "renamed").returncode == 0
            name = "renamed"
            for op in ("stop", "resume", "reload"):
                assert post(tg, f"/api/sessions/{name}/{op}", timeout=30)[0] == 200
                row = tg.wait_session(name, {"running": op != "stop"}, timeout=15)
                assert row["running"] is (op != "stop")
                assert row["native_spawn"] == "ask"
            sid = tg.wait_session(name, {"status": "idle"}, timeout=15)["session_id"]
        sent = len(tg.telegram.sent(CHAT))
        delivered = len(tg.telegram.delivered)
        before = len(events_of(tg, "user_alert"))
        if driver == "claude":
            previous = set(result_files(tg, sid))
            fake_op(
                tg,
                sid,
                {
                    "op": "hook",
                    "event": "PreToolUse",
                    "tool_use_id": "same",
                    "input": {"tool_name": tool, "tool_input": CLAUDE_ARGS, "agent_id": "nested"},
                },
                wait=False,
            )
        else:
            acp = acp_sid_of(tg, sid)
            result = acp_op(
                tg, acp, {"op": "pre_tool_use", "tool_name": tool, "args": AGY_ARGS, "tool_call_id": "same"}
            )
            assert result["calls"][-1]["parsed"] == {"decision": "force_ask", "reason": text}
            path = request_acp(tg, acp, "same-rpc", "same")

        def matches(message, name=name):
            """Identify this session's permission card."""
            return "[permission]" in message and name in message

        [card] = wait_sent(tg.telegram, matches, after=sent)
        assert card["params"]["message_thread_id"] == 202
        assert all(line in card["params"]["text"] for line in text.splitlines())
        assert [label for label, _ in buttons(card)] == ["Allow", "Deny"]
        mid = delivered_id(tg.telegram, matches, after=delivered)
        saved_card(tg, mid)
        [alert] = events_of(tg, "user_alert")[before:]
        assert alert["kind"] == "question"
        data = alert["data"]
        assert data["kind"] == "permission" and data["questions"][0]["question"] == text
        qid = data["driver_question_id"]
        answer = f"/api/sessions/{name}/questions/{qid}/answer"
        if old:
            prior, old_mid, callback = old[-1]
            assert qid not in [item[0] for item in old]
            assert (
                post(tg, f"/api/sessions/{name}/questions/{prior}/answer", {"answers": {text: "Allow"}})[0] == 404
            )
            tg.telegram.press(CHAT, old_mid, callback)
        old.append((qid, mid, dict(buttons(card))["Allow"]))
        if i % 2 == 0:
            tg.telegram.press(CHAT, mid, dict(buttons(card))[choice])
            outcome = f"Answered: {choice}"
        else:
            assert post(tg, answer, {"answers": {text: choice}}) == (200, {"id": qid, "answered": True})
            outcome = f"Answered on board: {choice}"
        expect_edit(tg.telegram, mid, card["params"]["text"] + "\n\n" + outcome)
        assert deletes_for(tg.telegram, mid) == []
        if driver == "claude":
            [path] = wait_for(
                lambda sid=sid, previous=previous: list(set(result_files(tg, sid)) - previous), TG_WAIT, 0.05
            )
            assert json.loads(path.read_text())["outputs"] == [
                {} if choice == "Allow" else deny("Denied by user: " + text)
            ]
        else:
            assert _read_reply(path)["result"] == {
                "outcome": {"outcome": "selected", "optionId": "yes-1" if choice == "Allow" else "no-1"}
            }
        assert wait_for(
            lambda alert=alert: any(e["id"] == alert["id"] for e in events_of(tg, "user_alert_resolved")),
            TG_WAIT,
            0.05,
        )


@needs_screen
def test_delegate_and_native_modes_are_independent(sdk, monkeypatch):
    """D1–D2, D6, D8, D13. Cross board and pinned delegation with every spawn mode."""
    start_all(sdk, monkeypatch)
    assert post(sdk, "/api/settings", {"native_spawn": "off"})[1]["native_spawn"] == "off"
    name, sid = sdk_new(sdk, "--role", "manager", name="alpha")
    beta, _ = sdk_new(sdk, "--role", "verifier", name="beta")
    assert sdk.board()["sessions"][beta]["native_spawn"] is None
    tools = SdkTools(sdk, sid)
    assert post(sdk, endpoint(name), {"native_spawn": "allow"})[0] == 200
    status, child = post(sdk, f"/api/sessions/{name}/agents", {"title": "Child", "driver": "claude"})
    assert status == 200, child
    row = sdk.wait_session(child["name"], {"running": True, "status": "idle"})
    assert row["native_spawn"] is None
    assert run_hook(sdk, row["session_id"], "PreToolUse", {"tool_name": "Agent", "tool_input": {}})["outputs"] == [
        deny()
    ]
    for board, pin in [(False, None), (True, False), (False, True), (True, None)]:
        assert post(sdk, "/api/settings", {"delegate_agy": board})[0] == 200
        assert post(sdk, f"/api/sessions/{name}/delegate-settings", {"delegate_agy": pin})[0] == 200
        for mode in MODES:
            assert post(sdk, endpoint(name), {"native_spawn": mode}) == (200, {"native_spawn": mode})
            if board if pin is None else pin:
                assert tools.call("delegate", prompt="independent", wait_seconds=12)["status"] == "done"
            else:
                assert raw_answer(sdk, name, "delegate", {"prompt": "blocked"}) == {
                    "code": 2,
                    "message": "delegating is off for this session (board Settings)",
                }
            if mode != "ask":
                assert run_hook(sdk, sid, "PreToolUse", {"tool_name": "Agent", "tool_input": {}})["outputs"] == [
                    deny() if mode == "off" else {}
                ]
            else:
                for tool in (
                    "TaskOutput",
                    "TaskStop",
                    "TaskCreate",
                    "Read",
                    "mcp__tools__Agent",
                    "mcp__Task__call",
                ):
                    assert (
                        run_hook(sdk, sid, "PreToolUse", {"tool_name": tool, "tool_input": {}})["callbacks"] == []
                    )
    assert [a for a in events_of(sdk, "user_alert") if a["kind"] in ("guardrail", "question")] == []


@pytest.mark.parametrize("driver", [ClaudeDriver, AntigravityDriver, CodexDriver])
def test_setter_before_ready_and_during_turn(tmp_path, driver, remove_short_homes):
    """D6–D7. Accept setters independently of readiness and the delivery lock."""
    from test_typing_status import SocketWriter

    from flotilla.drivers.base import SessionConfig
    from flotilla.runner import Runner

    async def run():
        """Check acknowledgement against the actual driver state."""
        cfg = make_config(tmp_path)
        runner = Runner(
            cfg,
            driver,
            SessionConfig(session_id=str(uuid.uuid4()), cwd=str(tmp_path), serve_socket=tmp_path / "serve.sock"),
        )
        assert not runner.ready.is_set()
        assert getattr(runner.driver, "native_spawn_mode", None) == "allow"
        async with runner.lock:
            for mode in ("off", "ask"):
                reply = await asyncio.wait_for(runner.answer({"op": "set_native_spawn", "mode": mode}, None), 1)
                assert reply["ok"] is True
                assert runner.driver.native_spawn_mode == mode
                runner.ready.set()
        writer = SocketWriter(lambda _: None)
        assert (await runner.answer({"op": "subscribe", "native_spawn": "off"}, writer))["native_spawn"] == "off"
        assert runner.driver.native_spawn_mode == "off"

    asyncio.run(run())


@pytest.mark.parametrize(
    "driver,modern", [("claude", True), ("antigravity", True), ("claude", False), ("codex", False), ("codex", True)]
)
def test_link_confirmation_and_reconnect(tmp_path, monkeypatch, remove_short_homes, driver, modern):
    """D5–D6. Gate setters on subscription, reconcile races, retry failures and deduplicate."""
    import inspect

    server, client, _ = _make_app(make_config(tmp_path).home, monkeypatch)
    (server.config.state / "run").mkdir(exist_ok=True)
    stable, sid = add_session(server, tmp_path, "alpha", driver=driver)
    server.log.append({"type": "setting", "key": "native_spawn", "value": "off"})
    server.log.append({"type": "session_native_spawn_settings", "session": stable, "native_spawn": "ask"})

    async def run():
        """Capture wire messages at a real Unix socket with delayed replies."""
        subscriptions = asyncio.Queue()
        pushes = asyncio.Queue()

        async def handler(reader, writer):
            """Expose subscription and setter replies to the scenario."""
            try:
                while line := await reader.readline():
                    request = json.loads(line)
                    op = request["op"]
                    if op in ("subscribe", "set_native_spawn"):
                        future = asyncio.get_running_loop().create_future()
                        queue = subscriptions if op == "subscribe" else pushes
                        await queue.put((request, future, writer))
                        reply = await future
                    else:
                        reply = {"type": "reply", "op": op, "ok": True, "context": None}
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
            finally:
                writer.close()

        async def reconcile():
            """Run the public reconciliation entry point."""
            result = server.push_native_spawn()
            if inspect.isawaitable(result):
                await result

        def change(mode):
            """Change only the relevant stable override."""
            server.log.append({"type": "session_native_spawn_settings", "session": stable, "native_spawn": mode})

        async with await asyncio.start_unix_server(handler, path=socket_of(server.config, sid)) as listener:
            link = RunnerLink(server, sid)
            server.runners[sid] = link
            try:
                request, ack, connection = await asyncio.wait_for(subscriptions.get(), 3)
                assert request["native_spawn"] == "ask"
                assert callable(getattr(server, "push_native_spawn", None))
                change(None)
                ack.set_result(subscribe_reply() | ({"native_spawn": "ask"} if modern else {}))
                assert await _wait_async(lambda: link.connected)
                await reconcile()
                row = client.get("/api/board", auth=AUTH).json()["sessions"]["alpha"]
                assert row["capabilities"].get("native_spawn", False) is modern
                if not modern:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(pushes.get(), 0.15)
                    return
                for mode, ok in (("off", True), ("allow", False), ("off", True)):
                    req, reply, _ = await asyncio.wait_for(pushes.get(), 3)
                    assert req == {"op": "set_native_spawn", "mode": mode}
                    if mode == "allow":
                        change("off")
                        await reconcile()
                    reply.set_result({"type": "reply", "op": "set_native_spawn", "ok": ok})
                    await asyncio.sleep(0.05)
                    if mode == "off" and ok and server.log.board["sessions"]["alpha"]["native_spawn"] is None:
                        change("allow")
                    await reconcile()
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(pushes.get(), 0.15)
                change("allow")
                await reconcile()
                pending, late, _ = await asyncio.wait_for(pushes.get(), 3)
                assert pending["mode"] == "allow"
                connection.close()
                assert await _wait_async(lambda: not link.connected)
                change("ask")
                link.wake()
                request, ack, _ = await asyncio.wait_for(subscriptions.get(), 4)
                assert request["native_spawn"] == "ask"
                ack.set_result(subscribe_reply() | {"native_spawn": "ask"})
                assert await _wait_async(lambda: link.connected)
                late.set_result({"type": "reply", "op": "set_native_spawn", "ok": True})
                await asyncio.sleep(0.05)
                change("allow")
                await reconcile()
                req, reply, _ = await asyncio.wait_for(pushes.get(), 3)
                assert req["mode"] == "allow"
                reply.set_result({"type": "reply", "op": "set_native_spawn", "ok": True})
            finally:
                listener.close_clients()
                link.stop()
                await asyncio.gather(link.task, return_exceptions=True)

    asyncio.run(run())


def test_override_pills_and_dirty_keys():
    """D5, D14, D16. Show explicit supported overrides only and save only changed fields."""
    from test_ui_polish import SESSION_SETTINGS_TS, _run_node

    result = _run_node(
        """
const mod = createTsSandbox().loadTs(ARGS.file);
const base = { native_spawn: null, capabilities: {native_spawn: true} };
const pinned = {...base, native_spawn: 'allow'};
console.log(JSON.stringify({
  pills: [base, pinned, {...pinned, native_spawn: 'ask'}, {...pinned, native_spawn: 'off'},
          {...pinned, capabilities: {}}, {...pinned, capabilities: {native_spawn:false}}].map(row => mod.activeOverridePills(row)),
  pin: mod.changedSettingKeys(base,pinned),
  reset: mod.changedSettingKeys(pinned,base),
  same: mod.changedSettingKeys(pinned,{...pinned}),
  unrelated: mod.changedSettingKeys(pinned,{...pinned,guardrails:'ask'})
}));
""",
        {"file": str(SESSION_SETTINGS_TS)},
    )
    expected = [[{"key": "native_spawn", "label": f"Subagents: {mode}"}] for mode in MODES]
    assert result["pills"] == [[], *expected, [], []]
    assert len(result["pin"]) == 1 and result["pin"] == result["reset"]
    assert result["same"] == []
    assert result["unrelated"] == ["guardrails"]


@needs_screen
@pytest.mark.parametrize("driver", ["claude", "antigravity"])
def test_busy_live_push(sdk, monkeypatch, driver):
    """D2, D6–D9. Change the effective policy mid-turn without a restart or guardrail question."""
    from sdk_fixtures import runner_request

    start_all(sdk, monkeypatch)
    name, sid = sdk_new(sdk, "--driver", driver)
    assert post(sdk, "/api/settings", {"guardrails": "ask", "native_spawn": "allow"})[1]["native_spawn"] == "allow"
    assert post(sdk, f"/api/sessions/{name}/send", {"text": "work [hold]"})[0] == 200
    assert wait_for(lambda: runner_request(sdk, sid, {"op": "status"}).get("busy"), 10, 0.05)
    assert post(sdk, "/api/settings", {"native_spawn": "off"})[0] == 200

    def denied():
        """Observe delivery without assuming that saving waits for the runner."""
        if driver == "claude":
            return run_hook(
                sdk, sid, "PreToolUse", {"tool_name": "Agent", "tool_input": CLAUDE_ARGS, "agent_id": "nested"}
            )["outputs"] == [deny()]
        response = acp_op(
            sdk, acp_sid_of(sdk, sid), {"op": "pre_tool_use", "tool_name": "run_workflow", "args": {}}
        )
        return [r["parsed"] for r in response["calls"]] == [{"decision": "deny", "reason": OFF}]

    assert wait_for(denied, 5, 0.05)
    assert runner_request(sdk, sid, {"op": "status"})["busy"] is True
    assert [e for e in events_of(sdk, "user_alert") if e["kind"] in ("guardrail", "question")] == []
    if driver == "claude":
        fake_op(sdk, sid, {"op": "release"})
    else:
        acp_op(sdk, acp_sid_of(sdk, sid), {"op": "release"})


def test_native_spawn_documentation():
    """D17. Publish the wire names, runner upgrade and UI placement in the project docs."""
    from conftest import REPO

    api = (REPO / "docs/api.md").read_text()
    for name in ("native_spawn", "session_native_spawn_settings", "native-spawn-settings", "set_native_spawn"):
        assert name in api
    docs = [(REPO / f"docs/{name}.md").read_text().lower() for name in ("behaviour", "drivers", "design")]
    for doc in docs:
        assert re.search(r"native_spawn|spawn.{0,30}subagent|subagent.{0,30}spawn", doc)
    assert any(
        "reload" in paragraph and "runner" in paragraph and "spawn" in paragraph
        for doc in docs
        for paragraph in doc.split("\n\n")
    )
    panel = (REPO / "frontend/docs/panel-ui.md").read_text().lower()
    assert any("subagents" in paragraph and "details" in paragraph for paragraph in panel.split("\n\n"))


def test_acp_disconnect_cancels_child_approval(agy_bg_env):
    """D9, D11–D12. Match the idle child by tool ID and close its permission on disconnect."""
    env, _ = agy_bg_env

    async def run():
        """End the fake process while its child's permission is still open."""
        async with children(agy_bg_env) as (drv, parent, events):
            assert getattr(drv, "native_spawn_mode", None) == "allow"
            drv.set_native_spawn("ask")
            text = await force_ask(drv, "b", "child-tool")
            request_acp(env, parent, "child-rpc", "child-tool")
            assert await _wait_async(drv.open_questions)
            [q] = drv.open_questions()
            assert_permission(q, "invoke_subagent", text)
            acp_op(env, parent, {"op": "exit", "code": 1}, wait=False)
            assert await _wait_async(lambda: any(e.get("type") == "error" and e.get("ended") for e in events))
            assert drv.open_questions() == []
            assert [e for e in events if e["type"] == "question_closed"] == [
                {"type": "question_closed", "id": q["id"], "reason": "cancelled"}
            ]

    asyncio.run(run())


@pytest.mark.parametrize("mode", MODES)
def test_codex_native_spawn_launch_flags(tmp_path, monkeypatch, mode):
    """Disable both Codex multi-agent features when per-spawn consent is unavailable."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    driver = CodexDriver(lambda _: None)
    driver.set_native_spawn(mode)

    async def run():
        """Read the actual configuration received by the fake app-server."""
        async with running_driver(driver, env.config()):
            [start] = codex_observations(env, "app-server-starts")
            features = _parse_codex_c_args(start["argv"]).get("features", {})
            for feature in ("multi_agent", "multi_agent_v2"):
                if mode == "allow":
                    assert feature not in features
                else:
                    assert features[feature] is False

    asyncio.run(run())


@pytest.mark.parametrize("tool", ["invoke_subagent", "define_subagent"])
def test_antigravity_native_spawn_off_directs_to_delegate(tool):
    """Give the same delegation guidance for creating and calling subagents."""
    driver = AntigravityDriver(lambda _: None)
    driver.set_native_spawn("off")
    result = asyncio.run(driver._handle_pre_tool_use({"toolCall": {"name": tool, "args": AGY_ARGS}}))
    assert result == {"decision": "deny", "reason": DELEGATE_GUIDANCE}
