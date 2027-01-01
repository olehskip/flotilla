"""Public HTTP coverage for standalone Mermaid artifacts."""

import json
import os

from night_helpers import minutes_ago
from test_review_artifacts import (
    LIMIT,
    MOMENT,
    artifact,
    assert_error,
    entries,
    entry,
    index,
    put,
)
from test_starred_session_files import star
from test_text_artifacts import boot, read

DIAGRAM = b"flowchart TD\r\n  A --> B\r\n"


def test_mermaid_index_uses_existing_groups_and_shallow_roots(flotilla, tmp_path):
    """D1: Discover Mermaid in the four shallow roots and preserve Markdown grouping."""
    root = tmp_path / "repo"
    for path in (
        "overview.mmd",
        "specs/plan.mermaid",
        "docs/flow.mmd",
        "docs/nested/deep.mmd",
        "diagrams/notes.md",
        ".private.mmd",
    ):
        put(root, path, DIAGRAM)
    put(root, "diagrams/network.mermaid", DIAGRAM, mtime=MOMENT + 1)
    put(root, "README.md")
    put(root, "decision_log.md")
    boot(flotilla, root)

    payload = index(flotilla)
    assert entries(payload["specs"]) == [entry("specs/plan.mermaid")]
    assert entries([payload["decision_log"]]) == [entry("decision_log.md")]
    assert entries(payload["docs"]) == [
        entry("diagrams/network.mermaid", MOMENT + 1),
        entry("README.md"),
        entry("docs/flow.mmd"),
        entry("overview.mmd"),
    ]
    assert artifact(flotilla, path="docs/nested/deep.mmd")[0] == 200


def test_mermaid_reads_preserve_bytes_and_canonical_star_identity(flotilla, tmp_path):
    """D2: Expose the same local diagram identity by both locators and keep external text."""
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    local = put(root, "docs/flow.mmd", DIAGRAM)
    external = put(outside, "map.mermaid", DIAGRAM)
    boot(flotilla, root, FLOTILLA_ARTIFACT_ROOTS=str(outside))

    status, headers, raw = artifact(flotilla, path="docs/flow.mmd")
    assert status == 200, raw
    assert headers["Cache-Control"] == "private, no-store"
    local_payload = read(flotilla, local, DIAGRAM, path="docs/flow.mmd")
    assert json.loads(raw) == local_payload
    read(flotilla, external, DIAGRAM)

    for kind, value in (("abs", local), ("path", "docs/flow.mmd")):
        status, result = star(
            flotilla, kind, value, name="writer", session_id="stable-writer"
        )
        assert status == 200, result
        assert result["starred"] == [
            {
                "kind": "path",
                "value": "docs/flow.mmd",
                "mtime": local_payload["mtime"],
                "missing": False,
            }
        ]
    assert index(flotilla)["starred"] == result["starred"]


def test_legacy_mermaid_star_can_be_read_and_removed_by_canonical_path(flotilla, tmp_path):
    """D2: Expose a pre-upgrade absolute star once and let a relative unstar clear it."""
    root = tmp_path / "repo"
    relative = "docs/flow.mmd"
    local = put(root, relative, DIAGRAM)
    boot(
        flotilla,
        root,
        {
            "ts": minutes_ago(4),
            "type": "session_file_star",
            "session": "stable-writer",
            "kind": "abs",
            "value": str(local),
            "starred": True,
        },
    )

    artifact_payload = read(flotilla, local, DIAGRAM, path=relative)
    canonical = {
        "kind": "path",
        "value": relative,
        "mtime": artifact_payload["mtime"],
        "missing": False,
    }
    assert index(flotilla)["starred"] == [canonical]
    assert star(flotilla, "path", relative, name="writer", session_id="stable-writer") == (
        200, {"starred": [canonical]}
    )
    assert star(
        flotilla, "path", relative, False, name="writer", session_id="stable-writer"
    ) == (200, {"starred": []})
    assert index(flotilla)["starred"] == []


def test_mermaid_read_limits_and_path_exclusions_remain_in_force(flotilla, tmp_path):
    """D3: Apply the same descriptor, visibility, size and UTF-8 limits to Mermaid."""
    root = tmp_path / "repo"
    outside = put(tmp_path, "outside/map.mermaid", DIAGRAM)
    put(root, "docs/.hidden.mmd", DIAGRAM)
    put(root, "state/secret.mermaid", DIAGRAM)
    put(root, "docs/bad-encoding.mermaid", b"\xff")
    put(root, "docs/too-big.mmd", b"x" * (LIMIT + 1))
    put(root, "plain.txt", b"ordinary text")
    (root / "docs/symlink.mmd").symlink_to(outside)
    os.link(outside, root / "docs/hardlink.mermaid")
    boot(flotilla, root)

    assert index(flotilla)["docs"] == []
    for path, code in (
        ("docs/.hidden.mmd", 403),
        ("state/secret.mermaid", 403),
        ("docs/symlink.mmd", 403),
        ("docs/hardlink.mermaid", 403),
        ("docs/bad-encoding.mermaid", 400),
        ("docs/too-big.mmd", 400),
        ("plain.txt", 400),
        ("map.mermaid", 404),
    ):
        response = artifact(flotilla, path=path)
        assert response[0] == code, (path, response[2])
        assert_error(response, code, private=[tmp_path])
