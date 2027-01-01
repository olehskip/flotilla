"""Daily tooling audit, from normalized transcripts through persisted reports."""

import asyncio
import json
import math
import re
import stat
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from _telemetry_fixtures import session_new
from board_fixtures import (
    T0,
    assistant,
    at,
    parse_ts,
    text,
    tool_result,
    tool_use,
    usage,
    user_prompt,
)
from ctl_fixtures import post
from inproc_fixtures import inproc as _inproc

from flotilla.drivers import DEFAULT_DRIVER, DRIVERS
from flotilla.log import fold
from flotilla.telemetry.daily_retro import collect

inproc = _inproc
NOW = parse_ts(T0).timestamp()
DEFAULTS = {
    "retro_enabled": False,
    "retro_time": "08:00",
    "retro_hours": 24,
    "retro_synthesis": False,
    "retro_driver": "",
    "retro_model": "",
    "retro_telegram": False,
}


def audit(rows=(), events=(), driver="claude", **others):
    """Fold real session events and pass single-use transcript iterators."""
    streams = {"alpha": iter(rows), **others}
    starts = [
        dict(
            session_new(name, f"id-{name}", at(T0, -90000)), driver=driver, agent=driver
        )
        for name in streams
    ]
    history = [*starts, *events]
    return collect(fold(history), iter(history), streams, now=NOW)


def call(i, command, name="Bash", field="command"):
    """Build a distinct tool call at the given offset."""
    return assistant(
        at(T0, i), str(i), [tool_use(str(i), name, {field: command})], usage(0, 0, 0, 0)
    )


def run_events(name="ingest", count=3):
    """Reuse a tracked run id and replay its outcome for each registration."""
    events = []
    for i in range(count):
        offset = 10 * i - 40
        events.append(
            {
                "type": "run_track",
                "session": "id-alpha",
                "id": "r1",
                "name": name,
                "pid": None,
                "log": "/tmp/PRIVATE_LOG",
                "stall_minutes": 5,
                "ts": at(T0, offset),
            }
        )
        for j in (1, 2):
            events.append(
                {
                    "type": "run_state",
                    "id": "r1",
                    "state": "failed",
                    "outcome": "Connection refused at 10.77.22.91",
                    "last_lines": ["PRIVATE_LINE"],
                    "ts": at(T0, offset + j),
                }
            )
    return events


def test_empty_report():
    """D1. Omit proposals and unused categories when there is no evidence."""
    report = collect(fold([]), [], {}, now=NOW)
    assert report["summary"]["sessions"] == 0
    assert report["sessions"] == {}
    assert report["findings"] == []
    assert report["summary"]["cache_hit_ratio"] is None
    for heading in (
        "MCP tools/scripts",
        "Workspace harness rules",
        "Flotilla fixes",
        "Workflow / Prompt / Harness",
        "Tooling / Scripts / MCP",
        "Flotilla / Infra",
    ):
        assert not re.search(
            r"^#+ .*" + re.escape(heading), report["markdown"], re.MULTILINE
        )


def test_closed_window():
    """D2. Include both endpoints and ignore damage in another stream."""
    report = audit(
        [call(i, "ls") for i in (-86401, -86400, 0, 1)],
        broken=[{}, {"timestamp": "invalid"}],
    )
    assert (
        report["sessions"]["alpha"]["tool_calls"]
        == report["summary"]["tool_calls"]
        == 2
    )
    assert report["summary"]["cache_hit_ratio"] is None


@pytest.mark.parametrize(
    "driver,name,field",
    [
        *[
            (driver, "Bash", "command")
            for driver in ("claude", "codex", "antigravity", "opencode")
        ],
        ("antigravity", "command", "CommandLine"),
    ],
)
@pytest.mark.parametrize("failed", [True, False])
def test_command_loop(driver, name, field, failed):
    """D3. Count a command loop only for matching failed results."""
    rows = []
    for i in (-6, -4, -2):
        result = tool_result(at(T0, i + 1), str(i))
        result["message"]["content"][0]["is_error"] = failed
        rows.extend([call(i, "rg needle src", name, field), result])
    report = audit(rows, driver=driver)
    metrics = report["sessions"]["alpha"]
    assert (metrics["tool_calls"], metrics["raw_searches"]) == (3, 3)
    assert (metrics["failed_tools"], metrics["command_loops"]) == (
        (3, 1) if failed else (0, 0)
    )
    if failed:
        assert any(
            f["session"] == "alpha" and re.search(r"\d", json.dumps(f["evidence"]))
            for f in report["findings"]
        )


