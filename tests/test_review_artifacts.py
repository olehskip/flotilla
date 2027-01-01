"""Public HTTP contracts for session review artifacts and comment sends."""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from urllib.parse import urlencode

from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, post, start
from mcp_fixtures import stable_id
from night_helpers import seed_events
from sdk_fixtures import sdk_new
from support.frontend_harness import session_event
from test_message_drafts import put_draft

MOMENT = 1_767_225_600
LIMIT = 524_288


def boot(flotilla, directory, *extra):
    """Start an authenticated scratch serve with an ordinary stopped session."""
    seed_events(flotilla, [session_event("writer", directory), *extra])
    flotilla.start_server()


def put(root, path, content=b"# Review\n", *, mtime=MOMENT):
    """Write a file fixture with an exact modification time."""
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    os.utime(target, (mtime, mtime))
    return target


def artifact(flotilla, *, name="writer", **locator):
    """Read one review artifact through the public HTTP route."""
    query = urlencode(locator, doseq=True)
    return flotilla.http(f"/api/sessions/{name}/artifact?{query}")


def assert_error(response, status, *, private=()):
    """Check that errors reveal no file or absolute pathname."""
    code, _, data = response
    assert code == status, data
    detail = json.loads(data)["detail"]
    assert isinstance(detail, str) and detail
    for secret in private:
        assert str(secret) not in detail


def index(flotilla, name="writer"):
    """Fetch the private artifact index."""
    status, headers, raw = flotilla.http(f"/api/sessions/{name}/artifacts")
    assert status == 200, raw
    assert headers["Cache-Control"] == "private, no-store"
    return json.loads(raw)


def entry(path, mtime=MOMENT):
    """Give the exact expected artifact path and a normalized expected mtime."""
    return path, datetime.fromtimestamp(mtime, UTC)


def entries(rows):
    """Read the public UTC timestamps without assuming a zero-offset spelling."""
    assert all(set(row) == {"path", "mtime"} for row in rows), rows
    parsed = [(row["path"], datetime.fromisoformat(row["mtime"])) for row in rows]
    assert all(time.tzinfo is not None and time.utcoffset().total_seconds() == 0 for _, time in parsed)
    return parsed


def test_artifact_index_sorted_grouped_and_shallow(flotilla, tmp_path):
    """D1/D4: Return stable shallow groups for stopped and screen sessions without writes."""
    root = tmp_path / "repo"
    sub = root / "notes"
    put(root, "specs/a.md")
    put(root, "specs/b.md", mtime=MOMENT + 1)
    put(root, "decision_log.md")
    put(root, "README.md")
    put(root, "docs/design.md")
    put(root, "notes/deeper/review.md")
    put(root, "specs/hidden.txt")
    boot(flotilla, root, session_event("screen", sub, kind="screen"))
    assert wait_for(
        lambda: {"writer", "screen"} <= {e["name"] for e in events_of(flotilla, "session_state")},
        timeout=10,
    )
    before = [event for event in flotilla.events() if not event["type"].startswith("session_state")]

    document = index(flotilla)
    assert set(document) == {"specs", "decision_log", "docs", "starred"}
    assert document["starred"] == []
    assert entries(document["specs"]) == [
        entry("specs/b.md", MOMENT + 1),
        entry("specs/a.md"),
    ]
    assert entries([document["decision_log"]]) == [entry("decision_log.md")]
    assert entries(document["docs"]) == [entry("README.md"), entry("docs/design.md")]
    assert index(flotilla, "screen") == {"specs": [], "decision_log": None, "docs": [], "starred": []}
    assert artifact(flotilla, path="notes/deeper/review.md")[0] == 200
    assert artifact(flotilla, name="screen", path="deeper/review.md")[0] == 200
    assert_error(artifact(flotilla, name="screen", path="../README.md"), 403, private=[root])
    assert [event for event in flotilla.events() if not event["type"].startswith("session_state")] == before


def test_worktree_index_includes_ignored_local_specs(flotilla, tmp_path):
    """D1: A Git worktree exposes ignored local specs relative to its recorded root."""
    repo, worktree = tmp_path / "repo", tmp_path / "worktree"

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
        )

    repo.mkdir()
    git("init", "--quiet")
    put(repo, ".gitignore", b"specs/\n")
    git("add", ".gitignore")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "Fixture",
    )
    git("worktree", "add", "--detach", str(worktree))
    put(worktree, "specs/local.md")
    boot(flotilla, worktree)
    assert entries(index(flotilla)["specs"]) == [entry("specs/local.md")]
    assert_error(artifact(flotilla, abs=str(repo / "README.md")), 403, private=[repo])


