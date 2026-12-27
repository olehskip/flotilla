"""Exercise the review diff on isolated Git repositories without a board server."""

import pytest
from test_session_git_work import commit, git, repository

from flotilla.lifecycle.git_work import code_diff


@pytest.fixture
def repo(tmp_path):
    """Create a small tracked tree with a known base."""
    root = repository(tmp_path)
    (root / "edit.txt").write_text("first\nold\nlast\n")
    (root / "gone").write_text("obsolete\n")
    (root / "before").write_text("keep this content\n")
    (root / ".gitignore").write_text("ignored\n")
    git(root, "add", ".")
    commit(root, "baseline")
    return root


def test_working_diff(repo):
    """D1. Combine staged, unstaged and untracked changes without altering the index."""
    (repo / "edit.txt").write_text("first\nnew\nlast\n")
    (repo / "gone").unlink()
    git(repo, "mv", "before", "after name")
    (repo / "new.bin").write_bytes(b"\x00\x01\xff")
    git(repo, "add", "new.bin")
    (repo / "added").write_text("new file\n")
    (repo / "ignored").write_text("ignored\n")
    status = git(repo, "status", "--porcelain")
    result = code_diff(repo)
    assert git(repo, "status", "--porcelain") == status
    assert result["truncated"] is False
    files = {f["path"]: f for f in result["files"]}
    assert {
        path: (f["status"], f["insertions"], f["deletions"])
        for path, f in files.items()
    } == {
        "edit.txt": ("M", 1, 1),
        "after name": ("R", 0, 0),
        "gone": ("D", 0, 1),
        "added": ("A", 1, 0),
        "new.bin": ("A", 0, 0),
    }
    assert files["after name"]["old_path"] == "before"
    assert files["new.bin"]["binary"] is True
    assert files["new.bin"]["hunks"] == []
    edit = files["edit.txt"]
    assert edit["binary"] is False and edit["truncated"] is False
    (hunk,) = edit["hunks"]
    assert hunk["header"].startswith("@@ -1,3 +1,3 @@")
    assert hunk["lines"] == [
        {"kind": "ctx", "old_line": 1, "new_line": 1, "text": "first"},
        {"kind": "del", "old_line": 2, "new_line": None, "text": "old"},
        {"kind": "add", "old_line": None, "new_line": 2, "text": "new"},
        {"kind": "ctx", "old_line": 3, "new_line": 3, "text": "last"},
    ]


def test_branch_diff(repo):
    """D1. Show only commits since divergence, excluding base advances and local edits."""
    git(repo, "switch", "-c", "feature")
    (repo / "feature").write_text("committed\n")
    git(repo, "add", "feature")
    commit(repo, "feature")
    git(repo, "switch", "main")
    git(repo, "rm", "gone")
    commit(repo, "base advance")
    git(repo, "switch", "feature")
    (repo / "feature").write_text("uncommitted\n")
    (change,) = code_diff(repo, scope="branch", base="main")["files"]
    assert (change["path"], change["status"]) == ("feature", "A")
    assert change["hunks"][0]["lines"] == [
        {"kind": "add", "old_line": None, "new_line": 1, "text": "committed"}
    ]


def test_literal_file_filter(repo):
    """D1. Treat option-like names and glob characters as literal path components."""
    for name in ("--[ab]", "--a"):
        (repo / name).write_text("content\n")
    git(repo, "add", ".")
    assert [f["path"] for f in code_diff(repo, file="--[ab]")["files"]] == ["--[ab]"]


def test_reject_unsafe_paths_and_scope(repo):
    """D1. Reject traversal, absolute paths and symlink escapes before diffing."""
    outside = repo.parent / "outside"
    outside.write_text("outside\n")
    (repo / "link").symlink_to(repo.parent, target_is_directory=True)
    for path in ("../outside", str(outside), "link/outside", "bad\x00name"):
        with pytest.raises(ValueError):
            code_diff(repo, file=path)
    with pytest.raises(ValueError):
        code_diff(repo, scope="unknown")


def test_line_limit(repo):
    """D1. Flag an oversized diff at both the file and response levels."""
    (repo / "large").write_text("row\n" * 8001)
    git(repo, "add", "large")
    result = code_diff(repo)
    assert result["truncated"] is True
    (change,) = result["files"]
    assert change["path"] == "large"
    assert change["truncated"] is True
    assert 0 < sum(len(h["lines"]) for h in change["hunks"]) <= 8000


def test_file_limit(repo):
    """D1. Limit the number of files with a visible truncation flag."""
    for n in range(201):
        (repo / f"part-{n}").write_text("fragment\n")
    git(repo, "add", ".")
    result = code_diff(repo)
    assert result["truncated"] is True
    assert len(result["files"]) == 200