def test_repeated_error():
    """D3. Preserve three repeated errors across a clear."""
    report = audit(
        events=[
            {
                "type": "session_error",
                "name": "alpha",
                "text": value,
                "ts": at(T0, i - 3),
            }
            for i, value in enumerate(["failed task"] * 3 + [None])
        ]
    )
    assert report["sessions"]["alpha"]["turn_errors"] == 3
    assert any(
        f["session"] == "alpha" and "error" in f["kind"].lower()
        for f in report["findings"]
    )


def test_usage_once():
    """D4. Count repeated usage on a single assistant message once."""
    report = audit(
        [
            assistant(at(T0, i), "msg", [text("answer")], usage(10, 0, 10, 80))
            for i in (-2, -1)
        ]
    )
    for m in (report["sessions"]["alpha"], report["summary"]):
        assert (m["cache_read"], m["cache_creation"], m["cache_hit_ratio"]) == (
            80,
            10,
            0.8,
        )


def test_cold_wake():
    """D4. Flag a cold cache creation spike after an idle hour."""
    report = audit(
        [
            assistant(at(T0, -3601), "first", [text("a")], usage(10, 1, 0, 80)),
            assistant(T0, "next", [text("b")], usage(10, 1, 50000, 0)),
        ]
    )
    assert report["sessions"]["alpha"]["cold_wakes"] == 1
    assert any(
        f["session"] == "alpha" and re.search("cold|cache", f["kind"], re.IGNORECASE)
        for f in report["findings"]
    )


def test_high_usage():
    """D5. Keep total tokens without warning solely on cumulative volume."""
    report = audit(
        [
            assistant(at(T0, i), str(i), [text("a")], usage(1000, 0, 0, 9000))
            for i in range(-100, 0)
        ]
    )
    assert report["summary"]["tokens"] == 1000000
    assert report["findings"] == []


def test_compacts():
    """D5. Retain both compaction boundaries without assuming a Safe failure."""
    report = audit(
        events=[
            {
                "type": "session_compaction",
                "session": "id-alpha",
                "conversation": "new",
                "index": i,
                "auto": i == 0,
                "pre_tokens": 12345 + i,
                "post_tokens": None if i == -1 else 2345,
                "ts": at(T0, i),
            }
            for i in (-1, 0)
        ]
    )
    metrics = report["sessions"]["alpha"]
    assert (metrics["safe_compacts"], metrics["native_compacts"]) == (1, 1)
    evidence = json.dumps([metrics, report["findings"]])
    for n in (12344, 12345, 2345):
        assert re.search(rf"\b{n}\b", evidence)
    assert "auto" in evidence and "true" in evidence
    assert not any("fail" in f["kind"].lower() for f in report["findings"])


def test_missing_handoff():
    """D5. Surface a recorded missing handoff."""
    report = audit(
        events=[
            {
                "type": "session_conversation",
                "name": "alpha",
                "session_id": "new",
                "reason": "compact",
                "compact": "missing",
                "compact_reason": "no summary",
                "ts": T0,
            }
        ]
    )
    assert any(
        f["session"] == "alpha" and "handoff" in json.dumps(f).lower()
        for f in report["findings"]
    )


def test_mcp_counts():
    """D6. Count search and coordination tools separately."""
    tools = [
        "mcp__codebase-memory-mcp__search_graph",
        "mcp__flotilla__watch",
        "mcp__flotilla__ask_user",
        "mcp__flotilla__delegate",
    ]
    metrics = audit([call(i - 4, "", name) for i, name in enumerate(tools)])[
        "sessions"
    ]["alpha"]
    assert [metrics[k] for k in ("code_searches", "watches", "asks", "delegates")] == [
        1,
        1,
        1,
        1,
    ]


def test_search_and_poll_recommendations():
    """D8. Suggest watch for polling and ignore five incidental searches."""
    report = audit(
        [
            call(i - 10, cmd)
            for i, cmd in enumerate(["grep -R needle src"] * 5 + ["git status"] * 5)
        ]
    )
    assert (report["summary"]["raw_searches"], report["summary"]["polls"]) == (5, 5)
    assert not re.search(
        "codebase.memory|search_graph|search_code", report["markdown"], re.IGNORECASE
    )
    assert "watch" in report["markdown"].lower()


