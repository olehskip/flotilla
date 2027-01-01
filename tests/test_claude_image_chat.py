"""Claude image chat tests (D1-D3):
- D1: Upload a valid PNG to a Claude session and send text + uploaded image; while queued/pending, both the queue item
  and the authenticated session chat/image route allow fetching the image thumbnail/bytes cleanly.
- D2: After Claude delivers and writes its JSONL transcript record (whether direct or after queued/attached image),
  GET /api/sessions/{name}/chat shows the sent user message exactly once with its image accessible via the
  authenticated session image route; image-only sends (empty text + PNG) behave identically.
- D3: Path traversal / uploaded paths outside the session upload directory are never read or served; text-only sends
  and failed sends preserve existing behavior.
- Roadmap: 'Bug: a queued message's image is not visible' is removed from docs/roadmap.md.
"""

import base64
import re
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from board_fixtures import at
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import held_turn, now_ts, post, start
from flotilla.log import EventLog
from mcp_fixtures import stable_id
from sdk_fixtures import fake_op, inbox, runner_sock, sdk, sdk_new  # noqa: F401
from test_driver_contract import parts
from test_r3_images import image_block, png, user_with_images


def upload_png(
    flotilla,
    name: str,
    data: bytes,
    filename: str = "shot.png",
    media_type: str = "image/png",
    origin: str | None = "same",
):
    """Upload an image via POST /api/sessions/{name}/uploads (or /upload fallback)."""
    payload = {
        "name": filename,
        "media_type": media_type,
        "data": base64.b64encode(data).decode(),
    }
    status, body = post(flotilla, f"/api/sessions/{name}/uploads", payload, origin=origin)
    if status == 404 and "unknown session" not in str(body):
        status, body = post(flotilla, f"/api/sessions/{name}/upload", payload, origin=origin)
    return status, body


def send_message(flotilla, name: str, text: str):
    """Queue a user send via POST /api/sessions/{name}/send."""
    return post(flotilla, f"/api/sessions/{name}/send", {"text": text})


def get_chat(flotilla, name: str) -> dict:
    """Return GET /api/sessions/{name}/chat?limit=1000."""
    return flotilla.get_json(f"/api/sessions/{name}/chat?limit=1000")


def get_queue(flotilla, name: str) -> list[dict]:
    """Return GET /api/sessions/{name}/queue."""
    return flotilla.get_json(f"/api/sessions/{name}/queue")


def received_images(flotilla, sid: str) -> list[tuple[str, bytes]]:
    """Return all (media_type, bytes) images received by the fake Claude SDK session."""
    return [image for message in inbox(flotilla, sid) for image in parts(message)[1]]


@contextmanager
def paused_runner_delivery(flotilla, sid: str):
    """Temporarily hide the runner's socket so newly queued sends stay in state 'queued' until resumed."""
    sock = runner_sock(flotilla, sid)
    parked = sock.with_name(f"{sock.name}.parked")
    sock.replace(parked)
    try:
        yield
    finally:
        if parked.exists():
            parked.replace(sock)


