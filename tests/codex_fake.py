"""Fake Codex CLI and stdio app-server for the driver contract and take-over tests."""

import hashlib
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from pathlib import Path


ADOPTED_CHAT = [("user", "hello from the CLI"), ("assistant", "reply from the CLI")]


LIMITS = {
    "limitId": "codex",
    "primary": {"usedPercent": 67, "windowDurationMins": 300, "resetsAt": 2_000_000_000},
    "secondary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 2_000_604_800},
}


def token_breakdown(input_tokens, cached_tokens, output_tokens):
    """Return a documented Codex count with cache reads contained in input."""
    return {
        "inputTokens": input_tokens, "cachedInputTokens": cached_tokens,
        "outputTokens": output_tokens, "reasoningOutputTokens": 0,
        "totalTokens": input_tokens + output_tokens,
    }


def install_codex_fake(flotilla):
    """Install the fake executable with an isolated observation folder."""
    script = flotilla.bin / "codex"
    script.write_text(
        f"#!{sys.executable}\nOUT = {str(flotilla.out / 'codex')!r}\n"
        + Path(__file__).read_text()
    )
    script.chmod(0o755)
    result = subprocess.run(
        ["bash", "-lc", "command -v codex"],
        env=flotilla.env(), capture_output=True, text=True, timeout=10,
    )
    assert result.stdout.strip() == str(script), "a login shell would start the real Codex"


def observations(flotilla, stream):
    """Return recorded wire requests, turn completions or MCP observations."""
    path = flotilla.out / "codex" / f"{stream}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def codex_id(flotilla, sid):
    """Read the native thread ID associated with the board conversation."""
    from conftest import wait_for

    meta = flotilla.state / "codex" / f"{sid}.json"
    assert wait_for(meta.exists, 5, 0.05), f"missing Codex thread mapping for {sid}"
    return json.loads(meta.read_text())["thread_id"]


def requests(flotilla, method, thread_id=None):
    """Return requests with the given method and optional native thread ID."""
    return [
        r for r in observations(flotilla, "requests")
        if r.get("method") == method and (thread_id is None or r.get("params", {}).get("threadId") == thread_id)
    ]


def client_replies(flotilla, req_id=None, thread_id=None):
    """Return client JSON-RPC replies, optionally filtered by exact request ID and thread."""
    return [
        {key: value for key, value in reply.items() if key != "thread"}
        for reply in observations(flotilla, "client-replies")
        if (req_id is None or (type(reply["id"]) is type(req_id) and reply["id"] == req_id))
        and (thread_id is None or reply.get("thread") == thread_id)
    ]


def release(flotilla, thread_id):
    """Allow this thread's held response to finish."""
    (flotilla.out / "codex" / f"{thread_id}.release").touch()


_OP_SEQ = [0]


def codex_op(out_or_flotilla, thread_id, op, *, wait=True, timeout=5.0):
    """Queue a synchronous control op for a running fake Codex app-server thread."""
    from conftest import wait_for

    base = out_or_flotilla.out / "codex" if hasattr(out_or_flotilla, "out") else Path(out_or_flotilla)
    ops_dir = base / f"{thread_id}.ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _OP_SEQ[0] += 1
    name = f"{time.time_ns():020d}-{_OP_SEQ[0]:04d}.json"
    tmp = ops_dir / f".{name}"
    dest = ops_dir / name
    tmp.write_text(json.dumps(op))
    os.replace(tmp, dest)
    if wait:
        assert wait_for(lambda: not dest.exists(), timeout, 0.01), f"fake Codex did not process op {op!r}"


class JsonRpcError(Exception):
    """Explicit JSON-RPC error response with code and optional data."""

    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def chat(flotilla, name):
    """Read board-visible user and assistant text in order."""
    body = flotilla.get_json(f"/api/sessions/{name}/chat")
    return [(i["kind"], i["text"]) for i in body["items"] if i["kind"] in ("user", "assistant")]


