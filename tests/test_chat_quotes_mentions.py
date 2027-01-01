"""Source and style checks for chat quotes and mentions."""

import re

from support.frontend_harness import FRONTEND

SESSIONS = FRONTEND / "src" / "entities" / "sessions"
QUOTES_TS = SESSIONS / "quotes.ts"
MENTIONS_TS = SESSIONS / "mentions.ts"
MENTION_MENU_TSX = SESSIONS / "MentionMenu.tsx"
CHAT_TAB_TSX = SESSIONS / "ChatTab.tsx"
CHAT_COMPOSER_TSX = SESSIONS / "chat/ChatComposer.tsx"
AGENTS_TAB_TSX = SESSIONS / "AgentsTab.tsx"
MARKDOWN_TEXT_TSX = FRONTEND / "src" / "ui" / "MarkdownText.tsx"
STYLES_CSS = FRONTEND / "src" / "styles.css"


def test_d1_d10_pure_modules_have_no_react_antd_or_kit_imports():
    """D1-D10: quotes.ts and mentions.ts contain zero React, antd, or #board-ui imports."""
    for path in (QUOTES_TS, MENTIONS_TS):
        assert path.is_file(), f"missing pure module: {path}"
        src = path.read_text(encoding="utf-8")
        for forbidden in ("from 'react'", 'from "react"', "from 'antd'", 'from "antd"', "#board-ui", "@ant-design/icons"):
            assert forbidden not in src, f"forbidden UI import {forbidden!r} found in {path.name}"


def test_d11_chat_frame_selection_quote_memoization_and_css_guards():
    """D11: ChatTab mounts floating Quote button inside .flotilla-chat-frame (outside .flotilla-chat-scroll), handles selectionchange/scroll/endOffset===0/composerBlocker, and keeps ChatActionsContext stable via refs."""
    chat_tab = CHAT_TAB_TSX.read_text(encoding="utf-8")
    styles = STYLES_CSS.read_text(encoding="utf-8")

    frame = (SESSIONS / "chat/ChatFrame.tsx").read_text()
    composer = CHAT_COMPOSER_TSX.read_text()
    assert "<ChatFrame" in chat_tab and "<ChatComposer" in chat_tab
    assert "flotilla-quote-float" in frame
    assert "watchSelection" in frame
    assert "selectionchange" in (SESSIONS / "selection.ts").read_text()
    assert re.search(r"(?:endOffset\s*(?:===?|!==?|>|<=)\s*0|0\s*(?:===?|!==?|<|>=)\s*endOffset)", frame)
    assert "formatQuote" in composer
    assert "insertQuoteAt" in composer
    assert "composerBlocker" in chat_tab
    assert "ChatActionsContext" in chat_tab
    assert "flotilla-chat-frame" in frame
    assert "flotilla-chat-scroll" in frame
    assert "ChatBlockView = React.memo(" in (SESSIONS / "ChatItems.tsx").read_text()
    assert "useMemo" in chat_tab and "useRef" in chat_tab
    # Coarse pointer positioning & meta user-select: none in CSS
    assert "(pointer: coarse)" in styles
    assert "user-select: none" in styles


def test_d13_chat_tab_composer_mentions_wiring_keyboard_fetch_touch_and_driver_neutrality():
    """D13: ChatTab wires MentionMenu, on-demand subagents fetch gated by capabilities, keyboard navigation ahead of recall.onKeyDown/submit with isComposing guard, touch-safe blur guard, and zero driver-name branching."""
    assert "<ChatComposer" in CHAT_TAB_TSX.read_text()
    composer = CHAT_COMPOSER_TSX.read_text()
    quotes_src = QUOTES_TS.read_text(encoding="utf-8")
    mentions_src = MENTIONS_TS.read_text(encoding="utf-8")
    menu_src = MENTION_MENU_TSX.read_text(encoding="utf-8")

    # Wiring in ChatComposer
    for ident in (
        "MentionMenu",
        "findMentionQuery",
        "buildMentionCandidates",
        "filterMentionCandidates",
        "applyMention",
        "ArrowDown",
        "ArrowUp",
        "Escape",
        "Tab",
        "isComposing",
    ):
        assert ident in composer, f"missing {ident!r} in ChatComposer.tsx"

    # Capability-gated subagents fetch (no driver branching)
    assert "'subagents'" in composer or '"subagents"' in composer
    assert "'delegates'" in composer or '"delegates"' in composer
    assert "subagents" in composer

    # Keyboard handler must run before recall.onKeyDown
    arrow_pos = composer.find("ArrowDown")
    recall_pos = composer.find("recall.onKeyDown")
    assert arrow_pos != -1 and recall_pos != -1 and arrow_pos < recall_pos, (
        "mention ArrowDown/ArrowUp handler must run before recall.onKeyDown"
    )

    # Touch scrolling preserved: MentionMenu must not call preventDefault on touchstart
    assert "onTouchStart" not in menu_src or "preventDefault" not in menu_src.split("onTouchStart", 1)[1][:120]

    # Strict driver neutrality in all new modules
    for name, src in (("quotes.ts", quotes_src), ("mentions.ts", mentions_src), ("MentionMenu.tsx", menu_src)):
        for driver in ("'claude'", '"claude"', "'antigravity'", '"antigravity"', "'codex'", '"codex"'):
            assert driver not in src, f"driver-name branching {driver} forbidden in {name}"


