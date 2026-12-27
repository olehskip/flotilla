"""Native Antigravity child messages and soft stop, D1–D13."""

import asyncio
import json
import os
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from acp_fake import acp_dir, acp_op, acp_requests, acp_sid_of
from board_fixtures import assistant, at, tool_use, usage
from hypothesis import example, given
from hypothesis import strategies as st
from test_agy_background_tasks import _await, agy_bg_env  # noqa: F401
from test_agy_midturn_queue import _make_delegate_client, _plugin_dir, _run_agents_node
from test_agy_subagent_bg import _prompt_texts
from test_agy_subagents_tab import (
    AUTH,
    MODEL,
    STATUS_DONE,
    STATUS_RUNNING,
    STEP_GENERIC,
    STEP_PLANNER_RESPONSE,
    _add_agy_session,
    _make_app,
    _patch_runner_call,
    _system_msg,
    _write_sub_db,
    _write_sub_json,
    _write_sub_transcript,
    needs_node,
)
from test_antigravity_driver import DriverEnv
from test_auto_reload import _fake_link

from flotilla import control, sdk
from flotilla.drivers.antigravity import AntigravityDriver, AntigravityTranscripts
from flotilla.drivers.base import DriverError

FRAME = "Message from the user, sent to you from the flotilla board while you work: "
FINISH = {"continuationActive": False, "terminationReason": "NO_TOOL_CALL"}
ROUTE = "/api/sessions/p/subagents"


