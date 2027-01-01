"""Tracked job controls in the board's isolated browser fixtures."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required")
def test_tracked_runs_browser(tmp_path):
    """D13–D16. Check log actions, confirmation and progress on Runs, Doing and SessionCards."""
    result = subprocess.run(
        ["node", "e2e/tracked-runs.mjs", str(tmp_path / "vite")],
        check=False,
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert result.returncode == 0, result.stdout + result.stderr
