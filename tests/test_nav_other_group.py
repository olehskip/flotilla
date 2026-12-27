"""Browser checks for the Other navigation group."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_chromium() and _has_playwright()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("scenario", ["desktop", "phone", "routes"])
def test_other_group_navigation(vite_cache, scenario):
    """D1–D4: Navigate Other on desktop and phone, keep URLs and remember the last member."""
    result = subprocess.run(
        ["node", "e2e/nav-other-group.mjs", str(vite_cache), scenario],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