def test_run_ownership():
    """D7. Attribute state changes through a track outside the window exactly once."""
    report = audit(
        events=[
            {
                "type": "run_track",
                "session": "id-alpha",
                "id": "r1",
                "name": "build",
                "pid": None,
                "log": "/tmp/example",
                "stall_minutes": 5,
                "ts": at(T0, -87000),
            },
            {"type": "run_state", "id": "r1", "state": "stalled", "ts": at(T0, -4)},
            {"type": "run_state", "id": "r1", "state": "failed", "ts": at(T0, -3)},
            {
                "type": "overdue_reminded",
                "to": "alpha",
                "ids": ["m1"],
                "ts": at(T0, -2),
            },
            {
                "type": "refused",
                "from": "alpha",
                "to": "beta",
                "kind": "tell",
                "text": "update",
                "reason": "blocked",
                "ts": T0,
            },
        ],
        beta=[call(-1, "ls")],
    )
    for m in (report["sessions"]["alpha"], report["summary"]):
        assert [
            m[k] for k in ("stalled_runs", "failed_runs", "overdue", "refused")
        ] == [1, 1, 1, 1]
    assert report["summary"]["tool_calls"] == 1


def test_settings(inproc):
    """D1. Replay all seven settings including accepted range endpoints."""
    inproc.start_server()
    initial = inproc.get_json("/api/settings")
    assert {key: initial[key] for key in DEFAULTS if key in initial} == DEFAULTS
    assert (
        post(inproc, "/api/settings", {"retro_time": "00:00", "retro_hours": 1})[0]
        == 200
    )
    patch = {
        "retro_enabled": True,
        "retro_time": "23:59",
        "retro_hours": 168,
        "retro_synthesis": True,
        "retro_driver": "codex",
        "retro_model": "example",
        "retro_telegram": True,
    }
    assert post(inproc, "/api/settings", patch)[0] == 200
    inproc.stop_server()
    inproc.start_server()
    replay = inproc.get_json("/api/settings")
    assert {key: replay[key] for key in DEFAULTS} == patch


@pytest.mark.parametrize(
    "patch",
    [
        {"retro_time": "24:00"},
        {"retro_driver": "missing"},
        {"retro_hours": 0},
        {"retro_hours": 169},
    ],
)
def test_bad_settings(inproc, patch):
    """D1. Reject invalid schedule settings."""
    inproc.start_server()
    assert post(inproc, "/api/settings", patch)[0] == 422


@pytest.mark.parametrize("hours", [0, 169])
def test_bad_override(inproc, hours):
    """D8. Reject out-of-range manual windows."""
    inproc.start_server()
    assert post(inproc, "/api/retro/run", {"hours": hours})[0] == 422


def test_history(inproc):
    """D11. Persist distinct private reports, preserving configured hours and reverse order."""
    inproc.start_server()
    assert inproc.http("/api/retro")[0] == 200
    assert inproc.get_json("/api/retro") == {"reports": []}
    assert post(inproc, "/api/settings", {"retro_hours": 12})[0] == 200
    reports = []
    for payload, hours in (({}, 12), ({"hours": 1}, 1)):
        status, report = post(inproc, "/api/retro/run", payload)
        assert status == 200
        assert report.get("schema_version") == 2
        assert report["hours"] == hours and report["scheduled"] is False
        for ext in ("json", "md"):
            path = inproc.state / "retro" / f"{report['id']}.{ext}"
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            data = path.read_text()
            if ext == "json":
                assert json.loads(data) == report
            else:
                assert data == report["markdown"]
        reports.append(report)
    assert reports[0]["id"] != reports[1]["id"]
    inproc.stop_server()
    inproc.start_server()
    assert inproc.get_json("/api/settings")["retro_hours"] == 12
    history = inproc.get_json("/api/retro")["reports"]
    assert [(r["id"], r["summary"]) for r in history] == [
        (r["id"], r["summary"]) for r in reversed(reports)
    ]
    for report in reports:
        assert inproc.get_json("/api/retro/" + report["id"]) == report
    for bad in ("unknown", "..%5Cpasswd"):
        assert inproc.http("/api/retro/" + bad)[0] == 404


