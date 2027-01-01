"""Setup for the session-control tests (flotilla-night C1-C12): an interactive fake claude/agy, and helpers.

Sessions are SDK sessions (sdk_fake.py); the interactive fake is the claude (and agy) a user runs in a screen outside
flotilla, which Take over ends. On top of the conftest fake it:
* reads its terminal byte by byte (no line editing, no echo, no signals from keys) and appends every line it reads
  to its transcript as a `user` record followed by an `assistant` record with text `ack: <line>` (claude only);
  every line also goes to `<out>/lines.json`, Escape bytes are counted in `<out>/escapes`, Ctrl-C bytes in `<out>/ctrl_c`;
* treats the line `/exit` as exit (claude: removes its registry file, exits 0); agy exits on the second Ctrl-C;
* accepts `--resume <id>` (uses that id); after a resume it records a new load of FLOTILLA_HARNESS with the first line it
  reads, and only when its text differs from the last load in the transcript, as the real claude does
  (`<out>/loads_recorded` is then 1 or 0);
* strips bracketed-paste markers ESC[200~ / ESC[201~ and keeps everything between them, newlines included, in one line;
  a lone Escape is counted after 0.2 s without a following byte;
* with `--append-system-prompt-file P` writes P's text to `<out>/append_prompt`;
* `<out>/keep_ignore_exit` makes it ignore `/exit`.
* with FLOTILLA_TEST_FAKE_RUN="<cmd> <args>" in its env it runs that command at start (split on spaces, its own env and PATH)
  and writes {code, stdout, stderr} to `<out>/run.json` before `<out>/pid`.
"""

import base64
import json
import os
import pty
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import pytest
from board_fixtures import T0, at, cross_session, queue_op
from conftest import FIXED_UUID, Flotilla, wait_for

