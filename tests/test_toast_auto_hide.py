"""Check the documented toast behavior while the user is active."""

from conftest import REPO


def test_toast_activity_policy():
    """D14. Describe active time and where popups appear while typing."""
    behaviour = (REPO / "docs" / "behaviour.md").read_text()
    panel_ui = (REPO / "frontend" / "docs" / "panel-ui.md").read_text()
    assert "5 active seconds" in behaviour
    assert "top of the visible screen" in behaviour.lower() or "at the top" in behaviour.lower()
    assert "keyboard" in behaviour.lower() or "visualViewport" in behaviour
    assert "at the top" in panel_ui.lower()
    assert "visualViewport" in panel_ui
