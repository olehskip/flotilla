"""Backend contract tests for specs/switch-agent.md."""

import json
import os
import subprocess
import sys
from contextlib import closing

import pytest

from conftest import needs_screen, wait_for
from ctl_fixtures import cli, post, start
from night_helpers import events_of
from sdk_fixtures import sdk, sdk_new, wait_inbox
from test_driver_contract import DRIVERS, parts

from flotilla.log import EventLog
from flotilla.lifecycle.snapshots import HANDOFF_OPEN_SWITCH, HANDOFF_SNAPSHOT, HANDOFF_TRUST, HANDOFF_WAIT

HANDOFF = "Parser decisions: keep quoted fields intact. Next step: add the empty-column case."
OLD_PROMPT = "Check how the parser handles quoted fields."
NEW_PROMPT = "Run the empty-column case first."
SUMMARY = "Maintains the CSV parser."
DRIVER_LABELS = {"claude": "Claude", "antigravity": "Antigravity", "codex": "Codex"}


@pytest.fixture
def switch_board(sdk, monkeypatch):
    """Start an isolated board with all three agent fakes on its PATH."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    DRIVERS["antigravity"].install(sdk)
    DRIVERS["codex"].install(sdk)
    start(sdk)
    return sdk


def session_with_history(board, source):
    """Create an idle session with a recorded turn and a scripted handoff."""
    folder = board.base / "parser"
    folder.mkdir()
    name, sid = sdk_new(board, "--driver", source, "--dir", str(folder), "--summary", SUMMARY)
    if source == "codex":
        (board.out / "codex" / "compact-handoff.txt").write_text(HANDOFF)
    elif source == "claude":
        stable_id = board.board()["sessions"][name]["id"]
        config = {
            "mode": "success",
            "response": HANDOFF,
            "snapshots": str(board.state / "snapshots" / stable_id),
        }
        (board.out / "compact.json").write_text(json.dumps(config))

    status, body = post(board, f"/api/sessions/{name}/send", {"text": OLD_PROMPT})
    assert status == 200, body
    source_fake = DRIVERS[source]
    assert wait_for(lambda: source_fake.received(board, sid), timeout=15)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    status, body = post(board, "/api/notes", {"session": name, "text": "Keep the CSV fixture."})
    assert status == 200, body
    return name, sid, board.board()["sessions"][name]


def chat_texts(board, name):
    """Read the session chat's user-visible text in order."""
    return [item["text"] for item in board.get_json(f"/api/sessions/{name}/chat")["items"] if "text" in item]


@needs_screen
@pytest.mark.parametrize(
    ("source", "target", "model", "effort", "prompt"),
    [
        ("claude", "antigravity", "gemini-2.5-flash", None, NEW_PROMPT),
        ("antigravity", "codex", "gpt-5.2-codex", "high", NEW_PROMPT),
        ("codex", "claude", "claude-opus-5-5", "high", None),
    ],
    ids=["claude-to-antigravity", "antigravity-to-codex", "codex-to-claude"],
)
def test_switch_starts_target_with_identity_and_handoff(switch_board, source, target, model, effort, prompt):
    """SA1–SA4, SA6. Start a fresh target conversation with the old session identity and handoff."""
    board = switch_board
    name, old_sid, before = session_with_history(board, source)
    old_reply = f"ack: {OLD_PROMPT}"
    assert wait_for(lambda: old_reply in chat_texts(board, name), timeout=15)
    if prompt is None:
        reply = cli(board, "switch-agent", name, "--driver", target, "--model", model, "--effort", effort,
                    "--yes", timeout=120)
        assert reply.returncode == 0, (reply.stdout, reply.stderr)
    else:
        request = {"driver": target, "model": model, "prompt": prompt}
        if effort is not None:
            request["effort"] = effort
        status, body = post(board, f"/api/sessions/{name}/switch-agent", request, timeout=120)
        assert status == 200, body

    wanted = {"driver": target, "model": model, "running": True}
    if effort is not None:
        wanted["effort"] = effort
    after = board.wait_session(name, wanted)
    assert {key: after.get(key) for key in wanted} == wanted
    assert {key: after[key] for key in ("id", "dir", "summary", "notes")} == {
        key: before[key] for key in ("id", "dir", "summary", "notes")
    }
    assert after["session_id"] != old_sid
    assert after["capabilities"] == DRIVERS[target].capabilities

    events = events_of(board, "session_driver")
    expected = {
        "session": before["id"], "driver": target, "from_driver": source, "model": model,
        "previous": old_sid, "session_id": after["session_id"],
    }
    if effort is not None:
        expected["effort"] = effort
    assert [{key: event.get(key) for key in expected} for event in events] == [expected]
    assert "effort" in events[0]
    assert events_of(board, "session_conversation", session_id=after["session_id"]) == []

    target_fake = DRIVERS[target]
    target_sid = after["session_id"]
    assert wait_for(lambda: target_fake.starts(board, target_sid) == ["new"], timeout=15)
    received = wait_for(lambda: target_fake.received(board, target_sid), timeout=20)
    assert received, f"{target} received no opening message"
    text, images = parts(received[0])
    opening = "".join(text)
    assert images == []
    if source == "antigravity":
        _, start_tag, remainder = opening.partition("<flotilla-handoff>")
        transcript, end_tag, after_handoff = remainder.partition("</flotilla-handoff>")
        assert start_tag and end_tag, opening
        before_reply, reply, _ = transcript.partition(old_reply)
        assert reply and OLD_PROMPT in before_reply, transcript
    else:
        _, handoff, after_handoff = opening.partition(HANDOFF)
        assert handoff, opening
    if prompt is not None:
        assert prompt in after_handoff, opening

    divider = f"Switched from {DRIVER_LABELS[source]} to {DRIVER_LABELS[target]} ({model})"
    assert wait_for(lambda: divider in chat_texts(board, name), timeout=15), chat_texts(board, name)
    texts = chat_texts(board, name)
    assert [text for text in texts[:texts.index(divider)] if text in (OLD_PROMPT, old_reply)] == [
        OLD_PROMPT, old_reply,
    ]
    assert texts.count(divider) == 1


