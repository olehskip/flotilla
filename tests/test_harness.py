"""flotilla.lifecycle.harness: transcript_loads (D23) and harness_status (D24)."""

import hashlib
import json

import pytest

from flotilla.lifecycle.harness import harness_fingerprint, harness_status, transcript_loads


def sha1(text):
    return hashlib.sha1(text.encode()).hexdigest()


def instructions(ts, files):
    return {"type": "attachment", "timestamp": ts, "uuid": "u-" + ts,
            "attachment": {"type": "instructions", "files": files}}


def test_transcript_loads_keeps_only_harness_loads_in_order(tmp_path):
    """D23: user record, harness+global load, bad line, global-only load, harness load -> two loads."""
    harness = tmp_path / "workspace-rules" / "CLAUDE.md"
    harness.parent.mkdir()
    harness.write_text("rules v2\n")
    global_md = str(tmp_path / ".claude" / "CLAUDE.md")
    ts0, ts1, ts2, ts3 = ("2026-11-15T01:00:00.000Z", "2026-11-15T01:00:01.000Z",
                          "2026-11-15T01:00:02.000Z", "2026-11-15T01:00:03.000Z")
    lines = [
        json.dumps({"type": "user", "timestamp": ts0, "message": {"role": "user", "content": "hi"}}),
        json.dumps(instructions(ts1, [
            {"path": global_md, "type": "User", "content": "global"},
            {"path": str(harness), "type": "User", "content": "rules v1"},
        ])),
        "this is not json {",
        json.dumps(instructions(ts2, [{"path": global_md, "type": "User", "content": "global"}])),
        json.dumps(instructions(ts3, [{"path": str(harness), "type": "User", "content": "rules v2\n"}])),
    ]
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("\n".join(lines) + "\n")
    assert transcript_loads(transcript, harness) == [(ts1, sha1("rules v1")), (ts3, sha1("rules v2"))]


def test_transcript_loads_empty_file_gives_no_loads(tmp_path):
    """D23: an empty transcript returns []."""
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("")
    assert transcript_loads(transcript, tmp_path / "CLAUDE.md") == []


def test_transcript_loads_missing_file_gives_no_loads(tmp_path):
    """D23: a missing transcript returns []."""
    assert transcript_loads(tmp_path / "missing.jsonl", tmp_path / "CLAUDE.md") == []


@pytest.mark.parametrize("loads, current, versions, expected", [
    ([], "c", [("V1", "c")],
     {"state": "unknown", "behind": None, "since": None, "loaded": None}),
    ([("T1", "a")], "a", [("V1", "a")],
     {"state": "current", "behind": 0, "since": None, "loaded": "T1"}),
    ([("T1", "a"), ("T2", "b")], "c", [("V1", "a"), ("V2", "b"), ("V3", "c")],
     {"state": "stale", "behind": 1, "since": "V3", "loaded": "T2"}),
    ([("T1", "b")], "a", [("V1", "a"), ("V2", "b"), ("V3", "a")],
     {"state": "stale", "behind": 1, "since": "V3", "loaded": "T1"}),
    ([("T1", "a")], "c", [("V1", "a"), ("V2", "b"), ("V3", "c")],
     {"state": "stale", "behind": 2, "since": "V2", "loaded": "T1"}),
    ([("T1", "x")], "c", [("V1", "c")],
     {"state": "stale", "behind": None, "since": None, "loaded": "T1"}),
], ids=["no-loads", "current", "last-load-counts", "sha-reverted", "two-behind", "never-logged"])
def test_harness_status_table(loads, current, versions, expected):
    """D24: each listed (loads, current_sha, versions) gives the listed harness dict."""
    assert harness_status(loads, current, versions) == expected


def test_tree_harness_versions_follow_the_instruction_load(tmp_path):
    """Nested file changes make an earlier load stale even if CLAUDE.md is unchanged."""
    root = tmp_path / "workspace-rules"
    (root / ".git").mkdir(parents=True)
    skill = root / "skills" / "test" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("first skill")
    instructions = root / "CLAUDE.md"
    instructions.write_text("rules")
    first, instruction_sha = harness_fingerprint(instructions)

    (root / "gitlab.env").write_text("test data")
    (root / ".git" / "HEAD").write_text("test ref")
    (skill.parent / ".env").write_text("test data")
    assert harness_fingerprint(instructions) == (first, instruction_sha)

    skill.write_text("second skill")
    second, same_instructions = harness_fingerprint(instructions)
    assert first != second and same_instructions == instruction_sha
    versions = [("T1", first), ("T3", second)]
    hashes = {first: instruction_sha, second: instruction_sha}
    assert harness_status([("T2", instruction_sha)], second, versions, hashes) == {
        "state": "stale", "behind": 1, "since": "T3", "loaded": "T2"
    }
    assert harness_status([("T4", instruction_sha)], second, versions, hashes) == {
        "state": "current", "behind": 0, "since": None, "loaded": "T4"
    }

    skill.rename(skill.with_name("renamed.md"))
    renamed, _ = harness_fingerprint(instructions)
    assert renamed not in (first, second)


def test_instruction_load_before_new_tree_is_polled():
    """Match the new instruction text to the tree first observed after the load."""
    versions = [("T1", "old-tree"), ("T3", "new-tree")]
    instructions = {"old-tree": "old-text", "new-tree": "new-text"}
    assert harness_status([("T2", "new-text")], "new-tree", versions, instructions) == {
        "state": "current",
        "behind": 0,
        "since": None,
        "loaded": "T2",
    }