INTERACTIVE_FAKE = r'''#!{python}
import datetime, json, os, select, signal, sys, termios, threading, time

OUT = {out!r}
CLAUDE_HOME = {claude_home!r}
HARNESS = {harness!r}
FIXED_UUID = {fixed_uuid!r}
AGENT = {agent!r}

pid = os.getpid()
args = sys.argv[1:]
sty = os.environ.get("STY", "")
if "." in sty:
    key = sty.split(".", 1)[1]
elif os.environ.get("FLOTILLA_NAME"):
    key = "flotilla_" + os.environ["FLOTILLA_NAME"]
else:
    key = "pid%d" % pid
d = os.path.join(OUT, key)
os.makedirs(d, exist_ok=True)
for f in ("ctl_exit", "ctl_cd", "ctl_append", "pid", "escapes", "ctrl_c", "lines.json", "append_prompt",
          "loads_recorded"):
    try:
        os.unlink(os.path.join(d, f))
    except FileNotFoundError:
        pass
lock = threading.Lock()


def put(name, text):
    tmp = os.path.join(d, "." + name + ".tmp")
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, os.path.join(d, name))


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def value_of(flag):
    return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None


put("argv.json", json.dumps(args))
put("argv", "".join(a + "\n" for a in args))
put("cwd", os.getcwd())
put("env.json", json.dumps(dict(os.environ)))
prompt_file = value_of("--append-system-prompt-file")
if prompt_file:
    with open(prompt_file) as fh:
        put("append_prompt", fh.read())
    put("append_prompt_path", prompt_file)

check_load = [False]


def harness_text():
    with open(HARNESS) as fh:
        content = fh.read()
    return content[:-1] if content.endswith("\n") else content


def last_load():
    last = None
    try:
        with open(transcript) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                att = r.get("attachment") or {{}}
                if r.get("type") == "attachment" and att.get("type") == "instructions":
                    for f in att.get("files", []):
                        if f.get("path") == HARNESS:
                            last = f.get("content")
    except FileNotFoundError:
        pass
    return last


def record_load():
    ts = now()
    record = {{"type": "attachment", "timestamp": ts, "attachment": {{"type": "instructions",
              "files": [{{"path": HARNESS, "type": "User", "content": harness_text()}}]}}}}
    with open(transcript, "a") as fh:
        fh.write(json.dumps(record) + "\n")
    put("loaded_ts", ts)


registry = None
transcript = None
if AGENT == "claude":
    resumed = value_of("--resume")
    sid = value_of("--session-id") or resumed or FIXED_UUID
    transcript = os.path.join(CLAUDE_HOME, "projects", "x", sid + ".jsonl")
    if not resumed:
        record_load()
    else:
        check_load[0] = True
    put("session_id", sid)
    registry = os.path.join(CLAUDE_HOME, "sessions", "%d.json" % pid)
    tmp = os.path.join(CLAUDE_HOME, "sessions", ".%d.json.tmp" % pid)
    with open(tmp, "w") as fh:
        json.dump({{"pid": pid, "sessionId": sid, "status": "idle", "name": "fake-" + key}}, fh)
    os.replace(tmp, registry)

saved_tty = None
try:
    if os.isatty(0):
        saved_tty = termios.tcgetattr(0)
        raw = termios.tcgetattr(0)
        raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
        raw[6][termios.VMIN] = 1
        raw[6][termios.VTIME] = 0
        termios.tcsetattr(0, termios.TCSANOW, raw)
except termios.error:
    saved_tty = None


def finish(*_):
    if registry:
        try:
            os.unlink(registry)
        except FileNotFoundError:
            pass
    if saved_tty is not None:
        try:
            termios.tcsetattr(0, termios.TCSANOW, saved_tty)
        except termios.error:
            pass
    os._exit(0)


signal.signal(signal.SIGTERM, finish)
signal.signal(signal.SIGHUP, finish)


def control():
    while True:
        cd = os.path.join(d, "ctl_cd")
        if os.path.exists(cd):
            with open(cd) as fh:
                target = fh.read().strip()
            os.unlink(cd)
            os.chdir(target)
            put("cwd", os.getcwd())
        app = os.path.join(d, "ctl_append")
        if transcript and os.path.exists(app):
            with open(app) as fh:
                lines = fh.read()
            with lock:
                with open(transcript, "a") as fh:
                    fh.write(lines)
            os.unlink(app)
        if os.path.exists(os.path.join(d, "ctl_exit")):
            finish()
        time.sleep(0.01)


threading.Thread(target=control, daemon=True).start()
run_cmd = os.environ.get("FLOTILLA_TEST_FAKE_RUN")
if run_cmd:
    import subprocess
    try:
        done = subprocess.run(run_cmd.split(), capture_output=True, text=True, timeout=30)
        put("run.json", json.dumps({{"code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}}))
    except Exception as e:
        put("run.json", json.dumps({{"code": None, "stdout": "", "stderr": repr(e)}}))
put("pid", str(pid))

lines = []
counter = [0]


def handle(line):
    lines.append(line)
    put("lines.json", json.dumps(lines))
    if AGENT != "claude":
        return
    if line == "/exit" and not os.path.exists(os.path.join(d, "keep_ignore_exit")):
        finish()
    if check_load[0]:
        check_load[0] = False
        changed = last_load() != harness_text()
        if changed:
            with lock:
                record_load()
        put("loads_recorded", "1" if changed else "0")
    counter[0] += 1
    ts = now()
    user = {{"type": "user", "timestamp": ts, "message": {{"role": "user", "content": line}}}}
    answer = {{"type": "assistant", "timestamp": ts, "message": {{"id": "ack-%d-%d" % (pid, counter[0]),
              "type": "message", "role": "assistant", "model": "claude-opus-5-5",
              "content": [{{"type": "text", "text": "ack: " + line}}],
              "usage": {{"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0}}}}}}
    with lock:
        with open(transcript, "a") as fh:
            fh.write(json.dumps(user) + "\n" + json.dumps(answer) + "\n")


escapes = 0
ctrl_c = 0
buf = b""
esc = b""
in_paste = False
MARKS = {{b"\x1b[200~": True, b"\x1b[201~": False}}


def byte(b):
    global escapes, ctrl_c, buf, esc, in_paste
    if esc:
        esc += bytes([b])
        if esc in MARKS:
            in_paste = MARKS[esc]
            esc = b""
            return
        if any(m.startswith(esc) for m in MARKS):
            return
        rest, esc = esc[1:], b""
        lone_escape()
        for c in rest:
            byte(c)
        return
    if b == 0x1b:
        esc = b"\x1b"
    elif b == 0x03 and not in_paste:
        ctrl_c += 1
        put("ctrl_c", str(ctrl_c))
        if AGENT != "claude" and ctrl_c >= 2:
            finish()
    elif b in (0x0d, 0x0a):
        if in_paste:
            buf += b"\n"
        else:
            if buf:
                handle(buf.decode("utf-8", "replace"))
            buf = b""
    else:
        buf += bytes([b])


def lone_escape():
    global escapes
    escapes += 1
    put("escapes", str(escapes))


while True:
    if esc:
        ready, _, _ = select.select([0], [], [], 0.2)
        if not ready:
            esc = b""
            lone_escape()
            continue
    try:
        data = os.read(0, 4096)
    except OSError:
        break
    if not data:
        break
    for b in data:
        byte(b)
finish()
'''

