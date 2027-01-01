"""Tests for Antigravity ACP driver and integration (specs/flotilla-antigravity.md D1-D9)."""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from _driver_builders import DriverEnv, EXPECTED_CAPABILITIES, agy_jsonl, agy_meta, read_jsonl, running_driver, events_of_type
from acp_fake import acp_config, acp_dir, acp_inbox, acp_op, acp_requests, acp_sid_of, acp_starts, install_acp_fake
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, new_idle, post, start
from hypothesis import given
from hypothesis import strategies as st
from night_helpers import edge, no_default_edges
import pytest
from sdk_fixtures import install_sdk_fake, sdk_new
from test_r3_images import png

from flotilla.lifecycle import doing
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import DRIVERS
from flotilla.drivers.antigravity import AntigravityDriver, AntigravityTranscripts
from flotilla.drivers.base import CAPABILITIES, Driver, DriverError, NoQuestion
from flotilla.drivers.claude import ClaudeDriver, peer_block
from flotilla.drivers.codex import CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.infra.host import agent_commands
from flotilla.lifecycle.transcripts import Transcript
from flotilla.usage.usage import UsageCounter


# ---- D1: Driver registration and capabilities


def test_d1_driver_registry_and_capabilities():
    """D1: Register the drivers and preserve Antigravity’s capabilities."""
    assert DRIVERS == {"claude": ClaudeDriver, "antigravity": AntigravityDriver, "codex": CodexDriver, "opencode": OpenCodeDriver}
    assert AntigravityDriver.name == "antigravity"
    assert CodexDriver.capabilities()["subagents"] is False
    assert AntigravityDriver.capabilities() == EXPECTED_CAPABILITIES
    assert AntigravityDriver(lambda _: None).capabilities() == EXPECTED_CAPABILITIES
    assert Driver.capabilities()["delegates"] is False
    for drv_cls in (ClaudeDriver, AntigravityDriver, CodexDriver):
        assert drv_cls.capabilities()["delegates"] is True


async def _assert_start_error(cfg):
    """Require the startup call itself to raise DriverError."""
    driver = AntigravityDriver(lambda _: None)
    with pytest.raises(DriverError):
        await driver.start(cfg)


def test_d1_missing_binary_raises_driver_error(tmp_path, monkeypatch):
    """D1: missing `agy` on PATH raises DriverError from start()."""
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    assert shutil.which("agy") is None
    env = DriverEnv(tmp_path / "env", monkeypatch=None)
    monkeypatch.setenv("HOME", str(env.home))
    cfg = env.config()

    asyncio.run(_assert_start_error(cfg))


