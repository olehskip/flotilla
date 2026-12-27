"""Exercise Files relocation, expiry and process output evidence with a scratch serve."""

import os
import subprocess
import sys

from board_fixtures import at
from conftest import wait_for
from ctl_fixtures import events_of, now_ts
from night_helpers import seed_events
from processes_fixtures import board, docker, job_env, jobs  # noqa: F401
from test_file_directory_evidence import session_event
from test_files_api import CONVERSATION, GIB, SESSION, SESSION_ID, files, hold, ping, sparse, wait_file


def managed_session(root, ts):
    """Build the known scratch session with a managed runner."""
    session = session_event(SESSION, SESSION_ID, CONVERSATION, root, ts)
    return {**session, "kind": "sdk", "driver": "claude"}


def observation(key, path, ts):
    """Build an observation from the identity of a scratch file."""
    info = path.stat()
    created_seconds, created_text = subprocess.check_output(
        ["stat", "-c", "%W|%w", "--", str(path)], text=True,
    ).strip().split("|", 1)
    seconds = int(created_seconds)
    assert seconds > 0, f"Test filesystem must report file birth time: {path}"
    fraction = created_text.split(" ", 2)[1].split(".", 1)[1]
    created_ns = seconds * 1_000_000_000 + int(fraction.ljust(9, "0"))
    return {
        "key": key, "path": str(path), "ts": ts, "type": "file_observed",
        "session": SESSION_ID, "device": info.st_dev, "inode": info.st_ino, "birth_ns": created_ns,
        "size_bytes": info.st_size, "written_ts": ts, "source": "fd",
    }


def after_sample(mc, previous=None):
    """Wait for the Files worker to publish a new sample."""
    def has_sample():
        body = files(mc)
        return body if body["sampled_ts"] not in {None, previous} else None

    result = wait_for(has_sample, timeout=12)
    assert result is not None, files(mc)
    return result


def test_d14_temp_rename_preserves_key_session_and_ping_history(board, jobs, mc, tmp_path):
    """D14 and D18: find the same inode after atomic publication and restart."""
    board.start()
    sid = board.session(SESSION)
    temporary = sparse(tmp_path / "shard.faiss.tmp", GIB + 1)
    writer = hold(jobs, temporary, job_env(mc.home, sid, SESSION))
    original = wait_file(mc, temporary, session_id=sid)
    info = temporary.stat()
    status, reply = ping(mc, key=original["key"])
    assert status == 200, reply
    [first] = events_of(mc, "file_ping")

    writer.terminate()
    writer.wait(timeout=5)
    output = temporary.with_suffix("")
    temporary.rename(output)
    assert (output.stat().st_dev, output.stat().st_ino) == (info.st_dev, info.st_ino)

    board.restart()
    after_sample(mc)
    assert [(row["path"], row["status"], row["key"], row["session_id"], row["pinged_ts"])
            for row in files(mc)["items"]] == [(str(output), "present", original["key"], sid, first["ts"])]
    [move] = events_of(mc, "file_moved")
    assert (move["path"], move["key"], move["size_bytes"]) == (str(output), original["key"], GIB + 1)
    assert events_of(mc, "file_gone") == []

    board.restart()
    current = wait_file(mc, output, key=original["key"], status="present")
    assert current["pinged_ts"] == first["ts"]
    assert events_of(mc, "file_moved") == [move]


def test_d14_submillisecond_mtime_rounding_keeps_rename_identity(board, jobs, mc, tmp_path):
    """D14: record a real writable FD and rename it without changing its submillisecond mtime."""
    board.start()
    stable = board.session(SESSION)
    temporary = sparse(tmp_path / "rounded.faiss.tmp", GIB + 1)
    modified_ns = 1_780_000_000 * 10**9 + 434_999_700
    os.utime(temporary, ns=(modified_ns, modified_ns))
    writer = hold(jobs, temporary, job_env(mc.home, stable, SESSION))
    original = wait_file(mc, temporary, session_id=stable, source="fd")
    before = temporary.stat()
    assert before.st_mtime_ns == modified_ns
    assert original["written_ts"] == "2026-05-28T20:26:40.435Z"

    writer.terminate()
    writer.wait(timeout=5)
    output = temporary.rename(temporary.with_suffix(""))
    after = output.stat()
    assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (before.st_dev, before.st_ino, modified_ns)

    board.restart()
    rows = after_sample(mc)["items"]
    assert [(row["path"], row["key"], row["status"], row["written_ts"]) for row in rows] == [
        (str(output), original["key"], "present", original["written_ts"])
    ]
    assert [event["key"] for event in events_of(mc, "file_moved")] == [original["key"]]
    assert events_of(mc, "file_gone") == []


