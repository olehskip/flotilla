"""Interactive session header geometry coverage in Chromium."""

import os

from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


def test_session_header_spacing_on_phone_and_desktop(tmp_path):
    """D1–D6: Center and align both responsive session action rows."""
    screenshots = os.environ.get("FLOTILLA_HEADER_SCREENSHOTS", str(tmp_path / "screenshots"))
    run_browser("session-header-spacing", tmp_path / "vite", screenshots)
