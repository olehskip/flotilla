"""The board's JSON API and frontend serving (D5-D11)."""

import json
import subprocess
import sys
import time


from board_fixtures import (ZERO_USAGE, fixture_f, rounded, session_with_subagents_expected, subagent_files,
                            usage_f)
from conftest import REPO, needs_screen, wait_for, quiet, LOGIN_WAIT_SECONDS

from inproc_fixtures import inproc  # noqa: F401

BOARD_USAGE_KEYS = ("busy_s", "model_s", "tools_s", "wall_s", "tokens", "cost_usd")


def new_claude(flotilla, n=None):
    n = n or flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    return n, flotilla.wait_fake(f"flotilla_{n}")


def write_subagents(flotilla, sid, t0):
    for aid, records in subagent_files(t0, sid).items():
        path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))


def wait_json(flotilla, path, expected, timeout=5.0):
    """Poll GET path every 0.2 s for at most timeout s until its rounded JSON equals expected; return the last."""
    last = None

    def ok():
        nonlocal last
        last = rounded(flotilla.get_json(path))
        return last == expected
    wait_for(ok, timeout)
    return last


def json_body(body):
    try:
        return json.loads(body)
    except ValueError:
        return {"not json": body[:300]}


# ---- D5

@needs_screen
def test_usage_endpoint_session_and_subagents(flotilla):
    """D5: GET /api/sessions/<name>/usage gives the main transcript, the subagents in first-record order, and the total."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    sid, t0 = fake["session_id"], fake["loaded_ts"]
    flotilla.fake_append(f"flotilla_{n}", fixture_f(t0, sid))
    write_subagents(flotilla, sid, t0)
    expected = session_with_subagents_expected(t0)
    expected["total"]["cache_hit_rate"] = 0.625
    assert wait_json(flotilla, f"/api/sessions/{n}/usage", expected) == expected


def test_usage_endpoint_unknown_session_404(inproc):
    """D5: an unknown session answers 404 {"detail": "unknown session <name>"}."""
    inproc.start_server()
    status, _, body = inproc.http("/api/sessions/nosuch/usage")
    assert (status, json_body(body)) == (404, {"detail": "unknown session nosuch"})


# ---- D6

def board_usage(total):
    tokens = total["tokens"]
    rate = tokens["cache_read"] / (sum(tokens.values()) - tokens["output"])
    return {**{k: total[k] for k in BOARD_USAGE_KEYS}, "cache_hit_rate": round(rate, 6)}


def wait_board_usage(flotilla, n, expected, timeout=5.0):
    b = flotilla.wait_board(lambda b: rounded(b["sessions"].get(n, {}).get("usage")) == expected, timeout)
    return rounded(b["sessions"].get(n, {}).get("usage"))


@needs_screen
def test_board_usage_follows_transcript_and_subagents(flotilla):
    """D6: the board's sessions.<name>.usage equals D5's total within 5 s of the transcript changing, subagents included."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    sid, t0 = fake["session_id"], fake["loaded_ts"]
    flotilla.wait_session(n, {"status": "idle"})
    quiet(5)
    flotilla.fake_append(f"flotilla_{n}", fixture_f(t0, sid))
    want = board_usage(usage_f(t0))
    assert wait_board_usage(flotilla, n, want) == want
    write_subagents(flotilla, sid, t0)
    want = board_usage(session_with_subagents_expected(t0)["total"])
    assert wait_board_usage(flotilla, n, want) == want


