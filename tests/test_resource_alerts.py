"""Resource pressure checks using synthetic samples and fake delivery boundaries."""

import asyncio
import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram_fixtures import CHAT, TOPICS, TOKEN, FakeTelegram

from _telemetry_fixtures import events, refuse_real_stops, scratch_log, session_new  # noqa: F401
from flotilla.safety.telegram import Telegram


GIB = 1 << 30
ASSET = "builder-id"
TINY = "editor-id"
START = "2026-01-01T00:00:00.000Z"
HEALTHY = {"mem_total": 100 * GIB, "mem_free": 70 * GIB, "swap_used": 0, "load_1": 1.0, "cpus": 8}


def job(pid, sid=ASSET, *, rss=12, cpu=90, host=None, stoppable=True):
    """Build a process tree row with its attributed identity and sampled usage."""
    return {
        "key": f"p:{pid}:7",
        "session_id": sid,
        "session": {ASSET: "builder", TINY: "editor"}.get(sid),
        "host": host,
        "owner": "flotilla" if sid else "self",
        "kind": "process",
        "container": None,
        "pid": pid,
        "start": 7,
        "command": f"scratch-work-{pid}",
        "age_seconds": 200,
        "mem_bytes": rss * GIB,
        "cpu_pct": cpu,
        "stoppable": stoppable,
    }


@pytest.fixture
def server(tmp_path):
    """Use only the scratch event log and fake runner delivery."""
    with scratch_log(tmp_path / "alerts.sqlite") as log:
        log.append_many([session_new("builder", ASSET, START), session_new("editor", TINY, START)])
        yield SimpleNamespace(
            log=log,
            config=SimpleNamespace(state=tmp_path, bind="127.0.0.1", port=8005),
            sdk_session_ids=set,
            runner_pids={},
            push_peer=AsyncMock(return_value=True),
        )


def monitor_for(server):
    """Instantiate a monitor without starting a serve process or reading host stats."""
    assert importlib.util.find_spec("flotilla.telemetry.resource_alerts"), "serve has no resource monitor"
    from flotilla.telemetry.resource_alerts import ResourceMonitor

    return ResourceMonitor(server)


def sample(monitor, seconds, *, items=(), host=None, interval=10, **stats):
    """Inject readings into the existing sampler's notification interface."""
    for second in seconds:
        monitor.sample(host, {**HEALTHY, **stats}, list(items), now=1000 + second, interval=interval)


def notices(server):
    """Return notifications created for the user by the resource monitor."""
    return [event for event in events(server, "user_alert") if event["kind"] == "resource"]


def levels(server):
    """Read the chronological levels of new resource notices."""
    return [event["data"]["level"] for event in notices(server)]


@pytest.mark.parametrize(
    ("meminfo", "loadavg", "expected"),
    [
        (
            "SwapTotal: 10485760 kB\nSwapFree: 2097152 kB",
            "13.25 21.00 24.00 2/101 42",
            {"swap_used": 8 * GIB, "load_1": 13.25},
        ),
        ("SwapTotal: 10485760 kB", "", {"swap_used": None, "load_1": None}),
    ],
    ids=("linux-sample", "missing-readings"),
)
def test_r1_parse_synthetic_proc_pressure(meminfo, loadavg, expected):
    """R1. Host pressure uses bytes of swap used and the first load average."""
    assert importlib.util.find_spec("flotilla.telemetry.resource_alerts"), "serve has no resource monitor"
    from flotilla.telemetry.resource_alerts import parse_pressure

    assert parse_pressure(meminfo, loadavg) == expected


