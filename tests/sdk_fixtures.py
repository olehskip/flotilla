"""Setup for the SDK-session tests (specs/flotilla-round4.md).

Choice of fake: the real `flotilla runner` (on the real `claude-agent-sdk`) runs against a fake `claude` on PATH that
speaks the CLI side of the SDK's stream-json protocol (tests/sdk_fake.py). `flotilla serve` is real too, so the serve
side is tested through the runner it starts, and the runner through its socket (docs/design.md). No real Claude
ever starts: bin/claude is the fake, HOME is a temp folder, and every test checks the fake saw the start.

Without `--input-format stream-json` the fake hands over to the interactive fake of ctl_fixtures (bin/claude-screen),
so screen sessions (`flotilla new --screen`, adopted screens) behave as in the earlier tests.
"""

import json
import os
import pty
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from conftest import REPO, wait_for
from ctl_fixtures import cli, install_interactive_fakes, new_for_setup, start
from sdk_fake import FAKE_SDK


def install_sdk_fake(flotilla):
    """bin/claude = the SDK fake; bin/claude-screen = the interactive fake it hands over to; codex/agy interactive."""
    install_interactive_fakes(flotilla)
    os.replace(flotilla.bin / "claude", flotilla.bin / "claude-screen")
    script = flotilla.bin / "claude"
    script.write_text(FAKE_SDK.format(python=sys.executable, out=str(flotilla.out),
                                      claude_home=str(flotilla.claude_home), harness=str(flotilla.harness),
                                      screen_fake=str(flotilla.bin / "claude-screen")))
    script.chmod(0o755)


