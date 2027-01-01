"""Directory attribution tests for Files spec D9 through D12."""

import importlib
import importlib.util
import shlex
from pathlib import Path

import pytest

from board_fixtures import at, parse_ts, tool_use
from conftest import wait_for
from ctl_fixtures import assistant, cli, events_of, now_ts, result
from night_helpers import seed_events
from remote_fixtures import wait_alerts
from test_files_api import (
    CONVERSATION,
    GIB,
    SESSION,
    SESSION_ID,
    files,
    ping,
    sparse,
    stamp,
    wait_file,
    write_records,
    write_tool,
)

OTHER_SESSION = "second-writer"
OTHER_ID = "662ae7b0-1492-4afb-a89d-1dc0437c6766"
OTHER_CONVERSATION = "930f49ab-ccae-464e-b1ee-412637a9fe84"


@pytest.mark.parametrize(
    ("command", "directories", "logs"),
    [
        (
            "cd /work; mkdir -p data/vocab\n"
            "cat > ./launch.sh <<'SCRIPT'\nnohup fake > fake.log &\nSCRIPT\n"
            "setsid nohup ./launch.sh > data/run.log 2>&1 < /dev/null & echo pid $!",
            ["/work", "/work/data/vocab"],
            ["/work/data/run.log"],
        ),
        (
            'mkdir cache; cd cache && mkdir "model output"; mkdir "model output"; '
            'nohup ./launch.sh > "run log" &',
            ["/work/cache", "/work/cache/model output"],
            ["/work/cache/run log"],
        ),
        (
            'ls /work/results; cat /work/notes; echo "nohup fake > fake.log &"; '
            "ssh remote 'nohup writer > remote.log &'",
            [],
            [],
        ),
        ('mkdir "$DIR"; mkdir /work/*; nohup ./writer > "$LOG" &', [], []),
    ],
    ids=["after-heredoc", "relative-deduped", "read-and-remote-are-opaque", "dynamic-paths"],
)
def test_d9_directory_evidence_only_returns_literal_top_level_paths(command, directories, logs):
    """D9: parse literal directories and detach destinations in order without reading the filesystem."""
    name = "flotilla.infra.file_evidence"
    assert importlib.util.find_spec(name) is not None, f"Missing directory evidence module {name}"
    module = importlib.import_module(name)
    assert hasattr(module, "directory_evidence"), "Missing directory_evidence parser"
    assert module.directory_evidence(command, Path("/work")) == (
        [Path(path) for path in directories], [Path(path) for path in logs]
    )


def session_event(name, stable_id, conversation, project, ts):
    """Build a scratch board session event with its configured project directory."""
    return {
        "type": "session_new", "ts": ts, "name": name, "id": stable_id, "agent": "claude",
        "screen": f"flotilla_{name}", "dir": str(project), "session_id": conversation,
        "role": "worker", "repo": None, "branch": None,
    }


def transcript(flotilla, conversation=CONVERSATION):
    """Return the scratch path for a known Claude transcript."""
    return flotilla.claude_home / "projects" / "x" / f"{conversation}.jsonl"


def shell(path, uid, command, ts):
    """Append a successful Bash outcome at a reserved historical fixture time."""
    write_records(
        path,
        assistant(at(ts, -1), f"a-{uid}", [tool_use(uid, "Bash", {"command": command})]),
        result(ts, uid, "complete"),
    )


def launch(path, uid, log, ts):
    """Record a successful literal local detached launch without executing it."""
    shell(path, uid, f"setsid nohup ./worker.sh > {shlex.quote(str(log))} 2>&1 < /dev/null &", ts)


def stamp_sparse(path, ts, size=GIB):
    """Create a sparse fixture and give it a selected historical write time."""
    sparse(path, size)
    stamp(path, ts)
    return path


