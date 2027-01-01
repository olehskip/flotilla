"""Exercise the command palette and Peek against the isolated browser preview."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

pytestmark = [
    pytest.mark.browser,
    pytest.mark.xdist_group("phone-browser"),
    pytest.mark.skipif(
        not (_has_playwright() and _has_chromium()),
        reason="Playwright Chromium required",
    ),
]


@pytest.mark.parametrize("scenario", ["navigation", "actions", "peer", "delegate", "editor"])
def test_command_palette_and_peek(scenario):
    """D1-D12: Exercise keyboard commands, session gates and independent Peek overlays."""
    result = subprocess.run(
        ["node", "e2e/command-palette-and-peek.mjs", scenario],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