@pytest.mark.parametrize("method", ["initialize", "session/new"])
def test_d1_acp_rpc_error_raises_driver_error(tmp_path, monkeypatch, method):
    """D1: an ACP JSON-RPC error during startup raises DriverError."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_config(env, error_on=method)
    cfg = env.config()

    asyncio.run(_assert_start_error(cfg))


# ---- D2: ACP startup, system prompt append, add_dirs, model, MCP tools


def test_d2_start_spawns_acp_with_add_dirs_meta_mcp_and_persistence(tmp_path, monkeypatch):
    """D2: start spawns `agy acp --stdio --dangerously-skip-permissions --add-dir ...`, initializes, sends
    session/new with mcpServers and _meta, writes <state>/antigravity/<sid>.json and api-request JSONL, and emits idle."""
    env = DriverEnv(tmp_path, monkeypatch)
    dir_a, dir_b = str(tmp_path / "extra_a"), str(tmp_path / "extra_b")
    append_file = tmp_path / "prompt.md"
    append_file.write_text("Speak only via flotilla tools.")
    cfg = env.config(role="manager", add_dirs=[dir_a, dir_b], append_file=append_file)
    events: list[dict] = []

    async def run():
        async with running_driver(AntigravityDriver(events.append), cfg):
            acp_sid = acp_sid_of(env, cfg.session_id)
            sdir = acp_dir(env, acp_sid)
            assert json.loads((sdir / "argv.json").read_text()) == [
                "acp",
                "--stdio",
                "--dangerously-skip-permissions",
                "--add-dir",
                dir_a,
                "--add-dir",
                dir_b,
            ]
            assert (sdir / "cwd").read_text() == cfg.cwd
            assert json.loads((sdir / "init_params.json").read_text()) == {"protocolVersion": 1, "clientCapabilities": {}}
            assert json.loads((sdir / "mcp_servers.json").read_text()) == [
                {
                    "name": "flotilla",
                    "command": sys.executable,
                    "args": ["-P", "-m", "flotilla", "mcp-tools", "--role", "manager"],
                    "env": [],
                }
            ]
            meta = json.loads((sdir / "meta.json").read_text())
            assert meta == {"present": True, "_meta": {"antigravity": {"systemPrompt": {"append": "Speak only via flotilla tools."}}}}
            saved = json.loads(agy_meta(env.state, cfg.session_id).read_text())
            assert saved == {
                "session_id": cfg.session_id,
                "acp_session_id": acp_sid,
                "model": "gemini-2.5-pro",
                "append_sha256": hashlib.sha256(b"Speak only via flotilla tools.").hexdigest(),
            }
            records = read_jsonl(agy_jsonl(env.state, cfg.session_id))
            api_reqs = [r for r in records if r.get("querySource") == "repl_main_thread"]
            assert any((r.get("params") or {}).get("model") == "gemini-2.5-pro" for r in api_reqs), records
            assert {"type": "status", "busy": False, "phase": "idle"} in events

    asyncio.run(run())


def test_d2_start_omits_meta_without_append_file_and_switches_model(tmp_path, monkeypatch):
    """D2: when append_file is None _meta is omitted; when config.model differs from currentModelId session/set_model
    is sent and recorded."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config(model="gemini-2.5-flash", append_file=None)

    async def run():
        async with running_driver(AntigravityDriver(lambda _: None), cfg):
            acp_sid = acp_sid_of(env, cfg.session_id)
            sdir = acp_dir(env, acp_sid)
            assert json.loads((sdir / "meta.json").read_text())["present"] is False
            set_reqs = acp_requests(env, acp_sid, "session/set_model")
            assert [{"sessionId": r["params"].get("sessionId"), "modelId": r["params"].get("modelId")} for r in set_reqs] == [
                {"sessionId": acp_sid, "modelId": "gemini-2.5-flash"}
            ]
            saved = json.loads(agy_meta(env.state, cfg.session_id).read_text())
            assert saved["model"] == "gemini-2.5-flash"
            records = read_jsonl(agy_jsonl(env.state, cfg.session_id))
            assert any(
                r.get("querySource") == "repl_main_thread" and (r.get("params") or {}).get("model") == "gemini-2.5-flash" for r in records
            )

    asyncio.run(run())


# ---- D3: Resume and reload


def test_d3_start_with_resume_updates_append_and_applies_model(tmp_path, monkeypatch):
    """D3: start(resume=True) reads saved acp_session_id/model, sends changed instructions,
    and applies saved/config model when different from currentModelId."""
    env = DriverEnv(tmp_path, monkeypatch)
    append_file = tmp_path / "prompt.md"
    append_file.write_text("v1 rules")
    cfg1 = env.config(model="gemini-2.5-flash", append_file=append_file)

    async def run():
        drv1 = AntigravityDriver(lambda _: None)
        await drv1.start(cfg1)
        acp_sid = acp_sid_of(env, cfg1.session_id)
        await drv1.stop()

        append_file.write_text("v2 rules")
        # Force fake's session/resume response to report default model so driver must re-apply saved/config model
        acp_config(env, default_model="gemini-2.5-pro")
        (acp_dir(env, acp_sid) / "model").write_text("gemini-2.5-pro")

        cfg2 = replace(cfg1, model=None, resume=True)
        async with running_driver(AntigravityDriver(lambda _: None), cfg2):
            assert acp_starts(env, cfg1.session_id) == ["new", "resume"]
            res_reqs = acp_requests(env, acp_sid, "session/resume")
            assert len(res_reqs) == 1
            p = res_reqs[0]["params"]
            assert p["sessionId"] == acp_sid
            assert p["cwd"] == cfg2.cwd
            set_reqs = acp_requests(env, acp_sid, "session/set_model")
            assert set_reqs[-1]["params"]["modelId"] == "gemini-2.5-flash"
            appendix = p["_meta"]["antigravity"]["systemPrompt"]["append"]
            assert "supersede" in appendix and appendix.endswith("v2 rules")

    asyncio.run(run())