def test_r1_host_alert_survives_failed_screen_discovery(server, tmp_path, monkeypatch):
    """R1/R2. A failed job-discovery stage does not hide critical host pressure."""
    server.resources = monitor_for(server)
    server.config.home = tmp_path
    from flotilla.telemetry import processes

    readings = iter([1000.0, 1016.0, 1032.0])
    clock = SimpleNamespace(time=lambda: next(readings))
    monkeypatch.setattr(processes, "time", clock)
    pressure = (
        "MemTotal: 104857600 kB\nMemAvailable: 4194304 kB\nSwapTotal: 8388608 kB\nSwapFree: 8388608 kB",
        "0.10 0.20 0.30 1/10 25",
    )
    monkeypatch.setattr(processes, "read_pressure", lambda: pressure)
    from unittest.mock import MagicMock

    failing_discovery = MagicMock(side_effect=TimeoutError("fake runner discovery timed out"))
    monkeypatch.setattr(processes, "live_runners", failing_discovery)

    def unexpected_host_scan(*args, **kwargs):
        pytest.fail("job discovery continued after its fake failure")

    monkeypatch.setattr(processes.Sampler, "read_docker", unexpected_host_scan)
    monkeypatch.setattr(processes.Sampler, "read_host", unexpected_host_scan)
    sampler = processes.Sampler(server)

    async def drive():
        for expected in ([], [], ["critical"]):
            with pytest.raises(TimeoutError, match="fake runner discovery"):
                await sampler.sample()
            assert levels(server) == expected

    asyncio.run(drive())
    assert failing_discovery.call_count == 3
    assert [notice["data"]["stats"]["mem_free"] for notice in notices(server)] == [4 * GIB]


@pytest.mark.parametrize(
    ("stats", "rows", "delay", "expected"),
    [
        ({"mem_free": 14 * GIB}, [], 60, "warning"),
        ({"mem_free": 4 * GIB}, [], 30, "critical"),
        ({"load_1": 12.5}, [], 60, "warning"),
        ({"load_1": 33.0}, [], 30, "critical"),
        ({}, [job(900, rss=13), job(901, rss=13)], 60, "warning"),
        ({}, [job(900, rss=1, cpu=201), job(901, rss=1, cpu=200)], 180, "warning"),
    ],
    ids=(
        "available-warning",
        "available-critical",
        "load-warning",
        "load-critical",
        "sum-rss-warning",
        "sum-cpu-warning",
    ),
)
def test_r1_r2_sustained_thresholds(server, stats, rows, delay, expected):
    """R1/R2. Use host readings and summed session trees after the relevant interval."""
    monitor = monitor_for(server)
    sample(monitor, range(0, delay, 10), items=rows, **stats)
    assert levels(server) == []
    sample(monitor, [delay], items=rows, **stats)
    assert levels(server) == [expected]


@pytest.mark.parametrize(
    ("samples", "recovery"),
    [([0, 16, 32, 48, 64], [80, 96, 112, 128, 144, 160, 176, 192, 208]), ([0, 60], [120, 180, 240])],
    ids=("16-second-samples", "60-second-samples"),
)
def test_r2_r3_elapsed_pressure_and_recovery_survive_slow_samples(server, samples, recovery):
    """R2/R3. Slow samples count elapsed seconds toward alerting and recovery."""
    monitor = monitor_for(server)
    sample(monitor, samples[:-1], mem_free=14 * GIB, items=[job(900)])
    assert levels(server) == []
    sample(monitor, samples[-1:], mem_free=14 * GIB, items=[job(900)])
    assert levels(server) == ["warning"]
    [notice] = notices(server)

    sample(monitor, recovery[:-1])
    assert events(server, "resource_alert_resolved") == []
    sample(monitor, recovery[-1:])
    assert [row["id"] for row in events(server, "resource_alert_resolved")] == [notice["id"]]


def test_r2_healthy_reading_breaks_pressure_dwell_despite_slow_samples(server):
    """R2. A measured recovery resets dwell, even when delays alone do not."""
    monitor = monitor_for(server)
    sample(monitor, [0, 16, 32], mem_free=14 * GIB)
    sample(monitor, [48])
    sample(monitor, [64, 80, 96, 112], mem_free=14 * GIB)
    assert levels(server) == []
    sample(monitor, [128], mem_free=14 * GIB)
    assert levels(server) == ["warning"]


@pytest.mark.parametrize(
    ("duration", "stats", "items"),
    [(301, dict(mem_free=15 * GIB, load_1=12), [job(900, rss=25, cpu=400)]), (601, dict(swap_used=80 * GIB), [])],
    ids=["exact-boundaries", "high-swap-without-growth"],
)
def test_r2_stable_readings_do_not_alert(server, duration, stats, items):
    """Equality at each threshold and sustained flat swap usage are healthy."""
    sample(monitor_for(server), range(0, duration, 10), items=items, **stats)
    assert levels(server) == []


