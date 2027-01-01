"""Authenticated downloads of files linked from chat."""

import os
from urllib.parse import unquote, urlencode

from night_helpers import seed_events
from support.frontend_harness import session_event
from test_review_artifacts import artifact, put


def start_board(flotilla, work, *roots):
    """Start a synthetic board with two sessions and explicit artifact roots."""
    for name in ("hydrogen", "sibling"):
        (work / name).mkdir(parents=True, exist_ok=True)
    sessions = [session_event(name, work / name) for name in ("hydrogen", "sibling")]
    seed_events(flotilla, sessions)
    flotilla.start_server(FLOTILLA_ARTIFACT_ROOTS=os.pathsep.join(map(str, roots)))


def request_file(flotilla, *paths, inline=False, name="hydrogen", auth=True):
    """Send all absolute locators as given, including duplicates."""
    params = [("abs", str(path)) for path in paths]
    if inline:
        params.append(("inline", "1"))
    return flotilla.http(f"/api/sessions/{name}/artifact/file?{urlencode(params)}", auth=auth)


def check_file(flotilla, path, data, *, inline=False, mime=None):
    """Check the downloaded bytes, disposition, basename and security headers."""
    status, headers, body = request_file(flotilla, path, inline=inline)
    assert status == 200, body[:200]
    assert headers["Cache-Control"] == "private, no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers.get_content_disposition() == ("inline" if inline and mime else "attachment")
    disposition = headers["Content-Disposition"]
    if "filename*=" in disposition.lower():
        encoded = disposition.lower().index("filename*=") + len("filename*=")
        filename = unquote(disposition[encoded:].split(";", 1)[0].split("'", 2)[2])
    else:
        filename = headers.get_filename()
    assert filename == path.name
    if inline or not mime:
        assert headers.get_content_type() == (mime or "application/octet-stream")
    assert len(body) == len(data)
    assert body == data


def test_browser_formats(flotilla, tmp_path):
    """D2/D3/D9. Serve safe types inline on request and attach them by default."""
    work = tmp_path / "work"
    formats = {
        "a.png": "image/png",
        "a.jpg": "image/jpeg",
        "a.jpeg": "image/jpeg",
        "a.gif": "image/gif",
        "a.webp": "image/webp",
        "a.pdf": "application/pdf",
        "a.txt": "text/plain",
        "hydrogen/out/my report.pdf": "application/pdf",
        "notes/été 1.txt": "text/plain",
    }
    start_board(flotilla, work, work)
    for name, mime in formats.items():
        data = name.encode() + b"\r\n"
        path = put(work, name, data)
        for inline in (False, True):
            check_file(flotilla, path, data, inline=inline, mime=mime)


def test_active_documents_are_attachments(flotilla, tmp_path):
    """D1/D4/D8/D9. Preserve a large report intact and keep active documents off the origin."""
    work = tmp_path / "work"
    report = b"<script>localStorage.setItem('test','executed')</script>".ljust(18_527_674)
    path = put(work, "sibling/review-v2.html", report)
    start_board(flotilla, work, work)
    assert artifact(flotilla, name="hydrogen", abs=str(path))[0] == 400
    assert request_file(flotilla, path, auth=False)[0] == 401
    for inline in (False, True):
        check_file(flotilla, path, report, inline=inline)
        for name in ("a.HTM", "a.svg", "a.xml", "a.bin"):
            data = b"<script>alert(1)</script>\x00\xff"
            check_file(flotilla, put(work, name, data), data, inline=inline)


def test_session_directory_only(flotilla, tmp_path):
    """D6. A sibling session cannot grant access when additional roots are disabled."""
    work = tmp_path / "work"
    data = b"<p>report</p>"
    local = put(work, "hydrogen/review-v2.html", data)
    sibling = put(work, "sibling/review-v2.html", data)
    start_board(flotilla, work)
    assert request_file(flotilla, sibling)[0] == 403
    check_file(flotilla, local, data)


def test_forbidden_files(flotilla, tmp_path):
    """D7. Deny secrets and unsafe paths without returning their contents."""
    work = tmp_path / "work"
    data = b"private fixture"
    outside = put(tmp_path, "outside/a.bin", data)
    escape = work / "alias.txt"
    original = put(work, "original.bin", data)
    escape.symlink_to(outside)
    duplicate = work / "copy.bin"
    duplicate.hardlink_to(original)
    directory = put(work, "hydrogen/local.txt", data).parent
    forbidden = [
        outside,
        put(work, ".private/a", data),
        put(work, "app.env", data),
        put(flotilla.state, "private.txt", data),
        escape,
        duplicate,
        directory,
        directory / ".." / "hydrogen" / "local.txt",
    ]
    start_board(flotilla, work, work, flotilla.state)
    for path in forbidden:
        status, _, body = request_file(flotilla, path, inline=True)
        assert status == 403, path
        assert data not in body
    assert request_file(flotilla, work / "absent.txt")[0] == 404
    assert request_file(flotilla, directory / "local.txt", name="unknown")[0] == 404


def test_invalid_locators(flotilla, tmp_path):
    """D8. Require exactly one absolute locator."""
    work = tmp_path / "work"
    path = put(work, "hydrogen/local.txt")
    start_board(flotilla, work, work)
    for paths in ((), ("",), ("local.txt",), (path, path)):
        assert request_file(flotilla, *paths)[0] == 400, paths


def test_download_size_limits(flotilla, tmp_path):
    """D8/D9. Allow the empty file and exactly 20 MiB but refuse one extra byte."""
    work = tmp_path / "work"
    empty = put(work, "hydrogen/empty.bin", b"")
    start_board(flotilla, work, work)
    check_file(flotilla, empty, b"")
    data = bytes(range(256)) * (20 * 1024 * 1024 // 256)
    check_file(flotilla, put(work, "limit.bin", data), data)
    assert request_file(flotilla, put(work, "over.bin", data + b"x"))[0] == 400
