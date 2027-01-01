"""Test Mermaid rendering, viewport controls and lazy loading."""

import json
import math
import re

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from support.frontend_harness import FRONTEND, needs_browser, needs_node, run_browser, run_pure

MERMAID_UTILS_TS = FRONTEND / "src" / "ui" / "mermaidUtils.ts"


# Exact ECMAScript WhiteSpace + LineTerminator class (matches V8 String.prototype.trim and /\s+/).
_JS_WS_CHARS = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_WS_RE = re.compile(f"[{re.escape(_JS_WS_CHARS)}]+")
_UNICODE_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=260)


def _js_trim(value: str) -> str:
    return value.strip(_JS_WS_CHARS)


def _expected_format_mermaid_error(kind: str, raw: object) -> str:
    prefix = "Mermaid diagram could not be rendered"
    if kind == "error":
        text = str(raw)
    elif kind == "string":
        text = str(raw)
    else:
        return prefix
    lines = re.split(r"\r\n?|\n", text)
    first_non_blank = next((line for line in lines if len(_js_trim(line)) > 0), None)
    if first_non_blank is None:
        return prefix
    collapsed = _js_trim(_JS_WS_RE.sub(" ", first_non_blank))
    if not collapsed:
        return prefix
    if len(collapsed) > 160:
        collapsed = collapsed[:160] + "…"
    return f"{prefix}: {collapsed}"


def _run_mermaid_utils(body: str, args: dict | None = None):
    """Keep Mermaid imports out of the lazy-loading utilities."""
    return run_pure(MERMAID_UTILS_TS, body, args, tz=None, mermaid=True)


# ---- D1: Static production chunk split


@pytest.mark.xdist_group("phone-browser")
@needs_node
def test_d1_static_chunk_split():
    """D1: Production build splits renderMermaid/mermaid out of entry, MarkdownRenderer, and highlightCode chunks."""
    # conftest prepares the production bundle before both static checks.
    dist = FRONTEND / "dist"
    assets = dist / "assets"
    assert assets.is_dir(), f"missing built assets dir: {assets}"

    index_chunks = sorted(assets.glob("index-*.js"))
    md_chunks = sorted(assets.glob("MarkdownRenderer-*.js"))
    hl_chunks = sorted(assets.glob("highlightCode-*.js"))
    mermaid_chunks = sorted(assets.glob("renderMermaid-*.js"))

    assert index_chunks, "expected built dist/assets/index-*.js"
    assert md_chunks, "expected built dist/assets/MarkdownRenderer-*.js"
    assert hl_chunks, "expected built dist/assets/highlightCode-*.js"
    assert mermaid_chunks, f"expected lazy dist/assets/renderMermaid-*.js chunk; found: {[p.name for p in sorted(assets.glob('*.js'))]}"

    static_mermaid_import = re.compile(
        r"""\bimport\s*(?:[^;'"]*?\sfrom\s*)?["']\.\/(?:renderMermaid|mermaid)[^"']*["']""",
        re.IGNORECASE,
    )
    mermaid_bundle_markers = ("mermaidAPI", "suppressErrorRendering")

    for chunk in [*index_chunks, *md_chunks, *hl_chunks]:
        text = chunk.read_text(encoding="utf-8")
        assert not static_mermaid_import.search(text), f"{chunk.name} statically imports Mermaid chunk"
        for marker in mermaid_bundle_markers:
            assert marker not in text, f"{chunk.name} bundles Mermaid library code ({marker})"

    index_html = (dist / "index.html").read_text(encoding="utf-8")
    preload_tags = re.findall(r"<link\b[^>]*>", index_html, flags=re.IGNORECASE)
    for tag in preload_tags:
        if "modulepreload" in tag.lower():
            assert not re.search(r"renderMermaid|mermaid", tag, flags=re.IGNORECASE), f"dist/index.html preloads Mermaid chunk: {tag}"


# ---- D11: Pure utility properties (Hypothesis)

_MERMAID_CASE_STRAT = st.builds(
    lambda pre, flags, post: pre + "".join(ch.upper() if up else ch for ch, up in zip("mermaid", flags)) + post,
    st.text(alphabet=" \t\n\r\u00a0\u2003", max_size=4),
    st.lists(st.booleans(), min_size=7, max_size=7),
    st.text(alphabet=" \t\n\r\u00a0\u2003", max_size=4),
)


@needs_node
@example(lang="mermaid")
@example(lang="Mermaid")
@example(lang="  MERMAID \t\n")
@example(lang="mermaidjs")
@example(lang="")
@given(lang=st.one_of(_UNICODE_TEXT, _MERMAID_CASE_STRAT))
def test_d11_is_mermaid_language_property(lang: str):
    """D11: isMermaidLanguage(lang) returns true iff lang.trim().toLowerCase() === 'mermaid'."""
    actual = _run_mermaid_utils(
        "console.log(JSON.stringify(M.isMermaidLanguage(ARGS.lang)));",
        {"lang": lang},
    )
    expected = _js_trim(lang).lower() == "mermaid"
    assert actual is expected, f"isMermaidLanguage({lang!r}) -> {actual!r}, expected {expected!r}"


