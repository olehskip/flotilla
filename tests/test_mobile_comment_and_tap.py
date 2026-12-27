"""Chromium checks for the touch Specs selection dock and action tooltips."""

import pytest
from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


@pytest.mark.parametrize("surface", ["markdown", "text", "long-selection", "tap-actions", "desktop"])
def test_mobile_review_and_action_tooltips(vite_cache, surface):
    """D1–D6: Place and consume selections, and use control tooltips only on hover."""
    run_browser("mobile-comment-and-tap", vite_cache, surface)
