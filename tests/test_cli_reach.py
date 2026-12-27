"""Tests for specs/cli-reach.md D1–D12: CLI send, chat (with --follow), questions, answer, socket ops, and parity."""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import codex_fake
import pytest
from acp_fake import install_acp_fake
from board_fixtures import assistant, at, text, tool_use, usage, user_prompt
from conftest import REPO, Flotilla, needs_screen, wait_for
from ctl_fixtures import cli, events_of, lines, new_idle, now_ts, post, result, start, strip_ts
from flotilla.coordination.sends import normalized
from hypothesis import example, given, settings
from hypothesis import strategies as st
from mcp_fixtures import connect, mcp_session, stable_id
from night_helpers import flotilla_message, seed_events
from sdk_fixtures import fake_op, inbox, install_sdk_fake, sdk, sdk_new  # noqa: F401
from test_ack_empty_bubble import peer_record
from test_r3_z import boundary, summary_record
from test_serve_socket_requests import ask

pytestmark = needs_screen

SERVE_DOWN_MSG = "flotilla serve is not running; start it with flotilla up"


def cli_with_input(flotilla, *args, input_text="", env=None, timeout=30) -> subprocess.CompletedProcess:
    """Run the flotilla CLI with string stdin."""
    return subprocess.run(
        [sys.executable, "-m", "flotilla", *args],
        env=env or flotilla.env(),
        cwd=str(REPO),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def stop_session(flotilla, name):
    """Stop a running session and wait until its runner exits."""
    assert post(flotilla, f"/api/sessions/{name}/stop")[0] == 200
    s = flotilla.wait_session(name, {"running": False}, timeout=20)
    assert s and s["running"] is False, s
    assert wait_for(lambda: flotilla.runner_pid(name) is None, 20, 0.03)


def legacy_screen_session(flotilla):
    """Seed a historical non-SDK screen session on the board."""
    n = flotilla.name()
    folder = flotilla.tmp("work", n)
    folder.mkdir(parents=True, exist_ok=True)
    seed_events(
        flotilla,
        [
            {
                "ts": "2026-11-01T10:00:00.000Z",
                "type": "session_new",
                "name": n,
                "agent": "claude",
                "screen": f"scr_{n}",
                "dir": str(folder),
                "session_id": None,
                "id": f"old-{n}",
                "role": "worker",
                "repo": None,
                "branch": None,
            }
        ],
    )
    return n


def put_draft(flotilla, name, draft_text):
    headers = {"Content-Type": "application/json", "Origin": flotilla.origin}
    status, _, _ = flotilla.request("PUT", f"/api/sessions/{name}/draft", {"text": draft_text}, headers=headers)
    assert status == 200


def utc_hhmm(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC).strftime("%H:%M")


def utc_question_stamp(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


class FollowProc:
    """Manage a running `flotilla chat ... --follow` subprocess with unbuffered incremental stdout reads."""

    def __init__(self, flotilla, *args):
        self.proc = flotilla.popen(
            [sys.executable, "-m", "flotilla", *args],
            env=flotilla.env(),
            cwd=str(REPO),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self):
        fd = self.proc.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                return
            with self._lock:
                self._buf.extend(chunk)

    def output(self) -> str:
        with self._lock:
            return self._buf.decode(errors="replace")

    def wait_text(self, substring: str, timeout=10.0) -> str:
        assert wait_for(lambda: substring in self.output(), timeout, 0.05), (
            f"timed out waiting for {substring!r}; got:\n{self.output()}"
        )
        return self.output()

    def finish(self, timeout=10.0) -> tuple[int, str, str]:
        rc = self.proc.wait(timeout=timeout)
        self._thread.join(timeout=2.0)
        stderr = self.proc.stderr.read().decode(errors="replace")
        return rc, self.output(), stderr


# ---- D1: flotilla send positional text


def test_send_positional_queues_clears_draft_and_delivers(sdk):
    """D1: flotilla send s1 "check tests" exits 0, prints queued <id> for s1, logs user_send, clears draft, delivers."""
    start(sdk)
    s1, _ = sdk_new(sdk)
    sid = stable_id(sdk, s1)
    put_draft(sdk, s1, "unsent draft")
    assert sdk.board()["sessions"][s1]["draft"] == "unsent draft"

    r = cli(sdk, "send", s1, "check tests")
    assert r.returncode == 0, r.stderr
    m = re.fullmatch(rf"queued (\S+) for {re.escape(s1)}\n", r.stdout)
    assert m, repr(r.stdout)
    send_id = m.group(1)

    logged = [strip_ts(e) for e in events_of(sdk, "user_send")]
    assert logged == [{"type": "user_send", "id": send_id, "to": sid, "text": "check tests"}]
    assert sdk.board()["sessions"][s1]["draft"] == ""
    assert wait_for(lambda: "check tests" in lines(sdk, f"flotilla_{s1}"), 10, 0.1)


# ---- D2: flotilla send from stdin


def test_send_reads_multiline_stdin_when_text_omitted(sdk):
    """D2: flotilla send s1 with multiline stdin and no <text> exits 0, prints queued <id> for s1, and delivers."""
    start(sdk)
    s1, claude_sid = sdk_new(sdk)
    sid = stable_id(sdk, s1)
    payload = "line one\nline two\n"

    r = cli_with_input(sdk, "send", s1, input_text=payload)
    assert r.returncode == 0, r.stderr
    m = re.fullmatch(rf"queued (\S+) for {re.escape(s1)}\n", r.stdout)
    assert m, repr(r.stdout)
    send_id = m.group(1)

    logged = [strip_ts(e) for e in events_of(sdk, "user_send")]
    assert logged == [{"type": "user_send", "id": send_id, "to": sid, "text": payload}]
    assert wait_for(lambda: any(msg.rstrip("\n") == "line one\nline two" for msg in inbox(sdk, claude_sid)), 10, 0.1)


# ---- D3: flotilla send refusals


def test_send_refusals(sdk):
    """D3: unknown session, stopped SDK session, legacy screen session, empty/whitespace text, and FLOTILLA_NAME."""
    s_screen = legacy_screen_session(sdk)
    start(sdk)
    assert sdk.wait_session(s_screen, {"running": False, "kind": "screen"}, timeout=10)["kind"] == "screen"

    s1, _ = sdk_new(sdk)
    s_stopped, _ = sdk_new(sdk)
    stop_session(sdk, s_stopped)

    # Unknown session
    r = cli(sdk, "send", "missing", "hello")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: unknown session missing")

    # Stopped SDK session
    r = cli(sdk, "send", s_stopped, "hello")
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: {s_stopped} is not running")

    # Legacy non-SDK screen session (refused without recommending take-over)
    r = cli(sdk, "send", s_screen, "hello")
    assert r.returncode == 2 and r.stderr.startswith("refused:") and "take it over" not in r.stderr, r.stderr

    # Whitespace-only positional
    r = cli(sdk, "send", s1, "   ")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: empty text")

    # Empty stdin
    r = cli_with_input(sdk, "send", s1, input_text="")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: empty text")

    assert events_of(sdk, "user_send") == []


def test_send_inside_session_refuses_without_reading_stdin_or_socket(flotilla):
    """D3: FLOTILLA_NAME set refuses with exit 2 without reading stdin (open pipe) or contacting state/flotilla.sock."""
    # Server is NOT started, so state/flotilla.sock does not exist; open pipe would block if stdin were read.
    r_fd, w_fd = os.pipe()
    try:
        r = flotilla.cli(
            "send",
            "s1",
            env=flotilla.env(FLOTILLA_NAME="s1"),
            stdin=r_fd,
            timeout=5,
        )
    finally:
        os.close(r_fd)
        os.close(w_fd)
    assert r.returncode == 2
    assert r.stderr.strip() == "refused: only the user runs flotilla send"


# ---- D4: flotilla send positional `-`


def test_send_dash_treats_dash_as_literal_without_reading_stdin(sdk):
    """D4: flotilla send s1 - queues literal '-' without reading stdin."""
    start(sdk)
    s1, _ = sdk_new(sdk)
    sid = stable_id(sdk, s1)

    r_fd, w_fd = os.pipe()
    try:
        r = sdk.cli("send", s1, "-", env=sdk.env(), stdin=r_fd, timeout=10)
    finally:
        os.close(r_fd)
        os.close(w_fd)

    assert r.returncode == 0, r.stderr
    m = re.fullmatch(rf"queued (\S+) for {re.escape(s1)}\n", r.stdout)
    assert m, repr(r.stdout)
    assert [strip_ts(e) for e in events_of(sdk, "user_send")] == [
        {"type": "user_send", "id": m.group(1), "to": sid, "text": "-"}
    ]


# ---- D5: flotilla chat plain-text rendering


def test_chat_plain_text_rendering_all_item_kinds(sdk):
    """D5: flotilla chat renders user, assistant, tool (closed + open, single-line, no results), message, ack,
    alert, notice, compaction (trigger + null), omits thinking/turn, and handles missing ts as --:--."""
    s1 = sdk.name()
    s2 = sdk.name()
    t0 = "2026-11-20T14:05:00.000Z"

    # Seed events before start(sdk) so serve imports m1/m2 into flotilla.db and its live EventLog
    seed_events(
        sdk,
        [
            flotilla_message(at(t0, 40), "m1", s1, s2, "tell", "original\n  question   text"),
            flotilla_message(at(t0, 50), "m2", s2, s1, "ack", "", re="m1"),
        ],
    )
    start(sdk)
    _, sid1 = sdk_new(sdk, name=s1)

    records = [
        {"type": "user", "timestamp": "", "message": {"role": "user", "content": "no ts prompt"}},
        user_prompt(at(t0, 0), "first user prompt"),
        assistant(
            at(t0, 5),
            "a1",
            [
                {"type": "thinking", "thinking": "SECRET_THINKING_DO_NOT_SHOW", "signature": "sig"},
                {"type": "text", "text": "line A\nline B"},
            ],
            usage(1, 1, 0, 0),
        ),
        assistant(
            at(t0, 10),
            "a2",
            [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "echo hi\necho bye"}}],
            usage(1, 1, 0, 0),
        ),
        result(at(t0, 15), "u1", "SECRET_TOOL_RESULT_DO_NOT_SHOW"),
        # Open tool call (result: null)
        assistant(
            at(t0, 20),
            "a3",
            [{"type": "tool_use", "id": "u2", "name": "Read", "input": {"file_path": "/tmp/open_file.py"}}],
            usage(1, 1, 0, 0),
        ),
        # Peer message with text
        {"type": "user", "timestamp": at(t0, 30), "message": {"role": "user", "content": f'<flotilla-peer from="{s2}" kind="ask" id="m0">please check</flotilla-peer>'}},
        # Ack with empty text (enriched with re/re_text)
        peer_record(at(t0, 50), s2, "ack", "m2", ""),
        # Alert
        {"type": "user", "timestamp": at(t0, 60), "message": {"role": "user", "content": '<flotilla-alert kind="session">worker stopped</flotilla-alert>'}},
        # Notice (task notification)
        {
            "type": "user",
            "timestamp": at(t0, 70),
            "message": {
                "role": "user",
                "content": "<task-notification>\n<task-id>t1</task-id>\n<status>completed</status>\n<summary>Build finished</summary>\n</task-notification>",
            },
        },
        # Compaction with trigger
        boundary(at(t0, 80), "auto", 1000, 100),
        summary_record(at(t0, 81), "Compaction summary one."),
        # Compaction with null trigger
        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted", "timestamp": at(t0, 90)},
        summary_record(at(t0, 91), "Compaction summary two."),
    ]
    fake_op(sdk, sid1, {"op": "append", "records": records})

    wait_for(lambda: len(sdk.get_json(f"/api/sessions/{s1}/chat?limit=100")["items"]) >= 11, 10, 0.1)
    chat_items = sdk.get_json(f"/api/sessions/{s1}/chat?limit=100")["items"]
    notice_item = next(i for i in chat_items if i["kind"] == "notice")
    closed_tool = next(i for i in chat_items if i["kind"] == "tool" and i.get("id") == "u1")
    open_tool = next(i for i in chat_items if i["kind"] == "tool" and i.get("id") == "u2")
    assert open_tool["result"] is None

    r = cli(sdk, "chat", s1)
    assert r.returncode == 0, r.stderr
    assert "SECRET_THINKING_DO_NOT_SHOW" not in r.stdout
    assert "SECRET_TOOL_RESULT_DO_NOT_SHOW" not in r.stdout
    assert not r.stdout.endswith("\n\n")

    # Verify exact chronological formatted lines
    hhmm = utc_hhmm(t0)
    hhmm_late = utc_hhmm(at(t0, 60))
    expected_lines = [
        "[--:--] you: no ts prompt",
        f"[{hhmm}] you: first user prompt",
        f"[{hhmm}] assistant:",
        "line A",
        "line B",
        f"[{utc_hhmm(at(t0, 10))}] tool Bash: {' '.join(closed_tool['input'].split())[:200]}",
        f"[{utc_hhmm(at(t0, 20))}] tool Read: {' '.join(open_tool['input'].split())[:200]}",
        f"[{utc_hhmm(at(t0, 30))}] from {s2} (ask m0): please check",
        f"[{utc_hhmm(at(t0, 50))}] from {s2} (ack m2 re m1): original question text",
        f"[{hhmm_late}] alert (session): worker stopped",
        f"[{utc_hhmm(at(t0, 70))}] notice: {notice_item['text']}",
        f"[{utc_hhmm(at(t0, 80))}] --- compacted (auto) ---",
        f"[{utc_hhmm(at(t0, 90))}] --- compacted ---",
    ]
    assert r.stdout.splitlines() == expected_lines
    assert r.stdout.count("tool Read:") == 1
    assert r.stdout.count("tool Bash:") == 1