async def hook(env, parent, child, event="PreInvocation", *, unset=False, **fields):
    """Run the registered plugin command with the ACP process's socket."""
    folder = _plugin_dir(env.home)
    config = json.loads((folder / "hooks.json").read_text())["flotilla-midturn"]
    assert len(config.get(event, [])) == 1, event
    entry = config[event][0]
    (command,) = entry.get("hooks", [entry])
    process_env = dict(os.environ)
    key = "FLOTILLA_AGY_MIDTURN_SOCK"
    if unset:
        process_env.pop(key, None)
    else:
        process_env[key] = json.loads((acp_dir(env, parent) / "env.json").read_text())[
            key
        ]
    payload = {"hookEventName": event, "cwd": str(env.cwd), **fields}
    if child is not None:
        payload["conversationId"] = child
    if event == "PreInvocation":
        payload.update(
            invocationNum=2, initialNumSteps=1, workspacePaths=[str(env.cwd)]
        )
    result = await asyncio.to_thread(
        subprocess.run,
        ["/bin/sh", "-c", command["command"]],
        cwd=folder,
        env=process_env,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=7,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@asynccontextmanager
async def children(pair):
    """Start an idle fake ACP parent and discover two live children."""
    env, home = pair
    events = []
    drv = AntigravityDriver(events.append)
    cfg = env.config()
    await drv.start(cfg)
    try:
        parent = acp_sid_of(env, cfg.session_id)
        for child in ("a", "b"):
            _write_sub_json(home, parent, child)
        await _await(lambda: sorted(drv.running_subagents()) == ["a", "b"])
        yield drv, parent, events
    finally:
        await drv.stop()


def receipts(events):
    """Return only the message events in emission order."""
    return [
        e for e in events if e["type"] in ("subagent_delivered", "subagent_forwarded")
    ]


async def queue(drv, child="a", body="check α", sid="s1"):
    """Require a running child's send to be held for its own hook."""
    try:
        via = await drv.subagent_send(child, body, sid)
    except DriverError as exc:
        pytest.fail(f"running child send refused: {exc}")
    assert via == "hook"


@pytest.mark.parametrize(
    "first",
    [
        None,
        {"continuationActive": True, "terminationReason": "NO_TOOL_CALL"},
        {"continuationActive": False, "terminationReason": "ERROR"},
        {"continuationActive": False},
        FINISH,
    ],
)
def test_one_shot_idle_delivery(agy_bg_env, first):  # noqa: F811
    """D2/D3: deliver once, preserving sends across ineligible Stop hooks."""
    env, _ = agy_bg_env

    async def run():
        async with children(agy_bg_env) as (drv, parent, events):
            await queue(drv)
            if first is not None:
                stop = await hook(env, parent, "a", "Stop", **first)
                if first == FINISH:
                    assert stop == {"decision": "continue", "reason": FRAME + "check α"}
                else:
                    assert stop == {}
                    assert receipts(events) == []
            if first != FINISH:
                assert await hook(env, parent, "a") == {
                    "injectSteps": [{"userMessage": FRAME + "check α"}]
                }
            assert await hook(env, parent, "a", "Stop", **FINISH) == {}
            assert await hook(env, parent, "a") == {}
            assert receipts(events) == [{"type": "subagent_delivered", "ids": ["s1"]}]
            assert _prompt_texts(env, parent) == []
            assert not any(e.get("items") for e in events if e["type"] == "input_queue")

    asyncio.run(run())


@example(["  check α\nnext  ", " β ", "\tlast\n"])
@given(
    st.lists(st.text(min_size=1, max_size=64).filter(str.strip), min_size=3, max_size=3)
)
def test_fifo_per_child(texts):
    """D4: preserve arbitrary text and isolate child, unknown and parent conversations."""

    async def run(env, home):
        async with children((env, home)) as (drv, parent, events):
            await drv.send_with_ref("parent [tool_hold]", [], ref="u0")
            await _await(lambda: any(e.get("phase") == "tool" for e in events))
            await drv.send_with_ref("parent only", [], ref="u1")
            for n, (child, body) in enumerate(zip("aba", texts), 1):
                await queue(drv, child, body, f"s{n}")
            for other in (None, "unrelated"):
                assert await hook(env, parent, other) == {}
                assert await hook(env, parent, other, "Stop", **FINISH) == {}
            assert await hook(env, parent, parent) == {
                "injectSteps": [{"userMessage": "parent only"}]
            }
            assert receipts(events) == []
            for child, indices in (("a", [0, 2]), ("b", [1])):
                assert await hook(env, parent, child) == {
                    "injectSteps": [{"userMessage": FRAME + texts[i]} for i in indices]
                }
                assert await hook(env, parent, child) == {}
            assert receipts(events) == [
                {"type": "subagent_delivered", "ids": ["s1", "s3"]},
                {"type": "subagent_delivered", "ids": ["s2"]},
            ]

    with tempfile.TemporaryDirectory() as root, pytest.MonkeyPatch.context() as patch:
        home = Path(root) / "agy"
        patch.setenv("FLOTILLA_AGY_HOME", str(home))
        asyncio.run(run(DriverEnv(Path(root), patch), home))


@pytest.mark.parametrize("killed", [True, False])
def test_terminal_child(agy_bg_env, killed):  # noqa: F811
    """D5/D8: reject killed conversation ids and forward to a finished child verbatim."""
    env, home = agy_bg_env

    async def run():
        async with children(agy_bg_env) as (drv, parent, events):
            child = "k" if killed else "c"
            _write_sub_db(home, child, [(1, STEP_PLANNER_RESPONSE, STATUS_DONE)])
            _write_sub_json(
                home,
                parent,
                child,
                filename="descriptor.json",
                state="SUBAGENT_STATE_KILLED" if killed else "SUBAGENT_STATE_ALIVE",
            )
            if killed:
                with pytest.raises(DriverError):
                    await drv.subagent_send(child, "go on", "s1")
                assert await hook(env, parent, child) == {}
            else:
                try:
                    via = await drv.subagent_send(child, "go on", "s1")
                except DriverError as exc:
                    pytest.fail(f"finished child send refused: {exc}")
                assert via == "main"
                await _await(lambda: bool(_prompt_texts(env, parent)))
        assert _prompt_texts(env, parent) == (
            [] if killed else ['<flotilla-forward to="c">go on</flotilla-forward>']
        )
        if killed:
            assert receipts(events) == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "busy,scan", [(False, False), (False, True), (True, False), (True, True)]
)
def test_exit_or_shutdown(agy_bg_env, busy, scan):  # noqa: F811
    """D7: flush held sends once if possible and never acknowledge unsent busy-parent work."""
    env, home = agy_bg_env

    async def run():
        async with children(agy_bg_env) as (drv, parent, events):
            if busy:
                await drv.send("parent [tool_hold]", [])
                await _await(lambda: any(e.get("phase") == "tool" for e in events))
            await queue(drv)
            await queue(drv, "b", "delivered", "s2")
            await hook(env, parent, "b")
            if scan:
                _write_sub_db(home, "a", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)])
                await _await(lambda: drv.running_subagents() == ["b"])
                if not busy:
                    await _await(
                        lambda: any(e["type"] == "subagent_forwarded" for e in events)
                    )
        methods = [r["method"] for r in acp_requests(env, parent)]
        assert "session/close" in methods
        assert "session/prompt" not in methods[methods.index("session/close") :]
        forwards = [t for t in _prompt_texts(env, parent) if "<flotilla-forward" in t]
        assert forwards == (
            [] if busy else ['<flotilla-forward to="a">check α</flotilla-forward>']
        )
        expected = [{"type": "subagent_delivered", "ids": ["s2"]}]
        if not busy:
            expected.append({"type": "subagent_forwarded", "ids": ["s1"]})
        assert receipts(events) == expected

    asyncio.run(run())


