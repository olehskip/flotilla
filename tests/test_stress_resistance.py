"""Regression tests for backend stress resistance and hot-loop indexing/caching."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from flotilla import control
from flotilla.coordination import interactive_requests, questions
from flotilla.infra import subproc
from flotilla.lifecycle import chat as chat_mod
from flotilla.lifecycle import lifecycle_policy, worktrees
from flotilla.usage.usage import UsageCounter, session_result


def test_subproc_capture_command_ignores_process_lookup_error_on_timeout(monkeypatch):
    """A timed-out probe that exits right before SIGKILL must not raise ProcessLookupError."""

    class AlreadyExitedProcess:
        def __init__(self):
            self.waited = False
            self.returncode = -9

        async def communicate(self):
            await asyncio.sleep(5)
            return b"", b""

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            self.waited = True
            return -9

    proc = AlreadyExitedProcess()

    async def fake_spawn(argv, **options):
        return proc

    monkeypatch.setattr(subproc, "spawn", fake_spawn)
    code, out, err = asyncio.run(subproc.capture_command("fake-tool", "--version", timeout=0.01))
    assert (code, out, err) == (-1, b"", b"")
    assert proc.waited is True


def test_board_policy_index_matches_unindexed_counts():
    """One-pass board_policy_index matches direct scans for questions, alerts, delegates, and runs."""
    board = {
        "questions": {
            "q1": {"session": "s1", "answered_ts": None, "dismissed_ts": None},
            "q2": {"session": "s1", "answered_ts": "2026-12-29T00:00:00Z", "dismissed_ts": None},
            "q3": {"session": "s1", "answered_ts": None, "dismissed_ts": "2026-12-29T00:00:00Z"},
            "q4": {"session": "s2", "answered_ts": None, "dismissed_ts": None},
        },
        "user_alerts": {
            "a1": {"session": "s1", "kind": "question", "resolved_ts": None, "data": {"question_id": "q1"}},
            "a2": {"session": "s1", "kind": "question", "resolved_ts": None, "data": {"source": "claude"}},
            "a3": {"session": "s1", "kind": "question", "resolved_ts": "2026-12-29T00:00:00Z", "data": {}},
            "a4": {"session": "s1", "kind": "run", "resolved_ts": None, "data": {}},
        },
        "delegates": {
            "d1": {"session": "s1", "status": "running"},
            "d2": {"session": "s1", "status": "done"},
        },
        "runs": {
            "r1": {"session": "s1", "state": "running"},
            "r2": {"session": "s1", "state": "ended"},
        },
    }
    server_plain = SimpleNamespace(log=SimpleNamespace(board=board))
    server_cached = SimpleNamespace(
        log=SimpleNamespace(board=board),
        _board_cache=lifecycle_policy.board_policy_index(board),
    )
    for sid in ("s1", "s2", "s3"):
        session = {"id": sid}
        for include_ask_user in (True, False):
            assert lifecycle_policy._question_count(
                server_cached, sid, session, None, None, 0.0, include_ask_user=include_ask_user
            ) == lifecycle_policy._question_count(
                server_plain, sid, session, None, None, 0.0, include_ask_user=include_ask_user
            )
    idx = server_cached._board_cache
    assert idx["running_delegates"] == {"s1": {"d1"}}
    assert idx["active_runs"] == {"s1": 1}


def test_worktrees_current_resolved_cache_matches_nested_and_symlinks(tmp_path: Path):
    """Cached canonical worktree resolution picks the deepest checkout including through symlinks."""
    outer = tmp_path / "repo"
    inner = outer / "nested"
    sub = inner / "src"
    sub.mkdir(parents=True)
    link = tmp_path / "link_to_sub"
    link.symlink_to(sub)
    other = tmp_path / "repo-other"
    other.mkdir()

    board = {
        "worktrees": {
            str(outer): {"path": str(outer.resolve())},
            str(inner): {"path": str(inner.resolve())},
        }
    }
    cache: dict[str, str] = {}
    assert worktrees.current(board, str(link), resolved_cache=cache) == board["worktrees"][str(inner)]
    assert worktrees.current(board, str(link), resolved_cache=cache) == board["worktrees"][str(inner)]
    assert worktrees.current(board, str(outer), resolved_cache=cache) == board["worktrees"][str(outer)]
    assert worktrees.current(board, str(other), resolved_cache=cache) is None
    assert worktrees.current(board, None, resolved_cache=cache) is None


def test_linked_calls_skips_json_decode_for_unrelated_tools(monkeypatch):
    """Passing wrapped_tools skips json.loads on unrelated tool items while still matching wrapped calls."""
    decoded_calls = 0
    real_tool_input = interactive_requests.tool_input

    def counting_tool_input(item):
        nonlocal decoded_calls
        decoded_calls += 1
        return real_tool_input(item)

    monkeypatch.setattr(interactive_requests, "tool_input", counting_tool_input)
    items = [
        {"kind": "tool", "tool": "Bash", "input": '{"command":"ls"}', "result": "ok"},
        {"kind": "tool", "tool": "Read", "input": '{"path":"a.py"}', "result": "ok"},
        {
            "kind": "tool",
            "tool": "call_mcp_tool",
            "input": '{"ServerName":"flotilla","ToolName":"ask_user","Arguments":{"question":"Pick?"}}',
            "result": '{"id":"q1"}',
        },
        {
            "kind": "tool",
            "tool": "mcp__flotilla__ask_user",
            "input": '{"question":"Second?"}',
            "result": '{"id":"q2"}',
        },
    ]
    asked = [
        {"id": "q1", "question": "Pick?", "options": None, "multi": False, "answer": None, "answered_ts": None, "dismissed_ts": None},
        {"id": "q2", "question": "Second?", "options": None, "multi": False, "answer": None, "answered_ts": None, "dismissed_ts": None},
    ]
    linked = questions.chat_user_questions(items, asked)
    assert sorted(linked.keys()) == [2, 3]
    assert decoded_calls == 1


def test_chat_reader_version_increments_on_tool_result_mutation():
    """In-place tool_result updates increment ChatReader.version so segment caches invalidate."""
    reader = chat_mod.ChatReader()
    v0 = reader.version
    reader.add(
        {
            "type": "assistant",
            "timestamp": "2026-12-29T10:00:00Z",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "echo hi"}}
                ]
            },
        }
    )
    v1 = reader.version
    assert v1 > v0
    assert len(reader.items) == 1
    assert reader.items[0].get("result") is None
    reader.add(
        {
            "type": "user",
            "timestamp": "2026-12-29T10:00:01Z",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "hi"}
                ]
            },
        }
    )
    assert len(reader.items) == 1
    assert reader.items[0]["result"] == "hi"
    assert reader.version > v1


def test_session_chat_history_cache_invalidates_on_in_place_item_mutation():
    """Cached chat history refreshes when ChatReader updates an open tool item in place."""
    reader = chat_mod.ChatReader()
    reader.add(
        {
            "type": "assistant",
            "timestamp": "2026-12-29T10:00:00Z",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "echo hi"}}
                ]
            },
        }
    )
    main = SimpleNamespace(chat=reader)
    session = {"id": "s1", "name": "worker", "driver": "claude"}
    server = SimpleNamespace(
        log=SimpleNamespace(
            driver_switches={},
            session_ids={"worker": "conv-1"},
            conversation_drivers={},
            board={"git_activity": {}, "auto_reloads": {}, "compaction_events": {}},
        ),
        transcripts={"conv-1": SimpleNamespace(main=main)},
        transcript_git_pending={},
        _chat_segment_cache={},
    )
    items1, _ = control.session_chat_history(server, "worker", session, with_sources=False)
    assert items1[0].get("result") is None
    items1_cached, _ = control.session_chat_history(server, "worker", session, with_sources=False)
    assert items1_cached[0] is items1[0]

    reader.add(
        {
            "type": "user",
            "timestamp": "2026-12-29T10:00:01Z",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "done"}
                ]
            },
        }
    )
    items2, _ = control.session_chat_history(server, "worker", session, with_sources=False)
    assert items2[0]["result"] == "done"


def test_cached_usage_reuses_combined_multi_driver_result(monkeypatch):
    """Server.cached_usage avoids recomputing combine() when per-driver usage dicts are unchanged."""
    from flotilla import server as server_mod

    combine_calls = 0
    real_combine = server_mod.combine

    def counting_combine(parts):
        nonlocal combine_calls
        combine_calls += 1
        return real_combine(parts)

    monkeypatch.setattr(server_mod, "combine", counting_combine)
    c1 = UsageCounter()
    c2 = UsageCounter()
    u1 = session_result(c1.result(), [])
    u2 = session_result(c2.result(), [])
    srv = server_mod.Server.__new__(server_mod.Server)
    srv._combined_usage_cache = {}
    srv.usage_cache = {
        ("s1", None): ((), c1, {}, u1),
        ("s1", "claude"): ((), c1, {}, u1),
        ("s1", "antigravity"): ((), c2, {}, u2),
    }
    srv.log = SimpleNamespace(board={"sessions": {"worker": {"id": "s1"}}})
    srv.conversation_transcripts = lambda name: [SimpleNamespace(usage=u1), SimpleNamespace(usage=u2)]
    srv.conversation_providers = lambda name: ["claude", "antigravity"]

    first = srv.cached_usage("worker")
    second = srv.cached_usage("worker")
    assert first is second
    assert combine_calls == 2  # session + total computed once, reused on second call
