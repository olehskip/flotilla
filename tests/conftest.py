"""Shared setup for the flotilla tests: hypothesis profiles, fake agents, a flotilla serve per test."""

import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import pty
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from functools import cache
from pathlib import Path

import pytest
from hypothesis import Phase, settings
from launch_gate.warm_serve import WarmServe
from sdk_fake import FAKE_SDK

REPO = Path(__file__).resolve().parent.parent

_SHARED_MODULE_FIXTURES: frozenset[str] = frozenset(
    {
        "shared_rb",
        "shared_tg",
        "shared_runs",
        "model_sdk",
        "board_agent",
        "served",
        "processes_module",
    }
)
_SHARED_SHARD_SIZE: int = 12


def _auto_num_workers(
    cpu_count: int, load_1m: float | None, env_override: str | None
) -> int:
    """Return load-aware and capped xdist worker count."""
    if env_override is not None:
        try:
            override = int(env_override.strip())
        except ValueError:
            override = 0
        if override > 0:
            return override
    base = min(max(cpu_count // 2, 1), 16)
    if load_1m is not None and base > 4:
        if load_1m >= cpu_count * 1.5:
            return min(base, 8)
        if load_1m >= cpu_count:
            return min(base, 12)
    return base


def pytest_xdist_auto_num_workers(config) -> int:
    """Return the load-aware xdist worker count for -n auto."""
    try:
        load_1m: float | None = os.getloadavg()[0]
    except (AttributeError, OSError):
        load_1m = None
    return _auto_num_workers(
        os.cpu_count() or 1,
        load_1m,
        os.environ.get("FLOTILLA_PYTEST_WORKERS"),
    )


def _load_local_progress_plugin(config) -> None:
    """Load the optional local FLOTILLA_PROGRESS pytest plugin on the controller only."""
    if hasattr(config, "workerinput") or os.environ.get("FLOTILLA_PYTEST_PROGRESS") == "0":
        return
    has_plugin = getattr(config.pluginmanager, "has_plugin", None)
    if callable(has_plugin) and (
        has_plugin("flotilla_local_pytest_progress") or has_plugin("pytest_flotilla_progress")
    ):
        return
    env_path = os.environ.get("FLOTILLA_PYTEST_PROGRESS_PLUGIN", "").strip()
    path = Path(env_path) if env_path else REPO / "local" / "pytest_flotilla_progress.py"
    if path.suffix != ".py" or not path.is_file():
        return
    spec = importlib.util.spec_from_file_location("flotilla_local_pytest_progress", path)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config.pluginmanager.register(module, name="flotilla_local_pytest_progress")

# the `ctl` fixture and interactive fakes of the session-control tests (flotilla-night C), and the `mc` fixture of
# the board MCP tests (round3 M)
pytest_plugins = ["ctl_fixtures", "mcp_fixtures"]

settings.register_profile(
    "default",
    max_examples=10,
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.target],
    deadline=None,
)
settings.register_profile(
    "ci",
    max_examples=10,
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.target],
    deadline=None,
    derandomize=True,
)
settings.register_profile("debug", max_examples=25, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if os.environ.get("CI") else "default"))

FIXED_UUID = "0f0e0d0c-0b0a-4908-8706-050403020100"

# specs/flotilla-fast-tests.md FT1/FT2: flotilla serve reads these timings from the environment; the tests run it with
# fast values and derive every wait on a server interval from them. FLOTILLA_OVERDUE_SECONDS stays at its default
# (900 s) because the seeded logs place messages minutes apart; the one test that waits for a message to turn overdue
# sets it itself.
POLL_SECONDS = 0.05
CONFIRM_SECONDS = 0.5
ALERT_BATCH_SECONDS = 0.3
LONG_TOOL_SECONDS = 30
EXIT_SECONDS = 30        # reload: how long claude may take to exit after /exit (60 s in production); an exit that
                         # ends sooner ends the wait at once, and a loaded host can take seconds
START_SECONDS = 60       # reload: how long the resumed claude may take to start (120 s in production); a start
                         # that succeeds ends the wait at once, and a loaded host can take tens of seconds
# FLOTILLA_START_SECONDS for the serve of a test that expects a runner start to fail: it waits this cap out, so it is
# short; it still leaves room on a loaded host for the rollback's resume that some of those tests expect to succeed
FAILING_START_SECONDS = 3
LOGIN_WAIT_SECONDS = 0.1  # the wait before a 401 for a wrong password (1 s in production)
SLOW_EXIT = 2.5  # an exit delay for slow fakes: the stop or reload lasts long enough for a test's requests to land in
               # it on a loaded host, and still ends well within EXIT_SECONDS, so the reload succeeds


def _test_path() -> str:
    """Exclude inherited RTK wrappers that would dispatch back into a test's Git shim."""
    return os.pathsep.join(
        entry
        for entry in os.get_exec_path()
        if Path(entry).parts[-2:] != ("bin", "rtk")
    )


