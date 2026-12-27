"""specs/doing-subagents.md (D1-D4 and its Tests section): a subagent busy in a long tool call stays listed in the Doing
panel and on its Starred card, through the runner's running_subagents.

The driver tests use ClaudeDriver directly. The runner tests run a runner on the SDK fake, and the serve tests start
flotilla serve with its runner, as test_subagent_direct.py does."""

import asyncio
import json
import os
import socket
import threading

from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import post, start
from sdk_fixtures import RunnerConn, runner_sock, sdk_new, start_runner
from sdk_fixtures import sdk  # noqa: F401
from test_background_work import _notified, _started
from test_r4_serve import subagent_records, write_subagent
from test_subagent_direct import A, B, age, end_task, start_task, subscribe

from flotilla.drivers.claude import ClaudeDriver


def running_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "running_subagents"]


def last_running(events: list[dict]) -> dict:
    got = running_events(events)
    assert got, f"no running_subagents event among {events}"
    return got[-1]


def doing_ids(flotilla, n) -> set[str]:
    return {s["id"] for s in flotilla.get_json(f"/api/sessions/{n}/doing")["subagents"]}


def starred_ids(flotilla, n) -> set[str]:
    cards = {c["name"]: c for c in flotilla.get_json("/api/starred")["cards"]}
    return {s["id"] for s in cards[n]["subagents"]}


# ---- D1: the Claude driver emits the set of running subagents


def test_d1_subagent_start_emits_running_subagents_with_its_id():
    """D1: a subagent task_started emits {"type": "running_subagents", "ids": [its id]}."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_1", "local_agent"))

    asyncio.run(run())
    assert running_events(events) == [{"type": "running_subagents", "ids": ["sub_1"]}]


def test_d1_subagent_end_emits_running_subagents_without_its_id():
    """D1: the ids are sorted; a subagent's task_notification removes its id and emits the set without it."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_b", "local_agent"))
        await drv.observe(_started("sub_a", "local_agent"))
        assert last_running(events) == {"type": "running_subagents", "ids": ["sub_a", "sub_b"]}
        await drv.observe(_notified("sub_b"))
        assert last_running(events) == {"type": "running_subagents", "ids": ["sub_a"]}
        await drv.observe(_notified("sub_a"))
        assert last_running(events) == {"type": "running_subagents", "ids": []}

    asyncio.run(run())


def test_d1_non_subagent_background_task_emits_no_running_subagents():
    """D1: background tasks that are not subagents (a shell, a monitor, a cron, a workflow), started and ended, emit
    no running_subagents event; a subagent started alongside them still emits its set."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_1", "local_agent"))
        assert running_events(events) == [{"type": "running_subagents", "ids": ["sub_1"]}]
        before = len(events)
        for task_type in ("local_bash", "monitor_mcp", "monitor_ws", "cron", "local_workflow"):
            await drv.observe(_started(f"{task_type}_1", task_type, description="background"))
        await drv.observe(_notified("local_bash_1"))
        assert running_events(events) == [{"type": "running_subagents", "ids": ["sub_1"]}]
        assert [e for e in events[before:] if e.get("type") == "running_subagents"] == []

    asyncio.run(run())


def test_d1_no_running_subagents_event_when_the_set_does_not_change():
    """D1: a repeated task_started of a subagent already in the set, and a task_notification of an id not in the set,
    emit nothing new."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_1", "local_agent"))
        await drv.observe(_started("sub_1", "local_agent"))
        await drv.observe(_notified("never_started"))

    asyncio.run(run())
    assert running_events(events) == [{"type": "running_subagents", "ids": ["sub_1"]}]


def test_d1_disconnect_empties_a_non_empty_set_and_emits_nothing_on_an_empty_one():
    """D1: the clear on reconnect (disconnect()) empties a non-empty set and emits the empty set; with the set already
    empty it emits nothing."""
    events: list[dict] = []
    drv = ClaudeDriver(events.append)

    async def run():
        await drv.observe(_started("sub_1", "local_agent"))
        await drv.disconnect()
        assert last_running(events) == {"type": "running_subagents", "ids": []}
        before = len(running_events(events))
        await drv.disconnect()
        assert len(running_events(events)) == before

    asyncio.run(run())


