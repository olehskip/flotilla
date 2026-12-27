"""Tests for specs/handoff-reason.md, the page and the docs: missingHandoffText through node (D20), the page's sources read
as text (D20 to D22), the Session and Snapshot types (D20 to D22) and the docs' lines (D24).

missingHandoffText runs through node the way tests/test_sessions_table.py runs sessionColumns.tsx. The rest of the page
is checked by review; D23 (the npm checks) is run by hand.
"""

import json
import re
import subprocess

from conftest import REPO
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE, needs_node

FRONTEND = REPO / "frontend"
SESSIONS = FRONTEND / "src" / "entities" / "sessions"
MODEL = SESSIONS / "model.ts"
COLUMNS = SESSIONS / "sessionColumns.tsx"
SESSION_VIEW = SESSIONS / "SessionView.tsx"
REASON = "the agent reported an error: handoff failed"


def run_node(body: str) -> object:
    """Load model.ts through the loader, run body (which prints one JSON line) and return that value."""
    script = f"const MODEL = {json.dumps(str(MODEL))};\n" + NODE_PREAMBLE + "\nconst mod = loadModule(MODEL);\n" + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def overview_tab() -> str:
    [path] = list(FRONTEND.rglob("OverviewTab.tsx"))
    return path.read_text(encoding="utf-8")


# ---- D20: missingHandoffText

@needs_node
def test_d20_missing_handoff_text_with_a_reason_names_it_and_the_restore_step():
    """D20: missingHandoffText(reason) is 'Compact handoff unavailable: <reason>. Restore the saved snapshot to recover the previous conversation.'"""
    got = run_node(f"console.log(JSON.stringify(mod.missingHandoffText({json.dumps(REASON)})));")

    assert got == (
        f"Compact handoff unavailable: {REASON}. Restore the saved snapshot to recover the previous conversation."
    ), got


@needs_node
def test_d20_missing_handoff_text_without_a_reason_is_the_current_constant():
    """D20: with a null or missing reason, missingHandoffText gives MISSING_COMPACT_HANDOFF."""
    got = run_node(
        "const want = mod.MISSING_COMPACT_HANDOFF;"
        "console.log(JSON.stringify({"
        "  constant: typeof want, null: mod.missingHandoffText(null), missing: mod.missingHandoffText(),"
        "  want,"
        "}));"
    )

    assert got["constant"] == "string" and got["want"], got
    assert got["null"] == got["want"] and got["missing"] == got["want"], got


# ---- D20 to D22: the page's sources, read as text

def test_d20_the_sessions_table_tag_and_tooltip_use_the_reason():
    """D20: the Sessions table's warning Tooltip uses missingHandoffText with compact_reason, and keeps the Tag text."""
    src = COLUMNS.read_text(encoding="utf-8")

    assert "missingHandoffText" in src, "sessionColumns.tsx does not use missingHandoffText"
    assert "compact_reason" in src, "sessionColumns.tsx does not read compact_reason"
    assert "Compact handoff unavailable" in src + MODEL.read_text(encoding="utf-8")


def test_d21_the_session_view_alert_gains_the_reason_as_description():
    """D21: the warning Alert keeps the MISSING_COMPACT_HANDOFF title and gains 'Reason: <reason>' as description."""
    assert "useSessionBanners(" in SESSION_VIEW.read_text(encoding="utf-8")
    src = (SESSIONS / "view" / "SessionBanners.tsx").read_text(encoding="utf-8")

    assert "MISSING_COMPACT_HANDOFF" in src
    assert "compact_reason" in src, "SessionBanners.tsx does not read compact_reason"
    assert "Reason: " in src, "SessionBanners.tsx has no 'Reason: ' description"


def test_d22_the_snapshot_list_shows_no_handoff_with_the_reason_as_tooltip():
    """D22: OverviewTab's Handoff column shows a warning Tag 'No handoff' whose Tooltip is handoff_reason."""
    src = overview_tab()

    assert "No handoff" in src, "OverviewTab.tsx has no 'No handoff' Tag"
    assert "handoff_reason" in src, "OverviewTab.tsx does not read handoff_reason"


def test_d20_to_d22_the_types_carry_the_new_fields():
    """D20-D22: Session.compact_reason and Snapshot.handoff_reason are declared in model.ts with their types."""
    src = MODEL.read_text(encoding="utf-8")

    assert "compact_reason?: string | null" in src, "Session.compact_reason is not declared"
    snapshot = src.split("export type Snapshot =", 1)[1].split("export type", 1)[0]
    assert "type NullableText<K extends string> = Record<K, string | null>" in src
    assert re.search(r"NullableText<[^>]*'handoff_reason'", snapshot)


# ---- D24: the docs

def read_doc(name: str) -> str:
    return (REPO / "docs" / name).read_text(encoding="utf-8")


def test_d24_the_api_session_conversation_row_names_compact_reason():
    """D24: the session_conversation row says a missing one also carries compact_reason, and an old event folds as null."""
    text = read_doc("api.md")

    assert (
        "a `missing` one also carries `compact_reason`, the short reason the handoff failed "
        "(an event logged before it existed has none; it folds as null)"
    ) in text


def test_d24_the_api_board_and_snapshot_rows_name_the_new_fields():
    """D24: the GET /board row says compact_reason is the reason of a missing outcome, the snapshots row lists handoff_reason."""
    text = read_doc("api.md")

    assert "`compact_reason` is the reason of a `missing` outcome, else null" in text
    assert "`handoff_reason` (the reason the Compact that saved it got no handoff, else null)" in text


def test_d24_the_behaviour_with_handoff_bullet_says_why_the_handoff_failed():
    """D24: docs/behaviour.md says the board shows that the handoff is unavailable and why, also next to the snapshot."""
    text = read_doc("behaviour.md")

    assert (
        "If the handoff fails, Safe compact still starts a fresh conversation and the board shows that the handoff "
        "is unavailable and why (a timeout, the agent's error, a tool call, an empty answer, or a failure to start "
        "the handoff agent), also next to the snapshot in its list."
    ) in text


def test_d24_the_design_with_handoff_line_records_the_reason_and_logs_it():
    """D24: docs/design.md says the failure is recorded on the conversation event with its reason, and logged."""
    text = read_doc("design.md")

    assert "records the failure on the conversation event, with its reason, and logs it" in text
