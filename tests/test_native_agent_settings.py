"""Contract tests for the native agent settings routes and event replay."""

import asyncio
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.server import Config, Server

AUTH = ("flotilla", "pw")
ORIGIN = {"Origin": "http://testserver"}
SETTINGS = "/api/native-agent-settings"
DEFAULT = {"mode": "default"}
OFF = {"mode": "off"}
MAX_INTEGER = 2**53 - 1
CUSTOM = {
    "claude": {"mode": "custom", "value": 25.5},
    "antigravity": {"mode": "custom", "value": 80},
    "codex": {"mode": "custom", "value": 8000},
}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """Use separate native and transcript locations under a private home."""
    for variable, folder in {
        "HOME": "user",
        "FLOTILLA_HOME": "flotilla",
        "FLOTILLA_CLAUDE_HOME": "transcripts",
        "CLAUDE_CONFIG_DIR": "native",
        "FLOTILLA_AGY_HOME": "agy",
        "FLOTILLA_FRONTEND_DIST": "dist",
    }.items():
        monkeypatch.setenv(variable, str(tmp_path / folder))
        (tmp_path / folder).mkdir()
    (tmp_path / "dist" / "index.html").write_text("<html></html>")
    return tmp_path / "native" / "settings.json"


@pytest.fixture
def open_api(profile, monkeypatch):
    """Open or reopen the authenticated ASGI app on the fixture event log."""

    @contextmanager
    def open_one():
        cfg = Config.from_env()
        server = Server(cfg)
        # TestClient dispatches ASGI handlers in another thread.
        server.log.db.close()
        server.log.db = sqlite3.connect(cfg.db, check_same_thread=False)
        server.log.db.row_factory = sqlite3.Row
        passwd = cfg.state / "passwd"
        passwd.write_text(hash_password("pw") + "\n")
        passwd.chmod(0o600)
        monkeypatch.setattr(R, "flotilla", server)
        client = TestClient(
            create_app(passwd, cfg.frontend_dist), raise_server_exceptions=False
        )
        try:
            yield client, server
        finally:
            client.close()
            server.log.db.close()

    return open_one


@pytest.fixture
def api(open_api):
    """Expose one authenticated scratch app."""
    with open_api() as app:
        yield app


def write(client, path, body):
    """Write JSON with the ordinary same-origin and auth headers."""
    return client.post(path, json=body, auth=AUTH, headers=ORIGIN)


