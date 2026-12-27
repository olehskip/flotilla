"""Delegate launch choices at native protocol boundaries."""

import asyncio
import json

import pytest
from acp_fake import acp_config, acp_requests
from codex_fake import observations, release, requests
from conftest import needs_screen
from ctl_fixtures import post
from mcp_fixtures import SdkTools
from sdk_fixtures import (
    fake_argv,
    sdk_new,
)
from sdk_fixtures import sdk as _sdk
from test_auto_reload import _wait_until
from test_codebase_memory import (
    PROMPT_CBM_PATH,
    _install_fake_cbm,
    _mcp_config_from_argv,
    _parse_codex_c_args,
)
from test_codex_steer_visibility import CodexDriverEnv
from test_general_delegate import (
    make_manager,
    native_meta,
    native_prompts,
    start_all,
    stdio_tools,
)
from test_r4_serve import value

from flotilla.lifecycle import codebase_memory
from flotilla.coordination import delegates

sdk = _sdk
MEMORY = "codebase-memory-mcp"


@needs_screen
@pytest.mark.parametrize("target", ["claude", "antigravity", "codex"])
@pytest.mark.parametrize("binary", ["available", "empty", "missing"])
def test_delegate_transport(sdk, monkeypatch, target, binary):
    """D8–D12: Match fallback, MCP transport and prompt on launch and ACP load."""
    executable = _install_fake_cbm(sdk.bin)
    command = {
        "available": str(executable),
        "empty": "",
        "missing": str(sdk.base / "absent"),
    }[binary]
    start_all(sdk, monkeypatch, FLOTILLA_CODEBASE_MEMORY_BIN=command)
    acp_config(
        sdk, default_model="a0", available_models=[{"modelId": "a1", "name": "A1"}]
    )
    assert (
        post(
            sdk,
            "/api/settings",
            {
                "codebase_memory": False,
                "delegate_codebase_memory": True,
                "delegate_models": {"codex": "x2", "antigravity": "a1"},
            },
        )[0]
        == 200
    )
    caller, sid = sdk_new(sdk, "--model", "c2", "--effort", "high", name="caller")
    assert (
        post(
            sdk,
            f"/api/sessions/{caller}/codebase-memory-settings",
            {"codebase_memory": False},
        )[0]
        == 200
    )
    tools = SdkTools(sdk, sid)
    args = {} if target == "antigravity" else {"driver": target}
    run = tools.call("delegate", prompt="inspect", wait_seconds=12, **args)
    assert run["status"] == "done", run
    native = native_meta(sdk, caller, run["id"])["native_session_id"]
    enabled = binary == "available"
    if target == "claude":
        argv = fake_argv(sdk, native)
        prompt = value(argv, "--append-system-prompt")
        servers = _mcp_config_from_argv(argv)
        assert servers.get(MEMORY) == (
            codebase_memory.claude_mcp_config(command) if enabled else None
        )
        assert (value(argv, "--model"), value(argv, "--effort")) == ("c2", "high")
    elif target == "antigravity":
        params = acp_requests(sdk, native, "session/new")[0]["params"]
        prompt = params["_meta"]["antigravity"]["systemPrompt"]["append"]
        servers = params["mcpServers"]
        assert servers[0]["name"] == "flotilla"
        models = [
            r["params"]["modelId"]
            for r in acp_requests(sdk, native, "session/set_model")
        ]
        assert (
            tools.call("delegate_send", id=run["id"], text="again", wait_seconds=12)[
                "status"
            ]
            == "done"
        )
        loads = acp_requests(sdk, native, "session/load")
        assert len(loads) == 1
        loaded = loads[0]["params"]
        assert loaded["mcpServers"] == servers
        assert "systemPrompt" not in loaded.get("_meta", {}).get("antigravity", {})
        assert servers[1:] == (
            [codebase_memory.acp_mcp_config(command)] if enabled else []
        )
        assert models == ["a1"]
    else:
        params = requests(sdk, "thread/start")[0]["params"]
        prompt = params["developerInstructions"]
        servers = _parse_codex_c_args(
            observations(sdk, "app-server-starts")[0]["argv"]
        )["mcp_servers"]
        assert (MEMORY in servers) is enabled
        assert params.get("model") == "x2"
        assert "effort" not in requests(sdk, "turn/start", native)[0]["params"]
    assert prompt.count("# Codebase memory") == int(enabled)
    if enabled:
        assert prompt.count(PROMPT_CBM_PATH.read_text().strip()) == 1