def test_missing_session_roots_and_flotilla_state_are_not_browsable(flotilla, tmp_path):
    """D1/D4: Missing and invalid roots fail, while direct state roots are forbidden."""
    boot(
        flotilla,
        tmp_path / "missing",
        session_event("relative", "relative/path"),
        session_event("empty", ""),
        session_event("none", None),
        session_event("protected", flotilla.state),
        session_event("protected-subdir", flotilla.state / "secrets"),
    )
    put(flotilla.state, "secrets/private.md", b"SECRET_ARTIFACT")
    for session, status in (
        ("writer", 404),
        ("unknown", 404),
        ("relative", 404),
        ("empty", 404),
        ("none", 404),
        ("protected", 403),
        ("protected-subdir", 403),
    ):
        assert_error(
            flotilla.http(f"/api/sessions/{session}/artifacts"),
            status,
            private=[tmp_path, "SECRET_ARTIFACT"],
        )
        assert_error(
            artifact(flotilla, name=session, path="private.md"),
            status,
            private=[tmp_path, "SECRET_ARTIFACT"],
        )


def test_artifact_metadata_content_and_absolute_identity(flotilla, tmp_path):
    """D2/D3: Return exact text, byte hash, canonical relative path, mtime and no-store."""
    root = tmp_path / "docs-root"
    relative = "specs/review note #2.md"
    content = "# Pi π\r\n\r\nRead this.\r\n".encode()
    file = put(root, relative, content)
    boot(flotilla, root)
    status, headers, data = artifact(flotilla, path=relative)
    assert status == 200, data
    assert headers["Cache-Control"] == "private, no-store"
    payload = json.loads(data)
    assert set(payload) == {"path", "mtime", "hash", "content"}
    assert payload["path"] == relative
    assert datetime.fromisoformat(payload["mtime"]) == entry(relative)[1]
    assert payload["hash"] == hashlib.sha256(content).hexdigest()
    assert payload["content"] == content.decode()
    assert json.loads(artifact(flotilla, abs=str(file))[2]) == payload
    modified = content.replace(b"Read", b"Edit")
    put(root, relative, modified)
    next_payload = json.loads(artifact(flotilla, path=relative)[2])
    assert next_payload == {
        **payload,
        "content": modified.decode(),
        "hash": hashlib.sha256(modified).hexdigest(),
    }


def test_invalid_locators_and_directory_access(flotilla, tmp_path):
    """D3: Reject malformed query values, outside roots, hidden paths and nonfiles."""
    root = tmp_path / "writer"
    file = put(root, "specs/a.md")
    outside = put(tmp_path / "writer-other", "outside.md", b"SECRET_ARTIFACT")
    put(root, ".hidden/internal.md", b"SECRET_ARTIFACT")
    put(root, "docs/state/nested.md", b"SECRET_ARTIFACT")
    put(root, "env.env", b"SECRET_ARTIFACT")
    put(root, "plain.txt")
    (root / "specs" / "directory.md").mkdir()
    os.mkfifo(root / "specs" / "pipe.md")
    boot(flotilla, root)
    for endpoint in ("artifacts", "artifact?path=specs/a.md"):
        assert flotilla.http(f"/api/sessions/writer/{endpoint}", auth=False)[0] == 401
    for invalid in (
        {},
        {"path": "specs/a.md", "abs": str(file)},
        {"path": ["specs/a.md", "specs/a.md"]},
        {"abs": [str(file), str(file)]},
        {"abs": "specs/a.md"},
        {"path": str(file)},
        {"path": ""},
        {"path": "./specs/a.md"},
        {"path": "specs/./a.md"},
        {"path": "specs//a.md"},
        {"path": "specs/a.md/"},
        {"path": "specs\\a.md"},
        {"path": "specs/\x00.md"},
        {"path": "specs/a\n.md"},
        {"path": "plain.txt"},
    ):
        assert_error(artifact(flotilla, **invalid), 400, private=[root])
    for forbidden in (
        {"abs": str(outside)},
        {"path": "specs/../specs/a.md"},
        {"path": ".hidden/internal.md"},
        {"path": "docs/state/nested.md"},
        {"path": "env.env"},
        {"path": "specs/directory.md"},
        {"path": "specs/pipe.md"},
    ):
        assert_error(artifact(flotilla, **forbidden), 403, private=[tmp_path, "SECRET_ARTIFACT"])
    assert_error(artifact(flotilla, path="specs/missing.md"), 404, private=[root])
    assert entries(index(flotilla)["specs"]) == [entry("specs/a.md")]