def read_drivers(client):
    """Read the driver settings index."""
    response = client.get(SETTINGS, auth=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["drivers"]


def session_row(client, name):
    """Read one session as published to the board."""
    response = client.get("/api/board", auth=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["sessions"][name]


def compaction_path(driver):
    """Address a board policy."""
    return f"{SETTINGS}/{driver}/auto-compact"


def retention_path(driver="claude"):
    """Address a driver's retention setting."""
    return f"{SETTINGS}/{driver}/retention"


def set_override(client, name, policy, driver="claude"):
    """Save a setting with the driver identity seen by the editor."""
    return write(
        client,
        f"/api/sessions/{name}/native-auto-compact-settings",
        {"driver": driver, "native_auto_compact": policy},
    )


def seed_session(server, name, *, kind="sdk", driver="claude", running=False):
    """Create a pre-feature session using ordinary event records."""
    session_id = f"00000000-0000-0000-0000-{len(server.log.board['sessions']):012d}"
    server.log.append(
        {
            "type": "session_new",
            "id": f"stable-{name}",
            "name": name,
            "agent": driver,
            "driver": driver,
            "kind": kind,
            "screen": f"flotilla_{name}",
            "dir": str(server.config.home),
            "session_id": session_id,
            "role": "worker",
        }
    )
    server.log.append(
        {
            "type": "session_state",
            "name": name,
            "running": running,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": session_id,
            "cwd": str(server.config.home),
        }
    )


def change_driver(server, name, driver):
    """Fold a successful driver replacement through its established event."""
    row = server.log.board["sessions"][name]
    previous = row["session_id"]
    server.log.append(
        {
            "type": "session_driver",
            "session": row["id"],
            "from_driver": row["driver"],
            "driver": driver,
            "model": None,
            "effort": None,
            "previous": previous,
            "session_id": str(UUID(int=UUID(previous).int + 1)),
        }
    )


def test_native_driver_discovery(api, profile):
    """D1: Report verified modes, units, limits and fresh retention without file creation."""
    client, _ = api
    drivers = read_drivers(client)
    assert set(drivers) == {"claude", "antigravity", "codex"}
    expected = {
        "claude": (["default", "custom", "off"], "percent", 100, False),
        "antigravity": (["default", "custom"], "percent", 100, True),
        "codex": (["default", "custom"], "tokens", MAX_INTEGER, True),
    }
    for driver, (modes, unit, maximum, integer) in expected.items():
        assert drivers[driver]["auto_compact"] == DEFAULT
        assert drivers[driver]["auto_compact_options"] == {
            "modes": modes,
            "unit": unit,
            "maximum": maximum,
            "integer": integer,
        }
    assert drivers["claude"]["retention"] == {
        "mode": "days",
        "configured": False,
        "days": 30,
        "error": None,
    }
    assert drivers["antigravity"]["retention"] == {"mode": "manual"}
    assert drivers["codex"]["retention"] == {"mode": "manual"}
    assert not profile.exists()


def test_board_policy_writes_are_independent(api):
    """D2, D7: Preserve all defaults when driver writes overlap on one server loop."""
    client, _ = api

    async def write_policies():
        """Send all three requests concurrently to the fixture's ASGI app."""
        async with AsyncClient(
            transport=ASGITransport(app=client.app, raise_app_exceptions=False),
            base_url=client.base_url,
            auth=AUTH,
            headers=ORIGIN,
        ) as writer:
            return await asyncio.gather(
                *(
                    writer.post(compaction_path(driver), json=policy)
                    for driver, policy in CUSTOM.items()
                )
            )

    responses = asyncio.run(write_policies())
    for driver, response in zip(CUSTOM, responses, strict=True):
        assert response.status_code == 200, response.text
        assert response.json() == {"auto_compact": CUSTOM[driver]}
    assert {
        key: value["auto_compact"] for key, value in read_drivers(client).items()
    } == CUSTOM


@pytest.mark.parametrize(
    ("driver", "policies", "wrong_unit"),
    [
        (
            "claude",
            [
                DEFAULT,
                OFF,
                {"mode": "custom", "value": 0.1},
                {"mode": "custom", "value": 100},
            ],
            100.1,
        ),
        (
            "antigravity",
            [DEFAULT, {"mode": "custom", "value": 1}, {"mode": "custom", "value": 100}],
            70.5,
        ),
        (
            "codex",
            [
                DEFAULT,
                {"mode": "custom", "value": 1},
                {"mode": "custom", "value": MAX_INTEGER},
            ],
            8000.5,
        ),
    ],
)
def test_board_policy_validation(api, driver, policies, wrong_unit):
    """D2: Accept boundary modes and reject invalid input without changing the saved value."""
    client, _ = api
    path = compaction_path(driver)
    for policy in policies:
        response = write(client, path, policy)
        assert response.status_code == 200, response.text
        assert response.json() == {"auto_compact": policy}
    invalid = [
        {"mode": "disabled"},
        {"mode": "custom"},
        {"mode": "default", "value": 20},
        {"mode": "off", "value": 20},
        {"mode": "default", "other": 1},
        *(
            {"mode": "custom", "value": v}
            for v in (0, -1, "20", True, wrong_unit, MAX_INTEGER + 1)
        ),
    ]
    if driver != "claude":
        invalid.append(OFF)
    for body in invalid:
        response = write(client, path, body)
        assert response.status_code == 422, (body, response.text)
    response = client.post(
        path,
        content=b'{"mode":"custom","value":1e9999}',
        auth=AUTH,
        headers={**ORIGIN, "Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert read_drivers(client)[driver]["auto_compact"] == policies[-1]


def test_unknown_native_policy_driver(api):
    """D2: An unknown driver has no writable default."""
    client, _ = api
    result = write(client, compaction_path("unknown"), DEFAULT)
    assert result.status_code == 404, result.text


def test_session_overrides_saved_and_cleared(api):
    """D3: Explicit Default, Off and Custom persist on stopped and running supported sessions."""
    client, server = api
    seed_session(server, "stopped")
    seed_session(server, "running", running=True)
    response = write(client, compaction_path("claude"), CUSTOM["claude"])
    assert response.status_code == 200, response.text
    for name in ("stopped", "running"):
        for policy in (DEFAULT, OFF, {"mode": "custom", "value": 50}, None):
            response = set_override(client, name, policy)
            assert response.status_code == 200, response.text
            assert response.json() == {"native_auto_compact": policy}
            row = session_row(client, name)
            assert row["capabilities"]["native_auto_compact"] is True
            assert row["native_auto_compact"] == policy
    assert read_drivers(client)["claude"]["auto_compact"] == CUSTOM["claude"]


def test_session_override_rejects_stale_driver_or_unsupported_target(api):
    """D3: Reject wrong-driver, invalid, missing, and screen writes without applying a policy."""
    client, server = api
    seed_session(server, "worker", driver="antigravity")
    seed_session(server, "screen", kind="screen")
    for name, driver, policy, status in (
        ("worker", "claude", {"mode": "custom", "value": 50}, 409),
        ("worker", "antigravity", OFF, 422),
        ("missing", "claude", OFF, 404),
        ("screen", "claude", OFF, 409),
    ):
        result = set_override(client, name, policy, driver)
        assert result.status_code == status, (name, result.text)
    assert session_row(client, "worker")["native_auto_compact"] is None


def test_policy_replay_and_driver_switches(open_api):
    """D4: Stable identities retain each driver's separate override across rename and replay."""
    with open_api() as (client, server):
        seed_session(server, "worker")
        assert session_row(client, "worker").get("native_auto_compact") is None
        assert set_override(client, "worker", OFF).status_code == 200
        server.log.append({"type": "session_rename", "old": "worker", "new": "renamed"})
        change_driver(server, "renamed", "antigravity")
        row = session_row(client, "renamed")
        assert row["driver"] == "antigravity"
        assert row["native_auto_compact"] is None
        response = set_override(client, "renamed", CUSTOM["antigravity"], "antigravity")
        assert response.status_code == 200, response.text
        response = write(client, compaction_path("codex"), CUSTOM["codex"])
        assert response.status_code == 200, response.text
        change_driver(server, "renamed", "claude")
    with open_api() as (client, server):
        assert session_row(client, "renamed")["native_auto_compact"] == OFF
        assert read_drivers(client)["codex"]["auto_compact"] == CUSTOM["codex"]
        change_driver(server, "renamed", "antigravity")
        assert (
            session_row(client, "renamed")["native_auto_compact"]
            == CUSTOM["antigravity"]
        )


@pytest.mark.parametrize(
    ("encoded_days", "days"), [(b"3650", 3650), (b"365.0", 365), (b"3.65e2", 365)]
)
def test_retention_read_uses_native_profile_without_disclosing_other_keys(
    api, profile, encoded_days, days
):
    """D7: Expose native retention as integer days without rewriting the profile."""
    client, _ = api
    watcher = profile.parent.parent / "transcripts" / "settings.json"
    watcher.write_text('{"cleanupPeriodDays":1}')
    source = (
        b'{"cleanupPeriodDays":'
        + encoded_days
        + b',"env":{"EXAMPLE_SECRET":"fixture-secret"}}'
    )
    profile.write_bytes(source)
    drivers = read_drivers(client)
    retention = drivers["claude"]["retention"]
    assert retention == {
        "mode": "days",
        "days": days,
        "configured": True,
        "error": None,
    }
    assert type(retention["days"]) is int
    assert "fixture-secret" not in json.dumps(drivers)
    assert "EXAMPLE_SECRET" not in json.dumps(drivers)
    assert profile.read_bytes() == source


def test_retention_defaults_to_home_instead_of_watcher(open_api, profile, monkeypatch):
    """D7: An unset native path resolves from HOME, independently of the transcript watcher."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    root = profile.parent.parent
    (root / "transcripts" / "settings.json").write_text('{"cleanupPeriodDays":1}')
    settings_file = root / "user" / ".claude" / "settings.json"
    settings_file.parent.mkdir()
    settings_file.write_text('{"cleanupPeriodDays":365}')
    with open_api() as (client, _):
        assert read_drivers(client)["claude"]["retention"]["days"] == 365


@pytest.mark.parametrize("configured_path", ["relative-native", "~/.claude-scratch"])
def test_retention_relative_path_reports_error(
    open_api, profile, monkeypatch, configured_path
):
    """D7: An ambiguous relative native path does not choose a board working directory."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", configured_path)
    existing = b'{"cleanupPeriodDays":30}'
    profile.write_bytes(existing)
    with open_api() as (client, _):
        assert read_drivers(client)["claude"]["retention"]["error"]
        result = write(client, retention_path(), {"days": 3650})
        assert result.status_code >= 400, result.text
    assert profile.read_bytes() == existing


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    member=st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=30),
    days=st.integers(min_value=1, max_value=MAX_INTEGER),
)
def test_retention_replaces_only_the_top_level_number(api, profile, member, days):
    """D8: Replacing the top-level value preserves every other byte and permission bit."""
    client, _ = api
    prefix = (
        b'{\r\n\t"unknown": {"cleanupPeriodDays":30, "text": '
        + json.dumps(member).encode()
    )
    prefix += b'},\r\n  "cleanupPeriodDays" : '
    suffix = b',\r\n  "enabled":true\r\n}\r\n'
    profile.write_bytes(prefix + b"30" + suffix)
    profile.chmod(0o640)
    response = write(client, retention_path(), {"days": days})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "mode": "days",
        "days": days,
        "configured": True,
        "error": None,
    }
    assert profile.read_bytes() == prefix + str(days).encode() + suffix
    assert stat.S_IMODE(profile.stat().st_mode) == 0o640