def test_d14_materially_older_mtime_does_not_supply_move(board, jobs, mc, tmp_path):
    """D14: an older candidate outside the persisted timestamp precision cannot supply a move."""
    board.start()
    stable = board.session(SESSION)
    original_path = sparse(tmp_path / "older.faiss.tmp", GIB + 1)
    fixed_ns = 1_780_000_000 * 10**9 + 435_000_000
    os.utime(original_path, ns=(fixed_ns, fixed_ns))
    writer = hold(jobs, original_path, job_env(mc.home, stable, SESSION))
    original = wait_file(mc, original_path, session_id=stable, source="fd")
    assert original["written_ts"] == "2026-05-28T20:26:40.435Z"

    writer.terminate()
    writer.wait(timeout=5)
    output = original_path.rename(original_path.with_suffix(""))
    older_ns = fixed_ns - 2_000_000
    os.utime(output, ns=(older_ns, older_ns))

    board.restart()
    rows = after_sample(mc)["items"]
    assert [(row["path"], row["key"], row["status"], row["written_ts"]) for row in rows] == [
        (str(original_path), original["key"], "gone", original["written_ts"])
    ]
    assert events_of(mc, "file_moved") == []


def test_d14_does_not_choose_between_two_compatible_names(board, mc, tmp_path):
    """D14: a missing original with two matching hard-link destinations stays Gone."""
    ts = now_ts()
    original = sparse(tmp_path / "original.bin")
    record = observation("ambiguous", original, ts)
    (tmp_path / "one.bin").hardlink_to(original)
    (tmp_path / "two.bin").hardlink_to(original)
    original.unlink()
    seed_events(mc, [managed_session(tmp_path, at(ts, -40)), record])

    board.start()
    row = wait_file(mc, original, key="ambiguous", status="gone")
    assert (row["path"], row["size_bytes"]) == (str(original), GIB)
    assert events_of(mc, "file_moved") == []
    assert [event["key"] for event in events_of(mc, "file_gone")] == ["ambiguous"]


def test_d15_expiry_uses_first_disappearance_across_replay(board, mc, tmp_path):
    """D15: keep a 6-day-23-hour Gone row and expire a seven-day row once."""
    ts = now_ts()
    retained = sparse(tmp_path / "recent.bin")
    expired = sparse(tmp_path / "older.bin")
    records = [observation("keep", retained, at(ts, -10 * 86_400)),
               observation("expire", expired, at(ts, -10 * 86_400))]
    retained.unlink()
    expired.unlink()
    disappeared = [
        {
            "type": "file_gone", "key": record["key"], "ts": at(ts, -seconds),
            "size_bytes": 321, "written_ts": at(ts, -8 * 86_400),
        }
        for record, seconds in zip(records, (7 * 86_400 - 3600, 7 * 86_400), strict=True)
    ]
    seed_events(mc, [managed_session(tmp_path, at(ts, -15 * 86_400)), *records, *disappeared])

    for start in (board.start, board.restart):
        start()
        body = after_sample(mc)
        assert [(row["key"], row["status"], row["size_bytes"], row["written_ts"])
                for row in body["items"]] == [("keep", "gone", 321, disappeared[0]["written_ts"])]
        assert [event["key"] for event in events_of(mc, "file_expired")] == ["expire"]
        assert [event["key"] for event in events_of(mc, "file_gone")] == ["keep", "expire"]


def test_d15_present_inode_clears_gone_state_without_changing_key(board, mc, tmp_path):
    """D15: a verified restoration clears a retained row's disappearance."""
    ts = now_ts()
    output = sparse(tmp_path / "returned.bin")
    seed_events(mc, [
        managed_session(tmp_path, at(ts, -200)),
        observation("restored", output, at(ts, -100)),
        {"type": "file_gone", "key": "restored", "ts": at(ts, -50),
         "size_bytes": 321, "written_ts": at(ts, -100)},
    ])
    board.start()
    row = wait_file(mc, output, key="restored", status="present")
    assert row["size_bytes"] == GIB
    assert [event["key"] for event in events_of(mc, "file_returned")] == ["restored"]
    assert events_of(mc, "file_expired") == []


def test_d7_files_accepts_second_ping_after_default_guard(board, mc, tmp_path):
    """D7: use the shared 10-second guard for a persisted Ping."""
    ts = now_ts()
    output = sparse(tmp_path / "known.bin")
    first = {
        "type": "file_ping", "id": "f1", "key": "known", "session": SESSION_ID,
        "path": str(output), "size_bytes": GIB, "written_ts": ts, "ts": at(ts, -11),
    }
    seed_events(mc, [managed_session(tmp_path, at(ts, -50)), observation("known", output, at(ts, -20)), first])
    board.start()
    row = wait_file(mc, output, key="known", status="present")
    assert row["pinged_ts"] == first["ts"]
    status, reply = ping(mc, key=row["key"])
    assert status == 200, reply
    assert reply["id"] != first["id"]
    assert [event["id"] for event in events_of(mc, "file_ping")] == [first["id"], reply["id"]]