@pytest.mark.parametrize(("growth", "delay", "level"), [(9, 60, "warning"), (33, 30, "critical")])
def test_r2_swap_growth_uses_a_five_minute_baseline(server, growth, delay, level):
    """R2. Sustained growth within five minutes raises the appropriate swap alert."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 300, 10), swap_used=40 * GIB)
    assert levels(server) == []
    sample(monitor, range(300, 300 + delay, 10), swap_used=(40 + growth) * GIB)
    assert levels(server) == []
    sample(monitor, [300 + delay], swap_used=(40 + growth) * GIB)
    assert levels(server) == [level]


def test_r2_setting_changes_warning_threshold(server):
    """R2/R5. The configured host memory warning threshold controls the detector."""
    server.log.append({"type": "setting", "key": "resource_warn_mem_pct", "value": 20})
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), mem_free=18 * GIB)
    assert levels(server) == ["warning"]


def test_r3_escalates_updates_and_recovers_without_repeated_notices(server):
    """R3. Update sustained episodes, raise escalation, and require two healthy minutes."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), mem_free=13 * GIB, items=[job(900)])
    warning_id = notices(server)[0]["id"]
    sample(monitor, range(70, 101, 10), mem_free=3 * GIB, items=[job(900, rss=14)])
    warning = server.log.board["resource_alerts"][warning_id]
    assert warning["stats"]["mem_free"] == 3 * GIB
    assert levels(server) == ["warning", "critical"]
    critical_id = notices(server)[1]["id"]
    sample(monitor, range(110, 230, 10))
    assert events(server, "resource_alert_resolved") == []
    sample(monitor, [230])
    assert {event["id"] for event in events(server, "resource_alert_resolved")} == {warning_id, critical_id}
    for alert_id in (warning_id, critical_id):
        assert server.log.board["resource_alerts"][alert_id]["resolved_ts"]
        assert server.log.board["user_alerts"][alert_id]["resolved_ts"]
    sample(monitor, range(240, 301, 10), mem_free=13 * GIB)
    assert levels(server) == ["warning", "critical", "warning"]


@pytest.mark.parametrize(
    ("stats", "jobs", "culprit", "pid"),
    [
        ({"mem_free": 13 * GIB}, [job(900, rss=12), job(901, TINY, rss=9)], "builder", 900),
        ({"load_1": 15}, [job(900, rss=20, cpu=40), job(901, TINY, rss=3, cpu=200)], "editor", 901),
    ],
    ids=("memory-by-rss", "load-by-total-cpu"),
)
def test_r3_only_responsible_sessions_receive_episode_notices(server, stats, jobs, culprit, pid):
    """R3. Resource-specific contributors reach the session once and the user once."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), items=jobs, **stats)
    asyncio.run(monitor.deliver())
    sample(monitor, range(70, 111, 10), items=jobs, **stats)
    asyncio.run(monitor.deliver())
    [alert] = notices(server)
    assert [entry["name"] for entry in alert["data"]["sessions"]] == [culprit]
    [tree] = alert["data"]["sessions"][0]["jobs"]
    assert (tree["pid"], tree["command"], tree["mem_bytes"], tree["cpu_pct"]) == (
        pid,
        f"scratch-work-{pid}",
        jobs[0 if pid == 900 else 1]["mem_bytes"],
        jobs[0 if pid == 900 else 1]["cpu_pct"],
    )
    [sent] = server.push_peer.await_args_list
    name, text, meta = sent.args
    assert name == culprit
    assert (meta["kind"], meta["level"]) == ("resource", "warning")
    assert str(pid) in text and "report" in text.lower()


def test_r3_combined_memory_and_load_keep_cpu_only_contributors(server):
    """R3. A session responsible for load qualifies even alongside memory pressure."""
    monitor = monitor_for(server)
    sample(
        monitor,
        range(0, 61, 10),
        mem_free=14 * GIB,
        load_1=14,
        items=[job(900, rss=12, cpu=30), job(901, TINY, rss=3, cpu=200)],
    )
    asyncio.run(monitor.deliver())

    [alert] = notices(server)
    assert {owner["name"] for owner in alert["data"]["sessions"]} == {"builder", "editor"}
    assert {call.args[0] for call in server.push_peer.await_args_list} == {"builder", "editor"}


def test_r3_load_only_alert_resolves_without_memory_reading(server):
    """R3. Missing unrelated memory readings do not prevent confirmed load recovery."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), load_1=15, items=[job(900)])
    [alert] = notices(server)
    sample(monitor, range(70, 190, 10), mem_free=None)
    assert not events(server, "resource_alert_resolved")
    sample(monitor, [190], mem_free=None)
    assert [row["id"] for row in events(server, "resource_alert_resolved")] == [alert["id"]]


