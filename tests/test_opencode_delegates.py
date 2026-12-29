"""Check headless OpenCode over fake ACP stdio without starting a board."""

import asyncio
import json
import os

import pytest
from opencode_fake import install_opencode_fake, read_wire

from flotilla.drivers import DRIVERS


@pytest.fixture
def delegate(tmp_path, monkeypatch):
    """Build independent clients with the same caller and private wire log."""
    wire = tmp_path / "wire.jsonl"
    fake = install_opencode_fake(tmp_path / "bin", wire)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    cwd = tmp_path / "project"
    cwd.mkdir()
    (cwd / "opencode.json").write_text('{"permission":{"bash":"ask"}}')

    def client(access="full", native_id=None):
        """Create a fresh delegate transport for one turn."""
        return DRIVERS["opencode"].delegate_client(
            emit=lambda event: None,
            transcript_path=tmp_path / "state" / "delegates" / "caller" / "d1.jsonl",
            cwd=str(cwd),
            access=access,
            model=None,
            role="worker",
            system_prompt="Work on the assigned task.",
            native_session_id=native_id,
            run_id="d1",
            serve_socket=tmp_path / "state" / "flotilla.sock",
            caller_id="caller",
        )

    return client, wire


def test_delegate_followup_resumes_native_session(delegate):
    """D9: A second client resumes the conversation returned by the first turn."""
    client, wire = delegate

    async def exercise():
        """Run two separate headless turns under the same board ID."""
        first = await client().run_turn("first", 5)
        assert (first["status"], first["answer"]) == ("done", "Ack first")
        native = first["native_session_id"]
        assert native.startswith("ses_")
        assert first["acp_session_id"] == native
        second = await client(native_id=native).run_turn("second", 5)
        assert (second["status"], second["answer"]) == ("done", "Ack second")
        assert second["native_session_id"] == native
        [resume] = [
            row["params"]
            for row in read_wire(wire)
            if row.get("method") == "session/resume"
        ]
        assert resume["sessionId"] == native
        [board] = [s for s in resume["mcpServers"] if s["name"] == "flotilla"]
        assert {"name": "FLOTILLA_DELEGATE", "value": "d1"} in board["env"]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "access,path,expected",
    [
        ("read", "local.txt", "reject"),
        ("edit", "local.txt", "once"),
        ("edit", "../outside.txt", "reject"),
        ("full", "local.txt", "once"),
        ("full", "../outside.txt", "once"),
    ],
)
def test_delegate_edit_permission(delegate, access, path, expected):
    """D9: Enforce delegate access on the destination of an ACP edit request."""
    client, wire = delegate
    request = {
        "kind": "edit",
        "title": "Edit file",
        "initial": {},
        "updateInput": {},
        "requestInput": {"filePath": path},
    }
    asyncio.run(client(access).run_turn("shell " + json.dumps(request), 5))
    [reply] = [row for row in read_wire(wire) if row.get("id") == "perm-1"]
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": expected}


def test_delegate_full_allows_bash_and_denies_ask_user(delegate):
    """Full delegates allow Bash execute prompts (including under bash=ask) and deny ask_user."""
    client, wire = delegate
    bash_req = {
        "kind": "execute",
        "title": "Run shell",
        "initial": {},
        "updateInput": {},
        "requestInput": {"command": "echo hi"},
    }
    asyncio.run(client("full").run_turn("shell " + json.dumps(bash_req), 5))
    [bash_reply] = [row for row in read_wire(wire) if row.get("id") == "perm-1"]
    assert bash_reply["result"]["outcome"] == {
        "outcome": "selected",
        "optionId": "once",
    }

    ask_req = {
        "name": "mcp_flotilla_ask_user",
        "kind": "other",
        "title": "Ask user",
        "initial": {},
        "updateInput": {},
        "requestInput": {"question": "Pick one?"},
    }
    wire.write_text("")
    asyncio.run(client("full").run_turn("shell " + json.dumps(ask_req), 5))
    [ask_reply] = [row for row in read_wire(wire) if row.get("id") == "perm-1"]
    assert ask_reply["result"]["outcome"] == {
        "outcome": "selected",
        "optionId": "reject",
    }


def test_delegate_tool_retains_files_changed_across_empty_completion(tmp_path):
    """_delegate_tool keeps filePath/diff paths when completion omits rawInput/content."""
    from flotilla.drivers.opencode import OpenCodeDriver

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    d = OpenCodeDriver(
        lambda _e: None,
        transcript_path=tmp_path / "t.jsonl",
        cwd=str(cwd),
        access="edit",
        model=None,
        role="worker",
        system_prompt=None,
        serve_socket=tmp_path / "serve.sock",
    )
    d._delegate_calls = {}
    d._files_changed = set()
    d._delegate_tool(
        {"kind": "edit", "status": "in_progress", "rawInput": {"filePath": "a.txt"}},
        "c1",
    )
    d._delegate_tool({"kind": "edit", "status": "completed", "rawInput": {}}, "c1")
    d._delegate_tool(
        {
            "kind": "edit",
            "status": "in_progress",
            "content": [{"type": "diff", "path": "b.txt"}],
        },
        "c2",
    )
    d._delegate_tool({"kind": "edit", "status": "completed"}, "c2")
    assert d._files_changed == {"a.txt", "b.txt"}


