"""Exercise the OpenCode driver through its ACP boundary and the ordinary board flow."""

import asyncio
import json
import os
import subprocess
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial

import pytest

from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post
from flotilla.safety import guardrails
from flotilla.drivers.base import DriverError, SessionConfig
from flotilla.drivers.opencode import OpenCodeDriver
from opencode_fake import OPTIONS, TITLE, install_opencode_fake, last_text, read_wire
from sdk_fixtures import FakeServe, install_sdk_fake, sdk_new
from test_guardrails import _sample_procs
from test_r4_serve import Live
from test_starred import add_session, make_starred_app


def requests(wire, method):
    """Select an ACP request or notification from the wire recording."""
    return [entry for entry in read_wire(wire) if entry.get("method") == method]


def prompt_texts(wire):
    """Extract the one text fixture sent in each ACP prompt."""
    return [last_text(entry["params"]["prompt"])
            for entry in requests(wire, "session/prompt")]


@pytest.fixture
def project(tmp_path):
    """Make an isolated project with synthetic instructions and code."""
    cwd = tmp_path / "alpha"
    cwd.mkdir()
    subprocess.run(["git", "init", "-q", "--initial-branch=main", cwd], check=True)
    (cwd / "AGENTS.md").write_text("Edit only probe.txt.\n")
    (cwd / "probe.txt").write_text("original\n")
    (cwd / "opencode.json").write_text(json.dumps({"permission": {"bash": "ask", "external_directory": "deny"}}))
    return cwd


@pytest.fixture
def direct(tmp_path, project, monkeypatch):
    """Expose the fake on PATH without starting a screen or touching the provider."""
    wire = tmp_path / "acp-wire.jsonl"
    fake = install_opencode_fake(tmp_path / "bin", wire)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    return SessionConfig(session_id="test-id", cwd=str(project), serve_socket=tmp_path / "state" / "serve.sock",
                         flotilla_id="stable-alpha"), wire


async def eventually(predicate):
    """Wait for a subprocess event to be emitted."""
    async with asyncio.timeout(7):
        while not (value := predicate()):
            await asyncio.sleep(0.01)
        return value


def kind(events, type_):
    """Select driver events of one type."""
    return [event for event in events if event["type"] == type_]


def idle(events):
    """Return whether the latest status event marks the driver idle."""
    statuses = kind(events, "status")
    return bool(statuses and statuses[-1]["busy"] is False)


@needs_screen
def test_cli_board_tool_usage_and_native_resume(flotilla, project):
    """D1, D2, D5: Launch, stream and show tool output through the board, then resume native state."""
    wire = project.parent / "acp-wire.jsonl"
    install_opencode_fake(flotilla.bin, wire)
    flotilla.start_server()
    name, _ = sdk_new(flotilla, "--driver", "opencode", "--dir", str(project), name="deepseek-test")
    row = flotilla.wait_session(name, {"status": "idle", "running": True})
    assert row["driver"] == "opencode"
    assert all(row["capabilities"][cap] is True for cap in ("streaming", "questions", "interrupt"))
    assert row["capabilities"]["peer_input"] is True
    [opened] = requests(wire, "session/new")
    assert opened["argv"][0] == "acp" and opened["params"]["cwd"] == str(project)
    assert len(requests(wire, "initialize")) == 1
    assert prompt_texts(wire) == []

    def send(text):
        """Post through the same HTTP route as the board."""
        status, receipt = post(flotilla, f"/api/sessions/{name}/send", {"text": text})
        assert (status, receipt["state"]) == (200, "queued")

    def history():
        """Return persisted display items after a fresh request."""
        return flotilla.get_json(f"/api/sessions/{name}/chat")["items"]

    def messages():
        """Keep prompt and answer text, preserving their order."""
        return [(item["kind"], item["text"]) for item in history()
                if item["kind"] in ("user", "assistant")]

    live = Live(flotilla, name)
    try:
        assert live.resp.status == 200
        assert wait_for(lambda: any(isinstance(event, dict) and event.get("type") == "status"
                                    for event in live.data()), 10)
        send("edit the note")
        assert wait_for(lambda: [entry.get("text") for entry in live.data()
                                 if isinstance(entry, dict) and entry.get("type") == "delta"
                                 and entry.get("block") == "text"] == ["Ed", "ited"], 10), live.lines
        assert wait_for(lambda: messages() == [("user", "edit the note"), ("assistant", "Edited")], 10)
    finally:
        live.close()
    [tool] = [item for item in history() if item["kind"] == "tool"]
    assert (tool["id"], tool["result"], tool["error"]) == ("edit-1", "File updated", False)
    flotilla.wait_session(name, {"status": "idle"})

    status, body = post(flotilla, f"/api/sessions/{name}/stop", timeout=30)
    assert status == 200, body
    flotilla.wait_session(name, {"running": False})
    resumed = flotilla.cli("resume", name, timeout=30)
    assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
    flotilla.wait_session(name, {"running": True, "status": "idle"})
    send("after resume")
    wanted = [("user", "edit the note"), ("assistant", "Edited"),
              ("user", "after resume"), ("assistant", "Ack after resume")]
    assert wait_for(lambda: messages() == wanted, 10), history()
    [prompt, resumed_prompt] = requests(wire, "session/prompt")
    [attached] = requests(wire, "session/resume") + requests(wire, "session/load")
    assert opened["pid"] != attached["pid"] == resumed_prompt["pid"]
    assert attached["params"]["cwd"] == str(project)
    assert prompt["params"]["sessionId"] == attached["params"]["sessionId"] == resumed_prompt["params"]["sessionId"]
    assert len(requests(wire, "session/new")) == 1