AGENTS = ("claude", "agy")


def install_interactive_fakes(flotilla):
    """Write the interactive fake as bin/claude and bin/agy of this flotilla."""
    for agent in AGENTS:
        script = flotilla.bin / agent
        script.write_text(INTERACTIVE_FAKE.format(
            python=sys.executable, out=str(flotilla.out), claude_home=str(flotilla.claude_home),
            harness=str(flotilla.harness), fixed_uuid=FIXED_UUID, agent=agent))
        script.chmod(0o755)


def agy_is_first(flotilla) -> bool:
    return flotilla._agent_is_first("agy")


def make_ctl_flotilla() -> Flotilla:
    """Construct a Flotilla with interactive + SDK fakes installed (for module-scoped fixtures)."""
    h = Flotilla()
    install_interactive_fakes(h)
    h.install_sdk()
    if not h.fakes_are_first():
        h.cleanup()
        pytest.skip("the test env does not find the fake claude first")
    if not agy_is_first(h):
        h.cleanup()
        pytest.skip("the test env does not find the fake agy first")
    return h


@pytest.fixture
def ctl(flotilla):
    """The conftest flotilla with the SDK fake as bin/claude and the interactive fakes behind it (bin/claude-screen)
    and as bin/agy."""
    install_interactive_fakes(flotilla)
    flotilla.install_sdk()
    if not agy_is_first(flotilla):
        pytest.skip("a login shell with the test env does not find the fake agy first")
    return flotilla


def start(flotilla, **env):
    """Start flotilla serve."""
    flotilla.start_server(**env)


def cli(flotilla, *args, timeout=30, **env):
    return flotilla.cli(*args, env=flotilla.env(**env), timeout=timeout)


def new_for_setup(flotilla, name, *extra, env=None):
    """Create a plain setup session over the real CLI socket without a cold interpreter."""
    from flotilla.cli import new_request
    from flotilla.server import NAME

    if extra or env is not None or not NAME.fullmatch(name):
        result = cli(flotilla, "new", name, *extra, timeout=60, **(env or {}))
        assert result.returncode == 0, (result.stdout, result.stderr)
        return
    request = new_request(name, {})
    assert isinstance(request, dict), request
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(60)
        connection.connect(str(flotilla.sock))
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile() as reader:
            response = json.loads(reader.readline())
    assert response["code"] == 0 and isinstance(response["message"], str), response


def json_body(body):
    try:
        return json.loads(body)
    except ValueError:
        return {"not json": body[:300]}