def test_stop_is_local_and_reversible(agy_bg_env):  # noqa: F811
    """D9/D10: deny all tools, terminate only a, forward held text on exit and clear stop."""
    env, home = agy_bg_env

    async def run():
        async with children(agy_bg_env) as (drv, parent, events):
            await queue(drv)
            await drv.stop_subagent("a")
            for name in ("read_file", "run_command"):
                for child in (parent, "b", "a"):
                    result = await asyncio.to_thread(
                        acp_op,
                        env,
                        parent,
                        {
                            "op": "pre_tool_use",
                            "conversationId": child,
                            "tool_name": name,
                            "args": {},
                        },
                    )
                    assert [c["parsed"]["decision"] for c in result["calls"]] == [
                        "deny" if child == "a" else "allow"
                    ]
            for child in (parent, "b"):
                assert await hook(env, parent, child) == {}
            assert await hook(env, parent, "a", "Stop", **FINISH) == {}
            assert await hook(env, parent, "a") == {
                "injectSteps": [
                    {
                        "errorMessage": {
                            "userMessage": "Stopped by user from flotilla board."
                        }
                    }
                ],
                "terminationBehavior": "terminate",
            }
            assert receipts(events) == []
            _write_sub_db(home, "a", [(2, STEP_PLANNER_RESPONSE, STATUS_DONE)])
            await _await(lambda: drv.running_subagents() == ["b"])
            await _await(lambda: bool(receipts(events)))
            assert receipts(events) == [{"type": "subagent_forwarded", "ids": ["s1"]}]
            assert (
                '<flotilla-forward to="a">check α</flotilla-forward>'
                in _prompt_texts(env, parent)
            )
            assert await hook(env, parent, "a") == {}

    asyncio.run(run())


def test_cannot_stop_future_child(agy_bg_env):  # noqa: F811
    """D10: a failed Stop cannot arm a later child."""
    env, home = agy_bg_env

    async def run():
        async with children(agy_bg_env) as (drv, parent, _):
            with pytest.raises(DriverError):
                await drv.stop_subagent("z")
            _write_sub_json(home, parent, "z")
            await _await(lambda: "z" in drv.running_subagents())
            assert await hook(env, parent, "z") == {}

    asyncio.run(run())


def test_shared_hook_install_and_delegate_stop(agy_bg_env):  # noqa: F811
    """D11: install twice, run each command without a socket and ignore delegate Stop."""
    env, _ = agy_bg_env

    async def run():
        async with children(agy_bg_env):
            pass
        ids = []
        client, _, _ = _make_delegate_client(env, acp_sid_out=ids)
        task = asyncio.create_task(client.run_turn("work [tool_hold]", 15))
        await _await(lambda: ids and acp_requests(env, ids[0], "session/prompt"))
        try:
            for event in ("PreInvocation", "PreToolUse", "Stop"):
                assert await hook(env, ids[0], ids[0], event, unset=True) == {}
            assert await hook(env, ids[0], ids[0], "Stop", **FINISH) == {}
        finally:
            await asyncio.to_thread(acp_op, env, ids[0], {"op": "release"})
            assert (await task)["status"] == "done"

    asyncio.run(run())