def test_d17_running_jobs_supply_only_explicit_outputs_in_cwd(board, mc, tmp_path):
    """D17: resolve split and equals output flags against the job's cwd with scope guards."""
    root = tmp_path / "project"
    directory = root / "data"
    directory.mkdir(parents=True)
    output_dir = directory / "build"
    other = tmp_path / "other"
    other.mkdir()
    (directory / "escape").symlink_to(other, target_is_directory=True)
    worker = root / "builder.py"
    worker.write_text("import time\ntime.sleep(95)\n")
    seed_events(mc, [managed_session(root, now_ts())])

    argument_sets = [
        ["--out", "data/separate.bin", "--input", "data/input.bin", "data/positional.bin"],
        ["--output=data/equal.bin"],
        ["--output-dir", "data/build"],
        ["--out", "data/escape/outside.bin"],
    ]
    processes = [
        mc.popen(
            [sys.executable, str(worker), *arguments], cwd=root,
            env=job_env(mc.home, SESSION_ID, SESSION),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for arguments in argument_sets
    ]
    # Include every job in the first process sample, even on a busy host.
    board.start(FLOTILLA_DIRECTORY_SAMPLE_SECONDS="0.2")
    for process in processes:
        item, body = board.wait_item(process.pid)
        assert item is not None, body
    after_sample(mc, files(mc)["sampled_ts"])

    output_dir.mkdir()
    expected = [sparse(directory / "separate.bin"), sparse(directory / "equal.bin"), sparse(output_dir / "nested.bin")]
    for path in (directory / "input.bin", directory / "positional.bin", other / "outside.bin"):
        sparse(path)

    expected_paths = sorted(str(path) for path in expected)

    def same_outputs():
        rows = files(mc)["items"]
        return rows if sorted(row["path"] for row in rows) == expected_paths else None

    rows = wait_for(same_outputs, timeout=70)
    assert rows is not None, files(mc)["items"]
    assert {(row["session_id"], row["confidence"], row["evidence"]["job_source"]) for row in rows} == {
        (SESSION_ID, "likely", "process")
    }


def test_d14_later_session_write_directory_supplies_move_and_merges_duplicate(board, mc, tmp_path):
    """D14: relocate across known write directories, keeping the earlier key and using the final path for Ping."""
    ts = now_ts()
    original_dir = tmp_path / "staging"
    original_dir.mkdir()
    target_dir = tmp_path / "published"
    target_dir.mkdir()
    temporary = sparse(original_dir / "shard.bin.tmp", GIB + 1)
    original = observation("earlier-key", temporary, at(ts, -40))
    old_ping = {
        "type": "file_ping", "id": "f1", "key": original["key"], "session": SESSION_ID,
        "path": str(temporary), "size_bytes": GIB + 1, "written_ts": original["written_ts"], "ts": at(ts, -30),
    }
    output = temporary.rename(target_dir / "shard.bin")
    duplicate = observation("later-key", output, at(ts, -20))
    seed_events(mc, [managed_session(tmp_path, at(ts, -50)), original, old_ping, duplicate])

    board.start()
    body = after_sample(mc)
    assert [(row["path"], row["key"], row["status"], row["pinged_ts"]) for row in body["items"]] == [
        (str(output), original["key"], "present", old_ping["ts"])
    ]
    [move] = events_of(mc, "file_moved")
    assert (move["key"], move["replaced_key"]) == (original["key"], duplicate["key"])
    status, reply = ping(mc, key=original["key"])
    assert status == 200, reply
    assert events_of(mc, "file_ping")[-1]["path"] == str(output)


def test_d14_live_original_is_not_replaced_by_a_hard_link(board, mc, tmp_path):
    """D14: keep the current pathname when both it and a hard link name the original inode."""
    ts = now_ts()
    original = sparse(tmp_path / "original.bin")
    (tmp_path / "link.bin").hardlink_to(original)
    record = observation("original", original, ts)
    seed_events(mc, [managed_session(tmp_path, at(ts, -40)), record])
    board.start()

    row = wait_file(mc, original, key=record["key"], status="present")
    assert (row["path"], row["size_bytes"]) == (str(original), GIB)
    assert events_of(mc, "file_moved") == []
    assert events_of(mc, "file_gone") == []