@needs_node
@example(code="flowchart TD\n  A --> B\n", closed=True, unfinished=False)
@example(code="   \n\t\r  ", closed=True, unfinished=False)
@example(code="flowchart TD\n  A --> B\n", closed=False, unfinished=False)
@example(code="flowchart TD\n  A --> B\n", closed=True, unfinished=True)
@given(
    code=st.one_of(
        _UNICODE_TEXT,
        st.text(alphabet=" \t\n\r\u00a0\u2003", max_size=12),
        st.just("flowchart TD\n  A --> B\n"),
    ),
    closed=st.booleans(),
    unfinished=st.booleans(),
)
def test_d11_should_render_mermaid_property(code: str, closed: bool, unfinished: bool):
    """D11: shouldRenderMermaid(code, closed, unfinished) iff closed && !unfinished && code.trim().length > 0."""
    actual = _run_mermaid_utils(
        "console.log(JSON.stringify(M.shouldRenderMermaid(ARGS.code, ARGS.closed, ARGS.unfinished)));",
        {"code": code, "closed": closed, "unfinished": unfinished},
    )
    expected = bool(closed and (not unfinished) and len(_js_trim(code)) > 0)
    assert actual is expected, f"shouldRenderMermaid({code!r}, {closed!r}, {unfinished!r}) -> {actual!r}, expected {expected!r}"


_ERROR_TEXT_STRAT = st.one_of(
    _UNICODE_TEXT,
    st.text(alphabet=" \t\n\r\f\v\u00a0", max_size=16),
    st.builds(lambda a, b: f"\n  \n\r\n{a}\n{b}", _UNICODE_TEXT, _UNICODE_TEXT),
    st.text(alphabet="abc \t\n🔥✅", min_size=165, max_size=240),
)

_ERROR_INPUT_STRAT = st.one_of(
    st.tuples(st.just("error"), _ERROR_TEXT_STRAT),
    st.tuples(st.just("string"), _ERROR_TEXT_STRAT),
    st.tuples(st.just("null"), st.none()),
    st.tuples(st.just("undefined"), st.none()),
    st.tuples(
        st.just("object"),
        st.dictionaries(
            st.sampled_from(["message", "code", "detail"]),
            st.text(alphabet="abc123 ", max_size=30),
            max_size=3,
        ),
    ),
    st.tuples(st.just("number"), st.integers(-1000, 1000)),
)


@needs_node
@example(case=("null", None))
@example(case=("undefined", None))
@example(case=("object", {"message": "plain object message"}))
@example(case=("error", ""))
@example(case=("error", "  \n\r\n  Parse   error\tline 1 \nline 2"))
@example(case=("string", "🔥" * 170))
@example(case=("string", "Parse\u0085error"))
@given(case=_ERROR_INPUT_STRAT)
def test_d11_format_mermaid_error_property(case: tuple[str, object]):
    """D11: formatMermaidError returns single-line bounded message for arbitrary Errors, strings, null/undefined/objects."""
    kind, raw = case
    actual = _run_mermaid_utils(
        """
        let input;
        if (ARGS.kind === "error") input = new Error(ARGS.raw);
        else if (ARGS.kind === "string") input = ARGS.raw;
        else if (ARGS.kind === "null") input = null;
        else if (ARGS.kind === "undefined") input = undefined;
        else input = ARGS.raw;
        console.log(JSON.stringify(M.formatMermaidError(input)));
        """,
        {"kind": kind, "raw": raw},
    )
    prefix = "Mermaid diagram could not be rendered"
    assert isinstance(actual, str) and len(actual) > 0
    assert "\n" not in actual and "\r" not in actual
    assert actual.startswith(prefix)
    if actual != prefix:
        assert actual.startswith(f"{prefix}: ")
        detail = actual[len(prefix) + 2 :]
        assert len(detail) <= 161
    expected = _expected_format_mermaid_error(kind, raw)
    assert actual == expected, f"formatMermaidError({case!r}) -> {actual!r}, expected {expected!r}"


def _clean_decimal_str(whole: int, frac: int | None) -> str:
    if frac is None or frac == 0:
        return str(whole)
    return f"{whole}.{str(frac).rstrip('0')}"