@needs_screen
def test_stdio_explicit_model(sdk, monkeypatch):
    """D7/D9: Trim an explicit stdio override and omit inherited effort."""
    start_all(sdk, monkeypatch)
    caller, _ = sdk_new(
        sdk, "--driver", "codex", "--model", "x1", "--effort", "high", name="caller"
    )
    assert post(sdk, "/api/settings", {"delegate_models": {"codex": "x2"}})[0] == 200
    with stdio_tools(sdk, caller) as rpc:
        result = rpc.request(
            2,
            "tools/call",
            {
                "name": "delegate",
                "arguments": {
                    "prompt": "inspect",
                    "driver": "codex",
                    "model": " x3 ",
                    "wait_seconds": 12,
                },
            },
        )["result"]
        assert not result.get("isError"), result
        run = json.loads(result["content"][0]["text"])
    assert run["model"] == "x3"
    native = native_meta(sdk, caller, run["id"])["native_session_id"]
    assert requests(sdk, "thread/start")[-1]["params"]["model"] == "x3"
    assert "effort" not in requests(sdk, "turn/start", native)[0]["params"]


def test_codex_followups(tmp_path, monkeypatch):
    """D5/D13: Keep effort and memory on queued, finished and restored turns."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(_install_fake_cbm(env.bin)))
    events = []

    def manager():
        """Reconstruct a runner with the same state and caller identity."""
        return delegates.DelegateManager(
            state_dir=env.state,
            caller_id="caller-id",
            caller_name="caller",
            role="worker",
            default_cwd=str(env.cwd),
            add_dirs=[],
            protected_paths=(),
            contract_prompt="Caller contract",
            emit=events.append,
        )

    async def scenario():
        mgr = manager()
        request = {
            "op": "delegate_start",
            "id": "d1",
            "agent": "codex",
            "access": "full",
            "cwd": str(env.cwd),
            "prompt": "inspect [hold]",
            "model": "x1",
            "effort": "high",
            "codebase_memory": False,
        }
        try:
            assert (await mgr.start(request))["ok"]
            assert await _wait_until(lambda: requests(env, "turn/start"), 10), events
            native = requests(env, "turn/start")[0]["params"]["threadId"]
            queued = await mgr.send(
                {"id": "d1", "text": "queued", "send_id": "s1", "expect_running": True}
            )
            assert queued.get("queued") is True
            assert await _wait_until(
                lambda: (
                    native_prompts(env, "codex", native) == ["inspect [hold]", "queued"]
                ),
                10,
            )
            release(env, native)
            assert await _wait_until(lambda mgr=mgr: not mgr.running_ids(), 10), events
            for text in ("finished", "restored"):
                if text == "restored":
                    mgr = manager()
                assert (await mgr.send({"id": "d1", "text": text}))["ok"]
                assert await _wait_until(lambda mgr=mgr: not mgr.running_ids(), 10), (
                    events
                )
            turns = requests(env, "turn/start", native)
            assert native_prompts(env, "codex", native) == [
                "inspect [hold]",
                "queued",
                "finished",
                "restored",
            ]
            assert [r["params"].get("effort") for r in turns] == ["high"] * 3
            assert requests(env, "thread/start")[0]["params"].get("model") == "x1"
            for start in observations(env, "app-server-starts"):
                assert MEMORY not in _parse_codex_c_args(start["argv"])["mcp_servers"]
            path = delegates.delegate_meta_path(env.state, "caller-id", "d1")
            data = json.loads(path.read_text())
            assert (
                data["native_session_id"],
                data["model"],
                data["effort"],
                data["codebase_memory"],
            ) == (native, "x1", "high", False)
            assert (
                await mgr.start(
                    {
                        **request,
                        "id": "d2",
                        "prompt": "inspect",
                        "model": "x2",
                        "effort": "low",
                        "codebase_memory": True,
                    }
                )
            )["ok"]
            assert await _wait_until(lambda mgr=mgr: not mgr.running_ids(), 10), events
            assert requests(env, "thread/start")[-1]["params"]["model"] == "x2"
            assert requests(env, "turn/start")[-1]["params"]["effort"] == "low"
            assert (
                MEMORY
                in _parse_codex_c_args(
                    observations(env, "app-server-starts")[-1]["argv"]
                )["mcp_servers"]
            )
        finally:
            await mgr.stop_all()

    asyncio.run(scenario())


def test_legacy_codex_sidecar(tmp_path, monkeypatch):
    """D13: Restore a legacy run without an effort override or memory."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(_install_fake_cbm(env.bin)))
    path = delegates.delegate_meta_path(env.state, "caller-id", "d1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "agent": "codex",
                "access": "full",
                "cwd": str(env.cwd),
                "model": "x1",
                "native_session_id": "old-thread",
                "turns": 1,
            }
        )
    )
    restored = make_manager(env.state)._load_or_restore("d1")
    assert restored.native_session_id == "old-thread"
    assert getattr(restored, "effort", "missing") is None
    assert getattr(restored, "codebase_memory", None) is False