def test_permission_choices_and_stale_answers(direct):
    """D3: Preserve original ACP permission choices, reject stale answers, and close on cancel."""
    config, wire = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        try:
            await driver.send("permission first", [])
            [first] = await eventually(lambda: kind(events, "question"))
            assert first["kind"] == "permission"
            [item] = first["questions"]
            assert TITLE in item["question"]
            assert {option["label"] for option in item["options"]} >= {"Allow once", "Reject"}
            assert not [entry for entry in read_wire(wire) if entry.get("id") == "perm-1"]
            await driver.answer(first["id"], {item["question"]: "Allow once"})
            await eventually(lambda: idle(events))
            await driver.send("permission second", [])
            _, second = await eventually(lambda: len(kind(events, "question")) == 2 and kind(events, "question"))
            assert second["id"] != first["id"]
            with pytest.raises(DriverError):
                await driver.answer(first["id"], {item["question"]: "Allow once"})
            assert not [entry for entry in read_wire(wire) if entry.get("id") == "perm-2"]
            await driver.answer(second["id"], {second["questions"][0]["question"]: "Reject"})
            await eventually(lambda: idle(events))
            await driver.send("permission third", [])
            *_, third = await eventually(lambda: len(kind(events, "question")) == 3 and kind(events, "question"))
            await driver.interrupt()
            await eventually(lambda: any(event["id"] == third["id"] for event in kind(events, "question_closed")))
            assert driver.open_questions() == []
            wire_replies = {entry.get("id"): entry.get("result", {}).get("outcome") for entry in read_wire(wire)}
            assert wire_replies["perm-1"] == {"outcome": "selected", "optionId": "once"}
            assert wire_replies["perm-2"] == {"outcome": "selected", "optionId": "reject"}
        finally:
            await driver.stop()

    asyncio.run(exercise())


def test_interrupt_then_queue_and_stop(direct):
    """D4: Serialize prompts, interrupt by native ID, and prevent queued work during Stop."""
    config, wire = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        try:
            await driver.send_with_ref("hold", [], "u1")
            await eventually(lambda: kind(events, "delta"))
            await driver.send_with_ref("next", [], "u2")
            await eventually(lambda: any(event["items"] == [{"kind": "user", "ref": "u2"}]
                                         for event in kind(events, "input_queue")))
            assert prompt_texts(wire) == ["hold"]
            await driver.interrupt()
            await eventually(lambda: any(event["message"].get("text") == "Ack next"
                                         for event in kind(events, "message")))
            old, new = requests(wire, "session/prompt")
            [cancel] = requests(wire, "session/cancel")
            assert old["params"]["sessionId"] == cancel["params"]["sessionId"] == new["params"]["sessionId"]
            assert prompt_texts(wire) == ["hold", "next"]
            assert not kind(events, "error")

            events.clear()
            await driver.send_with_ref("hold", [], "u3")
            await eventually(lambda: kind(events, "delta"))
            await driver.send_with_ref("must not start", [], "u4")
            [before, _, held] = requests(wire, "session/prompt")
            assert before["pid"] == held["pid"]
            await asyncio.wait_for(driver.stop(), 7)
            assert prompt_texts(wire) == ["hold", "next", "hold"]
            with pytest.raises(ProcessLookupError):
                os.kill(held["pid"], 0)
        finally:
            await driver.stop()

    asyncio.run(exercise())


def test_resume_before_first_prompt_and_failed_attach(direct):
    """D5: Attach the persisted native identity before any prompt and refuse a failed attach."""
    config, wire = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        await driver.stop()
        try:
            await driver.resume(config.session_id)
            await driver.send("first", [])
            await eventually(lambda: any(event["message"].get("text") == "Ack first"
                                         for event in kind(events, "message")))
            [attached] = requests(wire, "session/resume") + requests(wire, "session/load")
            [prompt] = requests(wire, "session/prompt")
            assert attached["params"]["sessionId"] == prompt["params"]["sessionId"]
            assert len(requests(wire, "session/new")) == 1
            await driver.stop()
            wire.with_suffix(".reject-resume").touch()
            with pytest.raises(DriverError) as failed:
                await driver.resume(config.session_id)
            assert "OPENCODE_TEST_SECRET" not in str(failed.value)
            assert len(requests(wire, "session/new")) == 1
        finally:
            await driver.stop()

    asyncio.run(exercise())


def test_load_replay_does_not_duplicate_history(direct):
    """D5: A load-only agent may replay saved messages without duplicating board history."""
    config, wire = direct
    wire.with_suffix(".load-only").touch()
    wire.with_suffix(".replay").touch()

    async def exercise():
        driver = OpenCodeDriver(lambda event: None)
        await driver.start(config)
        try:
            await driver.send("first", [])
            source = driver.chat_source(config.serve_socket.parent, config.session_id, config.serve_socket.parent)
            def messages():
                """Read the normalized text history displayed by the board."""
                source.update(None)
                return [(item["kind"], item["text"]) for item in source.main.chat.items
                        if item["kind"] in ("user", "assistant")]

            first = [("user", "first"), ("assistant", "Ack first")]
            await eventually(lambda: messages() == first)
            await driver.stop()
            await driver.resume(config.session_id)
            assert len(requests(wire, "session/load")) == 1
            await driver.send("second", [])
            wanted = first + [("user", "second"), ("assistant", "Ack second")]
            await eventually(lambda: messages() == wanted)
            assert messages() == wanted
        finally:
            await driver.stop()

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["missing", "initialize"])
def test_failed_start_reports_actionable_error(direct, monkeypatch, failure):
    """D6: A missing binary or rejected initialize yields an actionable sanitized error."""
    config, wire = direct
    if failure == "missing":
        monkeypatch.setenv("PATH", str(wire.parent / "empty"))
    else:
        wire.with_suffix(".reject-init").touch()

    async def exercise():
        driver = OpenCodeDriver(lambda event: None)
        try:
            with pytest.raises(DriverError) as exc:
                await driver.start(config)
            message = str(exc.value)
            assert "OPENCODE_TEST_SECRET" not in message
            assert "opencode" in message.lower()
            if failure == "initialize":
                assert "initial" in message.lower()
            assert not requests(wire, "session/new")
        finally:
            await driver.stop()

    asyncio.run(exercise())