def _init_test_git_env() -> dict[str, str]:
    git_bin = shutil.which("git", path=_test_path())
    if not git_bin:
        return {}
    try:
        commit = subprocess.check_output(
            [git_bin, "-C", str(REPO), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        code = subprocess.check_output(
            [
                git_bin,
                "-C",
                str(REPO),
                "log",
                "-1",
                "--format=%H",
                commit,
                "--",
                "flotilla",
                "prompts",
                "bin",
                "pyproject.toml",
                "uv.lock",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.SubprocessError:
        return {}
    return {
        "FLOTILLA_TEST_REPO": str(REPO),
        "FLOTILLA_TEST_GIT_PATH": git_bin,
        "FLOTILLA_TEST_COMMIT": commit,
        "FLOTILLA_TEST_CODE_COMMIT": code,
    }


TIMING_ENV = {
    "FLOTILLA_POLL_SECONDS": str(POLL_SECONDS),
    "FLOTILLA_CONFIRM_SECONDS": str(CONFIRM_SECONDS),
    "FLOTILLA_ALERT_BATCH_SECONDS": str(ALERT_BATCH_SECONDS),
    "FLOTILLA_LONG_TOOL_SECONDS": str(LONG_TOOL_SECONDS),
    "FLOTILLA_EXIT_SECONDS": str(EXIT_SECONDS),
    "FLOTILLA_START_SECONDS": str(START_SECONDS),
    "FLOTILLA_LOGIN_WAIT_SECONDS": str(LOGIN_WAIT_SECONDS),
    "FLOTILLA_KEEP_ALIVE_SECONDS": "0.5",
    "FLOTILLA_FOLLOW_SECONDS": "0.05",
    "FLOTILLA_AUTO_CHECK_SECONDS": "0.05",
    "FLOTILLA_TELEGRAM_SEND_SECONDS": "0.05",
    "FLOTILLA_TELEGRAM_BACKOFF_SECONDS": "0.3",
    "FLOTILLA_TELEGRAM_WATCH_SECONDS": "0.05",
    **_init_test_git_env(),
}


def quiet(polls=10):
    """Sleep while flotilla serve polls `polls` times (at least 0.15 s), to check that something does not happen."""
    time.sleep(max(polls * POLL_SECONDS, 0.15))


def pytest_configure(config):
    config.addinivalue_line("markers", "serial: asserts an upper bound on a duration; runs in the xdist group serial "
                                       "(use -n auto --dist loadgroup)")
    # Each worker can start Vite. Give its compiler and Node small pools so the
    # combined workers leave CPU for Chromium and the fake agents.
    os.environ.setdefault("RAYON_NUM_THREADS", "2")
    os.environ.setdefault("NODE_OPTIONS", "--v8-pool-size=2")
    _load_local_progress_plugin(config)


# Balance browser launches, not item counts. Each shared module report stays
# on one worker. Fixed shards also work for subsets.
_BROWSER_SHARDS = {
    "test_phone_shake": "preview",
    "test_mermaid_diagrams": "diagrams",
    "test_board_ui": "artifacts",
    "test_specs_viewer_ux": "preview",
    "test_starred_session_files": "diagrams",
    "test_session_header_spacing_browser": "preview",
    "test_multi_block_review_selection": "review",
    "test_review_artifacts_browser": "artifacts",
    "test_peer_message_receipts": "artifacts",
    "test_mobile_comment_and_tap": "diagrams",
    "test_chat_path_links": "review",
    "test_chat_session_mentions_browser": "preview",
    "test_nav_other_group": "diagrams",
    "test_native_agent_settings_browser": "artifacts",
    "test_session_back_hierarchy": "diagrams",
    "test_opencode_picker_browser": "review",
    "test_chat_code_blocks_browser": "preview",
}


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config, items):
    shared_counts: dict[tuple[str, ...], int] = {}
    for item in items:
        if item.get_closest_marker("serial"):
            item.add_marker(pytest.mark.xdist_group("serial"))
        # xdist combines group marks, including those inherited from the module.
        grouped = any(mark.args == ("phone-browser",) for mark in item.iter_markers("xdist_group"))
        if grouped or item.get_closest_marker("browser"):
            if not grouped:
                item.add_marker(pytest.mark.xdist_group("phone-browser"))
            shard = _BROWSER_SHARDS.get(item.path.stem, "preview")
            if item.path.stem == "test_specs_viewer_ux" and "specs_links_browser_report" in item.fixturenames:
                shard = "artifacts"
            item.add_marker(pytest.mark.xdist_group(shard))
        elif item.get_closest_marker("serial") is None and item.get_closest_marker("xdist_group") is None:
            fixture = next(
                (name for name in getattr(item, "fixturenames", ()) if name in _SHARED_MODULE_FIXTURES),
                None,
            )
            if fixture is not None:
                bucket: tuple[str, ...] = (item.path.stem, fixture)
                if fixture == "board_agent":
                    callspec = getattr(item, "callspec", None)
                    if callspec is not None:
                        driver_param = callspec.params.get("driver")
                        if driver_param is None:
                            driver_param = callspec.params.get("board_agent")
                        if driver_param is not None:
                            bucket = (item.path.stem, fixture, str(driver_param))
                count = shared_counts.get(bucket, 0)
                shared_counts[bucket] = count + 1
                shard_index = count // _SHARED_SHARD_SIZE
                item.add_marker(pytest.mark.xdist_group(f"shared:{':'.join(bucket)}:{shard_index}"))
    res = yield
    # pytest 9.2.0 computes Node.nodeid from item._id, whereas pytest-xdist 3.8.0's
    # WorkerInteractor sets item._nodeid = f"{item.nodeid}@<group>" without updating _id.
    for item in items:
        raw = getattr(item, "_nodeid", None)
        if isinstance(raw, str) and raw != item.nodeid and hasattr(item, "_id") and hasattr(type(item._id), "parse"):
            item._id = type(item._id).parse(raw)
    return res


@cache
def _prepare_frontend_dist():
    """Check once per worker, with the freshness check and build under the same lock."""
    frontend = REPO / "frontend"
    dist = frontend / "dist"
    index = dist / "index.html"
    with (frontend / "index.html").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if index.is_file() and (dist / "version.json").is_file():
            built = index.stat().st_mtime_ns
            inputs = ("index.html", "vite.config.ts", "tsconfig.json", "package.json", "package-lock.json")
            sources = [frontend / name for name in inputs]
            sources.extend((frontend / "src").rglob("*"))
            sources.extend((frontend / "public").rglob("*"))
            assets = re.findall(r'(?:src|href)="/(assets/[^"]+)"', index.read_text())
            if (
                assets
                and all((dist / asset).is_file() for asset in assets)
                and not any(p.is_file() and p.stat().st_mtime_ns > built for p in sources)
            ):
                return
        subprocess.run(["npm", "run", "build"], cwd=frontend, check=True, timeout=240)


def pytest_runtest_setup(item):
    """Prepare the shared bundle before module reports or either static Mermaid check."""
    if item.get_closest_marker("browser") or (
        item.path.stem == "test_mermaid_diagrams"
        and item.name in {"test_d1_static_chunk_split", "test_pz_d7_bundle_split_and_zero_new_deps"}
    ):
        _prepare_frontend_dist()


TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

FAKE_AGENT = r'''#!{python}
import datetime, json, os, signal, sys, threading, time

OUT = {out!r}
CLAUDE_HOME = {claude_home!r}
HARNESS = {harness!r}
FIXED_UUID = {fixed_uuid!r}
AGENT = {agent!r}

pid = os.getpid()
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.0 (Claude Code)")
    sys.exit(0)
sty = os.environ.get("STY", "")
if "." in sty:
    key = sty.split(".", 1)[1]
elif os.environ.get("FLOTILLA_NAME"):
    key = "flotilla_" + os.environ["FLOTILLA_NAME"]
else:
    key = "pid%d" % pid
d = os.path.join(OUT, key)
os.makedirs(d, exist_ok=True)
for f in ("ctl_exit", "ctl_cd", "ctl_append", "pid"):
    try:
        os.unlink(os.path.join(d, f))
    except FileNotFoundError:
        pass


def put(name, text):
    tmp = os.path.join(d, "." + name + ".tmp")
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, os.path.join(d, name))


put("argv.json", json.dumps(args))
put("argv", "".join(a + "\n" for a in args))
put("cwd", os.getcwd())
put("env.json", json.dumps(dict(os.environ)))
if "--append-system-prompt-file" in args:
    # night A7: keep the prompt file's content as the agent saw it at start
    with open(args[args.index("--append-system-prompt-file") + 1]) as fh:
        put("append_system_prompt", fh.read())

registry = None
transcript = None
if AGENT == "claude":
    sid = args[args.index("--session-id") + 1] if "--session-id" in args else FIXED_UUID
    if "--resume" in args:
        sid = args[args.index("--resume") + 1]
    registry = os.path.join(CLAUDE_HOME, "sessions", "%d.json" % pid)
    tmp = os.path.join(CLAUDE_HOME, "sessions", ".%d.json.tmp" % pid)
    with open(tmp, "w") as fh:
        json.dump({{"pid": pid, "sessionId": sid, "status": "idle", "name": "fake-" + key}}, fh)
    os.replace(tmp, registry)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    with open(HARNESS) as fh:
        content = fh.read()
    if content.endswith("\n"):
        content = content[:-1]
    record = {{"type": "attachment", "timestamp": now, "attachment": {{"type": "instructions",
              "files": [{{"path": HARNESS, "type": "User", "content": content}}]}}}}
    with open(os.path.join(CLAUDE_HOME, "projects", "x", sid + ".jsonl"), "a") as fh:
        fh.write(json.dumps(record) + "\n")
    put("session_id", sid)
    put("loaded_ts", now)
    transcript = os.path.join(CLAUDE_HOME, "projects", "x", sid + ".jsonl")


def finish(*_):
    if registry:
        try:
            os.unlink(registry)
        except FileNotFoundError:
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
            with open(transcript, "a") as fh:
                fh.write(lines)
            os.unlink(app)
        if os.path.exists(os.path.join(d, "ctl_exit")):
            finish()
        time.sleep(0.01)


threading.Thread(target=control, daemon=True).start()
def stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def typed(line):
    """night setup: every line read from stdin goes to typed.jsonl and, for claude, to the transcript."""
    with open(os.path.join(d, "typed.jsonl"), "a") as fh:
        fh.write(json.dumps(line) + "\n")
    if transcript:
        now = stamp()
        user = {{"type": "user", "timestamp": now, "message": {{"role": "user", "content": line}}}}
        reply = {{"type": "assistant", "timestamp": now, "message": {{
            "id": "ack-%d-%s" % (pid, now), "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{{"type": "text", "text": "ack: " + line}}],
            "usage": {{"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0}}}}}}
        with open(transcript, "a") as fh:
            fh.write(json.dumps(user) + "\n" + json.dumps(reply) + "\n")
    if AGENT == "claude" and line == "/exit":
        finish()


PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
put("pid", str(pid))
try:
    pending = None  # lines of a bracketed paste (ESC[200~ ... ESC[201~) not yet ended
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        line = raw.decode(errors="replace").rstrip("\r\n")
        if pending is None and PASTE_START in line:
            pending = []
        if pending is None:
            typed(line)
            continue
        pending.append(line)
        if PASTE_END in line:
            text = "\n".join(pending).replace(PASTE_START, "").replace(PASTE_END, "")
            pending = None
            typed(text)
except Exception:
    pass
finish()
'''


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


PORT_BASE, PORT_BLOCK, PORT_BLOCKS = 20000, 100, 400  # ports 20000-59999 in 400 blocks of 100
_port_block: tuple[int, object] | None = None  # (first port, the open lock file that holds the block)
_next_port = 0


def _claim_port_block(worker: int) -> int:
    """The first port of a block of PORT_BLOCK ports that this process holds alone among every test run on this host:
    an flock on <tmp>/flotilla-test-ports/<block>.lock, held until the process ends. Worker gwN tries block N first,
    then the next ones, so two suites run at once (another checkout, another agent) never share a block."""
    global _port_block
    if _port_block is None:
        d = Path(tempfile.gettempdir()) / "flotilla-test-ports"
        d.mkdir(exist_ok=True)
        for i in range(PORT_BLOCKS):
            block = (worker + i) % PORT_BLOCKS
            fh = open(d / f"{block}.lock", "a")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                continue
            _port_block = (PORT_BASE + block * PORT_BLOCK, fh)
            break
        else:
            raise RuntimeError(f"every test port block in {d} is held by another process")
    return _port_block[0]


def free_port() -> int:
    """A free TCP port. Under pytest-xdist each worker takes ports from a block of 100 that it holds alone, also
    against other test runs on the host (see _claim_port_block); outside xdist the OS picks. start_server also retries
    on "address in use"."""
    global _next_port
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    if worker.startswith("gw") and worker[2:].isdigit():
        base = _claim_port_block(int(worker[2:]))
        for _ in range(PORT_BLOCK):
            port = base + _next_port % PORT_BLOCK
            _next_port += 1
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return port
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _process_start(pid: int) -> int | None:
    """Read /proc/<pid>/stat start ticks for a live non-zombie process, or None."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] in ("Z", "X"):
            return None
        return int(fields[22 - 3])
    except (OSError, IndexError, ValueError):
        return None


def _read_pid_file(path: Path) -> tuple[int, int | None] | None:
    """Parse a JSON or plain-integer PID file, returning (pid, start) or None."""
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        start = data.get("start")
        if type(pid) is not int or pid <= 0:
            return None
        if start is not None and type(start) is not int:
            return None
        return pid, start
    try:
        pid = int(raw)
    except ValueError:
        return None
    return (pid, None) if pid > 0 else None


def _socket_peer_pid(path: Path) -> int | None:
    """Return the peer PID listening on a Unix domain socket via SO_PEERCRED, or None."""
    if not path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(path))
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, uid, _ = struct.unpack("3i", creds)
            if pid > 0 and uid == os.getuid() and _process_start(pid) is not None:
                return pid
    except OSError:
        return None
    return None


def _ancestor_pids() -> set[int]:
    """Return this process's PID and all of its ancestor PIDs up to PID 1."""
    seen: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            pid = int(fields[4 - 3])
        except (OSError, IndexError, ValueError):
            break
    seen.add(1)
    return seen


def _kill_verified_tree(pid: int, expected_start: int | None = None) -> None:
    """SIGKILL pid and its descendants only when their start ticks still match."""
    actual = _process_start(pid)
    if actual is None:
        return
    if expected_start is not None and actual != expected_start:
        return
    doomed = [(pid, actual)]
    for child in descendants(pid):
        cstart = _process_start(child)
        if cstart is not None:
            doomed.append((child, cstart))
    for target, tstart in doomed:
        if _process_start(target) != tstart:
            continue
        try:
            os.kill(target, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


LAUNCH_GATE = Path(__file__).resolve().parent / "launch_gate"


def descendants(pid: int) -> list[int]:
    """Return the pids of all descendants of this exact pid, from /proc/<pid>/task/*/children."""
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        for task in Path(f"/proc/{p}/task").glob("*"):
            try:
                kids = [int(k) for k in (task / "children").read_text().split()]
            except OSError:
                continue
            found.extend(kids)
            todo.extend(kids)
    return found


def socket_inodes(pid: int) -> set[str]:
    """Return the socket inodes open in this exact pid and its descendants (/proc/<pid>/fd -> socket:[inode])."""
    inodes = set()
    for p in [pid, *descendants(pid)]:
        try:
            fds = os.listdir(f"/proc/{p}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{p}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes.add(target[len("socket:["):-1])
    return inodes


def listening_addresses(port: int, pid: int) -> list[str]:
    """Return hex addresses from /proc/net/tcp{,6} that pid or a descendant listens on at port."""
    own = socket_inodes(pid)
    found = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            parts = line.split()
            addr, p = parts[1].split(":")
            if int(p, 16) == port and parts[3] == "0A" and parts[9] in own:
                found.append(addr)
    return found


def wait_for(predicate, timeout=5.0, interval=0.05):
    """Poll predicate until it returns a truthy value or the timeout passes; return the last value."""
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= end:
            return value
        time.sleep(interval)


_FIRST_ON_PATH: dict[tuple[str, str], bool] = {}


@pytest.fixture(scope="session")
def sdk_preloader(tmp_path_factory):
    """Keep immutable imports warm without inheriting the pytest worker's state."""
    env = dict(TIMING_ENV, HOME=str(tmp_path_factory.mktemp("preload")), PATH=os.defpath,
               PYTHONPATH=f"{LAUNCH_GATE}:{REPO}", PYTHON_COLORS="0")
    server = WarmServe(REPO, env)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def _warm_serve(flotilla, sdk_preloader):
    """Share imports for request tests using flotilla directly or through ctl."""
    flotilla.warm_serve = sdk_preloader


warm_serve = pytest.mark.usefixtures("_warm_serve")


@cache
def _default_password_hash():
    """Reuse only the immutable default test password hash, never a password file."""
    from flotilla.safety.auth import hash_password

    return hash_password("pw")


class Flotilla:
    """One test's flotilla: temp folders, fake agents on PATH, a flotilla serve, and cleanup."""

    def __init__(self):
        self.base = Path(tempfile.mkdtemp(prefix="hd")).resolve()
        self.token = secrets.token_hex(3)
        self.counter = 0
        self.home = self.base / "h"
        self.home.mkdir()
        self.claude_home = self.base / "ch"
        (self.claude_home / "sessions").mkdir(parents=True)
        (self.claude_home / "projects" / "x").mkdir(parents=True)
        self.harness = self.base / "harness.md"
        self.harness.write_text("rules v1\n")
        self.port = free_port()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.out = self.base / "out"
        self.out.mkdir()
        self.user_home = self.base / "uhome"
        self.user_home.mkdir()
        (self.base / "tmp").mkdir()
        self.dist = self.base / "dist"
        (self.dist / "assets").mkdir(parents=True)
        self.index_html = f"<!doctype html><html><head><title>flotilla</title></head><body><div id=\"root\"></div><!-- stub {self.token} --><script type=\"module\" src=\"/assets/app.js\"></script></body></html>\n"
        (self.dist / "index.html").write_text(self.index_html)
        self.app_js = f"console.log('flotilla stub {self.token}');\n"
        (self.dist / "assets" / "app.js").write_text(self.app_js)
        for agent in ("claude",):
            script = self.bin / agent
            script.write_text(FAKE_AGENT.format(
                python=sys.executable, out=str(self.out), claude_home=str(self.claude_home),
                harness=str(self.harness), fixed_uuid=FIXED_UUID, agent=agent))
            script.chmod(0o755)
        self.install_sdk()
        self.server = None
        self.warm_serve = None
        self.server_log = self.base / "serve.log"
        self.started_pids: list[int] = []
        self.procs: list[subprocess.Popen] = []

    def install_sdk(self):
        """Make bin/claude the stream-json SDK fake (tests/sdk_fake.py), keeping the current bin/claude as the screen
        fake it hands over to. Sessions are SDK sessions (round 4 D9, flotilla-sdk-only)."""
        os.replace(self.bin / "claude", self.bin / "claude-screen")
        script = self.bin / "claude"
        script.write_text(FAKE_SDK.format(python=sys.executable, out=str(self.out), claude_home=str(self.claude_home),
                                          harness=str(self.harness), screen_fake=str(self.bin / "claude-screen")))
        script.chmod(0o755)

    # ---- SDK sessions: the fake's files (tests/sdk_fake.py)
    def sdk_sid(self, screen) -> str | None:
        """The session id of the last SDK fake started in this screen, or None."""
        p = self.out / "sdk-screen" / screen
        return (p.read_text().strip() or None) if p.exists() else None

    def sdk_dir(self, sid) -> Path:
        return self.out / "sdk" / sid

    def sdk_op(self, sid, op, wait=True, timeout=20.0):
        """Drop a ctl file for the SDK fake of sid; return its result (or None when not waiting)."""
        self.counter += 1
        name = f"{time.time_ns():020d}-{self.counter:04d}.json"
        d = self.sdk_dir(sid)
        tmp = d / "ctl" / f".{name}"
        tmp.write_text(json.dumps(op))
        os.replace(tmp, d / "ctl" / name)
        if not wait:
            return None
        res = d / "results" / name
        assert wait_for(res.exists, timeout, 0.02), f"the SDK fake did not finish {op.get('op')}"
        return json.loads(res.read_text())

    def sdk_inbox(self, sid) -> list:
        p = self.sdk_dir(sid) / "inbox.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    @staticmethod
    def as_text(content) -> str:
        if isinstance(content, str):
            return content
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")

    # ---- paths and names
    @property
    def state(self) -> Path:
        return self.home / "state"

    @property
    def events_path(self) -> Path:
        return self.state / "events.jsonl"

    @property
    def sock(self) -> Path:
        return self.state / "flotilla.sock"

    def name(self) -> str:
        self.counter += 1
        return f"t{self.token}{self.counter}"

    def tmp(self, *parts) -> Path:
        return self.base.joinpath("tmp", *parts)

    # ---- environments
    def env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLOTILLA_") and k not in ("STY", "WINDOW")}
        env.update(
            HOME=str(self.user_home),
            FLOTILLA_HOME=str(self.home),
            FLOTILLA_CLAUDE_HOME=str(self.claude_home),
            FLOTILLA_HARNESS=str(self.harness),
            FLOTILLA_PORT=str(self.port),
            PATH=f"{self.bin}:{os.environ.get('PATH', '')}",
            PYTHONPATH=f"{LAUNCH_GATE}:{REPO}",
            PYTHON_COLORS="0",
            FLOTILLA_TEST_OWNER_PID=str(os.getpid()),
            FLOTILLA_TEST_OWNER_START=str(_process_start(os.getpid()) or ""),
            FLOTILLA_FRONTEND_DIST=str(self.dist),
            # no test runs the real docker: a path that does not exist, so the sampler's `docker ps` fails at once; a
            # test that needs a docker sets FLOTILLA_DOCKER itself (its extra env overrides this default)
            FLOTILLA_DOCKER="/nonexistent/docker",
            FLOTILLA_LOGINCTL="/nonexistent/loginctl",
            FLOTILLA_SYSTEMD_RUN="/nonexistent/systemd-run",
            # no test runs a host-installed codebase-memory-mcp unless it explicitly overrides this
            FLOTILLA_CODEBASE_MEMORY_BIN="/nonexistent/codebase-memory-mcp",
        )
        env.update(TIMING_ENV)
        for k in [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
            del env[k]
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def _agent_is_first(self, agent: str) -> bool:
        """Check that PATH=<bin>:<system PATH> finds bin/<agent> first; cached per worker."""
        if not (self.bin / agent).is_file():
            return False
        sys_path = os.environ.get("PATH", "")
        key = (agent, sys_path)
        if key not in _FIRST_ON_PATH:
            found = shutil.which(agent, path=self.env()["PATH"])
            _FIRST_ON_PATH[key] = found is not None and Path(found).resolve() == (self.bin / agent).resolve()
        return _FIRST_ON_PATH[key]

    def fakes_are_first(self) -> bool:
        """Check that this env finds the fake agents first, never the real ones."""
        return all(self._agent_is_first(agent) for agent in ("claude",))

    # ---- the CLI
    def cli(self, *args, env=None, stdin=subprocess.DEVNULL, timeout=30) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "flotilla", *args], env=env or self.env(), cwd=str(REPO),
                              stdin=stdin, capture_output=True, text=True, timeout=timeout)

    def cli_pty(self, args, entries, timeout=20):
        """Run the CLI in a pty, typing each entry after a prompt; return (exit code, output)."""
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(str(REPO))
                os.execve(sys.executable, [sys.executable, "-m", "flotilla", *args], self.env())
            finally:
                os._exit(127)
        output = b""
        pending = list(entries)
        last_data = time.monotonic()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                output += data
                last_data = time.monotonic()
            elif pending and output and time.monotonic() - last_data > 0.4:
                try:
                    os.write(fd, pending.pop(0).encode() + b"\n")
                except OSError:
                    break
                last_data = time.monotonic()
        else:
            os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
        os.close(fd)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace").replace("\r", "")

    # ---- password and server
    def set_password(self, password="pw"):
        from flotilla.safety.auth import hash_password

        self.state.mkdir(mode=0o700, exist_ok=True)
        self.state.chmod(0o700)
        p = self.state / "passwd"
        p.write_text((_default_password_hash() if password == "pw" else hash_password(password)) + "\n")
        p.chmod(0o600)

    def start_server(self, password=True, **extra_env):
        """Start flotilla serve (then set the password "pw" if asked) and fail the test if it does not come up; when it
        exits because its port is taken (errno 98), retry on a new port, up to 3 times."""
        for _ in range(3):
            size = self.server_log.stat().st_size if self.server_log.exists() else 0
            if self._start_server(password, size, **extra_env):
                return
            self.port = free_port()
        tail = self.server_log.read_text(errors="replace")[-1500:]
        pytest.fail(f"flotilla serve did not get a free port in 3 tries:\n{tail}")

    def _start_server(self, password, log_size, **extra_env):
        serve_env = self.env(**extra_env)
        if "PYTHONPATH" not in extra_env:
            serve_env["FLOTILLA_TEST_LAUNCH_GATE_DIR"] = str(self.out)
        if self.warm_serve is not None and extra_env.keys() <= {
            "FLOTILLA_TELEGRAM_API", "FLOTILLA_TELEGRAM_TOKEN", "FLOTILLA_TELEGRAM_CHAT_ID",
        }:
            self.server = self.warm_serve.start(serve_env, self.server_log)
        else:
            with open(self.server_log, "ab") as log:
                self.server = subprocess.Popen([sys.executable, "-m", "flotilla", "serve"], env=serve_env,
                                               cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                               start_new_session=True)
        up = wait_for(lambda: self.server.poll() is not None or (self.sock.exists() and self._port_open(extra_env.get("FLOTILLA_BIND", "127.0.0.1"))),
                      timeout=30, interval=0.02)
        if self.server.poll() is not None or not up:
            new_log = self.server_log.read_bytes()[log_size:].decode(errors="replace")
            if self.server.poll() is not None and ("Errno 98" in new_log or "address already in use" in new_log):
                self.server = None
                return False
            tail = self.server_log.read_text(errors="replace")[-1500:]
            pytest.fail(f"flotilla serve is not running (exit {self.server.poll()}):\n{tail}")
        if password:
            self.set_password()
        return True

    def _port_open(self, host="127.0.0.1") -> bool:
        try:
            with socket.create_connection((host, self.port), timeout=0.5):
                return True
        except OSError:
            return False

    def stop_server(self) -> int | None:
        if self.server is None:
            return None
        if self.server.poll() is None:
            self.server.send_signal(signal.SIGTERM)
            try:
                self.server.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.server.pid, signal.SIGKILL)
                self.server.wait(5)
        rc = self.server.returncode
        self.server = None
        return rc

    # ---- HTTP
    def http(self, path, user="flotilla", password="pw", auth=True):
        """Return (status, headers, body bytes) for GET path."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def request(self, method, path, body=None, headers=None, user="flotilla", password="pw", auth=True):
        """Return (status, headers, body bytes) for any request; body is bytes or a JSON-able object."""
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body, method=method)
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def post_json(self, path, body, origin="same", **kw):
        """POST a JSON body with Content-Type application/json and an Origin header (same origin by default, None for none)."""
        headers = {"Content-Type": "application/json"}
        if origin == "same":
            headers["Origin"] = self.origin
        elif origin is not None:
            headers["Origin"] = origin
        return self.request("POST", path, body, headers, **kw)

    def get_json(self, path):
        status, _, body = self.http(path)
        assert status == 200, f"GET {path} answered {status}: {body[:300]!r}"
        return json.loads(body)

    def board(self) -> dict:
        status, _, body = self.http("/api/board")
        assert status == 200, f"GET /api/board answered {status}: {body[:300]!r}"
        return json.loads(body)

    def wait_board(self, predicate, timeout=20.0) -> dict:
        """Poll the board every 0.03 s for at most timeout s until predicate(board) holds; return the last board."""
        last = {}
        end = time.monotonic() + timeout
        while True:
            last = self.board()
            if predicate(last) or time.monotonic() >= end:
                return last
            time.sleep(0.03)

    def wait_session(self, name, expected: dict, timeout=20.0) -> dict:
        """Wait until sessions[name] holds every key/value of expected; return that session (or what was there)."""
        def ok(b):
            s = b.get("sessions", {}).get(name)
            return s is not None and all(s.get(k) == v for k, v in expected.items())
        b = self.wait_board(ok, timeout)
        return b.get("sessions", {}).get(name)

    @property
    def db_path(self) -> Path:
        return self.state / "flotilla.db"

    # ---- the log
    def export(self) -> str:
        """Read every logged event as JSONL, in seq order, directly from the test database."""
        if not self.db_path.exists():
            return ""
        import sqlite3

        connection = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = connection.execute("SELECT event FROM events ORDER BY seq").fetchall()
        finally:
            connection.close()
        return "".join(f"{text}\n" for (text,) in rows)

    def events(self) -> list[dict]:
        """The logged events, read from the test's state/flotilla.db."""
        return [json.loads(line) for line in self.export().splitlines() if line.strip()]

    def session_news(self) -> list[dict]:
        return [e for e in self.events() if e.get("type") == "session_new"]

    # ---- fakes
    def fake(self, screen) -> Path:
        return self.out / screen

    def wait_fake(self, screen, timeout=30.0, not_pid=None) -> dict:
        """Wait for the fake agent in this screen to start; return its argv, cwd, env and pid (for an SDK session also
        session_id, loaded_ts and sdk=True)."""
        d = self.fake(screen)

        def sdk_ready():
            sid = self.sdk_sid(screen)
            p = self.sdk_dir(sid) / "pid" if sid else None
            if not p or not p.exists():
                return False
            pid = int(p.read_text())
            return pid != not_pid and (sid, pid)

        def any_ready():
            if sdk_ready():
                return True
            p = d / "pid"
            return p.exists() and int(p.read_text()) != not_pid
        wait_for(any_ready, timeout, 0.02)
        got = sdk_ready()
        if got:
            sid, pid = got
            sd = self.sdk_dir(sid)
            self.started_pids.append(pid)
            loaded = None
            for rec in [json.loads(x) for x in self.transcript(sid).read_text().splitlines() if x.strip()] \
                    if self.transcript(sid).exists() else []:
                if rec.get("type") == "attachment" and (rec.get("attachment") or {}).get("type") == "instructions":
                    loaded = rec.get("timestamp")
                    break
            return {"pid": pid, "argv": json.loads((sd / "argv.json").read_text()), "cwd": (sd / "cwd").read_text(),
                    "env": json.loads((sd / "env.json").read_text()), "session_id": sid, "loaded_ts": loaded,
                    "sdk": True}

        def ready():
            p = d / "pid"
            if not p.exists():
                return False
            pid = int(p.read_text())
            return pid != not_pid and pid
        pid = wait_for(ready, timeout, 0.02)
        assert pid, f"the fake agent in screen {screen} did not start"
        self.started_pids.append(pid)
        info = {"pid": pid, "argv": json.loads((d / "argv.json").read_text()),
                "cwd": (d / "cwd").read_text(), "env": json.loads((d / "env.json").read_text())}
        if (d / "session_id").exists():
            info["session_id"] = (d / "session_id").read_text()
            # a resumed interactive fake records no harness load until its first line, so it may have no loaded_ts yet
            info["loaded_ts"] = (d / "loaded_ts").read_text() if (d / "loaded_ts").exists() else None
        return info

    def fake_exit(self, screen):
        sid = self.sdk_sid(screen)
        if sid:
            self.sdk_op(sid, {"op": "exit"}, wait=False)
            return
        (self.fake(screen) / "ctl_exit").write_text("1")

    def fake_append(self, screen, records):
        """Have the fake claude in this screen append these records (dicts) to its transcript; wait until done."""
        sid = self.sdk_sid(screen)
        if sid:
            self.sdk_op(sid, {"op": "append", "records": records})
            return
        d = self.fake(screen)
        assert wait_for(lambda: not (d / "ctl_append").exists(), 5, 0.02), "the fake did not take the last append"
        tmp = d / ".ctl_append.tmp"
        tmp.write_text("".join(json.dumps(r) + "\n" for r in records))
        os.replace(tmp, d / "ctl_append")
        assert wait_for(lambda: not (d / "ctl_append").exists(), 5, 0.02), "the fake did not append"

    def typed(self, screen) -> list[str]:
        """The lines the fake agent in this screen has read from its stdin, in order; for an SDK session the texts of
        the user messages it got through the SDK."""
        sid = self.sdk_sid(screen)
        if sid:
            return [self.as_text(m) for m in self.sdk_inbox(sid)]
        p = self.fake(screen) / "typed.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def wait_typed(self, screen, count, timeout=5.0) -> list[str]:
        """Wait until the fake in this screen has read at least count lines; return all of them."""
        wait_for(lambda: len(self.typed(screen)) >= count, timeout, 0.02)
        return self.typed(screen)

    def system_prompt(self, screen) -> str | None:
        """The content of the --append-system-prompt-file the fake claude in this screen was started with."""
        p = self.fake(screen) / "append_system_prompt"
        return p.read_text() if p.exists() else None

    def transcript(self, session_id) -> Path:
        return self.claude_home / "projects" / "x" / f"{session_id}.jsonl"

    def registry(self, pid) -> dict:
        return json.loads((self.claude_home / "sessions" / f"{pid}.json").read_text())

    def live_runners(self) -> dict[str, int]:
        """Return {session_id: runner_pid} for every live detached runner in state/run/."""
        run_dir = self.state / "run"
        if not run_dir.is_dir():
            return {}
        found: dict[str, int] = {}
        for pid_file in sorted(run_dir.glob("*.pid")):
            sid = pid_file.stem
            parsed = _read_pid_file(pid_file)
            if parsed is None:
                continue
            pid, recorded_start = parsed
            actual_start = _process_start(pid)
            if actual_start is None:
                continue
            if recorded_start is not None and actual_start != recorded_start:
                continue
            found[sid] = pid
        for sock_file in sorted(run_dir.glob("*.sock")):
            sid = sock_file.stem
            if sid in found:
                continue
            peer_pid = _socket_peer_pid(sock_file)
            if peer_pid is not None:
                found[sid] = peer_pid
        return found

    def _resolve_sid(self, name_or_sid: str) -> str | None:
        """Resolve a session name, 'flotilla_<name>', or conversation session_id to its current session_id."""
        run_dir = self.state / "run"
        if (
            name_or_sid in self.live_runners()
            or (run_dir / f"{name_or_sid}.pid").exists()
            or (run_dir / f"{name_or_sid}.sock").exists()
        ):
            return name_or_sid
        name = name_or_sid.removeprefix("flotilla_")
        # Replay session_id mappings from the event log (handles renames & conversation switches)
        sid_by_name: dict[str, str | None] = {}
        for event in self.events():
            etype = event.get("type")
            if etype == "session_new":
                sid_by_name[event["name"]] = event.get("session_id")
            elif etype == "session_rename":
                old_name, new_name = event.get("old"), event.get("new")
                if old_name in sid_by_name and new_name:
                    sid_by_name[new_name] = sid_by_name.pop(old_name)
            elif etype == "session_conversation":
                sname = event.get("name")
                if sname in sid_by_name:
                    sid_by_name[sname] = event.get("session_id")
            elif etype == "session_state":
                sname = event.get("name")
                if sname in sid_by_name and event.get("session_id"):
                    sid_by_name[sname] = event.get("session_id")
            elif etype == "session_forget":
                sid_by_name.pop(event.get("name"), None)
        if sid_by_name.get(name):
            return sid_by_name[name]
        return self.sdk_sid(f"flotilla_{name}") or self.sdk_sid(name_or_sid)

    def runner_pid(self, name_or_sid: str) -> int | None:
        """Return the live runner PID for a session name or session_id, or None."""
        sid = self._resolve_sid(name_or_sid)
        if not sid:
            return None
        return self.live_runners().get(sid)

    def kill_runner(self, name_or_sid: str, timeout: float = 10.0) -> bool:
        """Force-kill a session's detached runner and its descendants (simulating a crash), waiting until gone."""
        sid = self._resolve_sid(name_or_sid)
        if not sid:
            return False
        pid = self.live_runners().get(sid)
        if pid is None:
            return False
        start_ticks = _process_start(pid)
        _kill_verified_tree(pid, start_ticks)
        wait_for(lambda: sid not in self.live_runners() and _process_start(pid) is None, timeout, 0.02)
        return True

    def popen(self, *args, **kw) -> subprocess.Popen:
        p = subprocess.Popen(*args, **kw)
        self.procs.append(p)
        return p

    # ---- cleanup
    def cleanup(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        try:
            self.stop_server()
        except Exception:
            pass
        if self.warm_serve is not None:
            try:
                if self.warm_serve.poll() is None:
                    self.warm_serve.send_signal(signal.SIGKILL)
                    self.warm_serve.wait(5)
            except Exception:
                pass
        ancestors = _ancestor_pids()
        # 1. Detached serve from state/serve.pid
        serve_pid_file = self.state / "serve.pid"
        parsed_serve = _read_pid_file(serve_pid_file)
        if parsed_serve is not None:
            spid, sstart = parsed_serve
            if spid not in ancestors:
                try:
                    env_bytes = Path(f"/proc/{spid}/environ").read_bytes()
                    if f"FLOTILLA_HOME={self.home}".encode() in env_bytes:
                        _kill_verified_tree(spid, sstart)
                except OSError:
                    pass
        # 2. All detached runners in state/run/*.pid and any .sock peers
        run_dir = self.state / "run"
        if run_dir.is_dir():
            for pid_file in list(run_dir.glob("*.pid")):
                parsed = _read_pid_file(pid_file)
                if parsed is not None:
                    rpid, rstart = parsed
                    if rpid not in ancestors:
                        _kill_verified_tree(rpid, rstart)
            for sock_file in list(run_dir.glob("*.sock")):
                ppid = _socket_peer_pid(sock_file)
                if ppid is not None and ppid not in ancestors:
                    _kill_verified_tree(ppid)
        # 3. Any remaining processes of this uid carrying FLOTILLA_HOME=<self.home>
        marker = f"FLOTILLA_HOME={self.home}".encode()
        my_uid = os.getuid()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in ancestors:
                continue
            try:
                if entry.stat().st_uid != my_uid:
                    continue
                raw_env = (entry / "environ").read_bytes()
            except OSError:
                continue
            if marker in raw_env.split(b"\0"):
                _kill_verified_tree(pid)
        shutil.rmtree(self.base, ignore_errors=True)



needs_screen = pytest.mark.skipif(False, reason="")


@pytest.fixture(scope="module")
def _vite_seed(tmp_path_factory):
    """Keep the first completed optimizer output per worker and harness configuration."""
    return tmp_path_factory.mktemp("vite-seed") / "deps"


@pytest.fixture
def vite_cache(tmp_path, _vite_seed):
    """Give each server a private cache at the same depth for Vite's relative paths."""
    cache = tmp_path / "vite"
    deps = cache / "deps"
    if _vite_seed.exists():
        shutil.copytree(_vite_seed, deps)
    yield cache
    if not _vite_seed.exists() and (deps / "_metadata.json").is_file():
        deps.rename(_vite_seed)


@pytest.fixture(autouse=True)
def isolate_local_env(monkeypatch):
    """Disable <repo>/local/flotilla.env overlay in tests unless a test explicitly clears it."""
    monkeypatch.setenv("FLOTILLA_NO_LOCAL_ENV", "1")

@pytest.fixture
def flotilla(monkeypatch):
    monkeypatch.setenv("PATH", _test_path())
    h = Flotilla()
    if not h.fakes_are_first():
        h.cleanup()
        pytest.skip("the test env does not find the fake claude first")
    try:
        yield h
    finally:
        h.cleanup()