# ---- D1 and D2: the runner streams the set and its subscribe reply carries it


@needs_screen
def test_d2_subscribe_reply_carries_the_running_subagent_ids(sdk):
    """D2: the runner's subscribe reply carries running_subagents: [] before any subagent starts, and the ids of the
    subagents running once one has started."""
    r = start_runner(sdk)
    first = RunnerConn(runner_sock(sdk, r.sid))
    try:
        assert first.request({"op": "subscribe"}).get("running_subagents") == []
        start_task(sdk, r.sid, first, A)
        later = RunnerConn(runner_sock(sdk, r.sid))
        try:
            assert later.request({"op": "subscribe"}).get("running_subagents") == [A]
        finally:
            later.close()
    finally:
        first.close()
        r.stop()


@needs_screen
def test_d1_runner_streams_running_subagents_when_a_subagent_starts_and_ends(sdk):
    """D1: the runner streams {"type": "running_subagents", "ids"} to its subscriber when a subagent starts, and the
    empty set when it ends."""
    r = start_runner(sdk)
    c = subscribe(sdk, r.sid)
    try:
        start_task(sdk, r.sid, c, A)
        assert c.wait_line(lambda l: l.get("type") == "running_subagents" and l.get("ids") == [A], 10) is not None, (
            c.lines)
        end_task(sdk, r.sid, c, A)
        assert c.wait_line(lambda l: l.get("type") == "running_subagents" and l.get("ids") == [], 10) is not None, (
            c.lines)
    finally:
        c.close()
        r.stop()


# ---- D3 and D4: serve's Doing panel and Starred cards count the runner's running subagents


@needs_screen
def test_d3_d4_running_subagent_stays_listed_while_its_transcript_is_old(sdk):
    """D3, D4: a subagent the runner reports running is listed in /doing subagents and on its Starred card though its
    transcript was last written 120 s ago; once it ends (and the transcript is still old) it is gone from both."""
    start(sdk)
    n, sid = sdk_new(sdk)
    c = subscribe(sdk, sid)
    try:
        write_subagent(sdk, sid, A, subagent_records(sid))
        age(sdk, sid, A, 120)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: A in doing_ids(sdk, n), 10, 0.3), sdk.get_json(f"/api/sessions/{n}/doing")
        assert wait_for(lambda: A in starred_ids(sdk, n), 10, 0.3), sdk.get_json("/api/starred")

        end_task(sdk, sid, c, A)
        assert wait_for(lambda: A not in doing_ids(sdk, n), 10, 0.3), sdk.get_json(f"/api/sessions/{n}/doing")
        assert wait_for(lambda: A not in starred_ids(sdk, n), 10, 0.3), sdk.get_json("/api/starred")
    finally:
        c.close()


@needs_screen
def test_d4_subagent_written_in_the_last_60_seconds_is_listed_without_a_runner_report(sdk):
    """D4: a subagent whose transcript was written just now is listed in /doing subagents and on its Starred card, though
    the runner never reported it running (the transcript-age rule stays)."""
    start(sdk)
    n, sid = sdk_new(sdk)
    write_subagent(sdk, sid, A, subagent_records(sid))
    assert wait_for(lambda: A in doing_ids(sdk, n), 10, 0.3), sdk.get_json(f"/api/sessions/{n}/doing")
    assert wait_for(lambda: A in starred_ids(sdk, n), 10, 0.3), sdk.get_json("/api/starred")


@needs_screen
def test_d4_runner_id_with_no_transcript_is_left_out(sdk):
    """D4: a subagent the runner reports running, with no transcript among the session's subagents, is left out of
    /doing subagents and of the Starred card; a running one with an old transcript is listed."""
    start(sdk)
    n, sid = sdk_new(sdk)
    c = subscribe(sdk, sid)
    try:
        write_subagent(sdk, sid, A, subagent_records(sid))
        age(sdk, sid, A, 120)
        # B starts first, so the runner's event for B is processed before the one for A that lists A
        start_task(sdk, sid, c, B)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: A in doing_ids(sdk, n), 10, 0.3), sdk.get_json(f"/api/sessions/{n}/doing")
        assert B not in doing_ids(sdk, n), sdk.get_json(f"/api/sessions/{n}/doing")
        assert B not in starred_ids(sdk, n), sdk.get_json("/api/starred")
    finally:
        c.close()


