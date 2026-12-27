"""Chromium coverage for shared Markdown code blocks."""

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


def test_chat_code_blocks_on_phone_and_desktop(tmp_path):
    """D1–D7: Copy, highlight, lay out, stream and review fenced source in Chromium."""
    result = subprocess.run(
        ["node", "e2e/chat-code-blocks.mjs", str(tmp_path)],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
