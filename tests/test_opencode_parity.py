"""Check the OpenCode ACP boundary against a local, deterministic peer."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from test_opencode_driver import (
    direct,  # noqa: F401
    eventually,
    idle,
    kind,
    project,  # noqa: F401
    prompt_texts,
    requests,
    tool_script,
)

from flotilla.drivers import DELEGATE_DRIVERS, DRIVERS
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.lifecycle.snapshots import HANDOFF_REQUEST


@asynccontextmanager
async def opened(config):
    """Start an isolated driver and close it even on a failed assertion."""
    events = []
    driver = OpenCodeDriver(events.append)
    await driver.start(config)
    try:
        yield driver, events
    finally:
        await driver.stop()


def history(config):
    """Read the recorded blocks from a new reader, independent of live events."""
    path = config.serve_socket.parent / "opencode" / f"{config.session_id}.jsonl"
    return [json.loads(line)["message"] for line in path.read_text().splitlines()]


def test_registry():
    """D1. Register all board capabilities and headless support."""
    assert DRIVERS["opencode"] is OpenCodeDriver
    assert "opencode" in DELEGATE_DRIVERS
    flags = OpenCodeDriver.capabilities()
    for name in [
        "peer_input",
        "set_model",
        "images",
        "thinking",
        "delegates",
        "fork",
        "snapshots",
        "compact_clear",
        "streaming",
        "questions",
        "interrupt",
    ]:
        assert flags[name] is True


@pytest.mark.parametrize("load", [False, True])
def test_first_prompt_resume_and_selector(direct, load, monkeypatch):  # noqa: F811
    """D2, D3, D5, D6. Keep contract and image payloads separate across launches."""
    config, wire = direct
    contract = wire.with_suffix(".md")
    contract.write_text("Contract for worker A.")
    cbm = wire.parent / "bin" / "codebase-memory-mcp"
    cbm.write_text("#!/bin/sh\nexit 0\n")
    cbm.chmod(0o755)
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(cbm))
    config = replace(config, append_file=contract, model="p/a", codebase_memory=True)
    if load:
        wire.with_suffix(".load-only").touch()

    async def exercise():
        """Run two completely independent instances with the same mapping."""
        async with opened(config) as (driver, events):
            assert requests(wire, "session/set_config_option") == []
            assert kind(events, "models")[-1]["models"] == [
                {"id": "p/a", "name": "Alpha"},
                {"id": "p/b", "name": "Beta"},
            ]
            await driver.set_model("p/b")
            await driver.send_with_ref("hello", [("image/png", b"abc")], "u1")
            await eventually(lambda: idle(events))
        async with opened(replace(config, resume=True, model=None)) as (driver, events):
            await driver.send("again", [("image/png", b"abc")])
            await eventually(lambda: idle(events))

    asyncio.run(exercise())
    [new] = requests(wire, "session/new")
    [resume] = requests(wire, "session/load" if load else "session/resume")
    for record in (new, resume):
        assert record["params"]["cwd"] == config.cwd
        servers = {row["name"]: row for row in record["params"]["mcpServers"]}
        assert set(servers) == {"flotilla", "codebase-memory-mcp"}
        assert "mcp-tools" in servers["flotilla"]["args"]
    switch = {
        "sessionId": resume["params"]["sessionId"],
        "configId": "model",
        "value": "p/b",
    }
    assert [row["params"] for row in requests(wire, "session/set_config_option")] == [
        switch,
        switch,
    ]
    first, second = [
        row["params"]["prompt"] for row in requests(wire, "session/prompt")
    ]
    instructions = first[0]["text"]
    assert contract.read_text() in instructions
    assert all(
        word in instructions.lower()
        for word in ("neutral", "flotilla", "opencode", "cli")
    )
    image = {"type": "image", "mimeType": "image/png", "data": "YWJj"}
    assert first[1:] == [{"type": "text", "text": "hello"}, image]
    assert second == [{"type": "text", "text": "again"}, image]
    assert [row["content"] for row in history(config) if row["role"] == "user"] == [
        [
            {"type": "text", "text": text},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"},
            },
        ]
        for text in ("hello", "again")
    ]


def test_peer_alert_queue(direct):  # noqa: F811
    """D4. Preserve peer and alert attribution behind an active prompt."""
    config, wire = direct

    async def exercise():
        """Observe the queued inputs before releasing the active turn."""
        async with opened(config) as (driver, events):
            await driver.send("hold", [])
            await eventually(lambda: kind(events, "delta"))
            await driver.peer("hello", {"from": "bob", "kind": "ask", "id": "m7"})
            await driver.peer("ping", {"kind": "resource"})
            assert kind(events, "input_queue")[-1]["items"] == [
                {"kind": "peer", "ref": "m7"},
                {"kind": "alert", "ref": None},
            ]
            assert prompt_texts(wire) == ["hold"]
            await driver.interrupt()
            await eventually(lambda: idle(events))

    asyncio.run(exercise())
    expected = [
        "hold",
        '<flotilla-peer from="bob" kind="ask" id="m7">hello</flotilla-peer>',
        '<flotilla-alert kind="resource">ping</flotilla-alert>',
    ]
    assert prompt_texts(wire) == expected
    assert [
        row["content"][0]["text"] for row in history(config) if row["role"] == "user"
    ] == expected


def test_thoughts_and_tool_deltas(direct):  # noqa: F811
    """D7. Close thoughts before tools and forward only new tool output."""
    config, _ = direct
    prompt = tool_script(
        *(
            {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": letter},
            }
            for letter in "ab"
        ),
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "t",
            "title": "Read",
            "rawInput": {"path": "x"},
            "rawOutput": "a",
            "status": "in_progress",
        },
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t",
            "status": "in_progress",
            "rawOutput": "ab",
        },
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t",
            "status": "completed",
            "rawOutput": "ab",
        },
        {"text": "done"},
    )

    async def exercise():
        """Inspect both transient and durable outputs."""
        async with opened(config) as (driver, events):
            await driver.send(prompt, [])
            await eventually(lambda: idle(events))
            assert [(e["block"], e["text"]) for e in kind(events, "delta")] == [
                ("thinking", "a"),
                ("thinking", "b"),
                ("text", "done"),
            ]
            assert [e["text"] for e in kind(events, "tool_output")] == ["a", "b"]

    asyncio.run(exercise())
    blocks = [block for row in history(config) for block in row["content"]]
    assert [block["type"] for block in blocks] == [
        "text",
        "thinking",
        "tool_use",
        "tool_result",
        "text",
    ]
    assert blocks[1]["thinking"] == "ab"


def test_usage_replay(direct):  # noqa: F811
    """D8. Reconcile interim usage with final spend after a restart."""
    config, _ = direct
    expected = {"used": 120, "window": 1000, "pct": 12.0}

    async def exercise():
        """Check the final reported context and the cost of one turn."""
        async with opened(config) as (driver, events):
            await driver.send("metered", [])
            await eventually(lambda: idle(events))
            last = kind(events, "usage")[-1]
            assert last["context"] == expected
            assert last["cost_usd"] == pytest.approx(0.00014)

    asyncio.run(exercise())
    state = config.serve_socket.parent
    source = OpenCodeDriver.chat_source(state, config.session_id, state)
    source.update(None)
    assert source.main.usage.reported_context == expected
    assert source.main.usage.result()["cost_usd"] == pytest.approx(0.00014)


@pytest.mark.parametrize("child", [False, True])
def test_snapshot_forks_on_launch(direct, child):  # noqa: F811
    """D2, D3, D5, D10. Fork independent native history with the target identity."""
    config, wire = direct
    state = config.serve_socket.parent
    directory = state / "opencode"
    saved = wire.parent / "snapshot"
    contract = wire.with_suffix(".md")
    contract.write_text("Parent instructions")
    config = replace(config, append_file=contract, model="p/b")

    async def exercise():
        """Copy the checkpoint and verify the parent is never written through."""
        async with opened(config) as (driver, events):
            await driver.send("original", [])
            await eventually(lambda: idle(events))
        assert len(requests(wire, "session/set_config_option")) == 1
        parent = OpenCodeDriver.native_conversation(state, config.session_id)
        OpenCodeDriver.save_snapshot(directory, config.session_id, saved, fork=child)
        assert OpenCodeDriver.restore_reuses(saved, config.session_id) is None
        OpenCodeDriver.restore_snapshot(
            saved, config.session_id, directory, "copy-id", fork=child
        )
        if child:
            contract.write_text("Child instructions")
        copy = replace(config, session_id="copy-id", resume=True, handoff=not child)
        first_prompt = "next" if child else HANDOFF_REQUEST
        async with opened(copy) as (driver, events):
            await driver.send(first_prompt, [])
            await driver.send("last", [])
            await eventually(lambda: idle(events))
            if not child:
                assert "Continue from: original" in [
                    event["message"].get("text") for event in kind(events, "message")
                ]
        [fork] = requests(wire, "session/fork")
        assert fork["params"]["sessionId"] == parent
        assert fork["params"]["cwd"] == config.cwd
        assert [s["name"] for s in fork["params"]["mcpServers"]] == (
            ["flotilla"] if child else []
        )
        assert OpenCodeDriver.native_conversation(state, config.session_id) == parent
        native = OpenCodeDriver.native_conversation(state, copy.session_id)
        assert native and native != parent
        _, first, second = requests(wire, "session/prompt")
        assert first["params"]["sessionId"] == second["params"]["sessionId"] == native
        assert ("Child instructions" in json.dumps(first)) is child
        assert "instructions" not in json.dumps(second)
        assert [
            m["content"][0]["text"] for m in history(copy) if m["role"] == "user"
        ] == ["original", first_prompt, "last"]

    asyncio.run(exercise())


@pytest.mark.parametrize("metadata", [True, False])
def test_cached_tokens_and_unavailable_metadata(direct, metadata):  # noqa: F811
    """D8. Charge cache reads and writes once, retaining counts without metadata."""
    config, wire = direct
    if not metadata:
        wire.with_suffix(".no-models").touch()

    async def exercise():
        """Use a standalone prompt so its window comes only from the catalog."""
        async with opened(config) as (driver, events):
            await driver.send("cached", [])
            await eventually(lambda: idle(events))
            [usage] = kind(events, "usage")
            assert usage["context"]["used"] == 120
            if metadata:
                assert usage["context"]["window"] == 1000
                assert usage["cost_usd"] == pytest.approx((76 + 40 + 2 + 5) / 1e6)
            else:
                assert usage["context"]["window"] is None
                assert usage["cost_usd"] is None
            assert not kind(events, "error")

    asyncio.run(exercise())


def test_rated_turn_reports_tokens_and_compact_context(direct):  # noqa: F811
    """Segment items count rated tokens and interactive turns emit compact_context."""
    from flotilla.lifecycle.chat import ChatReader

    config, _ = direct

    async def exercise():
        async with opened(config) as (driver, events):
            await driver.send("metered", [])
            await eventually(lambda: idle(events))
            assert kind(events, "compact_context") == [
                {"type": "compact_context", "used": 120}
            ]
            await driver.send("next", [])
            await eventually(
                lambda: (
                    len([e for e in events if e["type"] == "status" and not e["busy"]])
                    >= 3
                )
            )

    asyncio.run(exercise())
    reader = ChatReader()
    transcript = config.serve_socket.parent / "opencode" / f"{config.session_id}.jsonl"
    for line in transcript.read_text(encoding="utf-8").splitlines():
        reader.add(json.loads(line))
    turns = [item for item in reader.items if item["kind"] == "turn"]
    assert turns and turns[0]["tokens"] == 120


def test_usage_counter_combines_rated_and_unrated_same_model():
    """UsageCounter keeps unrated model charges when the same model also has rated turns."""
    from flotilla.usage.usage import UsageCounter, merged

    uc = UsageCounter()
    uc.add(
        {
            "type": "assistant",
            "timestamp": "2026-12-28T20:00:01Z",
            "message": {
                "role": "assistant",
                "id": "m_unrated",
                "model": "claude-sonnet-4-6",
                "content": [],
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        }
    )
    uc.add(
        {
            "type": "assistant",
            "timestamp": "2026-12-28T20:00:02Z",
            "usageOnly": True,
            "message": {
                "role": "assistant",
                "id": "m_rated",
                "model": "claude-sonnet-4-6",
                "content": [],
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "rates": {
                        "input": 3,
                        "output": 15,
                        "cache_write_5m": 3.75,
                        "cache_write_1h": 3.75,
                        "cache_read": 0.3,
                    },
                },
            },
        }
    )
    for res in (uc.result(), merged([uc]).result()):
        assert res["cost_usd"] == pytest.approx(3.003)
        assert res["by_model"]["claude-sonnet-4-6"]["cost_usd"] == pytest.approx(3.003)
        assert res["by_day"]["2026-12-28"]["cost_usd"] == pytest.approx(3.003)


def test_imported_opencode_session_injects_contract_once(direct):  # noqa: F811
    """Imported OpenCode sessions (no append_sha256 yet) inject contract + neutral identity once."""
    config, wire = direct
    state = config.serve_socket.parent
    oc_dir = state / "opencode"
    oc_dir.mkdir(parents=True, exist_ok=True)
    (oc_dir / f"{config.session_id}.json").write_text(
        json.dumps(OpenCodeDriver.resume_metadata("ses_imported_1", "p/a")),
        encoding="utf-8",
    )
    contract = state / "imported-contract.md"
    contract.write_text("# Imported speaking contract\n", encoding="utf-8")
    imported_cfg = replace(config, resume=True, append_file=contract)

    async def exercise():
        async with opened(imported_cfg) as (driver, events):
            await driver.send("first imported turn", [])
            await eventually(lambda: idle(events))
        async with opened(imported_cfg) as (driver, events):
            await driver.send("second imported turn", [])
            await eventually(lambda: idle(events))

    asyncio.run(exercise())
    first, second = requests(wire, "session/prompt")
    assert "# Imported speaking contract" in json.dumps(first)
    assert "# Imported speaking contract" not in json.dumps(second)