@pytest.mark.parametrize("corrupt", [False, True])
def test_d3_start_resume_missing_or_corrupt_raises_driver_error(tmp_path, monkeypatch, corrupt):
    """D3: start(resume=True) raises DriverError when <state>/antigravity/<session_id>.json is missing or corrupt."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config(resume=True)
    if corrupt:
        p = agy_meta(env.state, cfg.session_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not-json")

    asyncio.run(_assert_start_error(cfg))


def test_d3_resume_method_cancels_active_turn_and_restarts(tmp_path, monkeypatch):
    """D3: await driver.resume(session_ref) cancels an active turn, stops cleanly, and restarts with resume=True."""
    env = DriverEnv(tmp_path, monkeypatch)
    append_file = tmp_path / "prompt.md"
    append_file.write_text("before")
    cfg = env.config(append_file=append_file)

    async def run():
        async with running_driver(AntigravityDriver(lambda _: None), cfg) as drv:
            acp_sid = acp_sid_of(env, cfg.session_id)
            old_pid = int((acp_dir(env, acp_sid) / "pid").read_text())
            await drv.send("long [hold]", [])
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) >= 1, 10, 0.05)

            append_file.write_text("after")
            await drv.resume(cfg.session_id)

            assert acp_requests(env, acp_sid, "session/cancel"), "expected session/cancel before restart"
            assert acp_starts(env, cfg.session_id) == ["new", "resume"]
            new_pid = int((acp_dir(env, acp_sid) / "pid").read_text())
            assert new_pid != old_pid
            [resume] = acp_requests(env, acp_sid, "session/resume")
            agy = resume["params"].get("_meta", {}).get("antigravity", {})
            appendix = agy["systemPrompt"]["append"]
            assert "supersede" in appendix and appendix.endswith("after")

            await drv.send("post-resume", [])
            await asyncio.to_thread(wait_for, lambda: acp_inbox(env, cfg.session_id)[-1:] == ["post-resume"], 10, 0.05)

    asyncio.run(run())


def test_d3_initialize_omits_elicitation_and_rejects_unexpected_server_rpcs(tmp_path, monkeypatch):
    """D3, D5 / agy-permission-prompts D2: AntigravityDriver sends clientCapabilities: {} (no elicitation) and replies
    with JSON-RPC -32601 to unexpected server-to-client RPC requests such as elicitation/create and unknown methods
    (interactive session/request_permission is covered by test_agy_permission_prompts.py)."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()

    async def run():
        async with running_driver(AntigravityDriver(lambda _: None), cfg) as drv:
            acp_sid = acp_sid_of(env, cfg.session_id)
            init_params = json.loads((acp_dir(env, acp_sid) / "init_params.json").read_text())
            assert init_params == {"protocolVersion": 1, "clientCapabilities": {}}
            assert "elicitation" not in init_params["clientCapabilities"]

            for req_id, method, params in (
                ("srv-elicit-1", "elicitation/create", {"message": "Which port?"}),
                ("srv-unknown-1", "workspace/applyEdit", {"edit": {}}),
            ):
                res = await asyncio.to_thread(
                    acp_op, env, acp_sid, {"op": "server_request", "id": req_id, "method": method, "params": params}
                )
                assert res.get("ok") is True, res
                reply = res["reply"]
                assert reply.get("jsonrpc") == "2.0" and reply.get("id") == req_id, reply
                err = reply.get("error") or {}
                assert err.get("code") == -32601, reply
                assert "method not found" in err.get("message", "").lower(), reply
                assert method in err.get("message", ""), reply

            await drv.send("still working", [])
            await asyncio.to_thread(wait_for, lambda: acp_inbox(env, cfg.session_id) == ["still working"], 10, 0.05)

    asyncio.run(run())


# ---- D4: Send, images, mid-turn queue, peer/alert


