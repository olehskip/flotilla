"""The HTTP board (flotilla-mvp D22, its page items replaced by flotilla-board D10)."""

import hashlib
import json
import time

from conftest import listening_addresses, needs_screen, LOGIN_WAIT_SECONDS

pytestmark = needs_screen


def test_listens_on_loopback_only(flotilla):
    """D22: HTTP listens on 127.0.0.1:<FLOTILLA_PORT> only."""
    flotilla.start_server()
    assert listening_addresses(flotilla.port, flotilla.server.pid) == ["0100007F"]


def test_no_password_every_path_503(flotilla):
    """D22 (with board D10): with no state/passwd every path answers 503 with the plain-text hint."""
    flotilla.start_server(password=False)
    hint = "set a password with flotilla passwd"
    for path in ("/", "/api/board", "/nope", "/assets/app.js"):
        for auth in (True, False):
            status, _, body = flotilla.http(path, auth=auth)
            assert (status, body.decode().strip()) == (503, hint), (path, auth)


def test_missing_wrong_or_other_user_auth_is_401(flotilla):
    """D22: no header, a wrong password, or another user answers 401 with WWW-Authenticate Basic realm flotilla."""
    flotilla.start_server()
    for kw in ({"auth": False}, {"password": "px"}, {"user": "other"}):
        status, headers, _ = flotilla.http("/api/board", **kw)
        assert (status, headers.get("WWW-Authenticate")) == (401, 'Basic realm="flotilla"'), kw


def test_wrong_password_takes_a_second(flotilla):
    """D22: a wrong password takes at least FLOTILLA_LOGIN_WAIT_SECONDS (1 s in production) to answer."""
    flotilla.start_server()
    start = time.monotonic()
    status, _, _ = flotilla.http("/", password="px")
    assert status == 401
    assert time.monotonic() - start >= LOGIN_WAIT_SECONDS


def test_page_is_the_built_frontend(flotilla):
    """D22 page items replaced by board D10/D12: GET / is 200 HTML, the built index.html."""
    flotilla.start_server()
    status, headers, body = flotilla.http("/")
    assert (status, headers.get_content_type(), body.decode()) == (200, "text/html", flotilla.index_html)


def test_api_board_is_json(flotilla):
    """D22 (+ night D1/Rulings: the board also holds cards; flaky-tests-2 D1): GET /api/board is 200 JSON with harness_sha, sessions and no cards yet."""
    flotilla.start_server()
    flotilla.wait_board(lambda b: b.get("harness_sha") is not None)
    status, headers, body = flotilla.http("/api/board")
    assert (status, headers.get_content_type()) == (200, "application/json")
    board = json.loads(body)
    assert {"harness_sha", "sessions", "cards"} <= set(board), sorted(board)
    assert (board["harness_sha"], board["sessions"], len(board["cards"])) == (
        hashlib.sha1(b"rules v1").hexdigest(), {}, 0)


def test_other_api_paths_404(flotilla):
    """D22 with board D10: unknown /api paths and missing assets answer 404 (other paths now give the frontend)."""
    flotilla.start_server()
    for path in ("/api/boardx", "/api/nope", "/api", "/assets/nope.js"):
        assert flotilla.http(path)[0] == 404, path


def test_new_password_applies_without_restart(flotilla):
    """D22: a password changed by flotilla passwd applies to the next request."""
    flotilla.start_server()
    assert flotilla.http("/api/board")[0] == 200
    rc, out = flotilla.cli_pty(["passwd"], ["pw2", "pw2"])
    assert rc == 0, out
    assert flotilla.http("/api/board", password="pw2")[0] == 200
    assert flotilla.http("/api/board", password="pw")[0] == 401
