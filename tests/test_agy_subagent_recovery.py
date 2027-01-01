"""Recover native Antigravity sends across hook disconnects and runner reloads."""

import asyncio
import json
import socket

import pytest
from acp_fake import acp_dir, acp_op, acp_sid_of, install_acp_fake
from board_fixtures import at
from conftest import needs_screen, wait_for
from ctl_fixtures import ctl  # noqa: F401
from sdk_fixtures import runner_request, sdk, start_runner  # noqa: F401
from test_agy_background_tasks import _await, agy_bg_env  # noqa: F401
from test_agy_subagent_bg import _prompt_texts
from test_agy_subagent_send import (
    FINISH,
    FRAME,
    ROUTE,
    board,  # noqa: F401
    children,
    hook,
    queue,
    receipts,
    send_event,
)
from test_agy_subagents_tab import (
    STATUS_DONE,
    STATUS_RUNNING,
    STEP_GENERIC,
    STEP_PLANNER_RESPONSE,
    _patch_runner_call,
    _write_sub_db,
    _write_sub_json,
)

from flotilla import control
from flotilla import sdk as delivery


def injected(*texts):
    """Build the expected native invocation response."""
    return {"injectSteps": [{"userMessage": text} for text in texts]}


def forward(text):
    """Frame a message for the parent of child a."""
    return f'<flotilla-forward to="a">{text}</flotilla-forward>'


@pytest.mark.parametrize(
    "event,target", [("PreInvocation", "a"), ("Stop", "a"), ("PreInvocation", "parent")]
)
def test_disconnected_hook_keeps_batch(agy_bg_env, event, target):  # noqa: F811
    """D16: close before dispatch and recover the whole batch on the next invocation."""
    env, home = agy_bg_env

    async def run():
        """Close synchronously so the server cannot reply before the disconnect."""
        async with children(agy_bg_env) as (drv, parent, events):
            if target == "parent":
                await drv.send("parent [tool_hold]", [])
                await _await(lambda: any(e.get("phase") == "tool" for e in events))
            await queue(drv, body="first")
            await queue(drv, body="second", sid="s2")
            if target == "parent":
                _write_sub_db(home, "a", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)])
                await _await(lambda: drv.running_subagents() == ["b"])
            recipient = parent if target == "parent" else "a"
            path = json.loads((acp_dir(env, parent) / "env.json").read_text())[
                "FLOTILLA_AGY_MIDTURN_SOCK"
            ]
            payload = {
                "hookEventName": event,
                "conversationId": recipient,
                "cwd": str(env.cwd),
            }
            if event == "Stop":
                payload.update(FINISH)
                payload = {"_hook": "Stop", "payload": payload}
            else:
                payload.update(
                    invocationNum=2, initialNumSteps=1, workspacePaths=[str(env.cwd)]
                )
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(path)
                client.sendall((json.dumps(payload) + "\n").encode())
            assert await hook(env, parent, "b") == {}
            assert receipts(events) == []
            texts = ("first", "second")
            expected = [forward(t) if target == "parent" else FRAME + t for t in texts]
            assert await hook(env, parent, recipient) == injected(*expected)
            assert await hook(env, parent, recipient) == {}
            kind = "subagent_forwarded" if target == "parent" else "subagent_delivered"
            assert [(e["type"], sid) for e in receipts(events) for sid in e["ids"]] == [
                (kind, "s1"),
                (kind, "s2"),
            ]

    asyncio.run(run())


def test_concurrent_hooks_consume_once(agy_bg_env):  # noqa: F811
    """D16: submit two complete requests before the server can dispatch either."""
    env, _ = agy_bg_env

    async def run():
        """Check both responses and the single receipt."""
        async with children(agy_bg_env) as (drv, parent, events):
            await queue(drv)
            path = json.loads((acp_dir(env, parent) / "env.json").read_text())[
                "FLOTILLA_AGY_MIDTURN_SOCK"
            ]
            clients = [await asyncio.open_unix_connection(path) for _ in range(2)]
            try:
                for _, writer in clients:
                    writer.write(
                        b'{"hookEventName":"PreInvocation","conversationId":"a","invocationNum":2,"initialNumSteps":1}\n'
                    )
                replies = [
                    json.loads(await asyncio.wait_for(reader.readline(), 3))
                    for reader, _ in clients
                ]
                assert [reply for reply in replies if reply] == [
                    injected(FRAME + "check α")
                ]
                assert replies.count({}) == 1
                assert receipts(events) == [
                    {"type": "subagent_delivered", "ids": ["s1"]}
                ]
            finally:
                for _, writer in clients:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(run())