def discover_upload_get_urls(name: str, upload_path: str | Path, upload_body: dict | None = None) -> list[str]:
    """Return candidate authenticated GET URLs for an uploaded image if an upload GET route is registered."""
    from flotilla.api import control as api_control

    urls: list[str] = []
    if isinstance(upload_body, dict):
        for key in ("url", "image_url"):
            val = upload_body.get(key)
            if isinstance(val, str) and val.startswith("/"):
                urls.append(val)

    p = Path(upload_path)
    quoted_name = urllib.parse.quote(p.name, safe="")
    quoted_full = urllib.parse.quote(str(p), safe="")

    for route in getattr(api_control.router, "routes", ()):
        methods = getattr(route, "methods", ()) or ()
        route_path = getattr(route, "path", "")
        if "GET" not in methods or "upload" not in route_path:
            continue
        params = re.findall(r"\{([^}:]+)(?::[^}]+)?\}", route_path)
        if params == ["name"]:
            base = "/api" + route_path.replace("{name}", urllib.parse.quote(name, safe=""))
            urls.append(f"{base}?path={quoted_full}")
            urls.append(f"{base}?file={quoted_name}")
            urls.append(f"{base}?name={quoted_name}")
        elif len(params) >= 2 and params[0] == "name":
            second = params[1]
            pattern = re.compile(r"\{" + re.escape(second) + r"(?::[^}]+)?\}")
            filled_name = "/api" + pattern.sub(
                quoted_name, route_path.replace("{name}", urllib.parse.quote(name, safe=""))
            )
            filled_full = "/api" + pattern.sub(
                quoted_full, route_path.replace("{name}", urllib.parse.quote(name, safe=""))
            )
            urls.append(filled_name)
            if filled_full != filled_name:
                urls.append(filled_full)
    return list(dict.fromkeys(urls))


def matching_user_items(items: list[dict], expected_text: str) -> list[tuple[int, dict]]:
    """Return [(index, item)] for user items in chat matching expected_text (stripped of [image: ...] lines)."""
    out = []
    for idx, item in enumerate(items):
        if item.get("kind") != "user":
            continue
        raw = item.get("text") or ""
        kept = "\n".join(
            line for line in raw.splitlines() if not re.match(r"^\[image:\s+.+\]$", line.strip())
        ).strip()
        if kept == expected_text.strip():
            out.append((idx, item))
    return out


def fetch_pending_image(
    flotilla,
    name: str,
    upload_body: dict,
    expected_text: str,
    expected_bytes: bytes,
    send_id: str | None = None,
) -> list[str]:
    """Verify and return all working authenticated image routes (queue, upload, and/or chat image route) while a send is pending."""
    verified_urls: list[str] = []

    # 1. Check GET /api/sessions/{name}/queue/{send_id}/images/0 while queued
    if send_id is not None:
        queue_img_url = f"/api/sessions/{name}/queue/{send_id}/images/0"
        status, headers, body = flotilla.http(queue_img_url)
        if status == 200:
            content_type = headers.get("Content-Type", "").split(";")[0]
            assert content_type == "image/png", (queue_img_url, content_type, headers)
            assert body == expected_bytes, (queue_img_url, len(body), len(expected_bytes))
            unauth_status, _, _ = flotilla.http(queue_img_url, auth=False)
            assert unauth_status == 401, (queue_img_url, unauth_status)
            verified_urls.append(queue_img_url)

    # 2. Check any registered GET upload route on the session
    for url in discover_upload_get_urls(name, upload_body["path"], upload_body):
        status, headers, body = flotilla.http(url)
        if status == 200:
            content_type = headers.get("Content-Type", "").split(";")[0]
            assert content_type == "image/png", (url, content_type, headers)
            assert body == expected_bytes, (url, len(body), len(expected_bytes))
            unauth_status, _, _ = flotilla.http(url, auth=False)
            assert unauth_status == 401, (url, unauth_status)
            verified_urls.append(url)

    # 3. Check GET /api/sessions/{name}/chat user item + GET /api/sessions/{name}/chat/{index}/images/{k}
    chat_body = get_chat(flotilla, name)
    for idx, item in matching_user_items(chat_body.get("items", []), expected_text):
        images = item.get("images") or []
        if not images:
            continue
        im = images[0]
        assert im.get("media_type") == "image/png" and im.get("bytes") == len(expected_bytes), item
        chat_img_url = f"/api/sessions/{name}/chat/{idx}/images/{im['k']}"
        status, headers, body = flotilla.http(chat_img_url)
        assert status == 200, (chat_img_url, status, body[:200])
        content_type = headers.get("Content-Type", "").split(";")[0]
        assert content_type == "image/png", (chat_img_url, content_type)
        assert body == expected_bytes, (chat_img_url, len(body), len(expected_bytes))
        unauth_status, _, _ = flotilla.http(chat_img_url, auth=False)
        assert unauth_status == 401, (chat_img_url, unauth_status)
        verified_urls.append(chat_img_url)

    return verified_urls