def test_r1_remote_pressure_uses_its_own_host_capacity(server):
    """R1–R3. Remote CPU pressure is attributed using that host's cores and jobs."""
    monitor = monitor_for(server)
    host = "sample.example.test"
    sample(
        monitor, [0, 60], interval=60, host=host, load_1=7, cpus=4, items=[job(901, TINY, rss=4, cpu=100, host=host)]
    )
    sample(monitor, range(0, 61, 10), load_1=7)
    [alert] = notices(server)
    assert alert["data"]["host"] == host
    assert alert["data"]["stats"]["cpus"] == 4
    [owner] = alert["data"]["sessions"]
    assert (owner["name"], owner["jobs"][0]["host"]) == ("editor", host)


@pytest.mark.parametrize(
    ("enabled", "stats", "biggest_stoppable", "expected"),
    [
        (False, {"mem_free": 4 * GIB}, True, []),
        (True, {"load_1": 40}, True, []),
        (True, {"mem_free": 4 * GIB}, True, [(902, 7, ASSET)]),
        (True, {"mem_free": 4 * GIB}, False, []),
    ],
    ids=("off-by-default", "load-only", "opted-in-memory", "protected-biggest"),
)
def test_r4_automatic_stop_passes_only_the_biggest_safe_job_to_guarded_stop(
    server, monkeypatch, enabled, stats, biggest_stoppable, expected
):
    """R4. Only opted-in critical memory can stop the largest attributed tree if safe."""
    monitor = monitor_for(server)
    from flotilla.telemetry import processes

    if enabled:
        server.log.append({"type": "setting", "key": "resource_auto_stop", "value": True})
    stopped = []

    async def fake_stop(srv, pid, start, *, expected_session=None):
        stopped.append((pid, start, expected_session))
        assert srv is server
        return {"id": "p-stop", "outcome": "stopped", "pids": [pid]}

    monkeypatch.setattr(processes, "stop_process", fake_stop)
    sample(
        monitor,
        range(0, 31, 10),
        **stats,
        items=[
            job(900, rss=13, cpu=100),
            job(901, rss=12, cpu=90),
            job(902, rss=18, cpu=25, stoppable=biggest_stoppable),
            job(903, None, rss=50, cpu=200),
        ],
    )
    asyncio.run(monitor.deliver())
    assert levels(server) == ["critical"]
    assert stopped == expected
    if expected:
        [row] = server.log.board["resource_alerts"].values()
        assert "automatic stop" in row["stop"].lower()


def test_r4_opted_in_critical_alert_reaches_session_before_stop(server, monkeypatch):
    """R3/R4. A slow automatic stop cannot postpone the critical session notice."""
    monitor = monitor_for(server)
    from flotilla.telemetry import processes

    server.log.append({"type": "setting", "key": "resource_auto_stop", "value": True})
    stopped = []

    async def fake_stop(srv, pid, start, *, expected_session=None):
        stopped.append((pid, start, expected_session))
        [notice] = srv.push_peer.await_args_list
        assert notice.args[0] == "builder"
        assert notice.args[2].get("level") == "critical"
        sample(monitor, range(40, 161, 10))
        return {"id": "p-stop", "outcome": "stopped", "pids": [pid]}

    monkeypatch.setattr(processes, "stop_process", fake_stop)
    sample(monitor, range(0, 31, 10), mem_free=4 * GIB, items=[job(900)])
    asyncio.run(monitor.deliver())

    assert stopped == [(900, 7, ASSET)]
    assert levels(server) == ["critical"]
    [alert] = notices(server)
    assert [row["id"] for row in events(server, "resource_alert_resolved")] == [alert["id"]]


