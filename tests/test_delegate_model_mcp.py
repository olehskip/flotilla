"""Delegate defaults, inheritance and independent codebase memory."""

import asyncio
import json
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_auto_reload import (
    _FakeRunnerSocket,
    _make_server,
    _session_new,
    _session_state,
    _wait_until,
)
from test_live_link_connect import subscribe_reply
from test_overdue_actions import _make_app
from test_starred import AUTH
from test_switch_model_effort import api_request
from test_user_delegate import HEADERS

from flotilla import sdk as runner_sdk
from flotilla import control
from flotilla.coordination import tool_ops
from flotilla.control import Refused

TARGETS = ("claude", "antigravity", "codex", "opencode")
URL = "/api/settings"


@pytest.mark.parametrize("legacy", [False, True])
def test_initial_settings(tmp_path, monkeypatch, legacy):
    """D1: Supply defaults on a fresh board and preserve old settings on replay."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    if legacy:
        for key in ("codebase_memory", "delegate_agy"):
            server.log.append({"type": "setting", "key": key, "value": False})
        server.log.db.close()
        server, client, _ = _make_app(tmp_path, monkeypatch)
    response = client.get(URL, auth=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data.get("delegate_models") == {}
    assert data["delegate_codebase_memory"] is False
    assert data["delegate_agy"] is (not legacy)
    assert data["codebase_memory"] is (not legacy)


def test_replace_and_replay(tmp_path, monkeypatch):
    """D2: Trim opaque IDs, preserve omitted fields and replace the entire map."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    models = {"claude": "c1", "codex": "x1", "antigravity": "a1", "opencode": "p/a"}

    def check(response, expected):
        """Check the complete delegate settings response."""
        assert response.status_code == 200, response.text
        assert response.json().get("delegate_models") == expected
        assert response.json()["delegate_codebase_memory"] is True

    check(
        client.post(
            URL,
            auth=AUTH,
            headers=HEADERS,
            json={
                "delegate_models": {**models, "claude": " c1 "},
                "delegate_codebase_memory": True,
            },
        ),
        models,
    )
    check(
        client.post(URL, auth=AUTH, headers=HEADERS, json={"codebase_memory": False}),
        models,
    )
    server.log.db.close()
    server, client, _ = _make_app(tmp_path, monkeypatch)
    check(client.get(URL, auth=AUTH), models)
    for replacement in ({"codex": "x1"}, {}):
        check(
            client.post(
                URL, auth=AUTH, headers=HEADERS, json={"delegate_models": replacement}
            ),
            replacement,
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"delegate_models": value}
        for value in ({"unknown": "o"}, {"codex": " "}, {"claude": 1}, None)
    ]
    + [{"delegate_codebase_memory": value} for value in (1, "false")],
)
def test_invalid_settings_atomic(tmp_path, monkeypatch, bad):
    """D3: Reject invalid settings without committing valid siblings."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    before = list(server.log.events)
    response = client.post(
        URL, json={**bad, "delegate_agy": False}, auth=AUTH, headers=HEADERS
    )
    assert response.status_code == 422, response.text
    assert server.log.events == before


@asynccontextmanager
async def caller(path, driver="claude", model=None, effort=None, defaults=None):
    """Connect an isolated caller to a runner advertising all targets."""
    event = {**_session_new(driver=driver), "dir": str(path)}
    state = {**_session_state(), "cwd": str(path)}
    events = [event, state]
    for key, value in (("model", model), ("effort", effort)):
        if value is not None:
            events.append(
                {
                    "type": f"session_{key}",
                    "name": "w1",
                    key: value,
                    "ts": "2026-12-03T10:00:00.000Z",
                }
            )
    if defaults:
        events.append({"type": "setting", "key": "delegate_models", "value": defaults})
    server, home = _make_server(path, events)
    sid = event["session_id"]
    fake = _FakeRunnerSocket(
        runner_sdk.socket_path(server.config, sid),
        {**subscribe_reply(), "delegate_drivers": list(TARGETS)},
    )
    await fake.start()
    link = runner_sdk.RunnerLink(server, sid)
    server.runners[sid] = link
    try:
        assert await _wait_until(lambda: link.connected)
        yield server, fake
    finally:
        link.stop()
        await asyncio.gather(link.task, return_exceptions=True)
        await fake.close()
        server.log.db.close()
        shutil.rmtree(home)


async def launch(server, fake, expected, effort=None, **args):
    """Check that the tool, start event and runner agree before native startup."""
    code, message = await tool_ops.call_delegate(
        server, "w1", {"prompt": "inspect", **args}
    )
    assert code == 0, message
    result = json.loads(message)
    event = [e for e in server.log.events if e["type"] == "delegate_start"][-1]
    request = [op for op in fake.ops if op["op"] == "delegate_start"][-1]
    assert (event["model"], request["model"], result["model"]) == (expected,) * 3
    assert request.get("effort") == effort
    return request


def test_switches_and_new_request(tmp_path):
    """D4: Prefer the newest main request or switches without changing the caller."""

    async def scenario():
        async with caller(tmp_path, "claude", "c2", "high", {"claude": "c3"}) as (
            server,
            fake,
        ):
            transcript = server.config.claude_home / "projects/x/conv-1.jsonl"
            transcript.write_text(
                json.dumps(api_request("2026-12-02T10:00:00.000Z", "c1", "low")) + "\n"
            )
            for model, effort in (("c2", "high"), ("c4", "medium")):
                await server.read_transcripts(["w1"])
                session = server.log.board["sessions"]["w1"]
                before = server.settings("w1", session)
                assert (before["model"], before["effort"]) == (model, effort)
                await launch(server, fake, model, effort, driver="claude", model=None)
                assert (
                    server.settings("w1", server.log.board["sessions"]["w1"]) == before
                )
                if model == "c4":
                    break
                with transcript.open("a") as out:
                    print(
                        json.dumps(
                            api_request("2026-12-04T10:00:00.000Z", "c4", "medium")
                        ),
                        file=out,
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize("args", [{}, {"driver": None}])
def test_default_target(tmp_path, args):
    """D6: Inherit Antigravity for both omitted and null driver."""

    async def scenario():
        async with caller(
            tmp_path, "antigravity", "a1", None, {"antigravity": "a2"}
        ) as pair:
            request = await launch(*pair, "a1", **args)
            assert request["agent"] == "antigravity"

    asyncio.run(scenario())


@pytest.mark.parametrize("model", ["  ", 42, False, [], {}])
def test_bad_model(tmp_path, model):
    """D7: Refuse malformed models at both boundaries before recording a run."""

    async def scenario():
        async with caller(tmp_path) as (server, fake):
            error = "model must be a non-empty string or null"
            assert await tool_ops.call_delegate(
                server, "w1", {"prompt": "inspect", "model": model}
            ) == (2, error)
            with pytest.raises(Refused, match=f"^{error}$"):
                await control.start_delegate(
                    server, "w1", prompt="inspect", model=model
                )
            assert server.log.made["delegate_start"] == 0
            assert not any(op["op"] == "delegate_start" for op in fake.ops)

    asyncio.run(scenario())


ids = st.text(alphabet="abc123-_.", min_size=1, max_size=12)


@pytest.mark.parametrize("parent", TARGETS)
@pytest.mark.parametrize("target", TARGETS)
@given(
    model=ids | st.none(),
    default=ids | st.none(),
    explicit=ids | st.none(),
    effort=st.sampled_from([None, "high"]),
)
def test_launch_precedence(parent, target, model, default, explicit, effort):
    """D5/D7–D9: Select models across all pairs and inherit effort only with the model."""

    async def scenario(path):
        defaults = {target: default} if default else {}
        async with caller(path, parent, model, effort, defaults) as pair:
            inherited = model if parent == target and explicit is None else None
            expected_effort = effort if inherited and target in ("claude", "codex") else None
            args = {"model": f" {explicit} "} if explicit else {}
            request = await launch(
                *pair,
                explicit or inherited or default,
                expected_effort,
                driver=target,
                **args,
            )
            assert "effort" in request

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(scenario(Path(directory)))


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "enabled,override,access,expected",
    [
        (False, True, "full", False),
        (True, False, "full", True),
        (True, None, "full", True),
        (True, True, "full", True),
        (True, True, "read", False),
        (True, True, "edit", False),
    ],
)
def test_memory_policy(tmp_path, target, enabled, override, access, expected):
    """D10/D11: Filter independent delegate memory by access at launch."""

    async def scenario():
        async with caller(tmp_path) as (server, fake):
            for key, value in (
                ("codebase_memory", not enabled),
                ("delegate_codebase_memory", enabled),
            ):
                server.log.append({"type": "setting", "key": key, "value": value})
            server.log.append(
                {
                    "type": "session_codebase_memory_settings",
                    "session": _session_new()["id"],
                    "codebase_memory": override,
                }
            )
            request = await launch(server, fake, None, driver=target, access=access)
            assert request.get("codebase_memory") is expected

    asyncio.run(scenario())


def test_gate_and_target(tmp_path):
    """D15: Preserve both refusal messages without creating a run."""

    async def scenario():
        async with caller(tmp_path) as (server, fake):
            assert await tool_ops.call_delegate(
                server, "w1", {"prompt": "inspect", "driver": "unknown"}
            ) == (2, "driver must be one of claude, antigravity, codex, opencode")
            server.log.append(
                {"type": "setting", "key": "delegate_agy", "value": False}
            )
            assert await tool_ops.call_delegate(
                server, "w1", {"prompt": "inspect"}
            ) == (2, "delegating is off for this session (board Settings)")
            assert server.log.made["delegate_start"] == 0
            assert not any(op["op"] == "delegate_start" for op in fake.ops)

    asyncio.run(scenario())


@pytest.mark.parametrize("parent,model", [("claude", "c1"), ("codex", None)])
def test_fallback_then_native(tmp_path, parent, model):
    """D8: Clear the target fallback without carrying known effort into native choice."""

    async def scenario():
        async with caller(tmp_path, parent, model, "high", {"codex": "x2"}) as (
            server,
            fake,
        ):
            await launch(server, fake, "x2", driver="codex")
            server.log.append(
                {"type": "setting", "key": "delegate_models", "value": {}}
            )
            await launch(server, fake, None, driver="codex")

    asyncio.run(scenario())


def test_changes_apply_to_new_runs(tmp_path):
    """D5/D13: Re-evaluate the parent and memory policy on each new launch."""

    async def scenario():
        async with caller(tmp_path, "codex", "x1", "high", {"codex": "x3"}) as (
            server,
            fake,
        ):
            first = await launch(server, fake, "x1", "high", driver="codex")
            server.log.append(
                {"type": "setting", "key": "delegate_codebase_memory", "value": True}
            )
            for key, value in (("model", "x2"), ("effort", "low")):
                server.log.append(
                    {
                        "type": f"session_{key}",
                        "name": "w1",
                        key: value,
                        "ts": "2026-12-04T10:00:00.000Z",
                    }
                )
            second = await launch(server, fake, "x2", "low", driver="codex")
            assert (first["id"], first["codebase_memory"]) == ("d1", False)
            assert (second["id"], second["codebase_memory"]) == ("d2", True)

    asyncio.run(scenario())
