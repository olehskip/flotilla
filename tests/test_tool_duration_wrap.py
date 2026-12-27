"""Tests for tool-call duration wrapping fix (D1, D2)."""

import re

from conftest import REPO
from test_session_side_scroll import css_rules

CHAT_ITEMS_TSX = REPO / "frontend" / "src" / "entities" / "sessions" / "ChatItems.tsx"
STYLES_CSS = REPO / "frontend" / "src" / "styles.css"
PANEL_UI_DOC = REPO / "frontend" / "docs" / "panel-ui.md"
ROADMAP_DOC = REPO / "docs" / "roadmap.md"


def test_d1_chat_items_uses_flotilla_tool_duration_class():
    """D1: ToolCalls inner items' extra duration span uses class .flotilla-tool-duration."""
    src = CHAT_ITEMS_TSX.read_text()
    calls_match = re.search(
        r"function\s+ToolCalls\b([\s\S]*?)(?=\n(?:export\s+)?function\s+|\Z)",
        src,
    )
    assert calls_match is not None, "ToolCalls component not found in ChatItems.tsx"
    calls_body = calls_match.group(1)

    extra_match = re.search(r"\bextra:\s*\(([\s\S]*?)\),\s*\n\s*children:", calls_body)
    assert extra_match is not None, "ToolCalls inner items' extra block not found"
    extra_body = extra_match.group(1)

    span_match = re.search(
        r"<span\b([^>]*)>[\s\S]*?\{toolDuration\(tool\)\}[\s\S]*?</span>",
        extra_body,
    )
    assert span_match is not None, (
        "Duration span rendering {toolDuration(tool)} not found in ToolCalls extra"
    )
    attrs = span_match.group(1)
    class_match = re.search(
        r"""className\s*=\s*(?:"([^"]*)"|'([^']*)'|\{`([^`]*)`\})""", attrs
    )
    assert class_match is not None, (
        f"className not found on tool duration span: {attrs!r}"
    )
    class_tokens = (
        class_match.group(1) or class_match.group(2) or class_match.group(3) or ""
    ).split()
    assert "flotilla-tool-duration" in class_tokens, (
        f"Expected 'flotilla-tool-duration' in tool duration span classes, got {class_tokens}"
    )


def test_d1_styles_css_defines_flotilla_tool_duration():
    """D1: .flotilla-tool-duration keeps durations on one right-aligned tabular line >= 7ch wide."""
    decls = css_rules(STYLES_CSS.read_text()).get(".flotilla-tool-duration")
    assert decls, ".flotilla-tool-duration rule not found in frontend/src/styles.css"
    assert decls.get("white-space") == "nowrap", decls
    assert decls.get("text-align") == "right", decls
    assert decls.get("font-variant-numeric") == "tabular-nums", decls
    assert decls.get("display") == "inline-block", decls

    min_width = decls.get("min-width", "")
    width_match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)ch", min_width)
    assert width_match is not None and float(width_match.group(1)) >= 7.0, (
        f"Expected min-width >= 7ch on .flotilla-tool-duration, got {min_width!r}"
    )


def test_d1_panel_ui_docs_document_flotilla_tool_duration():
    """D1: frontend/docs/panel-ui.md documents .flotilla-tool-duration under ## Local classes."""
    doc = PANEL_UI_DOC.read_text()
    section_match = re.search(
        r"^## Local classes\s*$([\s\S]*?)(?=^## |\Z)", doc, flags=re.M
    )
    assert section_match is not None, (
        "Missing '## Local classes' section in frontend/docs/panel-ui.md"
    )
    assert ".flotilla-tool-duration" in section_match.group(1)


def test_d2_roadmap_removes_tool_duration_wrap_bug():
    """D2: docs/roadmap.md no longer lists 'Bug: a tool call's duration wraps'."""
    roadmap = ROADMAP_DOC.read_text()
    assert "Bug: a tool call's duration wraps" not in roadmap
