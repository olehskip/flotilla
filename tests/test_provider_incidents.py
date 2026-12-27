"""Fleet incident checks at the runner event, board HTTP and delivery boundaries."""

import asyncio
import json
import subprocess
import time
import uuid
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ctl_fixtures import post
from inproc_fixtures import InprocFlotilla
from test_agy_quota import _turn
from test_antigravity_driver import DriverEnv
from test_auto_reload import _FakeRunnerSocket, _wait_until
from test_live_link_connect import subscribe_reply
from test_live_link_hold import queue_of
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

from flotilla.lifecycle import auto_hibernate
from flotilla import control
from flotilla.coordination import sends
from flotilla import server as server_module
from flotilla.coordination.alerts import check_alerts
from flotilla.lifecycle.auto_continue import MARGIN_SECONDS
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.sdk import RunnerLink, take_rate_limit
from flotilla.safety.telegram import Telegram
from flotilla.coordination.tool_ops import answer_tool


@pytest.fixture
def isolated_serve():
    """Use the isolated FastAPI and event-log fixture for this module."""
    board = InprocFlotilla()
    try:
        yield board
    finally:
        board.cleanup()


SCOPE_ENV = "FLOTILLA_PROVIDER_INCIDENT_SCOPES"
HOLD = "Your account is on hold. Contact support."
WINDOW = "five_hour"
SCOPES = {
    "primary": {
        "members": {"stable-a": "claude", "stable-b": "claude", "stable-e": "codex"},
        "shared_window": WINDOW,
    },
    "backup": {"members": {"stable-c": "claude"}, "shared_window": WINDOW},
}
NAMES = ("alpha", "beta", "charlie", "delta", "echo")