def test_retention_creates_restricted_file_and_inserts_only_missing_member(
    api, profile
):
    """D7/D8: Preserve other settings when adding cleanup, and use mode 0600 for new files."""
    client, _ = api
    response = write(client, retention_path(), {"days": 99999})
    assert response.status_code == 200, response.text
    assert json.loads(profile.read_bytes()) == {"cleanupPeriodDays": 99999}
    assert stat.S_IMODE(profile.stat().st_mode) == 0o600
    old = b'{\r\n\t"a" : [ 1 , 2 ],\r\n\t"b":"original"\r\n}\r\n'
    profile.write_bytes(old)
    assert read_drivers(client)["claude"]["retention"]["configured"] is False
    response = write(client, retention_path(), {"days": 3650})
    assert response.status_code == 200, response.text
    saved = profile.read_bytes()
    assert json.loads(saved) == {
        "cleanupPeriodDays": 3650,
        "a": [1, 2],
        "b": "original",
    }
    assert saved.index(b'\t"a" : [ 1 , 2 ]') < saved.index(b'\t"b":"original"')
    assert saved.endswith(b"\r\n")


def test_retention_preserves_existing_symlink_and_target_permissions(api, profile):
    """D8: Follow an existing settings symlink while atomically changing its target."""
    client, _ = api
    target = profile.with_name("profile.json")
    target.write_bytes(b'{"cleanupPeriodDays":30}')
    target.chmod(0o640)
    profile.symlink_to(target.name)
    response = write(client, retention_path(), {"days": 365})
    assert response.status_code == 200, response.text
    assert profile.readlink().name == target.name
    assert target.read_bytes() == b'{"cleanupPeriodDays":365}'
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_retention_rejects_invalid_writes_and_unsupported_drivers(api, profile):
    """D8: Validation rejects invalid numbers and unsupported drivers before any mutation."""
    client, _ = api
    for days in (0, -1, 1.5, "30", True, MAX_INTEGER + 1):
        response = write(client, retention_path(), {"days": days})
        assert response.status_code == 422, (days, response.text)
    for driver, status in (("antigravity", 409), ("codex", 409), ("unknown", 404)):
        response = write(client, retention_path(driver), {"days": 30})
        assert response.status_code == status, (driver, response.text)
    assert not profile.exists()