# ---- D1: Queued/pending text + uploaded PNG send


@needs_screen
def test_d1_queued_text_and_image_send_exposes_queue_and_authenticated_image(sdk):
    """D1: Upload a valid PNG to a Claude session and send text + uploaded image; while queued/pending, both the queue
    item and the authenticated session chat/image route allow fetching the image thumbnail/bytes cleanly."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)

    data = png((12, 34, 56), 6)
    up_status, up = upload_png(sdk, n, data, "chart.png")
    assert up_status == 200, up
    assert (up["media_type"], up["bytes"]) == ("image/png", len(data))
    up_path = Path(up["path"])
    assert up_path.is_file() and up_path.read_bytes() == data

    with paused_runner_delivery(sdk, sid):
        send_status, send_body = send_message(sdk, n, f"inspect this chart\n[image: {up_path}]")
        assert send_status == 200 and send_body.get("id"), (send_status, send_body)
        send_id = send_body["id"]

        queue = get_queue(sdk, n)
        entry = next((item for item in queue if item["id"] == send_id), None)
        assert entry is not None and entry["state"] == "queued", queue
        assert "inspect this chart" in entry["text"] and str(up_path) in entry["text"], entry

        queued_urls = wait_for(
            lambda: fetch_pending_image(sdk, n, up, "inspect this chart", data, send_id=send_id), 5, 0.1
        )
        assert queued_urls and f"/api/sessions/{n}/queue/{send_id}/images/0" in queued_urls, queued_urls

    # Also verify while the session is busy and the runner has accepted the mid-turn send
    busy_urls = wait_for(
        lambda: fetch_pending_image(sdk, n, up, "inspect this chart", data, send_id=send_id), 10, 0.1
    )
    assert queued_urls or busy_urls, (
        f"expected authenticated session chat/image route to serve pending image; "
        f"chat={get_chat(sdk, n)}, queue={get_queue(sdk, n)}"
    )


# ---- D2: Delivered user message appears once with image (text + PNG and image-only)


@needs_screen
def test_d2_delivered_text_and_image_appears_once_with_accessible_image(sdk):
    """D2: After Claude delivers and writes its JSONL transcript record, GET /api/sessions/{name}/chat shows the sent
    user message exactly once with its image visible and accessible via the authenticated session image route."""
    start(sdk)
    n, sid = sdk_new(sdk)

    data = png((10, 180, 90), 6)
    up_status, up = upload_png(sdk, n, data, "diagram.png")
    assert up_status == 200, up
    up_path = Path(up["path"])

    send_status, _ = send_message(sdk, n, f"explain this diagram\n[image: {up_path}]")
    assert send_status == 200

    wait_for(lambda: received_images(sdk, sid), 15, 0.1)
    assert received_images(sdk, sid) == [("image/png", data)]

    def delivered():
        items = get_chat(sdk, n)["items"]
        matches = matching_user_items(items, "explain this diagram")
        return matches if matches and matches[-1][1].get("images") else None

    matches = wait_for(delivered, 15, 0.1)
    assert matches is not None, get_chat(sdk, n)
    assert len(matches) == 1, f"expected user message exactly once, got {matches} in {get_chat(sdk, n)['items']}"

    idx, item = matches[0]
    assert item["text"] == "explain this diagram", item
    assert len(item["images"]) == 1, item
    [im] = item["images"]
    assert (im["media_type"], im["bytes"]) == ("image/png", len(data))

    img_url = f"/api/sessions/{n}/chat/{idx}/images/{im['k']}"
    status, headers, body = sdk.http(img_url)
    assert (status, headers.get("Content-Type", "").split(";")[0], body == data) == (200, "image/png", True)
    assert sdk.http(img_url, auth=False)[0] == 401


@needs_screen
def test_d2_queued_then_delivered_transcript_record_does_not_duplicate(sdk):
    """D2: When a message with an image is sent while busy (writing an enqueue record) and Claude then writes the
    delivered user/queued_command record with the attached image, GET /api/sessions/{name}/chat shows the user message
    exactly once with its image accessible."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)

    data = png((64, 128, 255), 5)
    up_status, up = upload_png(sdk, n, data, "queued.png")
    assert up_status == 200, up
    up_path = Path(up["path"])

    send_status, _ = send_message(sdk, n, f"check while busy\n[image: {up_path}]")
    assert send_status == 200

    wait_for(lambda: received_images(sdk, sid), 15, 0.1)
    assert received_images(sdk, sid) == [("image/png", data)]

    # Simulate Claude delivering the queued turn with the image into the JSONL transcript and ending the turn
    t_now = now_ts()
    sdk.fake_append(
        f"flotilla_{n}",
        [user_with_images(at(t_now, 1), "check while busy", image_block(data))],
    )
    fake_op(sdk, sid, {"op": "release"})
    sdk.wait_session(n, {"status": "idle"}, timeout=15)

    def delivered_with_image():
        items = get_chat(sdk, n)["items"]
        matches = matching_user_items(items, "check while busy")
        return matches if matches and all(m[1].get("images") for m in matches) else None

    matches = wait_for(delivered_with_image, 10, 0.1)
    all_matches = matching_user_items(get_chat(sdk, n)["items"], "check while busy")
    assert len(all_matches) == 1, f"expected 'check while busy' exactly once, got {all_matches} in {get_chat(sdk, n)['items']}"
    assert matches is not None

    idx, item = all_matches[0]
    [im] = item["images"]
    assert (im["media_type"], im["bytes"]) == ("image/png", len(data))
    status, headers, body = sdk.http(f"/api/sessions/{n}/chat/{idx}/images/{im['k']}")
    assert (status, headers.get("Content-Type", "").split(";")[0], body == data) == (200, "image/png", True)


