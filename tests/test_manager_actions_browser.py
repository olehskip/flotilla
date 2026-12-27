"""Chromium coverage for manager policies, approvals, and session provenance."""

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


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_manager_actions_in_browser(viewport):
    """D1–D2, D7–D8, D12–D14, D17–D18: Use both policies and approval kinds."""
    result = subprocess.run(
        ["node", "e2e/manager-actions.mjs", viewport],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
