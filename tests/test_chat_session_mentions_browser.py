"""Interactive session mention coverage in Chromium."""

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


def test_chat_session_mentions_on_phone_and_desktop(tmp_path):
    """D1–D6/D8: Render chat mentions and exercise board navigation in Chromium."""
    result = subprocess.run(
        ["node", "e2e/chat-session-mentions.mjs", str(tmp_path / "vite")],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
