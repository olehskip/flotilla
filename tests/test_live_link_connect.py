"""specs/live-link-race.md D16-D18 (RunnerLink connects quickly and wake() ends both waits), D20-D21 (the runner holds
its startup prompt until its first subscriber), D4 with the link's error recovery, and D23 (the docs). In-process: a
Server on a temp home, a mock runner socket, and a Runner with a stub driver."""

import asyncio
import inspect
import json
import shutil
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from conftest import REPO
from flotilla import sdk as sdk_mod
from flotilla.coordination import sends
from flotilla.drivers.base import Driver, SessionConfig
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink
from flotilla.server import Config, Server
from test_starred import add_session

TS = "2026-11-25T10:00:00.000Z"


_short_homes: list[Path] = []


@pytest.fixture(autouse=True)
def remove_short_homes():
    """A unix socket path is limited to about 100 bytes, so the homes of these tests live in short temp folders."""
    yield
    while _short_homes:
        shutil.rmtree(_short_homes.pop(), ignore_errors=True)


def make_config(tmp_path: Path) -> Config:
    home = Path(tempfile.mkdtemp(prefix="ll-", dir="/tmp"))
    _short_homes.append(home)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    cfg = Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist)
    (cfg.state / "run").mkdir(parents=True, exist_ok=True)
    return cfg


def socket_of(cfg: Config, sid: str) -> Path:
    return cfg.state / "run" / f"{sid}.sock"


async def until(predicate, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


def subscribe_reply() -> dict:
    return {
        "type": "reply", "op": "subscribe", "ok": True, "busy": False, "phase": "idle", "questions": [],
        "rate_limits": [], "background_tasks": [], "last_error": None,
    }


class MockRunner:
    """A runner socket: answers subscribe with the reply a runner gives once its driver has started. With close_first,
    the first subscription is closed after its reply; later connections stay open."""

    def __init__(self, path: Path, close_first: bool = False, poison_first: bool = False):
        self.path = path
        self.close_first = close_first
        self.poison_first = poison_first
        self.accepts = 0
        self.ops: list[dict] = []
        self.server = None

    async def start(self):
        self.server = await asyncio.start_unix_server(self.handle, path=str(self.path))

    async def handle(self, reader, writer):
        self.accepts += 1
        first = self.accepts == 1
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line)
                if req.get("op") == "subscribe":
                    writer.write((json.dumps(subscribe_reply()) + "\n").encode())
                    await writer.drain()
                    if self.poison_first and first:
                        # a status line with no "phase": the link's handling of it raises KeyError
                        writer.write((json.dumps({"type": "status", "busy": False}) + "\n").encode())
                        await writer.drain()
                    if self.close_first and first:
                        await asyncio.sleep(0.05)
                        break
                else:
                    self.ops.append(req)
                    reply = {"type": "reply", "op": req.get("op"), "ok": True, "context": None}
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
        except (ConnectionError, ValueError):
            pass
        finally:
            writer.close()

    def close(self):
        if self.server is not None:
            self.server.close()
        self.path.unlink(missing_ok=True)


def count_connects(monkeypatch) -> list[float]:
    """Wrap asyncio.open_unix_connection: each connect attempt by a RunnerLink appends its monotonic time."""
    attempts: list[float] = []
    real = asyncio.open_unix_connection

    async def counting(*args, **kwargs):
        attempts.append(time.monotonic())
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "open_unix_connection", counting)
    return attempts


# ---- D16: a link for a socket that does not exist yet connects within the fast retry


def test_d16_link_connects_soon_after_its_socket_appears(tmp_path, monkeypatch):
    """D16: a RunnerLink made before its socket exists retries every 0.1 s in its first 10 s: connected within 0.4 s
    of the socket appearing, and at most 7 connect attempts from its creation to then."""
    server = Server(make_config(tmp_path))
    sid = str(uuid.uuid4())
    path = socket_of(server.config, sid)
    attempts = count_connects(monkeypatch)

    async def scenario():
        link = RunnerLink(server, sid)
        mock = MockRunner(path)
        try:
            await asyncio.sleep(0.5)
            await mock.start()
            appeared = time.monotonic()
            assert await until(lambda: link.connected, 3.0), "the link never connected to the new socket"
            connected_at = time.monotonic()
            made = [t for t in attempts if t <= connected_at]
            return appeared, connected_at, len(made)
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            mock.close()

    appeared, connected_at, made = asyncio.run(scenario())
    assert connected_at - appeared <= 0.4, connected_at - appeared
    assert made <= 7, made


# ---- D17: after the fast window the retries go back to the slow interval