_POS_DIM = st.builds(
    _clean_decimal_str,
    st.integers(1, 5000),
    st.one_of(st.none(), st.integers(1, 999)),
)
_SIGNED_DIM = st.builds(
    lambda sign, whole, frac: ("-" if sign and (whole or frac) else "") + _clean_decimal_str(whole, frac),
    st.booleans(),
    st.integers(0, 500),
    st.one_of(st.none(), st.integers(1, 99)),
)
_INNER_SVG = st.one_of(
    st.just('<g><rect width="100%" height="20"/><text>Hello</text></g></svg>'),
    st.just('<g><svg width="100%" viewBox="0 0 10 10"><path d="M0 0"/></svg></g></svg>'),
    st.builds(
        lambda label: f'<style>.node{{fill:#fff}}</style><g data-label="{label}"><rect width="100%"/></g></svg>',
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-", max_size=40),
    ),
)


@needs_node
@example(
    min_x="-8",
    min_y="-8",
    width="1240.5",
    height="320",
    width_first=True,
    style_variant="max_and_bg",
    inner='<g><rect width="100%" height="10"/></g></svg>',
)
@given(
    min_x=_SIGNED_DIM,
    min_y=_SIGNED_DIM,
    width=_POS_DIM,
    height=_POS_DIM,
    width_first=st.booleans(),
    style_variant=st.sampled_from(["none", "max_only", "max_and_bg", "bg_and_max"]),
    inner=_INNER_SVG,
)
def test_d11_normalize_mermaid_svg_width_rewrites_positive_viewbox(
    min_x: str,
    min_y: str,
    width: str,
    height: str,
    width_first: bool,
    style_variant: str,
    inner: str,
):
    """D11: normalizeMermaidSvgWidth rewrites opening width='100%' to viewBox width, strips max-width, preserves inner SVG."""
    attrs = [f'id="flotilla-mermaid-1"']
    if width_first:
        attrs.extend(['width="100%"', f'viewBox="{min_x} {min_y} {width} {height}"'])
    else:
        attrs.extend([f'viewBox="{min_x} {min_y} {width} {height}"', 'width="100%"'])
    if style_variant == "max_only":
        attrs.append('style="max-width: 100%;"')
    elif style_variant == "max_and_bg":
        attrs.append('style="max-width: 800px; background-color: transparent;"')
    elif style_variant == "bg_and_max":
        attrs.append('style="background-color: transparent; max-width: 800px"')
    svg = f"<svg {' '.join(attrs)}>{inner}"

    actual = _run_mermaid_utils(
        "console.log(JSON.stringify(M.normalizeMermaidSvgWidth(ARGS.svg)));",
        {"svg": svg},
    )
    gt = actual.index(">")
    open_tag, tail = actual[: gt + 1], actual[gt + 1 :]
    assert f'width="{width}"' in open_tag, f"expected width={width!r} in {open_tag!r}"
    assert 'width="100%"' not in open_tag, f"width='100%' remained in {open_tag!r}"
    assert "max-width:" not in open_tag, f"max-width remained in {open_tag!r}"
    if style_variant in ("max_and_bg", "bg_and_max"):
        assert "background-color: transparent" in open_tag, f"other style lost in {open_tag!r}"
    assert tail == inner, f"inner SVG payload mutated: {tail!r} != {inner!r}"


@needs_node
@example(svg='<svg id="m1" width="640" viewBox="0 0 640 300"><g/></svg>')
@example(svg='<svg id="m2" width="100%"><g/></svg>')
@example(svg='<svg id="m3" width="100%" viewBox="0 0 0 300"><g/></svg>')
@example(svg='<svg id="m4" width="100%" viewBox="0 0 -120 300"><g/></svg>')
@example(svg="<div>not an svg</div>")
@given(
    svg=st.one_of(
        st.builds(
            lambda w, h, inner: f'<svg id="m" width="{w}" viewBox="0 0 {w} {h}">{inner}',
            _POS_DIM,
            _POS_DIM,
            _INNER_SVG,
        ),
        st.builds(
            lambda inner: f'<svg id="m" viewBox="0 0 400 200">{inner}',
            _INNER_SVG,
        ),
        st.builds(
            lambda inner: f'<svg id="m" width="100%">{inner}',
            _INNER_SVG,
        ),
        st.builds(
            lambda bad_w, inner: f'<svg id="m" width="100%" viewBox="0 0 {bad_w} 200">{inner}',
            st.sampled_from(["0", "-1", "-45.5", "NaN", "Infinity"]),
            _INNER_SVG,
        ),
    )
)
def test_d11_normalize_mermaid_svg_width_unchanged_when_inapplicable(svg: str):
    """D11: normalizeMermaidSvgWidth returns svg unchanged when width='100%' is absent or viewBox is missing/non-positive."""
    actual = _run_mermaid_utils(
        "console.log(JSON.stringify(M.normalizeMermaidSvgWidth(ARGS.svg)));",
        {"svg": svg},
    )
    assert actual == svg


# ---- Chromium chat smoke tests


