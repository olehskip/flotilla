"""OpenCode session creation through the real board dialog."""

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


@pytest.mark.parametrize("build", ["trial", "generic"])
def test_open_code_picker(tmp_path, build):
    """D1–D4: Gate OpenCode, send the exact creation request and open its session."""
    result = subprocess.run(
        ["node", "e2e/opencode-picker.mjs", str(tmp_path / "vite"), build],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