def test_rejected_prompt_recovers_without_leaking_diagnostics(direct):
    """D6: Rejected prompts return to idle with a sanitized error and later prompts work."""
    config, wire = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        try:
            await driver.send("reject prompt", [])
            await eventually(lambda: kind(events, "error") and idle(events))
            assert "OPENCODE_TEST_SECRET" not in json.dumps(events)
            await driver.send("recovered", [])
            await eventually(lambda: any(event["message"].get("text") == "Ack recovered"
                                         for event in kind(events, "message")))
            assert prompt_texts(wire) == ["reject prompt", "recovered"]
        finally:
            await driver.stop()

    asyncio.run(exercise())


@pytest.mark.parametrize("prompt", ["filter prompt", "refuse prompt"], ids=["rpc-error", "stop-reason"])
def test_provider_block_reports_sanitized_error_and_recovers(direct, prompt):
    """D6: Report provider content filtering or refusal, return to idle, and allow another prompt."""
    config, wire = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        try:
            events.clear()
            await driver.send(prompt, [])
            await eventually(lambda: idle(events))
            assert "SYNTH_SECRET" not in json.dumps(events)
            assert [event["text"] for event in kind(events, "error")] == [
                "OpenCode: the model provider blocked this turn (content filter or refusal).",
            ]
            await driver.send("recovered", [])
            await eventually(lambda: any(event["message"].get("text") == "Ack recovered"
                                         for event in kind(events, "message")) and idle(events))
            assert prompt_texts(wire) == [prompt, "recovered"]
        finally:
            await driver.stop()

    asyncio.run(exercise())


def test_provider_billing_error_reports_sanitized_cause(direct):
    """Billing/Go subscription mismatch surfaces a clear sanitized error without leaking org URLs."""
    config, _ = direct

    async def exercise():
        events = []
        driver = OpenCodeDriver(events.append)
        await driver.start(config)
        try:
            events.clear()
            await driver.send("billing prompt", [])
            await eventually(lambda: idle(events))
            assert "org_SECRET_ORG" not in json.dumps(events)
            assert [event["text"] for event in kind(events, "error")] == [
                "OpenCode: model p/a is billed from OpenCode API balance, not your OpenCode Go subscription (balance is empty). Switch to an OpenCode Go model or add balance.",
            ]
        finally:
            await driver.stop()

    asyncio.run(exercise())


def shell(**script):
    """Describe the fake peer's native shell metadata."""
    return "shell " + json.dumps(script)


def checks(serve):
    """Return only the recorded central guardrail requests."""
    return [request for request in serve.requests if request["op"] == "guardrail_check"]


def selected(option_id):
    """Return the ACP outcome for a selected native option."""
    return {"outcome": "selected", "optionId": option_id}


def outcome(wire, index):
    """Read the answer to a particular native permission request."""
    replies = [entry["result"]["outcome"] for entry in read_wire(wire)
               if entry.get("id") == f"perm-{index}" and "result" in entry]
    return replies[0] if replies else None


def executions(wire):
    """Read the fake gate's receipt for each approved execution."""
    return [entry["executed"] for entry in read_wire(wire) if "executed" in entry]


def permission_item(event, call_id):
    """Check that the Bash question is linked to the native call and requires a fixed choice."""
    assert (event["kind"], event["tool"], event["tool_use_id"]) == ("permission", "Bash", call_id)
    [item] = event["questions"]
    assert item["allowOther"] is False
    return item


def labels(item):
    """Read board-visible permission choices in display order."""
    return [option["label"] for option in item["options"]]


@asynccontextmanager
async def open_driver(config, mode):
    """Start an OpenCode driver with the requested effective mode and collect its events."""
    events = []
    driver = OpenCodeDriver(events.append)
    await driver.start(config)
    try:
        driver.set_guardrails(mode)
        yield driver, events
    finally:
        await driver.stop()


def test_guardrails_off_auto_allows_bash_once_without_check(direct):
    """D1: Off grants Bash once without a guardrail check or board question."""
    config, wire = direct

    async def exercise():
        serve = FakeServe(config.serve_socket)
        try:
            async with open_driver(config, "off") as (driver, events):
                await driver.send(shell(command="git status --short"), [])
                await eventually(lambda: kind(events, "question") or executions(wire))
                assert checks(serve) == []
                assert kind(events, "question") == []
                assert outcome(wire, 1) == selected("once")
                assert executions(wire) == ["bash-1"]
        finally:
            serve.close()

    asyncio.run(exercise())


def test_guardrails_ask_auto_allows_safe_bash_once(direct):
    """D2: Send the original Bash command and resolved workdir exactly once before opening the gate."""
    config, wire = direct

    async def exercise():
        serve = FakeServe(config.serve_socket, lambda _: {"code": 0, "message": '{"action":"allow"}'})
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(), [])
                await eventually(lambda: kind(events, "question") or executions(wire))
                assert checks(serve) == [{
                    "op": "guardrail_check", "id": config.flotilla_id, "tool": "Bash",
                    "input": {"command": "git status --short"}, "cwd": config.cwd,
                }]
                assert kind(events, "question") == []
                assert outcome(wire, 1) == selected("once")
                assert executions(wire) == ["bash-1"]
        finally:
            serve.close()

    asyncio.run(exercise())


@pytest.fixture
def beta(project):
    """Set up the sibling's separate Git checkout."""
    cwd = project.with_name("beta")
    cwd.mkdir()
    subprocess.run(["git", "init", "-q", "--initial-branch=main", cwd], check=True)
    return cwd


