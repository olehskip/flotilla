"""Codex driver scenarios for its wire protocol, board chat, and CLI handoff."""

import shlex
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from codex_fake import ADOPTED_CHAT, chat, codex_id, install_codex_fake, observations, release, requests
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, post, start
from sdk_fixtures import RunnerConn, runner_request, runner_sock, sdk_new
from test_r3_mcp import COMMON_TOOLS

pytestmark = needs_screen


@pytest.fixture
def board(flotilla, monkeypatch, request):
    """Start a board with a private Codex home, screen directory, and app-server executable."""
    monkeypatch.setenv("CODEX_HOME", str(flotilla.user_home / ".codex"))
    install_codex_fake(flotilla)
    start(flotilla, **getattr(request, "param", {}))
    return flotilla


def send(board, name, text):
    """Send a user message through the board API."""
    status, response = post(board, f"/api/sessions/{name}/send", {"text": text})
    assert status == 200, response


def test_codex_contract_and_mcp_identity(board):
    """D1: initialize, pass the filled developer instructions, and expose the real board MCP tools."""
    name, sid = sdk_new(board, "--driver", "codex")
    assert codex_id(board, sid) != sid
    [startup] = requests(board, "thread/start")
    assert [msg["method"] for msg in observations(board, "requests")][:3] == ["initialize", "initialized", "thread/start"]
    contract = (board.state / "prompts" / f"{name}.md").read_text()
    assert f"You are the flotilla session `{name}`." in contract
    assert startup["params"]["developerInstructions"] == contract

    send(board, name, "check flotilla identity")
    observed = wait_for(lambda: observations(board, "mcp"), 10, 0.05)
    assert observed and len(observed) == 1, observed
    assert observed[0]["tools"] == COMMON_TOOLS
    assert observed[0]["whoami"]["name"] == name


def test_codex_runner_waits_for_flotilla_mcp(board):
    """D1: withhold runner readiness until the registered flotilla MCP server is ready."""
    hold = board.out / "codex" / "hold-mcp"
    hold.parent.mkdir(exist_ok=True)
    hold.touch()
    name = board.name()
    result = cli(board, "new", name, "--driver", "codex")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert wait_for(lambda: requests(board, "thread/start"), 10, 0.05)
    session = board.wait_session(name, {"driver": "codex"}, timeout=10)
    conn = RunnerConn(runner_sock(board, session["session_id"]))
    try:
        conn.send({"op": "status"})
        assert conn.wait_line(lambda event: event["type"] == "reply", timeout=1) is None
        hold.unlink()
        reply = conn.wait_line(lambda event: event["type"] == "reply")
        assert reply is not None and reply["ok"] is True, reply
    finally:
        hold.unlink(missing_ok=True)
        conn.close()


def test_codex_stream_and_history_across_board_resume(board):
    """D2, D4: emit live text, persist it once, and append the next turn after an exact-ID board resume."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread_id = codex_id(board, sid)
    first_text = "hello [hold]"
    conn = RunnerConn(runner_sock(board, sid))
    try:
        assert conn.request({"op": "subscribe"})["ok"] is True
        send(board, name, first_text)
        first = conn.wait_line(lambda event: event["type"] == "delta")
        assert first is not None and (first["block"], first["text"]) == ("text", "ack: "), first
        [wire] = requests(board, "turn/start", thread_id)
        assert [(part["type"], part["text"]) for part in wire["params"]["input"]] == [("text", first_text)]
        release(board, thread_id)
        final = conn.wait_line(lambda event: event["type"] == "delta")
        assert final is not None and (final["block"], final["text"]) == ("text", first_text), final
        assert conn.wait_line(lambda event: event["type"] == "block_end")
    finally:
        conn.close()

    first_turn = [("user", first_text), ("assistant", f"ack: {first_text}")]
    assert wait_for(lambda: chat(board, name) == first_turn, 10, 0.1), chat(board, name)
    status, response = post(board, f"/api/sessions/{name}/stop", timeout=60)
    assert status == 200, response
    assert board.wait_session(name, {"running": False}, timeout=20)["running"] is False
    resumed = cli(board, "resume", name, timeout=60)
    assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
    assert wait_for(lambda: requests(board, "thread/resume", thread_id), 10, 0.1)
    assert len(requests(board, "thread/start")) == 1
    assert codex_id(board, sid) == thread_id
    send(board, name, "after resume")
    full = first_turn + [("user", "after resume"), ("assistant", "ack: after resume")]
    assert wait_for(lambda: chat(board, name) == full, 10, 0.1), chat(board, name)


def test_codex_interrupt_then_send(board):
    """D3: interrupt the held turn with its real IDs, return idle, and accept a follow-up."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread_id = codex_id(board, sid)
    conn = RunnerConn(runner_sock(board, sid))
    try:
        assert conn.request({"op": "subscribe"})["ok"] is True
        send(board, name, "work [hold]")
        assert conn.wait_line(lambda event: event["type"] == "delta")
        assert conn.request({"op": "interrupt"})["ok"] is True
        assert conn.wait_line(lambda event: event["type"] == "status" and not event["busy"])
    finally:
        conn.close()
    [interrupt] = requests(board, "turn/interrupt", thread_id)
    assert set(interrupt["params"]) == {"threadId", "turnId"}
    assert runner_request(board, sid, {"op": "status"})["busy"] is False
    send(board, name, "after interrupt")
    assert wait_for(lambda: ("assistant", "ack: after interrupt") in chat(board, name), 10, 0.1)


def test_codex_new_thread_runs_with_board_permissions(board):
    """D9: start new Codex threads with no approval prompts and full sandbox access."""
    sdk_new(board, "--driver", "codex")
    [wire] = requests(board, "thread/start")
    assert wire["params"].get("approvalPolicy") == "never"
    assert wire["params"].get("sandbox") == "danger-full-access"


@pytest.mark.parametrize("reloads", [1, 2], ids=["first-reload", "second-reload"])
def test_codex_reloaded_session_resumes_with_board_permissions(board, reloads):
    """D9: every Reload resumes the original thread with full board permissions."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread_id = codex_id(board, sid)
    for expected in range(1, reloads + 1):
        status, response = post(board, f"/api/sessions/{name}/reload", {"interrupt": True}, timeout=60)
        assert status == 200, response
        assert wait_for(lambda: len(requests(board, "thread/resume", thread_id)) == expected, 10, 0.1)
    resumes = requests(board, "thread/resume", thread_id)
    assert len(resumes) == reloads
    for resumed in resumes:
        assert resumed["params"].get("approvalPolicy") == "never", resumed["params"]
        assert resumed["params"].get("sandbox") == "danger-full-access", resumed["params"]
    assert len(requests(board, "thread/start")) == 1
