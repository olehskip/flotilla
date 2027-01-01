"""Codex app-server parity through the runner, board API, and native protocol fake."""

from datetime import datetime

import pytest
from codex_fake import (
    LIMITS, agent_item, append, chat, codex_id, observations, requests, turn_record, user_item,
)
from conftest import FAILING_START_SECONDS, needs_screen, wait_for
from ctl_fixtures import cli, post
from sdk_fixtures import RunnerConn, runner_sock, sdk_new, wait_runner
from test_codex_driver import board, send

pytestmark = needs_screen


def conversation(board, name):
    """Return the board conversation ID after the runner is ready."""
    return board.wait_session(name, {"running": True}, timeout=20)["session_id"]


def answer(board, name, prompt):
    """Send text and wait for its assistant completion and an idle runner."""
    send(board, name, prompt)
    assert wait_for(lambda: ("assistant", f"ack: {prompt}") in chat(board, name), 12, 0.1)
    assert board.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"


def snapshot(board, name, version):
    """Return the files in the named snapshot, byte for byte."""
    stable_id = board.board()["sessions"][name]["id"]
    folder, = (board.state / "snapshots" / stable_id).glob(f"{version}-*")
    return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_codex_clear_and_repeated_restore_fork_saved_thread(board):
    """D1, D6: every restore forks the untouched snapshot with the same developer instructions."""
    name, sid = sdk_new(board, "--driver", "codex")
    original_native = codex_id(board, sid)
    answer(board, name, "keep this")
    saved_chat = chat(board, name)
    original_history = board.out / "codex" / f"{original_native}.history.jsonl"
    original_bytes = original_history.read_bytes()

    status, body = post(board, f"/api/sessions/{name}/clear", {}, timeout=110)
    assert (status, body.get("snapshot")) == (200, "v1"), body
    clear_sid = conversation(board, name)
    assert clear_sid != sid
    assert codex_id(board, clear_sid) != original_native
    assert chat(board, name) == []
    trusted_copy = snapshot(board, name, "v1")
    assert any(original_native.encode() in data for path, data in trusted_copy.items() if path.suffix == ".json")
    assert any(b"ack: keep this" in data for path, data in trusted_copy.items() if path.suffix == ".jsonl")

    restored_native_ids = []
    for next_snapshot in ("v2", "v3"):
        status, body = post(board, f"/api/sessions/{name}/snapshots/v1/restore", {}, timeout=110)
        assert (status, body.get("snapshot")) == (200, next_snapshot), body
        restored_sid = conversation(board, name)
        assert restored_sid not in (clear_sid, sid)
        native_id = codex_id(board, restored_sid)
        assert native_id != original_native
        assert wait_for(lambda: chat(board, name) == saved_chat, 12, 0.1)
        restored_native_ids.append(native_id)
        answer(board, name, f"new text {next_snapshot}")
    assert len(set(restored_native_ids)) == 2
    assert len(requests(board, "thread/fork", original_native)) == 2
    contract = (board.state / "prompts" / f"{name}.md").read_text()
    assert [r["params"]["developerInstructions"] for r in requests(board, "thread/fork", original_native)] == [contract] * 2
    assert snapshot(board, name, "v1") == trusted_copy
    assert original_history.read_bytes() == original_bytes
    assert board.get_json(f"/api/sessions/{name}/snapshots")[0]["restored_from"] == "v1"


def test_codex_restore_empty_snapshot_excludes_later_native_turn(board):
    """D1: Restore the empty checkpoint even if its original native thread gained a turn."""
    name, sid = sdk_new(board, "--driver", "codex")
    original_native = codex_id(board, sid)

    status, body = post(board, f"/api/sessions/{name}/clear", {}, timeout=110)
    assert (status, body.get("snapshot")) == (200, "v1"), body
    clear_native = codex_id(board, conversation(board, name))
    saved_snapshot = snapshot(board, name, "v1")

    native_store = board.out / "codex"
    original_history = native_store / f"{original_native}.history.jsonl"
    later_turn = turn_record(
        [user_item([{"type": "text", "text": "added after clear"}]), agent_item("later reply")],
        "completed",
    )
    later_turn["completedAt"] = later_turn["startedAt"] + 1
    append(original_history, later_turn)
    original_bytes = original_history.read_bytes()

    status, body = post(board, f"/api/sessions/{name}/snapshots/v1/restore", {}, timeout=110)
    assert status == 200, body
    restored_native = codex_id(board, conversation(board, name))
    assert restored_native not in {original_native, clear_native}
    assert chat(board, name) == []
    restored_history = native_store / f"{restored_native}.history.jsonl"
    assert (restored_history.read_bytes() if restored_history.exists() else b"") == b""
    assert len(requests(board, "thread/start")) == 3
    assert requests(board, "thread/fork", original_native) == []
    assert snapshot(board, name, "v1") == saved_snapshot
    assert original_history.read_bytes() == original_bytes