def test_daily_slot(inproc):
    """D11. Persist the daily slot across restarts without consuming it manually."""
    inproc.start_server()
    assert hasattr(inproc._server, "retro")
    due = datetime(2026, 11, 15, 8)

    def tick(now):
        """Check the persisted schedule after one clock sample."""
        asyncio.run(inproc._server.retro.tick(now))
        return sorted(r["scheduled"] for r in inproc.get_json("/api/retro")["reports"])

    assert tick(due) == []
    assert post(inproc, "/api/settings", {"retro_enabled": True})[0] == 200
    assert tick(due - timedelta(minutes=1)) == []
    asyncio.run(inproc._server.retro.run(now=due))
    assert tick(due) == [False, True]
    assert tick(due + timedelta(minutes=1)) == [False, True]
    inproc.stop_server()
    inproc.start_server()
    assert tick(due + timedelta(hours=6)) == [False, True]
    assert tick(due + timedelta(days=1)) == [False, True, True]
    for entry in inproc.get_json("/api/retro")["reports"]:
        assert inproc.get_json("/api/retro/" + entry["id"]).get("schema_version") == 2


@pytest.mark.parametrize("selected", ["codex", ""])
def test_private_synthesis(inproc, monkeypatch, selected):
    """D7, D10. Prioritize metrics read-only and deliver one sanitized summary."""
    inproc.start_server()
    server = inproc._server
    assert hasattr(server, "retro")
    telegram = Mock(enabled=True, state={"linked": {"chat_id": 123}})
    telegram.muted_until.return_value = None
    server.retro.telegram = telegram
    client = Mock(
        run_turn=AsyncMock(
            return_value={"status": "done", "answer": "Prioritize tooling."}
        )
    )
    factory = Mock(return_value=client)
    for driver in DRIVERS.values():
        monkeypatch.setattr(driver, "delegate_client", Mock(return_value=client))
    monkeypatch.setattr(DRIVERS[selected or DEFAULT_DRIVER], "delegate_client", factory)
    server.log.append(session_new("alpha", "id-alpha", at(T0, -60)))
    server.log.append(session_new("broken", "id-broken", at(T0, -60)))
    server.log.append(session_new("missing", "id-missing", at(T0, -60)))
    for event in run_events():
        server.log.append(event)
    rows = [user_prompt(at(T0, -30), "PRIVATE_PROMPT API_KEY=samplekey9087")]
    for i in (-6, -4, -2):
        result = tool_result(at(T0, i + 1), str(i))
        result["message"]["content"][0].update(
            is_error=True, content="PRIVATE_OUTPUT Bearer sampletoken987"
        )
        rows.extend(
            [
                call(i, "curl https://demo:samplepw987@example.invalid/PRIVATE_INPUT"),
                result,
            ]
        )
        server.log.append(
            {
                "type": "session_error",
                "name": "alpha",
                "text": "PRIVATE_ERROR DB_PASSWORD=samplepass987",
                "ts": at(T0, i),
            }
        )
    path = inproc.transcript("id-alpha-conv")
    path.parent.mkdir(parents=True, exist_ok=True)
    inproc.transcript("id-broken-conv").write_text("invalid json\n")
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    now = datetime.fromtimestamp(NOW)
    baseline = asyncio.run(server.retro.run(now=now))
    assert baseline["synthesized"] is False
    for driver in DRIVERS.values():
        driver.delegate_client.assert_not_called()
    telegram.enqueue.assert_not_called()
    patch = {
        "retro_synthesis": True,
        "retro_telegram": True,
        "retro_driver": selected,
        "retro_model": "selected" if selected else "",
        "delegate_models": {DEFAULT_DRIVER: "fallback"},
    }
    assert post(inproc, "/api/settings", patch)[0] == 200
    report = asyncio.run(server.retro.run(now=now))
    assert report["summary"]["failed_tools"] == 3
    assert report["synthesized"] is True and "Prioritize tooling." in report["markdown"]
    factory.assert_called_once()
    options = factory.call_args.kwargs
    assert options["model"] == ("selected" if selected else "fallback")
    assert (
        getattr(options.get("policy"), "access", None) or options.get("access")
    ) == "read"
    client.run_turn.assert_awaited_once()
    args, kwargs = client.run_turn.await_args
    prompt = args[0] if args else kwargs["prompt"]
    timeout = args[1] if len(args) > 1 else kwargs["timeout_seconds"]
    assert math.isfinite(timeout) and timeout > 0
    telegram.enqueue.assert_called_once()
    args, kwargs = telegram.enqueue.call_args
    payload = args[1] if len(args) > 1 else kwargs["params"]
    assert payload["chat_id"] == 123 and 0 < len(payload["text"]) <= 4096
    for value in (
        "PRIVATE_",
        "sampletoken987",
        "samplepw987",
        "samplekey9087",
        "samplepass987",
        "10.77.22.91",
    ):
        assert value not in str(
            (options, client.run_turn.await_args, payload, report, baseline)
        )
    assert "alpha" not in payload["text"]
    assert "ingest" not in payload["text"]
    assert "ingest" in prompt and "connection refused" in prompt.lower().replace(
        "_", " "
    )
    assert re.search(r"3.{1,12}5|three.{1,12}five", prompt, re.IGNORECASE)
    offset = prompt.index("{")
    data, _ = json.JSONDecoder().raw_decode(prompt[offset:])
    assert isinstance(data, dict)
    for key in (
        "sessions",
        "findings",
        "uncached_tokens",
        "cache_bust_tokens",
        "cold_wake_tokens",
    ):
        assert key in json.dumps(data)


