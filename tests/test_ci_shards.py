"""Check GitHub's Python test selection on small suites."""

import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st

partition = runpy.run_path(str(REPO / "scripts/ci_shards.py"))["partition"]


def test_largest_modules_go_to_the_least_loaded_job():
    """D7. Place the next module by total seconds, even with unequal module counts."""
    weights = {"a": 2, "b": 3, "c": 4, "d": 6, "e": 12}
    jobs = partition(weights, 2)
    assert sorted(sorted(job) for job in jobs) == [["a", "e"], ["b", "c", "d"]]


@given(seconds=st.lists(st.integers(1, 5), min_size=3, max_size=25))
def test_ties_keep_every_module_on_one_reproducible_job(seconds):
    """D3, D4, D7. Assign each module once, independently of discovery order."""
    weights = {f"tests/test_{i}.py": value for i, value in enumerate(seconds)}
    jobs = partition(weights, 3)
    assert len(jobs) == 3
    assert sorted(path for job in jobs for path in job) == sorted(weights)
    assert jobs == partition(dict(reversed(weights.items())), 3)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Create a checkout with tests absent from the timing history."""
    shutil.copytree(REPO / "scripts", tmp_path / "scripts")
    (tmp_path / "tests/nested").mkdir(parents=True)
    (tmp_path / "tests/test_new.py").write_text("def test_new(): pass\n")
    return tmp_path


def select(root: Path, index: int, count: int) -> subprocess.CompletedProcess[str]:
    """Run the same selection command as a Python job."""
    return subprocess.run(
        [sys.executable, "scripts/ci_shards.py", str(index), str(count)],
        cwd=root,
        text=True,
        capture_output=True,
    )


def test_discover_both_pytest_patterns_recursively(checkout):
    """D3, D7, D13. Emit only relative test module paths, one per line."""
    nested = checkout / "tests/nested"
    for name in ("test_browser.py", "board_test.py", "helpers.py"):
        (nested / name).write_text("def test_case(): pass\n")
    (checkout / "test_scratch.py").touch()
    for name in (".scratch/test_scratch.py", "build/test_old.py", "node_modules/test_js.py"):
        ignored = checkout / "tests" / name
        ignored.parent.mkdir()
        ignored.write_text("def test_case(): pass\n")
    paths = []
    for index in (1, 2):
        result = select(checkout, index, 2)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip()
        paths.extend(result.stdout.splitlines())
    assert sorted(paths) == [
        "tests/nested/board_test.py",
        "tests/nested/test_browser.py",
        "tests/test_new.py",
    ]


@pytest.mark.parametrize("index,count", [(0, 1), (2, 1), (1, 0), (1, -1)])
def test_bad_job_fails(checkout, index, count):
    """D7. Reject invalid job numbers and counts."""
    valid = select(checkout, 1, 1)
    assert valid.returncode == 0, valid.stderr
    assert valid.stdout.splitlines() == ["tests/test_new.py"]
    assert select(checkout, index, count).returncode != 0


def test_empty_job_fails(checkout):
    """D7. Fail when one job would receive an empty pytest argument file."""
    valid = select(checkout, 1, 1)
    assert valid.returncode == 0, valid.stderr
    (checkout / "tests/test_new.py").unlink()
    assert select(checkout, 1, 1).returncode != 0