def instant(epoch):
    """Format the fixture clock as a board timestamp."""
    return (
        datetime.fromtimestamp(epoch, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def events(server, kind):
    """Read one event family from the actual log."""
    return [event for event in server.log.events if event["type"] == kind]


def incidents(inproc):
    """Read the incident alerts through the board's normal API."""
    response = inproc.get_json("/api/user-alerts")
    return [row for row in response if row["kind"] == "provider_incident"]


def board_holds(inproc):
    """Read incident states from affected rows in the live board response."""
    return {
        name: row["provider_incident"]["status"]
        for name, row in inproc.get_json("/api/board")["sessions"].items()
        if row.get("provider_incident")
    }


def account_hold(error_id, *, marked=True, text=HOLD):
    """Make one normalized primary provider error message."""
    line = {"type": "error", "id": error_id, "text": text}
    if marked:
        line["provider_account_hold"] = True
    return line


def quota(reset, *, amount=1.0, status="rejected", window=WINDOW, source="primary"):
    """Make one normalized rate-limit report, optionally from a helper."""
    return {
        "type": "rate_limit",
        "rate_limit_type": window,
        "utilization": amount,
        "status": status,
        "resets_at": reset,
        "incident_source": source,
    }


@pytest.fixture
def fleet(isolated_serve, monkeypatch):
    """Start an isolated server with five sessions and a controllable clock."""
    inproc = isolated_serve
    monkeypatch.setenv(SCOPE_ENV, json.dumps(SCOPES))
    monkeypatch.delenv("FLOTILLA_PROVIDER_INCIDENT_STAGGER_SECONDS", raising=False)
    monkeypatch.setattr("flotilla.safety.telegram.read_token", lambda config: None)
    moment = SimpleNamespace(now=float(int(time.time())))
    monkeypatch.setattr("flotilla.log.now_ts", lambda: instant(moment.now))
    monkeypatch.setattr(time, "time", lambda: moment.now)
    inproc.start_server()
    for name in NAMES:
        log = inproc._server.log
        session_id = str(uuid.uuid4())
        log.append(
            {
                "type": "session_new",
                "id": f"stable-{name[0]}",
                "name": name,
                "kind": "sdk",
                "agent": "claude",
                "driver": "claude",
                "role": "worker",
                "screen": f"flotilla_{name}",
                "dir": str(inproc.home),
                "session_id": session_id,
            }
        )
        log.append(
            {
                "type": "session_state",
                "name": name,
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": session_id,
                "cwd": str(inproc.home),
            }
        )
    return inproc, moment


@contextmanager
def connected(server, *names):
    """Feed trusted runner messages through the real link after a simulated subscribe."""
    links = {}
    try:
        for name in names:
            sid = server.log.session_ids[name]
            link = RunnerLink(server, sid)
            link.task.cancel()
            links[name] = link
            server.runners[sid] = link
            link.take(
                {
                    "type": "reply",
                    "op": "subscribe",
                    "ok": True,
                    "busy": False,
                    "phase": "idle",
                    "questions": [],
                    "rate_limits": [],
                    "background_tasks": [],
                    "last_error": None,
                }
            )
            link.connected = True
        yield links
    finally:
        for link in links.values():
            link.active = False
            link.task.cancel()


@pytest.mark.parametrize(
    ("variable", "value", "diagnostic"),
    [
        (SCOPE_ENV, "[]", "must define disjoint provider account scopes"),
        (
            SCOPE_ENV,
            json.dumps({**SCOPES, "second": SCOPES["primary"]}),
            "must define disjoint provider account scopes",
        ),
        (
            "FLOTILLA_PROVIDER_INCIDENT_STAGGER_SECONDS",
            "inf",
            "must be between 0.001 and 86400 seconds",
        ),
    ],
)
def test_invalid_incident_configuration_fails_startup(
    isolated_serve, monkeypatch, variable, value, diagnostic
):
    """D1/D7: Reject malformed or overlapping scopes and unrepresentable intervals."""
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValueError, match=rf"{variable} {diagnostic}"):
        isolated_serve.start_server()


def test_hold_has_stable_members_and_one_notification(fleet):
    """D1/D3/D9: Repeated shared holds preserve error history and one renamed notice."""
    inproc, clock = fleet
    server = inproc._server

    async def drive():
        with connected(server, "alpha", "beta", "delta") as links:
            links["alpha"].take(account_hold("hold-a"))
            clock.now += 1
            links["beta"].take(account_hold("hold-b"))
            links["delta"].take(account_hold("hold-d"))
            links["alpha"].take(account_hold("local", marked=False, text="HTTP 503"))
        assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
        [opening] = events(server, "provider_incident_opened")
        [notice] = incidents(inproc)
        assert opening["id"] == notice["data"]["incident_id"]
        assert notice["session"] is None
        assert notice["data"]["cause"] == "account_hold"
        assert notice["data"]["hold_generation"] == 1
        assert {item["name"] for item in notice["data"]["affected_sessions"]} == {
            "alpha",
            "beta",
        }
        assert {error["error_id"] for error in events(server, "session_error")} == {
            "hold-a",
            "hold-b",
            "hold-d",
            "local",
        }
        local_alerts = [
            event["data"]["error_id"]
            for event in events(server, "user_alert")
            if event["kind"] == "session_error"
        ]
        assert local_alerts == ["hold-d", "local"]

        cursor = inproc.get_json("/api/user-alerts?after=0")["cursor"]
        clock.now += 1
        server.log.append({"type": "session_rename", "old": "beta", "new": "renamed"})
        assert board_holds(inproc) == {"alpha": "held", "renamed": "held"}
        [updated] = [
            row
            for row in inproc.get_json(f"/api/user-alerts?after={cursor}")["items"]
            if row["kind"] == "provider_incident"
        ]
        assert updated["id"] == notice["id"]
        assert {item["name"] for item in updated["data"]["affected_sessions"]} == {
            "alpha",
            "renamed",
        }
        server.log.append({"type": "session_forget", "name": "renamed"})
        inproc.add_session("renamed", sid="replacement-b")
        assert board_holds(inproc) == {"alpha": "held"}

    asyncio.run(drive())
    inproc.stop_server()
    inproc.start_server()
    assert board_holds(inproc) == {"alpha": "held"}
    assert len(incidents(inproc)) == 1


def test_untrusted_or_unrelated_quota_does_not_open_or_clear(fleet):
    """D2/D6: Only current primary account/window evidence can open and recover."""
    inproc, clock = fleet
    server = inproc._server
    reset = clock.now + 180

    async def drive():
        with connected(server, "alpha", "beta", "charlie") as links:
            a = links["alpha"]
            take_rate_limit(server, quota(reset), a.session_id, replay=True)
            a.take(quota(reset, source="delegate"))
            a.take(quota(reset, source=None))
            a.take(quota(reset, amount=0.98))
            a.take(quota(reset, window="seven_day"))
            a.take(quota(clock.now - 1))
            a.take(quota(reset, status="allowed_warning"))
            a.take(account_hold("unmarked", marked=False))
            a.take(account_hold("generic", marked=False, text="HTTP 429"))
            assert incidents(inproc) == []
            clock.now += 1
            a.take(quota(reset))
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
            [opened] = incidents(inproc)
            assert opened["data"]["resets_at"] == instant(reset)
            check_alerts(server)
            assert not any(
                alert["kind"] == "usage" and alert["data"].get("threshold") == 0
                for alert in events(server, "user_alert")
            )
            allowed = quota(reset, status="allowed", amount=0.2)
            take_rate_limit(server, allowed, a.session_id, replay=True)
            links["charlie"].take(allowed)
            a.take({**allowed, "rate_limit_type": "seven_day"})
            a.take({**allowed, "resets_at": reset - 50})
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
            # Same report as Charlie must count even if the global Usage summary deduplicates it.
            clock.now += 1
            links["beta"].take(allowed)
            assert [
                event["reason"]
                for event in events(server, "provider_incident_recovering")
            ] == ["allowed"]
            [recovering] = incidents(inproc)
            assert (recovering["id"], recovering["data"]["status"]) == (
                opened["id"],
                "recovering",
            )
            clock.now += 1
            a.take(account_hold("account-upgrade"))
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
            [held_again] = incidents(inproc)
            assert (
                held_again["id"],
                held_again["data"]["cause"],
                held_again["data"]["hold_generation"],
            ) == (opened["id"], "account_hold", 2)
            links["beta"].take(allowed)
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}

    asyncio.run(drive())