def test_r4_partial_automatic_stop_reports_escalation_refusal(server, monkeypatch):
    """R4. Report a partial stop truthfully when escalation was refused after TERM."""
    monitor = monitor_for(server)
    from flotilla.telemetry import processes

    server.log.append({"type": "setting", "key": "resource_auto_stop", "value": True})
    reason = "a protected process joined the tree before escalation"
    fake_stop = AsyncMock(
        return_value={"id": "p-stop", "outcome": "partial", "pids": [900], "term_pids": [900], "reason": reason}
    )
    monkeypatch.setattr(processes, "stop_process", fake_stop)
    sample(monitor, range(0, 31, 10), mem_free=4 * GIB, items=[job(900)])
    asyncio.run(monitor.deliver())

    fake_stop.assert_awaited_once_with(server, 900, 7, expected_session=ASSET)
    assert levels(server) == ["critical"]
    [notice] = notices(server)
    reported = server.log.board["resource_alerts"][notice["id"]]["stop"]
    assert "partially completed" in reported.lower()
    assert reason in reported


def test_r5_active_episode_and_notification_dedup_survive_event_replay(server, tmp_path):
    """R3/R5. A replayed live episode keeps its identity and per-session delivery."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), mem_free=14 * GIB, items=[job(900)])
    asyncio.run(monitor.deliver())
    [notice] = notices(server)
    assert server.push_peer.await_count == 1
    with scratch_log(tmp_path / "alerts.sqlite") as reopened:
        replayed = SimpleNamespace(log=reopened, push_peer=AsyncMock(return_value=True))
        restored_monitor = monitor_for(replayed)
        sample(restored_monitor, range(70, 171, 10), mem_free=14 * GIB, items=[job(900)])
        asyncio.run(restored_monitor.deliver())
        assert [event["id"] for event in notices(replayed)] == [notice["id"]]
        assert replayed.push_peer.await_count == 0


def test_r3_resource_alert_is_queued_for_telegram_by_default(server, monkeypatch, request):
    """D11, R3: Deliver resource notices to Alerts with the default settings."""
    fake = FakeTelegram()
    request.addfinalizer(fake.close)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", str(CHAT))
    monkeypatch.setenv("FLOTILLA_TELEGRAM_API", fake.url)
    telegram = Telegram(server)
    assert telegram.state["kinds"].get("resource") is True
    telegram.state["linked"] = {"chat_id": CHAT, "user_id": 42, "name": "Alice", "username": "alice"}
    telegram.state["topics"] = TOPICS.copy()
    server.log.append(
        {
            "type": "user_alert",
            "id": "ua-test",
            "kind": "resource",
            "session": ASSET,
            "text": "Warning: builder is consuming host resources.",
            "data": {"level": "warning"},
        }
    )
    [alert] = notices(server)
    telegram.notify(alert)
    [queued] = telegram.queue
    assert queued["method"] == "sendMessage"
    assert queued["params"]["chat_id"] == CHAT
    assert "[resource]" in queued["params"]["text"].lower()
    assert alert["text"] in queued["params"]["text"]

    async def deliver():
        """Drain the queued notice through the fake Bot API."""
        async with asyncio.TaskGroup() as group:
            sender = group.create_task(telegram.send_queue())
            async with asyncio.timeout(5):
                while not fake.delivered:
                    await asyncio.sleep(0.01)
            sender.cancel()

    asyncio.run(deliver())
    [(params, _)] = fake.delivered
    assert (params["chat_id"], params.get("message_thread_id")) == (CHAT, 303)


def test_resource_mode_off_suppresses_and_resolves_open_episodes(server):
    """Global resource_mode='off' prevents new alerts, disarms stops, and resolves open episodes."""
    monitor = monitor_for(server)
    sample(monitor, range(0, 61, 10), mem_free=10 * GIB)
    assert levels(server) == ["warning"]

    server.log.append({"type": "setting", "key": "resource_mode", "value": "off"})
    monitor.apply_settings()
    assert monitor.open == {}
    assert all(row["resolved_ts"] is not None for row in server.log.board["resource_alerts"].values())
    assert monitor.ready == set()
    assert monitor.stop_targets == {}

    # Further critical samples while Off do not open alerts or deliver peer notices.
    sample(monitor, range(70, 141, 10), mem_free=2 * GIB, load_1=40.0)
    assert monitor.open == {}
    asyncio.run(monitor.deliver())
    assert server.push_peer.await_count == 0

    # Turning back to Alert only resumes normal detection cleanly.
    server.log.append({"type": "setting", "key": "resource_mode", "value": "alert"})
    monitor.apply_settings()
    sample(monitor, range(150, 181, 10), mem_free=2 * GIB)
    assert "critical" in levels(server)


def test_resource_mode_auto_stop_and_legacy_sync_across_replay(server, tmp_path):
    """resource_mode and legacy resource_auto_stop stay synced through event log replay."""
    server.log.append({"type": "setting", "key": "resource_mode", "value": "auto_stop"})
    assert server.log.board["settings"]["resource_auto_stop"] is True

    server.log.append({"type": "setting", "key": "resource_mode", "value": "off"})
    assert server.log.board["settings"]["resource_auto_stop"] is False
    # Legacy resource_auto_stop=False while Off does not re-enable alerts.
    server.log.append({"type": "setting", "key": "resource_auto_stop", "value": False})
    assert server.log.board["settings"]["resource_mode"] == "off"

    server.log.append({"type": "setting", "key": "resource_auto_stop", "value": True})
    assert server.log.board["settings"]["resource_mode"] == "auto_stop"

    with scratch_log(tmp_path / "alerts.sqlite") as replayed:
        assert replayed.board["settings"]["resource_mode"] == "auto_stop"
        assert replayed.board["settings"]["resource_auto_stop"] is True


def test_individual_threshold_null_disables_only_that_rule_and_resolves_sole_episode(server):
    """Setting a threshold to None disables that rule without affecting other enabled rules."""
    monitor = monitor_for(server)
    # Trigger a load-only warning first.
    sample(monitor, range(0, 61, 10), load_1=20.0)
    assert levels(server) == ["warning"]
    [episode] = server.log.board["resource_alerts"].values()
    assert episode["reasons"] == ["load"]

    # Disabling warning load immediately resolves the load-only episode.
    server.log.append({"type": "setting", "key": "resource_warn_load", "value": None})
    monitor.apply_settings()
    assert monitor.open == {}
    assert episode["resolved_ts"] is not None

    # Continued high load stays silent, while low memory still raises a warning.
    sample(monitor, range(70, 131, 10), load_1=20.0)
    assert monitor.open == {}
    sample(monitor, range(140, 201, 10), load_1=20.0, mem_free=10 * GIB)
    assert levels(server) == ["warning", "warning"]
    assert list(monitor.open) == [(None, "warning")]
    open_ep = next(row for row in server.log.board["resource_alerts"].values() if row["resolved_ts"] is None)
    assert open_ep["reasons"] == ["memory"]


def test_settings_api_validates_resource_mode_and_nullable_thresholds(tmp_path, monkeypatch):
    """POST /api/settings accepts resource_mode and null thresholds, and rejects conflicts/zero."""
    from test_overdue_actions import _make_app
    from test_starred import AUTH

    headers = {"Origin": "http://testserver"}
    srv, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        resp = client.post(
            "/api/settings",
            json={"resource_mode": "off", "resource_warn_load": None, "resource_critical_load": None},
            auth=AUTH,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["resource_mode"] == "off"
        assert body["resource_auto_stop"] is False
        assert body["resource_warn_load"] is None
        assert body["resource_critical_load"] is None

        # Switching to auto_stop syncs resource_auto_stop=True.
        resp = client.post(
            "/api/settings", json={"resource_mode": "auto_stop", "resource_warn_load": 2.5}, auth=AUTH, headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["resource_mode"] == "auto_stop"
        assert resp.json()["resource_auto_stop"] is True
        assert resp.json()["resource_warn_load"] == 2.5

        # Contradictory resource_mode + resource_auto_stop is rejected.
        bad = client.post(
            "/api/settings", json={"resource_mode": "off", "resource_auto_stop": True}, auth=AUTH, headers=headers
        )
        assert bad.status_code == 422

        # 0 is still rejected (null is off).
        zero = client.post("/api/settings", json={"resource_warn_load": 0}, auth=AUTH, headers=headers)
        assert zero.status_code == 422
    finally:
        srv.log.db.close()