@pytest.mark.parametrize("board", [{"FLOTILLA_START_SECONDS": str(FAILING_START_SECONDS)}], indirect=True)
def test_codex_restore_fork_failure_resumes_previous_conversation(board):
    """D1: a native fork failure keeps the previous conversation and its native thread running."""
    name, sid = sdk_new(board, "--driver", "codex")
    native_id = codex_id(board, sid)
    answer(board, name, "old text")
    status, body = post(board, f"/api/sessions/{name}/clear", {}, timeout=110)
    assert status == 200, body
    current_sid = conversation(board, name)
    current_native = codex_id(board, current_sid)
    answer(board, name, "working text")
    before = chat(board, name)

    (board.out / "codex" / "refuse-fork").touch()
    status, body = post(board, f"/api/sessions/{name}/snapshots/v1/restore", {}, timeout=110)
    assert status == 500, body
    assert native_id != current_native
    assert len(requests(board, "thread/fork", native_id)) == 1
    assert conversation(board, name) == current_sid
    assert codex_id(board, current_sid) == current_native
    assert chat(board, name) == before
    answer(board, name, "still here")


@pytest.mark.parametrize("include_weekly", [True, False])
def test_codex_account_limits_use_distinct_board_rows(board, include_weekly):
    """D2: publish quota fractions and reset epochs for each present Codex window."""
    out = board.out / "codex"
    out.mkdir(exist_ok=True)
    if not include_weekly:
        (out / "omit-weekly-limit").touch()
    name, _ = sdk_new(board, "--driver", "codex")
    expected = {"codex_five_hour": (0.67, LIMITS["primary"]["resetsAt"], name)}
    if include_weekly:
        expected["codex_seven_day"] = (0.12, LIMITS["secondary"]["resetsAt"], name)

    def actual():
        """Read the displayed account windows and their reporting session."""
        return {
            row["type"]: (
                row["utilization"], int(datetime.fromisoformat(row["resets_at"]).timestamp()),
                row["source_session"],
            )
            for row in board.get_json("/api/usage-left")["limits"]
        }

    assert wait_for(lambda: actual() == expected, 12, 0.1), actual()
    assert requests(board, "account/rateLimits/read")


def test_codex_usage_deltas_survive_runner_resume(board):
    """D3: split cached reads from input, deduplicate totals, and use last-request context."""
    name, sid = sdk_new(board, "--driver", "codex")
    native_id = codex_id(board, sid)
    connection = RunnerConn(runner_sock(board, sid))
    try:
        assert connection.request({"op": "subscribe"})["ok"] is True
        answer(board, name, "measure usage")
        update = connection.wait_line(lambda event: event.get("type") == "usage")
        assert update and update["context"] == {"used": 930, "window": 2000, "pct": 46.5}, update
    finally:
        connection.close()
    first = {"input": 200, "output": 30, "cache_read": 800, "cache_write_5m": 0, "cache_write_1h": 0}

    def usage():
        """Read the session's accumulated token and cost summary."""
        return board.get_json(f"/api/sessions/{name}/usage")["total"]

    assert wait_for(lambda: usage()["tokens"] == first, 10, 0.1), usage()
    assert usage()["cost_usd"] is None
    status, body = post(board, f"/api/sessions/{name}/stop", {}, timeout=60)
    assert status == 200, body
    board.wait_session(name, {"running": False}, timeout=20)
    resumed = cli(board, "resume", name, timeout=60)
    assert resumed.returncode == 0, resumed.stderr
    assert codex_id(board, conversation(board, name)) == native_id
    answer(board, name, "measure usage again")
    expected = {**first, "input": 300, "output": 40, "cache_read": 900}
    assert wait_for(lambda: usage()["tokens"] == expected, 10, 0.1), usage()