@pytest.fixture(scope="module")
def mermaid_browser_report(tmp_path_factory):
    """Run frontend/e2e/mermaid-diagrams.mjs once in Chromium and return per-scenario outcomes."""
    out_dir = tmp_path_factory.mktemp("mermaid_browser")
    report_path = out_dir / "report.json"
    result = run_browser("mermaid-diagrams", out_dir, f"--report={report_path}", "--allow-failures", timeout=360)
    assert report_path.is_file(), f"harness wrote no report:\n{result.stdout}\n{result.stderr}"
    return json.loads(report_path.read_text(encoding="utf-8"))["scenarios"]


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.browser
@needs_browser
@pytest.mark.parametrize(
    "scenario",
    [
        "d1_on_demand_load",
        "d4_strict_xss",
        "d8_invalid_syntax_fallback",
        "viewport",
    ],
)
def test_mermaid_scenario(mermaid_browser_report, scenario):
    """Check lazy loading, strict XSS filtering, syntax fallback and viewport controls."""
    entry = mermaid_browser_report.get(scenario)
    assert entry is not None, f"missing scenario {scenario} in report"
    assert entry["ok"], f"[{scenario}]\n{entry['error']}"


def _enc_num(value: float | None):
    if value is None:
        return None
    if math.isnan(value):
        return "__NaN__"
    if math.isinf(value):
        return "__Inf__" if value > 0 else "__-Inf__"
    return value


_JS_REVIVE_HELPERS = r"""
const revive = (v) =>
  v === "__NaN__" ? NaN : v === "__Inf__" ? Infinity : v === "__-Inf__" ? -Infinity : v;
"""

_ANY_JS_FLOAT = st.one_of(
    st.floats(allow_nan=True, allow_infinity=True),
    st.floats(-10.0, 10.0, allow_nan=False, allow_infinity=False),
    st.sampled_from([float("nan"), float("inf"), float("-inf"), -5.0, -0.0, 0.0, 0.25, 0.8, 1.0, 1.25, 4.0, 99.0]),
)


@needs_node
@example(scale=0.25)
@example(scale=0.8)
@example(scale=1.0)
@example(scale=1.25)
@example(scale=4.0)
@example(scale=0.0)
@example(scale=-5.0)
@example(scale=99.0)
@example(scale=float("nan"))
@example(scale=float("inf"))
@example(scale=float("-inf"))
@given(scale=_ANY_JS_FLOAT)
def test_pz_d1_format_zoom_percent_property(scale: float):
    """Pan-zoom D1: formatZoomPercent formats clamped scale as a rounded integer percentage string."""
    actual = _run_mermaid_utils(
        _JS_REVIVE_HELPERS
        + """
        console.log(JSON.stringify(M.formatZoomPercent(revive(ARGS.scale))));
        """,
        {"scale": _enc_num(scale)},
    )
    assert isinstance(actual, str)
    assert re.fullmatch(r"\d+%", actual), f"unexpected formatZoomPercent output: {actual!r}"
    c = min(4.0, max(0.25, scale)) if math.isfinite(scale) else 1.0
    expected = f"{math.floor(c * 100.0 + 0.5)}%"
    assert actual == expected
    assert 25 <= int(actual[:-1]) <= 400


# ---- Pan-zoom D7: Expected dependencies and bundle split

_EXPECTED_FRONTEND_DEPS = {
    "@ant-design/icons",
    "@dnd-kit/core",
    "@dnd-kit/sortable",
    "@dnd-kit/utilities",
    "@fontsource-variable/inter",
    "@fontsource-variable/jetbrains-mono",
    "@tanstack/react-query",
    "antd",
    "highlight.js",
    "mermaid",
    "openapi-fetch",
    "react",
    "react-dom",
    "react-markdown",
    "react-zoom-pan-pinch",
    "recharts",
    "remark-gfm",
}
_EXPECTED_FRONTEND_DEV_DEPS = {
    "@eslint/js",
    "@testing-library/react",
    "@types/node",
    "@types/react",
    "@types/react-dom",
    "@vitejs/plugin-react",
    "eslint",
    "eslint-config-prettier",
    "eslint-plugin-react-hooks",
    "globals",
    "jsdom",
    "openapi-typescript",
    "prettier",
    "typescript",
    "typescript-eslint",
    "vite",
    "vitest",
}


@pytest.mark.xdist_group("phone-browser")
@needs_node
def test_pz_d7_bundle_split_and_zero_new_deps():
    """Pan-zoom D7: Keep direct dependencies pinned to the board inventory and renderMermaid lazy."""
    pkg = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
    assert set(pkg.get("dependencies", {}).keys()) == _EXPECTED_FRONTEND_DEPS
    assert set(pkg.get("devDependencies", {}).keys()) == _EXPECTED_FRONTEND_DEV_DEPS
    test_d1_static_chunk_split()