def post(flotilla, path, body=None, timeout=10, origin="same"):
    """POST JSON (default {}) with a same-origin header; return (status, parsed body). timeout in seconds."""
    if getattr(flotilla, "_client", None) is not None:
        status, _, raw = flotilla.post_json(path, {} if body is None else body, origin=origin)
        return status, json_body(raw)
    data = json.dumps({} if body is None else body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{flotilla.port}{path}", data=data, method="POST")
    req.add_header("Authorization", "Basic " + base64.b64encode(b"flotilla:pw").decode())
    req.add_header("Content-Type", "application/json")
    if origin == "same":
        req.add_header("Origin", flotilla.origin)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json_body(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json_body(e.read())


def runner_up(flotilla, sid, timeout=20.0) -> bool:
    """Wait until the runner of SDK session sid answers status on state/run/<sid>.sock (round 4 D1)."""
    def up():
        p = flotilla.state / "run" / f"{sid}.sock"
        if not p.exists():
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(3)
                s.connect(str(p))
                s.sendall(b'{"op": "status"}\n')
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk:
                        return False
                    buf += chunk
            return json.loads(buf.split(b"\n", 1)[0]).get("ok") is True
        except (OSError, ValueError):
            return False
    return bool(wait_for(up, timeout, 0.02))


def new(flotilla, *extra, name=None):
    """flotilla new <name> [extra] (an SDK session, round 4 D9); return (name, fake info) once its runner answers."""
    n = name or flotilla.name()
    r = cli(flotilla, "new", n, *extra, timeout=60)
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    if fake.get("sdk"):
        assert runner_up(flotilla, fake["session_id"]), f"the runner of {n} does not answer"
    return n, fake


def new_idle(flotilla, *extra, name=None):
    n, fake = new(flotilla, *extra, name=name)
    s = flotilla.wait_session(n, {"running": True, "status": "idle"})
    assert s and s.get("status") == "idle", s
    return n, fake


def held_turn(flotilla, n, text="work"):
    """Send a text that keeps the fake claude's turn open, so the runner reports the session busy (round 4 D8), until
    a release op or an interrupt."""
    status, body = post(flotilla, f"/api/sessions/{n}/send", {"text": f"{text} [hold]"})
    assert status == 200, body
    s = flotilla.wait_session(n, {"status": "busy"}, timeout=20)
    assert s and s["status"] == "busy", s


def lines(flotilla, screen) -> list[str]:
    """What the agent in this screen got: for an SDK session the texts of its user messages, else the typed lines."""
    if flotilla.sdk_sid(screen):
        return flotilla.typed(screen)
    p = flotilla.fake(screen) / "lines.json"
    return json.loads(p.read_text()) if p.exists() else []


def count(flotilla, screen, what) -> int:
    p = flotilla.fake(screen) / what
    return int(p.read_text()) if p.exists() else 0


def records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def user_texts(path: Path) -> list[str]:
    """The string contents of the user records of a transcript, in order."""
    return [r["message"]["content"] for r in records(path)
            if r.get("type") == "user" and isinstance(r.get("message", {}).get("content"), str)]


def wait_user_texts(flotilla, sid, expected, timeout=5.0):
    wait_for(lambda: user_texts(flotilla.transcript(sid)) == expected, timeout, 0.02)
    return user_texts(flotilla.transcript(sid))


def set_status(flotilla, pid, status):
    """Rewrite the fake claude's registry file with this status."""
    path = flotilla.claude_home / "sessions" / f"{pid}.json"
    data = json.loads(path.read_text())
    data["status"] = status
    tmp = path.with_name(f".{pid}.json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def set_registry_name(flotilla, pid, name, source=None):
    """Rewrite the fake claude's registry file with this name and nameSource (None removes the field)."""
    path = flotilla.claude_home / "sessions" / f"{pid}.json"
    data = json.loads(path.read_text())
    for key, value in (("name", name), ("nameSource", source)):
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    tmp = path.with_name(f".{pid}.json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def events_of(flotilla, kind):
    return [e for e in flotilla.events() if e.get("type") == kind]


def strip_ts(e):
    return {k: v for k, v in e.items() if k != "ts"}


def now_ts():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---- a transcript for the chat items (C9)

def chat_user_text(ts, t):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": t}}


def user_blocks(ts, t):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": t}]}}


def assistant(ts, mid, content):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                        "content": content, "usage": {"input_tokens": 1, "output_tokens": 1,
                                                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}


def result(ts, uid, content, is_error=False):
    block = {"type": "tool_result", "tool_use_id": uid, "content": content}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [block]}}


LONG_COMMAND = "echo start\n" + "x" * 400 + "\necho end"
LONG_RESULT = "y" * 2200


def chat_records(t0=T0):
    p = lambda n: at(t0, n)
    return [
        chat_user_text(p(0), "list the files"),
        assistant(p(5), "a1", [{"type": "thinking", "thinking": "hidden thought", "signature": "sig"},
                               {"type": "text", "text": "I will list them."}]),
        assistant(p(6), "a1", [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": LONG_COMMAND}}]),
        result(p(16), "u1", [{"type": "text", "text": "a\nb"}]),
        user_blocks(p(20), "also this"),
        queue_op(p(25), "enqueue", cross_session("uds:/run/user/1000/cc-socks/4064136.sock", "acme-app-081126",
                                                 "please review MR 19")),
        assistant(p(30), "b1", [{"type": "tool_use", "id": "u2", "name": "Read", "input": {"file_path": "/a"}}]),
        result(p(31), "u2", LONG_RESULT, is_error=True),
        {"type": "attachment", "timestamp": p(35), "attachment": {"type": "instructions", "files": []}},
        assistant(p(40), "c1", [{"type": "text", "text": "done"}]),
    ]


def expected_chat(t0=T0, served=False):
    """C9 items for chat_records, without the tool items' `input` (checked on its own); tool items carry result_ts,
    the timestamp of the record holding the result (round2 C1); the non-empty thinking block is a thinking item before
    the message's text (round3 V3). The turn items (turn-cost): the segment of the Bash call is closed by "also this"
    (calls 1, one call of 1 input and 1 output token on claude-opus-5-5, cost 2.4e-05). Through serve (served=True) a
    closed turn item has open false, and the segment of calls b1 and c1 is still open: its tail item (calls 2, cost
    4.8e-05) is the last item on the page."""
    p = lambda n: at(t0, n)
    closed = {"kind": "turn", "ts": p(6), "calls": 1, "cost_usd": 2.4e-05, "context": 1, "tokens": 2, "context_added": 2}
    if served:
        closed["open"] = False
    items = [
        {"kind": "user", "ts": p(0), "text": "list the files"},
        {"kind": "thinking", "ts": p(5), "text": "hidden thought"},
        {"kind": "assistant", "ts": p(5), "text": "I will list them."},
        {"kind": "tool", "ts": p(6), "tool": "Bash", "command": LONG_COMMAND, "result": "a\nb", "error": False, "id": "u1", "result_ts": p(16)},
        closed,
        {"kind": "user", "ts": p(20), "text": "also this"},
        {"kind": "message", "ts": p(25), "from": "acme-app-081126", "text": "please review MR 19"},
        {"kind": "tool", "ts": p(30), "tool": "Read", "result": LONG_RESULT[:2000], "error": True, "id": "u2",
         "result_ts": p(31)},
        {"kind": "assistant", "ts": p(40), "text": "done"},
    ]
    if served:
        items.append({"kind": "turn", "ts": p(40), "calls": 2, "cost_usd": 4.8e-05, "context": 1, "tokens": 4, "context_added": 0, "open": False})
    return items


def without_input(items):
    return [{k: v for k, v in i.items() if not (i.get("kind") == "tool" and k == "input")} for i in items]
