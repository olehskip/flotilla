"""File modes (D20) and the event log's ts and dedup rules (D28)."""

import hashlib
import json
import stat
from datetime import datetime, timezone

from conftest import TS_RE, needs_screen, wait_for, quiet

pytestmark = needs_screen


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def sha1(text):
    return hashlib.sha1(text.encode()).hexdigest()


def test_state_folder_log_and_socket_modes(flotilla):
    """D20 with round2 S1: state/ is 700, flotilla.db 600 and flotilla.sock 600, all made by flotilla serve."""
    flotilla.start_server(password=False)
    assert wait_for(flotilla.db_path.exists)
    assert (oct(mode(flotilla.state)), oct(mode(flotilla.db_path)), oct(mode(flotilla.sock))) == ("0o700", "0o600", "0o600")


def test_passwd_written_by_flotilla_passwd_is_600(flotilla):
    """D20: state/passwd written by flotilla passwd is 600."""
    flotilla.start_server(password=False)
    rc, out = flotilla.cli_pty(["passwd"], ["secret", "secret"])
    assert rc == 0, out
    assert oct(mode(flotilla.state / "passwd")) == "0o600"


def test_serve_stops_on_sigterm_and_removes_socket(flotilla):
    """Interface (flotilla serve): SIGTERM makes it exit 0 and remove its socket."""
    flotilla.start_server(password=False)
    assert flotilla.stop_server() == 0
    assert not flotilla.sock.exists()


def scenario(flotilla):
    """New session, busy, idle, a cd, a harness change; then let the server poll a few times."""
    flotilla.start_server()
    n = flotilla.name()
    assert flotilla.cli("new", n).returncode == 0
    fake = flotilla.wait_fake(f"flotilla_{n}")
    flotilla.wait_session(n, {"running": True, "status": "idle"})
    assert flotilla.post_json(f"/api/sessions/{n}/send", {"text": "work [hold]"})[0] == 200
    assert flotilla.wait_session(n, {"status": "busy"})["status"] == "busy"
    flotilla.sdk_op(fake["session_id"], {"op": "release"})
    assert flotilla.wait_session(n, {"status": "idle"})["status"] == "idle"
    flotilla.harness.write_text("rules v2\n")
    flotilla.wait_board(lambda b: b["sessions"][n]["harness"]["state"] == "stale")
    return n


def test_event_ts_format_utc_and_non_decreasing(flotilla):
    """D28: every event ts is UTC with milliseconds (2026-11-15T01:50:00.123Z) and never decreases."""
    scenario(flotilla)
    events = flotilla.events()
    assert len(events) >= 4
    stamps = [e.get("ts") for e in events]
    assert [s for s in stamps if not (isinstance(s, str) and TS_RE.match(s))] == []
    assert stamps == sorted(stamps)
    now = datetime.now(timezone.utc)
    last = datetime.strptime(stamps[-1], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    assert abs((now - last).total_seconds()) < 120


def test_state_and_harness_events_only_on_change(flotilla):
    """D28: no session_state or harness event repeats the values of the last one for its session."""
    scenario(flotilla)
    quiet(12)
    last = {}
    repeats = []
    for e in flotilla.events():
        if e.get("type") in ("session_state", "harness"):
            key = (e["type"], e["name"])
            values = {k: v for k, v in e.items() if k != "ts"}
            if last.get(key) == values:
                repeats.append(e)
            last[key] = values
    assert repeats == []


def test_idle_server_appends_nothing(flotilla):
    """D28: with nothing changing, polling appends no events (read with flotilla export, round2 S3)."""
    scenario(flotilla)
    quiet(8)
    before = flotilla.export()
    quiet(12)
    assert flotilla.export() == before


def test_harness_file_logged_at_start_and_on_change_only(flotilla):
    """D28: one harness_file at first start, one per sha change, none on a restart with the same file."""
    flotilla.start_server()
    first = wait_for(lambda: [e for e in flotilla.events() if e.get("type") == "harness_file"])
    assert [e["sha1"] for e in first] == [sha1("rules v1")]
    flotilla.harness.write_text("rules v1\n\n")
    quiet(12)
    flotilla.harness.write_text("rules v2\n")
    flotilla.wait_board(lambda b: b["harness_sha"] == sha1("rules v2"))
    assert flotilla.stop_server() == 0
    flotilla.start_server(password=False)
    quiet(8)
    shas = [e["sha1"] for e in flotilla.events() if e.get("type") == "harness_file"]
    assert shas == [sha1("rules v1"), sha1("rules v2")]