# ---- D6: flotilla chat --last N, empty chat, invalid args, stopped & all drivers


def test_chat_empty_and_thinking_only_prints_nothing(sdk):
    """D6: new session or session with only thinking items prints nothing and exits 0."""
    start(sdk)
    s1, sid1 = sdk_new(sdk)

    r0 = cli(sdk, "chat", s1)
    assert (r0.returncode, r0.stdout) == (0, "")

    t0 = "2026-11-20T15:00:00.000Z"
    fake_op(
        sdk,
        sid1,
        {
            "op": "append",
            "records": [
                assistant(t0, "a1", [{"type": "thinking", "thinking": "just thinking", "signature": "sig"}], usage(1, 1, 0, 0)),
            ],
        },
    )
    wait_for(lambda: any(i.get("kind") == "thinking" for i in sdk.get_json(f"/api/sessions/{s1}/chat")["items"]), 10, 0.1)

    r1 = cli(sdk, "chat", s1)
    assert (r1.returncode, r1.stdout) == (0, "")


def test_chat_last_n_counts_displayable_items_and_defaults_to_20(sdk):
    """D6: --last 3 takes last 3 displayable items (skipping thinking/turn); default without --last caps at 20; --last 0 prints empty."""
    start(sdk)
    s1, sid1 = sdk_new(sdk)
    t0 = "2026-11-20T16:00:00.000Z"

    # Build 25 displayable user items interleaved with thinking and assistant items -> > 20 displayable
    records = []
    for i in range(13):
        records.append(user_prompt(at(t0, i * 2), f"u-{i:02d}"))
        records.append(
            assistant(
                at(t0, i * 2 + 1),
                f"a-{i:02d}",
                [
                    {"type": "thinking", "thinking": f"think-{i}", "signature": "sig"},
                    {"type": "text", "text": f"reply-{i:02d}"},
                ],
                usage(1, 1, 0, 0),
            )
        )
    # 26 displayable items (13 user + 13 assistant), plus 13 thinking + turns
    fake_op(sdk, sid1, {"op": "append", "records": records})
    wait_for(lambda: len(sdk.get_json(f"/api/sessions/{s1}/chat?limit=200")["items"]) >= 39, 10, 0.1)

    r_last3 = cli(sdk, "chat", s1, "--last", "3")
    assert r_last3.returncode == 0, r_last3.stderr
    hhmm = utc_hhmm(t0)
    assert r_last3.stdout.splitlines() == [
        f"[{hhmm}] assistant:",
        "reply-11",
        f"[{hhmm}] you: u-12",
        f"[{hhmm}] assistant:",
        "reply-12",
    ]

    r_default = cli(sdk, "chat", s1)
    assert r_default.returncode == 0, r_default.stderr
    # 20 displayable items out of 26 -> starts at item index 6 (u-03) and ends at reply-12
    assert "u-02" not in r_default.stdout
    assert "reply-02" not in r_default.stdout
    assert f"[{hhmm}] you: u-03" in r_default.stdout
    assert "reply-12" in r_default.stdout

    r_zero = cli(sdk, "chat", s1, "--last", "0")
    assert (r_zero.returncode, r_zero.stdout) == (0, "")


