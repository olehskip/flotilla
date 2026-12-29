"""Exercise the Flotilla-controlled prefix at each driver boundary."""

import asyncio
import json
import time
from dataclasses import replace

import pytest
from acp_fake import acp_requests, acp_sid_of, acp_starts
from codex_fake import requests as codex_requests
from conftest import REPO, needs_screen
from ctl_fixtures import start
from mcp_fixtures import mcp_session
from night_helpers import contract, edge, no_default_edges
from test_agy_background_tasks import IDLE_STATUS, _await, agy_bg_env  # noqa: F401
from test_alert_user import Stdio
from test_codebase_memory import _install_fake_cbm, _make_scratch_server, _session_new
from test_codex_steer_visibility import CodexDriverEnv
from test_opencode_driver import direct, eventually, kind, project, requests  # noqa: F401
from test_r3_alerts import alerts, new_alerts, set_summary, settle
from test_r3_mcp import COMMON_TOOLS, MANAGER_ACTION_TOOLS, MANAGER_TOOLS
from test_sessions_table import BODY_HEAD, _run_node, needs_node

from flotilla import control
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.coordination.graph import contract_text
from flotilla.coordination.tools import tools_for


@pytest.mark.parametrize("name,role", [("A", "worker"), ("A", "verifier"), ("A", "manager"), ("manager", "worker")])
@pytest.mark.parametrize("memory", [False, True])
def test_contract_bytes_ignore_live_state(tmp_path, monkeypatch, name, role, memory):
    """D4/D7. Preserve exact prompt bytes across edge, isolation, status and clock changes."""
    parts = [contract().replace("{name}", name)]
    if role != "worker":
        parts.append((REPO / "prompts" / f"{role}.md").read_text())
    if memory:
        parts.append((REPO / "prompts" / "codebase-memory.md").read_text())
    expected = "\n".join(parts)
    monkeypatch.setenv(
        "FLOTILLA_CODEBASE_MEMORY_BIN", str(_install_fake_cbm(tmp_path / "bin"))
    )
    server = _make_scratch_server(
        tmp_path,
        [
            _session_new(n, f"id-{n}", cwd=str(tmp_path))
            for n in (name, "peer-b", "peer-c")
        ],
    )
    peers = server.log.board["sessions"]
    peers[name].update(role=role, codebase_memory=memory)
    expected_file = contract_text(name, role, codebase_memory=memory, cwd=tmp_path)
    edges = [[name, "peer-b"], [name, "peer-c"]]
    try:
        for i, graph in enumerate(([], edges[:1], edges, edges[::-1], edges)):
            monkeypatch.setattr(time, "time", lambda i=i: 1_800_000_000 + i * 3600)
            peers["peer-b"].update(
                summary=f"builds-{i}",
                running=i > 1,
                busy=i == 2,
                open=i,
                isolated=i == 4,
            )
            (server.config.home / "graph.json").write_text(json.dumps({"edges": graph}))
            actual = contract_text(name, role, codebase_memory=memory)
            assert (
                control.write_prompt(server, name, peers[name]).read_text()
                == expected_file
            )
            assert actual == expected
            assert "{speaks_to}" not in actual and "{name}" not in actual
            assert "peer-b" not in actual and "peer-c" not in actual
            assert (
                actual.count("# Speaking contract (flotilla)")
                == actual.count("## The tools")
                == 1
            )
    finally:
        server.log.db.close()


def test_antigravity_requests_across_resume_and_reloads(agy_bg_env):
    """D1/D2. Append once at creation since native resume retains the initial contract (m1426)."""
    env, _ = agy_bg_env
    path = env.state / "A.md"
    cfg = env.config(append_file=path)

    async def exercise():
        """Stop once and rebuild the file for each new driver instance."""
        for index, message in enumerate(("ping", None, None, "pong")):
            path.write_text(contract_text("A"))
            events = []
            driver = AntigravityDriver(events.append)
            await driver.start(replace(cfg, resume=index > 0))
            try:
                native = acp_sid_of(env, cfg.session_id)
                if not index:
                    saved = native
                assert native == saved
                method = "session/resume" if index else "session/new"
                params = acp_requests(env, saved, method)[-1]["params"]
                if index:
                    assert params["sessionId"] == saved
                current = path.read_text()
                assert current.count("# Speaking contract (flotilla)") == current.count("## The tools") == 1
                if not index:
                    assert params["_meta"]["antigravity"]["systemPrompt"]["append"] == current
                    assert json.dumps(params).count("# Speaking contract (flotilla)") == 1
                    assert json.dumps(params).count("## The tools") == 1
                if message:
                    await _await(lambda events=events: IDLE_STATUS in events)
                    events.clear()
                    await driver.send(message, [])
                    await _await(lambda events=events: events[-1:] == [IDLE_STATUS])
            finally:
                await driver.stop()
        assert acp_starts(env, cfg.session_id) == ["new", "resume", "resume", "resume"]
        assert [r["params"]["prompt"] for r in acp_requests(env, saved, "session/prompt")] == [
            [{"type": "text", "text": t}] for t in ("ping", "pong")
        ]
        resumes = acp_requests(env, saved, "session/resume")
        assert len(resumes) == 3
        for request in resumes:
            params = request["params"]
            assert "append" not in params.get("_meta", {}).get("antigravity", {}).get("systemPrompt", {})
            assert "# Speaking contract (flotilla)" not in json.dumps(params)
            assert "## The tools" not in json.dumps(params)

    asyncio.run(exercise())


