"""Balance Python test modules across GitHub jobs."""

import argparse
import json
import os
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path


def discover_modules() -> Iterator[str]:
    """Yield pytest module paths, pruning its default norecursedirs."""
    ignored = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")
    for root, dirs, files in os.walk("tests"):
        dirs[:] = [name for name in dirs if not any(fnmatch(name, pattern) for pattern in ignored)]
        for name in files:
            path = Path(root, name)
            if (path.match("test_*.py") or path.match("*_test.py")) and path.is_file():
                yield str(path)


def partition(weights: dict[str, int], count: int) -> list[list[str]]:
    """Assign the longest remaining module to the least loaded job."""
    if count < 1:
        raise ValueError("job count must be positive")
    jobs = [[] for _ in range(count)]
    loads = [0] * count
    for path in sorted(weights, key=lambda path: (-weights[path], path)):
        index = min(range(count), key=loads.__getitem__)
        jobs[index].append(path)
        loads[index] += weights[path]
    return jobs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=int, help="one-based job number")
    parser.add_argument("count", type=int, help="total number of jobs")
    args = parser.parse_args()
    if not 1 <= args.job <= args.count:
        parser.error("expected 1 <= job <= count")

    seconds = json.loads(Path(__file__).with_name("ci_weights.json").read_text())
    weights = {path: seconds.get(path, 1) for path in discover_modules()}
    selected = partition(weights, args.count)[args.job - 1]
    if not selected:
        parser.error("no test modules selected")
    print(*selected, sep="\n")
