"""Browser coverage for the native settings panel and session overrides."""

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


@pytest.mark.parametrize("view", ["board", "session"])
def test_native_agent_settings_in_browser(view, vite_cache):
    """D10/D11: Exercise the responsive panel and the session edit, retry and inherit flow."""
    result = subprocess.run(
        ["node", "e2e/native-agent-settings.mjs", view, str(vite_cache)],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