@needs_node
@pytest.mark.parametrize(
    "cap,state",
    [(True, "running"), (True, "finished"), (None, "running"), (False, "running")],
)
def test_native_controls(cap, state):
    """D1: gate native controls by capability, show queued feedback and explain soft stop."""
    result = _run_agents_node(
        r"""
const agent = {id:"a", type:"worker", description:"check", state:ARGS.state, sends:[], tokens:0, cost_usd:0};
const h = loadAgentsTab([agent], {from:0,items:[]});
const session = {name:"p",running:true,driver:"antigravity",capabilities:ARGS.cap===null?{}:{subagents:ARGS.cap}};
function render() {
  h.reset({ keepState: true });
  return renderTree(fakeReact.createElement(h.mod.AgentsTab, {
    session, agent:"a",onAgent:()=>{},active:true,chatPollMs:3000,sessions:new Set(["p"])
  }));
}
const html = render();
const composer = captured.composer;
let toast = null;
if (composer) {
  composer.input.onChange({target:{value:"check α"}});
  render();
  captured.composer.onSend();
  toast = captured.actionOpts.at(-1)?.success({id:"s1",via:"hook",state:"queued",text:"check α"});
}
const stop = captured.buttons.find(b => b.label.includes("Stop agent"));
if (stop && !stop.disabled) stop.onClick();
console.log(JSON.stringify({html,composer:!!composer && !composer.input.disabled,toast,
  stop:stop ? !stop.disabled : null,confirm:captured.confirm || []}));
""",
        {"cap": cap, "state": state, "nowMs": 1765190000000},
    )
    assert result["composer"] is bool(cap)
    assert ("Read-only" in result["html"]) is (not cap)
    if not cap:
        assert result["stop"] is None
    else:
        assert result["stop"] is (state == "running")
        if state == "running":
            confirmation = json.dumps(result["confirm"]).lower()
            assert (
                "queued" in result["toast"].lower(),
                "next" in confirmation and "hook" in confirmation,
            ) == (True, True), result


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Serve the real HTTP routes with temporary Antigravity transcripts."""
    server, client, home = _make_app(tmp_path, monkeypatch)
    bid, sid = _add_agy_session(server, tmp_path, "p", acp_sid="P")
    link = _fake_link(time.monotonic() - 200, session_id=sid)
    link.input_queue = []
    link.running_subagents = ["a", "b"]
    monkeypatch.setattr(server, "link", lambda name: link)
    for child in "abck":
        _write_sub_json(
            home,
            "P",
            child,
            state="SUBAGENT_STATE_KILLED" if child == "k" else "SUBAGENT_STATE_ALIVE",
            filename=f"descriptor-{child}.json",
        )
        _write_sub_transcript(home, child, [_system_msg(1, "P", "work")])
        _write_sub_db(
            home,
            child,
            [(1, STEP_PLANNER_RESPONSE, STATUS_DONE)]
            if child == "c"
            else [(1, STEP_GENERIC, STATUS_RUNNING)],
        )
    client.auth = AUTH
    client.headers["Origin"] = "http://testserver"
    return server, client, bid


@pytest.mark.parametrize(
    "child,body,status,expected",
    [
        ("a", "check α", 200, ("hook", "queued")),
        ("c", "go on", 200, ("main", "forwarded")),
        ("a", None, 200, "stopped agent a"),
        ("a", " \t\n", 409, "empty text"),
        ("z", "hello", 404, "unknown subagent z"),
        ("k", "hello", 409, None),
    ],
)
def test_http_native_send_and_stop(board, monkeypatch, child, body, status, expected):
    """D2/D5/D8/D9/D10: route valid operations and persist only accepted sends."""
    server, client, _ = board
    calls = []

    async def runner(srv, session, request, *args, **kwargs):
        """Answer only the native runner operations."""
        if request["op"] == "tasks":
            return {"ok": True, "running": ["a", "b"], "background_tasks": []}
        calls.append(request)
        if request.get("agent_id") == "k":
            return {"ok": False, "error": "child was killed"}
        if request["op"] == "stop_task":
            return {"ok": True, "message": "stopped agent a"}
        return {"ok": True, "via": "main" if child == "c" else "hook"}

    _patch_runner_call(monkeypatch, runner)
    op = "stop" if body is None else "send"
    response = client.post(
        f"{ROUTE}/{child}/{op}", json={} if body is None else {"text": body}
    )
    assert response.status_code == status, response.text
    data = response.json()
    if status != 200:
        if expected:
            assert data["detail"] == expected
            assert calls == []
        assert server.log.board["subagent_sends"] == {}
    elif body is None:
        assert data == {"message": expected}
        assert calls == [{"op": "stop_task", "task_id": "a"}]
    else:
        assert (data["via"], data["state"]) == expected
        assert calls == [
            {"op": "subagent_send", "agent_id": child, "text": body, "id": data["id"]}
        ]
        if child == "a":
            sdk.record_subagent_sends(server, [data["id"]], True)
            rows = client.get(ROUTE).json()
            assert (
                next(row for row in rows if row["id"] == "a")["sends"][0]["state"]
                == "sent"
            )


@pytest.mark.parametrize(
    "early,state",
    [
        ([False], "forwarded"),
        ([True], "sent"),
        ([False, True], "sent"),
        ([True, False], "sent"),
    ],
)
def test_early_events_and_replay(board, monkeypatch, early, state):
    """D2/D7: keep early receipts, discard refusals and never regress sent on replay."""
    server, client, _ = board
    refused = []

    async def runner(srv, session, request, *args, **kwargs):
        """Emit runner receipts before the HTTP request can persist its send."""
        if request["op"] == "tasks":
            return {"ok": True, "running": ["a", "b"]}
        for delivered in early:
            sdk.record_subagent_sends(srv, [request["id"]], delivered)
        if not refused:
            refused.append(request["id"])
            return {"ok": False, "error": "refused"}
        return {"ok": True, "via": "hook"}

    _patch_runner_call(monkeypatch, runner)
    assert client.post(f"{ROUTE}/a/send", json={"text": "refuse"}).status_code == 409
    assert len(refused) == 1, "native send did not reach the runner"
    assert server.pending_subagent_sends == set()
    assert server.early_delivered_subagent_sends == set()
    assert server.log.board["subagent_sends"] == {}
    response = client.post(f"{ROUTE}/a/send", json={"text": "accept"})
    assert response.status_code == 200, response.text
    sid = response.json()["id"]
    assert server.log.board["subagent_sends"][sid]["state"] == state
    sdk.record_subagent_sends(server, [sid], True)
    sdk.record_subagent_sends(server, [sid], False)
    sdk.record_subagent_sends(server, [sid], True)
    assert server.log.board["subagent_sends"][sid]["state"] == "sent"
    assert (
        sum(
            e["type"] == "subagent_send_state" and e.get("state") == "sent"
            for e in server.log.events
        )
        == 1
    )


@pytest.mark.parametrize("refresh", [False, True])
def test_killed_metadata(tmp_path, monkeypatch, refresh):
    """D8: key killed state by conversation id on discovery and refresh."""
    server, _, home = _make_app(tmp_path, monkeypatch)
    _, sid = _add_agy_session(server, tmp_path, "p", acp_sid="P")
    source = AntigravityTranscripts(server.config.state, sid, agy_home=home)
    _write_sub_transcript(home, "k", [_system_msg(1, "P", "work")])
    _write_sub_db(home, "k", [(1, STEP_GENERIC, STATUS_RUNNING)])
    if refresh:
        _write_sub_json(home, "P", "k", filename="different.json", mtime=1000)
        source.update(None)
        assert source.subagents["k"].meta["finished"] is False
    _write_sub_json(
        home,
        "P",
        "k",
        filename="different.json",
        state="SUBAGENT_STATE_KILLED",
        mtime=1001,
    )
    source.update(None)
    meta = source.subagents["k"].meta
    assert meta.get("killed") is True and meta["finished"] is True


def send_event(bid, ts, via="main", sid="s1"):
    """Build a persisted send at a controlled timestamp."""
    return {
        "type": "subagent_send",
        "session": bid,
        "agent": "c",
        "id": sid,
        "text": "go on",
        "ts": ts,
        "via": via,
    }


@pytest.mark.parametrize(
    "tool,recipient,offset,state",
    [
        ("SendMessage", "c", 0, "sent"),
        ("send_message", "c", 1, "sent"),
        ("Run send_message", "c", 1, "sent"),
        ("Run send_message", "b", 1, "forwarded"),
        ("SendMessage", "b", 1, "forwarded"),
        ("read_file", "c", 1, "forwarded"),
        ("send_message", "c", -1, "forwarded"),
    ],
)
def test_confirm_forward(tmp_path, monkeypatch, tool, recipient, offset, state):
    """D6: match full recipient input and tool time, never a mention in message text."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    ts = (
        (datetime.now(UTC) - timedelta(seconds=5))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    inputs = {"message": "mention c " + "x" * 210, "to": recipient}
    record = assistant(
        at(ts, offset),
        "m1",
        [tool_use("t1", tool, inputs)],
        usage(10, 5, 0, 0),
        model=MODEL,
        sid="conv",
    )
    bid, sid = _add_agy_session(
        server, tmp_path, "p", session_id="conv", acp_sid="P", main_records=[record]
    )
    source = server.chat_source(server.log.board["sessions"]["p"], sid)
    source.update(server.config.harness)
    server.transcripts[sid] = source
    server.log.append(send_event(bid, ts))
    sdk.check_subagent_sends(server)
    assert server.log.board["subagent_sends"]["s1"]["state"] == state


