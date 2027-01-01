"""specs/page-crash.md C4, C5: POST /api/client-errors appends to state/client-errors.log; flotilla client-errors
prints its newest lines."""

import json
import stat
from datetime import UTC, datetime

import pytest
from inproc_fixtures import inproc  # noqa: F401


@pytest.fixture
def flotilla(inproc):
    return inproc

ENDPOINT = "/api/client-errors"

FULL = {
    "message": "questions.map is not a function",
    "stack": "TypeError: questions.map is not a function\n    at QuestionForm (QuestionForm.tsx:40:21)",
    "component_stack": "\n    at QuestionForm\n    at ChatBlock\n    at ChatTab",
    "url": "http://127.0.0.1:8005/sessions/photo-registry-divide",
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0",
    "item": {"kind": "tool", "tool": "AskUserQuestion", "id": "toolu_x", "questions": "[{\"question\": \"q?\"}]"},
    "client_ts": "2026-11-19T10:00:00.000Z",
}

FIELDS = {"ts", "client_ts", "message", "stack", "component_stack", "url", "user_agent", "item"}


def log_path(flotilla):
    return flotilla.state / "client-errors.log"


def log_lines(flotilla):
    p = log_path(flotilla)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def as_moment(ts):
    """A serve timestamp as an aware datetime: an ISO string (with Z or an offset) or epoch seconds."""
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, UTC)
    moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def report(flotilla, body, **kw):
    status, _, raw = flotilla.post_json(ENDPOINT, body, **kw)
    return status, raw


# ---- C4: the endpoint and the log file

def test_post_answers_ok_and_appends_one_line_with_every_field(flotilla):
    """C4: a POST answers {"ok": true} and appends one JSON line with the sent fields as sent, plus ts (serve time)."""
    flotilla.start_server()
    before = datetime.now(UTC)
    status, raw = report(flotilla, FULL)
    after = datetime.now(UTC)
    assert status == 200, raw[:300]
    assert json.loads(raw) == {"ok": True}
    lines = log_lines(flotilla)
    assert len(lines) == 1, lines
    line = lines[0]
    assert set(line) == FIELDS, sorted(line)
    assert {k: line[k] for k in FIELDS - {"ts"}} == FULL
    moment = as_moment(line["ts"])
    assert before.replace(microsecond=0) <= moment.replace(microsecond=0) <= after, (line["ts"], before, after)


def test_each_post_is_its_own_line_in_order(flotilla):
    """C4: one JSON line per error: three POSTs give three lines, in the order sent."""
    flotilla.start_server()
    for i in range(3):
        status, raw = report(flotilla, {**FULL, "message": f"boom {i}"})
        assert status == 200, raw[:300]
    assert [line["message"] for line in log_lines(flotilla)] == ["boom 0", "boom 1", "boom 2"]


def test_log_file_is_mode_600(flotilla):
    """C4: state/client-errors.log is mode 600."""
    flotilla.start_server()
    assert report(flotilla, FULL)[0] == 200
    assert stat.S_IMODE(log_path(flotilla).stat().st_mode) == 0o600


def test_errors_never_go_into_the_event_log(flotilla):
    """C4: a client error is written to client-errors.log, never into the event log."""
    flotilla.start_server()
    token = "client-error-token-7f3a91"
    assert report(flotilla, {**FULL, "message": token, "stack": token})[0] == 200
    assert [line["message"] for line in log_lines(flotilla)] == [token]
    assert token not in flotilla.export()


def test_needs_basic_auth(flotilla):
    """C4 / Interface: the endpoint is behind the board's basic auth: no or wrong credentials give 401 and no line."""
    flotilla.start_server()
    headers = {"Content-Type": "application/json", "Origin": flotilla.origin}
    assert flotilla.request("POST", ENDPOINT, FULL, headers, auth=False)[0] == 401
    assert flotilla.request("POST", ENDPOINT, FULL, headers, password="wrong")[0] == 401
    assert log_lines(flotilla) == []


def test_body_over_64_kb_is_refused_with_413(flotilla):
    """C4: a request over 64 KB is refused with 413 and writes nothing."""
    flotilla.start_server()
    status, raw = report(flotilla, {**FULL, "stack": "x" * 70_000})
    assert status == 413, raw[:300]
    assert log_lines(flotilla) == []


