"""Model catalogs reported by the drivers and kept on the board (M1–M4)."""

import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from acp_fake import acp_config, acp_dir, acp_sid_of, install_acp_fake
from codex_fake import install_codex_fake, requests
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, ctl, events_of, post  # noqa: F401
from flotilla.log import EventLog
from flotilla.sdk import RunnerLink
from night_helpers import seed_events
from sdk_fixtures import sdk_new
from test_usage_refresh_time import HAS_NODE_TS, SRC, _run_node

AGY = {
    "models": [
        {"id": "gemini-2.5-pro", "name": "Gemini Pro"},
        {"id": "gemini-2.5-flash", "name": "Gemini Flash"},
        {"id": "claude-opus-4-6", "name": "Claude Opus"},
    ],
    "default": "gemini-2.5-pro",
}
CODEX = {
    "models": [
        {"id": "test-balanced", "name": "Test Balanced"},
        {"id": "test-small", "name": "Test Small"},
    ],
    "default": "test-balanced",
}
CLAUDE = {
    "models": [
        {"id": "default", "name": "Default (recommended)"},
        {"id": "sonnet", "name": "Sonnet"},
    ],
    "default": "default",
}


def wait_for_catalog(ctl, driver, expected):
    """Wait for a live driver to publish the catalog through the board."""
    board = ctl.wait_board(
        lambda value: value.get("driver_models", {}).get(driver) == expected, timeout=6
    )
    assert board.get("driver_models", {}).get(driver) == expected


def model_events(ctl):
    """Read the recorded model events as payloads in sequence order."""
    events = events_of(ctl, "driver_models")
    for event in events:
        assert type(event.get("reported_ns")) is int and event["reported_ns"] > 0
    return [
        {key: value for key, value in event.items() if key not in {"ts", "reported_ns"}}
        for event in events
    ]


def install_model_codex(ctl, monkeypatch):
    """Keep the fake executable and its configuration under the test home."""
    monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    install_codex_fake(ctl)


@pytest.mark.parametrize(
    ("driver", "expected"), [("antigravity", AGY), ("codex", CODEX), ("claude", CLAUDE)]
)
@needs_screen
def test_driver_catalog_is_reported_by_session_start(ctl, monkeypatch, driver, expected):
    """M1/M2. Native model catalogs reach the board with names and the default ID."""
    if driver == "antigravity":
        install_acp_fake(ctl)
    elif driver == "codex":
        install_model_codex(ctl, monkeypatch)
    else:
        (ctl.out / "claude_models.json").write_text(json.dumps([
            {"value": "default", "resolvedModel": "test-native", "displayName": "Default (recommended)"},
            {"value": "sonnet", "resolvedModel": "test-sonnet", "displayName": "Sonnet"},
        ]))

    ctl.start_server()
    sdk_new(ctl, "--driver", driver)
    wait_for_catalog(ctl, driver, expected)
    assert model_events(ctl) == [{"type": "driver_models", "driver": driver, **expected}]


@needs_screen
def test_report_on_resume_replaces_catalog_without_logging_duplicates(ctl):
    """M1/M2. Dedup identical catalogs and preserve the default on a non-default session resume."""
    install_acp_fake(ctl)
    ctl.start_server()
    name, sid = sdk_new(ctl, "--driver", "antigravity", "--model", "gemini-2.5-flash")
    previous_model = acp_dir(ctl, acp_sid_of(ctl, sid)) / "model"
    assert wait_for(lambda: previous_model.exists() and previous_model.read_text() == "gemini-2.5-flash", 6)
    wait_for_catalog(ctl, "antigravity", AGY)

    sdk_new(ctl, "--driver", "antigravity")
    status, result = post(ctl, f"/api/sessions/{name}/stop", timeout=30)
    assert status == 200, result
    assert ctl.wait_session(name, {"running": False})["running"] is False
    acp_config(ctl, available_models=[
        {"modelId": "gemini-2.5-pro", "name": "Current Gemini"},
        {"modelId": "gemini-2.5-flash", "name": "Gemini Flash"},
    ])
    resumed = cli(ctl, "resume", name, timeout=30)
    assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)

    updated = {
        "models": [
            {"id": "gemini-2.5-pro", "name": "Current Gemini"},
            {"id": "gemini-2.5-flash", "name": "Gemini Flash"},
        ],
        "default": "gemini-2.5-pro",
    }
    wait_for_catalog(ctl, "antigravity", updated)
    assert model_events(ctl) == [
        {"type": "driver_models", "driver": "antigravity", **catalog}
        for catalog in (AGY, updated)
    ]