@pytest.fixture
def sdk(ctl, monkeypatch, sdk_preloader):
    """The ctl flotilla with the SDK fake as bin/claude; no API key reaches anything it starts."""
    install_sdk_fake(ctl)
    ctl.warm_serve = sdk_preloader
    for k in [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    return ctl


# ---- the fake's files

def fdir(flotilla, sid) -> Path:
    return flotilla.out / "sdk" / sid


def jsonl(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def inbox(flotilla, sid) -> list:
    """The user messages the fake claude of this session read from the SDK, in order: a message that is only text
    blocks reads as its text; one with other blocks (images) stays a list of blocks."""
    out = []
    for content in jsonl(fdir(flotilla, sid) / "inbox.jsonl"):
        if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
            content = "".join(b.get("text", "") for b in content)
        out.append(content)
    return out


def result_files(flotilla, sid) -> list[Path]:
    """The fake's finished result files (not the .tmp ones it is still writing)."""
    return [p for p in (fdir(flotilla, sid) / "results").glob("*.json") if not p.name.startswith(".")]


def wait_inbox(flotilla, sid, count, timeout=10.0) -> list[str]:
    wait_for(lambda: len(inbox(flotilla, sid)) >= count, timeout, 0.02)
    return inbox(flotilla, sid)


def controls(flotilla, sid, subtype=None) -> list[dict]:
    """The control requests the SDK sent to the fake claude (optionally only one subtype)."""
    items = jsonl(fdir(flotilla, sid) / "control.jsonl")
    return [c for c in items if subtype is None or c.get("subtype") == subtype]


def starts(flotilla, sid) -> list[str]:
    p = fdir(flotilla, sid) / "starts"
    return p.read_text().split() if p.exists() else []


def fake_argv(flotilla, sid) -> list[str]:
    return json.loads((fdir(flotilla, sid) / "argv.json").read_text())


def fake_pid(flotilla, sid) -> int | None:
    p = fdir(flotilla, sid) / "pid"
    return int(p.read_text()) if p.exists() else None


def fake_alive(flotilla, sid) -> bool:
    pid = fake_pid(flotilla, sid)
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0] != "Z"
    except OSError:
        return False


_op_counter = [0]


def fake_op(flotilla, sid, op, wait=True, timeout=20.0):
    """Drop a ctl file for the fake claude of this session; return its result (or None when not waiting)."""
    _op_counter[0] += 1
    name = f"{time.time_ns():020d}-{_op_counter[0]:04d}.json"
    d = fdir(flotilla, sid)
    tmp = d / "ctl" / f".{name}"
    tmp.write_text(json.dumps(op))
    os.replace(tmp, d / "ctl" / name)
    if not wait:
        return None
    res = d / "results" / name
    assert wait_for(res.exists, timeout, 0.02), f"the fake claude did not finish {op.get('op')}"
    return json.loads(res.read_text())


def emit(flotilla, sid, *lines):
    return fake_op(flotilla, sid, {"op": "emit", "lines": list(lines)})


def call_tool(flotilla, sid, name, arguments=None, timeout=20.0):
    """Have Claude call the in-process board tool <name>; return the JSON-RPC response."""
    return fake_op(flotilla, sid, {"op": "call", "name": name, "arguments": arguments or {}}, timeout=timeout)


def tool_text(response) -> tuple[bool, str]:
    """(is_error, text) of a tools/call JSON-RPC response."""
    assert "result" in response, response
    res = response["result"]
    texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
    return bool(res.get("isError")), "".join(texts)


def run_hook(flotilla, sid, event, input, tool_use_id=None) -> dict:
    """Have Claude run the SDK's hook callbacks for `event` with this input, as the CLI does; return
    {"callbacks": [callback ids called], "outputs": [each callback's output]}."""
    return fake_op(flotilla, sid, {"op": "hook", "event": event, "input": input, "tool_use_id": tool_use_id})


def post_tool_use(flotilla, sid, agent_id=None, tool_name="Bash") -> dict:
    """A PostToolUse hook for a tool call that just ended: a subagent's (with agent_id) or the main agent's."""
    tid = f"toolu_{uuid.uuid4().hex[:12]}"
    inp = {"hook_event_name": "PostToolUse", "permission_mode": "bypassPermissions", "tool_name": tool_name,
           "tool_input": {"command": "ls"}, "tool_response": {"stdout": "a.txt", "stderr": "", "interrupted": False},
           "tool_use_id": tid}
    if agent_id:
        inp.update({"agent_id": agent_id, "agent_type": "general-purpose"})
    return run_hook(flotilla, sid, "PostToolUse", inp, tid)


def subagent_stop(flotilla, sid, agent_id, stop_hook_active=False) -> dict:
    """A SubagentStop hook: the subagent agent_id is about to finish."""
    inp = {"hook_event_name": "SubagentStop", "permission_mode": "bypassPermissions",
           "stop_hook_active": stop_hook_active, "agent_id": agent_id, "agent_type": "general-purpose",
           "agent_transcript_path": str(flotilla.claude_home / "projects" / "x" / sid / "subagents" /
                                        f"agent-{agent_id}.jsonl"),
           "last_assistant_message": "done"}
    return run_hook(flotilla, sid, "SubagentStop", inp)


def task_message(flotilla, sid, subtype, task_id, status=None, **extra) -> dict:
    """Have Claude stream a task message: task_started, task_updated (status/patch) or
    task_notification."""
    op = {"op": "task", "subtype": subtype, "task_id": task_id, "status": status}
    op.update(extra)
    return fake_op(flotilla, sid, op)


def stream_event(sid, event):
    return {"type": "stream_event", "uuid": str(uuid.uuid4()), "session_id": sid, "parent_tool_use_id": None,
            "event": event}


def rate_limit_event(sid, info):
    return {"type": "rate_limit_event", "rate_limit_info": info, "uuid": str(uuid.uuid4()), "session_id": sid}


# ---- the runner's socket

def runner_sock(flotilla, sid) -> Path:
    return flotilla.state / "run" / f"{sid}.sock"


class RunnerConn:
    """One connection to a runner socket: JSON lines out, JSON lines in (replies, and stream lines when subscribed)."""

    def __init__(self, path: Path, timeout=15.0):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        self.s.connect(str(path))
        self.buf = b""
        self.lines: list[dict] = []
        self.lock = threading.Lock()

    def _read_line(self, timeout):
        self.s.settimeout(timeout)
        while b"\n" not in self.buf:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("runner closed the connection")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def send(self, op: dict):
        self.s.sendall((json.dumps(op) + "\n").encode())

    def request(self, op: dict, timeout=15.0) -> dict:
        """Send one op and return its reply; other lines read meanwhile are kept in self.lines."""
        self.send(op)
        end = time.monotonic() + timeout
        while True:
            line = self._read_line(max(0.1, end - time.monotonic()))
            if line.get("type") == "reply":
                return line
            self.lines.append(line)

    def wait_line(self, predicate, timeout=10.0):
        """Return the first line (kept or new) matching predicate, or None after the timeout."""
        for i, line in enumerate(self.lines):
            if predicate(line):
                return self.lines.pop(i)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                line = self._read_line(max(0.1, end - time.monotonic()))
            except (TimeoutError, socket.timeout):
                return None
            if predicate(line):
                return line
            self.lines.append(line)
        return None

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def runner_request(flotilla, sid, op, timeout=15.0) -> dict:
    c = RunnerConn(runner_sock(flotilla, sid), timeout)
    try:
        return c.request(op, timeout)
    finally:
        c.close()


def wait_runner(flotilla, sid, timeout=20.0) -> bool:
    """Wait until the runner of sid answers status on its socket."""
    def up():
        try:
            return runner_request(flotilla, sid, {"op": "status"}, 3).get("ok") is True
        except (OSError, EOFError, ValueError):
            return False
    return bool(wait_for(up, timeout, 0.2))


# ---- runners started by the test itself

class Runner:
    """A `flotilla runner` the test started itself, with a pty as its terminal; `pre` goes before the session id
    (for example --driver claude, sdk-only DR4)."""

    def __init__(self, flotilla, sid, *args, folder=None, env=None, pre=()):
        self.flotilla, self.sid = flotilla, sid
        folder = Path(folder or flotilla.base / "work" / sid[:8])
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        master, slave = pty.openpty()
        self.master = master
        self.log = flotilla.base / f"runner-{sid[:8]}-{time.time_ns()}.log"
        self.proc = flotilla.popen([sys.executable, "-m", "flotilla", "runner", *pre, sid, *args],
                                   env=flotilla.env(**(env or {})), cwd=str(folder),
                                   stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.output = b""
        self._t = threading.Thread(target=self._pump, daemon=True)
        self._t.start()

    def _pump(self):
        while True:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                return
            if not data:
                return
            self.output += data

    def text(self) -> str:
        return self.output.decode(errors="replace").replace("\r", "")

    def type(self, line: str):
        os.write(self.master, line.encode() + b"\r")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        pid = fake_pid(self.flotilla, self.sid)
        if pid:
            self.flotilla.started_pids.append(pid)


def start_runner(flotilla, sid=None, *args, **kw) -> Runner:
    sid = sid or str(uuid.uuid4())
    r = Runner(flotilla, sid, *args, **kw)
    if not wait_runner(flotilla, sid, 20):
        r.stop()
        pytest.fail(f"the runner did not answer on its socket:\n{r.text()[-1500:]}")
    pid = fake_pid(flotilla, sid)
    if pid:
        flotilla.started_pids.append(pid)
    return r


class FakeServe:
    """A stand-in for flotilla serve's socket that records each request and answers with a canned reply."""

    def __init__(self, path: Path, reply=None):
        self.path = path
        self.requests: list[dict] = []
        self.reply = reply or (lambda req: {"code": 0, "message": json.dumps({"tool": req.get("tool"), "ok": True})})
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(str(path))
        self.s.listen(16)
        self.s.settimeout(0.2)
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.running:
            try:
                conn, _ = self.s.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        conn.settimeout(10)
        try:
            while True:
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                line, buf = buf.split(b"\n", 1)
                req = json.loads(line)
                self.requests.append(req)
                conn.sendall((json.dumps(self.reply(req)) + "\n").encode())
        except (OSError, ValueError):
            return
        finally:
            conn.close()

    def close(self):
        self.running = False
        self.s.close()


# ---- SDK sessions started by flotilla

def screen_sid(flotilla, screen, not_sid=None, timeout=20.0) -> str | None:
    """The session id of the last fake SDK claude started in this screen."""
    p = flotilla.out / "sdk-screen" / screen

    def got():
        if not p.exists():
            return None
        v = p.read_text().strip()
        return v if v and v != not_sid else None
    return wait_for(got, timeout, 0.1)


def start_sdk_session(flotilla, *extra, name=None):
    """Start serve and wait for its first SDK session to be ready."""
    start(flotilla)
    return sdk_new(flotilla, *extra, name=name)


def sdk_new(flotilla, *extra, name=None, idle=True):
    """flotilla new <name> [extra] (an SDK session by default, D9); return (name, session id).
    Waits until the fake claude started under the runner and the runner answers on its socket."""
    n = name or flotilla.name()
    if name is None:
        r = cli(flotilla, "new", n, *extra, timeout=60)
        assert r.returncode == 0, (r.stdout, r.stderr)
    else:
        new_for_setup(flotilla, n, *extra)
    if "--driver" in extra and extra[extra.index("--driver") + 1] != "claude":
        s = flotilla.wait_session(n, {"running": True}, timeout=20)
        assert s and s.get("session_id"), s
        sid = s["session_id"]
        assert wait_runner(flotilla, sid), "the runner of the new session does not answer on its socket"
        return n, sid
    sid = screen_sid(flotilla, f"flotilla_{n}")
    assert sid, f"no SDK claude started in screen flotilla_{n}; screen fakes: {sorted(p.name for p in flotilla.out.iterdir())}"
    pid = fake_pid(flotilla, sid)
    if pid:
        flotilla.started_pids.append(pid)
    assert wait_runner(flotilla, sid), "the runner of the new session does not answer on its socket"
    if idle:
        s = flotilla.wait_session(n, {"running": True}, timeout=10)
        assert s and s.get("running") is True, s
    return n, sid


def post_json(flotilla, path, body=None, timeout=30):
    from ctl_fixtures import post
    return post(flotilla, path, body, timeout=timeout)


def sdk_tool(flotilla, flotilla_id, tool, args, timeout=10.0) -> dict:
    """One sdk_tool request on state/flotilla.sock, as the runner's board tools send it (docs/design.md)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(flotilla.sock))
    try:
        s.sendall((json.dumps({"op": "sdk_tool", "id": flotilla_id, "tool": tool, "args": args}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0]) if buf.strip() else {}
    finally:
        s.close()


__all__ = ["sdk", "install_sdk_fake", "fdir", "jsonl", "inbox", "wait_inbox", "controls", "starts", "fake_argv", "fake_pid",
           "fake_alive", "fake_op", "result_files", "emit", "call_tool", "tool_text", "run_hook", "post_tool_use", "subagent_stop", "task_message", "stream_event", "rate_limit_event", "runner_sock",
           "RunnerConn", "runner_request", "wait_runner", "Runner", "start_runner", "FakeServe", "screen_sid",
           "sdk_new", "post_json", "sdk_tool", "start", "cli"]
