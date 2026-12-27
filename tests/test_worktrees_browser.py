"""Chromium coverage for worktree inventory navigation and lifecycle controls."""

import subprocess

from test_phone_shake import FRONTEND, pytestmark  # noqa: F401


def test_d13_inventory_navigation_and_read_only_rows():
    """Navigate from the board and offer removal only for an inactive managed row."""
    result = subprocess.run(
        ["node", "e2e/worktrees.mjs"],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