def test_d17_retries_go_slow_after_the_fast_window(tmp_path, monkeypatch):
    """D17: past LINK_FAST_WINDOW_SECONDS with no socket ever, the link makes 1 or 2 attempts between 1.0 s and 3.0 s
    after its creation (the slow LINK_RETRY_SECONDS interval, not the fast one)."""
    monkeypatch.setattr(sdk_mod, "LINK_FAST_WINDOW_SECONDS", 0.3, raising=False)
    server = Server(make_config(tmp_path))
    sid = str(uuid.uuid4())
    attempts = count_connects(monkeypatch)
    created: list[float] = []

    async def scenario():
        link = RunnerLink(server, sid)
        created.append(time.monotonic())
        try:
            await asyncio.sleep(3.2)
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)

    asyncio.run(scenario())
    relative = [t - created[0] for t in attempts]
    between = [t for t in relative if 1.0 <= t <= 3.0]
    assert 1 <= len(between) <= 2, relative


# ---- D18: wake() ends both waits


def test_d18_wake_brings_one_attempt_after_the_fast_window_without_a_socket(tmp_path, monkeypatch):
    """D18: after the fast window, with no socket, wake() brings one connect attempt within 0.1 s."""
    monkeypatch.setattr(sdk_mod, "LINK_FAST_WINDOW_SECONDS", 0.3, raising=False)
    server = Server(make_config(tmp_path))
    sid = str(uuid.uuid4())
    attempts = count_connects(monkeypatch)

    async def scenario():
        link = RunnerLink(server, sid)
        try:
            await asyncio.sleep(0.6)
            before = len(attempts)
            woke = time.monotonic()
            link.wake()
            await asyncio.sleep(0.1)
            return [t for t in attempts[before:] if woke <= t <= woke + 0.1]
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)

    within = asyncio.run(scenario())
    assert len(within) == 1, within


def test_d18_wake_reconnects_after_a_disconnect_within_0_3_s(tmp_path, monkeypatch):
    """D18: after the runner closes the subscription and stays up, wake() brings a reconnect and connected is true
    within 0.3 s, not after LINK_RETRY_SECONDS."""
    server = Server(make_config(tmp_path))
    sid = str(uuid.uuid4())
    mock = MockRunner(socket_of(server.config, sid), close_first=True)

    async def scenario():
        await mock.start()
        link = RunnerLink(server, sid)
        try:
            assert await until(lambda: link.connected, 3.0), "the first subscription never connected"
            assert await until(lambda: not link.connected, 2.0), "the runner's close was not seen"
            link.wake()
            started = time.monotonic()
            ok = await until(lambda: link.connected, 0.3)
            return ok, time.monotonic() - started
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            mock.close()

    ok, elapsed = asyncio.run(scenario())
    assert ok, elapsed


# ---- D4 and D18: a runner line that fails to handle does not end the link


def test_d4_d18_error_in_a_runner_line_reconnects_and_held_send_goes_once(tmp_path):
    """D4 and D18: a line the link cannot handle (a status line with no "phase") is logged and the link reconnects
    while the runner stays up, so connected is true again within 5 s; a send held while unlinked then goes to the
    runner once (D4), with no second copy."""
    server = Server(make_config(tmp_path))
    board_id, claude_sid = add_session(server, tmp_path, "S")
    mock = MockRunner(socket_of(server.config, claude_sid), poison_first=True)
    send_id = sends.queue_send(server, board_id, "first")

    async def scenario():
        await mock.start()
        link = RunnerLink(server, claude_sid)
        server.runners[claude_sid] = link
        try:
            assert await until(lambda: mock.accepts >= 2 and link.connected, 5.0), (mock.accepts, link.connected)
            for _ in range(50):
                await sends.deliver(server)
                if any(r.get("op") == "send" for r in mock.ops):
                    break
                await asyncio.sleep(0.1)
            await sends.deliver(server)
            await asyncio.sleep(0.5)
            return [r.get("id") for r in mock.ops if r.get("op") == "send"], link.task.done()
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            mock.close()

    got, task_done = asyncio.run(scenario())
    assert got == [send_id], got
    assert not task_done


# ---- D20 and D21: the runner holds its startup prompt until a subscriber


def _noop(self, *args, **kwargs):
    return None


async def _noop_async(self, *args, **kwargs):
    return None


def stub_driver(calls: list):
    """A Driver whose start and send are recorded; every other abstract method does nothing."""

    async def start(self, config):
        calls.append(("start", config.resume))

    async def send(self, text, images):
        calls.append(("send", text))
        self.emit({"type": "message", "message": {"kind": "assistant", "text": f"reply to {text}", "ts": TS,
                                                   "agent": None}})

    namespace = {"name": "stub", "start": start, "send": send}
    for name in Driver.__abstractmethods__:
        if name not in namespace:
            namespace[name] = _noop_async if inspect.iscoroutinefunction(getattr(Driver, name)) else _noop
    return type("StubDriver", (Driver,), namespace)


def make_runner(tmp_path: Path, calls: list):
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())
    session = SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=tmp_path / "serve.sock",
                            flotilla_id=uuid.uuid4().hex)
    return Runner(cfg, stub_driver(calls), session)


async def read_lines_until(reader, predicate, timeout: float) -> list[dict]:
    seen: list[dict] = []
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        raw = await asyncio.wait_for(reader.readline(), max(0.1, end - time.monotonic()))
        if not raw:
            break
        line = json.loads(raw)
        seen.append(line)
        if predicate(line):
            break
    return seen