def test_codex_chat_renders_tool_pairs_summary_and_compaction(board):
    """D12, D4: time the compaction and show one pair per wire tool, the summary only, regular text, and one compaction."""
    name, _ = sdk_new(board, "--driver", "codex")
    answer(board, name, "show tool and reasoning events")
    items = board.get_json(f"/api/sessions/{name}/chat")["items"]
    tools = [item for item in items if item["kind"] == "tool"]
    assert [tool["id"] for tool in tools] == ["command-1", "patch-1", "mcp-1"], items
    assert all(tool.get("result_ts") for tool in tools), tools
    assert [tool["error"] for tool in tools] == [False, False, True]
    assert "parity-output" in str(tools[0]["result"])
    assert "example.txt" in str(tools[1]["input"])
    assert "parity-tool-error" in str(tools[2]["result"])
    assert [item["text"] for item in items if item["kind"] == "thinking"] == ["parity summary"]
    assert [item["text"] for item in items if item["kind"] == "assistant"] == [
        "ack: show tool and reasoning events",
    ]
    assert sum(item["kind"] == "compaction" for item in items) == 1
    [boundary] = [item for item in items if item["kind"] == "compaction"]
    assert (boundary["duration_ms"] or 0) >= 200


def test_codex_controls_apply_to_subsequent_turns_across_resume(board):
    """D5: switch model and effort through the board while keeping the exact native thread."""
    name, sid = sdk_new(board, "--driver", "codex")
    original_native = codex_id(board, sid)
    answer(board, name, "before switching")
    status, body = post(board, f"/api/sessions/{name}/model", {"model": "gpt-5.2-codex"}, timeout=60)
    assert status == 200, body
    status, body = post(board, f"/api/sessions/{name}/effort", {"effort": "high"}, timeout=60)
    assert status == 200, body
    answer(board, name, "after switching")
    status, body = post(board, f"/api/sessions/{name}/stop", {}, timeout=60)
    assert status == 200, body
    assert board.wait_session(name, {"running": False}, timeout=20)["running"] is False
    resumed = cli(board, "resume", name, timeout=60)
    assert resumed.returncode == 0, resumed.stderr
    assert wait_runner(board, sid)
    answer(board, name, "after resuming")
    assert conversation(board, name) == sid
    assert codex_id(board, sid) == original_native

    turns = observations(board, "turn-settings")
    assert [(turn["text"], turn["thread"], turn["model"], turn["effort"]) for turn in turns] == [
        ("before switching", original_native, "codex-test", "medium"),
        ("after switching", original_native, "gpt-5.2-codex", "high"),
        ("after resuming", original_native, "gpt-5.2-codex", "high"),
    ]


def test_codex_pending_effort_survives_two_resumes(board):
    """D5: Keep switched effort across Stop/Resume before the next turn consumes it."""
    name, sid = sdk_new(board, "--driver", "codex")
    original_native = codex_id(board, sid)
    answer(board, name, "before idle effort switch")

    status, body = post(
        board, f"/api/sessions/{name}/effort", {"effort": "high"}, timeout=60,
    )
    assert status == 200, body
    for _ in range(2):
        status, body = post(board, f"/api/sessions/{name}/stop", {}, timeout=60)
        assert status == 200, body
        assert board.wait_session(name, {"running": False}, timeout=20)["running"] is False
        resumed = cli(board, "resume", name, timeout=60)
        assert resumed.returncode == 0, resumed.stderr
        assert wait_runner(board, sid)

    answer(board, name, "first turn after both resumes")
    turns = observations(board, "turn-settings")
    assert [(turn["text"], turn["thread"], turn["effort"]) for turn in turns] == [
        ("before idle effort switch", original_native, "medium"),
        ("first turn after both resumes", original_native, "high"),
    ]
    assert board.board()["sessions"][name]["effort"] == "high"


def test_codex_usage_prices_a_model_with_configured_rates(board):
    """D3: apply the existing rates to uncached input, cache reads, and output separately."""
    name, _ = sdk_new(board, "--driver", "codex", "--model", "claude-sonnet-4-6")
    answer(board, name, "measure usage")

    def cost():
        """Return the board's per-session total cost."""
        return board.get_json(f"/api/sessions/{name}/usage")["total"]["cost_usd"]

    expected = (200 * 3 + 800 * 0.30 + 30 * 15) / 1_000_000
    assert wait_for(lambda: cost() == pytest.approx(expected), 10, 0.1), cost()
