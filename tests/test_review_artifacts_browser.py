"""Interactive review artifact coverage in Chromium."""

import pytest
from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


@pytest.mark.parametrize("script", ["review-artifacts", "text-artifacts", "standalone-mermaid"])
def test_artifacts_on_phone_and_desktop(vite_cache, script):
    """Review Markdown selections, local code lines and standalone diagrams in both layouts."""
    run_browser(script, vite_cache)


@pytest.mark.parametrize("surface", ["downloads", "downloadPhone", "fileLinks"])
def test_download_actions(vite_cache, surface):
    """D1–D5. Exercise rendered Chat and Agents links with touch and keyboard."""
    run_browser("chat-path-links", vite_cache, surface)
