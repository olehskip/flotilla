"""Public request and transcript coordination tests for serve cold start."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager

import pytest
from board_fixtures import (
    T0,
    ZERO_TOKENS,
    assistant,
    at,
    fixture_f,
    send_message,
    subagent,
    text,
    usage,
    user_prompt,
)
from httpx2 import ASGITransport, AsyncClient
from inproc_fixtures import InprocFlotilla
from test_r3_z import boundary, summary_record
from test_session_git_work import activity, append, commit, repository, run

from flotilla.lifecycle import git_work
from flotilla.infra.jsonl import Tail
from flotilla.lifecycle.transcripts import SessionTranscripts


class ReadGate:
    """Hold a synchronous I/O boundary until the scenario releases it."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def hold(self):
        """Notify the test from a worker thread and wait for cleanup or release."""
        self.loop.call_soon_threadsafe(self.entered.set)
        assert self.release.wait(15), "test never released the transcript read gate"

    async def wait(self):
        """Wait for the worker to reach the intended boundary."""
        await asyncio.wait_for(self.entered.wait(), 5)


@pytest.fixture
def cold_board(monkeypatch):
    """Provide an isolated real server and routes with no host network targets."""
    inproc = InprocFlotilla()
    for key in (
        "HOME",
        "FLOTILLA_HOME",
        "FLOTILLA_DOCKER",
        "FLOTILLA_CLAUDE_HOME",
    ):
        monkeypatch.setenv(key, inproc.env()[key])
    for key in ("GITLAB_TOKEN", "FLOTILLA_TELEGRAM_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    try:
        inproc.start_server()
        yield inproc
    finally:
        inproc.cleanup()


def add_session(board, name, conversation, *, identity=None, directory=None):
    """Seed a durable session and a real Claude transcript file."""
    board._server.log.append(
        {
            "type": "session_new",
            "ts": T0,
            "name": name,
            "agent": "claude",
            "kind": "sdk",
            "driver": "claude",
            "id": identity or f"owner-{name}",
            "screen": f"flotilla_{name}",
            "dir": str(directory or board.home),
            "session_id": conversation,
        }
    )
    write_turn(board, conversation, f"Prompt for {conversation}", "one", 0, 7, 3)


def write_turn(
    board, conversation, prompt, message_id, when, input_tokens, output_tokens
):
    """Append one complete user/assistant turn to an isolated transcript."""
    append(
        board.transcript(conversation),
        user_prompt(at(T0, when), prompt, sid=conversation),
        assistant(
            at(T0, when + 1),
            message_id,
            [text("Answer")],
            usage(input_tokens, output_tokens, 0, 0),
            sid=conversation,
        ),
    )


def conversation_change(board, name, previous, current, *, reason="clear", when=20):
    """Apply the durable event produced by a successful conversation switch."""
    board._server.log.append(
        {
            "type": "session_conversation",
            "ts": at(T0, when),
            "name": name,
            "previous": previous,
            "session_id": current,
            "reason": reason,
            "snapshot": None,
            "restored_from": None,
        }
    )


def user_items(page):
    """Return user transcript items in API order."""
    return [item["text"] for item in page["items"] if item["kind"] == "user"]


def client_for(board):
    """Send requests to the actual FastAPI app on the poller's event loop."""
    return AsyncClient(
        transport=ASGITransport(app=board._client.app),
        base_url="http://testserver",
        auth=("flotilla", "pw"),
    )


async def get(client, path, *, status=200):
    """Require the documented response before the two-second request bound."""
    try:
        response = await asyncio.wait_for(client.get(path), 2)
    except TimeoutError:
        pytest.fail(f"{path} still waited for a gated transcript read")
    assert response.status_code == status, response.text
    return response.json()


@asynccontextmanager
async def polling(board, *gates):
    """Run the actual background poller and release its I/O gates on exit."""
    task = asyncio.create_task(board._server.run_polls())
    try:
        yield
    finally:
        for gate in gates:
            gate.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def cli_board(board):
    """Call the actual CLI through the isolated server's control socket."""
    async with await asyncio.start_unix_server(
        board._server.handle_client, str(board.state / "flotilla.sock")
    ):
        result = await asyncio.to_thread(board.cli, "board", timeout=2)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("phase", ["transcript", "git"])
def test_cold_read_of_a_does_not_block_b_chat_usage_or_board(
    cold_board, monkeypatch, tmp_path, phase
):
    """D1: Board, CLI, chat and usage finish before an unrelated gated read."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-now", directory=repo)
    add_session(board, "b", "b-now")
    add_session(board, "c", "c-now")
    if phase == "git":
        _, output = commit(repo, "Observed once")
        append(
            board.transcript("a-now"),
            *run("git-a", "git commit -m 'Observed once'", output),
        )

    async def scenario():
        """Gate A and check the independent API and socket responses."""
        gate = ReadGate()
        original_update = SessionTranscripts.update
        original_git = git_work.run_git_status

        def update(reader, *args, **kwargs):
            """Gate A's transcript boundary before running the real update."""
            if phase == "transcript" and reader.session_id == "a-now":
                gate.hold()
            return original_update(reader, *args, **kwargs)

        def read_git(path, *args, **kwargs):
            """Gate the scratch Git read and still execute the actual command."""
            if phase == "git" and path == repo:
                gate.hold()
            return original_git(path, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        monkeypatch.setattr(git_work, "run_git_status", read_git)
        async with client_for(board) as client, polling(board, gate):
            await gate.wait()
            api_board = await get(client, "/api/board")
            assert set(api_board["sessions"]) == {"a", "b", "c"}
            assert user_items(await get(client, "/api/sessions/b/chat")) == [
                "Prompt for b-now"
            ]
            tokens = (await get(client, "/api/sessions/b/usage"))["total"]["tokens"]
            assert tokens == {**ZERO_TOKENS, "input": 7, "output": 3}
            await get(client, "/api/sessions/missing/chat", status=404)
            assert set((await cli_board(board))["sessions"]) == {"a", "b", "c"}
            assert not gate.release.is_set()

    asyncio.run(scenario())


def test_unattended_warmup_reads_all_current_conversations_before_history(
    cold_board, monkeypatch
):
    """D2: Both current conversations load before an older one can gate warm-up."""
    board = cold_board
    for name in ("a", "b"):
        add_session(board, name, f"{name}-old")
        conversation_change(board, name, f"{name}-old", f"{name}-now")
        write_turn(board, f"{name}-now", f"Current {name}", f"{name}-reply", 21, 5, 2)

    async def scenario():
        """Observe current and old read entry without polling the files."""
        gate = ReadGate()
        both_old = asyncio.Event()
        original = SessionTranscripts.update
        entries = []
        completed_history = set()
        lock = threading.Lock()

        def update(reader, *args, **kwargs):
            """Hold the first historical entry until the current projection is checked."""
            sid = reader.session_id
            with lock:
                first_old = sid.endswith("-old") and not any(
                    previous.endswith("-old") for previous in entries
                )
                entries.append(sid)
            if first_old:
                gate.hold()
            new = original(reader, *args, **kwargs)
            with lock:
                if sid.endswith("-old"):
                    completed_history.add(sid)
                    if completed_history == {"a-old", "b-old"}:
                        gate.loop.call_soon_threadsafe(both_old.set)
            return new

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client, polling(board, gate):
            await gate.wait()
            with lock:
                first_old_index = next(
                    i for i, sid in enumerate(entries) if sid.endswith("-old")
                )
                assert set(entries[:first_old_index]) == {"a-now", "b-now"}
            for name in ("a", "b"):
                page = await get(client, f"/api/sessions/{name}/chat")
                assert user_items(page) == [f"Current {name}"]
            gate.release.set()
            await asyncio.wait_for(both_old.wait(), 5)
            assert completed_history == {"a-old", "b-old"}

    asyncio.run(scenario())


def test_cancelled_foreground_reader_cannot_overlap_a_replacement(
    cold_board, monkeypatch
):
    """D3: Canceling the request leaves one worker and later usage counts an append once."""
    board = cold_board
    add_session(board, "a", "a-now")
    add_session(board, "b", "b-now")

    async def scenario():
        """Cancel the first waiter while its actual synchronous reader is gated."""
        gate = ReadGate()
        original = SessionTranscripts.update
        counts = {"active": 0, "max": 0}
        lock = threading.Lock()

        def update(reader, *args, **kwargs):
            """Track concurrent entries to A's reader without changing its results."""
            if reader.session_id != "a-now":
                return original(reader, *args, **kwargs)
            with lock:
                counts["active"] += 1
                counts["max"] = max(counts["active"], counts["max"])
            try:
                gate.hold()
                return original(reader, *args, **kwargs)
            finally:
                with lock:
                    counts["active"] -= 1

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client:
            first = asyncio.create_task(client.get("/api/sessions/a/chat"))
            try:
                await gate.wait()
                first.cancel()
                write_turn(board, "a-now", "Appended while paused", "two", 10, 4, 2)
                retry = asyncio.create_task(client.get("/api/sessions/a/usage"))
                refresh = asyncio.create_task(board._server.read_transcripts(["a"]))
                try:
                    assert user_items(await get(client, "/api/sessions/b/chat")) == [
                        "Prompt for b-now"
                    ]
                    gate.release.set()
                    response = await asyncio.wait_for(retry, 5)
                    await asyncio.wait_for(refresh, 5)
                    assert response.status_code == 200, response.text
                    assert response.json()["total"]["tokens"] == {
                        **ZERO_TOKENS,
                        "input": 11,
                        "output": 5,
                    }
                    page = await get(client, "/api/sessions/a/chat")
                    assert user_items(page) == [
                        "Prompt for a-now",
                        "Appended while paused",
                    ]
                    assert counts["max"] == 1
                finally:
                    gate.release.set()
                    await asyncio.gather(retry, refresh, return_exceptions=True)
            finally:
                gate.release.set()
                await asyncio.gather(first, return_exceptions=True)

    asyncio.run(scenario())


def test_forgotten_session_read_cannot_publish_into_a_reused_name(
    cold_board, monkeypatch
):
    """D4: A replacement gets its own projection while the forgotten reader is gated."""
    board = cold_board
    add_session(board, "a", "a-old", identity="forgotten-owner")
    append(
        board.transcript("a-old"),
        send_message(at(T0, 7), {"to": "peer", "message": "Old evidence"}),
    )

    async def scenario():
        """Release the worker only after checking replacement chat and usage."""
        gate = ReadGate()
        original = SessionTranscripts.update

        def update(reader, *args, **kwargs):
            """Hold only the old conversation."""
            if reader.session_id == "a-old":
                gate.hold()
            return original(reader, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client:
            old = asyncio.create_task(board._server.read_transcripts(["a"]))
            try:
                await gate.wait()
                board._server.log.append({"type": "session_forget", "name": "a"})
                add_session(board, "a", "a-new", identity="replacement-owner")
                assert user_items(await get(client, "/api/sessions/a/chat")) == [
                    "Prompt for a-new"
                ]
                assert (await get(client, "/api/sessions/a/usage"))["total"][
                    "tokens"
                ] == {**ZERO_TOKENS, "input": 7, "output": 3}
                gate.release.set()
                await asyncio.wait_for(old, 5)
                page = await get(client, "/api/sessions/a/chat")
                assert user_items(page) == ["Prompt for a-new"]
                assert not any(
                    event["type"] == "message" and event.get("text") == "Old evidence"
                    for event in board._server.log.events
                )
            finally:
                gate.release.set()
                await asyncio.gather(old, return_exceptions=True)

    asyncio.run(scenario())


def test_first_usage_deduplicates_hidden_and_restored_conversations(cold_board):
    """D5: Cold explicit usage merges history once while chat shows current restored items."""
    board = cold_board
    add_session(board, "a", "original")
    board.transcript("original").unlink()
    records = fixture_f(sid="original")
    append(board.transcript("original"), *records)
    conversation_change(board, "a", "original", "hidden")
    write_turn(board, "hidden", "Hidden after restore", "only-hidden", 110, 5, 2)
    conversation_change(board, "a", "hidden", "restored", reason="restore", when=120)
    append(
        board.transcript("restored"),
        *[{**record, "sessionId": "restored"} for record in records],
    )
    for conversation in ("original", "restored"):
        path = (
            board.transcript(conversation).with_suffix("")
            / "subagents"
            / "agent-shared.jsonl"
        )
        append(
            path,
            *subagent(
                T0, 40, 4, "Inspect a file", "same-subagent-answer", conversation
            ),
        )

    async def scenario():
        """Read the exact total and current chat from previously cold routes."""
        async with client_for(board) as client:
            result = await get(client, "/api/sessions/a/usage")
            assert result["total"]["tokens"] == {
                **ZERO_TOKENS,
                "input": 23,
                "output": 50,
                "cache_write_5m": 100,
                "cache_read": 200,
            }
            assert [(sub["id"], sub["tokens"]) for sub in result["subagents"]] == [
                ("shared", {**ZERO_TOKENS, "input": 2, "output": 3})
            ]
            assert result["total"]["tools"] == {
                "Bash": {"calls": 1, "seconds": 10.0},
                "Read": {"calls": 2, "seconds": 4.0},
            }
            assert user_items(await get(client, "/api/sessions/a/chat")) == [
                "list the files",
                "thanks",
            ]

    asyncio.run(scenario())


def test_concurrent_reads_publish_git_message_and_compaction_once(cold_board, tmp_path):
    """D6: Real Git, peer messages, and native compactions survive cold replay once."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-now", directory=repo)
    commit_hash, output = commit(repo, "Keep this change")
    append(
        board.transcript("a-now"),
        *run("git-a", "git commit -m 'Keep this change'", output, when=5),
        send_message(at(T0, 8), {"to": "peer", "message": "One observation"}),
        boundary(at(T0, 9), "auto", 500000, 900),
        summary_record(at(T0, 10)),
    )

    async def scenario():
        """Race three read callers and assert semantic payload and durable effects."""
        async with client_for(board) as client:
            page, _, _ = await asyncio.gather(
                get(client, "/api/sessions/a/chat"),
                get(client, "/api/sessions/a/usage"),
                board._server.read_transcripts(["a"]),
            )
            assert [record["hash"] for record in activity(page, "git-a")] == [
                commit_hash
            ]
            compactions = [
                item["pre_tokens"]
                for item in page["items"]
                if item["kind"] == "compaction"
            ]
            assert compactions == [500000]
            assert (
                len(
                    [
                        event
                        for event in board._server.log.events
                        if event["type"] == "git_activity"
                    ]
                )
                == 1
            )
            messages = [
                event["text"]
                for event in board._server.log.events
                if event["type"] == "message" and event.get("text") == "One observation"
            ]
            assert messages == ["One observation"]
            assert set((await cli_board(board))["sessions"]) == {"a"}

    asyncio.run(scenario())
    board.stop_server()
    board.start_server()
    asyncio.run(scenario())


def test_failed_background_read_retries_without_starving_another_session(
    cold_board, monkeypatch
):
    """D7: A transient worker failure preserves B's availability and A's next read."""
    board = cold_board
    add_session(board, "a", "a-now")
    add_session(board, "b", "b-now")

    async def scenario():
        """Fail A once at its transcript boundary and subsequently use the actual reader."""
        gate = ReadGate()
        original = SessionTranscripts.update

        def update(reader, *args, **kwargs):
            """Inject a one-off read error before A's file is consumed."""
            if reader.session_id == "a-now" and not gate.release.is_set():
                gate.hold()
                raise OSError("transcript unavailable on first read")
            return original(reader, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client:
            attempt = asyncio.create_task(board._server.read_transcripts(["a"]))
            try:
                await gate.wait()
                assert user_items(await get(client, "/api/sessions/b/chat")) == [
                    "Prompt for b-now"
                ]
                gate.release.set()
                await asyncio.wait_for(
                    asyncio.gather(attempt, return_exceptions=True), 5
                )
                page = await get(client, "/api/sessions/a/chat")
                assert user_items(page) == ["Prompt for a-now"]
                assert (await get(client, "/api/sessions/a/usage"))["total"][
                    "tokens"
                ] == {
                    **ZERO_TOKENS,
                    "input": 7,
                    "output": 3,
                }
            finally:
                gate.release.set()
                await asyncio.gather(attempt, return_exceptions=True)

    asyncio.run(scenario())


def test_pending_read_follows_stable_identity_after_rename(cold_board, monkeypatch):
    """D4: A pending read publishes its evidence to the same session's new name."""
    board = cold_board
    add_session(board, "a", "a-now")
    append(
        board.transcript("a-now"),
        send_message(at(T0, 7), {"to": "peer", "message": "Rename evidence"}),
    )

    async def scenario():
        """Apply the durable rename while the read worker is inside the gate."""
        gate = ReadGate()
        original = SessionTranscripts.update

        def update(reader, *args, **kwargs):
            """Keep the one reader unchanged until the new name is visible."""
            if reader.session_id == "a-now":
                gate.hold()
            return original(reader, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client:
            pending = asyncio.create_task(board._server.read_transcripts(["a"]))
            try:
                await gate.wait()
                board._server.log.append(
                    {"type": "session_rename", "old": "a", "new": "renamed"}
                )
                await get(client, "/api/sessions/a/chat", status=404)
                gate.release.set()
                results = await asyncio.wait_for(
                    asyncio.gather(pending, return_exceptions=True), 5
                )
                assert results == [None], (
                    f"rename discarded or broke the pending read: {results!r}"
                )
                assert user_items(await get(client, "/api/sessions/renamed/chat")) == [
                    "Prompt for a-now"
                ]
                matching = [
                    event["seen_in"]
                    for event in board._server.log.events
                    if event["type"] == "message"
                    and event.get("text") == "Rename evidence"
                ]
                assert matching == ["renamed"]
            finally:
                gate.release.set()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())


def test_cold_usage_reads_one_delegate_transcript_for_all_conversations(
    cold_board, monkeypatch
):
    """D5/D8: Shared delegate JSONL is consumed once and keeps exact usage attribution."""
    board = cold_board
    add_session(board, "a", "initial")
    conversation_change(board, "a", "initial", "middle")
    write_turn(board, "middle", "Second conversation", "middle-reply", 25, 4, 2)
    conversation_change(board, "a", "middle", "current", when=30)
    write_turn(board, "current", "Current conversation", "current-reply", 35, 3, 1)
    delegate = board.state / "delegates" / "owner-a" / "d1.jsonl"
    append(delegate, *subagent(T0, 27, 1, "Review the change", "delegate-reply"))
    board._server.log.append(
        {
            "type": "delegate_start",
            "ts": at(T0, 27),
            "id": "d1",
            "session": "owner-a",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "access": "full",
            "cwd": str(board.home),
            "prompt_head": "Review the change",
        }
    )
    board._server.log.append(
        {"type": "delegate_done", "ts": at(T0, 29), "id": "d1", "status": "done"}
    )
    original = Tail.read_lines
    delegate_read_sizes = []

    def read_lines(tail):
        """Count returned records from the actual delegate file read boundary."""
        changed, rows = original(tail)
        if tail.path == delegate:
            delegate_read_sizes.append(len(rows))
        return changed, rows

    monkeypatch.setattr(Tail, "read_lines", read_lines)

    async def scenario():
        """Verify a cold first request and a repeated request use the same exact totals."""
        async with client_for(board) as client:
            for _ in range(2):
                result = await get(client, "/api/sessions/a/usage")
                assert [(sub["id"], sub["tokens"]) for sub in result["subagents"]] == [
                    ("d1", {**ZERO_TOKENS, "input": 2, "output": 3})
                ]
                assert result["total"]["tokens"] == {
                    **ZERO_TOKENS,
                    "input": 16,
                    "output": 9,
                }
            assert sum(delegate_read_sizes) == 2, delegate_read_sizes

    asyncio.run(scenario())


def test_current_chat_does_not_wait_for_same_sessions_historical_git(
    cold_board, monkeypatch, tmp_path
):
    """D2: Older Git observation does not delay a read of the same session's current chat."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-old", directory=repo)
    commit_hash, output = commit(repo, "Historical Git")
    append(
        board.transcript("a-old"),
        *run("git-old", "git commit -m 'Historical Git'", output),
    )
    conversation_change(board, "a", "a-old", "a-now")
    write_turn(board, "a-now", "Current prompt", "current-reply", 25, 4, 2)

    async def scenario():
        """Keep the one historical Git operation behind a gate until current chat returns."""
        gate = ReadGate()
        original_git = git_work.run_git_status

        def read_git(path, *args, **kwargs):
            """Gate the scratch repository read started by the old tool result."""
            if path == repo:
                gate.hold()
            return original_git(path, *args, **kwargs)

        monkeypatch.setattr(git_work, "run_git_status", read_git)
        async with client_for(board) as client, polling(board, gate):
            await gate.wait()
            page = await get(client, "/api/sessions/a/chat")
            assert user_items(page) == ["Current prompt"]
            assert not gate.release.is_set()
            gate.release.set()
            observed = await get(client, "/api/sessions/a/git")
            assert [record["hash"] for record in observed["commits"]] == [commit_hash]

    asyncio.run(scenario())


def test_current_chat_cursor_preserves_deferred_git_evidence(
    cold_board, monkeypatch, tmp_path
):
    """D2/D6: The first cursor cannot hide a current tool's Git evidence after warming."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-old", directory=repo)
    conversation_change(board, "a", "a-old", "a-now")
    write_turn(board, "a-now", "Current prompt", "current-reply", 25, 4, 2)
    commit_hash, output = commit(repo, "Current Git")
    tool_id = "git-current"
    append(
        board.transcript("a-now"),
        *run(tool_id, "git commit -m 'Current Git'", output, when=30),
    )

    async def scenario():
        """Use the first response's actual cursor after the public Git view is warm."""
        gate = ReadGate()
        original = SessionTranscripts.update

        def update(reader, *args, **kwargs):
            """Hold only the old conversation's transcript."""
            if reader.session_id == "a-old":
                gate.hold()
            return original(reader, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        async with client_for(board) as client, polling(board, gate):
            await gate.wait()
            first = await get(client, "/api/sessions/a/chat")
            assert user_items(first) == ["Current prompt"]
            assert not gate.release.is_set()
            gate.release.set()
            observed = await get(client, "/api/sessions/a/git")
            assert [record["hash"] for record in observed["commits"]] == [commit_hash]
            full = await get(client, "/api/sessions/a/chat")
            assert [record["hash"] for record in activity(full, tool_id)] == [
                commit_hash
            ]
            next_page = await get(
                client, f"/api/sessions/a/chat?after={first['cursor']}"
            )
            delivered = {
                record["hash"]
                for page in (first, next_page)
                for item in page["items"]
                if item.get("id") == tool_id
                for record in item.get("git_activity", [])
            }
            assert delivered == {commit_hash}, (first["cursor"], next_page["cursor"])

    asyncio.run(scenario())


def test_foreground_chat_reloads_conversation_switched_during_git(
    cold_board, monkeypatch, tmp_path
):
    """D4/D6: A pending chat read cannot return the new ID with an unread current transcript."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-old", directory=repo)
    _, output = commit(repo, "Initial Git")
    append(
        board.transcript("a-old"),
        *run("git-old", "git commit -m 'Initial Git'", output),
    )

    async def scenario():
        """Switch the durable conversation while the foreground read is in Git."""
        gate = ReadGate()
        original_git = git_work.run_git_status

        def read_git(path, *args, **kwargs):
            """Hold the Git operation attached to the original conversation."""
            if path == repo:
                gate.hold()
            return original_git(path, *args, **kwargs)

        monkeypatch.setattr(git_work, "run_git_status", read_git)
        async with client_for(board) as client:
            request = asyncio.create_task(get(client, "/api/sessions/a/chat"))
            try:
                await gate.wait()
                conversation_change(board, "a", "a-old", "a-now")
                write_turn(board, "a-now", "Current prompt", "current-reply", 25, 4, 2)
                gate.release.set()
                reply = await request
                assert reply["session_id"] == "a-now"
                assert user_items(reply) == ["Current prompt"]
                assert all(item.get("id") != "git-old" for item in reply["items"])
            finally:
                gate.release.set()
                await asyncio.gather(request, return_exceptions=True)

    asyncio.run(scenario())


def test_current_chat_does_not_wait_for_old_git_queued_by_cancelled_usage(
    cold_board, monkeypatch, tmp_path
):
    """D2/D3: A canceled Usage waiter cannot leave current Chat blocked on its old Git work."""
    board = cold_board
    repo = repository(tmp_path)
    add_session(board, "a", "a-old", directory=repo)
    commit_hash, output = commit(repo, "Historical Git")
    append(
        board.transcript("a-old"),
        *run("git-old", "git commit -m 'Historical Git'", output),
    )
    conversation_change(board, "a", "a-old", "a-now")
    write_turn(board, "a-now", "Current prompt", "current-reply", 25, 4, 2)

    async def scenario():
        """Cancel the waiter, allow historical parsing to finish, then open current Chat."""
        old_read = ReadGate()
        old_git = ReadGate()
        original_git = git_work.run_git_status
        original_update = SessionTranscripts.update

        def update(reader, *args, **kwargs):
            """Gate the historical reader started by the explicit Usage request."""
            if reader.session_id == "a-old":
                old_read.hold()
            return original_update(reader, *args, **kwargs)

        def read_git(path, *args, **kwargs):
            """Hold the real Git observation of the old commit."""
            if path == repo:
                old_git.hold()
            return original_git(path, *args, **kwargs)

        monkeypatch.setattr(SessionTranscripts, "update", update)
        monkeypatch.setattr(git_work, "run_git_status", read_git)
        async with client_for(board) as client:
            request = asyncio.create_task(client.get("/api/sessions/a/usage"))
            try:
                await old_read.wait()
                worker = board._server.transcript_reads[("owner-a", "a-old")]
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                old_read.release.set()
                await asyncio.wait_for(asyncio.shield(worker), 5)
                page = await get(client, "/api/sessions/a/chat")
                assert user_items(page) == ["Current prompt"]
                assert not old_git.release.is_set()
                old_git.release.set()
                observed = await get(client, "/api/sessions/a/git")
                assert [record["hash"] for record in observed["commits"]] == [
                    commit_hash
                ]
            finally:
                old_read.release.set()
                old_git.release.set()
                await asyncio.gather(request, return_exceptions=True)
                await board._server.stop_transcript_reads()

    asyncio.run(scenario())
