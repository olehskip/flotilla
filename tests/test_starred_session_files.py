"""Authenticated API, replay and Chromium coverage for session file stars."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from ctl_fixtures import post
from night_helpers import seed_events
from support.frontend_harness import needs_browser, run_browser, session_event
from test_review_artifacts import LIMIT, MOMENT, artifact, index, put

from flotilla import log

REPORT = "docs/report.md"
SESSION = "w1"
ID = "stable-w1"


@pytest.fixture
def project(tmp_path):
    """Provide one session checkout and one separately authorized root."""
    checkout = tmp_path / "project"
    report = put(checkout, REPORT, b"# Session report\n\nSave this synthetic report.\n")
    code = put(checkout, "src/sample.py", b"first = 1\nsecond = 2\nthird = 3\n")
    outside = put(tmp_path / "allowed", "outside.txt", b"outside = 1\n")
    return checkout, report, code, outside


@pytest.fixture
def serve(flotilla, project):
    """Start an authenticated isolated server with the session and expanded text root."""
    checkout, _, _, outside = project
    seed_events(flotilla, [session_event(SESSION, checkout)])
    flotilla.start_server(FLOTILLA_ARTIFACT_ROOTS=os.pathsep.join(map(str, (outside.parent, flotilla.state.parent))))
    return flotilla


def star(serve, kind, value, starred=True, *, name=SESSION, session_id=ID):
    """Set one desired state through the same-origin authenticated route."""
    payload = {"kind": kind, "value": str(value), "starred": starred}
    if session_id is not None:
        payload["expected_session_id"] = session_id
    status, headers, raw = serve.request(
        "POST",
        f"/api/sessions/{name}/artifacts/star",
        payload,
        headers={"Origin": serve.origin, "Content-Type": "application/json"},
    )
    if status == 200:
        assert headers["Cache-Control"] == "private, no-store"
    return status, json.loads(raw)


def expected(serve, kind, value, *, name=SESSION):
    """Build a starred entry using the trusted existing read route for mtime."""
    status, _, raw = artifact(serve, name=name, **{kind: str(value)})
    assert status == 200, raw
    return {
        "kind": kind,
        "value": str(value),
        "mtime": json.loads(raw)["mtime"],
        "missing": False,
    }


def star_events(serve):
    """Read only successful state transitions from the server's event stream."""
    return [{key: value for key, value in event.items() if key != "ts"} for event in serve.events() if event["type"] == "session_file_star"]


def change(kind, value, starred=True):
    """Return one expected event without its automatically assigned timestamp."""
    return {
        "type": "session_file_star",
        "session": ID,
        "kind": kind,
        "value": str(value),
        "starred": starred,
    }


def test_starred_index_order_follows_mutations_and_retries(serve, project):
    """D1: Return newest mutation first, stable across mtime changes and retry."""
    _, report, _, outside = project
    initial = index(serve, SESSION)
    assert initial.get("starred") == []
    local = expected(serve, "path", REPORT)
    external = expected(serve, "abs", outside)
    assert star(serve, "path", REPORT) == (200, {"starred": [local]})
    assert star(serve, "abs", outside) == (200, {"starred": [external, local]})
    saved = index(serve, SESSION)
    assert saved == {**initial, "starred": [external, local]}

    os.utime(report, (MOMENT + 40, MOMENT + 40))
    local = expected(serve, "path", REPORT)
    assert index(serve, SESSION)["starred"] == [external, local]
    assert star(serve, "path", REPORT) == (200, {"starred": [external, local]})
    assert star_events(serve) == [change("path", REPORT), change("abs", outside)]
    assert star(serve, "path", REPORT, False) == (200, {"starred": [external]})
    assert star(serve, "path", REPORT) == (200, {"starred": [local, external]})
    assert star_events(serve) == [
        change("path", REPORT),
        change("abs", outside),
        change("path", REPORT, False),
        change("path", REPORT),
    ]


def test_starred_aliases_use_the_canonical_artifact_identity(serve, project):
    """D2: Deduplicate a relative Markdown path, absolute spelling and safe symlink."""
    _, report, code, outside = project
    alias = outside.with_name("report-alias.md")
    alias.symlink_to(report)
    canonical = expected(serve, "path", REPORT)
    assert star(serve, "abs", report) == (200, {"starred": [canonical]})
    assert star(serve, "path", REPORT) == (200, {"starred": [canonical]})
    assert star(serve, "abs", alias) == (200, {"starred": [canonical]})
    assert star(serve, "abs", code) == (
        200,
        {"starred": [expected(serve, "abs", code), canonical]},
    )
    assert star_events(serve) == [change("path", REPORT), change("abs", code)]


