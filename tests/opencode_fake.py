"""Small newline-delimited OpenCode ACP peer backed by an inspectable wire log."""

import json
import os
import shlex
import sys
import threading
import time
import uuid
from pathlib import Path


TITLE = "Edit probe.txt"
OPTIONS = [
    {"optionId": "once", "kind": "allow_once", "name": "Allow once"},
    {"optionId": "always", "kind": "allow_always", "name": "Always allow"},
    {"optionId": "reject", "kind": "reject_once", "name": "Reject"},
]


def install_opencode_fake(bin_dir: Path, wire: Path) -> Path:
    """Install a fake discoverable beneath the session screen as an opencode process."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "opencode"
    argv = [sys.executable, "-u", str(Path(__file__).resolve()), str(wire)]
    fake.write_text("#!/bin/bash\nexec -a opencode " + shlex.join(argv) + ' "$@"\n')
    fake.chmod(0o755)
    return fake


def read_wire(path: Path) -> list[dict]:
    """Read complete ACP inputs from each subprocess."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.endswith("}")]


def model_options(model):
    """Offer the same ACP selector on new, resume and live changes."""
    return [{"id": "model", "category": "model", "type": "select", "currentValue": model,
             "options": [{"value": "p/a", "name": "Alpha"}, {"value": "p/b", "name": "Beta"}]}]


def last_text(prompt):
    """Dispatch only the user block while preserving the original wire log."""
    return next((part["text"] for part in reversed(prompt) if part["type"] == "text"), "")


