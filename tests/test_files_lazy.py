"""The lazy first Files scan: the `scanning` flag and the rows once the first scan is done, with a scratch serve."""

import asyncio
import logging
import shlex
from types import SimpleNamespace
from unittest.mock import MagicMock

from board_fixtures import at, tool_use
from flotilla.infra.files import FileSampler, file_tool
from conftest import wait_for
from ctl_fixtures import assistant, now_ts, result
from processes_fixtures import board, docker, job_env, jobs  # noqa: F401
from test_files_api import (
    CONVERSATION,
    GIB,
    SESSION,
    SESSION_ID,
    boot_conversation,
    files,
    hold,
    sparse,
    stamp,
    wait_file,
    write_records,
    write_tool,
)


def scan_done(mc):
    """Wait until the Files listing reports that the first scan has finished, and return that listing."""
    def finished():
        body = files(mc)
        return body if body.get("scanning") is False else None

    body = wait_for(finished, timeout=20)
    assert body is not None, files(mc)
    return body


def rows(body):
    """Reduce Files rows to the fields the transcripts or the live writer imply, sorted by path."""
    return sorted(
        (row["path"], row["size_bytes"], row["status"], row["session"], row["session_id"])
        for row in body["items"]
    )


def bash_write(tool_id, command, started, finished):
    """Make a complete Bash call whose command writes a file, and its successful outcome."""
    return (
        assistant(started, f"a-{tool_id}", [tool_use(tool_id, "Bash", {"command": command})]),
        result(finished, tool_id, "complete"),
    )


def test_l1_files_listing_carries_a_boolean_scanning_flag(flotilla, tmp_path):
    """Settled 1: GET /api/files carries a `scanning` field that is a JSON boolean."""
    boot_conversation(flotilla, tmp_path, at(now_ts(), -60))
    body = files(flotilla)
    assert "scanning" in body, body
    assert type(body["scanning"]) is bool, body


def test_l2_scan_turns_false_and_rows_are_the_transcript_writes(flotilla, tmp_path):
    """Settled 2 and Settled 3: after the first scan `scanning` is false and the rows are the transcripts' outputs."""
    project = flotilla.claude_home / "projects" / "x"
    main = project / f"{CONVERSATION}.jsonl"
    now = now_ts()
    started, finished = at(now, -8), at(now, -4)
    written = sparse(tmp_path / "written.bin")
    shelled = sparse(tmp_path / "shelled.bin", GIB + 1)
    stray = sparse(tmp_path / "stray.bin")
    for path in (written, shelled, stray):
        stamp(path, at(now, -6))
    write_records(
        main,
        *write_tool("write", written, started, finished),
        *bash_write("shell", f"generate > {shlex.quote(str(shelled))}", started, finished),
    )
    boot_conversation(flotilla, tmp_path, at(now, -60))
    body = scan_done(flotilla)
    assert rows(body) == sorted([
        (str(written), GIB, "present", SESSION, SESSION_ID),
        (str(shelled), GIB + 1, "present", SESSION, SESSION_ID),
    ]), body
    assert {row["source"] for row in body["items"]} == {"transcript"}, body
    assert files(flotilla)["scanning"] is False


def test_l3_tmp_rename_output_is_listed_once_the_restart_scan_is_done(board, jobs, mc, tmp_path):
    """Settled 2 and Settled 3: a writer's temporary file renamed into place is listed with its session after restart."""
    board.start()
    sid = board.session(SESSION)
    temporary = sparse(tmp_path / "shard.bin.tmp", GIB + 1)
    writer = hold(jobs, temporary, job_env(mc.home, sid, SESSION))
    wait_file(mc, temporary, session_id=sid)
    writer.terminate()
    writer.wait(timeout=5)
    output = temporary.rename(tmp_path / "shard.bin")
    board.restart()
    body = scan_done(mc)
    assert rows(body) == [(str(output), GIB + 1, "present", SESSION, sid)], body


