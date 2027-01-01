"""Exercise the session back hierarchy in a phone browser."""

import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_phone_back_from_a_session_file_returns_to_chat_then_list(vite_cache):
    """D6: Tap into B from A, open B's Specs file and back out through B's Chat."""
    result = subprocess.run(
        ["node", "e2e/session-back-hierarchy.mjs", str(vite_cache)],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("scenario", ["child-flow", "child-chat"])
def test_phone_back_routes_from_child_session(vite_cache, scenario):
    """D1: Follow the routed child hierarchy and verify direct canonical child Chat."""
    _run_scenario(vite_cache, scenario)


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_phone_back_with_pending_telegram_request(vite_cache):
    """D4. Keep Back and Telegram actions tappable while a request is pending."""
    _run_scenario(vite_cache, "telegram-back")


def _run_scenario(vite_cache, scenario):
    """Run a named session navigation scenario in touch Chromium."""
    result = subprocess.run(
        ["node", "e2e/session-back-hierarchy.mjs", str(vite_cache), scenario],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
