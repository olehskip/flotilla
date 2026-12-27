"""Uploaded images are dropped once the agent has the send (asked in chat, no spec file): the page uploads an image with
POST /api/sessions/<n>/uploads (state/uploads/<session id>/...), the send carries an [image: <path>] line, the runner
passes the file to the agent as an image, and once the agent has accepted the send the uploaded file is deleted. A
file outside state/uploads is never deleted, and the chat still serves the image from the transcript.

Items: U1 claude (SDK fake) send deletes the upload; U2 the same for antigravity (ACP fake); U3 a line naming a file
outside state/uploads is not deleted; U4 the chat image route still answers 200 with the same bytes."""

import os
from pathlib import Path

import pytest
from acp_fake import acp_inbox, install_acp_fake
from conftest import needs_screen, wait_for
from ctl_fixtures import post
from sdk_fixtures import cli, inbox, install_sdk_fake, sdk_new, start
from test_driver_contract import parts
from test_r3_images import png
from test_r3_uploads import upload

pytestmark = needs_screen


@pytest.fixture
def board(ctl, monkeypatch):
    """The ctl flotilla with the SDK fake (claude) and the ACP fake (agy) installed, serve started."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)
    return ctl


def new_session(flotilla, driver):
    """A running idle session of this driver; returns (name, session id, what-the-agent-received function)."""
    if driver == "claude":
        n, sid = sdk_new(flotilla)
        return n, sid, lambda: inbox(flotilla, sid)
    n = flotilla.name()
    r = cli(flotilla, "new", n, "--driver", "antigravity", timeout=60)
    assert r.returncode == 0, (r.stdout, r.stderr)
    s = flotilla.wait_session(n, {"driver": "antigravity", "running": True}, timeout=20)
    assert s and s.get("session_id"), s
    sid = s["session_id"]
    return n, sid, lambda: acp_inbox(flotilla, sid)


def uploaded(flotilla, n, data, name="shot.png"):
    status, body = upload(flotilla, n, data, name)
    assert status == 200, body
    path = Path(body["path"])
    assert (flotilla.state / "uploads") in path.parents and path.read_bytes() == data, path
    return path


def send(flotilla, n, text):
    status, body = post(flotilla, f"/api/sessions/{n}/send", {"text": text})
    assert status == 200, body


def received_images(received):
    return [image for message in received() for image in parts(message)[1]]


@pytest.mark.parametrize("driver", ["claude", "antigravity"])
def test_uploaded_image_reaches_agent_and_file_is_deleted(board, driver):
    """U1 (claude, SDK fake), U2 (antigravity, ACP fake): after a send with one uploaded image is delivered, the agent
    got the image bytes, and the file under state/uploads no longer exists."""
    n, _, received = new_session(board, driver)
    data = png((12, 34, 56), 6)
    path = uploaded(board, n, data)
    send(board, n, f"what is in this?\n[image: {path}]")
    wait_for(lambda: received_images(received), 15, 0.1)
    assert received_images(received) == [("image/png", data)]
    assert wait_for(lambda: not path.exists(), 10, 0.1), f"{path} still exists after the agent got the send"


def test_image_line_outside_uploads_is_never_deleted(board):
    """U3: a [image: <path>] line naming a file in the session's folder (outside state/uploads) is not deleted, while
    the uploaded image of the same send is."""
    n, _, received = new_session(board, "claude")
    folder = board.home / "sessions" / n
    assert folder.is_dir(), folder
    outside = folder / "mine.png"
    mine = png((9, 9, 9))
    outside.write_bytes(mine)
    data = png((200, 10, 10), 5)
    path = uploaded(board, n, data)
    send(board, n, f"compare\n[image: {path}]\n[image: {outside}]")
    wait_for(lambda: received_images(received), 15, 0.1)
    assert wait_for(lambda: not path.exists(), 10, 0.1), f"{path} still exists after the agent got the send"
    assert (outside.exists(), outside.read_bytes() == mine) == (True, True)


@pytest.mark.parametrize("driver", ["claude", "antigravity"])
def test_chat_still_shows_image_after_upload_is_deleted(board, driver):
    """U4: once the uploaded file is gone, the chat's user item still lists the image and the chat image route answers
    200 with the same bytes, read from the transcript."""
    n, _, received = new_session(board, driver)
    data = png((0, 128, 255), 7)
    path = uploaded(board, n, data)
    send(board, n, f"see this\n[image: {path}]")
    wait_for(lambda: received_images(received), 15, 0.1)
    assert wait_for(lambda: not path.exists(), 10, 0.1), f"{path} still exists after the agent got the send"

    def user_item():
        items = board.get_json(f"/api/sessions/{n}/chat?limit=1000")["items"]
        return next(((i, it) for i, it in enumerate(items) if it["kind"] == "user" and it.get("images")), None)

    found = wait_for(user_item, 15, 0.1)
    assert found, board.get_json(f"/api/sessions/{n}/chat?limit=1000")
    index, item = found
    [im] = item["images"]
    status, headers, body = board.http(f"/api/sessions/{n}/chat/{index}/images/{im['k']}")
    assert (status, headers.get("Content-Type", "").split(";")[0], body == data) == (200, "image/png", True)