@pytest.fixture
def guardrail_board(flotilla, project, beta):
    """Run a private board with the fake OpenCode and a running sibling."""
    wire = project.parent / "acp-wire.jsonl"
    install_opencode_fake(flotilla.bin, wire)
    install_sdk_fake(flotilla)
    flotilla.start_server()
    sdk_new(flotilla, "--dir", str(beta), name="beta")
    return flotilla, wire


def board_mode(board, mode, session=False):
    """Set Guardrails through HTTP and allow serve to deliver the mode to the runner."""
    path = "/api/sessions/alpha/guardrail-settings" if session else "/api/settings"
    status, body = post(board, path, {"guardrails": mode})
    assert status == 200, body
    quiet(4)


def board_start_alpha(board, project):
    """Start Alpha and wait until the runner is ready."""
    sdk_new(board, "--driver", "opencode", "--dir", str(project), name="alpha")
    board.wait_session("alpha", {"running": True, "status": "idle"})


def board_run_reset(board):
    """Send a synthetic reset through the board's regular prompt endpoint."""
    status, body = post(board, "/api/sessions/alpha/send", {"text": shell(command="git reset --hard")})
    assert status == 200, body


def board_questions(live):
    """Read permission questions from the board's live stream."""
    return [event for event in live.data() if isinstance(event, dict) and event.get("type") == "question"]


def board_alerts(board):
    """Read guardrail alerts from the board's event log."""
    return [event["data"] for event in events_of(board, "user_alert") if event["kind"] == "guardrail"]


def board_answer(board, question, choice):
    """Answer through the permission question's normal HTTP route."""
    [item] = question["questions"]
    status, body = post(board, f"/api/sessions/alpha/questions/{question['id']}/answer",
                        {"answers": {item["question"]: choice}})
    assert (status, body) == (200, {"id": question["id"], "answered": True})


def assert_board_rule(question, call_id, rule):
    """Check the rule message, fixed choices, and native call ID."""
    item = permission_item(question, call_id)
    prefix = f"Guardrail ({rule})"
    assert item["question"].startswith(prefix)
    assert item["question"].removeprefix(prefix).strip()
    assert labels(item) == ["Allow", "Deny"]


def assert_observed_reset(board, live, wire, index, alert_count, question_count=0):
    """Wait for a reset to be observed and approved without a new question."""
    assert wait_for(lambda: len(board_questions(live)) > question_count or outcome(wire, index))
    assert len(board_questions(live)) == question_count
    assert outcome(wire, index) == selected("once")
    alerts = board_alerts(board)
    assert len(alerts) == alert_count
    data = alerts[-1]
    assert (data["rule"], data["tool"], data["command"]) == (
        "destructive_command", "Bash", "git reset --hard",
    )


@needs_screen
def test_guardrails_observe_alerts_and_approves_bash(guardrail_board, project):
    """D3: Observe logs the exact destructive command and releases its ACP gate."""
    board, wire = guardrail_board
    board_mode(board, "observe")
    board_start_alpha(board, project)
    live = Live(board, "alpha")
    try:
        board_run_reset(board)
        assert_observed_reset(board, live, wire, 1, 1)
        assert wait_for(lambda: executions(wire) == ["bash-1"])
    finally:
        live.close()


@needs_screen
def test_guardrails_ask_denies_or_allows_one_bash_call_at_a_time(guardrail_board, project):
    """D4: Each destructive Bash call waits for its own Allow or Deny decision."""
    board, wire = guardrail_board
    board_mode(board, "ask")
    board_start_alpha(board, project)
    live = Live(board, "alpha")
    try:
        reason = guardrails.evaluate_tool_call(
            tool="Bash", tool_input={"command": "git reset --hard"}, cwd=str(project),
            caller_id=board.board()["sessions"]["alpha"]["id"], caller_cwd=str(project), siblings=[],
        ).reason
        for index, choice, option_id in ((1, "Deny", "reject"), (2, "Allow", "once"), (3, "Deny", "reject")):
            board_run_reset(board)
            assert wait_for(lambda: len(board_questions(live)) == index)
            question = board_questions(live)[-1]
            assert_board_rule(question, f"bash-{index}", "destructive_command")
            text = question["questions"][0]["question"]
            assert "git reset --hard" in text or reason in text
            assert outcome(wire, index) is None
            assert executions(wire) == ([] if index < 3 else ["bash-2"])
            board_answer(board, question, choice)
            assert wait_for(lambda: outcome(wire, index) == selected(option_id))
            board.wait_session("alpha", {"status": "idle"})
        assert executions(wire) == ["bash-2"]
        assert len({question["id"] for question in board_questions(live)}) == 3
    finally:
        live.close()


@pytest.mark.parametrize(("command", "where", "rule"), [
    ("touch marker", "beta", "cross_worktree_write"),
    ("kill 12345", "alpha", "sibling_process_kill"),
    ("git status && git push --force", "alpha", "destructive_command"),
])
def test_guardrails_route_original_bash_metadata_to_server(direct, project, beta, tmp_path, monkeypatch,
                                                            command, where, rule):
    """D5: Resolve updated workdirs and classify the original write, kill or compound command."""
    config, wire = direct
    board, client, _ = make_starred_app(tmp_path / "board", monkeypatch)
    alpha_id, _ = add_session(board, project.parent, "alpha", driver="opencode")
    beta_id, _ = add_session(board, beta.parent, "beta")
    monkeypatch.setattr(guardrails, "snapshot_sibling_procs", lambda *_: [
        {**_sample_procs()[0], "pid": 12345, "pgid": 12345, "flotilla_id": beta_id},
    ])
    board.log.append({"type": "setting", "key": "guardrails", "value": "ask", "ts": "2026-12-16T10:00:00.000Z"})
    config = replace(config, flotilla_id=alpha_id)
    workdir = str(project if where == "alpha" else beta)
    seen = []

    async def handle(reader, writer):
        """Capture the wire request and forward it to the real server socket handler."""
        data = await reader.readline()
        seen.append(json.loads(data))
        reader.feed_data(data)
        await board.handle_client(reader, writer)

    async def exercise():
        config.serve_socket.parent.mkdir(exist_ok=True)
        async with await asyncio.start_unix_server(handle, config.serve_socket):
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(command=command, workdir=workdir, initial={} if where == "beta" else
                                        {"cwd": config.cwd}), [])
                [question] = await eventually(lambda: kind(events, "question"))
                assert seen == [{
                    "op": "guardrail_check", "id": alpha_id, "tool": "Bash",
                    "input": {"command": command}, "cwd": workdir,
                }]
                assert_board_rule(question, "bash-1", rule)
                [item] = question["questions"]
                await driver.answer(question["id"], {item["question"]: "Deny"})
                await eventually(lambda: outcome(wire, 1) == selected("reject"))
                assert executions(wire) == []

    try:
        asyncio.run(exercise())
    finally:
        client.close()