@pytest.mark.parametrize("reason", ["timeout", "stopped"])
def test_delegate_cancels_active_prompt(delegate, reason):
    """D9: Timeout and explicit stop both cancel the pending native prompt."""
    client, wire = delegate

    async def exercise():
        """Stop only after the subprocess has received the held prompt."""
        agent = client()
        if reason == "timeout":
            return await agent.run_turn("hold", 1)
        task = asyncio.create_task(agent.run_turn("hold", 10))
        async with asyncio.timeout(5):
            while not any(r.get("method") == "session/prompt" for r in read_wire(wire)):
                await asyncio.sleep(0.01)
        await agent.stop_run()
        return await task

    outcome = asyncio.run(exercise())
    assert outcome["status"] == reason
    cancels = [
        row["params"]
        for row in read_wire(wire)
        if row.get("method") == "session/cancel"
    ]
    assert cancels == [{"sessionId": outcome["native_session_id"]}]


@pytest.mark.parametrize(
    "folder,expected", [("project", "once"), ("outside", "reject")]
)
def test_delegate_shell_checks_announced_workdir(delegate, tmp_path, folder, expected):
    """D9: Match the permission request to the command's earlier ACP workdir."""
    client, wire = delegate
    workdir = tmp_path / folder
    workdir.mkdir(exist_ok=True)
    request = {"command": "touch test.txt", "workdir": str(workdir)}
    asyncio.run(client("edit").run_turn("shell " + json.dumps(request), 5))
    [reply] = [row for row in read_wire(wire) if row.get("id") == "perm-1"]
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": expected}


def test_delegate_cached_usage(delegate):
    """D8/D9: Report cache reads and writes once in the delegate token totals."""
    client, _ = delegate
    result = asyncio.run(client().run_turn("cached", 5))
    assert result["status"] == "done"
    assert result["tokens"] == {
        "input": 76,
        "output": 20,
        "cache_read": 20,
        "cache_write": 4,
        "total": 120,
    }


def test_delegate_surfaces_sanitized_provider_and_startup_errors(delegate):
    """Delegate turns surface sanitized billing/startup errors without leaking secrets or org URLs."""
    client, wire = delegate
    billing = asyncio.run(client().run_turn("billing prompt", 5))
    assert billing["status"] == "failed"
    assert "org_SECRET_ORG" not in (billing["error"] or "")
    assert billing["error"] == (
        "OpenCode: model p/a is billed from OpenCode API balance, "
        "not your OpenCode Go subscription (balance is empty). "
        "Switch to an OpenCode Go model or add balance."
    )

    unknown = asyncio.run(client().run_turn("reject prompt", 5))
    assert unknown["status"] == "failed"
    assert "OPENCODE_TEST_SECRET" not in (unknown["error"] or "")
    assert unknown["error"] == "OpenCode could not complete the delegate turn."

    wire.with_suffix(".reject-init").touch()
    startup = asyncio.run(client().run_turn("hello", 5))
    assert startup["status"] == "failed"
    assert "OPENCODE_TEST_SECRET" not in (startup["error"] or "")
    assert (
        startup["error"]
        == "Could not initialize OpenCode ACP. Check the OpenCode setup."
    )


@pytest.mark.parametrize(
    ("raw", "model", "expected"),
    [
        (
            "HTTP 402 Payment Required: insufficient credits SECRET_TOKEN_1",
            "opencode/x",
            "OpenCode: provider rejected this turn due to empty balance or billing limits.",
        ),
        (
            "Invalid params: model not found: litellm/secret-model",
            "litellm/foo",
            "OpenCode: model litellm/foo is not available in the configured provider.",
        ),
        (
            "HTTP 401 Unauthorized: invalid API key sk-SECRET",
            None,
            "OpenCode: provider authentication failed. Check `opencode auth login` or provider credentials.",
        ),
        (
            "HTTP 429 Too Many Requests: rate limit exceeded SECRET_HDR",
            None,
            "OpenCode: provider rate limit or quota reached.",
        ),
        (
            "maximum context length exceeded SECRET_CTX",
            None,
            "OpenCode: prompt exceeded the model context window.",
        ),
        (
            "HTTP 503 Service Unavailable upstream_host=secret.internal",
            None,
            "OpenCode: provider service was temporarily unavailable or unreachable.",
        ),
        (
            "Your account is temporarily on hold due to billing SECRET_ACC",
            None,
            "OpenCode: provider reported that the account is on hold or suspended.",
        ),
        (
            "Internal error: Your account is on hold due to billing SECRET_ACC",
            None,
            "OpenCode: provider reported that the account is on hold or suspended.",
        ),
        (
            "Authentication required: provider authentication required SECRET_AUTH",
            None,
            "OpenCode: provider authentication failed. Check `opencode auth login` or provider credentials.",
        ),
        (
            'Internal error: {"statusCode": 402, "secret": "SECRET_402"}',
            None,
            "OpenCode: provider rejected this turn due to empty balance or billing limits.",
        ),
        (
            'Internal error: {"status": 429, "secret": "SECRET_429"}',
            None,
            "OpenCode: provider rate limit or quota reached.",
        ),
        (
            "context overflow: prompt too long SECRET_OVF",
            None,
            "OpenCode: prompt exceeded the model context window.",
        ),
        (
            'Internal error: This OpenCode Go model is hosted outside Europe and the United States. Turn on "Allow models hosted in China" at https://opencode.ai/console/org_SECRET_ORG/settings/privacy#regions to use it.',
            "opencode-go/deepseek-v4-pro",
            "OpenCode: model opencode-go/deepseek-v4-pro is blocked by your OpenCode Console privacy region settings (hosted outside Europe and the United States). Switch to a US/EU-hosted model or update your region settings.",
        ),
    ],
)
def test_turn_error_message_classifies_without_leaking_secrets(raw, model, expected):
    """Every known provider error class produces an actionable message with zero raw text leaked."""
    from flotilla.drivers.base import AcpResponseError
    from flotilla.drivers.opencode import _turn_error_message

    got = _turn_error_message(AcpResponseError(raw), model=model, delegate=True)
    assert got == expected
    assert "SECRET" not in got
