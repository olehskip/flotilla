"""D32: Read-only `artifacts` Unix socket op matching GET /api/sessions/{name}/artifacts."""

import json
import os

import pytest
from night_helpers import seed_events
from test_review_artifacts import LIMIT, MOMENT, entries, entry, index, put, session_event
from test_serve_socket_requests import ask, board_answers
from test_starred_session_files import star


def ask_artifacts(flotilla, payload):
    """Send one JSON request on state/flotilla.sock and return the decoded reply dict."""
    return ask(flotilla, json.dumps(payload).encode())


def non_state_events(flotilla):
    """Return all logged events except periodic session_state and startup harness_file snapshots."""
    return [
        event
        for event in flotilla.events()
        if not event["type"].startswith("session_state") and event["type"] != "harness_file"
    ]


def test_socket_artifacts_matches_http_with_specs_docs_decision_log_diagrams_and_starred(
    flotilla, tmp_path
):
    """D32: Socket op returns exact JSON matching HTTP artifacts for specs, decision_log, docs, diagrams, and starred."""
    root = tmp_path / "repo"
    outside = put(tmp_path / "allowed", "outside.txt", b"outside = 1\n", mtime=MOMENT + 3)
    put(root, "specs/a.md", b"# Spec A\n", mtime=MOMENT)
    put(root, "specs/b.md", b"# Spec B\n", mtime=MOMENT + 2)
    put(root, "specs/sub/deep.md", b"# Deep\n", mtime=MOMENT + 10)
    put(root, "decision_log.md", b"## Log\n", mtime=MOMENT + 1)
    put(root, "README.md", b"# Readme\n", mtime=MOMENT)
    put(root, "docs/design.md", b"# Design\n", mtime=MOMENT)
    put(root, "diagrams/flow.mmd", b"flowchart TD\n  A-->B\n", mtime=MOMENT + 4)
    put(root, "diagrams/readme.md", b"# Ignored in diagrams\n", mtime=MOMENT + 5)

    seed_events(flotilla, [session_event("writer", root)])
    flotilla.start_server(FLOTILLA_ARTIFACT_ROOTS=str(outside.parent))

    assert star(flotilla, "path", "docs/design.md", name="writer", session_id="stable-writer")[0] == 200
    assert star(flotilla, "abs", outside, name="writer", session_id="stable-writer")[0] == 200

    before = non_state_events(flotilla)
    http_doc = index(flotilla, "writer")
    reply = ask_artifacts(flotilla, {"op": "artifacts", "name": "writer"})

    assert reply["code"] == 0, reply
    socket_doc = json.loads(reply["message"])
    assert set(socket_doc) == {"specs", "decision_log", "docs", "starred"}
    assert socket_doc == http_doc
    assert entries(socket_doc["specs"]) == [
        entry("specs/b.md", MOMENT + 2),
        entry("specs/a.md", MOMENT),
    ]
    assert entries([socket_doc["decision_log"]]) == [entry("decision_log.md", MOMENT + 1)]
    assert entries(socket_doc["docs"]) == [
        entry("diagrams/flow.mmd", MOMENT + 4),
        entry("README.md", MOMENT),
        entry("docs/design.md", MOMENT),
    ]
    assert [s["value"] for s in socket_doc["starred"]] == [str(outside), "docs/design.md"]
    assert all(s["missing"] is False and isinstance(s["mtime"], str) for s in socket_doc["starred"])
    assert non_state_events(flotilla) == before


def test_socket_artifacts_preserves_missing_starred_and_unreadable_dir_with_stars(
    flotilla, tmp_path
):
    """D32: Preserves missing starred entries (mtime=None, missing=True) and returns empty groups when dir disappears with stars."""
    root = tmp_path / "repo"
    report = put(root, "docs/report.md", b"# Report\n", mtime=MOMENT)
    outside = put(tmp_path / "allowed", "ext.md", b"# External\n", mtime=MOMENT + 1)

    seed_events(flotilla, [session_event("writer", root)])
    flotilla.start_server(FLOTILLA_ARTIFACT_ROOTS=str(outside.parent))

    assert star(flotilla, "path", "docs/report.md", name="writer", session_id="stable-writer")[0] == 200
    assert star(flotilla, "abs", outside, name="writer", session_id="stable-writer")[0] == 200

    # Delete local starred file -> missing: True, mtime: None
    report.unlink()
    before = non_state_events(flotilla)
    reply_missing = ask_artifacts(flotilla, {"op": "artifacts", "name": "writer"})
    assert reply_missing["code"] == 0, reply_missing
    doc_missing = json.loads(reply_missing["message"])
    assert doc_missing == index(flotilla, "writer")
    assert doc_missing["starred"] == [
        {
            "kind": "abs",
            "value": str(outside),
            "mtime": doc_missing["starred"][0]["mtime"],
            "missing": False,
        },
        {
            "kind": "path",
            "value": "docs/report.md",
            "mtime": None,
            "missing": True,
        },
    ]

    # Move entire checkout away -> dir is unreadable, but saved stars exist so discovery returns empty groups
    root.rename(tmp_path / "moved-repo")
    reply_unreadable = ask_artifacts(flotilla, {"op": "artifacts", "name": "writer"})
    assert reply_unreadable["code"] == 0, reply_unreadable
    doc_unreadable = json.loads(reply_unreadable["message"])
    assert doc_unreadable == index(flotilla, "writer")
    assert doc_unreadable["specs"] == []
    assert doc_unreadable["decision_log"] is None
    assert doc_unreadable["docs"] == []
    assert len(doc_unreadable["starred"]) == 2
    assert non_state_events(flotilla) == before