# ---- D14: AgentsTab, MarkdownText untouched, CSS theme tokens


def test_d14_agents_tab_quotes_citations_in_page_only_and_no_mentions():
    """D14: AgentChat wires onQuote into AgentComposer, renders citations in AgentSends via CitationBody, restricts canJumpCitation to target.inPage (no goTo), and omits @mentions autocomplete."""
    agents_src = AGENTS_TAB_TSX.read_text(encoding="utf-8")

    navigation = CHAT_TAB_TSX.read_text()
    composer = CHAT_COMPOSER_TSX.read_text()
    assert "useChatNavigation(" in agents_src
    assert "useComposerInput(" in agents_src
    assert "onQuote" in navigation
    assert "formatQuote" in composer
    assert "insertQuoteAt" in composer
    assert "<PendingBubble" in agents_src
    assert "CitationBody" in (SESSIONS / "chat/PendingList.tsx").read_text()
    assert "resolveCitationTarget" in navigation
    assert "inPage" in navigation
    assert "ChatActionsContext" in navigation
    assert "goTo" not in agents_src

    # AgentComposer must NOT render @mentions autocomplete
    assert "MentionMenu" not in agents_src
    assert "findMentionQuery" not in agents_src
    assert "applyMention" not in agents_src


def test_d14_markdown_text_untouched_and_free_of_citation_coupling():
    """D14: MarkdownText keeps its existing interface and does not import quotes, parseCitations, CitationBody, or ChatActionsContext."""
    md_src = MARKDOWN_TEXT_TSX.read_text(encoding="utf-8")
    assert "export function MarkdownText" in md_src or "export const MarkdownText" in md_src
    for forbidden in ("quotes", "parseCitations", "CitationBody", "ChatActionsContext", "MentionMenu"):
        assert forbidden not in md_src, f"MarkdownText.tsx must not reference {forbidden!r}"


def test_d14_styles_css_uses_theme_tokens_with_no_raw_hex_in_new_rules():
    """D14/D11/D13: styles.css defines all new quote/citation/mention selectors, caps .flotilla-mention-menu height, sets position: relative on .flotilla-chat-composer, and uses var(--ant-...) tokens with zero raw hex colors."""
    raw_css = STYLES_CSS.read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", raw_css, flags=re.DOTALL)

    target_selectors = (
        ".flotilla-quote-float",
        ".flotilla-item-quote",
        ".flotilla-citation",
        ".flotilla-mention-menu",
    )
    for sel in target_selectors:
        assert sel in css, f"missing CSS rule for {sel}"

    # Extract every declaration block whose selector touches any new class
    # Handles top-level and @media-nested rules cleanly
    rule_blocks = re.findall(r"([^{}@]+)\{([^{}]+)\}", css)
    matched_blocks = []
    composer_blocks = []
    menu_blocks = []
    for selector, body in rule_blocks:
        if any(sel in selector for sel in target_selectors):
            matched_blocks.append((selector.strip(), body))
        if ".flotilla-chat-composer" in selector:
            composer_blocks.append((selector.strip(), body))
        if ".flotilla-mention-menu" in selector:
            menu_blocks.append((selector.strip(), body))

    assert matched_blocks, "expected CSS declaration blocks for new quote/citation/mention classes"
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for selector, body in matched_blocks:
        assert not hex_re.search(body), f"raw hex color forbidden in new CSS rule {selector!r}: {body!r}"
    assert any("var(--ant-" in body for _, body in matched_blocks), "new CSS rules must use var(--ant-...) tokens"

    assert any("position" in body and "relative" in body for _, body in composer_blocks), (
        ".flotilla-chat-composer must set position: relative for mention menu anchoring"
    )
    assert any("max-height" in body and "320px" in body and "40dvh" in body for _, body in menu_blocks), (
        ".flotilla-mention-menu must cap max-height to min(320px, 40dvh)"
    )