def test_chat_invalid_last_and_unknown_session_refusals(sdk):
    """D6: invalid --last (--last abc, --last -1) and unknown session refuse with exit 2."""
    start(sdk)
    s1, _ = sdk_new(sdk)

    for bad in ("abc", "-1"):
        r = cli(sdk, "chat", s1, "--last", bad)
        assert (r.returncode, r.stderr.strip()) == (2, "refused: --last must be a non-negative integer")

    r_missing = cli(sdk, "chat", "missing")
    assert (r_missing.returncode, r_missing.stderr.strip()) == (2, "refused: unknown session missing")


def test_chat_works_on_stopped_session_and_all_drivers(flotilla, monkeypatch):
    """D6: flotilla chat works on stopped sessions and across claude, antigravity, and codex drivers."""
    install_sdk_fake(flotilla)
    install_acp_fake(flotilla)
    monkeypatch.setenv("CODEX_HOME", str(flotilla.user_home / ".codex"))
    codex_fake.install_codex_fake(flotilla)
    start(flotilla)

    # 1. Claude (then stopped)
    s_claude, _ = sdk_new(flotilla, "--driver", "claude")
    assert post(flotilla, f"/api/sessions/{s_claude}/send", {"text": "ping claude"})[0] == 200
    wait_for(
        lambda: any(i.get("kind") == "assistant" and "ack: ping claude" in i.get("text", "") for i in flotilla.get_json(f"/api/sessions/{s_claude}/chat")["items"]),
        10,
        0.1,
    )
    stop_session(flotilla, s_claude)
    rc = cli(flotilla, "chat", s_claude)
    assert rc.returncode == 0, rc.stderr
    assert "you: ping claude" in rc.stdout
    assert "ack: ping claude" in rc.stdout

    # 2. Antigravity
    s_agy, _ = sdk_new(flotilla, "--driver", "antigravity")
    assert post(flotilla, f"/api/sessions/{s_agy}/send", {"text": "ping agy"})[0] == 200
    wait_for(
        lambda: any(i.get("kind") == "assistant" for i in flotilla.get_json(f"/api/sessions/{s_agy}/chat")["items"]),
        10,
        0.1,
    )
    ra = cli(flotilla, "chat", s_agy)
    assert ra.returncode == 0, ra.stderr
    assert "you: ping agy" in ra.stdout

    # 3. Codex
    s_codex, _ = sdk_new(flotilla, "--driver", "codex")
    assert post(flotilla, f"/api/sessions/{s_codex}/send", {"text": "ping codex"})[0] == 200
    wait_for(
        lambda: any(i.get("kind") == "assistant" for i in flotilla.get_json(f"/api/sessions/{s_codex}/chat")["items"]),
        10,
        0.1,
    )
    rx = cli(flotilla, "chat", s_codex)
    assert rx.returncode == 0, rx.stderr
    assert "you: ping codex" in rx.stdout


