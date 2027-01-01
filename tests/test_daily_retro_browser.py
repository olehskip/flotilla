"""Saved daily retro versions in Chromium."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_chromium() and _has_playwright()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("width", [1440, 390])
def test_retro_history(vite_cache, width):
    """D11. Switch report versions and inspect metrics and table at both sizes."""
    result = subprocess.run(
        ["node", "e2e/daily-retro.mjs", str(width)],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