def preserve(fixture, agents):
    """Seed queued sends in creation order as preserved by an outgoing runner."""
    server, _, bid = fixture
    for i, agent in enumerate(agents, 1):
        sid = f"s{i}"
        event = send_event(bid, at("2026-12-15T22:00:00.000Z", i), "hook", sid)
        server.log.append({**event, "agent": agent, "text": sid})
        server.reloaded_subagent_sends.add(sid)
    return server


def test_unreachable_oldest_blocks_only_its_child(board, monkeypatch):  # noqa: F811
    """D17: retry in order while another child progresses on the first poll."""
    server = preserve(board, "aab")
    attempts = []

    async def rpc(srv, session, request):
        """Lose the first connection before the runner accepts anything."""
        attempts.append((request["agent_id"], request["id"]))
        if attempts.count(("a", "s1")) == 1 and request["id"] == "s1":
            return None
        return {"ok": True, "via": "hook"}

    monkeypatch.setattr(delivery, "runner_call", rpc)
    asyncio.run(delivery.deliver_reloaded_subagent_sends(server))
    assert sorted(attempts) == [("a", "s1"), ("b", "s3")]
    asyncio.run(delivery.deliver_reloaded_subagent_sends(server))
    assert attempts[2:] == [("a", "s1"), ("a", "s2")]
    assert server.reloaded_subagent_sends == set()


@pytest.fixture
def replacement(sdk, monkeypatch):  # noqa: F811
    """Bridge the board's RPC boundary to a real isolated runner and fake ACP."""
    install_acp_fake(sdk)
    home = sdk.base / "native"
    home.mkdir()
    runner = start_runner(
        sdk,
        None,
        pre=("--driver", "antigravity"),
        env={"FLOTILLA_AGY_HOME": str(home), "FLOTILLA_AGY_DB_POLL_SECONDS": "0.05"},
    )
    try:
        parent = acp_sid_of(sdk, runner.sid)
        _write_sub_db(home, "a", [(1, STEP_GENERIC, STATUS_RUNNING)])
        _write_sub_json(home, parent, "a")

        def request(op, **fields):
            """Send a runner operation on a private Unix socket."""
            return runner_request(sdk, runner.sid, {"op": op, **fields})

        assert wait_for(lambda: "a" in request("tasks")["running"], 5)

        async def rpc(srv, session, message, *args, **kwargs):
            """Pass through the complete operation, including retry metadata."""
            return request(**message)

        _patch_runner_call(monkeypatch, rpc)
        monkeypatch.setattr(control, "runner_call", rpc)
        yield sdk, parent, home, request
    finally:
        runner.stop()


def invoke(env, parent, recipient):
    """Read the real plugin response recorded by fake ACP."""
    result = acp_op(
        env,
        parent,
        {
            "op": "pre_invocation",
            "conversationId": recipient,
            "invocationNum": 2,
            "initialNumSteps": 1,
        },
    )
    (call,) = result["calls"]
    return call["parsed"]


def finish_while_busy(home, request):
    """Keep the parent in a tool call while the child finishes."""
    assert request("send", id="u1", text="parent [tool_hold]")["ok"]
    assert wait_for(lambda: request("subscribe").get("phase") == "tool", 5)
    _write_sub_db(home, "a", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)])
    assert wait_for(lambda: request("tasks")["running"] == [], 5)