# ---- D7: flotilla chat --follow streaming


def test_chat_follow_streams_new_items_and_does_not_reprint_open_tool(sdk):
    """D7: --follow prints --last 2 immediately, streams new assistant/message/tool once, no reprint on tool_result, --last 0 streams only new."""
    start(sdk)
    s1, sid1 = sdk_new(sdk)
    t0 = "2026-11-20T17:00:00.000Z"
    fake_op(
        sdk,
        sid1,
        {
            "op": "append",
            "records": [
                user_prompt(at(t0, 0), "hist-0"),
                user_prompt(at(t0, 1), "hist-1"),
                user_prompt(at(t0, 2), "hist-2"),
            ],
        },
    )
    wait_for(lambda: len(sdk.get_json(f"/api/sessions/{s1}/chat")["items"]) >= 3, 10, 0.1)

    follow = FollowProc(sdk, "chat", s1, "--last", "2", "--follow")
    follow_zero = FollowProc(sdk, "chat", s1, "--last", "0", "--follow")
    try:
        out = follow.wait_text("you: hist-2", timeout=20)
        assert "hist-0" not in out
        assert "you: hist-1" in out

        # Wait until follow_zero (--last 0) has taken its initial snapshot and is streaming
        probe_idx = 0
        deadline = time.monotonic() + 20.0
        while "you: ready-" not in follow_zero.output():
            assert time.monotonic() < deadline, f"follow_zero never started streaming; got:\n{follow_zero.output()}"
            fake_op(sdk, sid1, {"op": "append", "records": [user_prompt(at(t0, 3 + probe_idx * 0.05), f"ready-{probe_idx}")]})
            probe_idx += 1
            wait_for(lambda: "you: ready-" in follow_zero.output(), 0.3, 0.05)

        # Start an open foreground tool call (no result yet)
        fake_op(sdk, sid1, {"op": "tool", "tool_use_id": "u_live", "name": "Bash", "input": {"command": "echo live"}})
        follow.wait_text("tool Bash:", timeout=20)
        follow_zero.wait_text("tool Bash:", timeout=20)

        # Complete the tool call -> must NOT reprint the tool line
        fake_op(sdk, sid1, {"op": "tool_end", "tool_use_id": "u_live", "output": "LIVE_TOOL_RESULT"})
        time.sleep(0.25)

        # Append a peer message and an assistant reply
        fake_op(
            sdk,
            sid1,
            {
                "op": "append",
                "records": [
                    peer_record(at(t0, 10), "lead", "tell", "m99", "live peer msg"),
                    assistant(at(t0, 12), "a_live", [{"type": "text", "text": "live reply"}], usage(1, 1, 0, 0)),
                ],
            },
        )
        final_out = follow.wait_text("live reply", timeout=20)
        zero_out = follow_zero.wait_text("live reply", timeout=20)

        assert final_out.count("tool Bash:") == 1
        assert "LIVE_TOOL_RESULT" not in final_out
        assert "from lead (tell m99): live peer msg" in final_out
        assert final_out.index("tool Bash:") < final_out.index("from lead (tell m99): live peer msg") < final_out.index("live reply")

        assert "hist-1" not in zero_out
        assert "hist-2" not in zero_out
        assert zero_out.count("tool Bash:") == 1
    finally:
        follow.proc.send_signal(signal.SIGINT)
        follow_zero.proc.send_signal(signal.SIGINT)
        rc, _, _ = follow.finish()
        rc0, _, _ = follow_zero.finish()
        assert rc == 0
        assert rc0 == 0


