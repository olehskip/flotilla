"""Check Needs me SPA routing, lazy loading, styles and documentation."""

import re

from conftest import REPO
from inproc_fixtures import inproc as inproc
from support.frontend_harness import FRONTEND, css_blocks

SRC = FRONTEND / "src"
SHELL_TSX = SRC / "app" / "Shell.tsx"
NEEDS_ME_TS = SRC / "entities" / "notify" / "needsMe.ts"
NEEDS_ME_PAGE_TSX = SRC / "entities" / "notify" / "NeedsMePage.tsx"
STYLES_CSS = SRC / "styles.css"


def test_d2_shell_pages_maps_needs_me_lazily():
    """D2: Shell.tsx maps PAGES['needs-me'] to a lazy-loaded NeedsMePage and does not statically import NeedsMePage."""
    src = SHELL_TSX.read_text(encoding="utf-8")
    assert not re.search(
        r"^\s*import\s+.*from\s+['\"][^'\"]*NeedsMePage['\"]",
        src,
        flags=re.MULTILINE,
    ), "Shell.tsx must not statically import NeedsMePage"
    assert re.search(
        r"['\"]needs-me['\"]\s*:\s*(?:page\(\s*['\"]NeedsMePage['\"]\s*,\s*\(\)\s*=>\s*import\(\s*['\"]\.\./entities/notify/NeedsMePage['\"]\s*\)\s*\)|lazy\([\s\S]*?import\(\s*['\"]\.\./entities/notify/NeedsMePage['\"]\s*\))",
        src,
    ), "Shell.tsx PAGES must map 'needs-me' lazily to ../entities/notify/NeedsMePage"


def test_d2_serve_spa_fallback_for_needs_me(inproc):
    """D2: GET /needs-me on flotilla serve returns built index.html when authenticated."""
    inproc.start_server()
    status, headers, body = inproc.http("/needs-me")
    assert (status, headers.get_content_type(), body.decode()) == (
        200,
        "text/html",
        inproc.index_html,
    )


def test_d11_css_uses_theme_vars_only_and_wraps_responsively():
    """D11: .flotilla-needs-me-* CSS classes exist, use Ant Design theme CSS variables only (no hardcoded hex/rgb), and support wrapping."""
    css_text = STYLES_CSS.read_text(encoding="utf-8")
    blocks = [
        (sel, decls, body)
        for sel, decls, body in css_blocks(css_text)
        if ".flotilla-needs-me-" in sel
    ]
    assert blocks, "styles.css must define .flotilla-needs-me-* classes"

    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    rgb_re = re.compile(r"\brgba?\s*\(", re.IGNORECASE)
    for sel, decls, _ in blocks:
        for prop, val in decls.items():
            assert not hex_re.search(val), (
                f"Hardcoded hex color in {sel} ({prop}: {val})"
            )
            assert not rgb_re.search(val), (
                f"Hardcoded rgb/rgba color in {sel} ({prop}: {val})"
            )
            if (
                any(tok in prop for tok in ("color", "background", "border"))
                and "var(" in val
            ):
                assert "var(--ant-" in val, (
                    f"Non-Ant CSS variable in {sel} ({prop}: {val})"
                )

    assert any(
        "var(--ant-" in val for _, decls, _ in blocks for val in decls.values()
    ), (
        ".flotilla-needs-me-* styles should use Ant Design theme CSS variables (var(--ant-...))"
    )


def _strip_ts_comments(src: str) -> str:
    """Remove // and /* */ comments outside string literals."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    out.append(src[i : i + 2])
                    i += 2
                    continue
                out.append(src[i])
                if src[i] == quote:
                    i += 1
                    break
                i += 1
        elif src.startswith("//", i):
            nl = src.find("\n", i)
            i = n if nl < 0 else nl
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def test_d11_no_long_dashes_in_new_ui_and_docs_updated():
    """D11: No long dashes in NeedsMePage.tsx / needsMe.ts UI strings or added doc sections; docs/behaviour.md, docs/design.md, and frontend/docs/panel-ui.md document Needs me."""
    for path in (NEEDS_ME_TS, NEEDS_ME_PAGE_TSX):
        code = _strip_ts_comments(path.read_text(encoding="utf-8"))
        assert "\u2014" not in code and "\u2013" not in code, (
            f"Long dash found in {path.relative_to(REPO)}"
        )

    doc_paths = [
        REPO / "docs" / "behaviour.md",
        REPO / "docs" / "design.md",
        FRONTEND / "docs" / "panel-ui.md",
    ]
    combined_needs_me_lines: list[str] = []
    for doc in doc_paths:
        text = doc.read_text(encoding="utf-8")
        assert "/needs-me" in text, f"{doc.relative_to(REPO)} must document /needs-me"
        assert "Needs me" in text, f"{doc.relative_to(REPO)} must document Needs me"
        # Check every paragraph mentioning Needs me or /needs-me has no long dashes
        paragraphs = re.split(r"\n\s*\n", text)
        matching = [p for p in paragraphs if "/needs-me" in p or "Needs me" in p]
        assert matching, f"{doc.relative_to(REPO)} has no Needs me paragraph"
        for para in matching:
            assert "\u2014" not in para and "\u2013" not in para, (
                f"Long dash found in Needs me doc section of {doc.relative_to(REPO)}: {para!r}"
            )
            combined_needs_me_lines.append(para)

    joined = "\n".join(combined_needs_me_lines).lower()
    for term in ("badge", "filter", "tracked run", "mark all read", "show handled"):
        assert term in joined, f"Docs for Needs me should mention {term!r}"
