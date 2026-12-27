"""Exercise guarded tool outputs through serve's socket and the shared SDK/MCP clients."""

import asyncio
import json
import os
import stat
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import inproc_fixtures
import pytest
from test_mcp_messages import log_flotilla

from flotilla.coordination.graph import save_edges
from flotilla.sdk import LINE_LIMIT
from flotilla.coordination.tools import tool

LIMIT_ENV = "FLOTILLA_TOOL_OUTPUT_MAX_BYTES"
CAP = 1024
TOOL_DIR = "tool-results"
STAMP = "2026-11-16T00:00:00.000Z"
inproc = inproc_fixtures.inproc


def add_sdk_session(board, name="manager", role="manager"):
    """Seed an SDK session and return its stable identity."""
    stable_id = uuid.uuid4().hex
    board._server.log.append(
        {
            "type": "session_new",
            "id": stable_id,
            "name": name,
            "kind": "sdk",
            "agent": "claude",
            "role": role,
            "screen": f"flotilla_{name}",
            "dir": str(board.home),
            "session_id": uuid.uuid4().hex,
        }
    )
    return stable_id


def add_delegate(board, stable_id):
    """Register d1 as a full-access delegate of the requesting session."""
    board._server.log.append(
        {
            "type": "delegate_start",
            "id": "d1",
            "session": stable_id,
            "agent": "claude",
            "access": "full",
            "cwd": str(board.home),
            "prompt_head": "Check the session",
        }
    )


@asynccontextmanager
async def socket_for(board):
    """Listen on the production request handler in the test's private state."""
    server = await asyncio.start_unix_server(
        board._server.handle_client, path=board.sock, limit=LINE_LIMIT
    )
    try:
        async with server:
            yield board.sock
    finally:
        board.sock.unlink(missing_ok=True)


async def request(sock, stable_id, name, args=None, *, delegate=None):
    """Send one real protocol line and read the complete decoded socket response."""
    reader, writer = await asyncio.open_unix_connection(sock, limit=LINE_LIMIT)
    try:
        payload = {"op": "sdk_tool", "id": stable_id, "tool": name, "args": args or {}}
        if delegate is not None:
            payload["delegate"] = delegate
        writer.write(json.dumps(payload).encode() + b"\n")
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), timeout=12))
    finally:
        writer.close()
        await writer.wait_closed()


def descriptor(result, cap, code, name):
    """Check the response cap, preserved status and public spill descriptor."""
    assert result["code"] == code
    message = result["message"]
    size = len(message.encode("utf-8", "backslashreplace"))
    assert size <= cap, f"{name} returned {size} unguarded bytes"
    info = json.loads(message)
    assert (info["truncated"], info["tool"]) == (True, name)
    assert set(info) == {"truncated", "tool", "total_bytes", "path", "preview"} | (
        {"spill_error"} if info["path"] is None else set()
    )
    return info