def test_chat_follow_detects_conversation_switch_and_serve_disconnect(sdk):
    """D7: --follow prints --- new conversation --- on Safe compact switch, then flotilla serve disconnected (exit 1) when serve stops."""
    start(sdk)
    s1, sid1 = sdk_new(sdk)
    t0 = "2026-11-20T18:00:00.000Z"
    fake_op(sdk, sid1, {"op": "append", "records": [user_prompt(at(t0, 0), "before compact")]})
    wait_for(lambda: len(sdk.get_json(f"/api/sessions/{s1}/chat")["items"]) >= 1, 10, 0.1)

    follow = FollowProc(sdk, "chat", s1, "--last", "1", "--follow")
    try:
        follow.wait_text("you: before compact", timeout=10)

        # Trigger Safe compact (switches session_id)
        status, body = post(sdk, f"/api/sessions/{s1}/clear", {"handoff": False}, timeout=60)
        assert status == 200, body
        switched = sdk.wait_board(
            lambda b: b["sessions"][s1]["running"] and b["sessions"][s1]["session_id"] != sid1,
            timeout=20,
        )["sessions"][s1]
        assert switched["session_id"] != sid1

        follow.wait_text("--- new conversation ---", timeout=10)
        assert post(sdk, f"/api/sessions/{s1}/send", {"text": "after compact"})[0] == 200
        out = follow.wait_text("you: after compact", timeout=10)
        assert out.index("--- new conversation ---") < out.index("you: after compact")

        # Shut down serve -> --follow exits 1 with stderr "flotilla serve disconnected"
        sdk.stop_server()
        rc, _, err = follow.finish(timeout=10)
        assert rc == 1
        assert err.strip() == "flotilla serve disconnected"
    finally:
        if follow.proc.poll() is None:
            follow.proc.kill()


# ---- D8: flotilla questions


def test_questions_empty_and_formatted_blocks_including_forgotten(mc):
    """D8: no open questions prints 'no open questions'; open questions print in log order with id, session/(forgotten), UTC stamp, (multi), options."""
    start(mc)

    r_empty = cli(mc, "questions")
    assert (r_empty.returncode, r_empty.stdout) == (0, "no open questions\n")

    s1, _, c1 = mcp_session(mc)
    s2, _, c2 = mcp_session(mc)
    q1 = c1.call("ask_user", question="Proceed with migration?")["id"]
    q2 = c2.call("ask_user", question="Which DBs?", options=["postgres", "sqlite"], multi=True)["id"]

    # Forget s1 so q1 shows (forgotten) while q2 shows s2
    stop_session(mc, s1)
    assert cli(mc, "forget", s1, "--yes").returncode == 0
    mc.wait_board(lambda b: s1 not in b["sessions"])

    q_events = {e["id"]: e for e in events_of(mc, "user_question")}
    expected = (
        f"{q1}  (forgotten)  {utc_question_stamp(q_events[q1]['ts'])}\n"
        f"Proceed with migration?\n"
        f"\n"
        f"{q2}  {s2}  {utc_question_stamp(q_events[q2]['ts'])}  (multi)\n"
        f"Which DBs?\n"
        f"  1. postgres\n"
        f"  2. sqlite\n"
    )
    r = cli(mc, "questions")
    assert r.returncode == 0, r.stderr
    assert r.stdout == expected

    # Answering q2 leaves only q1 (which is forgotten), answering isn't possible; test when all answered -> no open questions
    assert cli(mc, "answer", q2, "1").returncode == 0
    r_after = cli(mc, "questions")
    assert r_after.returncode == 0
    assert q2 not in r_after.stdout
    assert q1 in r_after.stdout