def serve(wire: Path) -> None:
    """Serve the public subset of ACP used by the tests."""
    native = None
    fork_prompt = None
    active = None
    permission_index = 0
    shell_permissions = {}
    cwd = None

    def send(**message):
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

    def update(update_kind, **fields):
        send(method="session/update", params={"sessionId": native, "update": {"sessionUpdate": update_kind, **fields}})

    def chunk(text):
        update("agent_message_chunk", content={"type": "text", "text": text})

    def finish(reason="end_turn"):
        nonlocal active
        send(id=active, result={"stopReason": reason})
        active = None

    for line in sys.stdin:
        request = json.loads(line)
        with wire.open("a") as out:
            out.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[2:], **request}) + "\n")
        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params", {})
        if method is None and req_id in shell_permissions:
            prompt, tool_id = shell_permissions.pop(req_id)
            outcome = request.get("result", {}).get("outcome", {})
            if outcome in ({"outcome": "selected", "optionId": "once"},
                           {"outcome": "selected", "optionId": "always"}):
                with wire.open("a") as out:
                    out.write(json.dumps({"executed": tool_id}) + "\n")
            if active == prompt:
                finish("cancelled" if outcome.get("outcome") == "cancelled" else "end_turn")
            continue
        if method == "initialize":
            if wire.with_suffix(".reject-init").exists():
                send(id=req_id, error={"code": -32603, "message": "provider diagnostic OPENCODE_TEST_SECRET"})
                continue
            capabilities = {"loadSession": True, "sessionCapabilities": {"fork": {}}}
            if not wire.with_suffix(".load-only").exists():
                capabilities["sessionCapabilities"]["resume"] = {}
            send(id=req_id, result={"protocolVersion": 1, "agentCapabilities": capabilities, "authMethods": []})
        elif method in ("session/new", "session/resume", "session/load", "session/fork"):
            cwd = params["cwd"]
            if method == "session/fork":
                fork_prompt = next((
                    last_text(row["params"]["prompt"])
                    for row in reversed(read_wire(wire))
                    if row.get("method") == "session/prompt"
                    and row["params"]["sessionId"] == params["sessionId"]
                ), None)
            if method in ("session/new", "session/fork"):
                native = "ses_" + uuid.uuid4().hex
            elif wire.with_suffix(".reject-resume").exists():
                send(id=req_id, error={"code": -32603, "message": "provider diagnostic OPENCODE_TEST_SECRET"})
                continue
            else:
                native = params["sessionId"]
                if method == "session/load" and wire.with_suffix(".replay").exists():
                    update("user_message_chunk", content={"type": "text", "text": "first"})
                    chunk("Ack first")
            send(id=req_id, result={"sessionId": native, "configOptions": model_options("p/a")})
        elif method == "session/set_config_option":
            options = model_options(params["value"])
            update("config_option_update", configOptions=options)
            send(id=req_id, result={"configOptions": options})
        elif method == "session/prompt":
            if active is not None:
                send(id=req_id, error={"code": -32000, "message": "overlapping prompt"})
                continue
            active = req_id
            text = last_text(params["prompt"])
            if fork_prompt and text.startswith("Write a handoff for a fresh conversation"):
                chunk("Continue from: " + fork_prompt)
                finish()
            elif text == "edit the note":
                update("tool_call", toolCallId="edit-1", title=TITLE, kind="edit", status="in_progress",
                       rawInput={"filePath": "probe.txt"})
                update("tool_call_update", toolCallId="edit-1", status="completed",
                       content=[{"type": "content", "content": {"type": "text", "text": "File updated"}}])
                chunk("Ed")
                chunk("ited")
                finish()
            elif text.startswith("tool script "):
                script = json.loads(text.removeprefix("tool script "))
                for step in script["steps"]:
                    if "wait" in step:
                        wait_for_release(wire.with_suffix("." + step["wait"]))
                    elif "text" in step:
                        chunk(step["text"])
                    else:
                        update(step.pop("sessionUpdate"), **step)
                if not script["hold"]:
                    finish()
            elif text.startswith("shell "):
                script = json.loads(text.removeprefix("shell "))
                permission_index += 1
                tool_id = f"bash-{permission_index}"
                permission_id = f"perm-{permission_index}"
                command = script.get("command", "git status --short")
                policy = json.loads((Path(cwd) / "opencode.json").read_text())["permission"]
                external = script.get("externalDirectory")
                if external and not Path(external).is_relative_to(cwd) and policy["external_directory"] == "deny":
                    update("tool_call", toolCallId=tool_id, title=command, kind="execute", status="failed")
                    chunk("Native external directory denied")
                    finish()
                    continue
                assert policy["bash"] == "ask"
                call_kind = script.get("kind", "execute")
                # OpenCode announces an empty call, populates it, then requests permission.
                update("tool_call", toolCallId=tool_id, title="Shell tool", kind=call_kind, status="pending",
                       rawInput=script.get("initial", {"cwd": cwd}))
                if script.get("holdInitial"):
                    chunk("Shell pending")
                    wait_for_release(wire.with_suffix(".shell-input"))
                raw_update = {"command": command, "workdir": script.get("workdir", cwd)}
                update("tool_call_update", toolCallId=script.get("updateId", tool_id), status="in_progress",
                       rawInput=script.get("updateInput", raw_update))
                if script.get("holdInitial"):
                    chunk("Shell arguments sent")
                    wait_for_release(wire.with_suffix(".shell-permission"))
                tool = {"toolCallId": tool_id, "title": script.get("title", "Shell permission"),
                        "kind": call_kind, "status": "in_progress",
                        "rawInput": script.get("requestInput", {"command": command})}
                if "name" in script:
                    tool["name"] = script["name"]
                shell_permissions[permission_id] = (active, tool_id)
                if script.get("exitFile"):
                    threading.Thread(target=exit_when_released, args=(Path(script["exitFile"]),), daemon=True).start()
                send(id=permission_id, method="session/request_permission",
                     params={"sessionId": native, "toolCall": tool, "options": script.get("options", OPTIONS)})
            elif text.startswith("permission"):
                permission_index += 1
                tool_id = f"edit-{permission_index}"
                tool = {"toolCallId": tool_id, "title": TITLE, "kind": "edit", "status": "pending"}
                update("tool_call", **tool)
                send(id=f"perm-{permission_index}", method="session/request_permission",
                     params={"sessionId": native, "toolCall": tool, "options": OPTIONS})
            elif text == "cached":
                chunk("done")
                send(id=active, result={"stopReason": "end_turn", "usage": {
                    "inputTokens": 100, "outputTokens": 20, "totalTokens": 120,
                    "cachedReadTokens": 20, "cachedWriteTokens": 4}})
                active = None
            elif text == "metered":
                update("usage_update", used=119, size=1000)
                chunk("done")
                send(id=active, result={"stopReason": "end_turn", "usage": {
                    "inputTokens": 100, "outputTokens": 20, "totalTokens": 120}})
                active = None
            elif text == "hold":
                chunk("working")
            elif text == "reject prompt":
                send(id=active, error={"code": -32603, "message": "provider diagnostic OPENCODE_TEST_SECRET"})
                active = None
            elif text == "filter prompt":
                send(id=active, error={
                    "code": -32603,
                    "message": "Internal error: litellm.BadRequestError: fixture finish_reason content_filter SYNTH_SECRET",
                })
                active = None
            elif text == "billing prompt":
                send(id=active, error={
                    "code": -32603,
                    "message": "Internal error: This model is from OpenCode API, which is billed from your balance, not your Go subscription. Your balance is empty. Switch to an OpenCode Go model, or add balance: https://opencode.ai/console/org_SECRET_ORG/billing?credits=1",
                })
                active = None
            elif text == "refuse prompt":
                finish("refusal")
            else:
                chunk("Ack " + text)
                finish()
        elif method == "session/cancel":
            if req_id is not None:
                send(id=req_id, result={})
            if active is not None:
                finish("cancelled")
        elif method == "session/close":
            send(id=req_id, result={})
        elif str(req_id).startswith("perm-") and active is not None:
            outcome = request.get("result", {}).get("outcome", {})
            if outcome.get("outcome") != "cancelled":
                chunk("Permission answered")
                finish()
        elif req_id is not None and method is not None:
            send(id=req_id, error={"code": -32601, "message": "Method not found"})


def wait_for_release(path: Path) -> None:
    """Wait for a test to observe an intermediate ACP state."""
    deadline = time.monotonic() + 15
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(path)
        time.sleep(0.01)


def exit_when_released(path: Path) -> None:
    """Exit the fake ACP peer after the board has opened its question."""
    while not path.exists():
        time.sleep(0.01)
    os._exit(0)


if __name__ == "__main__":
    if sys.argv[2:] == ["models", "--verbose"]:
        if Path(sys.argv[1]).with_suffix(".no-models").exists():
            sys.exit(1)
        print("p/a")
        print(json.dumps({"id": "a", "providerID": "p", "name": "Alpha", "limit": {"context": 1000},
                          "cost": {"input": 1, "output": 2, "cache": {"read": 0.1, "write": 1.25}}}, indent=2))
    else:
        serve(Path(sys.argv[1]))