@needs_screen
@pytest.mark.parametrize("forwarding", [False, True])
@pytest.mark.parametrize("consumed", [False, True])
def test_lost_reply_does_not_duplicate_instruction(
    board,  # noqa: F811
    replacement,
    monkeypatch,
    forwarding,
    consumed,
):
    """D18: lose an acceptance and retry while held or awaiting a parent hook."""
    env, parent, home, request = replacement
    server = preserve(board, "a")
    attempts = []

    async def rpc(srv, session, message):
        """Drop only the first successful reply."""
        reply = request(**message)
        assert reply["ok"], reply
        attempts.append(message["id"])
        return None if len(attempts) == 1 else reply

    monkeypatch.setattr(delivery, "runner_call", rpc)
    asyncio.run(delivery.deliver_reloaded_subagent_sends(server))
    if forwarding:
        finish_while_busy(home, request)
    recipient = parent if forwarding else "a"
    expected = injected(forward("s1") if forwarding else FRAME + "s1")
    key = "subagent_forwarded" if forwarding else "subagent_delivered"
    if consumed:
        assert invoke(env, parent, recipient) == expected
        assert request("subscribe")[key] == ["s1"]
    asyncio.run(delivery.deliver_reloaded_subagent_sends(server))
    assert attempts == ["s1", "s1"]
    if not consumed:
        assert invoke(env, parent, recipient) == expected
    assert invoke(env, parent, recipient) == {}
    snapshot = request("subscribe")
    assert snapshot[key] == ["s1"]
    delivery.record_subagent_sends(server, ["s1"], True)
    delivery.record_subagent_sends(server, snapshot[key], not forwarding)
    assert server.log.board["subagent_sends"]["s1"]["state"] == "sent"


def test_fresh_send_after_lost_reply_has_distinct_id(board, monkeypatch):  # noqa: F811
    """D18: identical fresh text must not reuse an ambiguously accepted ID."""
    _, client, _ = board
    accepted = []

    async def rpc(srv, session, message, *args, **kwargs):
        """Record both accepted requests and lose the first reply."""
        if message["op"] == "tasks":
            return {"ok": True, "running": ["a", "b"], "background_tasks": []}
        assert message["op"] == "subagent_send"
        accepted.append(message["id"])
        return None if len(accepted) == 1 else {"ok": True, "via": "hook"}

    _patch_runner_call(monkeypatch, rpc)
    first, second = [
        client.post(f"{ROUTE}/a/send", json={"text": "same"}) for _ in range(2)
    ]
    assert first.status_code >= 400
    assert second.status_code == 200, second.text
    assert len(accepted) == 2 and accepted[0] != accepted[1]
    assert second.json()["id"] == accepted[1]


@needs_screen
@pytest.mark.parametrize("reload_again", [False, True])
def test_finished_child_retry_waits_for_parent(board, replacement, reload_again):  # noqa: F811
    """D19: forward only on acceptance and preserve unsent rows on another reload."""
    env, parent, home, request = replacement
    finish_while_busy(home, request)
    server = preserve(board, "aa")
    rows = server.log.board["subagent_sends"]
    asyncio.run(delivery.deliver_reloaded_subagent_sends(server))
    assert _prompt_texts(env, parent) == ["parent [tool_hold]"]
    if reload_again:
        session = server.log.board["sessions"]["p"]
        asyncio.run(control.stop_for_reload(server, "p", session, interrupt=True))
        assert server.reloaded_subagent_sends == {"s1", "s2"}
        assert [rows[s]["state"] for s in ("s1", "s2")] == ["queued", "queued"]
        assert _prompt_texts(env, parent) == ["parent [tool_hold]"]
    else:
        assert [rows[s]["state"] for s in ("s1", "s2")] == ["queued", "queued"]
        assert invoke(env, parent, parent) == injected(forward("s1"), forward("s2"))
        snapshot = request("subscribe")
        assert set(snapshot["subagent_forwarded"]) == {"s1", "s2"}
        delivery.record_subagent_sends(server, snapshot["subagent_forwarded"], False)
        assert [rows[s]["state"] for s in ("s1", "s2")] == ["forwarded", "forwarded"]


@needs_screen
def test_new_finished_child_send_still_uses_main(replacement):
    """D19: a new send to a finished child immediately reports the main route."""
    env, parent, home, request = replacement
    finish_while_busy(home, request)
    assert (
        request("subagent_send", agent_id="a", id="s3", text="fresh")["via"] == "main"
    )
    assert invoke(env, parent, parent) == injected(forward("fresh"))