def test_questions_all_answered_prints_no_open_questions(mc):
    """D8: after all questions are answered, flotilla questions prints 'no open questions'."""
    start(mc)
    _, _, c1 = mcp_session(mc)
    q1 = c1.call("ask_user", question="Continue?")["id"]
    assert cli(mc, "answer", q1, "yes").returncode == 0
    r = cli(mc, "questions")
    assert (r.returncode, r.stdout) == (0, "no open questions\n")


# ---- D9: flotilla answer


def test_answer_resolves_single_multi_and_free_text(mc):
    """D9: option index, multi comma indices, and free text log user_answer, resolve alert, queue to session, and print confirmation."""
    start(mc)
    s1, _, c1 = mcp_session(mc)

    # Single choice via option number
    q_single = c1.call("ask_user", question="Pick storage", options=["postgres", "sqlite"])["id"]
    r = cli(mc, "answer", q_single, "2")
    assert (r.returncode, r.stdout) == (0, f"answered {q_single} ({s1}): sqlite\n")
    assert [strip_ts(e) for e in events_of(mc, "user_answer")][-1] == {"type": "user_answer", "id": q_single, "answer": "sqlite", "telegram_message": None, "answered_by": None, "answered_via": "user"}
    want_single = f'Answer to your question {q_single} ("Pick storage"): sqlite'
    assert wait_for(lambda: want_single in lines(mc, f"flotilla_{s1}"), 10, 0.1)
    q_alerts = [
        e["id"]
        for e in events_of(mc, "user_alert")
        if e.get("kind") == "question" and (e.get("data") or {}).get("question_id") == q_single
    ]
    assert q_alerts
    resolved_ids = {e["id"] for e in events_of(mc, "user_alert_resolved")}
    assert all(aid in resolved_ids for aid in q_alerts)

    # Multi choice via comma indices
    q_multi = c1.call("ask_user", question="Pick multiple", options=["postgres", "sqlite"], multi=True)["id"]
    r_multi = cli(mc, "answer", q_multi, "1,2")
    assert (r_multi.returncode, r_multi.stdout) == (0, f"answered {q_multi} ({s1}): postgres, sqlite\n")
    assert [strip_ts(e) for e in events_of(mc, "user_answer")][-1] == {
        "type": "user_answer",
        "id": q_multi,
        "telegram_message": None,
        "answered_by": None,
        "answered_via": "user",
        "answer": ["postgres", "sqlite"],
    }
    want_multi = f'Answer to your question {q_multi} ("Pick multiple"): postgres, sqlite'
    assert wait_for(lambda: want_multi in lines(mc, f"flotilla_{s1}"), 10, 0.1)

    # Free text on question without options
    q_free = c1.call("ask_user", question="What next?")["id"]
    r_free = cli(mc, "answer", q_free, "wait for review")
    assert (r_free.returncode, r_free.stdout) == (0, f"answered {q_free} ({s1}): wait for review\n")
    assert [strip_ts(e) for e in events_of(mc, "user_answer")][-1] == {
        "type": "user_answer",
        "id": q_free,
        "telegram_message": None,
        "answered_by": None,
        "answered_via": "user",
        "answer": "wait for review",
    }
    want_free = f'Answer to your question {q_free} ("What next?"): wait for review'
    assert wait_for(lambda: want_free in lines(mc, f"flotilla_{s1}"), 10, 0.1)

    # Free text on question with options
    q_opt_free = c1.call("ask_user", question="Engine?", options=["postgres", "sqlite"])["id"]
    r_opt_free = cli(mc, "answer", q_opt_free, "duckdb")
    assert (r_opt_free.returncode, r_opt_free.stdout) == (0, f"answered {q_opt_free} ({s1}): duckdb\n")
    assert [strip_ts(e) for e in events_of(mc, "user_answer")][-1] == {
        "type": "user_answer",
        "id": q_opt_free,
        "telegram_message": None,
        "answered_by": None,
        "answered_via": "user",
        "answer": "duckdb",
    }