def append(path, item):
    """Write one complete JSON line."""
    with path.open("a") as file:
        file.write(json.dumps(item) + "\n")


def publish(message):
    """Write a protocol envelope to stdout."""
    print(json.dumps(message), flush=True)


def notification(method, **params):
    """Send one app-server notification."""
    publish({"method": method, "params": params})


def user_item(content):
    """Make a user message thread item."""
    return {"type": "userMessage", "id": str(uuid.uuid4()), "content": content}


def agent_item(text):
    """Make an assistant message thread item."""
    return {"type": "agentMessage", "id": str(uuid.uuid4()), "text": text, "phase": "final_answer"}


def turn_record(items, status):
    """Build a turn with the app-server wire fields."""
    return {
        "id": str(uuid.uuid4()), "items": items, "status": status, "error": None,
        "startedAt": 1795046400, "completedAt": None, "durationMs": None,
    }


def rollout_event(path, kind, turn_id):
    """Append a native turn event to the fake CLI's rollout."""
    append(path, {
        "type": "event_msg",
        "timestamp": "2026-11-19T00:00:02Z",
        "payload": {"type": kind, "turn_id": turn_id},
    })


def interactive(out, args):
    """Act as a TTY Codex CLI with zero, one or two persisted rollout writers."""
    tid, mode = args
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    folder = home / "sessions" / "2026" / "11" / "19"
    folder.mkdir(parents=True, exist_ok=True)
    second_id = str(uuid.uuid4())
    descriptors = []
    for exact_id in (() if mode.startswith("managed") else (tid, second_id)):
        rollout = folder / f"rollout-2026-11-19T00-00-00-{exact_id}.jsonl"
        append(rollout, {
            "type": "session_meta",
            "timestamp": "2026-11-19T00:00:00Z",
            "payload": {"id": exact_id, "cwd": os.getcwd(), "originator": "codex_cli_rs"},
        })
        rollout_event(rollout, "task_started", exact_id)
        rollout_event(rollout, "task_complete", exact_id)
        if mode == "ambiguous" or (mode == "unique" and exact_id == tid):
            descriptors.append(rollout.open("a"))

    item = user_item([{"type": "text", "text": ADOPTED_CHAT[0][1], "text_elements": []}])
    append(out / f"{tid}.history.jsonl", turn_record([item, agent_item(ADOPTED_CHAT[1][1])], "completed"))
    if mode.startswith("managed"):
        subprocess.Popen(
            [sys.argv[0], "app-server", "--remote-control", "--listen", "unix://", "--managed-daemon", tid, mode],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    (out / f"{tid}.cli-pid").write_text(str(os.getpid()))
    while True:
        signal.pause()



def managed_app_server(out, thread_id, mode):
    """Hold managed rollouts until the test signals daemon eviction."""
    home = Path(os.environ["CODEX_HOME"])
    folder = home / "sessions" / "2026" / "11" / "19"
    descriptors = []
    for exact_id in (thread_id, str(uuid.uuid4())):
        rollout = folder / f"rollout-2026-11-19T00-00-01-{exact_id}.jsonl"
        append(rollout, {
            "type": "session_meta",
            "timestamp": "2026-11-19T00:00:01Z",
            "payload": {
                "id": exact_id,
                "cwd": os.getcwd(),
                "originator": "codex-tui",
                "thread_source": (
                    "user" if exact_id == thread_id or mode == "managed-ambiguous" else "subagent"
                ),
                "source": "vscode",
            },
        })
        rollout_event(rollout, "task_started", exact_id)
        if exact_id == thread_id and mode == "managed-busy":
            busy_rollout = rollout
        else:
            rollout_event(rollout, "task_complete", exact_id)
        descriptors.append(rollout.open("a"))

    held = out / f"{thread_id}.writer-held"
    release_writer = out / f"{thread_id}.release-writer"
    finish_turn = out / f"{thread_id}.finish-cli-turn"
    held.touch()
    (out / f"{thread_id}.daemon-pid").write_text(str(os.getpid()))
    while not release_writer.exists():
        if mode == "managed-busy" and finish_turn.exists():
            rollout_event(busy_rollout, "task_complete", thread_id)
            append(busy_rollout, {
                "type": "event_msg",
                "timestamp": "2026-11-19T00:00:03Z",
                "payload": {"type": "token_count", "info": None, "rate_limits": None},
            })
            finish_turn.unlink()
        time.sleep(0.02)
    for descriptor in descriptors:
        descriptor.close()
    held.unlink()
    while True:
        signal.pause()


def check_mcp(out, config):
    """Start the configured stdio server and exercise tools/list and tools/call."""
    tool_env = {key: os.environ[key] for key in config.get("env_vars", []) if key in os.environ}
    tool_env.update(config.get("env", {}))
    inherited = {
        key: value for key, value in os.environ.items()
        if key not in ("FLOTILLA_HOME", "FLOTILLA_ID", "FLOTILLA_NAME")
    }
    proc = subprocess.Popen(
        [config["command"], *config.get("args", [])],
        cwd=config.get("cwd"), env={**inherited, **tool_env}, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    def rpc(method, params, request_id=None):
        """Send one MCP request, waiting for its matching response if requested."""
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        if request_id is not None:
            for line in proc.stdout:
                response = json.loads(line)
                if response.get("id") == request_id:
                    return response["result"]
            raise RuntimeError(f"MCP closed before replying to {method}")

    timer = threading.Timer(10, proc.kill)
    timer.start()
    try:
        rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "codex", "version": "0.167.0"}}, 1)
        rpc("notifications/initialized", {})
        tools = rpc("tools/list", {}, 2)
        whoami = rpc("tools/call", {"name": "whoami", "arguments": {}}, 3)
        append(out / "mcp.jsonl", {
            "tools": sorted(t["name"] for t in tools["tools"]),
            "whoami": json.loads(whoami["content"][0]["text"]),
        })
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)
        timer.cancel()