def test_d4_send_builds_acp_blocks_image_only_and_skips_empty(tmp_path, monkeypatch):
    """D4: send formats ACP text+image blocks, omits empty text block on image-only send, and skips empty sends."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    sample_png = png((10, 200, 30))
    b64_png = base64.b64encode(sample_png).decode()

    async def run():
        async with running_driver(AntigravityDriver(lambda _: None), cfg) as drv:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("   ", [])
            await asyncio.sleep(0.05)
            assert acp_requests(env, acp_sid, "session/prompt") == []

            await drv.send("look at this", [("image/png", sample_png)])
            await drv.send("", [("image/png", sample_png)])
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 2, 10, 0.05)

            prompts = [r["params"]["prompt"] for r in acp_requests(env, acp_sid, "session/prompt")]
            assert prompts[0] == [{"type": "text", "text": "look at this"}, {"type": "image", "data": b64_png, "mimeType": "image/png"}]
            assert prompts[1] == [{"type": "image", "data": b64_png, "mimeType": "image/png"}]

    asyncio.run(run())


def test_d4_peer_and_mid_turn_queue_never_overlap_session_prompt(tmp_path, monkeypatch):
    """D4: send and peer return immediately while a turn runs (busy=True) and execute session/prompt sequentially."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()

    async def run():
        async with running_driver(AntigravityDriver(lambda _: None), cfg) as drv:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("first [hold]", [])
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 1, 10, 0.05)

            meta = {"from": "lead", "kind": "ask", "id": "m9"}
            # Must return immediately without waiting for held turn
            await asyncio.wait_for(drv.send("queued second", []), timeout=1.0)
            await asyncio.wait_for(drv.peer("check CI", meta), timeout=1.0)
            await asyncio.sleep(0.05)
            assert len(acp_inbox(env, cfg.session_id)) == 1

            acp_op(env, acp_sid, {"op": "release"})
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 3, 10, 0.05)

            got = acp_inbox(env, cfg.session_id)
            assert got == ["first [hold]", "queued second", peer_block("check CI", meta)]
            prompt_reqs = acp_requests(env, acp_sid, "session/prompt")
            assert all(not r["turn_active"] for r in prompt_reqs), prompt_reqs

    asyncio.run(run())


# ---- D5: ACP streaming, tool calls, usage, and normalized transcript JSONL


def test_d5_streaming_tool_calls_usage_and_normalized_jsonl(tmp_path, monkeypatch):
    """D5: agent_message_chunk, tool_call, tool_call_update, usage_update emit Driver events and normalize into
    Claude-compatible JSONL read identically by AntigravityTranscripts, Transcript, ChatReader, UsageCounter."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    shot = png((200, 10, 10))

    async def run():
        async with running_driver(AntigravityDriver(events.append), cfg) as drv:
            await drv.send("check [tool_then_text]", [("image/png", shot)])
            await asyncio.to_thread(
                wait_for, lambda: len(events) >= 2 and events[-1] == {"type": "status", "busy": False, "phase": "idle"}, 10, 0.05
            )
            await drv.send("run [tool_fail]", [])
            await asyncio.to_thread(
                wait_for,
                lambda: sum(1 for e in events if e.get("type") == "message" and e["message"].get("kind") == "tool_result") == 2,
                10,
                0.05,
            )
            await drv.peer("lead stopped", {"kind": "session"})
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 3, 10, 0.05)
            await asyncio.sleep(0.05)

    asyncio.run(run())

    deltas = events_of_type(events, "delta")
    delta_text = "".join(e["text"] for e in deltas)
    assert delta_text.startswith("before after"), delta_text
    assert peer_block("lead stopped", {"kind": "session"}) in delta_text, delta_text
    assert all(e["block"] == "text" for e in deltas)
    assert {"type": "block_end"} in events
    assert {"type": "status", "busy": True, "phase": "tool"} in events
    assert {"type": "status", "busy": True, "phase": "model"} in events

    msgs = [e["message"] for e in events if e.get("type") == "message"]
    assistants = [m["text"] for m in msgs if m.get("kind") == "assistant"]
    assert "before " in assistants and "after" in assistants
    assert all(m.get("agent") is None and m.get("ts") for m in msgs if m.get("kind") == "assistant")

    tool_uses = [m for m in msgs if m.get("kind") == "tool_use"]
    assert any(m["id"] == "tc-1" and m["tool"] == "Bash" and m["input"] == {"command": "echo hi"} for m in tool_uses)
    tool_results = {m["id"]: m for m in msgs if m.get("kind") == "tool_result"}
    assert tool_results["tc-1"]["error"] is False
    assert "hi" in str(tool_results["tc-1"]["result"])
    assert tool_results["tc-err"]["error"] is True

    usage_events = events_of_type(events, "usage")
    assert {"type": "usage", "context": doing.context(1200, 100000), "cost_usd": None} in usage_events

    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    source = AntigravityDriver.chat_source(env.claude_home, cfg.session_id, state=env.state)
    assert isinstance(source, AntigravityTranscripts)
    assert source.subagents == {}
    assert source.loads() == []
    source.update(env.harness)
    assert source.main is not None

    items = source.main.chat.items
    kinds = [i["kind"] for i in items]
    assert "user" in kinds and "tool" in kinds and "assistant" in kinds and "alert" in kinds
    user_item = next(i for i in items if i["kind"] == "user")
    assert user_item["text"] == "check [tool_then_text]"
    assert len(user_item["images"]) == 1

    # Direct ChatReader & UsageCounter compatibility check
    reader = ChatReader()
    for rec in read_jsonl(jsonl_path):
        reader.add(rec)
    assert reader.items == items
    counter = UsageCounter()
    for rec in read_jsonl(jsonl_path):
        counter.add(rec)
    assert counter.result() is not None


def test_d5_unexpected_eof_emits_error_ended_and_idle(tmp_path, monkeypatch):
    """D5: unexpected subprocess exit during a turn emits error(ended=True) and status(busy=False, phase='idle')."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        await drv.send("boom [eof]", [])
        await asyncio.to_thread(wait_for, lambda: any(e.get("type") == "error" and e.get("ended") for e in events), 10, 0.05)

    asyncio.run(run())
    assert any(e.get("type") == "error" and e.get("ended") is True for e in events), events
    assert events[-1] == {"type": "status", "busy": False, "phase": "idle"}, events