@pytest.mark.parametrize("with_file", [True, False])
def test_antigravity_custom_text(agy_bg_env, with_file):
    """D10. Send changed append_file on resume once, omit on a second unchanged resume, and preserve quoted headings."""
    env, _ = agy_bg_env
    path = env.state / "custom.md"
    quoted = "  quoted\n# Speaking contract (flotilla)\n## The tools\n  "
    path.write_text("v1 rules")
    cfg = env.config(append_file=path if with_file else None)

    async def exercise():
        """Resume after edit, resume again unchanged, then start a distinct conversation from the same file."""
        events = []
        driver = AntigravityDriver(events.append)
        await driver.start(cfg)
        try:
            native = acp_sid_of(env, cfg.session_id)
            [new] = acp_requests(env, native, "session/new")
            initial = new["params"].get("_meta", {}).get("antigravity", {})
            if with_file:
                assert initial["systemPrompt"] == {"append": "v1 rules"}
            else:
                assert "systemPrompt" not in initial
            updated = "v2 rules\n" + quoted
            path.write_text(updated)
            await driver.resume(cfg.session_id)
            await driver.resume(cfg.session_id)
            resumes = acp_requests(env, native, "session/resume")
            assert len(resumes) == 2
            assert all(r["params"]["sessionId"] == native for r in resumes)
            agy_first = resumes[0]["params"].get("_meta", {}).get("antigravity", {})
            agy_second = resumes[1]["params"].get("_meta", {}).get("antigravity", {})
            if with_file:
                first_append = agy_first.get("systemPrompt", {}).get("append", "")
                assert updated in first_append, first_append
            else:
                assert "append" not in agy_first.get("systemPrompt", {})
            assert "append" not in agy_second.get("systemPrompt", {})
            events.clear()
            await driver.send(quoted, [])
            await _await(lambda events=events: events[-1:] == [IDLE_STATUS])
            [request] = acp_requests(env, native, "session/prompt")
            assert request["params"]["prompt"] == [{"type": "text", "text": quoted}]
        finally:
            await driver.stop()
        fresh = env.config(append_file=cfg.append_file)
        other = AntigravityDriver(lambda _: None)
        await other.start(fresh)
        try:
            new_id = acp_sid_of(env, fresh.session_id)
            assert new_id != native
            [created] = acp_requests(env, new_id, "session/new")
            meta = created["params"].get("_meta", {}).get("antigravity", {})
            if with_file:
                assert meta["systemPrompt"] == {"append": path.read_text()}
                assert json.dumps(created["params"]).count("v2 rules") == 1
            else:
                assert "systemPrompt" not in meta
        finally:
            await other.stop()

    asyncio.run(exercise())