class AppServer:
    """Implement the subset of app-server requests used by the contract."""

    def __init__(self, out, cli_options):
        """Parse Codex -c assignments and start with no loaded thread."""
        self.out = out
        assignments = [cli_options[i + 1] for i, arg in enumerate(cli_options) if arg in ("-c", "--config")]
        self.config = tomllib.loads("\n".join(assignments))
        append(
            self.out / "app-server-starts.jsonl",
            {
                "name": os.environ.get("FLOTILLA_NAME"),
                "argv": cli_options,
                "env": {
                    k: os.environ[k]
                    for k in ("FLOTILLA_CODEX_PROMPT_FILE", "FLOTILLA_CODEX_PROMPT_ACK")
                    if k in os.environ
                },
            },
        )
        self.initialized = False
        self.mcp_pending = False
        self.thread_id = None
        self.forked = False
        self.pending_session_start_source = None
        self.turn = None
        self.agent = None
        self.agent_started = False
        self.turn_text = ""
        self.steer_in_flight = False
        self.cwd = None
        self.model = "codex-test"
        self.effort = "medium"
        self.server_request_seq = 0

    def _trusted_hooks_path(self):
        return self.out / "trusted-hooks.json"

    def _load_trusted_hooks(self):
        path = self._trusted_hooks_path()
        return json.loads(path.read_text()) if path.exists() else {}

    def _save_trusted_hooks(self, trusted):
        path = self._trusted_hooks_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(trusted))
        os.replace(tmp, path)

    def _session_start_hooks_metadata(self):
        """Build Codex 0.167.0 HooksListResponse metadata for -c hooks.SessionStart."""
        trusted = self._load_trusted_hooks()
        groups = (self.config.get("hooks") or {}).get("SessionStart") or []
        hooks = []
        order = 0
        for gi, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            matcher = group.get("matcher")
            for hi, hook in enumerate(group.get("hooks") or []):
                if not isinstance(hook, dict):
                    continue
                key = f"/<session-flags>/config.toml:session_start:{gi}:{hi}"
                current_hash = hashlib.sha256(
                    json.dumps({"event": "SessionStart", "matcher": matcher, "hook": hook}, sort_keys=True).encode()
                ).hexdigest()
                trust_status = "trusted" if trusted.get(key) == current_hash else "untrusted"
                entry = {
                    "key": key,
                    "eventName": "sessionStart",
                    "source": "sessionFlags",
                    "sourcePath": "/<session-flags>/config.toml",
                    "handlerType": hook.get("type", "command"),
                    "command": hook.get("command", ""),
                    "matcher": matcher,
                    "additionalContextLimit": hook.get("additionalContextLimit"),
                    "currentHash": current_hash,
                    "trustStatus": trust_status,
                    "enabled": True,
                    "isManaged": False,
                    "displayOrder": order,
                    "timeoutSec": int(hook.get("timeoutSec", 60)),
                    "async": bool(hook.get("async", False)),
                }
                hooks.append(entry)
                order += 1
        return hooks

    def _run_session_start_hooks(self, source):
        """Simulate Codex's lazy SessionStart hook execution on first turn after resume/fork."""
        if (self.out / "skip-hook-exec").exists():
            return
        for hook in self._session_start_hooks_metadata():
            if hook["trustStatus"] != "trusted" or hook["handlerType"] != "command":
                continue
            matcher = hook.get("matcher")
            if matcher and not re.search(matcher, source):
                continue
            cmd = hook.get("command") or ""
            if not cmd:
                continue
            proc = subprocess.run(
                shlex.split(cmd),
                input=json.dumps({"source": source}),
                capture_output=True,
                text=True,
                timeout=10,
                env=dict(os.environ),
            )
            append(
                self.out / "hook-runs.jsonl",
                {
                    "thread": self.thread_id,
                    "source": source,
                    "command": cmd,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                },
            )

    def thread(self):
        """Return the loaded thread and its prior completed turns."""
        history = self.out / f"{self.thread_id}.history.jsonl"
        turns = [json.loads(line) for line in history.read_text().splitlines()] if history.exists() else []
        return {
            "id": self.thread_id, "cwd": self.cwd, "turns": turns, "name": None,
            "path": str(history), "archived": False, "ephemeral": False, "preview": "",
            "createdAt": 1795046400, "updatedAt": 1795046400, "cliVersion": "0.167.0",
            "modelProvider": "openai", "source": "cli", "status": {"type": "idle"},
        }

    def item_event(self, status, item):
        """Send a thread item start or completion on the active turn."""
        notification(f"item/{status}", threadId=self.thread_id, turnId=self.turn["id"], item=item)

    def start_turn(self, params):
        """Start streaming the response, holding its last chunk for a marked prompt."""
        assert self.turn is None
        hold_start = self.out / f"{self.thread_id}.hold-turn-start"
        while hold_start.exists():
            self.process_ops()
            time.sleep(0.01)
        if (self.out / f"{self.thread_id}.exit-on-turn-start").exists():
            (self.out / f"{self.thread_id}.exit-on-turn-start").unlink(missing_ok=True)
            os._exit(0)
        fail_start = self.out / f"{self.thread_id}.fail-next-turn-start"
        if fail_start.exists():
            fail_start.unlink(missing_ok=True)
            raise JsonRpcError(-32600, "forced turn start failure")
        content = params["input"]
        self.turn_text = "".join(part["text"] for part in content if part["type"] == "text")
        user = user_item(content)
        handoff = self.out / "compact-handoff.txt"
        if self.forked and handoff.exists() and "handoff" in self.turn_text.lower():
            self.agent = agent_item(handoff.read_text())
        else:
            self.agent = agent_item(f"ack: {self.turn_text}")
        self.turn = turn_record([], "inProgress")
        self.model = params.get("model") or self.model
        self.effort = params.get("effort") or self.effort
        append(self.out / "turn-settings.jsonl", {
            "thread": self.thread_id, "text": self.turn_text, "model": self.model,
            "effort": self.effort, "summary": params.get("summary"),
        })
        append(self.out / "delivered.jsonl", {
            "thread": self.thread_id, "method": "turn/start", "input": content,
        })
        notification("turn/started", threadId=self.thread_id, turn=self.turn)
        self.item_event("started", user)
        self.item_event("completed", user)
        self.turn["items"].append(user)
        if self.turn_text == "show tool and reasoning events":
            self.rich_items()
        if "[quiet]" not in self.turn_text:
            self.agent_started = True
            self.item_event("started", {**self.agent, "text": ""})
            notification("item/agentMessage/delta", threadId=self.thread_id, turnId=self.turn["id"],
                         itemId=self.agent["id"], delta="ack: ")
        else:
            self.agent_started = False
        return {"turn": {**self.turn, "items": []}}

    def rich_items(self):
        """Emit the documented console, patch, MCP, reasoning, and compaction items."""
        command = {
            "type": "commandExecution", "id": "command-1", "status": "inProgress",
            "command": "printf parity-output", "cwd": self.cwd, "commandActions": [],
        }
        patch = {
            "type": "fileChange", "id": "patch-1", "status": "inProgress",
            "changes": [{"path": "example.txt", "kind": {"type": "add"}, "diff": "+parity"}],
        }
        mcp = {
            "type": "mcpToolCall", "id": "mcp-1", "status": "inProgress",
            "server": "flotilla", "tool": "whoami", "arguments": {},
        }
        for begin, completed in (
            (command, {"status": "completed", "aggregatedOutput": "parity-output", "exitCode": 0}),
            (patch, {"status": "completed"}),
            (mcp, {"status": "failed", "error": {"message": "parity-tool-error"}}),
        ):
            self.item_event("started", begin)
            item = {**begin, **completed}
            self.item_event("completed", item)
            self.turn["items"].append(item)

        thought = {"type": "reasoning", "id": "reasoning-1", "summary": [], "content": []}
        self.item_event("started", thought)
        ids = {"threadId": self.thread_id, "turnId": self.turn["id"], "itemId": thought["id"]}
        notification("item/reasoning/summaryPartAdded", **ids, summaryIndex=0)
        notification("item/reasoning/summaryTextDelta", **ids, summaryIndex=0, delta="parity summary")
        notification("item/reasoning/textDelta", **ids, contentIndex=0, delta="raw thought text")
        thought = {**thought, "summary": ["parity summary"], "content": ["raw thought text"]}
        self.item_event("completed", thought)
        self.turn["items"].append(thought)

        compact = {"type": "contextCompaction", "id": "compaction-1"}
        self.item_event("started", compact)
        time.sleep(0.25)
        self.item_event("completed", compact)
        notification("thread/compacted", threadId=self.thread_id, turnId=self.turn["id"])
        self.turn["items"].append(compact)

    def publish_usage(self, total, last):
        """Publish a thread total and distinct last-request context counters."""
        notification(
            "thread/tokenUsage/updated", threadId=self.thread_id, turnId=self.turn["id"],
            tokenUsage={"total": total, "last": last, "modelContextWindow": 2000},
        )

    def finish_turn(self, status, error=None):
        """Finish the stream and save the completed turn."""
        if status == "completed":
            first_total = token_breakdown(1000, 800, 30)
            if self.turn_text in ("measure usage", "measure usage again"):
                self.publish_usage(first_total, token_breakdown(900, 700, 30))
                self.publish_usage(first_total, token_breakdown(900, 700, 30))
            if self.turn_text == "measure usage again":
                self.publish_usage(token_breakdown(1200, 900, 40), token_breakdown(1000, 850, 10))
            if not self.agent_started:
                self.agent_started = True
                self.item_event("started", {**self.agent, "text": ""})
                notification("item/agentMessage/delta", threadId=self.thread_id, turnId=self.turn["id"],
                             itemId=self.agent["id"], delta="ack: ")
            notification("item/agentMessage/delta", threadId=self.thread_id, turnId=self.turn["id"],
                         itemId=self.agent["id"], delta=self.turn_text)
            self.item_event("completed", self.agent)
            self.turn["items"].append(self.agent)
        self.turn["status"] = status
        if error is not None:
            self.turn["error"] = error
        self.turn["completedAt"] = 1795046401
        append(self.out / f"{self.thread_id}.history.jsonl", self.turn)
        notification("turn/completed", threadId=self.thread_id, turn=self.turn)
        self.turn = None
        self.agent_started = False

    def handle(self, message):
        """Handle a client request, reply, or initialization notification."""
        method = message.get("method")
        if method is None and "id" in message and ("result" in message or "error" in message):
            append(self.out / "client-replies.jsonl", {"thread": self.thread_id, **message})
            return
        append(self.out / "requests.jsonl", message)
        if method == "initialized":
            self.initialized = True
            return
        if "id" not in message:
            return
        params = message.get("params") or {}
        request_id = message["id"]
        try:
            if method == "initialize":
                result = {"userAgent": "codex/0.167.0", "codexHome": os.environ["CODEX_HOME"],
                          "platformFamily": "unix", "platformOs": "linux"}
            elif method == "config/read":
                result = {"config": {}, "origins": {}, "layers": None}
            elif method == "hooks/list":
                if (self.out / "fail-hooks-list").exists():
                    raise JsonRpcError(-32601, "Method not found: hooks/list")
                result = {
                    "data": [
                        {
                            "cwd": params.get("cwd") or self.cwd or os.getcwd(),
                            "errors": [],
                            "warnings": [],
                            "hooks": self._session_start_hooks_metadata(),
                        }
                    ]
                }
            elif method == "config/batchWrite":
                if (self.out / "fail-config-batch-write").exists():
                    raise JsonRpcError(-32601, "Method not found: config/batchWrite")
                trusted = self._load_trusted_hooks()
                for edit in params.get("edits") or []:
                    key_path = edit.get("keyPath") or ""
                    m = re.match(r'^hooks\.state\.(?:"([^"]+)"|\'([^\']+)\'|([^.]+))\.trusted_hash$', key_path)
                    if m:
                        hook_key = m.group(1) or m.group(2) or m.group(3)
                        trusted[hook_key] = edit.get("value")
                self._save_trusted_hooks(trusted)
                result = {
                    "filePath": str(Path(os.environ.get("CODEX_HOME", ".")) / "config.toml"),
                    "status": "ok",
                    "version": "1",
                    "overriddenMetadata": None,
                }
            elif method == "model/list":
                if (self.out / "omit-model-catalog").exists():
                    raise ValueError("model list unavailable")
                result = {"data": [
                    {"id": "test-provider-balanced", "model": "test-balanced", "displayName": "Test Balanced",
                     "description": "", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [],
                     "hidden": False, "isDefault": True},
                    {"id": "test-provider-small", "model": "test-small", "displayName": "Test Small",
                     "description": "", "defaultReasoningEffort": "low", "supportedReasoningEfforts": [],
                     "hidden": False, "isDefault": False},
                ], "nextCursor": None}
            elif method == "account/rateLimits/read":
                limits = dict(LIMITS)
                if (self.out / "omit-weekly-limit").exists():
                    limits["secondary"] = None
                result = {"rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}}
            elif method in ("thread/start", "thread/resume", "thread/fork"):
                assert self.initialized, "client must send initialized first"
                self.thread_id = params["threadId"] if method == "thread/resume" else str(uuid.uuid4())
                if method == "thread/resume":
                    assert not (self.out / f"{self.thread_id}.writer-held").exists(), "thread writer still held"
                self.forked = method == "thread/fork"
                if method == "thread/resume":
                    self.pending_session_start_source = "resume"
                elif method == "thread/fork":
                    self.pending_session_start_source = "fork"
                else:
                    self.pending_session_start_source = None
                if self.forked:
                    source = self.out / f"{params['threadId']}.history.jsonl"
                    assert not (self.out / "refuse-fork").exists(), "fake fork refused"
                    if source.exists():
                        (self.out / f"{self.thread_id}.history.jsonl").write_bytes(source.read_bytes())
                self.cwd = params.get("cwd", os.getcwd())
                self.model = params.get("model") or self.config.get("model") or self.model
                self.config.update(params.get("config") or {})
                self.effort = self.config.get("model_reasoning_effort") or self.effort
                self.mcp_pending = True
                notification(
                    "mcpServer/startupStatus/updated",
                    threadId=self.thread_id, name="flotilla", status="starting",
                    error=None, failureReason=None,
                )
                result = {
                    "thread": self.thread(), "model": self.model, "cwd": self.cwd,
                    "reasoningEffort": self.effort,
                }
                startup_permissions = self.out / "startup-permissions.json"
                if startup_permissions.exists():
                    result.update(json.loads(startup_permissions.read_text()))
            elif method == "thread/name/set":
                assert params["threadId"] == self.thread_id
                result = {}
            elif method == "turn/start":
                assert params["threadId"] == self.thread_id
                assert not self.mcp_pending, "flotilla MCP has not started"
                if self.pending_session_start_source is not None:
                    src = self.pending_session_start_source
                    self.pending_session_start_source = None
                    self._run_session_start_hooks(src)
                first = params["input"][0]
                if first.get("text") == "check flotilla identity":
                    check_mcp(self.out, self.config["mcp_servers"]["flotilla"])
                result = self.start_turn(params)
            elif method == "turn/steer":
                self.steer_in_flight = True
                try:
                    delay_file = self.out / f"{self.thread_id}.steer-delay"
                    if delay_file.exists():
                        time.sleep(float(delay_file.read_text().strip()))
                    err_file = self.out / f"{self.thread_id}.steer-error.json"
                    if err_file.exists():
                        cfg = json.loads(err_file.read_text())
                        if cfg.get("once", False):
                            err_file.unlink(missing_ok=True)
                        if cfg.get("complete_first") and self.turn is not None:
                            self.finish_turn("completed")
                        if cfg.get("disconnect"):
                            os._exit(0)
                        if cfg.get("hang"):
                            return
                        raise JsonRpcError(
                            cfg.get("code", -32600),
                            cfg.get("message", "no active turn to steer"),
                            cfg.get("data"),
                        )
                    if (
                        params.get("threadId") != self.thread_id
                        or self.turn is None
                        or params.get("expectedTurnId") != self.turn["id"]
                    ):
                        raise JsonRpcError(-32600, "no active turn to steer")
                    if "[non-steerable]" in self.turn_text or (self.out / f"{self.thread_id}.non-steerable").exists():
                        raise JsonRpcError(
                            -32600,
                            "active turn is not steerable",
                            {"codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}}},
                        )
                    user = user_item(params["input"])
                    self.item_event("started", user)
                    self.item_event("completed", user)
                    self.turn["items"].append(user)
                    append(self.out / "delivered.jsonl", {
                        "thread": self.thread_id, "method": "turn/steer", "input": params["input"],
                    })
                    result = {"turnId": self.turn["id"]}
                finally:
                    self.steer_in_flight = False
            elif method == "turn/interrupt":
                hold_int = self.out / f"{self.thread_id}.hold-interrupt"
                while hold_int.exists():
                    time.sleep(0.01)
                assert self.turn is not None
                assert params == {"threadId": self.thread_id, "turnId": self.turn["id"]}
                self.finish_turn("interrupted")
                result = {}
            else:
                raise ValueError(f"unsupported fake method {method}")
        except JsonRpcError as exc:
            err = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                err["data"] = exc.data
            publish({"id": request_id, "error": err})
        except (AssertionError, KeyError, ValueError, RuntimeError, OSError) as exc:
            publish({"id": request_id, "error": {"code": -32602, "message": str(exc)}})
        else:
            publish({"id": request_id, "result": result})

    def process_ops(self):
        """Process any queued test control ops for the active thread."""
        if not self.thread_id:
            return
        ops_dir = self.out / f"{self.thread_id}.ops"
        if not ops_dir.exists():
            return
        for path in sorted(ops_dir.glob("*.json")):
            if path.name.startswith("."):
                continue
            entry = json.loads(path.read_text())
            op = entry.get("op")
            if op == "notify":
                params = dict(entry.get("params") or {})
                if params.get("threadId") == "__SELF__":
                    params["threadId"] = self.thread_id
                if params.get("turnId") == "__TURN__":
                    params["turnId"] = self.turn["id"] if self.turn is not None else None
                notification(entry["method"], **params)
            elif op == "server_request":
                params = entry.get("params")
                if isinstance(params, dict):
                    params = dict(params)
                    if params.get("threadId") == "__SELF__":
                        params["threadId"] = self.thread_id
                    if params.get("turnId") == "__TURN__":
                        params["turnId"] = self.turn["id"] if self.turn is not None else None
                req_id = entry.get("id")
                if req_id is None:
                    self.server_request_seq += 1
                    req_id = self.server_request_seq
                msg = {"id": req_id, "method": entry["method"]}
                if "params" in entry:
                    msg["params"] = params
                publish(msg)
            elif op == "usage":
                if self.turn is not None:
                    self.publish_usage(token_breakdown(*entry["total"]), token_breakdown(*entry["last"]))
            elif op == "fail_turn":
                if self.turn is not None:
                    self.finish_turn("failed", error=entry.get("error"))
            elif op == "exit":
                path.unlink(missing_ok=True)
                os._exit(0)
            path.unlink(missing_ok=True)

    def run(self):
        """Read requests while checking for external release of a held turn."""
        pending = queue.Queue()

        def read():
            """Read stdin without blocking the release loop."""
            for line in sys.stdin:
                msg = json.loads(line)
                if msg.get("method") == "turn/steer" and self.steer_in_flight:
                    append(self.out / "steer-overlaps.jsonl", {"thread": self.thread_id, "id": msg.get("id")})
                pending.put(msg)
            pending.put(None)

        threading.Thread(target=read, daemon=True).start()
        while True:
            try:
                message = pending.get(timeout=0.02)
            except queue.Empty:
                pass
            else:
                if message is None:
                    return
                self.handle(message)
            self.process_ops()
            if self.mcp_pending and not (self.out / "hold-mcp").exists():
                self.mcp_pending = False
                notification(
                    "mcpServer/startupStatus/updated",
                    threadId=self.thread_id, name="flotilla", status="ready",
                    error=None, failureReason=None,
                )
            if self.turn is not None:
                release = self.out / f"{self.thread_id}.release"
                if " [hold]" not in self.turn_text or release.exists():
                    release.unlink(missing_ok=True)
                    self.finish_turn("completed")


if __name__ == "__main__":
    out = Path(OUT)
    out.mkdir(parents=True, exist_ok=True)
    if "--managed-daemon" in sys.argv[1:]:
        managed_app_server(out, *sys.argv[-2:])
    elif "app-server" in sys.argv[1:]:
        AppServer(out, sys.argv[1:]).run()
    else:
        interactive(out, sys.argv[1:])