@pytest.mark.parametrize(("text", "title"), [
    (shell(kind="other", command="git status", title="External directory permission"), "External directory permission"),
    ("permission edit", TITLE),
])
def test_guardrails_preserve_native_non_bash_request(direct, text, title):
    """D6: Native external-directory and edit prompts keep their labels and native option IDs."""
    config, wire = direct

    async def exercise():
        serve = FakeServe(config.serve_socket)
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(text, [])
                [question] = await eventually(lambda: kind(events, "question"))
                [item] = question["questions"]
                assert title in item["question"]
                assert labels(item) == ["Allow once", "Always allow", "Reject"]
                await driver.answer(question["id"], {item["question"]: "Always allow"})
                await eventually(lambda: outcome(wire, 1) == selected("always"))
                assert checks(serve) == []
        finally:
            serve.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["off", "observe", "ask"])
def test_guardrails_preserve_native_external_directory_denial(direct, beta, mode):
    """D6: A native external-directory denial sends no permission request to intercept."""
    config, wire = direct

    async def exercise():
        serve = FakeServe(config.serve_socket)
        try:
            async with open_driver(config, mode) as (driver, events):
                await driver.send(shell(command="grep needle ../beta/probe.txt", externalDirectory=str(beta)), [])
                await eventually(lambda: any(event["message"].get("text") == "Native external directory denied"
                                             for event in kind(events, "message")))
                assert kind(events, "question") == []
                assert checks(serve) == []
                assert outcome(wire, 1) is None
                assert executions(wire) == []
        finally:
            serve.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(("script", "response"), [
    ({"command": "  "}, {"action": "allow"}),
    ({"requestInput": {}, "updateInput": {"workdir": "."}}, {"action": "allow"}),
    ({"updateId": "different-call"}, {"action": "allow"}),
    ({"requestInput": {"command": "git diff"}}, {"action": "allow"}),
    ({"initial": {}, "workdir": ""}, {"action": "allow"}),
    ({}, "unavailable"),
    ({}, "malformed"),
    ({}, "timeout"),
    ({}, {"action": "surprise"}),
    ({}, {"action": "ask", "reason": "Rule name missing"}),
    ({}, {"action": "ask", "rule": "destructive_command"}),
], ids=["blank", "missing", "different-call", "conflict", "no-cwd", "unavailable", "malformed", "timeout",
        "unknown-action", "missing-rule", "missing-reason"])
def test_guardrails_uncertain_bash_uses_only_manual_one_time_choices(direct, script, response, monkeypatch):
    """D7: Incomplete metadata or evaluation opens a fixed manual one-time question."""
    if response == "timeout":
        monkeypatch.setattr(
            "flotilla.drivers.opencode.request_guardrail_check",
            partial(guardrails.request_guardrail_check, timeout=1.0),
        )
    config, wire = direct
    release = threading.Event()

    def reply(_):
        """Return the requested response, or keep the transport pending until cleanup."""
        if response == "timeout":
            release.wait(10)
        message = "broken JSON" if response == "malformed" else json.dumps(response)
        return {"code": 0, "message": message}

    async def exercise():
        serve = None if response == "unavailable" else FakeServe(config.serve_socket, reply)
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(**script), [])
                await eventually(lambda: kind(events, "question") or outcome(wire, 1))
                [question] = kind(events, "question")
                if response == "timeout":
                    assert len(checks(serve)) == 2
                [item] = question["questions"]
                choices = labels(item)
                assert item["allowOther"] is False
                assert len(choices) == 2
                assert "Always allow" not in choices
                assert outcome(wire, 1) is None
                assert executions(wire) == []
                if response == "malformed":
                    allow = next(choice for choice in choices if choice.lower().startswith("allow"))
                    await driver.answer(question["id"], {item["question"]: allow})
                    await eventually(lambda: executions(wire) == ["bash-1"])
                    assert outcome(wire, 1) == selected("once")
                else:
                    deny = next(choice for choice in choices if choice.lower().startswith(("deny", "reject")))
                    await driver.answer(question["id"], {item["question"]: deny})
                    await eventually(lambda: outcome(wire, 1) == selected("reject"))
                    assert executions(wire) == []
        finally:
            release.set()
            if serve is not None:
                serve.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("options", [
    [OPTIONS[1], OPTIONS[2]],
    [OPTIONS[0], OPTIONS[1]],
    [OPTIONS[0], {**OPTIONS[2], "optionId": "once"}],
], ids=["no-allow-once", "no-reject-once", "same-option-id"])
def test_guardrails_cancel_without_distinct_native_one_time_options(direct, options):
    """D7: Missing or ambiguous option IDs cancel an active Bash request."""
    config, wire = direct

    async def exercise():
        serve = FakeServe(config.serve_socket, lambda _: {"code": 0, "message": '{"action":"allow"}'})
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(options=options), [])
                await eventually(lambda: outcome(wire, 1) or kind(events, "question"))
                assert outcome(wire, 1) == {"outcome": "cancelled"}
                assert kind(events, "question") == []
                assert executions(wire) == []
        finally:
            serve.close()

    asyncio.run(exercise())


