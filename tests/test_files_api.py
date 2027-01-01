"""Discovery and Ping through a scratch serve and the public Files API."""

import json
import os
import shlex
import sys

from board_fixtures import at, parse_ts, tool_use
from conftest import wait_for
from ctl_fixtures import assistant, cli, events_of, now_ts, post, result
from night_helpers import seed_events
from processes_fixtures import board, docker, job_env, jobs, plain_env  # noqa: F401
from remote_fixtures import wait_alerts

GIB = 1 << 30
SESSION = "writer"
CONVERSATION = "6504c455-36d9-42bf-ab2f-8eb25c5eef04"
SESSION_ID = "41185110-23c5-4586-a5db-76baa53a8040"
HOLD_FILE = """
import os, pathlib, sys, time
mode, path, ready = sys.argv[1:]
with open(path, mode) as handle:
    duplicate = os.dup(handle.fileno())
    pathlib.Path(ready).touch()
    time.sleep(60)
"""


def sparse(path, size=GIB):
    """Make or resize a regular sparse file without allocating GiB of blocks."""
    with path.open("ab") as handle:
        handle.truncate(size)
    return path


def hold(jobs, path, env, mode="r+b"):
    """Hold a regular file open in a real same-user process until fixture teardown."""
    ready = path.with_name(f"{path.name}.{len(jobs.popens)}.ready")
    proc = jobs.start([sys.executable, "-c", HOLD_FILE, mode, str(path), str(ready)], env=env)
    assert wait_for(ready.exists), (proc.pid, proc.poll(), path)
    return proc


def files(mc):
    """Read the public Files listing from the scratch serve."""
    return mc.get_json("/api/files")


def wait_file(mc, path, **want):
    """Wait for a matching file row and return that row."""
    def matching():
        return next((item for item in files(mc)["items"]
                     if item["path"] == str(path) and all(item[key] == value for key, value in want.items())), None)

    item = wait_for(matching, timeout=12)
    assert item is not None, (path, want, files(mc))
    return item


def ping(mc, **payload):
    """Post user Ping input to the scratch serve."""
    return post(mc, "/api/files/ping", payload)


def test_d1_writable_gib_file_is_attributed_once_per_session_and_inode(board, jobs, mc, tmp_path):
    """D1: two writable FDs observe the same one-GiB inode only once."""
    board.start()
    sid = board.session(SESSION)
    path = sparse(tmp_path / "out.bin")
    st = path.stat()
    hold(jobs, path, job_env(mc.home, sid, SESSION))
    item = wait_file(mc, path, session_id=sid)
    assert (item["size_bytes"], item["source"], item["status"], item["session"], item["pinged_ts"]) == (
        GIB, "fd", "present", SESSION, None
    )
    assert abs(parse_ts(item["written_ts"]).timestamp() - st.st_mtime) < 0.01
    board.restart()
    assert wait_file(mc, path, session_id=sid)["key"] == item["key"]
    [event] = events_of(mc, "file_observed")
    expected = {
        "key": item["key"], "session": sid, "path": str(path), "device": st.st_dev,
        "inode": st.st_ino, "size_bytes": GIB, "written_ts": item["written_ts"], "source": "fd",
    }
    assert {key: event[key] for key in expected} == expected


def test_d1_only_large_writable_files_of_known_current_home_sessions_qualify(board, jobs, mc, tmp_path):
    """D1: threshold, read-only FD, missing tag, unknown session and another home yield no rows."""
    board.start()
    sid = board.session(SESSION)
    env = job_env(mc.home, sid, SESSION)
    cases = [
        ("small", GIB - 1, env, "r+b"),
        ("read-only", GIB, env, "rb"),
        ("untagged", GIB, plain_env(), "r+b"),
        ("off-board", GIB, job_env(mc.home, "b" * 32, "unknown"), "r+b"),
        ("different-home", GIB, job_env(tmp_path, sid, SESSION), "r+b"),
    ]
    for name, size, process_env, mode in cases:
        hold(jobs, sparse(tmp_path / f"{name}.bin", size), process_env, mode)
    hold(jobs, sparse(tmp_path / "valid.bin"), env)
    wait_file(mc, tmp_path / "valid.bin", session_id=sid)
    assert [row["path"] for row in files(mc)["items"]] == [str(tmp_path / "valid.bin")]
    assert board.get()["sampled_ts"] is not None


