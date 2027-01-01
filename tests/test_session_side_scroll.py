"""Tests for session page side-panel scrollbar fix (specs/session-side-scroll.md D1-D3)."""

import re

from conftest import REPO

SESSION_VIEW_TSX = (
    REPO / "frontend" / "src" / "entities" / "sessions" / "SessionView.tsx"
)
SESSION_PAGE_TSX = (
    REPO / "frontend" / "src" / "entities" / "sessions" / "SessionPage.tsx"
)
DOING_PANEL_TSX = REPO / "frontend" / "src" / "entities" / "sessions" / "DoingPanel.tsx"
NOTES_PANEL_TSX = REPO / "frontend" / "src" / "entities" / "notes" / "NotesPanel.tsx"
STYLES_CSS = REPO / "frontend" / "src" / "styles.css"
PANEL_UI_DOC = REPO / "frontend" / "docs" / "panel-ui.md"
ROADMAP_DOC = REPO / "docs" / "roadmap.md"

ROADMAP_BUG_TITLE = (
    "Bug: the session page's side panel shows a scrollbar with nothing to scroll"
)


def _strip_css_comments(css_text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)


def css_rules(css_text: str) -> dict[str, dict[str, str]]:
    """Parse leaf CSS rule blocks into {normalized_selector: {prop: value}}."""
    cleaned = _strip_css_comments(css_text)
    rules: dict[str, dict[str, str]] = {}
    for raw_selectors, body in re.findall(r"([^{}@;]+)\{([^{}]*)\}", cleaned):
        selectors = []
        for selector in re.split(r",(?![^()]*\))", raw_selectors):
            group = re.fullmatch(r":is\(([^()]+)\)", selector.strip())
            parts = group[1].split(",") if group else [selector]
            selectors.extend(" ".join(part.split()) for part in parts if part.strip())
        decls: dict[str, str] = {}
        for item in body.split(";"):
            item = item.strip()
            if not item or ":" not in item:
                continue
            prop, val = item.split(":", 1)
            decls[prop.strip().lower()] = " ".join(val.split()).lower()
        for sel in selectors:
            rules.setdefault(sel, {}).update(decls)
    return rules


def test_d1_side_panel_css_scrolls_only_on_overflow_and_prevents_spurious_scrollbar():
    """D1: .flotilla-side keeps overflow-y: auto (not scroll or scrollbar-gutter: stable) and includes a layout/box
    fix (such as min-height: 0, overflow-x: hidden, box-sizing: border-box, or non-shrinking child cards) so short
    content does not show a scrollbar."""
    css = STYLES_CSS.read_text()
    rules = css_rules(css)

    assert ".flotilla-side" in rules, (
        "Missing .flotilla-side rule in frontend/src/styles.css"
    )
    side = rules[".flotilla-side"]

    overflow_y = side.get("overflow-y")
    overflow = side.get("overflow")
    assert overflow_y == "auto" or overflow == "auto", (
        f"Expected .flotilla-side to use overflow-y: auto, got {side}"
    )
    assert overflow_y != "scroll" and overflow != "scroll", (
        f".flotilla-side must not force a scrollbar with overflow: scroll: {side}"
    )
    assert side.get("scrollbar-gutter") not in ("stable", "stable both-edges"), (
        f".flotilla-side must not reserve permanent scrollbar gutter: {side}"
    )

    assert side.get("display") == "flex", side
    assert side.get("flex-direction") == "column", side

    side_related = {
        sel: decls for sel, decls in rules.items() if ".flotilla-side" in sel
    }
    for sel, decls in side_related.items():
        assert decls.get("overflow-y") != "scroll", (
            f"{sel} must not set overflow-y: scroll: {decls}"
        )
        assert decls.get("scrollbar-gutter") not in ("stable", "stable both-edges"), (
            f"{sel} must not set scrollbar-gutter: stable: {decls}"
        )

    # Ensure the baseline unmodified 5-property rule has been updated with a fix on .flotilla-side or its children/parents.
    baseline_only = set(side.keys()) <= {
        "flex",
        "width",
        "overflow-y",
        "display",
        "flex-direction",
        "gap",
    }
    has_child_or_modifier_rule = len(side_related) > 1
    page_fill = rules.get(".flotilla-page-fill", {})
    session_chat = rules.get(".flotilla-session-chat", {})
    assert (
        not baseline_only
        or has_child_or_modifier_rule
        or "overflow" in page_fill
        or "overflow-y" in page_fill
        or "align-items" in session_chat
    ), (
        f"Expected side-panel scrollbar fix in styles.css, got unmodified .flotilla-side={side}"
    )


def test_d2_session_chat_and_main_column_keep_independent_scrolling():
    """D2: .flotilla-session-chat, .flotilla-session-chat-main, and .flotilla-chat-scroll remain independent flex
    scroll containers so the main chat column and the side column scroll independently."""
    rules = css_rules(STYLES_CSS.read_text())

    for sel in (
        ".flotilla-session-chat",
        ".flotilla-session-chat-main",
        ".flotilla-chat-scroll",
    ):
        assert sel in rules, f"Missing {sel} in frontend/src/styles.css"

    chat_row = rules[".flotilla-session-chat"]
    assert chat_row.get("display") == "flex", chat_row
    assert chat_row.get("min-height") in ("0", "0px"), chat_row

    chat_main = rules[".flotilla-session-chat-main"]
    assert chat_main.get("display") == "flex", chat_main
    assert chat_main.get("flex-direction") == "column", chat_main
    assert chat_main.get("min-height") in ("0", "0px"), chat_main

    chat_scroll = rules[".flotilla-chat-scroll"]
    assert chat_scroll.get("overflow-y") == "auto", chat_scroll

    view_src = SESSION_VIEW_TSX.read_text()
    assert 'className="flotilla-session-chat"' in view_src
    assert 'className="flotilla-session-chat-main"' in view_src
    assert "useSessionPanels(" in view_src
    panels = SESSION_VIEW_TSX.parent / "view" / "SessionPanels.tsx"
    assert 'className="flotilla-side"' in panels.read_text()


def test_d2_panel_ui_docs_document_flotilla_side():
    """D2: frontend/docs/panel-ui.md documents .flotilla-side under ## Local classes."""
    doc = PANEL_UI_DOC.read_text()
    section_match = re.search(
        r"^## Local classes\s*$([\s\S]*?)(?=^## |\Z)", doc, flags=re.M
    )
    assert section_match is not None, (
        "Missing '## Local classes' section in frontend/docs/panel-ui.md"
    )
    assert ".flotilla-side" in section_match.group(1)


def test_d3_roadmap_removes_side_panel_scrollbar_bug():
    """D3: docs/roadmap.md no longer lists 'Bug: the session page's side panel shows a scrollbar with nothing to scroll'."""
    roadmap = ROADMAP_DOC.read_text()
    assert ROADMAP_BUG_TITLE not in roadmap
