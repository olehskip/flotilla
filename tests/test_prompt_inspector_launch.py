"""Inspect launch evidence on isolated boards backed by fake agents."""

import pytest
from acp_fake import acp_op, acp_requests
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, post
from mcp_fixtures import SdkTools
from opencode_fake import install_opencode_fake
from sdk_fixtures import sdk as _sdk
from sdk_fixtures import sdk_new
from test_codebase_memory import _install_fake_cbm
from test_general_delegate import (
    delegate_start,
    native_meta,
    native_prompts,
    release_turn,
    start_all,
    terminal,
)

pytestmark = needs_screen
sdk = _sdk
CHANNELS = {
    "claude": "system_prompt.append",
    "antigravity": "_meta.antigravity.systemPrompt.append",
    "codex": "developerInstructions",
    "opencode": "session/prompt",
}


@pytest.mark.parametrize("driver", list(CHANNELS))
@pytest.mark.parametrize("memory", [False, True])
def test_session_launch(sdk, monkeypatch, driver, memory):
    """D4, D5, D13. Separate saved bytes from the launched channel and MCP list."""
    install_opencode_fake(sdk.bin, sdk.base / "acp-wire.jsonl")
    env = (
        {"FLOTILLA_CODEBASE_MEMORY_BIN": str(_install_fake_cbm(sdk.bin))}
        if memory
        else {}
    )
    start_all(sdk, monkeypatch, **env)
    sdk_new(sdk, "--driver", driver, name="alpha")
    assert sdk.wait_session("alpha", {"running": True, "status": "idle"}, timeout=20)
    path = sdk.state / "prompts" / "alpha.md"
    route = "/api/sessions/alpha/inspector"
    data = sdk.get_json(route)
    assert data["channel"] == CHANNELS[driver]
    servers = ["flotilla"]
    if memory:
        servers.append("codebase-memory-mcp")
    assert data["mcp"] == servers
    assert (
        "".join(s["text"] for s in data["prompt"]["sections"]).encode()
        == path.read_bytes()
    )
    path.write_bytes(b"changed after launch\n")
    prompt = sdk.get_json(route)["prompt"]
    assert prompt["source"] == "disk"
    assert [s["text"] for s in prompt["sections"]] == ["changed after launch\n"]


@pytest.mark.parametrize("driver", ("claude", "antigravity", "codex"))
@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
def test_delegate_launch(sdk, monkeypatch, driver, resume):
    """D7, D13. Inspect a live delegate after a new start or a native resume."""
    start_all(sdk, monkeypatch)
    caller, sid = sdk_new(sdk, name="alpha")
    tools = SdkTools(sdk, sid)
    task = "inspect this [hold]"
    if resume:
        run = delegate_start(tools, driver, prompt="first", wait_seconds=15)
        assert run["status"] == "done"
        assert post(sdk, "/api/sessions/alpha/stop", timeout=30)[0] == 200
        assert sdk.wait_session(caller, {"running": False}, timeout=15)
        assert cli(sdk, "resume", caller, timeout=30).returncode == 0
        assert sdk.wait_session(caller, {"running": True, "status": "idle"}, timeout=15)
        tools = SdkTools(sdk, sid)
        tools.call("delegate_send", id=run["id"], text=task)
    else:
        run = delegate_start(tools, driver, prompt=task)
    run_id = run["id"]
    native = native_meta(sdk, caller, run_id)["native_session_id"]
    if driver == "antigravity":
        assert wait_for(
            lambda: len(acp_requests(sdk, native, "session/prompt")) == 1 + resume, 10
        )
    else:
        assert wait_for(lambda: task in native_prompts(sdk, driver, native), 10)
    try:
        data = sdk.get_json(f"/api/sessions/alpha/delegates/{run_id}/inspector")
        assert data["channel"] == (
            "none" if resume and driver == "antigravity" else CHANNELS[driver]
        )
        assert data["mcp"] == ["flotilla"]
    finally:
        if driver == "antigravity":
            acp_op(sdk, native, {"op": "release"})
        else:
            release_turn(sdk, driver, native)
        terminal(tools, run_id, "done")
