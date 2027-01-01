"""Session context links on both responsive layouts."""

from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


def test_context_links_browser():
    """D1-D3, D9: Check the real header, review tooltip, Specs links and overflow in Chromium."""
    run_browser("context-links")