@needs_screen
def test_guardrails_running_session_follows_board_override_and_clear(guardrail_board, project):
    """D8: Mode changes reach the runner and leave an already open question's choices intact."""
    board, wire = guardrail_board
    board_start_alpha(board, project)
    live = Live(board, "alpha")
    try:
        board_mode(board, "observe")
        board_run_reset(board)
        assert_observed_reset(board, live, wire, 1, 1)

        board_mode(board, "ask", session=True)
        assert board.get_json("/api/settings")["guardrails"] == "observe"
        board_run_reset(board)
        assert wait_for(lambda: board_questions(live))
        [question] = board_questions(live)
        assert_board_rule(question, "bash-2", "destructive_command")

        board_mode(board, None, session=True)
        reconnect = Live(board, "alpha")
        try:
            assert wait_for(lambda: board_questions(reconnect))
            [open_question] = board_questions(reconnect)
            assert open_question["id"] == question["id"]
            assert open_question["questions"] == question["questions"]
        finally:
            reconnect.close()
        assert outcome(wire, 2) is None
        board_answer(board, question, "Deny")
        assert wait_for(lambda: outcome(wire, 2) == selected("reject"))
        board_run_reset(board)
        assert_observed_reset(board, live, wire, 3, 2, question_count=1)
    finally:
        live.close()


@needs_screen
@pytest.mark.parametrize("entry", ["start", "resume"])
def test_guardrails_ask_applies_to_first_prompt_after_subscription(guardrail_board, project, entry):
    """D8: New and resumed runners enforce the board's Ask mode on their first prompt."""
    board, wire = guardrail_board
    if entry == "resume":
        board_start_alpha(board, project)
        assert post(board, "/api/sessions/alpha/stop", timeout=30)[0] == 200
        board.wait_session("alpha", {"running": False})
    board_mode(board, "ask")
    if entry == "start":
        board_start_alpha(board, project)
    else:
        resumed = board.cli("resume", "alpha", timeout=30)
        assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        board.wait_session("alpha", {"running": True, "status": "idle"})
    live = Live(board, "alpha")
    try:
        assert wait_for(lambda: any(isinstance(event, dict) and event.get("type") == "status"
                                    for event in live.data()))
        assert prompt_texts(wire) == []
        board_run_reset(board)
        assert wait_for(lambda: board_questions(live))
        [question] = board_questions(live)
        assert_board_rule(question, "bash-1", "destructive_command")
        assert executions(wire) == []
        board_answer(board, question, "Deny")
        assert wait_for(lambda: outcome(wire, 1) == selected("reject"))
    finally:
        live.close()


@pytest.mark.parametrize("ending", ["interrupt", "stop", "exit"])
def test_guardrails_close_open_bash_question_when_turn_ends(direct, ending):
    """D9: Interrupt, Stop, and ACP exit close the open permission via question_closed."""
    config, wire = direct
    release = wire.with_suffix(".exit")

    async def exercise():
        serve = FakeServe(config.serve_socket, lambda _: {"code": 0, "message": json.dumps({
            "action": "ask", "rule": "destructive_command", "reason": "Destructive reset requires approval",
        })})
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(command="git reset --hard", **({"exitFile": str(release)} if ending == "exit"
                                                                      else {})), [])
                [question] = await eventually(lambda: kind(events, "question"))
                assert_board_rule(question, "bash-1", "destructive_command")
                if ending == "exit":
                    release.touch()
                else:
                    await getattr(driver, ending)()
                [closed] = await eventually(lambda: kind(events, "question_closed"))
                assert closed["id"] == question["id"]
                assert driver.open_questions() == []
                assert executions(wire) == []
        finally:
            serve.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("action", ["allow", "ask"])
def test_guardrails_interrupt_cancels_pending_lookup_even_if_reply_is_late(direct, action):
    """D9: A lookup that finishes during a later turn cannot revive or approve its interrupted call."""
    config, wire = direct
    release = threading.Event()
    entered = threading.Event()

    def reply(request):
        """Delay a central decision until the next turn has started."""
        if request["input"]["command"] == "git status --short":
            release.wait(10)
            return {"code": 0, "message": '{"action":"allow"}'}
        entered.set()
        release.wait(10)
        payload = {"action": action}
        if action == "ask":
            payload |= {"rule": "destructive_command", "reason": "Destructive reset requires approval"}
        return {"code": 0, "message": json.dumps(payload)}

    async def exercise():
        serve = FakeServe(config.serve_socket, reply)
        try:
            async with open_driver(config, "ask") as (driver, events):
                await driver.send(shell(command="git reset --hard"), [])
                await eventually(lambda: entered.is_set() or kind(events, "question"))
                assert entered.is_set()
                assert kind(events, "question") == []
                await driver.interrupt()
                await eventually(lambda: outcome(wire, 1))
                assert outcome(wire, 1) == {"outcome": "cancelled"}
                await driver.send(shell(), [])
                await eventually(lambda: len(checks(serve)) == 2 or kind(events, "question"))
                assert len(checks(serve)) == 2
                release.set()
                await eventually(lambda: executions(wire) == ["bash-2"] or kind(events, "question"))
                replies = [entry["result"]["outcome"] for entry in read_wire(wire)
                           if entry.get("id") == "perm-1" and "result" in entry]
                assert replies == [{"outcome": "cancelled"}]
                assert kind(events, "question") == []
                assert outcome(wire, 2) == selected("once")
                assert executions(wire) == ["bash-2"]
        finally:
            release.set()
            serve.close()

    asyncio.run(exercise())


