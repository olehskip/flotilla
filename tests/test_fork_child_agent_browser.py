"""Browser coverage for fork source selection."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        not (_has_playwright() and _has_chromium()),
        reason="Playwright Chromium required",
    ),
]


def test_fork_picker_groups_sources_and_keeps_user_edits():
    """D1/D2: Choose a capable source, keep edits, and clear the draft on reopen."""
    result = subprocess.run(
        ["node", "e2e/fork-child-agent.mjs"],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