@needs_screen
def test_switch_to_antigravity_reuses_saved_claude_compact_handoff(switch_board):
    """SA2, SA6. Open Antigravity with the handoff saved by manual Claude Compact."""
    board = switch_board
    name, old_sid, before = session_with_history(board, "claude")
    assert wait_for(lambda: f"ack: {OLD_PROMPT}" in chat_texts(board, name), timeout=15)

    status, body = post(board, f"/api/sessions/{name}/clear", {"compact": True}, timeout=120)
    assert (status, body) == (200, {"ok": True, "message": f"compacted {name}; saved v1", "snapshot": "v1"})
    saved = board.get_json(f"/api/sessions/{name}/snapshots/v1/handoff")["text"]
    assert saved.startswith(HANDOFF + "\n\n<flotilla-state-packet>")
    assert saved.endswith("</flotilla-state-packet>")
    compact_sid = board.board()["sessions"][name]["session_id"]
    assert compact_sid != old_sid
    [compact_opening] = wait_inbox(board, compact_sid, 1, timeout=15)
    assert wait_for(lambda: f"ack: {compact_opening}" in chat_texts(board, name), timeout=15)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    config_path = board.out / "compact.json"
    config = json.loads(config_path.read_text())
    config["response"] = "New handoff: replace the parser with a different implementation."
    config_path.write_text(json.dumps(config))

    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=120)
    assert status == 200, body
    switched = board.wait_session(name, {"driver": "antigravity", "running": True})
    assert (switched["id"], switched["driver"]) == (before["id"], "antigravity")
    target_sid = switched["session_id"]
    assert target_sid not in (old_sid, compact_sid)
    target = DRIVERS["antigravity"]
    assert wait_for(lambda: target.starts(board, target_sid) == ["new"], timeout=15)
    received = wait_for(lambda: target.received(board, target_sid), timeout=20)
    assert received, "Antigravity received no opening message"
    text, images = parts(received[0])

    [snapshot] = (board.state / "snapshots" / before["id"]).glob(f"{body['snapshot']}-*")
    opening = "".join(text)
    prefix = (
        "\n\n".join((
            HANDOFF_OPEN_SWITCH,
            HANDOFF_TRUST,
            f"<flotilla-handoff>\n{HANDOFF}\n</flotilla-handoff>",
        ))
        + "\n\n<flotilla-state-packet>\n"
    )
    suffix = (
        "\n</flotilla-state-packet>\n\n"
        + "\n\n".join((
            HANDOFF_SNAPSHOT.format(snapshot=snapshot),
            HANDOFF_WAIT,
        ))
    )
    assert images == []
    assert opening.startswith(prefix), opening
    assert opening.count("<flotilla-state-packet>") == 1
    assert opening.endswith(suffix), opening
    packet_body = opening[len(prefix):-len(suffix)]
    assert SUMMARY in packet_body, packet_body
    assert "Keep the CSV fixture." in packet_body, packet_body
    assert str(before["dir"]) in packet_body, packet_body


@needs_screen
def test_switch_refuses_busy_session_without_interrupt(switch_board):
    """SA2, SA6. Refuse an unconfirmed switch while the old agent is working."""
    board = switch_board
    name, sid = sdk_new(board, "--driver", "claude")
    source = DRIVERS["claude"]
    status, body = post(board, f"/api/sessions/{name}/send", {"text": source.hold(OLD_PROMPT)})
    assert status == 200, body
    assert board.wait_session(name, {"status": "busy"})["status"] == "busy"
    pid = board.runner_pid(name)
    assert pid is not None
    try:
        status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"})
        assert status == 409, body
        assert "busy" in body["detail"].lower(), body
        row = board.board()["sessions"][name]
        assert (row["driver"], row["running"], row["status"], row["session_id"]) == ("claude", True, "busy", sid)
        assert board.runner_pid(name) == pid
        assert source.interrupted(board, sid) is False
        assert events_of(board, "session_driver") == []
    finally:
        if not source.interrupted(board, sid):
            source.release(board, sid)


