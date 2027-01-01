"""Bound the amount of data mounted on Other pages in Chromium."""

from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


def test_other_large_pages(vite_cache):
    """D6-D8: Keep data reachable and interactive across polls on large boards."""
    run_browser("other-performance", vite_cache)