def test_starred_authorization_matches_the_artifact_reader(serve, project, tmp_path):
    """D3: Reject the same unauthorized locators without logging a mutation."""
    checkout, _, _, outside = project
    private = b"PRIVATE_FILE_SENTINEL"
    secret = put(checkout, "auth.env", private)
    protected = put(serve.state, "protected.txt", private)
    alias = outside.with_name("review.txt")
    alias.symlink_to(secret)
    hardlink = outside.with_name("linked.txt")
    hardlink.hardlink_to(secret)
    cases = [
        ("abs", put(tmp_path / "unapproved", "data.txt", private), 403),
        ("abs", secret, 403),
        ("abs", protected, 403),
        ("abs", put(checkout, ".internal/hidden.md", private), 403),
        ("abs", alias, 403),
        ("abs", hardlink, 403),
        ("abs", put(checkout, "binary.txt", b"\x00\x80"), 400),
        ("abs", put(checkout, "large.txt", b"x" * (LIMIT + 1)), 400),
        ("abs", outside.with_name("missing.txt"), 404),
        ("path", "../escape.md", 403),
    ]
    for kind, file, denied in cases:
        read_status, _, read_raw = artifact(serve, name=SESSION, **{kind: str(file)})
        assert read_status == denied, (kind, file, read_raw)
    for kind, file, denied in cases:
        status, response = star(serve, kind, file)
        assert status == denied, (kind, file, response)
        assert isinstance(response["detail"], str) and response["detail"]
        assert private.decode() not in response["detail"]

    assert star(serve, "path", REPORT, name="unknown", session_id=None)[0] == 404
    assert star(serve, "unexpected", REPORT)[0] == 422
    assert star(serve, "path", REPORT, "true")[0] == 422
    status, _, _ = serve.request(
        "POST",
        f"/api/sessions/{SESSION}/artifacts/star",
        {"kind": "path", "value": REPORT, "starred": True},
        headers={"Origin": serve.origin, "Content-Type": "application/json"},
        auth=False,
    )
    assert status == 401
    assert star_events(serve) == []
    assert index(serve, SESSION)["starred"] == []


def test_starred_files_survive_disappearance_and_unstar_without_read(serve, project):
    """D4: Keep missing entries removable after unsafe replacement and checkout removal."""
    checkout, report, _, outside = project
    canonical = expected(serve, "path", REPORT)
    external = expected(serve, "abs", outside)
    assert star(serve, "abs", report) == (200, {"starred": [canonical]})
    assert star(serve, "abs", outside) == (200, {"starred": [external, canonical]})
    report.unlink()
    secret = put(checkout, "recovery.env", b"NO_METADATA_FROM_SECRET")
    report.symlink_to(secret)
    missing = {**canonical, "mtime": None, "missing": True}
    assert index(serve, SESSION)["starred"] == [external, missing]
    checkout.rename(checkout.with_name("moved-project"))
    assert index(serve, SESSION) == {
        "specs": [],
        "decision_log": None,
        "docs": [],
        "starred": [external, missing],
    }
    assert artifact(serve, name=SESSION, path=REPORT)[0] == 404
    assert star(serve, "path", REPORT, False) == (200, {"starred": [external]})
    assert star(serve, "path", REPORT, False) == (200, {"starred": [external]})
    assert star_events(serve)[-1] == change("path", REPORT, False)
    assert len(star_events(serve)) == 3


def test_starred_concurrent_changes_rename_and_restart(serve, project):
    """D5: Persist concurrent mutations, keep stars on rename and drop them on forget."""
    _, _, code, outside = project
    local = expected(serve, "path", REPORT)
    source = expected(serve, "abs", code)
    barrier = Barrier(2, timeout=5)

    def set_after_barrier(kind, value):
        """Begin a mutation together with the other worker."""
        barrier.wait()
        return star(serve, kind, value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(set_after_barrier, "path", REPORT)
        second = pool.submit(set_after_barrier, "abs", code)
        assert first.result()[0] == second.result()[0] == 200
    entries = index(serve, SESSION)["starred"]
    assert entries in ([local, source], [source, local])
    assert len(star_events(serve)) == 2

    assert post(serve, "/api/sessions/w1/rename", {"name": "renamed"})[0] == 200
    assert index(serve, "renamed")["starred"] == entries
    serve.stop_server()
    serve.start_server(password=False, FLOTILLA_ARTIFACT_ROOTS=str(outside.parent))
    assert index(serve, "renamed")["starred"] == entries
    assert star(serve, "path", REPORT, name="renamed", session_id="replacement")[0] == 409
    assert len(star_events(serve)) == 2
    assert post(serve, "/api/sessions/renamed/forget")[0] == 200
    assert ID not in log.fold(serve.events())["session_file_stars"]


def test_starred_replay_orders_same_timestamp_events_and_ignores_forgotten_session(flotilla, project):
    """D5: Replay log sequence for equal timestamps, then isolate a replacement of w1."""
    checkout, _, _, outside = project
    original = session_event(SESSION, checkout)
    other = {**session_event("other", checkout), "ts": original["ts"]}
    second_timestamp = original["ts"]
    local = change("path", REPORT)
    external = change("abs", outside)
    all_events = [
        original,
        other,
        {**local, "ts": second_timestamp},
        {**external, "ts": second_timestamp},
        {**local, "session": other["id"], "ts": second_timestamp},
        {"type": "session_forget", "name": "other", "ts": second_timestamp},
        {**other, "id": "replacement"},
    ]
    seed_events(flotilla, all_events)
    flotilla.start_server(FLOTILLA_ARTIFACT_ROOTS=str(outside.parent))
    assert index(flotilla, SESSION).get("starred") == [
        expected(flotilla, "abs", outside),
        expected(flotilla, "path", REPORT),
    ]
    assert index(flotilla, "other")["starred"] == []
    assert other["id"] not in log.fold(flotilla.events())["session_file_stars"]
    assert star(flotilla, "path", REPORT, name="other", session_id=other["id"])[0] == 409
    assert index(flotilla, "other")["starred"] == []


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@needs_browser
def test_starred_files_in_specs_on_desktop_and_phone(serve, project, tmp_path):
    """D6–D7: Open, star, revisit and remove chat artifacts from two browser layouts."""
    checkout, report, _, outside = project
    run_browser("starred-session-files", tmp_path / "vite", serve.origin, checkout, report, outside)