def test_replayed_catalogs_are_available_without_running_a_driver(ctl):
    """M2. Reopening the event log retains only the latest catalog per driver."""
    revised = {"models": [{"id": "new-default", "name": "Replacement"}], "default": None}
    seed_events(ctl, [
        {"ts": f"2026-01-01T00:00:0{index}Z", "type": "driver_models", "driver": driver, **catalog}
        for index, (driver, catalog) in enumerate(
            [("antigravity", AGY), ("codex", CODEX), ("antigravity", revised)]
        )
    ])
    ctl.start_server()
    ctl.stop_server()
    ctl.start_server()
    board = ctl.board()
    assert board["sessions"] == {}
    assert board.get("driver_models") == {"antigravity": revised, "codex": CODEX}


def test_newer_identical_catalog_blocks_stale_report_after_restart(tmp_path):
    """M2. A newer unchanged report advances freshness without duplicating the catalog event."""
    db_path = tmp_path / "events.sqlite"
    sid = "privacy-test-session"
    stale = {"models": [{"id": "stale", "name": "Stale"}], "default": "stale", "reported_ns": 200}

    def report(log, payload):
        """Pass a runner announcement through the normal catalog receiver."""
        link = SimpleNamespace(server=SimpleNamespace(log=log), session_id=sid)
        receive = getattr(RunnerLink, "take_models", None)
        assert callable(receive), "runner link cannot receive model reports"
        receive(link, payload)

    log = EventLog(db_path)
    with closing(log.db):
        log.append({
            "ts": "2026-01-01T00:00:00Z", "type": "session_new", "id": "board-session",
            "name": "w1", "agent": "codex", "driver": "codex", "kind": "sdk",
            "screen": "flotilla_w1", "dir": str(tmp_path), "session_id": sid, "role": "worker",
        })
        report(log, {**CODEX, "reported_ns": 100})
        after_first_catalog = len(log.events)
        for reported_ns in (300, 350, 375):
            report(log, {**CODEX, "reported_ns": reported_ns})
        assert len(log.events) - after_first_catalog <= 1
        report(log, {**stale, "reported_ns": 360})
        assert log.board["driver_models"]["codex"] == CODEX

    replayed = EventLog(db_path)
    with closing(replayed.db):
        report(replayed, stale)
        assert replayed.board["driver_models"]["codex"] == CODEX
        assert [
            event["default"] for event in replayed.events if event["type"] == "driver_models"
        ] == ["test-balanced"]

        before_changes = len(replayed.events)
        report(replayed, {**stale, "reported_ns": 400})
        assert replayed.board["driver_models"]["codex"] == {
            "models": stale["models"], "default": "stale"
        }
        report(replayed, {**stale, "reported_ns": 420})
        report(replayed, {**CODEX, "reported_ns": 450})
        report(replayed, {**CODEX, "reported_ns": 475})
        assert replayed.board["driver_models"]["codex"] == CODEX
        assert 2 <= len(replayed.events) - before_changes <= 3


@needs_screen
def test_unavailable_codex_model_catalog_allows_startup(ctl, monkeypatch):
    """M1/M3. A model/list failure still starts Codex and leaves its fallback available."""
    install_model_codex(ctl, monkeypatch)
    (ctl.out / "codex").mkdir(exist_ok=True)
    (ctl.out / "codex" / "omit-model-catalog").touch()
    ctl.start_server()
    name, _ = sdk_new(ctl, "--driver", "codex")
    assert ctl.wait_session(name, {"running": True})["running"] is True
    assert requests(ctl, "model/list")
    assert "codex" not in ctl.board().get("driver_models", {})
    assert model_events(ctl) == []


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_model_options_show_names_ids_and_default_and_signal_fallback():
    """M3. Option values stay as model IDs and an unavailable catalog lets callers fall back."""
    module = json.dumps(str(SRC / "entities" / "sessions" / "model.ts"))
    catalog = json.dumps({
        "models": [{"id": "a", "name": "First"}, {"id": "b", "name": "b"}],
        "default": "a",
    })
    result = _run_node(f"""
const {{ exports: model }} = loadTs({module});
if (typeof model.driverModelOptions !== 'function') {{
  console.log(JSON.stringify({{exported: false}}));
}} else {{
  const options = model.driverModelOptions({catalog});
  const fallback = model.driverModelOptions(undefined) === undefined;
  console.log(JSON.stringify({{options, fallback}}));
}}
""")
    assert result == {
        "options": [
            {"value": "a", "label": "First (a) (default)"},
            {"value": "b", "label": "b"},
        ],
        "fallback": True,
    }


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_model_options_keep_the_native_default_label_without_repeating_it():
    """M3. A driver-supplied Default label keeps its name, marker and selector."""
    module = json.dumps(str(SRC / "entities" / "sessions" / "model.ts"))
    catalog = json.dumps(CLAUDE)
    result = _run_node(f"""
const {{ exports: model }} = loadTs({module});
const options = model.driverModelOptions?.({catalog});
console.log(JSON.stringify({{first: options?.[0]}}));
""")
    assert result == {"first": {"value": "default", "label": "Default (recommended)"}}