def assert_spill(board, stable_id, info, original):
    """Check exact UTF-8 bytes and permissions in the stable session's spill directory."""
    path = Path(info["path"])
    root = board.state / TOOL_DIR
    assert path.is_absolute()
    assert path.parent == root / stable_id
    assert stat.S_ISREG(path.lstat().st_mode)
    encoded = original.encode("utf-8", "backslashreplace")
    assert info["total_bytes"] == len(encoded)
    assert path.read_bytes() == encoded
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for directory in (root, path.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert encoded.startswith(info["preview"].encode())
    return path


@pytest.mark.parametrize("size", [1023, 1024, 1025])
def test_socket_exact_utf8_result_boundary(inproc, monkeypatch, size):
    """D4–D5: compare UTF-8 bytes across the cap, preserving the original refusal code."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    prefix = "unknown session "
    repeated = size - len(prefix.encode())
    target = "é" * (repeated // 2) + "x" * (repeated % 2)
    original = prefix + target

    async def run():
        async with socket_for(inproc) as sock:
            return await request(
                sock, sid, "session", {"name": target, "chat_items": 0}
            )

    reply = asyncio.run(run())
    if size <= CAP:
        assert reply == {"code": 2, "message": original}
        assert not (inproc.state / TOOL_DIR).exists()
    else:
        info = descriptor(reply, CAP, 2, "session")
        assert_spill(inproc, sid, info, original)


def test_default_limit_and_preview_size(inproc, monkeypatch):
    """D5/D8: default cap is 32768 bytes and a roomy descriptor previews at most 2048 original bytes."""
    monkeypatch.delenv(LIMIT_ENV, raising=False)
    inproc.start_server()
    sid = add_sdk_session(inproc)
    prefix = "unknown session "
    fitting = "x" * (32768 - len(prefix))
    oversized = "é" * 16400

    async def run():
        async with socket_for(inproc) as sock:
            small, large = await asyncio.gather(
                request(sock, sid, "session", {"name": fitting, "chat_items": 0}),
                request(sock, sid, "session", {"name": oversized, "chat_items": 0}),
            )
            assert small == {"code": 2, "message": prefix + fitting}
            return large

    info = descriptor(asyncio.run(run()), 32768, 2, "session")
    assert info["preview"] == prefix + "é" * ((2048 - len(prefix)) // 2)
    assert_spill(inproc, sid, info, prefix + oversized)


def test_escaped_preview_uses_available_bytes_and_spill_preserves_legacy_escape(
    inproc, monkeypatch
):
    """D5–D6: the longest fitting escaped preview is valid JSON and oversized surrogate text spills as UTF-8."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    target = '\n"\\\t' * 700 + "\ud800é"
    original = "unknown session " + target

    async def run():
        async with socket_for(inproc) as sock:
            return await request(
                sock, sid, "session", {"name": target, "chat_items": 0}
            )

    reply = asyncio.run(run())
    info = descriptor(reply, CAP, 2, "session")
    assert_spill(inproc, sid, info, original)
    preview = info["preview"]
    assert info["path"] and len(preview) < len(original)
    assert original.startswith(preview)
    next_character = original[len(preview)]
    assert len((preview + next_character).encode()) <= 2048
    assert (
        len(reply["message"].encode()) + len(json.dumps(next_character).encode()) - 2
        > CAP
    )


def test_list_and_object_results_spill_without_changing_http(inproc, monkeypatch):
    """D5/D8: runs and scoped board/session results spill, while the HTTP board retains its original data."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    worker = add_sdk_session(inproc, "worker", "worker")
    save_edges(inproc.home, [["manager", "worker"]])
    run_name = "index " + "x" * 1600
    for index in range(2):
        path = inproc.base / f"run-{index}.log"
        path.write_text("")
        inproc._server.log.append(
            {
                "type": "run_track",
                "id": f"r{index + 1}",
                "session": sid,
                "name": run_name + str(index),
                "log": str(path),
                "pid": None,
                "stall_minutes": 15,
            }
        )
    summary = "research " + "y" * 1600
    inproc._server.log.append(
        {"type": "session_summary", "session": worker, "text": summary}
    )

    async def run():
        async with socket_for(inproc) as sock:
            out = {}
            for name, args in (
                ("runs", {}),
                ("board", {}),
                ("session", {"name": "worker", "chat_items": 0}),
            ):
                info = descriptor(await request(sock, sid, name, args), CAP, 0, name)
                original = Path(info["path"]).read_text()
                assert_spill(inproc, sid, info, original)
                out[name] = json.loads(original)
            return out

    out = asyncio.run(run())
    assert sorted(row["name"] for row in out["runs"]) == [
        run_name + "0",
        run_name + "1",
    ]
    assert (out["board"]["sessions"]["worker"]["id"], out["session"]["summary"]) == (
        worker,
        summary,
    )
    assert inproc.get_json("/api/board")["sessions"]["worker"]["summary"] == summary


def test_over_socket_limit_result_reaches_sdk_tool_client(inproc, monkeypatch):
    """D5: >16 MiB board output reaches the normal SDK Tool.call client as a bounded descriptor."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc, "worker", "worker")
    original_body = "z" * (LINE_LIMIT + 1)
    log_flotilla(inproc._server, STAMP, "m1", "worker", "peer", original_body)

    async def run():
        async with socket_for(inproc) as sock:
            return await tool("messages").call(sock, sid, {})

    ok, raw = asyncio.run(run())
    info = descriptor({"code": 0 if ok else 1, "message": raw}, CAP, 0, "messages")
    path = Path(info["path"])
    assert path.stat().st_size == info["total_bytes"]
    assert path.stat().st_size > LINE_LIMIT
    assert json.loads(path.read_bytes())["items"][0]["text"] == original_body


def test_concurrent_spills_stay_in_owner_directory_across_restart(inproc, monkeypatch):
    """D6: concurrent session/delegate and other-session reads create distinct private files usable after restart."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    add_delegate(inproc, sid)
    other = add_sdk_session(inproc, "worker", "worker")
    other_text = "../marker/" * 180
    log_flotilla(inproc._server, STAMP, "m1", "worker", "peer", other_text)
    targets = ["../../sentinel/" * 200, "nested/" * 220]

    async def run():
        async with socket_for(inproc) as sock:
            return await asyncio.gather(
                request(sock, sid, "session", {"name": targets[0], "chat_items": 0}),
                request(
                    sock,
                    sid,
                    "session",
                    {"name": targets[1], "chat_items": 0},
                    delegate="d1",
                ),
                request(sock, other, "messages"),
            )

    previous_umask = os.umask(0)
    try:
        first, second, third = asyncio.run(run())
    finally:
        os.umask(previous_umask)
    paths = [
        assert_spill(
            inproc, sid, descriptor(reply, CAP, 2, "session"), "unknown session " + body
        )
        for reply, body in zip((first, second), targets, strict=True)
    ]
    info = descriptor(third, CAP, 0, "messages")
    other_path = Path(info["path"])
    assert other_path.parent == inproc.state / TOOL_DIR / other
    assert json.loads(other_path.read_text())["items"][0]["text"] == other_text
    assert len({*paths, other_path}) == 3
    inproc.stop_server()
    inproc.start_server()
    assert [path.read_text() for path in paths] == [
        "unknown session " + body for body in targets
    ]


@pytest.mark.parametrize("substitution", ["root", "session"])
def test_symlink_spill_path_returns_error_without_writing_payload(
    inproc, monkeypatch, caplog, substitution
):
    """D6–D7: a substituted root or session directory cannot redirect a spill outside its private tree."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    destination = inproc.base / "outside"
    destination.mkdir()
    sentinel = destination / "sentinel"
    sentinel.write_text("untouched")
    root = inproc.state / TOOL_DIR
    if substitution == "root":
        root.symlink_to(destination, target_is_directory=True)
    else:
        root.mkdir(mode=0o700)
        (root / sid).symlink_to(destination, target_is_directory=True)
    payload = "must not appear in diagnostics " * 100

    async def run():
        async with socket_for(inproc) as sock:
            return await request(sock, sid, "tell", {"to": payload, "text": "fixture"})

    reply = asyncio.run(run())
    refusals = [
        event for event in inproc._server.log.events if event["type"] == "refused"
    ]
    assert [event["reason"] for event in refusals] == ["unknown session " + payload]
    info = descriptor(reply, CAP, 2, "tell")
    assert (info["path"], info["spill_error"]) == (
        None,
        "full tool output could not be saved",
    )
    assert info["total_bytes"] == len(("refused: unknown session " + payload).encode())
    assert tuple(destination.iterdir()) == (sentinel,)
    assert sentinel.read_text() == "untouched"
    assert payload[:100] not in caplog.text
    assert caplog.records


def test_refusals_do_not_create_spills(inproc, monkeypatch):
    """D7: keep authentication, role, delegation and unknown-tool refusals short and avoid writing a spill."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc, "worker", "worker")
    add_delegate(inproc, sid)

    async def run():
        async with socket_for(inproc) as sock:
            return await asyncio.gather(
                request(sock, "unregistered", "runs"),
                request(sock, sid, "board"),
                request(sock, sid, "delegate", {"prompt": "x"}, delegate="d1"),
                request(sock, sid, "some-unknown-tool"),
                request(sock, sid, "x" * CAP),
            )

    assert asyncio.run(run()) == [
        {"code": 2, "message": "not a flotilla session"},
        {"code": 2, "message": "board is for the manager only"},
        {"code": 2, "message": "delegates cannot start, resume, or stop delegates"},
        {"code": 2, "message": "unknown tool some-unknown-tool"},
        {"code": 2, "message": "unknown tool"},
    ]
    assert not (inproc.state / TOOL_DIR).exists()


@pytest.mark.parametrize("value", ["1023", "1048577", "1.5", "not-a-number"])
def test_invalid_guard_cap_fails_serve_configuration(inproc, monkeypatch, value):
    """D8: serve rejects out-of-range and non-integer caps with the documented diagnostic."""
    monkeypatch.setenv(LIMIT_ENV, value)
    with pytest.raises(
        ValueError,
        match=r"FLOTILLA_TOOL_OUTPUT_MAX_BYTES must be an integer from 1024 to 1048576",
    ):
        inproc.start_server()


def test_stdio_mcp_keeps_one_text_item_and_error_signal(inproc, monkeypatch):
    """D5/D7: stdio MCP forwards capped success/error text and bounds its own unknown-tool refusal."""
    monkeypatch.setenv(LIMIT_ENV, str(CAP))
    inproc.start_server()
    sid = add_sdk_session(inproc)
    text = "long \n🙂 " * 180
    log_flotilla(inproc._server, STAMP, "m1", "manager", "peer", text)

    async def run():
        async with socket_for(inproc):
            env = dict(os.environ, FLOTILLA_HOME=str(inproc.home), FLOTILLA_ID=sid)
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "flotilla",
                "mcp-tools",
                "--role",
                "manager",
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )

            async def submit(method, params, rid=None):
                """Send one MCP JSON-RPC message and return its matching response when requested."""
                payload = {"jsonrpc": "2.0", "method": method, "params": params}
                if rid is not None:
                    payload["id"] = rid
                process.stdin.write(json.dumps(payload).encode() + b"\n")
                await process.stdin.drain()
                if rid is None:
                    return None
                while True:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=12)
                    assert line, "MCP process closed its stdout"
                    result = json.loads(line)
                    if result.get("id") == rid:
                        return result["result"]

            try:
                await submit(
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "fixture", "version": "1"},
                    },
                    1,
                )
                await submit("notifications/initialized", {})
                calls = [
                    ("messages", {}),
                    ("session", {"name": text, "chat_items": 0}),
                    ("x" * CAP, {}),
                ]
                return [
                    await submit("tools/call", {"name": name, "arguments": args}, rid)
                    for rid, (name, args) in enumerate(calls, 2)
                ]
            finally:
                process.stdin.close()
                await asyncio.wait_for(process.wait(), timeout=12)

    success, error, unknown = asyncio.run(run())
    assert (success.get("isError", False), error["isError"], unknown["isError"]) == (
        False,
        True,
        True,
    )
    [success_item], [error_item], [unknown_item] = (
        result["content"] for result in (success, error, unknown)
    )
    assert [item["type"] for item in (success_item, error_item, unknown_item)] == [
        "text"
    ] * 3
    success_info = descriptor(
        {"code": 0, "message": success_item["text"]}, CAP, 0, "messages"
    )
    assert (
        json.loads(Path(success_info["path"]).read_bytes())["items"][0]["text"] == text
    )
    error_info = descriptor(
        {"code": 2, "message": error_item["text"]}, CAP, 2, "session"
    )
    assert_spill(inproc, sid, error_info, "unknown session " + text)
    assert unknown_item["text"] == "unknown tool"
