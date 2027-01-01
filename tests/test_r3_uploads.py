"""specs/flotilla-round3.md IM4 (backend): POST /api/sessions/<n>/uploads, its refusals and upload event. The runner side
of [image: <path>] lines is in test_driver_contract.py (the screen send is obsolete under flotilla-sdk-only DR5)."""

import base64
import json
import re
import stat
from pathlib import Path

from conftest import needs_screen, warm_serve
from ctl_fixtures import events_of, new_idle, post, start
from mcp_fixtures import stable_id
from test_r3_images import png

pytestmark = [needs_screen, warm_serve]


def upload(flotilla, n, data, name="shot.png", media_type="image/png", origin="same"):
    return post(flotilla, f"/api/sessions/{n}/uploads",
                {"name": name, "media_type": media_type, "data": base64.b64encode(data).decode()}, origin=origin)


def mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)


def test_upload_saves_file_and_replies(ctl):
    """IM4: an upload writes state/uploads/<session id>/<utc ts>-<name> (folder 700, file 600) with the exact bytes and
    replies {"path", "media_type", "bytes"}."""
    start(ctl)
    n, _ = new_idle(ctl)
    data = png((10, 20, 30), 6)
    status, body = upload(ctl, n, data)
    assert (status, set(body)) == (200, {"path", "media_type", "bytes"}), body
    path = Path(body["path"])
    folder = ctl.state / "uploads" / stable_id(ctl, n)
    assert (path.parent, bool(re.fullmatch(r"\d.*-shot\.png", path.name))) == (folder, True), path
    assert (body["media_type"], body["bytes"], path.read_bytes() == data) == ("image/png", len(data), True)
    assert (oct(mode(folder)), oct(mode(path))) == ("0o700", "0o600")


def test_upload_refuses_bad_type_and_over_20_mb(ctl):
    """IM4: an svg and an image over 20 MB decoded are refused (4xx), and nothing is written."""
    start(ctl)
    n, _ = new_idle(ctl)
    svg = upload(ctl, n, b"<svg xmlns='http://www.w3.org/2000/svg'/>", "x.svg", "image/svg+xml")
    big = upload(ctl, n, png(pad=20 * 1024 * 1024 + 1024), "big.png")
    assert (400 <= svg[0] < 500, 400 <= big[0] < 500) == (True, True), (svg, big[0])
    folder = ctl.state / "uploads"
    assert not folder.exists() or [p for p in folder.rglob("*") if p.is_file()] == []
    assert events_of(ctl, "upload") == []


def test_upload_name_with_dot_dot_does_not_escape(ctl):
    """IM4: a name with ../ cannot write outside the session's upload folder: it is refused, or saved under a safe
    name inside the folder."""
    start(ctl)
    n, _ = new_idle(ctl)
    status, body = upload(ctl, n, png(), "../../evil.png")
    folder = ctl.state / "uploads" / stable_id(ctl, n)
    assert not (ctl.state / "evil.png").exists() and not (ctl.state / "uploads" / "evil.png").exists()
    assert not list(ctl.home.rglob("evil.png")) or all(p.parent == folder for p in ctl.home.rglob("*evil.png"))
    if status == 200:
        assert (Path(body["path"]).parent, "/" in Path(body["path"]).name) == (folder, False), body
    else:
        assert 400 <= status < 500, (status, body)


def test_upload_cross_origin_refused_and_unknown_session(ctl):
    """IM4: the route is JSON under the same-origin check: no Origin gives 403; an unknown session gives 404."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert upload(ctl, n, png(), origin=None) == (403, {"detail": "cross-origin request"})
    assert upload(ctl, "nosuch", png())[0] == 404


def test_upload_event_logged_without_the_data(ctl):
    """IM4: an upload logs an upload event naming the session and the path, without the image data."""
    start(ctl)
    n, _ = new_idle(ctl)
    data = png((1, 2, 3), 5)
    status, body = upload(ctl, n, data)
    assert status == 200, body
    [event] = events_of(ctl, "upload")
    dumped = json.dumps(event)
    assert (body["path"] in dumped, n in dumped or stable_id(ctl, n) in dumped) == (True, True), event
    assert base64.b64encode(data).decode() not in dumped