def test_switch_cli_refuses_calls_from_inside_sessions(tmp_path):
    """SA1. Refuse a session's attempt to use the user-only CLI command."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("FLOTILLA_")}
    env.update(FLOTILLA_NAME="parser", FLOTILLA_HOME=str(tmp_path))
    reply = subprocess.run(
        [sys.executable, "-m", "flotilla", "switch-agent", "parser", "--driver", "antigravity", "--yes"],
        env=env, capture_output=True, text=True, timeout=15,
    )
    assert reply.returncode == 2, (reply.stdout, reply.stderr)
    reason = reply.stderr.lower()
    assert "only the user" in reason or "inside a session" in reason, reply.stderr


def test_replay_indexes_conversations_under_their_drivers_and_stable_session(tmp_path):
    """SA2, SA3, SA6. Replay two driver changes and retain attribution and identity for all three chats."""
    ts = "2026-12-08T10:00:00.000Z"
    stable_id = f"{ts}/flotilla_parser"
    created = {
        "type": "session_new", "ts": ts, "name": "parser", "agent": "claude", "driver": "claude",
        "screen": "flotilla_parser", "dir": "/work/parser", "session_id": "initial-chat", "kind": "sdk",
    }
    to_antigravity = {
        "type": "session_driver", "ts": "2026-12-08T10:01:00.000Z", "session": stable_id, "driver": "antigravity",
        "from_driver": "claude", "model": "gemini-2.5-flash", "effort": None,
        "previous": "initial-chat", "session_id": "agy-chat",
    }
    to_codex = {
        "type": "session_driver", "ts": "2026-12-08T10:02:00.000Z", "session": stable_id, "driver": "codex",
        "from_driver": "antigravity", "model": "gpt-5.2-codex", "effort": "high",
        "previous": "agy-chat", "session_id": "codex-chat",
    }
    summary = {"type": "session_summary", "ts": ts, "session": stable_id, "text": SUMMARY}

    db_path = tmp_path / "events.db"
    live = EventLog(db_path)
    with closing(live.db):
        live.append_many([created, summary, to_antigravity, to_codex])

    replayed = EventLog(db_path)
    with closing(replayed.db):
        assert replayed.name_of(stable_id) == "parser"
        switches = getattr(replayed, "driver_switches", {})
        if isinstance(switches, dict):
            switches = switches.get("parser", switches.get(stable_id, switches))
        if isinstance(switches, dict):
            switches = list(switches.values())
        assert {
            "conversations": replayed.conversations["parser"],
            "boundaries": [
                (entry.get("ts"), entry.get("from_driver"), entry.get("driver"), entry.get("model"))
                for entry in switches
            ],
        } == {
            "conversations": ["initial-chat", "agy-chat", "codex-chat"],
            "boundaries": [
                (to_antigravity["ts"], "claude", "antigravity", "gemini-2.5-flash"),
                (to_codex["ts"], "antigravity", "codex", "gpt-5.2-codex"),
            ],
        }
        current = replayed.board["sessions"]
        assert set(current) == {"parser"}
        row = current["parser"]
        assert (row["id"], row["dir"], row["summary"]) == (
            stable_id,
            "/work/parser",
            SUMMARY,
        )
        assert (row.get("driver"), row["session_id"]) == ("codex", "codex-chat")


def test_replay_driver_rollback_restores_original_chat_and_identity(tmp_path):
    """SA2, SA3, SA6. Replay a rollback to the original driver, chat indexes, and session identity."""
    ts = "2026-12-08T10:00:00.000Z"
    stable_id = f"{ts}/flotilla_parser"
    created = {
        "type": "session_new", "ts": ts, "name": "parser", "agent": "claude", "driver": "claude",
        "screen": "flotilla_parser", "dir": "/work/parser", "session_id": "initial-chat", "kind": "sdk",
    }
    summary = {"type": "session_summary", "ts": ts, "session": stable_id, "text": SUMMARY}
    attempted = {
        "type": "session_driver", "ts": "2026-12-08T10:01:00.000Z", "session": stable_id,
        "from_driver": "claude", "driver": "antigravity", "model": "gemini-2.5-flash", "effort": None,
        "previous": "initial-chat", "session_id": "failed-chat",
    }
    rolled_back = {
        "type": "session_driver", "ts": "2026-12-08T10:02:00.000Z", "session": stable_id,
        "from_driver": "antigravity", "driver": "claude", "model": None, "effort": None,
        "previous": "failed-chat", "session_id": "initial-chat", "rollback": True,
    }

    db_path = tmp_path / "events.db"
    live = EventLog(db_path)
    with closing(live.db):
        live.append_many([created, summary, attempted, rolled_back])

    replayed = EventLog(db_path)
    with closing(replayed.db):
        sessions = replayed.board["sessions"]
        assert set(sessions) == {"parser"}
        row = sessions["parser"]
        assert (row["driver"], row["session_id"]) == ("claude", "initial-chat")
        assert (row["id"], row["dir"], row["summary"]) == (stable_id, "/work/parser", SUMMARY)
        assert replayed.name_of(stable_id) == "parser"
        assert replayed.conversations["parser"] == ["initial-chat"]
        assert replayed.conversation_since["parser"] == ts
