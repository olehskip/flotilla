"""Check the documented phone notification behavior."""

from conftest import REPO


def test_d14_docs_document_phone_toasts_default():
    """D14: docs/behaviour.md and frontend/docs/panel-ui.md document phone single toast with merged waiting + Close all inside card, phone default off for Messages between sessions -> Missed while refusals/overdue/alerts stay live."""
    behaviour = (REPO / "docs" / "behaviour.md").read_text()
    panel_ui = (REPO / "frontend" / "docs" / "panel-ui.md").read_text()

    # Pre-change stale descriptions must be gone
    assert "silences peer-message toasts and missed entries" not in behaviour
    assert "is a pill inside the stack" not in panel_ui

    # (1) Phone single toast with merged waiting count + Close all inside card; desktop unchanged
    assert "Close all" in behaviour
    assert "Close all" in panel_ui
    assert "more waiting" in panel_ui
    assert "at most 3" in panel_ui

    # (2) Messages between sessions default off on phones, on on desktop until chosen; Missed + live alerts/refusals/overdue
    assert "Messages between sessions" in behaviour
    assert "Messages between sessions" in panel_ui
    assert "Missed" in behaviour and "Missed" in panel_ui
    assert "phone" in behaviour.lower() and "desktop" in behaviour.lower()
    assert "phone" in panel_ui.lower() and "desktop" in panel_ui.lower()
    assert "refus" in behaviour.lower() and "overdue" in behaviour.lower()
    assert "refus" in panel_ui.lower() and "overdue" in panel_ui.lower()
