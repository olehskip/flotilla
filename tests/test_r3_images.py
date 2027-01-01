"""specs/flotilla-round3.md IM1 (image refs on chat items) and IM2 (the image route), with small generated PNGs in the
fake transcripts."""

import base64
import json
import struct
import zlib

from board_fixtures import assistant, at, text, tool_use, usage
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import new_idle, now_ts, start

pytestmark = [needs_screen, warm_serve]

CACHE = "private, max-age=31536000, immutable"


def png(rgb=(255, 0, 0), size=4, pad=0):
    """A valid size x size PNG of one colour; pad adds a tEXt chunk of that many bytes."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    body = chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw))
    if pad:
        body += chunk(b"tEXt", b"pad\x00" + b"p" * pad)
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


def image_block(data, media_type="image/png"):
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.b64encode(data).decode()}}


def user_with_images(ts, words, *blocks):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": words},
                                                                                    *blocks]}}


def tool_result_with_images(ts, uid, *blocks):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": uid, "content": [*blocks]}]}}


def chat(flotilla, n, base=""):
    return flotilla.get_json(f"/api/sessions/{n}{base}/chat?limit=1000")


def image(flotilla, n, index, k, base=""):
    return flotilla.http(f"/api/sessions/{n}{base}/chat/{index}/images/{k}")


RED, BLUE, GREEN = png((255, 0, 0)), png((0, 0, 255), 8), png((0, 255, 0))


def image_session(ctl):
    """A user prompt with two pasted images, an assistant text, a Read tool whose result holds one image."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_with_images(at(t0, 0), "see these screenshots", image_block(RED), image_block(BLUE)),
        assistant(at(t0, 1), "a1", [text("looking")], usage(1, 1, 0, 0)),
        assistant(at(t0, 2), "a2", [tool_use("u1", "Read", {"file_path": "/tmp/shot.png"})], usage(1, 1, 0, 0)),
        tool_result_with_images(at(t0, 3), "u1", image_block(GREEN)),
    ])
    wait_for(lambda: len(chat(ctl, n)["items"]) == 4, 5)
    return n


def test_user_and_tool_items_carry_image_refs_without_base64(ctl):
    """IM1: the user item and the tool item get images [{"k", "media_type", "bytes"}] in order; no base64 is in the chat
    JSON."""
    n = image_session(ctl)
    got = chat(ctl, n)
    items = got["items"]
    assert [i["kind"] for i in items] == ["user", "assistant", "tool", "turn"]
    assert [{k: im[k] for k in ("media_type", "bytes")} for im in items[0]["images"]] == [
        {"media_type": "image/png", "bytes": len(RED)}, {"media_type": "image/png", "bytes": len(BLUE)}]
    assert [{k: im[k] for k in ("media_type", "bytes")} for im in items[2]["images"]] == [
        {"media_type": "image/png", "bytes": len(GREEN)}]
    assert len({im["k"] for im in items[0]["images"]}) == 2
    dumped = json.dumps(got)
    assert [b for b in (RED, BLUE, GREEN) if base64.b64encode(b).decode() in dumped] == []
    assert "images" not in items[1] or items[1]["images"] == []


def test_image_route_returns_exact_bytes_type_and_cache_headers(ctl):
    """IM2: the image route returns the exact bytes with the media type, Cache-Control private, max-age=31536000,
    immutable, and an ETag; each k gives its own image."""
    n = image_session(ctl)
    items = chat(ctl, n)["items"]
    got = {}
    for index, want in ((0, [RED, BLUE]), (2, [GREEN])):
        for im, data in zip(items[index]["images"], want):
            status, headers, body = image(ctl, n, index, im["k"])
            got[(index, im["k"])] = (status, headers.get("Content-Type", "").split(";")[0], body == data,
                                     headers.get("Cache-Control"), bool(headers.get("ETag")))
    assert set(got.values()) == {(200, "image/png", True, CACHE, True)}, got
    assert len(got) == 3


def test_image_route_404s(ctl):
    """IM2: an out-of-range k, an unknown item index and an item without images give 404."""
    n = image_session(ctl)
    assert [image(ctl, n, 0, 9)[0], image(ctl, n, 99, 0)[0], image(ctl, n, 1, 0)[0]] == [404, 404, 404]


def test_disallowed_media_type_is_404(ctl):
    """IM1/IM2: an SVG block is listed like any image block, but only image/png, image/jpeg, image/gif and image/webp
    are served: the SVG gives 404, and its base64 is not in the chat either."""
    start(ctl)
    n, _ = new_idle(ctl)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    ctl.fake_append(f"flotilla_{n}", [user_with_images(now_ts(), "an svg", image_block(svg, "image/svg+xml"),
                                                       image_block(RED))])
    wait_for(lambda: chat(ctl, n)["items"], 5)
    item = chat(ctl, n)["items"][0]
    by_type = {im["media_type"]: im["k"] for im in item.get("images", [])}
    assert image(ctl, n, 0, by_type["image/png"])[2] == RED
    assert set(by_type) == {"image/svg+xml", "image/png"}, item
    assert image(ctl, n, 0, by_type["image/svg+xml"])[0] == 404
    assert base64.b64encode(svg).decode() not in json.dumps(chat(ctl, n))


def test_image_over_20_mb_decoded_is_404(ctl):
    """IM2: an image over 20 MB decoded gives 404; a small one next to it is still served."""
    start(ctl)
    n, _ = new_idle(ctl)
    big = png(pad=20 * 1024 * 1024 + 1024)
    ctl.fake_append(f"flotilla_{n}", [user_with_images(now_ts(), "huge", image_block(big), image_block(RED))])
    wait_for(lambda: chat(ctl, n)["items"], 15)
    item = chat(ctl, n)["items"][0]
    ks = [im["k"] for im in item["images"]]
    assert len(ks) == 2, item
    assert (image(ctl, n, 0, ks[0])[0], image(ctl, n, 0, ks[1])[2] == RED) == (404, True)


def test_subagent_images(ctl):
    """IM1/IM2: a subagent chat's items carry image refs, and the route under /subagents/<id>/ returns the bytes."""
    start(ctl)
    n, fake = new_idle(ctl)
    t0 = now_ts()
    recs = [{**user_with_images(at(t0, 0), "check this", image_block(BLUE)), "isSidechain": True, "agentId": "h1"},
            {**assistant(at(t0, 1), "s1", [text("ok")], usage(1, 1, 0, 0)), "isSidechain": True, "agentId": "h1"}]
    path = ctl.claude_home / "projects" / "x" / fake["session_id"] / "subagents" / "agent-h1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    base = "/subagents/h1"
    wait_for(lambda: chat(ctl, n, base)["items"], 5)
    items = chat(ctl, n, base)["items"]
    assert [{k: im[k] for k in ("media_type", "bytes")} for im in items[0]["images"]] == [
        {"media_type": "image/png", "bytes": len(BLUE)}]
    status, headers, body = image(ctl, n, 0, items[0]["images"][0]["k"], base)
    assert (status, headers.get("Content-Type", "").split(";")[0], body == BLUE) == (200, "image/png", True)
    assert base64.b64encode(BLUE).decode() not in json.dumps(chat(ctl, n, base))