def test_answer_refusals(mc):
    """D9: unknown id, already answered, empty/whitespace, forgotten session, out-of-range digit(s), FLOTILLA_NAME."""
    start(mc)
    s1, _, c1 = mcp_session(mc)
    s_gone, _, c_gone = mcp_session(mc)

    q_opts = c1.call("ask_user", question="Pick one", options=["postgres", "sqlite"])["id"]
    q_multi = c1.call("ask_user", question="Pick many", options=["a", "b"], multi=True)["id"]
    q_done = c1.call("ask_user", question="Done?")["id"]
    q_gone = c_gone.call("ask_user", question="Before forget?")["id"]

    assert cli(mc, "answer", q_done, "yes").returncode == 0
    stop_session(mc, s_gone)
    assert cli(mc, "forget", s_gone, "--yes").returncode == 0
    mc.wait_board(lambda b: s_gone not in b["sessions"])

    # Unknown id
    r = cli(mc, "answer", "q99", "yes")
    assert r.returncode == 2 and r.stderr.startswith("refused:")

    # Already answered
    r = cli(mc, "answer", q_done, "no")
    assert r.returncode == 2 and r.stderr.startswith("refused:")

    # Empty / whitespace
    r = cli(mc, "answer", q_opts, "  ")
    assert r.returncode == 2 and r.stderr.startswith("refused:")

    # Asking session no longer on the board
    r = cli(mc, "answer", q_gone, "ok")
    assert r.returncode == 2 and r.stderr.startswith("refused:")

    # Out-of-range digits
    for bad in ("0", "3"):
        r = cli(mc, "answer", q_opts, bad)
        assert r.returncode == 2 and r.stderr.startswith("refused:")
    r = cli(mc, "answer", q_multi, "1,3")
    assert r.returncode == 2 and r.stderr.startswith("refused:")

    # Inside a session (FLOTILLA_NAME set)
    r = cli(mc, "answer", q_opts, "1", FLOTILLA_NAME=s1)
    assert (r.returncode, r.stderr.strip()) == (2, "refused: only the user runs flotilla answer")


# ---- D10: serve down


