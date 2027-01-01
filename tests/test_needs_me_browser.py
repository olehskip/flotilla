"""Check Needs me against the production bundle and a private mock API."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.mark.browser
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize(
    ("width", "scenario"),
    [
        (1440, "peek"),
        (390, "peek"),
        (1440, "bulk"),
        (320, "bulk"),
        (390, "answer"),
        (1440, "dismiss"),
        (1440, "read"),
        (390, "all"),
    ],
)
def test_needs_me_actions(width, scenario):
    """D7-D9. Keep context, scope bulk writes, and update before a delayed stale GET."""
    result = subprocess.run(
        ["node", "e2e/needs-me.mjs", str(width), scenario],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