def tool_call(call_id, **fields):
    """Build an initial ACP tool notification."""
    return dict(sessionUpdate="tool_call", toolCallId=call_id, title="task", **fields)


def tool_update(call_id, **fields):
    """Build an ACP tool update."""
    return dict(sessionUpdate="tool_call_update", toolCallId=call_id, **fields)


def tool_script(*steps, hold=False):
    """Tell the fake which ACP updates to send during its next turn."""
    return "tool script " + json.dumps({"steps": steps, "hold": hold})


def output_for(live, call_id):
    """Return live output events for the requested native tool."""
    return [event for event in live.data() if isinstance(event, dict)
            and event.get("type") == "tool_output" and event.get("id") == call_id]


def indexed_tools(page):
    """Return the absolute chat index and public fields of every tool."""
    return [(index, item["id"], item["tool"], item["input"], item["result"], item["error"])
            for index, item in enumerate(page["items"], start=page.get("from", 0)) if item["kind"] == "tool"]


def read_tool_replay(claude_home, session_id, state):
    """Read tool items through a fresh transcript reader."""
    source = OpenCodeDriver.chat_source(claude_home, session_id, state)
    source.update(None)
    return indexed_tools({"items": source.main.chat.items})


def live_marker(live, text):
    """Wait until the existing live connection sees the fake's checkpoint."""
    assert wait_for(lambda: any(isinstance(event, dict) and event.get("type") == "delta"
                                and event.get("text") == text for event in live.data()), 10), live.lines


@needs_screen
def test_pending_task_gets_live_arguments_and_keeps_chat_index(flotilla, project):
    """D1, D2: Publish populated task arguments once, then retain them in live replay and chat."""
    wire = project.parent / "acp-wire.jsonl"
    install_opencode_fake(flotilla.bin, wire)
    flotilla.start_server()
    name, session_id = sdk_new(flotilla, "--driver", "opencode", "--dir", str(project), name="late-task")
    call_id = "task-1"
    input_text = '{"description": "Read probe"}'
    path = f"/api/sessions/{name}"
    script = tool_script(
        tool_call(call_id, status="pending", rawInput={}),
        {"text": "Task pending"},
        {"wait": "task-input"},
        tool_update(call_id, status="in_progress", rawInput={"description": "Read probe"}, rawOutput="working"),
        {"wait": "task-delta"},
        tool_update(call_id, status="in_progress", rawOutput="working…"),
        {"wait": "task-complete"},
        tool_update(call_id, status="completed", rawOutput="done"),
    )
    live = Live(flotilla, name)
    try:
        assert live.resp.status == 200
        assert post(flotilla, f"{path}/send", {"text": script})[0] == 200
        live_marker(live, "Task pending")
        statuses = [event for event in live.data() if isinstance(event, dict) and event.get("type") == "status"]
        assert statuses[-1]["busy"] is True
        assert indexed_tools(flotilla.get_json(f"{path}/chat")) == []
        assert output_for(live, call_id) == []

        wire.with_suffix(".task-input").touch()
        assert wait_for(lambda: output_for(live, call_id), 10), live.lines
        [first] = output_for(live, call_id)
        assert (first["tool"], first["input"], first["text"]) == ("task", input_text, "working")
        assert wait_for(lambda: indexed_tools(flotilla.get_json(f"{path}/chat")), 10)
        [open_tool] = indexed_tools(flotilla.get_json(f"{path}/chat"))
        index = open_tool[0]
        assert open_tool[:5] == (index, call_id, "task", input_text, None)

        wire.with_suffix(".task-delta").touch()
        assert wait_for(lambda: len(output_for(live, call_id)) >= 2, 10), live.lines
        assert [event["text"] for event in output_for(live, call_id)] == ["working", "…"]

        reconnect = Live(flotilla, name)
        try:
            assert reconnect.resp.status == 200
            assert wait_for(lambda: output_for(reconnect, call_id), 10), reconnect.lines
            [snapshot] = output_for(reconnect, call_id)
            assert (snapshot["tool"], snapshot["input"], snapshot["text"], snapshot["replace"]) == (
                "task", input_text, "working…", True,
            )
        finally:
            reconnect.close()

        wire.with_suffix(".task-complete").touch()
        flotilla.wait_session(name, {"status": "idle"})
        expected = [(index, call_id, "task", input_text, "done", False)]
        assert indexed_tools(flotilla.get_json(f"{path}/chat?after={index}")) == expected
        assert indexed_tools(flotilla.get_json(f"{path}/chat")) == expected
        assert read_tool_replay(flotilla.claude_home, session_id, flotilla.state) == expected
    finally:
        for checkpoint in ("task-input", "task-delta", "task-complete"):
            wire.with_suffix("." + checkpoint).touch()
        live.close()


@needs_screen
def test_provisional_output_is_sent_once_when_arguments_arrive(flotilla, project):
    """D7: Deliver buffered output with the first usable arguments as one live event."""
    wire = project.parent / "acp-wire.jsonl"
    install_opencode_fake(flotilla.bin, wire)
    flotilla.start_server()
    name, _ = sdk_new(flotilla, "--driver", "opencode", "--dir", str(project), name="buffered-task")
    call_id = "task-4"
    script = tool_script(
        tool_call(call_id, status="pending", rawInput={}),
        tool_update(call_id, status="in_progress", rawOutput="first"),
        {"text": "Output pending"},
        {"wait": "task-input"},
        tool_update(call_id, status="in_progress", rawInput={"description": "Read probe"}),
        {"text": "Arguments sent"},
        tool_update(call_id, status="completed", rawOutput="done"),
    )
    live = Live(flotilla, name)
    try:
        assert live.resp.status == 200
        assert post(flotilla, f"/api/sessions/{name}/send", {"text": script})[0] == 200
        live_marker(live, "Output pending")
        assert output_for(live, call_id) == []
        wire.with_suffix(".task-input").touch()
        live_marker(live, "Arguments sent")
        [first] = output_for(live, call_id)
        assert (first["tool"], first["input"], first["text"]) == (
            "task", '{"description": "Read probe"}', "first",
        )
    finally:
        wire.with_suffix(".task-input").touch()
        live.close()


