"""Tests for specs/dismiss-handoff-warning.md, the frontend function showsHandoffWarning in model.ts (D14).

Run through node the way tests/test_sessions_table.py runs frontend functions (its loader and skip marker).
"""

import pytest
from conftest import REPO
from test_sessions_table import _run_node, needs_node

MODEL = REPO / "frontend" / "src" / "entities" / "sessions" / "model.ts"

BODY = r"""
const mod = loadModule(ARGS.model);
let got;
if (typeof mod.showsHandoffWarning !== "function") {
  got = "showsHandoffWarning is not exported";
} else {
  try {
    got = mod.showsHandoffWarning(ARGS.session);
  } catch (e) {
    got = "threw: " + e.message;
  }
}
console.log(JSON.stringify({ got }));
"""

CASES = [
    pytest.param({"compact": "missing", "compact_dismissed": False}, True, id="missing, not dismissed"),
    pytest.param({"compact": "missing"}, True, id="missing, field absent"),
    pytest.param({"compact": "missing", "compact_dismissed": True}, False, id="missing, dismissed"),
    pytest.param({"compact": "handoff"}, False, id="handoff"),
    pytest.param({"compact": None}, False, id="compact null"),
    pytest.param({}, False, id="no fields"),
]


@needs_node
@pytest.mark.parametrize(("session", "want"), CASES)
def test_d14_shows_handoff_warning(session, want):
    """D14: showsHandoffWarning is true for compact 'missing' that is not dismissed (an absent field counts as not
    dismissed), and false for a dismissed missing, 'handoff', null, or no fields."""
    got = _run_node(BODY, args={"model": str(MODEL), "session": session})["got"]

    assert got == want, got
