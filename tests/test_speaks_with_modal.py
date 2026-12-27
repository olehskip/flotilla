"""Exercise the Speaks with editor through the real board in Chromium."""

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


def _run_browser(scenario):
    """Run one isolated viewport or compatibility scenario."""
    result = subprocess.run(
        ["node", "e2e/speaks-with-modal.mjs", scenario],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_speaks_with_modal_in_browser(viewport):
    """D1–D7: Edit many peers on desktop and phone without covering the palette."""
    _run_browser(viewport)


def test_overview_keeps_speaks_with_table_in_browser():
    """D8: Overview retains inline direct actions and wildcard provenance."""
    _run_browser("overview")


def test_refused_remove_remains_visible_after_palette_dismissal():
    """D5/D7: A delayed DELETE refusal remains visible after the editor closes."""
    _run_browser("refusal")