@needs_screen
def test_board_usage_record_split_across_polls(flotilla):
    """D6 (as flotilla-mvp D32): a record whose line is written in two parts, a poll apart, is read whole."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    sid, t0 = fake["session_id"], fake["loaded_ts"]
    records = fixture_f(t0, sid)
    flotilla.fake_append(f"flotilla_{n}", records[:7])
    line = json.dumps(records[7]) + "\n"
    half = len(line) // 2
    path = flotilla.transcript(sid)
    with open(path, "a") as fh:
        fh.write(line[:half])
    quiet(10)
    with open(path, "a") as fh:
        fh.write(line[half:] + json.dumps(records[8]) + "\n")
    want = board_usage(usage_f(t0))
    assert wait_board_usage(flotilla, n, want) == want


# ---- D9

def test_post_cross_origin_403(inproc):
    """D9 (DR5): an Origin with another host or port, or no Origin, answers 403 cross-origin request and starts nothing."""
    inproc.start_server()
    t = inproc.name()
    origins = [f"http://localhost:{inproc.port}", f"http://127.0.0.1:{inproc.port + 1}", "http://evil.example", None]
    got = [inproc.post_json("/api/sessions", {"sessions": [{"name": t}]}, origin=o) for o in origins]
    assert [(st, json_body(b)) for st, _, b in got] == [(403, {"detail": "cross-origin request"})] * 4
    assert inproc.session_news() == []
    assert t not in inproc.board()["sessions"]


# ---- D10

PATHS = ["/", "/assets/app.js", "/sessions/x", "/api/board", "/api/messages", "/api/graph",
         "/api/sessions/x/usage", "/api/nosuch", "/api"]


def is_passwd_hint(body):
    """The flotilla-mvp D22 503 body, plain text (Rulings, D10)."""
    return body.decode(errors="replace").strip() == "set a password with flotilla passwd"


def test_no_password_503_on_every_path(inproc):
    """D10: without state/passwd, every path (frontend, assets, API, POST sessions) answers 503 with the hint."""
    inproc.start_server(password=False)
    got = {p: inproc.http(p) for p in PATHS}
    got["POST /api/sessions"] = inproc.post_json("/api/sessions", {"sessions": [{"name": "x"}]})
    bad = {p: (st, b[:200]) for p, (st, _, b) in got.items() if st != 503 or not is_passwd_hint(b)}
    assert bad == {}


def test_wrong_password_401_on_every_path(inproc):
    """D10: with a password set, a wrong password on every path answers 401 with WWW-Authenticate Basic realm flotilla."""
    inproc.start_server()
    got = {p: inproc.http(p, password="px") for p in PATHS}
    got["POST /api/sessions"] = inproc.post_json("/api/sessions", {"sessions": [{"name": "x"}]}, password="px")
    assert {p: (st, h.get("WWW-Authenticate")) for p, (st, h, _) in got.items()} == \
           {p: (401, 'Basic realm="flotilla"') for p in got}


def test_wrong_password_on_assets_and_api_takes_a_second(inproc):
    """D10: a wrong password takes at least FLOTILLA_LOGIN_WAIT_SECONDS (1 s in production) to answer, on assets and
    API paths too."""
    inproc.start_server()
    for path in ("/assets/app.js", "/api/graph"):
        start = time.monotonic()
        assert inproc.http(path, password="px")[0] == 401
        assert time.monotonic() - start >= LOGIN_WAIT_SECONDS, path


def test_unknown_api_path_404_json(inproc):
    """D10 (+ Rulings): GET /api/nosuch and /api (no slash) are 404 with a JSON {"detail"} body."""
    inproc.start_server()
    for path in ("/api/nosuch", "/api"):
        status, headers, body = inproc.http(path)
        assert (status, headers.get_content_type(), set(json_body(body))) == (404, "application/json", {"detail"}), path


def test_unknown_asset_404(inproc):
    """D10: GET /assets/nosuch.js is 404, not the index page."""
    inproc.start_server()
    status, _, body = inproc.http("/assets/nosuch.js")
    assert status == 404
    assert body.decode(errors="replace") != inproc.index_html


def test_frontend_paths_serve_built_index(inproc):
    """D10: GET / and any other path not under /api/ or /assets/ return the built index.html."""
    inproc.start_server()
    got = {p: inproc.http(p) for p in ("/", "/sessions/w1", "/graph", "/nope")}
    assert {p: (st, h.get_content_type(), b.decode()) for p, (st, h, b) in got.items()} == \
           {p: (200, "text/html", inproc.index_html) for p in got}


def test_assets_served_from_build(inproc):
    """D10/D11: GET /assets/app.js returns the build's file."""
    inproc.start_server()
    status, _, body = inproc.http("/assets/app.js")
    assert (status, body.decode()) == (200, inproc.app_js)


# ---- D11

def serve_without_build(flotilla, **env):
    p = flotilla.popen([sys.executable, "-m", "flotilla", "serve"], env=flotilla.env(**env), cwd=str(REPO),
                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = p.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return None, out, err
    return p.returncode, out, err


def test_serve_fails_without_frontend_build(flotilla):
    """D11: with FLOTILLA_FRONTEND_DIST holding no index.html, flotilla serve says the build is missing and exits 1."""
    empty = flotilla.tmp("nodist")
    empty.mkdir()
    rc, _, err = serve_without_build(flotilla, FLOTILLA_FRONTEND_DIST=str(empty))
    msg = f"frontend build missing: {empty}/index.html; run npm run build in frontend/"
    assert (rc, msg in err.splitlines()) == (1, True), err[-1000:]


def test_serve_fails_with_dist_holding_assets_but_no_index(flotilla):
    """D11: FLOTILLA_FRONTEND_DIST pointing at an empty temp folder (only assets/, no index.html) makes serve exit 1 naming that folder."""
    dist = flotilla.tmp("emptydist")
    (dist / "assets").mkdir(parents=True)
    rc, _, err = serve_without_build(flotilla, FLOTILLA_FRONTEND_DIST=str(dist))
    msg = f"frontend build missing: {dist}/index.html; run npm run build in frontend/"
    assert (rc, msg in err.splitlines()) == (1, True), err[-1000:]
