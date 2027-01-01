"""specs/flotilla-round3.md L1 (no wait without Authorization), L2 (gzip), L4 (/api/messages?after=)."""

import gzip
import json
import time

import pytest
from inproc_fixtures import inproc  # noqa: F401
from conftest import needs_screen, wait_for, LOGIN_WAIT_SECONDS
from night_helpers import flotilla_message, minutes_ago, new_session, seed_events, shift

pytestmark = needs_screen

OVERDUE = 3  # FLOTILLA_OVERDUE_SECONDS for the overdue test: longer than serve may take to start on a loaded host
PATHS = ("/", "/sessions", "/assets/app.js", "/api/graph", "/api/board")


# ---- L1

@pytest.mark.serial
def test_no_authorization_gets_401_at_once(flotilla):
    """L1: a request without an Authorization header gets 401 in under 0.3 s, on page, asset and API paths."""
    flotilla.start_server()
    got = {}
    for path in PATHS:
        t = time.monotonic()
        status = flotilla.http(path, auth=False)[0]
        got[path] = (status, time.monotonic() - t < 0.3)
    assert got == {p: (401, True) for p in PATHS}


def test_wrong_password_still_waits_a_second(flotilla):
    """L1: a present but wrong Authorization still waits FLOTILLA_LOGIN_WAIT_SECONDS (1 s in production) before the
    401."""
    flotilla.start_server()
    for path in ("/sessions", "/api/graph"):
        t = time.monotonic()
        assert flotilla.http(path, password="px")[0] == 401
        took = time.monotonic() - t
        assert LOGIN_WAIT_SECONDS <= took < LOGIN_WAIT_SECONDS + 2, (path, took)


# ---- L2

def get(flotilla, path, accept="gzip"):
    headers = {"Accept-Encoding": accept} if accept else {}
    return flotilla.request("GET", path, headers=headers)


def big_asset(flotilla):
    """A 6 KB asset and an index.html over 1 KB in the test's frontend build, written before the server starts."""
    js = "console.log('flotilla big asset');\n" * 180
    (flotilla.dist / "assets" / "big.js").write_text(js)
    html = flotilla.index_html.replace("</body>", "<!-- " + "padding " * 200 + "-->\n</body>")
    (flotilla.dist / "index.html").write_text(html)
    return js, html


def seeded_messages(flotilla, count=40):
    t = minutes_ago(30)
    a, b = flotilla.name(), flotilla.name()
    seed_events(flotilla, [flotilla_message(shift(t, i), f"m{i + 1}", a, b, "info", f"message number {i} " + "z" * 40)
                           for i in range(count)])


def test_gzip_on_large_asset_and_index(flotilla):
    """L2: with Accept-Encoding gzip, an asset and index.html of 1 KB or more come gzip-compressed and decompress to
    the file."""
    js, html = big_asset(flotilla)
    flotilla.start_server()
    for path, want in (("/assets/big.js", js), ("/", html)):
        status, headers, body = get(flotilla, path)
        assert (status, headers.get("Content-Encoding")) == (200, "gzip"), path
        assert gzip.decompress(body).decode() == want, path


def test_gzip_on_large_api_json(flotilla):
    """L2: a JSON API reply of 1 KB or more comes gzip-compressed and decompresses to the same JSON."""
    seeded_messages(flotilla)
    flotilla.start_server()
    plain = flotilla.get_json("/api/messages")
    assert len(json.dumps(plain)) >= 1024
    status, headers, body = get(flotilla, "/api/messages")
    assert (status, headers.get("Content-Encoding")) == (200, "gzip")
    assert json.loads(gzip.decompress(body)) == plain


def test_no_gzip_below_1kb_or_when_not_accepted(flotilla):
    """L2: a reply under 1 KB is not compressed, and nothing is compressed without Accept-Encoding gzip."""
    big_asset(flotilla)
    flotilla.start_server()
    small = get(flotilla, "/assets/app.js")
    assert (small[0], small[1].get("Content-Encoding"), small[2].decode()) == (200, None, flotilla.app_js)
    for path in ("/assets/big.js", "/"):
        status, headers, _ = get(flotilla, path, accept="identity")
        assert (status, headers.get("Content-Encoding")) == (200, None), path


# ---- L4

def page(flotilla, cursor=""):
    """GET /api/messages?after=<cursor>: {"items", "cursor"} as the chat API answers."""
    got = flotilla.get_json(f"/api/messages?after={cursor}")
    assert isinstance(got, dict) and set(got) >= {"items", "cursor"}, got
    return got


def ids(items):
    return sorted(i.get("id") for i in items if i.get("via") == "flotilla")


def user_texts(items):
    return [i.get("text") for i in items if i.get("via") == "user"]


def send(flotilla, n, text):
    """A user send (round2 Q), logged as a message via user once it is typed into the session."""
    assert flotilla.post_json(f"/api/sessions/{n}/send", {"text": text})[0] == 200
    assert wait_for(lambda: text in user_texts(flotilla.get_json("/api/messages")), 15), text


def test_messages_after_returns_only_new_items(flotilla):
    """L4: after=<cursor> returns only the items added since that cursor; with nothing new, none."""
    flotilla.start_server()
    w, _ = new_session(flotilla)
    send(flotilla, w, "first")
    first = page(flotilla)
    assert user_texts(first["items"]) == ["first"]
    assert page(flotilla, first["cursor"])["items"] == []
    send(flotilla, w, "second")
    second = page(flotilla, first["cursor"])
    assert user_texts(second["items"]) == ["second"]
    assert page(flotilla, second["cursor"])["items"] == []


def test_messages_after_includes_items_whose_reply_state_changed(flotilla):
    """L4: an earlier item whose reply state changed comes back after the cursor with its new state: an ask sent just
    now is open, then turns overdue once FLOTILLA_OVERDUE_SECONDS (here 30 s, 900 s in production) have passed."""
    a, b = flotilla.name(), flotilla.name()
    seed_events(flotilla, [flotilla_message(minutes_ago(0), "m1", a, b, "ask", "which file?")])
    flotilla.start_server(FLOTILLA_OVERDUE_SECONDS=str(OVERDUE))
    first = page(flotilla)
    assert [(i["id"], i["state"]) for i in first["items"] if i.get("via") == "flotilla"] == [("m1", "open")]

    def changed():
        return {i["id"]: i for i in page(flotilla, first["cursor"])["items"] if i.get("via") == "flotilla"}
    wait_for(lambda: changed(), OVERDUE + 10, 0.5)
    got = changed()
    assert (sorted(got), got.get("m1", {}).get("state")) == (["m1"], "overdue"), got


def test_messages_without_after_unchanged(inproc):
    """L4: without after, /api/messages still lists every item as before."""
    seeded_messages(inproc, count=2)
    inproc.start_server()
    got = inproc.get_json("/api/messages")
    assert isinstance(got, list) and ids(got) == ["m1", "m2"]