@pytest.mark.parametrize("with_file", [True, False])
def test_claude_and_codex_instructions(tmp_path, monkeypatch, with_file):
    """D6. Keep the rendered append separate from the task on start and resume."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    path = tmp_path / "contract.md"
    path.write_text(contract_text("A"))
    cfg = replace(env.config(), append_file=path if with_file else None)
    binary = env.bin / "claude"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    for resume in (False, True):
        claude = ClaudeDriver(lambda _: None)
        claude.config = replace(cfg, resume=resume)
        prompt = claude.options().system_prompt
        if with_file:
            assert prompt["append"] == path.read_text()
        else:
            assert "append" not in (prompt or {})

    async def exercise():
        """Run Codex against the app-server fake."""
        driver = CodexDriver(lambda _: None)
        await driver.start(cfg)
        try:
            await driver.resume(cfg.session_id)
            await driver.send("ping", [])
            await eventually(lambda: codex_requests(env, "turn/start"))
        finally:
            await driver.stop()

    asyncio.run(exercise())
    for method in ("thread/start", "thread/resume"):
        [request] = codex_requests(env, method)
        if with_file:
            assert request["params"]["developerInstructions"] == path.read_text()
        else:
            assert "developerInstructions" not in request["params"]
    [turn] = codex_requests(env, "turn/start")
    assert [part["text"] for part in turn["params"]["input"]] == ["ping"]


def test_opencode_attach_keeps_tools_and_first_prompt(direct, monkeypatch):
    """D2/D3. Keep OpenCode MCP stable and send the pending contract once with the first turn."""
    cfg, wire = direct
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    _install_fake_cbm(wire.parent / "bin")
    path = wire.parent / "contract.md"
    path.write_text(contract_text("A"))
    cfg = replace(cfg, append_file=path, codebase_memory=True)

    async def exercise():
        """Exercise both native attach methods before the first turn."""
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(cfg)
        await driver.stop()
        await driver.resume(cfg.session_id)
        await driver.stop()
        wire.with_suffix(".load-only").touch()
        await driver.resume(cfg.session_id)
        try:
            await driver.send("ping", [])
            await eventually(lambda: any(e["message"].get("text") == "Ack ping" for e in kind(events, "message")))
        finally:
            await driver.stop()

    asyncio.run(exercise())
    servers = []
    for method in ("session/new", "session/resume", "session/load"):
        [request] = requests(wire, method)
        assert "# Speaking contract" not in json.dumps(request)
        servers.append(request["params"]["mcpServers"])
    assert servers[0] == servers[1] == servers[2]
    assert {s["name"] for s in servers[0]} == {"flotilla", "codebase-memory-mcp"}
    [request] = requests(wire, "session/prompt")
    instructions, user = request["params"]["prompt"]
    assert instructions["type"] == "text"
    assert instructions["text"].count(path.read_text()) == 1
    assert user == {"type": "text", "text": "ping"}


@pytest.mark.parametrize("role", ["worker", "manager", "verifier"])
def test_ordered_tool_visibility(role, monkeypatch):
    """D8. Preserve ordered definitions and role restrictions across clocks and delegate IDs."""
    for delegate in (False, True):
        snapshots = []
        for i in (1, 2):
            monkeypatch.setattr(time, "time", lambda i=i: 1_800_000_000 + i * 3600)
            definitions = tools_for(role, delegate_id=f"d{i}" if delegate else None)
            expected = MANAGER_TOOLS if role == "manager" else COMMON_TOOLS
            if delegate:
                excluded = {"delegate", "delegate_send", "delegate_stop", *MANAGER_ACTION_TOOLS}
                expected = [n for n in expected if n not in excluded]
            assert sorted(t.name for t in definitions) == expected
            snapshots.append(json.dumps([(t.name, t.description, t.schema) for t in definitions]))
        assert snapshots[0] == snapshots[1]


@needs_screen
def test_sdk_and_stdio_tool_lists_across_graph_changes(mc):
    """D5/D8. Update live peers while preserving ordered SDK and board MCP definitions."""
    start(mc)
    no_default_edges(mc)
    a, fake, tools = mcp_session(mc)
    b, _, _ = mcp_session(mc)
    stdio = Stdio(mc, a)
    try:
        expected = [(t.name, t.description, t.schema) for t in tools_for("worker")]
        set_summary(mc, b, "builds")
        settle()
        snapshots = []
        for i, peers in enumerate(([], [b], [])):
            before = len(alerts(mc))
            if peers:
                edge(mc, a, b)
            elif i:
                assert mc.cli("graph", "rm", a, b).returncode == 0
            if i:
                message = f"You can now message {b}: builds" if peers else f"You can no longer message {b}."
                assert (a, "graph", [message]) in new_alerts(mc, before, [a, b], want_count=2)
            live = tools.call("peers")
            assert [p["name"] for p in live] == peers
            if peers:
                assert live[0]["summary"] == "builds"
            sdk = mc.sdk_op(fake["session_id"], {"op": "tools"})["result"]["tools"]
            snapshot = []
            for listing in (sdk, stdio.tools().values()):
                triples = [(t["name"], t["description"], t["inputSchema"]) for t in listing]
                snapshot.append(json.dumps(triples))
            snapshots.append(snapshot)
        assert snapshots[0] == snapshots[1] == snapshots[2]
        for wire in snapshots[0]:
            assert json.loads(wire) == json.loads(json.dumps(expected))
            for (_, _, actual), (_, _, schema) in zip(json.loads(wire), expected, strict=True):
                assert list(actual["properties"]) == list(schema["properties"])
    finally:
        stdio.close()


@needs_node
def test_token_tooltip_cache_line():
    """D14. Keep token counts visible and display a cache line only for measured rates."""
    cells = _run_node(
        BODY_HEAD
        + r"""
const columns = columnsFor("activity").filter(c => c.key === "tokens");
const cells = [0.6, 0, null, undefined].map(rate => {
  const a = row("A");
  a.usage.tokens.input = 123;
  if (rate !== undefined) a.usage.cache_hit_rate = rate;
  const cell = columns[0].render(undefined, a, 0);
  return [cell.props.children, cell.props.title];
});
console.log(JSON.stringify(cells));
"""
    )
    for (count, tooltip), line in zip(cells, ["Cache hit 60%", "Cache hit 0%", None, None], strict=True):
        assert str(count) == "123"
        assert "123 tokens" in tooltip
        if line:
            assert line in tooltip
        else:
            assert "Cache hit" not in tooltip