def test_artifact_read_bounds_utf8_and_fresh_path_validation(flotilla, tmp_path):
    """D3/D4: Read no more than 512 KiB, skip bad candidates, and revalidate after discovery."""
    root = tmp_path / "project"
    external = put(tmp_path / "elsewhere", "a.md", b"OUTSIDE_ARTIFACT")
    leaf = put(root, "docs/a.md", b"SAFE_ARTIFACT")
    put(root, "specs/edge.md", "π".encode() * (LIMIT // 2))
    put(root, "specs/over.md", b"a" * (LIMIT + 1))
    put(root, "specs/bad.md", b"bad\xff")
    put(root, "specs/nul.md", b"bad\0")
    put(root, ".hidden.md", b"OUTSIDE_ARTIFACT")
    (root / "docs" / "out.md").symlink_to(external)
    (root / "docs" / "local.md").symlink_to(leaf)
    boot(flotilla, root)
    initial = index(flotilla)
    assert entries(initial["specs"]) == [entry("specs/edge.md")]
    assert entries(initial["docs"]) == [entry("docs/a.md")]
    status, _, data = artifact(flotilla, path="specs/edge.md")
    assert status == 200, data[:150]
    assert len(json.loads(data)["content"].encode()) == LIMIT
    for name in ("over.md", "bad.md", "nul.md"):
        assert_error(artifact(flotilla, path=f"specs/{name}"), 400, private=[root])
    for path in ("docs/local.md", "docs/out.md"):
        assert_error(artifact(flotilla, path=path), 403, private=[root, "OUTSIDE_ARTIFACT"])
    leaf.unlink()
    leaf.symlink_to(external)
    assert_error(artifact(flotilla, path="docs/a.md"), 403, private=[root, "OUTSIDE_ARTIFACT"])
    leaf.unlink()
    leaf.parent.rename(root / "saved-docs")
    leaf.parent.symlink_to(external.parent, target_is_directory=True)
    assert_error(artifact(flotilla, path="docs/a.md"), 403, private=[root, "OUTSIDE_ARTIFACT"])
    assert artifact(flotilla, abs=str(external))[0] == 403
    assert index(flotilla)["docs"] == []


@needs_screen
def test_review_send_preserves_independent_chat_draft(ctl):
    """D10: A bound review send preserves a composer draft; ordinary sends clear it."""
    start(ctl)
    name, _ = sdk_new(ctl, name="writer")
    route = f"/api/sessions/{name}/send"
    ident = stable_id(ctl, name)
    assert put_draft(ctl, name, "unsent chat") == (200, {"draft": "unsent chat"})
    status, receipt = post(
        ctl,
        route,
        {
            "text": "Review comments for specs/a.md",
            "preserve_draft": True,
            "expected_session_id": ident,
        },
    )
    assert status == 200 and receipt["state"] == "queued" and receipt["id"], (
        status,
        receipt,
    )
    assert ctl.board()["sessions"][name]["draft"] == "unsent chat"
    assert post(ctl, route, {"text": "Normal send", "preserve_draft": False})[0] == 200
    assert ctl.board()["sessions"][name]["draft"] == ""
    assert put_draft(ctl, name, "second draft")[0] == 200
    assert post(ctl, route, {"text": "Normal implicit send"})[0] == 200
    assert ctl.board()["sessions"][name]["draft"] == ""


@needs_screen
def test_review_send_rejects_malformed_and_replaced_session_identity(ctl):
    """D10: Reject a malformed review send and an old ID after a session name is reused."""
    original = session_event("writer", ctl.home)
    seed_events(
        ctl,
        [original, {"ts": original["ts"], "type": "session_forget", "name": "writer"}],
    )
    start(ctl)
    name, _ = sdk_new(ctl, name="writer")
    route = f"/api/sessions/{name}/send"
    ident = original["id"]
    assert stable_id(ctl, name) != ident
    assert put_draft(ctl, name, "replacement draft")[0] == 200
    before = events_of(ctl, "user_send")
    assert (
        post(
            ctl,
            route,
            {
                "text": "old review",
                "preserve_draft": True,
                "expected_session_id": ident,
            },
        )[0]
        == 409
    )
    assert post(ctl, route, {"text": "invalid", "preserve_draft": "true"})[0] == 422
    assert post(ctl, route, {"text": "invalid", "expected_session_id": 123})[0] == 422
    assert events_of(ctl, "user_send") == before
    assert ctl.board()["sessions"][name]["draft"] == "replacement draft"