@pytest.mark.parametrize(
    ("text", "marked"),
    [
        (HOLD, True),
        ("This account is suspended. Contact support.", True),
        ("HTTP 503", False),
    ],
)
def test_primary_acp_provider_error_marks_only_explicit_account_holds(
    tmp_path, monkeypatch, text, marked
):
    """D2: Actual ACP provider error events mark an account hold or suspension, not a generic failure."""
    env = DriverEnv(tmp_path, monkeypatch)
    emitted = []
    driver = AntigravityDriver(emitted.append)

    async def drive():
        await driver.start(env.config())
        try:
            return await _turn(
                driver,
                emitted,
                env,
                "provider error",
                prompt_rpc_error={"code": -32000, "message": text},
            )
        finally:
            await driver.stop()

    [failure] = [event for event in asyncio.run(drive()) if event["type"] == "error"]
    assert text in failure["text"]
    assert bool(failure.get("provider_account_hold")) is marked


def test_scopes_are_opt_in(isolated_serve, monkeypatch):
    """D1/D9: Unconfigured service retains ordinary per-session alert handling."""
    inproc = isolated_serve
    monkeypatch.delenv(SCOPE_ENV, raising=False)
    monkeypatch.setattr("flotilla.safety.telegram.read_token", lambda config: None)
    inproc.start_server()
    inproc.add_session("alpha", sid="stable-a")
    server = inproc._server

    async def drive():
        with connected(server, "alpha") as links:
            links["alpha"].take(account_hold("unconfigured"))
        assert incidents(inproc) == []
        [alert] = events(server, "user_alert")
        assert (alert["kind"], alert["session"], alert["text"]) == (
            "session_error",
            "stable-a",
            HOLD,
        )

    asyncio.run(drive())


def test_grouped_incident_notifies_linked_telegram_once(fleet):
    """D3: Opening alert uses the new enabled Telegram kind and lists affected members."""
    inproc, _ = fleet
    server = inproc._server
    telegram = Telegram(server)
    telegram.state["linked"] = {"chat_id": 404}

    async def drive():
        with connected(server, "alpha", "beta") as links:
            links["alpha"].take(account_hold("hold-1"))
            links["beta"].take(account_hold("hold-2"))
        for alert in events(server, "user_alert"):
            telegram.notify(alert)
        assert telegram.state["kinds"].get("provider_incident") is True
        [queued] = telegram.queue
        assert (queued["method"], queued["params"]["chat_id"]) == ("sendMessage", 404)
        text = queued["params"]["text"].lower()
        assert all(word in text for word in ("primary", "hold", "alpha", "beta"))
        telegram.queue.clear()
        telegram.state["kinds"]["provider_incident"] = False
        for alert in events(server, "user_alert"):
            telegram.notify(alert)
        assert list(telegram.queue) == []

    asyncio.run(drive())


def test_recovery_requires_current_confirmed_hold_generation(fleet):
    """D6/D8: Reject guests, invalid bodies and an obsolete user confirmation."""
    inproc, clock = fleet
    server = inproc._server
    path = "/api/provider-incidents/pi1/recover"
    valid = {"confirmed": True, "hold_generation": 1}

    async def drive():
        with connected(server, "alpha") as links:
            links["alpha"].take(account_hold("hold-1"))
            assert inproc.request("POST", path, valid, auth=False)[0] == 401
            assert post(inproc, "/api/provider-incidents/pi99/recover", valid)[0] == 404
            for body in (
                {},
                {"confirmed": 1, "hold_generation": 1},
                {"confirmed": True, "hold_generation": True},
            ):
                assert post(inproc, path, body)[0] == 422
            assert post(inproc, path, valid) == (
                200,
                {"id": "pi1", "status": "recovering"},
            )
            assert post(inproc, path, valid) == (
                200,
                {"id": "pi1", "status": "recovering"},
            )
            assert len(events(server, "provider_incident_recovering")) == 1
            clock.now += 1
            links["alpha"].take(account_hold("hold-2"))
            assert post(inproc, path, valid)[0] == 409
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
            assert post(inproc, path, {**valid, "hold_generation": 2}) == (
                200,
                {"id": "pi1", "status": "recovering"},
            )
        assert len(incidents(inproc)) == 1

    asyncio.run(drive())