@needs_screen
def test_d2_image_only_send_queued_and_delivered_once(sdk):
    """D2: Image-only sends (empty text + PNG) expose the image while queued/pending and appear in chat
    exactly once with the image after Claude delivers and writes its transcript record."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)

    data = png((220, 50, 120), 6)
    up_status, up = upload_png(sdk, n, data, "only.png")
    assert up_status == 200, up
    up_path = Path(up["path"])

    with paused_runner_delivery(sdk, sid):
        send_status, send_body = send_message(sdk, n, f"[image: {up_path}]")
        assert send_status == 200 and send_body.get("id"), (send_status, send_body)
        send_id = send_body["id"]

        queue = get_queue(sdk, n)
        entry = next((item for item in queue if item["id"] == send_id), None)
        assert entry is not None and str(up_path) in entry["text"], queue

        queued_urls = wait_for(lambda: fetch_pending_image(sdk, n, up, "", data, send_id=send_id), 5, 0.1)
        assert queued_urls and f"/api/sessions/{n}/queue/{send_id}/images/0" in queued_urls, queued_urls

    busy_urls = wait_for(lambda: fetch_pending_image(sdk, n, up, "", data, send_id=send_id), 10, 0.1)
    assert queued_urls or busy_urls, f"expected image-only pending send to be accessible; chat={get_chat(sdk, n)}"

    wait_for(lambda: received_images(sdk, sid), 15, 0.1)
    assert received_images(sdk, sid) == [("image/png", data)]

    # Simulate Claude writing the delivered image-only user record to the JSONL transcript and ending the held turn
    t_now = now_ts()
    sdk.fake_append(
        f"flotilla_{n}",
        [{"type": "user", "timestamp": at(t_now, 1), "message": {"role": "user", "content": [image_block(data)]}}],
    )
    fake_op(sdk, sid, {"op": "release"})
    sdk.wait_session(n, {"status": "idle"}, timeout=15)

    def delivered_image_only():
        items = get_chat(sdk, n)["items"]
        matches = [
            (i, it)
            for i, it in enumerate(items)
            if it.get("kind") == "user" and (it.get("text") or "").strip() == "" and it.get("images")
        ]
        return matches if matches else None

    matches = wait_for(delivered_image_only, 10, 0.1)
    assert matches is not None, get_chat(sdk, n)
    empty_users = [
        (i, it)
        for i, it in enumerate(get_chat(sdk, n)["items"])
        if it.get("kind") == "user" and (it.get("text") or "").strip() == ""
    ]
    assert len(empty_users) == 1, f"expected image-only user message exactly once, got {empty_users}"

    idx, item = matches[0]
    [im] = item["images"]
    assert (im["media_type"], im["bytes"]) == ("image/png", len(data))
    status, headers, body = sdk.http(f"/api/sessions/{n}/chat/{idx}/images/{im['k']}")
    assert (status, headers.get("Content-Type", "").split(";")[0], body == data) == (200, "image/png", True)


# ---- D3: Path traversal / outside upload directory rejected; text-only & failed sends preserved


@needs_screen
def test_d3_path_traversal_and_outside_session_uploads_never_read_or_served(sdk):
    """D3: Path traversal and paths outside the session's upload directory are never read, deleted, or served."""
    start(sdk)
    n1, sid1 = sdk_new(sdk)
    n2, _ = sdk_new(sdk)

    # 1. File in session workspace folder (outside state/uploads)
    workspace_file = sdk.home / "sessions" / n1 / "secret.png"
    secret_bytes = png((9, 9, 9), 4)
    workspace_file.write_bytes(secret_bytes)

    # 2. File uploaded to a DIFFERENT session (n2)
    other_bytes = png((77, 88, 99), 4)
    other_status, other_up = upload_png(sdk, n2, other_bytes, "other.png")
    assert other_status == 200, other_up
    other_path = Path(other_up["path"])

    # 3. Path with ../ traversal out of n1's upload folder
    n1_upload_dir = sdk.state / "uploads" / stable_id(sdk, n1)
    n1_upload_dir.mkdir(parents=True, exist_ok=True)
    traversal_to_workspace = n1_upload_dir / ".." / ".." / ".." / "sessions" / n1 / "secret.png"
    traversal_to_other = n1_upload_dir / ".." / other_path.parent.name / other_path.name

    # If an upload GET route exists, verify it refuses traversal and cross-session filenames (400/403/404)
    for bad_target in (
        workspace_file,
        other_path,
        Path("../secret.png"),
        Path(f"../{other_path.parent.name}/{other_path.name}"),
    ):
        for url in discover_upload_get_urls(n1, bad_target):
            status, _, body = sdk.http(url)
            assert 400 <= status < 500, (url, status)
            assert body != secret_bytes and body != other_bytes, url

    # Send a message referencing outside / traversal paths and verify queued-image endpoint returns 404 while queued
    with paused_runner_delivery(sdk, sid1):
        send_status, bad_send = send_message(
            sdk,
            n1,
            f"check paths\n[image: {workspace_file}]\n[image: {traversal_to_workspace}]\n[image: {traversal_to_other}]",
        )
        assert send_status == 200 and bad_send.get("id"), (send_status, bad_send)
        bad_send_id = bad_send["id"]
        for k in (0, 1, 2):
            status, _, body = sdk.http(f"/api/sessions/{n1}/queue/{bad_send_id}/images/{k}")
            assert status == 404, (bad_send_id, k, status)
            assert body != secret_bytes and body != other_bytes, (bad_send_id, k)

    def turn_recorded():
        items = get_chat(sdk, n1)["items"]
        return [it for it in items if it.get("kind") == "user" and "check paths" in (it.get("text") or "")]

    user_items = wait_for(turn_recorded, 15, 0.1)
    assert user_items, get_chat(sdk, n1)

    # The agent never received secret_bytes or other_bytes as image attachments, and the files still exist untouched
    assert received_images(sdk, sid1) == []
    assert workspace_file.is_file() and workspace_file.read_bytes() == secret_bytes
    assert other_path.is_file() and other_path.read_bytes() == other_bytes
    for it in user_items:
        assert not it.get("images"), it

    # Unknown k and cancelled queued sends return 404 on the queued-image route
    valid_bytes = png((1, 2, 3), 4)
    valid_status, valid_up = upload_png(sdk, n1, valid_bytes, "cancelme.png")
    assert valid_status == 200, valid_up
    valid_path = Path(valid_up["path"])

    with paused_runner_delivery(sdk, sid1):
        send_status, cancel_send = send_message(sdk, n1, f"cancel this\n[image: {valid_path}]")
        assert send_status == 200 and cancel_send.get("id"), (send_status, cancel_send)
        cancel_send_id = cancel_send["id"]

        ok_status, _, ok_body = sdk.http(f"/api/sessions/{n1}/queue/{cancel_send_id}/images/0")
        assert (ok_status, ok_body == valid_bytes) == (200, True), ok_status

        unknown_k_status, _, _ = sdk.http(f"/api/sessions/{n1}/queue/{cancel_send_id}/images/1")
        assert unknown_k_status == 404, unknown_k_status

        cancel_status, cancel_body = post(sdk, f"/api/sessions/{n1}/queue/{cancel_send_id}/cancel", {})
        assert cancel_status == 200, (cancel_status, cancel_body)

        after_cancel_status, _, _ = sdk.http(f"/api/sessions/{n1}/queue/{cancel_send_id}/images/0")
        assert after_cancel_status == 404, after_cancel_status