@pytest.mark.parametrize(
    "age,via,reloading,state",
    [
        (120, "delayed", False, "forwarded"),
        (121, "delayed", False, "failed"),
        (120, "main", False, "forwarded"),
        (121, "main", False, "failed"),
        (121, "hook", False, "failed"),
        (121, "hook", True, "queued"),
    ],
)
def test_timeout(board, monkeypatch, age, via, reloading, state):
    """D6: apply the strict forwarding deadline and preserve the reload retry exception."""
    server, _, bid = board
    ts = "2026-12-15T22:00:00.000Z"
    if via == "delayed":
        server.log.append(send_event(bid, at(ts, -30), "hook"))
        server.log.append(
            {"type": "subagent_send_state", "id": "s1", "state": "forwarded", "ts": ts}
        )
    else:
        server.log.append(send_event(bid, ts, via))
    if reloading:
        server.reloaded_subagent_sends.add("s1")
    monkeypatch.setattr(
        time, "time", lambda: datetime.fromisoformat(ts).timestamp() + age
    )
    sdk.check_subagent_sends(server)
    assert server.log.board["subagent_sends"]["s1"]["state"] == state


def test_replacement_retries_in_creation_order(board, monkeypatch):
    """D7: retry only unsent messages once in creation order after busy shutdown."""
    server, _, bid = board
    ts = "2026-12-15T22:00:00.000Z"
    pending = ("s3", "s2", "s7", "s5", "s6")
    for n, sid in enumerate(("s3", "s4", "s1", *pending[1:])):
        server.log.append(
            {**send_event(bid, at(ts, n), "hook", sid), "agent": "a", "text": sid}
        )
    calls = []

    async def runner(srv, session, request, *args, **kwargs):
        """Report receipts from shutdown, then accept the replacement's retry calls."""
        if request["op"] in ("stop", "stop_for_reload"):
            return {
                "ok": True,
                "subagent_delivered": ["s4"],
                "subagent_forwarded": ["s1"],
            }
        assert request["op"] == "subagent_send"
        calls.append(request)
        return {"ok": True, "via": "hook"}

    _patch_runner_call(monkeypatch, runner)
    monkeypatch.setattr(control, "runner_call", runner)

    async def run():
        """Stop the outgoing runner and reconcile twice, including subscriber replay."""
        session = server.log.board["sessions"]["p"]
        await control.stop_for_reload(server, "p", session, interrupt=True)
        assert server.reloaded_subagent_sends == set(pending)
        await sdk.deliver_reloaded_subagent_sends(server)
        await sdk.deliver_reloaded_subagent_sends(server)
        link = sdk.RunnerLink(server, session["session_id"])
        link.stop()
        for _ in range(2):
            link.take(
                {
                    "type": "reply",
                    "op": "subscribe",
                    "ok": True,
                    "busy": False,
                    "questions": [],
                    "input_queue": [],
                    "running": [],
                    "background_tasks": [],
                    "rate_limits": [],
                    "subagent_delivered": ["s4"],
                    "subagent_forwarded": ["s4", "s1"],
                }
            )

    asyncio.run(run())
    assert calls == [
        {"op": "subagent_send", "agent_id": "a", "text": sid, "id": sid, "retry": True}
        for sid in pending
    ]
    assert {
        sid: row["state"] for sid, row in server.log.board["subagent_sends"].items()
    } == {**dict.fromkeys(pending, "queued"), "s4": "sent", "s1": "forwarded"}


def test_stop_without_pending_send(agy_bg_env):  # noqa: F811
    """D9/D10: terminate a without requiring a queued message or cancelling its parent."""
    env, _ = agy_bg_env

    async def run():
        """Stop a during an active parent turn, then let the parent finish normally."""
        async with children(agy_bg_env) as (drv, parent, events):
            await drv.send("parent [tool_hold]", [])
            await _await(lambda: any(e.get("phase") == "tool" for e in events))
            try:
                await drv.stop_subagent("a")
            except DriverError as exc:
                pytest.fail(f"running child stop refused: {exc}")
            assert await hook(env, parent, "a") == {
                "injectSteps": [
                    {
                        "errorMessage": {
                            "userMessage": "Stopped by user from flotilla board."
                        }
                    }
                ],
                "terminationBehavior": "terminate",
            }
            assert await hook(env, parent, "b") == {}
            assert await hook(env, parent, parent) == {}
            assert acp_requests(env, parent, "session/cancel") == []
            assert receipts(events) == []
            await asyncio.to_thread(acp_op, env, parent, {"op": "release"})
            await _await(lambda: events[-1].get("phase") == "idle")

    asyncio.run(run())