def test_held_queue_does_not_dispatch_user_or_peer_work(fleet, monkeypatch):
    """D4/D5: Authenticated user input and allowed peer input wait while another scope can deliver."""
    inproc, _ = fleet
    server = inproc._server
    calls = []

    async def rpc(_server, session, request):
        calls.append((session["id"], request["op"], request["text"]))
        return {"ok": True}

    async def no_screen_poll():
        """Leave screen discovery outside this direct delivery test."""

    monkeypatch.setattr(sends, "runner_call", rpc)
    monkeypatch.setattr(server_module, "runner_call", rpc)
    monkeypatch.setattr(server, "poll", no_screen_poll)
    (server.config.home / "graph.json").write_text(
        json.dumps({"edges": [["charlie", "beta"]]})
    )

    async def drive():
        with connected(server, "alpha", "beta", "charlie") as links:
            links["alpha"].take(account_hold("hold-1"))
            assert sends.queue_send(server, "stable-b", "held user work") == "u1"
            assert sends.queue_send(server, "stable-c", "other account work") == "u2"
            code, reply = await answer_tool(
                server,
                "charlie",
                {"tool": "tell", "args": {"to": "beta", "text": "held peer work"}},
            )
            await sends.deliver(server)
        assert code == 0, reply
        assert json.loads(reply) == {"id": "m1", "delivery": "queued"}
        assert queue_of(inproc._client, "beta") == [
            ("u1", "queued", "provider incident: primary")
        ]
        assert queue_of(inproc._client, "charlie") == [("u2", "sent", None)]
        assert calls == [("stable-c", "send", "other account work")]
        [envelope] = events(server, "peer_queued")
        assert (envelope["id"], envelope["session"], envelope["text"]) == (
            "m1",
            "stable-b",
            "held peer work",
        )

    asyncio.run(drive())


def test_held_hibernated_recipient_does_not_schedule_a_wake(fleet, monkeypatch):
    """D4/D5: A sleeping account member keeps new durable work without an automatic wake."""
    inproc, _ = fleet
    server = inproc._server

    async def launch(*args):
        raise AssertionError("A held recipient must never launch a runner")

    monkeypatch.setattr(control, "launch", launch)
    monkeypatch.setattr(auto_hibernate, "live_runner_pid", lambda *a, **kw: None, raising=False)

    async def drive():
        with connected(server, "alpha") as links:
            links["alpha"].take(account_hold("hold-1"))
            row = server.log.board["sessions"]["beta"]
            server.log.append(
                {
                    "type": "session_state",
                    "name": "beta",
                    "running": False,
                    "at_shell": False,
                    "attached": False,
                    "status": "idle",
                    "session_id": row["session_id"],
                    "cwd": str(inproc.home),
                }
            )
            server.log.append(
                {
                    "type": "session_hibernated",
                    "session": "stable-b",
                    "hibernated": True,
                    "reason": "idle",
                    "add_dirs": [],
                }
            )
            assert sends.queue_send(server, "stable-b", "work after recovery") == "u1"
            await sends.deliver(server)
            wake = server.wake_tasks.get("stable-b")
            if wake is not None:
                wake.cancel()
            assert wake is None
            assert queue_of(inproc._client, "beta") == [
                ("u1", "queued", "provider incident: primary")
            ]

    asyncio.run(drive())


@asynccontextmanager
async def live_links(server, *names, runner_pids=None):
    """Subscribe real runner links to test Unix sockets for an ordinary fleet poll."""
    sockets = []
    links = {}
    sids = []
    try:
        for name in names:
            sid = server.log.session_ids[name]
            sids.append(sid)
            path = server.config.state / "run" / f"{sid}.sock"
            path.parent.mkdir(exist_ok=True)
            socket = _FakeRunnerSocket(path, subscribe_reply())
            sockets.append(socket)
            await socket.start()
            runner_pid = runner_pids.get(sid) if runner_pids else None
            link = RunnerLink(server, sid, runner_pid)
            links[name] = link
            server.runners[sid] = link
            assert await _wait_until(
                lambda name=name, link=link: server.link(name) is link
            )
        yield links
    finally:
        to_close = {id(link): link for link in links.values()}
        for sid in sids:
            current = server.runners.pop(sid, None)
            if current is not None:
                to_close[id(current)] = current
        for link in to_close.values():
            link.stop()
            link.task.cancel()
            with suppress(asyncio.CancelledError):
                await link.task
        for socket in sockets:
            await socket.close()
            socket.path.unlink(missing_ok=True)