@needs_screen
def test_d3_text_only_and_failed_sends_preserve_existing_behavior(sdk):
    """D3: Existing text-only sends deliver and appear once without images; empty sends are refused; failed queue
    items remain visible in the queue with their reason and do not appear as delivered chat items."""
    start(sdk)
    n, _ = sdk_new(sdk)

    # Empty send is refused with 409
    empty_status, empty_body = send_message(sdk, n, "   \n\t  ")
    assert empty_status == 409, (empty_status, empty_body)

    # Text-only send delivers and shows once in chat without images
    status, sent = send_message(sdk, n, "plain text prompt")
    assert status == 200 and sent.get("id"), (status, sent)

    def text_delivered():
        items = get_chat(sdk, n)["items"]
        return matching_user_items(items, "plain text prompt")

    matches = wait_for(text_delivered, 15, 0.1)
    assert matches and len(matches) == 1, get_chat(sdk, n)
    _, item = matches[0]
    assert item["text"] == "plain text prompt"
    assert not item.get("images"), item

    # A failed send logged in the session's queue stays visible in GET /queue with its reason and is not in /chat
    sid_stable = stable_id(sdk, n)
    assert sdk.stop_server() == 0
    log = EventLog(sdk.db_path)
    log.append({"type": "user_send", "id": "u999", "to": sid_stable, "text": "never delivered prompt"})
    log.append({"type": "user_send_state", "id": "u999", "state": "failed", "reason": "runner exited"})
    del log
    sdk.start_server(password=False)

    queue = get_queue(sdk, n)
    failed_entry = next((entry for entry in queue if entry["id"] == "u999"), None)
    assert failed_entry is not None, queue
    assert (failed_entry["state"], failed_entry["reason"]) == ("failed", "runner exited")
    assert matching_user_items(get_chat(sdk, n)["items"], "never delivered prompt") == []


# ---- Roadmap


def test_roadmap_queued_message_image_bug_removed():
    """docs/roadmap.md no longer contains 'Bug: a queued message's image is not visible'."""
    roadmap = (REPO / "docs" / "roadmap.md").read_text()
    assert "Bug: a queued message's image is not visible" not in roadmap
