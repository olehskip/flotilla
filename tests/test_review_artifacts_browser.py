"""Interactive review artifact coverage in Chromium."""

import pytest
from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


@pytest.mark.parametrize("script", ["review-artifacts", "text-artifacts", "standalone-mermaid"])
def test_artifacts_on_phone_and_desktop(vite_cache, script):
    """Review Markdown selections, local code lines and standalone diagrams in both layouts."""
    run_browser(script, vite_cache)
