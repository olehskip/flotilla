"""Tests for specs/compact-handoff.md (H1-H5) on top of Safe compact with handoff (specs/safe-clear-compact.md).

H6 (the page's Handoff button) is not tested: tests/ has no browser or page-test pattern to reuse.
"""

import json
import re
import stat

from codex_fake import chat as codex_chat
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, post
from flotilla.lifecycle.snapshots import HANDOFF_CONTINUE, HANDOFF_USER_REQUEST, HANDOFF_WAIT
from sdk_fixtures import sdk, sdk_new, wait_inbox
from test_codex_driver import board
from test_safe_clear import clear, folder_of
from test_safe_clear_compact import (
    HANDOFF,
    attempts,
    board_limit,
    expected,
    new_conversation,
    report_context,
    send,
    setup_compact,
)

pytestmark = needs_screen


def received(startup):
    """The handoff text the new conversation received inside <flotilla-handoff>, without the wrapper's layout newlines."""
    found = re.search(r"<flotilla-handoff>(.*?)</flotilla-handoff>", startup, re.S)
    assert found, startup
    return found.group(1).strip()


def stored_handoff(w, opening):
    """D2: Check one packet follows the handoff in both the opening and saved version."""
    assert received(opening) == HANDOFF
    assert opening.count("<flotilla-state-packet>") == opening.count("</flotilla-state-packet>") == 1
    assert opening.index("</flotilla-handoff>") < opening.index("<flotilla-state-packet>")
    packet = opening[opening.index("<flotilla-state-packet>"):opening.index("</flotilla-state-packet>") + len("</flotilla-state-packet>")]
    assert str(w.session()["dir"]) in packet
    text = f"{HANDOFF}\n\n{packet}"
    path = folder_of(w, "v1") / "handoff.md"
    assert wait_for(path.is_file, 15), path
    assert path.read_text() == text
    return text


def get_handoff(f, n, version):
    """GET the handoff endpoint for a version; return (status, parsed body or None)."""
    status, _, body = f.http(f"/api/sessions/{n}/snapshots/{version}/handoff")
    return status, (json.loads(body) if status == 200 else None)


def listed(f, n):
    """The snapshot list of a session, keyed by version."""
    return {item["version"]: item for item in f.get_json(f"/api/sessions/{n}/snapshots")}


def idle(w):
    """Wait until the session has finished its current turn."""
    w.f.wait_session(w.name, {"status": "idle"}, timeout=15)


def test_automatic_compact_continues_the_work(sdk):
    """D2, H1/H2: The automatic Compact continues work and its first turn does not trigger another Compact."""
    w = setup_compact(sdk)
    report_context(w, 43210)
    assert board_limit(sdk, 1)[0] == 200
    b = new_conversation(w)

    startup = wait_inbox(sdk, b, 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert startup[0].rstrip().endswith(HANDOFF_CONTINUE), startup[0][-300:]
    stored_handoff(w, startup[0])
    assert HANDOFF_WAIT not in startup[0]
    assert str(folder_of(w, "v1")) in startup[0], startup[0][-300:]  # H1: names the saved snapshot folder
    idle(w)
    quiet()

    assert (w.sid(), len(attempts(sdk)), len(sdk.get_json(f"/api/sessions/{w.name}/snapshots"))) == (b, 1, 1)


def test_manual_compact_with_prompt_keeps_the_user_request(sdk):
    """H1: A manual Compact with a prompt sends HANDOFF_USER_REQUEST, a newline and the prompt."""
    w = setup_compact(sdk)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Run lint too"}) == expected(w)

    startup = wait_inbox(sdk, new_conversation(w), 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert f"{HANDOFF_USER_REQUEST}\nRun lint too" in startup[0], startup[0][-300:]
    assert startup[0].rstrip().endswith("Run lint too"), startup[0][-300:]
    stored_handoff(w, startup[0])
    assert str(folder_of(w, "v1")) in startup[0], startup[0][-300:]  # H1: names the saved snapshot folder


def test_handoff_is_stored_as_a_private_file_in_the_saved_version(sdk):
    """D7/D14 / H1, H3-H5: Manual compact saves a private handoff, readable through the CLI and API."""
    w = setup_compact(sdk)

    assert clear(sdk, w.name, {"compact": True}) == expected(w)

    startup = wait_inbox(sdk, new_conversation(w), 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert HANDOFF_WAIT in startup[0], startup[0][-300:]
    assert HANDOFF_CONTINUE not in startup[0]
    assert str(folder_of(w, "v1")) in startup[0], startup[0][-300:]
    text = stored_handoff(w, startup[0])
    path = folder_of(w, "v1") / "handoff.md"
    assert path.is_file(), sorted(p.name for p in folder_of(w, "v1").iterdir())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, oct(stat.S_IMODE(path.stat().st_mode))
    assert path.read_text() == text

    status, body = get_handoff(sdk, w.name, "v1")
    assert status == 200, body
    assert set(body) == {"version", "ts", "text"}, body
    assert (body["version"], body["text"]) == ("v1", text), body
    assert isinstance(body["ts"], str) and body["ts"], body

    reply = cli(sdk, "handoff", w.name, FLOTILLA_NAME=w.name)
    assert (reply.returncode, reply.stdout.strip()) == (0, text.strip()), reply.stderr

    idle(w)
    assert clear(sdk, w.name, {"compact": False}) == (
        200,
        {"ok": True, "message": f"cleared {w.name}; saved v2", "snapshot": "v2"},
    )
    items = listed(sdk, w.name)
    assert (items["v1"]["handoff"], items["v2"]["handoff"]) == (True, False)
    assert get_handoff(sdk, w.name, "v9")[0] == 404
    assert get_handoff(sdk, w.name, "v2")[0] == 404

    newest = cli(sdk, "handoff", w.name)
    named = cli(sdk, "handoff", w.name, "v1")
    assert (newest.returncode, newest.stdout.strip()) == (0, text.strip()), newest.stderr
    assert (named.returncode, named.stdout.strip()) == (0, text.strip()), named.stderr

    new_name = sdk.name()
    assert post(sdk, f"/api/sessions/{w.name}/rename", {"name": new_name})[0] == 200
    status, body = get_handoff(sdk, new_name, "v1")
    assert status == 200 and body["text"] == text, body


def test_codex_snapshot_lists_and_serves_its_handoff(board):
    """H4: The Codex driver's snapshot also marks and serves its handoff."""
    name, _ = sdk_new(board, "--driver", "codex", name="codex-worker")
    send(board, name, "Keep the Codex parser work")
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    assert wait_for(lambda: ("assistant", "ack: Keep the Codex parser work") in codex_chat(board, name), 15)
    (board.out / "codex" / "compact-handoff.txt").write_text(HANDOFF)
    assert clear(board, name, {"compact": True})[0] == 200

    status, body = get_handoff(board, name, "v1")

    assert status == 200 and HANDOFF in body["text"], body
    assert listed(board, name)["v1"]["handoff"] is True


def test_cli_handoff_refuses_when_no_snapshot_has_a_handoff(sdk):
    """H5: With no snapshot holding a handoff the CLI refuses, saying so."""
    w = setup_compact(sdk)
    assert clear(sdk, w.name, {"compact": False}) == (
        200,
        {"ok": True, "message": f"cleared {w.name}; saved v1", "snapshot": "v1"},
    )

    reply = cli(sdk, "handoff", w.name)

    assert reply.returncode != 0, reply.stdout
    assert "handoff" in (reply.stdout + reply.stderr).lower(), (reply.stdout, reply.stderr)