def test_body_just_under_64_kb_is_taken(flotilla):
    """C4: a request under 64 KB (about 60 KB) is taken whole."""
    flotilla.start_server()
    stack = "s" * 60_000
    status, raw = report(flotilla, {**FULL, "stack": stack})
    assert status == 200, raw[:300]
    lines = log_lines(flotilla)
    assert len(lines) == 1 and lines[0]["stack"] == stack


def test_log_rotates_at_5_mb(flotilla):
    """C4: the log is rotated at 5 MB like access.log: after about 6 MB of errors the current file is at most 5 MB,
    an older file client-errors.log.<n> exists, and no line is lost."""
    flotilla.start_server()
    count = 100
    for i in range(count):
        status, raw = report(flotilla, {**FULL, "message": f"big {i}", "stack": f"{i:03d}" + "z" * 60_000})
        assert status == 200, (i, raw[:300])
    current = log_path(flotilla)
    assert current.stat().st_size <= 5 * 1024 * 1024, current.stat().st_size
    rotated = sorted(p for p in flotilla.state.glob("client-errors.log.*"))
    assert rotated, sorted(p.name for p in flotilla.state.iterdir())
    for p in rotated:
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, p
    messages = set()
    for p in [current, *rotated]:
        messages |= {json.loads(line)["message"] for line in p.read_text().splitlines() if line.strip()}
    assert messages == {f"big {i}" for i in range(count)}
    newest = log_lines(flotilla)
    assert newest[-1]["message"] == f"big {count - 1}"


# ---- C5: flotilla client-errors

def write_log(flotilla, entries):
    """Write state/client-errors.log with these entries (dicts of the log's fields), oldest first."""
    flotilla.state.mkdir(mode=0o700, exist_ok=True)
    p = log_path(flotilla)
    p.write_text("".join(json.dumps(e) + "\n" for e in entries))
    p.chmod(0o600)


def entry(ts, message):
    return {"ts": ts, "client_ts": ts, "message": message, "stack": f"Error: {message}\n    at X (x.tsx:1:1)",
            "component_stack": None, "url": "http://127.0.0.1/sessions/a", "user_agent": "UA", "item": None}


ENTRIES = [entry("2026-11-19T10:00:00.000Z", "err-alpha"),
           entry("2026-11-19T11:00:00.000Z", "err-bravo"),
           entry("2026-11-19T12:00:00.000Z", "err-charlie"),
           entry("2026-11-19T13:00:00.000Z", "err-delta")]


def shown(output):
    return {e["message"] for e in ENTRIES if e["message"] in output}


def run_cli(flotilla, *args):
    r = flotilla.cli("client-errors", *args)
    assert r.returncode == 0, (r.returncode, r.stdout[-500:], r.stderr[-500:])
    return r.stdout


def test_cli_prints_the_logged_errors(flotilla):
    """C5: flotilla client-errors prints the log's lines (all four of a short log)."""
    write_log(flotilla, ENTRIES)
    flotilla.start_server()
    out = run_cli(flotilla)
    assert shown(out) == {"err-alpha", "err-bravo", "err-charlie", "err-delta"}, out


def test_cli_limit_prints_the_newest_n(flotilla):
    """C5: --limit 2 prints the two newest lines only."""
    write_log(flotilla, ENTRIES)
    flotilla.start_server()
    out = run_cli(flotilla, "--limit", "2")
    assert shown(out) == {"err-charlie", "err-delta"}, out


def test_cli_since_prints_lines_from_that_time(flotilla):
    """C5: --since TS prints only the lines logged after TS."""
    write_log(flotilla, ENTRIES)
    flotilla.start_server()
    out = run_cli(flotilla, "--since", "2026-11-19T11:30:00.000Z")
    assert shown(out) == {"err-charlie", "err-delta"}, out


def test_cli_prints_errors_posted_to_the_endpoint(flotilla):
    """C4, C5: an error POSTed by the page is what flotilla client-errors then prints."""
    flotilla.start_server()
    assert report(flotilla, {**FULL, "message": "err-from-page-5d1c"})[0] == 200
    out = run_cli(flotilla)
    assert "err-from-page-5d1c" in out, out