def fake_os_boundary(inproc, monkeypatch):
    """Provide running runners and capture only messages submitted at the runner RPC."""
    server = inproc._server
    calls = []
    pids = {
        row["session_id"]: index + 40000
        for index, (name, row) in enumerate(server.log.board["sessions"].items())
        if name in {"alpha", "beta"}
    }

    def runners(_config, _session_ids, *, known_pids=None):
        return dict(pids)

    async def rpc(_server, session, request):
        if request["op"] in {"send", "peer"}:
            calls.append((session["id"], request["op"], request["text"]))
        return {"ok": True}

    monkeypatch.setattr(server_module, "live_runners", runners)
    monkeypatch.setattr(server_module, "process_cwd", lambda _pid: str(inproc.home))
    monkeypatch.setattr(
        server_module,
        "Processes",
        lambda: SimpleNamespace(
            find_agent=lambda pid, *_: (pid + 100, "claude"),
            registry_entry=lambda *_: None,
            argv=lambda _pid: [],
        ),
    )
    monkeypatch.setattr(sends, "runner_call", rpc)
    monkeypatch.setattr(server_module, "runner_call", rpc)
    return calls, pids


def test_quota_reset_staggers_oldest_work_across_restart(fleet, monkeypatch):
    """D6–D9: Reset admits the oldest queued session, then the second at the durable deadline."""
    inproc, clock = fleet
    server = inproc._server
    calls, runner_pids = fake_os_boundary(inproc, monkeypatch)
    before = instant(clock.now)
    reset = clock.now + 180
    recovery_at = reset + MARGIN_SECONDS

    async def start_episode():
        async with live_links(
            server, "alpha", "beta", runner_pids=runner_pids
        ) as links:
            clock.now += 1
            links["alpha"].take(quota(reset))
            assert board_holds(inproc) == {"alpha": "held", "beta": "held"}
            clock.now += 1
            assert sends.queue_send(server, "stable-b", "oldest") == "u1"
            clock.now += 1
            assert sends.queue_send(server, "stable-a", "second") == "u2"
            clock.now = recovery_at - 0.001
            await server.poll()
            assert calls == []
            clock.now = recovery_at
            await server.poll()
            assert calls == [("stable-b", "send", "oldest")]
            [admission] = events(server, "provider_incident_released")
            assert (admission["session"], admission["next_release_at"]) == (
                "stable-b",
                instant(recovery_at + 5),
            )
            assert board_holds(inproc) == {"alpha": "recovering"}
            assert {ev["type"] for ev in server.log.events} >= {
                "provider_incident_opened",
                "provider_incident_recovering",
                "provider_incident_released",
            }

    asyncio.run(start_episode())
    inproc.stop_server()
    inproc.start_server()
    server = inproc._server

    async def finish_episode():
        async with live_links(server, "alpha", "beta", runner_pids=runner_pids):
            clock.now = recovery_at + 4.999
            await server.poll()
            assert calls == [("stable-b", "send", "oldest")]
            clock.now = recovery_at + 5
            await server.poll()
            assert calls == [
                ("stable-b", "send", "oldest"),
                ("stable-a", "send", "second"),
            ]
            assert [
                event["session"]
                for event in events(server, "provider_incident_released")
            ] == ["stable-b", "stable-a"]
            clock.now += 5
            await server.poll()
        assert board_holds(inproc) == {}
        [item] = incidents(inproc)
        assert item["data"]["status"] == "closed"
        assert len(events(server, "provider_incident_recovering")) == 1
        assert [
            event["id"]
            for event in events(server, "user_send_state")
            if event["state"] == "sent"
        ] == ["u1", "u2"]

    asyncio.run(finish_episode())


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_chromium() and _has_playwright()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("profile", ["desktop", "phone"])
def test_provider_incident_notification_and_replay(tmp_path, profile):
    """D8: Show the grouped alert, a guarded recovery action and historical read-only status."""
    result = subprocess.run(
        ["node", "e2e/provider-incidents.mjs", str(tmp_path / "vite"), profile],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