def test_digest_pass_that_raises_is_logged_and_later_passes_are_digested(tmp_path, caplog):
    """A failing digest pass is logged with its traceback, the next pass is still digested, and the first scan finishes."""
    now = now_ts()
    written = tmp_path / "later.bin"
    tool = file_tool("Write", {"file_path": str(written)}, "Wrote /x", str(tmp_path), at(now, -8), at(now, -4))
    assert tool is not None
    server = MagicMock(config=SimpleNamespace(home=tmp_path))
    sampler = FileSampler(server)
    sampler.polled = True
    original = sampler.digest_pass
    seen: list[str] = []
    digested: list[str] = []

    async def flaky(sources):
        seen.append(sources[0][0])
        if len(seen) == 1:
            raise RuntimeError("digest pass boom")
        await original(sources)
        digested.append(sources[0][0])

    sampler.digest_pass = flaky

    async def run():
        sampler.queue_evidence([("first", tmp_path, [tool])])
        sampler.queue_evidence([("second", tmp_path, [tool])])
        await sampler.digest_task
        await sampler.sample({}, {})

    with caplog.at_level(logging.ERROR, logger="flotilla.infra.files"):
        asyncio.run(run())

    assert seen == ["first", "second"], seen
    assert digested == ["second"], digested
    failures = [r for r in caplog.records if r.name == "flotilla.infra.files" and r.exc_info]
    assert len(failures) == 1, caplog.records
    assert "digest pass boom" in str(failures[0].exc_info[1]), failures[0].exc_info
    assert sampler.scanning is False


def test_file_tool_returns_none_for_old_bad_timestamp_or_non_dict_arguments(tmp_path):
    """A shell result that is otherwise valid is kept, but one older than 30 days, with a bad timestamp, or with non-dict arguments gives None."""
    now = now_ts()
    cwd = str(tmp_path)
    command = {"command": f"generate > {tmp_path / 'out.bin'}", "cwd": cwd}
    kept = file_tool("Bash", command, "", cwd, at(now, -8), at(now, -4))
    assert kept is not None, "control: a recent shell result with dict arguments is kept"

    old = at(now, -31 * 24 * 3600)
    assert file_tool("Bash", command, "", cwd, old, old) is None
    assert file_tool("Bash", command, "", cwd, "not-a-time", "not-a-time") is None
    assert file_tool("Bash", command, "", cwd, at(now, -8), "not-a-time") is None
    assert file_tool("Bash", f"generate > {tmp_path / 'out.bin'}", "", cwd, at(now, -8), at(now, -4)) is None
    assert file_tool("Bash", [command], "", cwd, at(now, -8), at(now, -4)) is None


def test_file_tool_keeps_only_the_fields_the_digest_needs(tmp_path):
    """A shell call keeps only its cwd and command, and a Write call keeps its file path, dropping the full Write content and other arguments."""
    now = now_ts()
    cwd = str(tmp_path)
    destination = tmp_path / "written.bin"
    shell = file_tool(
        "Bash",
        {"command": f"generate > {tmp_path / 'out.bin'}", "cwd": cwd, "description": "make a file", "timeout": 5000},
        "",
        cwd,
        at(now, -8),
        at(now, -4),
    )
    assert shell is not None
    assert set(shell.args) == {"cwd", "command"}, shell.args
    assert shell.args["command"] == f"generate > {tmp_path / 'out.bin'}", shell.args
    assert shell.args["cwd"] == cwd, shell.args

    write = file_tool(
        "Write",
        {"file_path": str(destination), "content": "x" * 100_000, "cwd": cwd},
        "Wrote /x",
        cwd,
        at(now, -8),
        at(now, -4),
    )
    assert write is not None
    assert "content" not in write.args, write.args
    assert write.args["file_path"] == str(destination), write.args
    kept_values = {key: value for key, value in write.args.items() if value is not None}
    assert set(kept_values) <= {"cwd", "file_path"}, write.args