@pytest.mark.parametrize(
    "outcome",
    [
        TimeoutError(),
        {"status": "failed", "answer": "unsafe"},
        {"status": "done", "answer": ""},
        None,
    ],
)
def test_synthesis_fallback(inproc, monkeypatch, outcome):
    """D10. Preserve deterministic output on missing capability, timeout, failure or empty output."""
    inproc.start_server()
    server = inproc._server
    assert hasattr(server, "retro")
    now = datetime.fromtimestamp(NOW)
    baseline = asyncio.run(server.retro.run(now=now))
    if outcome is None:
        monkeypatch.setattr(DRIVERS[DEFAULT_DRIVER], "DELEGATE_SUPPORTED", False)
    else:
        turn = (
            AsyncMock(side_effect=outcome)
            if isinstance(outcome, Exception)
            else AsyncMock(return_value=outcome)
        )
        monkeypatch.setattr(
            DRIVERS[DEFAULT_DRIVER],
            "delegate_client",
            Mock(return_value=Mock(run_turn=turn)),
        )
    assert (
        post(
            inproc, "/api/settings", {"retro_synthesis": True, "retro_telegram": True}
        )[0]
        == 200
    )
    report = asyncio.run(server.retro.run(now=now))
    assert report["synthesized"] is False
    assert report["markdown"] == baseline["markdown"]
    assert inproc.get_json("/api/retro/" + report["id"]) == report