@pytest.mark.parametrize(
    "contents",
    [
        b'{"env":{"EXAMPLE_SECRET":"fixture-secret"},',
        b'[{"env":"fixture-secret"}]',
        b'{"cleanupPeriodDays":2,"cleanupPeriodDays":3,"env":"fixture-secret"}',
    ],
)
def test_bad_structure_does_not_clobber_native_settings(api, profile, contents):
    """D9: Report malformed profile state safely and leave a structural failure untouched."""
    client, _ = api
    profile.write_bytes(contents)
    drivers = read_drivers(client)
    retention = drivers["claude"]["retention"]
    assert retention["mode"] == "days"
    assert retention["days"] is retention["configured"] is None
    assert retention["error"]
    assert "fixture-secret" not in json.dumps(drivers)
    assert drivers["codex"]["auto_compact"] == DEFAULT
    response = write(client, retention_path(), {"days": 30})
    assert response.status_code == 409, response.text
    assert "fixture-secret" not in response.text
    assert profile.read_bytes() == contents


def test_bad_retention_value_can_be_repaired(api, profile):
    """D9: A structurally valid settings file can repair the existing invalid value."""
    client, _ = api
    profile.write_bytes(b'{"cleanupPeriodDays":"bad","preserved":true}')
    assert read_drivers(client)["claude"]["retention"]["error"]
    response = write(client, retention_path(), {"days": 365})
    assert response.status_code == 200, response.text
    assert profile.read_bytes() == b'{"cleanupPeriodDays":365,"preserved":true}'


def test_failed_retention_replace_removes_temp_and_keeps_original(
    api, profile, monkeypatch
):
    """D9: Failed atomic replace preserves the file and does not expose unrelated data."""
    client, _ = api
    original = b'{"cleanupPeriodDays":30,"env":"fixture-secret"}'
    profile.write_bytes(original)
    profile.chmod(0o640)
    files_before = set(profile.parent.iterdir())
    replace = os.replace
    attempts = []

    def reject_settings(source, destination, *args, **kwargs):
        if os.fspath(destination) == os.fspath(profile):
            assert os.path.dirname(os.fspath(source)) == os.fspath(profile.parent)
            attempts.append(destination)
            raise PermissionError("fixture filesystem failure")
        return replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "replace", reject_settings)
    response = write(client, retention_path(), {"days": 3650})
    assert response.status_code == 500, response.text
    assert len(attempts) == 1
    assert "fixture-secret" not in response.text
    assert profile.read_bytes() == original
    assert stat.S_IMODE(profile.stat().st_mode) == 0o640
    assert set(profile.parent.iterdir()) == files_before