def test_d10_detached_log_limits_likely_outputs_to_its_activity_window(flotilla, tmp_path):
    """D10 and D11: attribute direct outputs in the known window and confine the scan to eligible paths."""
    root = tmp_path / "project"
    directory = root / "data" / "vocab"
    directory.mkdir(parents=True)
    sibling = directory.parent / "sibling"
    sibling.mkdir()
    nested = directory / "nested"
    nested.mkdir()
    hidden_dir = root / ".private"
    hidden_dir.mkdir()
    outside = tmp_path / "other-project"
    outside.mkdir()

    now = now_ts()
    mentioned, started, written, last_seen = (at(now, offset) for offset in (-95, -80, -55, -25))
    source = transcript(flotilla)
    expected = stamp_sparse(directory / "first_name.parquet", written, 5 * GIB)
    stamp_sparse(directory / "before_mention", at(now, -100))
    stamp_sparse(directory / "before_launch", at(now, -90))
    stamp_sparse(directory / "after_last_seen", at(now, -20))
    stamp_sparse(directory / "too_small", written, GIB - 1)
    stamp_sparse(directory / ".hidden_file", written)
    stamp_sparse(nested / "nested_file", written)
    stamp_sparse(sibling / "sibling_file", written)
    stamp_sparse(hidden_dir / "private_file", written)
    external_file = stamp_sparse(outside / "external_file", written)
    (directory / "link_to_external").symlink_to(external_file)

    log = root / "launch.log"
    log.touch()
    stamp(log, last_seen)
    shell(source, "mkdir", "mkdir -p data/vocab", mentioned)
    shell(source, "mkdir-private", "mkdir -p .private", mentioned)
    shell(source, "mkdir-outside", f"mkdir -p {shlex.quote(str(outside))}", mentioned)
    launch(source, "launch", log, started)
    for i in range(70):
        shell(source, f"repeat-cd-{i}", "cd data/vocab", at(now, -19 + i / 10))
    seed_events(flotilla, [session_event(SESSION, SESSION_ID, CONVERSATION, root, at(now, -130))])
    flotilla.start_server()

    row = wait_file(flotilla, expected)
    assert (row["session_id"], row["status"], row["size_bytes"], row["source"], row.get("confidence")) == (
        SESSION_ID, "present", 5 * GIB, "directory", "likely"
    )
    evidence = row["evidence"]
    assert (evidence["directory"], evidence["job_source"]) == (str(directory), "detached_log")
    assert abs((parse_ts(evidence["job_last_seen_ts"]) - parse_ts(last_seen)).total_seconds()) < 0.002
    assert set(evidence) == {"directory", "mentioned_ts", "job_started_ts", "job_last_seen_ts", "job_source"}
    assert parse_ts(at(mentioned, -1)) <= parse_ts(evidence["mentioned_ts"]) <= parse_ts(mentioned)
    assert parse_ts(at(started, -1)) <= parse_ts(evidence["job_started_ts"]) <= parse_ts(started)
    assert [item["path"] for item in files(flotilla)["items"]] == [str(expected)]
    assert events_of(flotilla, "file_ping") == []


@pytest.mark.parametrize("log_kind", ["missing", "older", "over-24h"])
def test_d10_unconfirmed_detached_launch_does_not_supply_a_window(flotilla, tmp_path, log_kind):
    """D10: missing, old and over-24-hour redirect logs leave a detached launch uncorroborated."""
    root = tmp_path / "project"
    directory = root / "outputs"
    directory.mkdir(parents=True)
    now = now_ts()
    start_offset = -26 * 3600 if log_kind == "over-24h" else -120
    started = at(now, start_offset)
    written = at(started, 30)
    likely_path = stamp_sparse(directory / "unconfirmed.bin", written)
    confirmed_path = stamp_sparse(root / "control.bin", written)
    corroborated_path = stamp_sparse(directory / "corroborated.bin", at(now, -30))
    corroborating_log = root / "other-worker.log"
    corroborating_log.touch()
    stamp(corroborating_log, at(now, -20))
    log = root / "worker.log"
    if log_kind != "missing":
        log.touch()
        stamp(log, at(started, 25 * 3600 if log_kind == "over-24h" else -10))
    source = transcript(flotilla)
    shell(source, "mkdir", "mkdir -p outputs", at(started, -10))
    launch(source, "launch", log, started)
    write_records(source, *write_tool("exact", confirmed_path, at(written, -1), at(written, 1)))
    launch(source, "corroborated-launch", corroborating_log, at(now, -40))
    seed_events(flotilla, [session_event(SESSION, SESSION_ID, CONVERSATION, root, at(started, -60))])
    flotilla.start_server()

    row = wait_file(flotilla, confirmed_path)
    assert (row["source"], row.get("confidence"), row.get("evidence")) == ("transcript", "confirmed", None)
    wait_file(flotilla, corroborated_path, confidence="likely")
    assert str(likely_path) not in {item["path"] for item in files(flotilla)["items"]}