def test_cli(flotilla):
    """D11. Print Markdown or the complete JSON report with board defaults."""
    flotilla.start_server()
    md = flotilla.cli("retro", "--hours", "1")
    assert md.returncode == 0, md.stderr
    latest = flotilla.get_json("/api/retro")["reports"][0]
    saved = flotilla.get_json("/api/retro/" + latest["id"])
    assert saved["hours"] == 1
    assert md.stdout.rstrip() == saved["markdown"].rstrip()
    assert post(flotilla, "/api/settings", {"retro_hours": 7})[0] == 200
    result = flotilla.cli("retro", "--json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report.get("schema_version") == 2
    assert report["hours"] == 7
    assert report == flotilla.get_json("/api/retro/" + report["id"])


def test_scan_off_loop(inproc, monkeypatch):
    """D12. Observe collection executing inside asyncio.to_thread."""
    import sys

    inproc.start_server()
    assert hasattr(inproc._server, "retro")
    calls = []
    original = asyncio.to_thread

    async def observe(fn, *args, **kwargs):
        """Profile worker execution while preserving real thread dispatch."""

        def worker():
            """Record collector calls in this worker thread only."""
            previous = sys.getprofile()

            def record(frame, event, arg):
                """Identify the public collector without replacing it."""
                if event == "call" and frame.f_code is collect.__code__:
                    calls.append(True)

            sys.setprofile(record)
            try:
                return fn(*args, **kwargs)
            finally:
                sys.setprofile(previous)

        return await original(worker)

    monkeypatch.setattr(asyncio, "to_thread", observe)
    asyncio.run(inproc._server.retro.run())
    assert calls == [True]


def test_repeated_run_registration():
    """D7. Count each failed registration once even when the run ID is reused."""
    events = []
    for offset in (-60, -30):
        events.append(
            {
                "type": "run_track",
                "session": "id-alpha",
                "id": "r1",
                "name": "build",
                "pid": None,
                "log": "/tmp/example",
                "stall_minutes": 5,
                "ts": at(T0, offset),
            }
        )
        events.extend(
            {"type": "run_state", "id": "r1", "state": "failed", "ts": at(T0, i)}
            for i in (offset + 1, offset + 2)
        )
    report = audit(events=events)
    assert report["sessions"]["alpha"]["failed_runs"] == 2
    assert report["summary"]["failed_runs"] == 2


def test_transcript_recovers_after_oversized_integer(inproc):
    """D2. Count valid records after a JSON integer exceeds the decoder limit."""
    inproc.start_server()
    server = inproc._server
    assert hasattr(server, "retro")
    server.log.append(session_new("alpha", "id-alpha", at(T0, -60)))
    path = inproc.transcript("id-alpha-conv")
    path.parent.mkdir(parents=True, exist_ok=True)
    damaged = '{"value":' + "9" * 5000 + "}"
    path.write_text(damaged + "\n" + json.dumps(call(-1, "ls")) + "\n")
    report = asyncio.run(server.retro.run(now=datetime.fromtimestamp(NOW)))
    assert report["sessions"]["alpha"]["tool_calls"] == 1
    assert report["summary"]["tool_calls"] == 1


def test_high_observed_spend():
    """D4. Flag the reported cost even when token volume is low."""
    sample = dict(usage(10, 1, 0, 0), cost_usd=100.0)
    report = audit([assistant(T0, "paid", [text("answer")], sample)])
    assert report["sessions"]["alpha"]["cost_usd"] == 100
    assert report["summary"]["cost_usd"] == 100
    assert any(
        f["session"] == "alpha" and f["kind"] == "cost_usd" for f in report["findings"]
    )


def test_early_compact():
    """D5. Flag automatic native compaction at 10000 tokens."""
    report = audit(
        events=[
            {
                "type": "session_compaction",
                "session": "id-alpha",
                "conversation": "new",
                "index": 0,
                "auto": True,
                "pre_tokens": 10000,
                "post_tokens": 2000,
                "ts": T0,
            }
        ]
    )
    assert any(
        f["session"] == "alpha" and f["kind"] == "early_compacts"
        for f in report["findings"]
    )


def test_failed_compact():
    """D5. Surface a single explicit compaction failure."""
    report = audit(
        events=[
            {
                "type": "session_error",
                "name": "alpha",
                "text": "Compaction failed",
                "ts": T0,
            }
        ]
    )
    assert any(
        f["session"] == "alpha" and f["kind"] == "failed_compacts"
        for f in report["findings"]
    )


def test_history_across_clock_change(inproc):
    """D8. List reports by elapsed time when the local clock moves back."""
    inproc.start_server()
    server = inproc._server
    assert hasattr(server, "retro")
    earlier = datetime.fromisoformat("2026-10-25T03:59:00+03:00")
    later = datetime.fromisoformat("2026-10-25T03:01:00+02:00")
    first = asyncio.run(server.retro.run(now=earlier))
    second = asyncio.run(server.retro.run(now=later))
    inproc.stop_server()
    inproc.start_server()
    history = inproc.get_json("/api/retro")["reports"]
    assert [r["id"] for r in history] == [second["id"], first["id"]]


def test_unattributed_refused_and_forgotten_session_events():
    """Ignore None senders on refused events and merge forgotten session metrics under one name."""
    report = collect(
        {"sessions": {}, "runs": {}},
        [
            {"type": "session_new", "id": "id-gone", "name": "gone", "ts": at(T0, -60)},
            {
                "type": "session_error",
                "name": "gone",
                "text": "boom",
                "ts": at(T0, -30),
            },
            {
                "type": "session_compaction",
                "session": "id-gone",
                "conversation": "c1",
                "index": -1,
                "auto": False,
                "pre_tokens": 120000,
                "post_tokens": 20000,
                "ts": at(T0, -20),
            },
            {"type": "session_forget", "name": "gone", "ts": at(T0, -10)},
            {
                "type": "refused",
                "from": None,
                "to": "gone",
                "kind": "info",
                "text": "hi",
                "reason": "no edge",
                "ts": T0,
            },
        ],
        {},
        now=NOW,
    )
    assert list(report["sessions"]) == ["gone"]
    assert report["summary"]["sessions"] == 1
    assert report["sessions"]["gone"]["turn_errors"] == 1
    assert report["sessions"]["gone"]["safe_compacts"] == 1
    assert report["summary"]["refused"] == 0


def test_cold_wake_after_idle_hour_does_not_double_count_cache_bust():
    """A cold wake after an idle hour resets warm state instead of also flagging cache_busts."""
    report = audit(
        [
            assistant(at(T0, -3601), "m1", [text("warm")], usage(10, 1, 0, 80)),
            assistant(T0, "m2", [text("cold")], usage(10, 1, 50_000, 0)),
        ]
    )
    assert report["sessions"]["alpha"]["cold_wakes"] == 1
    assert report["sessions"]["alpha"]["cache_busts"] == 0
    assert not any(f["kind"] == "cache_busts" for f in report["findings"])