# ---- D6: Interrupt, set_model, stop, unsupported questions


def test_d6_interrupt_set_model_stop_and_unsupported_methods(tmp_path, monkeypatch):
    """D6: interrupt sends session/cancel, set_model updates config/json/JSONL, stop sends session/close and ends
    subprocess, answer raises NoQuestion, open_questions is [], and stopping an unknown subagent raises DriverError."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()

    async def run():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        pid = int((acp_dir(env, acp_sid) / "pid").read_text())

        assert drv.open_questions() == []
        with pytest.raises(NoQuestion):
            await drv.answer("q1", {"Which?": "A"})
        with pytest.raises(DriverError):
            await drv.stop_subagent("sub1")

        await drv.send("wait [hold]", [])
        await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 1, 10, 0.05)
        await drv.interrupt()
        await asyncio.to_thread(wait_for, lambda: bool(acp_requests(env, acp_sid, "session/cancel")), 5, 0.05)
        cancel_reqs = acp_requests(env, acp_sid, "session/cancel")
        assert cancel_reqs[-1]["params"] == {"sessionId": acp_sid}

        await drv.set_model("claude-opus-4-6")
        assert drv.config.model == "claude-opus-4-6"
        assert json.loads(agy_meta(env.state, cfg.session_id).read_text())["model"] == "claude-opus-4-6"
        set_reqs = acp_requests(env, acp_sid, "session/set_model")
        assert set_reqs[-1]["params"] == {"sessionId": acp_sid, "modelId": "claude-opus-4-6"}
        assert any(
            r.get("querySource") == "repl_main_thread" and (r.get("params") or {}).get("model") == "claude-opus-4-6"
            for r in read_jsonl(agy_jsonl(env.state, cfg.session_id))
        )

        await drv.stop()
        assert acp_requests(env, acp_sid, "session/close")
        assert await asyncio.to_thread(wait_for, lambda: not Path(f"/proc/{pid}").exists(), 5, 0.05)

    asyncio.run(run())


# ---- D7: Host process detection and Server/Board callers


def test_d7_agent_commands():
    """D7: agent_commands maps 'claude' -> ('claude',), 'antigravity' -> ('agy',), and others -> (agent,)."""
    assert agent_commands("claude") == ("claude",)
    assert agent_commands("antigravity") == ("agy",)
    assert agent_commands("custom-agent") == ("custom-agent",)


@needs_screen
def test_d7_board_lifecycle_activity_model_images_peers_and_refusals(ctl, monkeypatch):
    """D7: end-to-end Antigravity session via CLI and POST /api/sessions: agent/driver fields, idle activity,
    board_status in peers, empty model stays None (not 'opus'), chat+image route, ask_user, and Claude-only refusals."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)
    no_default_edges(ctl)

    a = ctl.name()
    r = cli(ctl, "new", a, "--driver", "antigravity", timeout=60)
    assert r.returncode == 0, r.stderr
    assert f"started {a} (antigravity, SDK) in " in r.stdout

    sa = ctl.wait_session(a, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    assert (sa["agent"], sa["driver"], sa["kind"]) == ("antigravity", "antigravity", "sdk")
    assert sa["capabilities"] == EXPECTED_CAPABILITIES
    sid_a = sa["session_id"]

    # Idle antigravity stays idle in activity (not stuck in phase='model')
    b = ctl.wait_board(lambda bd: (bd["sessions"].get(a, {}).get("activity") or {}).get("kind") == "idle", timeout=15)
    assert b["sessions"][a]["activity"]["kind"] == "idle", b["sessions"][a]["activity"]

    # POST /api/sessions with empty model does not default to 'opus' for antigravity
    g2 = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": g2, "driver": "antigravity", "model": ""}]}, timeout=60)
    assert status == 200 and body[0]["ok"] is True, body
    sg2 = ctl.wait_session(g2, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    sid_g2 = sg2["session_id"]
    acp_sid_g2 = acp_sid_of(ctl, sid_g2)
    set_models = [req["params"].get("modelId") for req in acp_requests(ctl, acp_sid_g2, "session/set_model")]
    assert "opus" not in set_models, set_models

    # Busy -> idle status & chat/image route
    shot = png((0, 128, 255))
    up_dir = ctl.state / "uploads" / sid_a
    up_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    shot_path = up_dir / "20261116T120000Z-shot.png"
    shot_path.write_bytes(shot)
    shot_path.chmod(0o600)
    assert post(ctl, f"/api/sessions/{a}/send", {"text": f"see [tool_then_text]\n[image: {shot_path}]"})[0] == 200
    assert wait_for(lambda: len(ctl.get_json(f"/api/sessions/{a}/chat")["items"]) >= 3, 15, 0.1)
    chat = ctl.get_json(f"/api/sessions/{a}/chat")
    u_item = next(i for i in chat["items"] if i["kind"] == "user")
    assert len(u_item["images"]) == 1
    img_idx = chat["items"].index(u_item)
    st_code, headers, raw = ctl.http(f"/api/sessions/{a}/chat/{img_idx}/images/0")
    assert (st_code, headers.get("Content-Type"), raw) == (200, "image/png", shot)

    # peers MCP tool reports Antigravity peer using board_status ('idle', not 'unknown')
    edge(ctl, a, g2)
    edge(ctl, g2, a)
    peers_res = acp_op(ctl, acp_sid_of(ctl, sid_a), {"op": "call_mcp", "name": "peers", "arguments": {}})
    assert not peers_res["call"]["result"].get("isError"), peers_res
    peers_text = "".join(c.get("text", "") for c in peers_res["call"]["result"]["content"])
    assert g2 in peers_text and "idle" in peers_text, peers_text

    # ask_user works via mcp-tools without questions capability
    ask_res = acp_op(ctl, acp_sid_of(ctl, sid_a), {"op": "call_mcp", "name": "ask_user", "arguments": {"question": "Which port?"}})
    assert not ask_res["call"]["result"].get("isError"), ask_res

    # Claude-only CLI convert remains refused for Antigravity; /subagents is exposed (D3)
    r_conv = cli(ctl, "convert", a, "--yes", timeout=30)
    assert r_conv.returncode != 0
    sub_st, _, sub_body = ctl.http(f"/api/sessions/{a}/subagents")
    assert (sub_st, json.loads(sub_body)) == (200, [])


# ---- D8: Frontend UI


def test_d8_frontend_driver_constants_and_dialog_suggestions():
    """D8/M4: Register all drivers and keep the current Antigravity fallback options."""
    model_ts = (REPO / "frontend" / "src" / "entities" / "sessions" / "model.ts").read_text()
    dialog_tsx = (REPO / "frontend" / "src" / "entities" / "sessions" / "NewSessionsDialog.tsx").read_text()
    assert "DRIVERS = ['claude', 'antigravity', 'codex', 'opencode']" in model_ts
    assert "only Claude is registered" not in dialog_tsx
    assert "gemini-4-argon" not in dialog_tsx
    assert "gemini-4-argon" not in model_ts
    assert "MODEL_SUGGESTIONS" in model_ts
    assert "MODEL_SUGGESTIONS" in dialog_tsx
    assert "driverModelOptions" in dialog_tsx
    assert "from './model'" in dialog_tsx
    for model_id in (
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-medium",
        "gemini-4-carbon-high",
        "gemini-4-carbon-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-medium",
        "claude-opus-5-5-medium",
        "claude-sonnet-5-5-medium",
    ):
        assert model_id in model_ts


# ---- D9: Property test


_NONEMPTY_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=24).filter(lambda s: bool(s.strip()))
_OP_STRATEGY = st.lists(
    st.one_of(
        st.tuples(st.just("send"), _NONEMPTY_TEXT, st.booleans()),
        st.tuples(st.just("peer"), _NONEMPTY_TEXT, st.sampled_from(["ask", "session"])),
        st.tuples(st.just("tool"), st.sampled_from(["completed", "failed", "cancelled"]), st.none()),
    ),
    min_size=1,
    max_size=5,
)


@given(ops=_OP_STRATEGY)
def test_d9_property_acp_updates_normalize_for_transcript_and_capabilities(ops):
    """D9: for generated sequences of sends, peers, and ACP tool/text/usage updates, normalized JSONL fed into
    Transcript.update() yields matching items with non-None result on completed tool calls, and capabilities match
    CAPABILITIES with booleans only."""
    caps = AntigravityDriver.capabilities()
    assert tuple(caps) == CAPABILITIES
    assert all(type(v) is bool for v in caps.values())

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        env = DriverEnv(root, monkeypatch=None)
        old_path = os.environ.get("PATH", "")
        old_home = os.environ.get("HOME")
        os.environ["PATH"] = f"{env.bin}:{old_path}"
        os.environ["HOME"] = str(env.home)
        try:
            cfg = env.config()
            sample = png((1, 2, 3))

            async def run():
                drv = AntigravityDriver(lambda _: None)
                await drv.start(cfg)
                try:
                    expected_users = 0
                    expected_peers = 0
                    completed_tools = 0
                    for kind, arg1, arg2 in ops:
                        if kind == "send":
                            imgs = [("image/png", sample)] if arg2 else []
                            await drv.send(arg1, imgs)
                            expected_users += 1
                        elif kind == "peer":
                            meta = {"from": "lead", "kind": arg2, "id": "m1"} if arg2 == "ask" else {"kind": arg2}
                            await drv.peer(arg1, meta)
                            expected_peers += 1
                        else:
                            tag = "[tool_then_text]" if arg1 == "completed" else "[tool_fail]"
                            await drv.send(f"run {tag}", [])
                            expected_users += 1
                            if arg1 == "completed":
                                completed_tools += 1
                    total = expected_users + expected_peers
                    await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == total, 15, 0.02)
                    await asyncio.sleep(0.05)
                    return expected_users, expected_peers, completed_tools
                finally:
                    await drv.stop()

            exp_u, exp_p, exp_tools = asyncio.run(run())
            source = AntigravityDriver.chat_source(env.claude_home, cfg.session_id, state=env.state)
            source.update(env.harness)
            assert source.main is not None
            items = source.main.chat.items
            users = [i for i in items if i["kind"] == "user"]
            tools = [i for i in items if i["kind"] == "tool"]
            peer_items = [i for i in items if i["kind"] in ("message", "alert")]
            assert len(users) == exp_u
            assert len(peer_items) == exp_p
            if exp_tools:
                completed = [t for t in tools if not t.get("error")]
                assert len(completed) >= exp_tools
                assert all(t.get("result") is not None for t in completed)
        finally:
            os.environ["PATH"] = old_path
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
