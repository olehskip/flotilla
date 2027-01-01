"""Regression coverage for session chat navigation."""

from support.frontend_harness import browser_marks, run_browser

pytestmark = browser_marks


def test_chat_switch():
    """D1-D8: Keep the correct live transcript and reading position across switches."""
    run_browser("chat-switch")
