"""Tests for specs/dismiss-handoff-warning.md, the docs (D18 and D20): the sentences the spec gives word for word.

D19 is left out: the spec names the rows and the field, not their exact wording.
"""

from conftest import REPO

BEHAVIOUR = REPO / "docs" / "behaviour.md"
PANEL_UI = REPO / "frontend" / "docs" / "panel-ui.md"
ANCHOR = "Restore the saved snapshot to recover the previous conversation."
SENTENCE = ("Dismiss on the warning hides it, and the Sessions table's tag, on every device until the next Safe "
            "compact; it changes neither the snapshot nor the conversation.")
ROW = [
    "Dismiss handoff warning (session view)",
    "Routine write",
    "`dismiss-handoff:<name>`",
    "`useAction`; hides the warning and the table's tag on every device until the next Safe compact",
]


def test_d18_behaviour_gains_the_dismiss_sentence_after_the_restore_sentence():
    """D18: docs/behaviour.md has the dismiss sentence directly after 'Restore the saved snapshot to recover the
    previous conversation.' in the With handoff paragraph."""
    text = BEHAVIOUR.read_text(encoding="utf-8")

    assert ANCHOR in text, "the With handoff paragraph's restore sentence is gone"
    assert text.split(ANCHOR, 1)[1].startswith(" " + SENTENCE), "the dismiss sentence is not after the restore sentence"


def test_d20_panel_ui_write_controls_has_the_dismiss_row():
    """D20: frontend/docs/panel-ui.md Write controls has the row 'Dismiss handoff warning (session view)' with
    Routine write, `dismiss-handoff:<name>`, and the useAction sentence."""
    text = PANEL_UI.read_text(encoding="utf-8")
    section = text.split("## Write controls", 1)[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in line.split("|")[1:-1]]
        for line in section.splitlines()
        if line.startswith("|")
    ]

    assert ROW in rows, "no Dismiss handoff warning row in Write controls"