def test_d3_registered_log_uses_owning_session_without_open_writable_handles(board, jobs, mc, tmp_path):
    """D3 and D4: a fresh large tracked log is attributed via the registration under its owner ID."""
    board.start()
    sid = board.session(SESSION)
    client = board.client(SESSION)
    job = jobs.start(["sleep", "60"], sid=sid, name=SESSION)
    path = sparse(tmp_path / "tracked.log")
    client.call("track_run", name="fixture", log=str(path), pid=job.pid)
    item = wait_file(mc, path, session_id=sid)
    assert (item["size_bytes"], item["source"], item["status"]) == (GIB, "run", "present")


def write_records(path, *records):
    """Append tool fixtures to a scratch conversation transcript."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as transcript:
        for record in records:
            transcript.write(json.dumps(record) + "\n")


def write_tool(tool_id, destination, started, finished, *, failed=False, cwd=None):
    """Make a complete Write call and outcome without changing its destination."""
    args = {"file_path": str(destination)}
    if cwd is not None:
        args["cwd"] = str(cwd)
    return (
        assistant(started, f"a-{tool_id}", [tool_use(tool_id, "Write", args)]),
        result(finished, tool_id, "complete", is_error=failed),
    )


def stamp(path, ts):
    """Give test file metadata a controlled time within or outside an evidence window."""
    value = parse_ts(ts).timestamp()
    os.utime(path, (value, value))


def boot_conversation(flotilla, work_dir, session_started):
    """Start a scratch serve with the fixed Claude conversation on the board."""
    seed_events(flotilla, [{
        "ts": session_started, "type": "session_new", "name": SESSION, "agent": "claude",
        "screen": f"flotilla_{SESSION}", "dir": str(work_dir), "session_id": CONVERSATION,
        "id": SESSION_ID, "role": "worker", "repo": None, "branch": None,
    }])
    flotilla.start_server()


def test_d3_bare_docker_bind_discovers_only_an_exact_host_file(flotilla, tmp_path):
    """D3: discover an eligible file bind without searching a bound directory."""
    project = flotilla.claude_home / "projects" / "x"
    main = project / f"{CONVERSATION}.jsonl"
    now = now_ts()
    started, finished = at(now, -8), at(now, -4)
    output = sparse(tmp_path / "output.bin")
    directory = tmp_path / "exports"
    directory.mkdir()
    unmentioned = sparse(directory / "unmentioned.bin")
    for path in (output, unmentioned):
        stamp(path, at(now, -6))
    for tool_id, host, target in (("directory", directory, "/data"), ("file", output, "/data/output.bin")):
        mount = shlex.quote(f"{host}:{target}")
        args = {"command": f"docker run -v {mount} image app"}
        write_records(
            main,
            assistant(started, f"a-{tool_id}", [tool_use(tool_id, "Bash", args)]),
            result(finished, tool_id, "complete"),
        )
    boot_conversation(flotilla, tmp_path, at(now, -60))
    row = wait_file(flotilla, output, source="transcript", session_id=SESSION_ID)
    assert (row["size_bytes"], row["status"]) == (GIB, "present")
    assert [item["path"] for item in files(flotilla)["items"]] == [str(output)]


def test_d4_backfill_and_incremental_transcript_require_success_and_matching_mtime(flotilla, tmp_path):
    """D2 and D4: recent complete tools discover main, subagent and incremental outputs only."""
    project = flotilla.claude_home / "projects" / "x"
    main = project / f"{CONVERSATION}.jsonl"
    sub = project / CONVERSATION / "subagents" / "agent-helper.jsonl"
    now = now_ts()
    started, finished = at(now, -8), at(now, -4)
    files_by_name = {name: sparse(tmp_path / name) for name in ("large", "sub", "stale", "newer", "failed", "old")}
    for name, ts in (("large", -6), ("sub", -6), ("failed", -6), ("stale", -20), ("newer", -1), ("old", -31 * 86400)):
        stamp(files_by_name[name], at(now, ts))
    write_records(main, *write_tool("large", "large", started, finished))
    write_records(sub, *write_tool("sub", files_by_name["sub"], started, finished))
    for name in ("stale", "newer", "failed"):
        write_records(main, *write_tool(name, files_by_name[name], started, finished, failed=name == "failed"))
    old_start, old_finish = at(now, -31 * 86400 - 1), at(now, -31 * 86400 + 1)
    write_records(main, *write_tool("old", files_by_name["old"], old_start, old_finish))
    boot_conversation(flotilla, tmp_path, at(now, -35 * 86400))
    for name in ("large", "sub"):
        wait_file(flotilla, files_by_name[name], source="transcript", session_id=SESSION_ID)
    assert {row["path"] for row in files(flotilla)["items"]} == {str(files_by_name[name]) for name in ("large", "sub")}

    work = tmp_path / "nested"
    work.mkdir()
    incremental = sparse(work / "live")
    now = now_ts()
    stamp(incremental, at(now, -1))
    write_records(main, *write_tool("live", "live", at(now, -2), now, cwd=work))
    chat = flotilla.get_json(f"/api/sessions/{SESSION}/chat")
    assert any(item.get("id") == "live" for item in chat["items"]), chat
    wait_file(flotilla, incremental, source="transcript", session_id=SESSION_ID)
    flotilla.stop_server()
    flotilla.start_server()
    wait_file(flotilla, incremental, source="transcript", session_id=SESSION_ID)
    assert {row["path"] for row in files(flotilla)["items"]} == {
        str(files_by_name["large"]), str(files_by_name["sub"]), str(incremental)
    }
    assert len(events_of(flotilla, "file_observed")) == 3


def test_d5_rename_shrink_replace_and_forget(board, jobs, mc, tmp_path):
    """D5: restart refreshes size, recognizes replacement and follows rename; forgetting hides rows."""
    board.start()
    sid = board.session(SESSION)
    path = sparse(tmp_path / "recorded.bin")
    proc = hold(jobs, path, job_env(mc.home, sid, SESSION))
    before = wait_file(mc, path, session_id=sid)
    proc.terminate()
    proc.wait(timeout=5)
    renamed = "writer-renamed"
    response = cli(mc, "rename", SESSION, renamed)
    assert response.returncode == 0, response.stderr
    sparse(path, 41)
    board.restart()
    shrunk = wait_file(mc, path, session=renamed, key=before["key"], size_bytes=41)
    assert (shrunk["status"], shrunk["session_id"]) == ("present", sid)
    replacement = sparse(tmp_path / "replacement.bin")
    replacement.replace(path)
    board.restart()
    gone = wait_file(mc, path, key=before["key"], status="gone")
    assert (gone["size_bytes"], gone["written_ts"], gone["session"]) == (
        before["size_bytes"], before["written_ts"], renamed
    )
    assert [row["key"] for row in files(mc)["items"]] == [before["key"]]

    status, stopped = post(mc, f"/api/sessions/{renamed}/stop", timeout=30)
    assert status == 200, stopped
    session = mc.wait_session(renamed, {"running": False}, timeout=20)
    assert session and session["running"] is False, session
    assert wait_for(lambda: mc.runner_pid(renamed) is None, timeout=20)
    forgotten = cli(mc, "forget", renamed, "--yes")
    assert forgotten.returncode == 0, forgotten.stderr
    assert files(mc)["items"] == []


def test_d6_empty_files_page_reports_capacity_for_root_volume(board, mc):
    """D5 and D6: an empty board has no file rows but still reports root volume capacity."""
    board.start()
    body = files(mc)
    assert body["items"] == []
    assert body.get("ping_seconds") == 10
    body = wait_for(lambda: value if (value := files(mc))["sampled_ts"] is not None else None, timeout=12)
    assert body is not None, files(mc)
    [root] = body["volumes"]
    st = os.statvfs("/")
    assert root["path"] == "/"
    assert root["total_bytes"] == st.f_blocks * st.f_frsize
    assert 0 <= root["free_bytes"] <= root["total_bytes"]


def test_d6_present_rows_sort_by_capacity_then_path(board, jobs, mc, tmp_path):
    """D6: list larger files first and use path as the equal-size tie breaker."""
    board.start()
    sid = board.session(SESSION)
    env = job_env(mc.home, sid, SESSION)
    paths = [sparse(tmp_path / name, size) for name, size in (("z", GIB), ("m", GIB + 1), ("a", GIB))]
    for path in paths:
        hold(jobs, path, env)
    for path in paths:
        wait_file(mc, path, session_id=sid)
    body = files(mc)
    assert [item["path"] for item in body["items"]] == [str(paths[i]) for i in (1, 2, 0)]
    expected_devices = {os.stat("/").st_dev, tmp_path.stat().st_dev}
    sampled_devices = [os.stat(volume["path"]).st_dev for volume in body["volumes"]]
    assert len(sampled_devices) == len(expected_devices)
    assert set(sampled_devices) == expected_devices


def test_d7_ping_delivers_once_and_cooldown_survives_restart(board, jobs, mc, tmp_path):
    """D7: a present file sends one recheck request, records delivery, and keeps cooldown on replay."""
    board.start(FLOTILLA_PROCESS_PING_SECONDS="60")
    assert files(mc).get("ping_seconds") == 60
    sid = board.session(SESSION)
    path = sparse(tmp_path / "generated data.bin")
    hold(jobs, path, job_env(mc.home, sid, SESSION))
    item = wait_file(mc, path, session_id=sid)
    status, reply = ping(mc, key=item["key"])
    assert status == 200, reply
    assert isinstance(reply["id"], str) and reply["id"]
    [event] = events_of(mc, "file_ping")
    assert (event["id"], event["key"], event["session"], event["path"], event["size_bytes"], event["written_ts"]) == (
        reply["id"], item["key"], sid, str(path), GIB, item["written_ts"],
    )
    [alert] = wait_alerts(mc, f"flotilla_{SESSION}", "file_ping")
    assert str(path) in alert and "need" in alert.lower() and "reply" in alert.lower(), alert
    instruction = alert.lower()
    assert (
        "intact" in instruction or "leave the file" in instruction
        or "do not delete" in instruction or "don't delete" in instruction
    ), alert
    assert path.stat().st_size == GIB
    delivered = wait_for(lambda: events_of(mc, "file_ping_notified"))
    assert [entry["ids"] for entry in delivered] == [[reply["id"]]]
    board.restart()
    assert wait_file(mc, path, key=item["key"])["pinged_ts"] == event["ts"]
    status, denied = ping(mc, key=item["key"])
    assert status == 409, denied
    assert len(events_of(mc, "file_ping")) == 1


def test_d7_ping_rejects_replaced_file_and_paths_from_client(board, jobs, mc, tmp_path):
    """D7: a stale key cannot Ping a replacement, and client paths do not identify Ping targets."""
    board.start()
    sid = board.session(SESSION)
    path = sparse(tmp_path / "out.bin")
    hold(jobs, path, job_env(mc.home, sid, SESSION))
    item = wait_file(mc, path, session_id=sid)
    sparse(tmp_path / "replacement.bin").replace(path)
    status, body = ping(mc, key=item["key"])
    assert status == 409, body
    status, body = ping(mc, key="not-a-file-key")
    assert status == 404, body
    status, body = ping(mc, path=str(path))
    assert status in (400, 422), body
    assert events_of(mc, "file_ping") == []


def test_d1_two_sessions_with_independent_evidence_get_distinct_keys(board, jobs, mc, tmp_path):
    """D1 and D5: one inode may have two attributable sessions, each with its own key."""
    board.start()
    first = board.session(SESSION)
    second_name = "other-writer"
    second = board.session(second_name)
    path = sparse(tmp_path / "shared.bin")
    hold(jobs, path, job_env(mc.home, first, SESSION))
    hold(jobs, path, job_env(mc.home, second, second_name))
    a = wait_file(mc, path, session_id=first)
    b = wait_file(mc, path, session_id=second)
    assert {a["session"], b["session"]} == {SESSION, second_name}
    assert a["key"] != b["key"]
    assert {(event["key"], event["session"]) for event in events_of(mc, "file_observed")} == {
        (a["key"], first), (b["key"], second)
    }


def test_d7_stopped_session_receives_queued_ping_after_restart_and_rename(board, jobs, mc, tmp_path):
    """D7: a pending Ping follows a managed session's stable ID across restart and rename."""
    board.start()
    sid = board.session(SESSION)
    path = sparse(tmp_path / "needed.bin")
    proc = hold(jobs, path, job_env(mc.home, sid, SESSION))
    item = wait_file(mc, path, session_id=sid)
    proc.terminate()
    proc.wait(timeout=5)
    status, stopped = post(mc, f"/api/sessions/{SESSION}/stop", timeout=30)
    assert status == 200, stopped
    assert mc.wait_session(SESSION, {"running": False})["running"] is False
    status, received = ping(mc, key=item["key"])
    assert status == 200, received
    assert events_of(mc, "file_ping_notified") == []
    renamed = "writer-renamed"
    response = cli(mc, "rename", SESSION, renamed)
    assert response.returncode == 0, response.stderr
    board.restart()
    response = cli(mc, "resume", renamed, timeout=30)
    assert response.returncode == 0, response.stderr
    [alert] = wait_alerts(mc, f"flotilla_{renamed}", "file_ping")
    assert str(path) in alert
    notified = wait_for(lambda: events_of(mc, "file_ping_notified"))
    assert [event["ids"] for event in notified] == [[received["id"]]]