def test_socket_artifacts_excludes_secrets_dotfiles_state_symlinks_binary_and_oversize(
    flotilla, tmp_path
):
    """D32: Enforces identical security exclusions (secrets, dotfiles, state/, symlinks, binary, >512 KiB) and writes zero events."""
    root = tmp_path / "project"
    external = put(tmp_path / "elsewhere", "secret.md", b"OUTSIDE_SECRET", mtime=MOMENT)
    ok_spec = put(root, "specs/ok.md", b"# OK\n", mtime=MOMENT)
    ok_doc = put(root, "docs/ok.md", b"# Doc\n", mtime=MOMENT)

    put(root, ".hidden.md", b"SECRET", mtime=MOMENT + 1)
    put(root, "specs/.dot.md", b"SECRET", mtime=MOMENT + 1)
    put(root, "creds.env", b"TOKEN=123", mtime=MOMENT + 1)
    put(root, "state/private.md", b"SECRET", mtime=MOMENT + 1)
    put(root, "docs/state/nested.md", b"SECRET", mtime=MOMENT + 1)
    put(root, "specs/nul.md", b"bad\x00byte", mtime=MOMENT + 1)
    put(root, "specs/over.md", b"x" * (LIMIT + 1), mtime=MOMENT + 1)
    (root / "specs" / "ext-link.md").symlink_to(external)
    (root / "docs" / "local-link.md").symlink_to(ok_doc)

    seed_events(flotilla, [session_event("writer", root)])
    flotilla.start_server()

    before = non_state_events(flotilla)
    reply = ask_artifacts(flotilla, {"op": "artifacts", "name": "writer"})
    assert reply["code"] == 0, reply
    doc = json.loads(reply["message"])
    assert entries(doc["specs"]) == [entry("specs/ok.md", MOMENT)]
    assert doc["decision_log"] is None
    assert entries(doc["docs"]) == [entry("docs/ok.md", MOMENT)]
    assert doc["starred"] == []
    assert ok_spec.exists()
    assert non_state_events(flotilla) == before


def test_socket_artifacts_refuses_unknown_session(flotilla, tmp_path):
    """D32: Unknown session returns code 2 with 'refused: unknown session <name>' and writes zero events."""
    root = tmp_path / "repo"
    root.mkdir()
    seed_events(flotilla, [session_event("writer", root)])
    flotilla.start_server()

    before = non_state_events(flotilla)
    reply = ask_artifacts(flotilla, {"op": "artifacts", "name": "ghost"})
    assert reply == {"code": 2, "message": "refused: unknown session ghost"}
    assert non_state_events(flotilla) == before
    board_answers(flotilla)


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "artifacts"},
        {"op": "artifacts", "name": None},
        {"op": "artifacts", "name": ""},
        {"op": "artifacts", "name": 42},
        {"op": "artifacts", "name": ["writer"]},
        {"op": "artifacts", "name": {"name": "writer"}},
    ],
    ids=["missing", "none", "empty", "int", "list", "dict"],
)
def test_socket_artifacts_refuses_missing_or_non_string_name(flotilla, payload):
    """D32: Missing or non-string/empty name returns code 2 with 'refused: session name is required'."""
    flotilla.start_server()
    before = non_state_events(flotilla)
    reply = ask_artifacts(flotilla, payload)
    assert reply == {"code": 2, "message": "refused: session name is required"}
    assert non_state_events(flotilla) == before
    board_answers(flotilla)


@pytest.mark.parametrize(
    "session_name",
    ["missing_dir", "none_dir", "relative_dir", "protected_state"],
)
def test_socket_artifacts_refuses_missing_or_forbidden_dir_without_stars(
    flotilla, tmp_path, session_name
):
    """D32: Missing or forbidden session directory with no saved stars returns code 2 'refused: <ArtifactError>' without leaking paths."""
    put(flotilla.state, "secrets/private.md", b"SECRET_PAYLOAD")
    seed_events(
        flotilla,
        [
            session_event("missing_dir", tmp_path / "does-not-exist"),
            session_event("none_dir", None),
            session_event("relative_dir", "relative/path"),
            session_event("protected_state", flotilla.state),
        ],
    )
    flotilla.start_server()

    before = non_state_events(flotilla)
    reply = ask_artifacts(flotilla, {"op": "artifacts", "name": session_name})
    assert reply["code"] == 2, reply
    assert isinstance(reply["message"], str)
    assert reply["message"].startswith("refused: "), reply
    assert len(reply["message"]) > len("refused: "), reply
    assert str(tmp_path) not in reply["message"]
    assert "SECRET_PAYLOAD" not in reply["message"]
    assert non_state_events(flotilla) == before
    board_answers(flotilla)