@pytest.mark.parametrize("stale_sock", [False, True], ids=["sock-absent", "sock-refuses"])
def test_commands_report_serve_down_with_exit_1(flotilla, stale_sock):
    """D10: when state/flotilla.sock is absent or refuses connections, all 4 commands print serve-down hint and exit 1."""
    if stale_sock:
        flotilla.state.mkdir(parents=True, exist_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.bind(str(flotilla.sock))

    for cmd in (
        ("send", "s1", "hi"),
        ("chat", "s1"),
        ("chat", "s1", "--follow"),
        ("questions",),
        ("answer", "q1", "yes"),
    ):
        r = cli(flotilla, *cmd)
        assert (r.returncode, r.stderr.strip()) == (1, SERVE_DOWN_MSG), (cmd, r.returncode, r.stderr)


# ---- D11: socket ops & existing callers


def test_socket_ops_direct(mc):
    """D11: direct socket ops (send, chat, questions, answer) return {"code": 0|2, "message": ...}."""
    start(mc)
    s1, _, c1 = mcp_session(mc)
    q1 = c1.call("ask_user", question="Choose?", options=["alpha", "beta"])["id"]

    send_reply = ask(mc, json.dumps({"op": "send", "name": s1, "text": "hi via sock"}).encode())
    assert send_reply["code"] == 0 and send_reply["message"].endswith(f" for {s1}"), send_reply

    bad_send = ask(mc, json.dumps({"op": "send", "name": "missing", "text": "hi"}).encode())
    assert bad_send == {"code": 2, "message": "refused: unknown session missing"}

    wait_for(lambda: len(mc.get_json(f"/api/sessions/{s1}/chat")["items"]) >= 1, 10, 0.1)
    chat_reply = ask(mc, json.dumps({"op": "chat", "name": s1, "last": 5}).encode())
    assert chat_reply["code"] == 0 and "you: hi via sock" in chat_reply["message"], chat_reply

    bad_chat = ask(mc, json.dumps({"op": "chat", "name": s1, "last": -1}).encode())
    assert bad_chat == {"code": 2, "message": "refused: --last must be a non-negative integer"}

    q_reply = ask(mc, json.dumps({"op": "questions"}).encode())
    assert q_reply["code"] == 0 and q1 in q_reply["message"] and "Choose?" in q_reply["message"], q_reply

    ans_reply = ask(mc, json.dumps({"op": "answer", "id": q1, "answer": "1"}).encode())
    assert ans_reply == {"code": 0, "message": f"answered {q1} ({s1}): alpha"}

    bad_ans = ask(mc, json.dumps({"op": "answer", "id": "q999", "answer": "x"}).encode())
    assert bad_ans["code"] == 2 and bad_ans["message"].startswith("refused:")


def test_existing_callers_keep_identical_behaviour(mc):
    """D11: existing invalid/unknown socket requests, HTTP API routes, and tool_ops.session_view keep working."""
    start(mc)
    s1, _, c1 = mcp_session(mc)
    m_name, _, c_mgr = mcp_session(mc, None, "--role", "manager")
    assert cli(mc, "graph", "add", m_name, "*").returncode == 0  # the manager manages every session

    assert ask(mc, json.dumps({"op": "no_such_op"}).encode()) == {"code": 2, "message": "unknown request 'no_such_op'"}
    assert ask(mc, b"{}") == {"code": 2, "message": "not a request"}

    assert post(mc, f"/api/sessions/{s1}/send", {"text": "hi via http"})[0] == 200
    wait_for(lambda: any(i.get("kind") == "user" and i.get("text") == "hi via http" for i in mc.get_json(f"/api/sessions/{s1}/chat")["items"]), 10, 0.1)
    chat_http = mc.get_json(f"/api/sessions/{s1}/chat")
    assert any(i.get("kind") == "user" and i.get("text") == "hi via http" for i in chat_http["items"])
    assert isinstance(mc.get_json("/api/user-questions"), (list, dict))
    q2 = c1.call("ask_user", question="HTTP answer?")["id"]
    assert post(mc, f"/api/user-questions/{q2}/answer", {"answer": "http ok"})[0] == 200
    view = c_mgr.call("session", name=s1, chat_items=5)
    assert view["name"] == s1 and isinstance(view.get("chat"), list)


# ---- D12: property — queue & answer parity


def normalize_send_event(ev: dict) -> dict:
    return {"type": ev["type"], "text": ev["text"]}


def normalize_answer_event(ev: dict) -> dict:
    return {"type": ev["type"], "answer": ev["answer"]}


def normalize_alert_resolved(ev: dict) -> dict:
    return {"type": ev["type"], "kind": ev.get("kind")}


NON_EMPTY_TEXT = st.text(min_size=1, max_size=80).filter(
    lambda s: bool(normalized(s)) and "\x00" not in s and "\r" not in s
)
FREE_ANSWER = st.text(min_size=1, max_size=40).filter(
    lambda s: bool(normalized(s)) and "\x00" not in s and "\r" not in s and not s.startswith("-") and not s.strip().isdigit()
)


@pytest.fixture(scope="module")
def prop_serve():
    """D12: one flotilla serve with two SDK sessions, shared by every example of the property test: s1 takes the CLI
    calls and s2 the HTTP calls. Examples stay apart by their own send text and by the question ids the server gives."""
    f = Flotilla()
    try:
        if not f.fakes_are_first():
            pytest.skip("fake claude is not first on PATH")
        install_sdk_fake(f)
        start(f)
        s1, _, c1 = mcp_session(f)
        s2, _, c2 = mcp_session(f)
        yield f, (s1, c1), (s2, c2)
    finally:
        f.cleanup()


@example(send_text="  padded send  ", answer_text="  padded answer  ", use_options=False, multi=False)
@example(send_text="naïve — 日本語 🙂", answer_text="ünïcode ✓", use_options=False, multi=False)
@example(send_text="send before a single choice", answer_text="unused", use_options=True, multi=False)
@example(send_text="send before several choices", answer_text="unused", use_options=True, multi=True)
@settings(derandomize=True, deadline=None, max_examples=10)
@given(send_text=NON_EMPTY_TEXT, answer_text=FREE_ANSWER, use_options=st.booleans(), multi=st.booleans())
def test_property_cli_send_and_answer_match_http_events(prop_serve, send_text, answer_text, use_options, multi):
    """D12: for any valid non-empty send text and valid answer, CLI produces the same log events as HTTP POST."""
    f, (s1, c1), (s2, c2) = prop_serve

    # 1. Send parity: CLI vs HTTP
    before_send = len(f.events())
    r_send = cli_with_input(f, "send", s1, input_text=send_text)
    assert r_send.returncode == 0, r_send.stderr
    cli_sends = [e for e in f.events()[before_send:] if e.get("type") == "user_send"]

    before_http_send = len(f.events())
    st_send, _ = post(f, f"/api/sessions/{s2}/send", {"text": send_text})
    assert st_send == 200
    http_sends = [e for e in f.events()[before_http_send:] if e.get("type") == "user_send"]

    assert [normalize_send_event(e) for e in cli_sends] == [normalize_send_event(e) for e in http_sends]

    # 2. Answer parity: CLI vs HTTP
    options = ["optA", "optB", "optC"] if use_options else None
    q1 = c1.call("ask_user", question="Property question?", options=options, multi=multi)["id"]
    q2 = c2.call("ask_user", question="Property question?", options=options, multi=multi)["id"]

    if use_options and multi:
        cli_arg, http_val = "1,3", ["optA", "optC"]
    elif use_options:
        cli_arg, http_val = "2", "optB"
    else:
        cli_arg, http_val = answer_text, answer_text

    before_cli_ans = len(f.events())
    r_ans = cli(f, "answer", q1, cli_arg)
    assert r_ans.returncode == 0, r_ans.stderr
    cli_evs = f.events()[before_cli_ans:]

    before_http_ans = len(f.events())
    st_ans, _ = post(f, f"/api/user-questions/{q2}/answer", {"answer": http_val})
    assert st_ans == 200
    http_evs = f.events()[before_http_ans:]

    assert [normalize_answer_event(e) for e in cli_evs if e["type"] == "user_answer"] == [
        normalize_answer_event(e) for e in http_evs if e["type"] == "user_answer"
    ]
    assert [normalize_alert_resolved(e) for e in cli_evs if e["type"] == "user_alert_resolved"] == [
        normalize_alert_resolved(e) for e in http_evs if e["type"] == "user_alert_resolved"
    ]
    cli_q_sends = [e for e in cli_evs if e["type"] == "user_send"]
    http_q_sends = [e for e in http_evs if e["type"] == "user_send"]
    assert len(cli_q_sends) == len(http_q_sends) == 1
    assert cli_q_sends[0]["text"].replace(q1, "QID") == http_q_sends[0]["text"].replace(q2, "QID")