def test_d12_direct_observation_resolves_competing_likely_claims(flotilla, tmp_path):
    """D12: competing directory claims stay hidden after replay until direct evidence resolves the filepath."""
    root = tmp_path / "project"
    directory = root / "outputs"
    directory.mkdir(parents=True)
    now = now_ts()
    mentioned, started, written, last_seen = (at(now, offset) for offset in (-90, -80, -65, -40))
    output = stamp_sparse(directory / "shared.bin", written)
    sessions = [
        (SESSION, SESSION_ID, CONVERSATION),
        (OTHER_SESSION, OTHER_ID, OTHER_CONVERSATION),
    ]
    for name, _, conversation in sessions:
        source = transcript(flotilla, conversation)
        log = root / f"{name}.log"
        log.touch()
        stamp(log, last_seen)
        shell(source, "mkdir", "mkdir -p outputs", mentioned)
        launch(source, "launch", log, started)
    seed_events(flotilla, [
        session_event(name, stable_id, conversation, root, at(now, -130))
        for name, stable_id, conversation in sessions
    ])
    flotilla.start_server()

    def competing():
        """Wait until both independently qualified discoveries are retained in the log."""
        observations = [event for event in events_of(flotilla, "file_observed") if event["path"] == str(output)]
        return observations if {event["session"] for event in observations} == {SESSION_ID, OTHER_ID} else None

    claims = wait_for(competing, timeout=12)
    assert claims is not None, events_of(flotilla, "file_observed")
    assert files(flotilla)["items"] == []
    for claim in claims:
        status, denied = ping(flotilla, key=claim["key"])
        assert status in (404, 409), denied
    assert events_of(flotilla, "file_ping") == []

    flotilla.stop_server()
    flotilla.start_server()
    assert files(flotilla)["items"] == []
    second = transcript(flotilla, OTHER_CONVERSATION)
    write_records(second, *write_tool("exact", output, at(written, -1), at(written, 1)))
    flotilla.stop_server()
    flotilla.start_server()
    confirmed = wait_file(flotilla, output, confidence="confirmed")
    assert (confirmed["session_id"], confirmed["source"], confirmed["evidence"]) == (OTHER_ID, "transcript", None)
    assert [row["key"] for row in files(flotilla)["items"]] == [confirmed["key"]]


def test_d12_confirming_likely_file_preserves_key_and_ping_marker(flotilla, tmp_path):
    """D12: retain the prior Ping and its likely wording when direct evidence upgrades a row."""
    root = tmp_path / "project"
    directory = root / "outputs"
    directory.mkdir(parents=True)
    now = now_ts()
    mentioned, started, written, last_seen = (at(now, offset) for offset in (-90, -80, -65, -40))
    output = stamp_sparse(directory / "result.bin", written)
    source = transcript(flotilla)
    log = root / "worker.log"
    log.touch()
    stamp(log, last_seen)
    shell(source, "mkdir", "mkdir -p outputs", mentioned)
    launch(source, "launch", log, started)
    session = session_event(SESSION, SESSION_ID, CONVERSATION, root, at(now, -130))
    seed_events(flotilla, [{**session, "kind": "sdk", "driver": "claude"}])
    flotilla.start_server()

    likely = wait_file(flotilla, output)
    assert (likely.get("confidence"), likely["pinged_ts"]) == ("likely", None)
    assert events_of(flotilla, "file_ping") == []
    status, accepted = ping(flotilla, key=likely["key"])
    assert status == 200, accepted
    [pinged] = events_of(flotilla, "file_ping")
    assert (pinged["id"], pinged["key"]) == (accepted["id"], likely["key"])

    flotilla.stop_server()
    write_records(source, *write_tool("exact", output, at(written, -1), at(written, 1)))
    flotilla.start_server()
    upgraded = wait_file(flotilla, output, confidence="confirmed")
    assert (upgraded["key"], upgraded["evidence"], upgraded["pinged_ts"]) == (likely["key"], None, pinged["ts"])
    status, refused = ping(flotilla, key=upgraded["key"])
    assert status == 409, refused

    resumed = cli(flotilla, "resume", SESSION, timeout=30)
    assert resumed.returncode == 0, resumed.stderr
    [alert] = wait_alerts(flotilla, f"flotilla_{SESSION}", "file_ping")
    assert str(output) in alert and "recognize" in alert.lower() and "may have" in alert.lower(), alert
    assert output.stat().st_size == GIB