class _NoRunningSubagentsProxy:
    """Stands at a runner's socket path in front of the real runner (moved aside) and strips running_subagents from its
    subscribe replies, as a runner from before this change replies. Counts the subscribe replies it passed."""

    def __init__(self, path, real):
        self.real = real
        self.subscribes = 0
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(str(path))
        os.chmod(path, 0o600)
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
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.connect(str(self.real))
            lock = threading.Lock()
            threading.Thread(target=self._pump, args=(conn, up, lock, False), daemon=True).start()
            threading.Thread(target=self._pump, args=(up, conn, lock, True), daemon=True).start()

    def _pump(self, src, dst, lock, from_runner):
        buf = b""
        while True:
            try:
                chunk = src.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if from_runner:
                    line = self._strip(line)
                with lock:
                    try:
                        dst.sendall(line + b"\n")
                    except OSError:
                        break
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _strip(self, line: bytes) -> bytes:
        try:
            msg = json.loads(line)
        except ValueError:
            return line
        if isinstance(msg, dict) and msg.get("type") == "reply" and msg.get("op") == "subscribe":
            self.subscribes += 1
            msg.pop("running_subagents", None)
            return json.dumps(msg).encode()
        return line

    def close(self):
        self.running = False
        self.s.close()


@needs_screen
def test_d3_subscribe_reply_without_running_subagents_leaves_the_link_empty(sdk):
    """D3: a subscribe reply without running_subagents (a runner from before this change) leaves the link's list empty,
    so a subagent the runner reports running is then listed only while its transcript is recent."""
    start(sdk)
    n, sid = sdk_new(sdk)
    c = subscribe(sdk, sid)
    try:
        write_subagent(sdk, sid, A, subagent_records(sid))
        age(sdk, sid, A, 120)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: A in doing_ids(sdk, n), 10, 0.3), "the runner's running subagent is not listed"

        assert sdk.stop_server() == 0
        path = runner_sock(sdk, sid)
        real = path.with_name(f"{sid}-real")
        os.rename(path, real)
        proxy = _NoRunningSubagentsProxy(path, real)
        try:
            start(sdk)
            assert sdk.wait_session(n, {"running": True}, timeout=20).get("running") is True
            assert wait_for(lambda: proxy.subscribes >= 1, 20, 0.2), "serve did not subscribe to the runner"
            quiet(10)
            assert A not in doing_ids(sdk, n), sdk.get_json(f"/api/sessions/{n}/doing")
            assert A not in starred_ids(sdk, n), sdk.get_json("/api/starred")
        finally:
            proxy.close()
    finally:
        c.close()


@needs_screen
def test_d3_stopping_the_session_clears_its_running_subagents(sdk):
    """D3: when the runner link disconnects (the session stops), its running subagents are cleared: a subagent the
    runner reported is no longer listed in /doing or on its Starred card, though its transcript is old."""
    start(sdk)
    n, sid = sdk_new(sdk)
    c = subscribe(sdk, sid)
    try:
        write_subagent(sdk, sid, A, subagent_records(sid))
        age(sdk, sid, A, 120)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: A in doing_ids(sdk, n), 10, 0.3), "the runner's running subagent is not listed"

        assert post(sdk, f"/api/sessions/{n}/stop", timeout=30)[0] == 200
        assert sdk.wait_session(n, {"running": False}, timeout=15)["running"] is False
        assert wait_for(lambda: A not in doing_ids(sdk, n), 10, 0.3), sdk.get_json(f"/api/sessions/{n}/doing")
        assert A not in starred_ids(sdk, n), sdk.get_json("/api/starred")
    finally:
        c.close()