def sends_of(calls: list) -> list:
    return [c for c in calls if c[0] == "send"]


def test_d20_startup_prompt_waits_for_the_first_subscriber(tmp_path):
    """D20: a runner started with prompt "hi" does not send it to the driver until a client subscribes; the
    subscriber gets the prompt's events; a send from a second client reaches the driver after the prompt."""
    calls: list = []
    runner = make_runner(tmp_path, calls)

    async def scenario():
        task = asyncio.create_task(runner.run("hi"))
        try:
            assert await until(runner.ready.is_set, 5.0), "the runner never became ready"
            await asyncio.sleep(0.5)
            assert sends_of(calls) == [], "the prompt went to the driver with no subscriber"

            r1, w1 = await asyncio.open_unix_connection(str(runner.socket))
            w1.write((json.dumps({"op": "subscribe"}) + "\n").encode())
            await w1.drain()
            seen = await read_lines_until(
                r1, lambda line: line.get("type") == "message" and line["message"].get("text") == "reply to hi", 5.0
            )
            assert [c for c in sends_of(calls)] == [("send", "hi")]
            assert any(line.get("type") == "message" and line["message"].get("text") == "reply to hi"
                       for line in seen), seen

            r2, w2 = await asyncio.open_unix_connection(str(runner.socket))
            w2.write((json.dumps({"op": "send", "id": "x1", "text": "second"}) + "\n").encode())
            await w2.drain()
            assert await until(lambda: ("send", "second") in calls, 5.0)
            assert sends_of(calls) == [("send", "hi"), ("send", "second")]
            w1.close()
            w2.close()
        finally:
            runner.done.set()
            await asyncio.wait_for(task, 15)

    asyncio.run(scenario())


def test_d21_startup_prompt_goes_after_five_seconds_with_no_subscriber(tmp_path):
    """D21: with no subscriber ever, the prompt goes to the driver 5 s after ready (STARTUP_SUBSCRIBER_SECONDS),
    within 0.5 s."""
    calls: list = []
    runner = make_runner(tmp_path, calls)

    async def scenario():
        task = asyncio.create_task(runner.run("hi"))
        try:
            assert await until(runner.ready.is_set, 5.0), "the runner never became ready"
            ready_at = time.monotonic()
            assert await until(lambda: ("send", "hi") in calls, 8.0), "the prompt never reached the driver"
            return time.monotonic() - ready_at
        finally:
            runner.done.set()
            await asyncio.wait_for(task, 15)

    elapsed = asyncio.run(scenario())
    assert 4.5 <= elapsed <= 5.5, elapsed


# ---- D23: the docs say what the spec's points say (wording is the implementer's; keywords are checked)


def section(text: str, heading: str) -> str:
    start = text.find(heading)
    assert start >= 0, f"no section {heading!r}"
    rest = text[start + len(heading):]
    for marker in ("\n## ", "\n### "):
        cut = rest.find(marker)
        if cut >= 0:
            rest = rest[:cut]
    return rest


def bullet(text: str, lead: str) -> str:
    lines = [line for line in text.splitlines() if line.lstrip("- ").startswith(lead)]
    assert lines, f"no bullet starting {lead!r}"
    return lines[0]


def test_d23_behaviour_doc_delivery_bullet_says_sends_wait_for_the_link():
    """D23: docs/behaviour.md Delivery bullet: a send waits until the board link is up, and shows "connecting to the
    runner" meanwhile."""
    line = bullet((REPO / "docs" / "behaviour.md").read_text(), "**Delivery")
    assert "connecting to the runner" in line, line
    assert "link" in line, line


def test_d23_design_doc_speaking_section_names_the_held_stores_and_the_poll():
    """D23: docs/design.md Speaking to sessions: the held stores, and the poll list's retry schedule and wake()."""
    body = section((REPO / "docs" / "design.md").read_text(), "Speaking to sessions")
    for word in ("peer_queued", "pending_alerts", "pending_redeliveries", "0.1 s", "wake()"):
        assert word in body, word


def test_d23_api_doc_rows_cover_the_link_and_the_reasons():
    """D23: docs/api.md: the peer_queued row covers a recipient whose link is not subscribed, as well as Reload; the
    queue's reason values include "runner not reachable" and "connecting to the runner"."""
    text = (REPO / "docs" / "api.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("|") and "peer_queued" in line]
    assert rows, "no peer_queued row"
    assert any("subscri" in row for row in rows), rows
    assert "runner not reachable" in text and "connecting to the runner" in text


def test_d23_decisions_doc_has_the_hold_entry():
    """D23: docs/decisions.md has an entry, in one paragraph, saying serve holds sends until subscribed rather than the
    runner buffering events, with the reason: no replay state in the runner, and the drivers stay unchanged."""
    paragraphs = (REPO / "docs" / "decisions.md").read_text().split("\n\n")
    assert any("subscri" in p and "replay" in p and "driver" in p for p in paragraphs)
