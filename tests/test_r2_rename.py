"""specs/flotilla-round2.md R3: claude_name on the board. R1/R2 (typing /rename into the screen) and R4
(--remote-control on reload) went with typing into screens and Remote Control (sdk-only DR5); a rename types nothing
(test_ctl_control.test_rename_http)."""

from conftest import needs_screen
from ctl_fixtures import new_idle, set_registry_name, start

pytestmark = needs_screen


def test_claude_name_is_registry_name(ctl):
    """R3: a claude session's claude_name is the name field of its registry entry and follows its changes."""
    start(ctl)
    n, fake = new_idle(ctl)
    want = f"fake-sdk-{fake['session_id'][:8]}"
    s = ctl.wait_session(n, {"claude_name": want})
    assert s.get("claude_name") == want, s
    set_registry_name(ctl, fake["pid"], "parser-rework")
    s = ctl.wait_session(n, {"claude_name": "parser-rework"})
    assert s.get("claude_name") == "parser-rework", s


def test_claude_name_null_without_registry_name(ctl):
    """R3: claude_name is null when the registry entry has no name."""
    start(ctl)
    n, fake = new_idle(ctl)
    set_registry_name(ctl, fake["pid"], None)
    b = ctl.wait_board(lambda b: b["sessions"][n].get("claude_name", "x") is None)
    assert b["sessions"][n].get("claude_name", "missing") is None