def tool_messages(events, *call_ids):
    """Return the tool uses and results recorded for specific native calls."""
    return [event["message"] for event in kind(events, "message")
            if event["message"].get("id") in call_ids
            and event["message"]["kind"] in ("tool_use", "tool_result")]


def test_terminal_update_publishes_late_arguments_once(direct):
    """D3: Write a failed tool's late arguments before its one terminal result."""
    config, _ = direct

    async def exercise():
        call_id = "task-2"
        failed = tool_update(call_id, status="failed", rawInput={"description": "Read other"}, rawOutput="failed")
        async with open_driver(config, "off") as (driver, events):
            events.clear()
            await driver.send(tool_script(tool_call(call_id, status="pending"), failed, failed), [])
            await eventually(lambda: idle(events))
            use, result = tool_messages(events, call_id)
            assert (use["kind"], use["tool"], use["input"]) == ("tool_use", "task", {"description": "Read other"})
            assert result["kind"] == "tool_result"
            [item] = read_tool_replay(config.serve_socket.parent, config.session_id, config.serve_socket.parent)
            assert item[1:] == (call_id, "task", '{"description": "Read other"}', "failed", True)

    asyncio.run(exercise())


@pytest.mark.parametrize("interrupt", [True, False], ids=["interrupt", "complete"])
def test_provisional_task_without_arguments_closes_once(direct, interrupt):
    """D4: Keep status-only progress provisional and record the eventual outcome with empty arguments."""
    config, wire = direct

    async def exercise():
        call_id = "task-3"
        steps = [
            tool_call(call_id, status="pending", rawInput={}),
            tool_update(call_id, status="in_progress"),
            {"text": "Task in progress"},
        ]
        if not interrupt:
            steps += [{"wait": "task-complete"}, tool_update(call_id, status="completed", rawOutput="done")]
        async with open_driver(config, "off") as (driver, events):
            events.clear()
            try:
                await driver.send(tool_script(*steps, hold=interrupt), [])
                await eventually(lambda: any(event.get("text") == "Task in progress" for event in kind(events, "delta")))
                assert tool_messages(events, call_id) == []
                if interrupt:
                    await driver.interrupt()
                else:
                    wire.with_suffix(".task-complete").touch()
                await eventually(lambda: idle(events))
                [item] = read_tool_replay(config.serve_socket.parent, config.session_id, config.serve_socket.parent)
                result = "Tool did not complete" if interrupt else "done"
                assert item[1:] == (call_id, "task", "{}", result, interrupt)
            finally:
                wire.with_suffix(".task-complete").touch()

    asyncio.run(exercise())


def test_initial_in_progress_edit_publishes_native_arguments(direct):
    """D5: Publish a ready edit before any further tool update."""
    config, _ = direct

    async def exercise():
        async with open_driver(config, "off") as (driver, events):
            await driver.send(tool_script(
                dict(sessionUpdate="tool_call", toolCallId="edit-1", title=TITLE, kind="edit",
                     status="in_progress", rawInput={"filePath": "probe.txt"}),
                {"text": "Edit in progress"},
                hold=True,
            ), [])
            await eventually(lambda: any(event.get("text") == "Edit in progress" for event in kind(events, "delta")))
            [edit] = tool_messages(events, "edit-1")
            assert (edit["kind"], edit["input"]) == ("tool_use", {"filePath": "probe.txt"})

    asyncio.run(exercise())


def test_pending_shell_publishes_native_arguments_before_permission(direct):
    """D5: Publish command arguments before the native permission request and grant only once."""
    config, wire = direct

    async def exercise():
        async with open_driver(config, "off") as (driver, events):
            try:
                await driver.send(shell(holdInitial=True), [])
                await eventually(lambda: any(event.get("text") == "Shell pending" for event in kind(events, "delta")))
                assert tool_messages(events, "bash-1") == []
                wire.with_suffix(".shell-input").touch()
                await eventually(lambda: any(event.get("text") == "Shell arguments sent" for event in kind(events, "delta")))
                [shell_use] = tool_messages(events, "bash-1")
                assert (shell_use["kind"], shell_use["tool"], shell_use["input"]) == (
                    "tool_use", "Shell tool", {"command": "git status --short", "workdir": config.cwd},
                )
                wire.with_suffix(".shell-permission").touch()
                await eventually(lambda: outcome(wire, 1))
                assert outcome(wire, 1) == selected("once")
            finally:
                wire.with_suffix(".shell-input").touch()
                wire.with_suffix(".shell-permission").touch()

    asyncio.run(exercise())


def test_interleaved_provisional_calls_keep_arguments_and_results_by_id(direct):
    """D6: Join each populated update and result to its own initially provisional tool."""
    config, _ = direct

    async def exercise():
        async with open_driver(config, "off") as (driver, events):
            events.clear()
            await driver.send(tool_script(
                tool_call("task-a", status="pending", rawInput={}),
                tool_call("task-b", status="pending", rawInput={}),
                tool_update("task-b", status="in_progress", rawInput={"description": "B"}),
                tool_update("task-a", status="in_progress", rawInput={"description": "A"}),
                tool_update("task-a", status="completed", rawOutput="result A"),
                tool_update("task-b", status="completed", rawOutput="result B"),
            ), [])
            await eventually(lambda: idle(events))
            items = read_tool_replay(config.serve_socket.parent, config.session_id, config.serve_socket.parent)
            assert sorted(item[1:] for item in items) == [
                ("task-a", "task", '{"description": "A"}', "result A", False),
                ("task-b", "task", '{"description": "B"}', "result B", False),
            ]

    asyncio.run(exercise())
