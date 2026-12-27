"""Tests for specs/tool-cmd-overlap.md D1-D2: tool row truncation and docs cleanup."""

import re

import pytest
from conftest import REPO
from support.frontend_harness import css_blocks, needs_node
from support.frontend_harness import run_react as _run_react

STYLES_CSS = REPO / "frontend" / "src" / "styles.css"
ROADMAP_DOC = REPO / "docs" / "roadmap.md"

ROADMAP_BUG_TEXT = 'Bug: a running tool call\'s command runs under its "running" tag'


def _brace_block(src: str, open_idx: int) -> str:
    """Return the substring from the '{' at open_idx through its matching '}'."""
    depth = 0
    quote: str | None = None
    escaped = False
    for idx in range(open_idx, len(src)):
        ch = src[idx]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[open_idx : idx + 1]
    raise AssertionError("unclosed '{' in TSX source")


def _opening_tag_end(src: str, tag_start: int) -> int:
    """Return the index of the closing '>' of a JSX opening tag starting at tag_start."""
    depth = 0
    quote: str | None = None
    escaped = False
    for idx in range(tag_start, len(src)):
        ch = src[idx]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == ">" and depth == 0:
            return idx
    raise AssertionError("unclosed JSX opening tag")


def _style_objects(fragment: str) -> list[str]:
    """Return every `style={{ ... }}` inner object text inside fragment."""
    styles: list[str] = []
    for match in re.finditer(r"\bstyle\s*=\s*\{\s*\{", fragment):
        outer = _brace_block(fragment, match.end() - 2)
        inner_start = outer.find("{", 1)
        styles.append(_brace_block(outer, inner_start))
    return styles


def _css_rules(css_text: str) -> dict[str, dict[str, str]]:
    """Parse non-nested CSS rule blocks into {normalized_selector: {prop: value}}."""
    rules = {}
    for selector, declarations, _ in css_blocks(css_text):
        rules.setdefault(selector, {}).update({key: value.lower() for key, value in declarations.items()})
    return rules


# ---- D1: ChatItems.tsx ToolGroup truncation & non-shrinking controls


@pytest.fixture(scope="module")
def tool_headers():
    """D1, DT2: expose both rendered collapse headers and extra slots."""
    return _run_react(r"""
const env = makeReactEnv();
const { toBlocks, ChatBlockView } = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const R = env.ReactStub;
env.antdStub.Collapse = ({items,styles}) => R.createElement("div", {styles},
  items.map(i => R.createElement("section", {}, i.label, i.extra, i.children)));
const tool = {kind:"tool",tool:"Bash",input:'{"command":"echo long command"}',id:"t1",
  ts:"2026-12-08T10:00:00.000Z",result:"ok",result_ts:"2026-12-08T10:00:01.000Z",error:false};
const block = toBlocks([tool],0,false)[0];
const tree = env.renderTree(R.createElement(ChatBlockView, {block, sessions:new Set()}));
console.log(JSON.stringify(env.findAll(tree,n=>true).map(n=>({
  style:n.props.style,classes:(n.props.className || "").split(" "),titleStyle:n.props.styles?.title,
  title:n.props.title,text:env.textOf(n)
}))));
""")


@needs_node
def test_tool_group_collapse_headers_constrain_title_overflow(tool_headers):
    """D1: constrain both outer and inner titles and label wrappers."""
    titles = [node["titleStyle"] for node in tool_headers if "titleStyle" in node]
    assert len(titles) == 2
    for style in titles:
        assert style["minWidth"] == 0 and style["overflow"] == "hidden"
    wrappers = [
        node["text"] for node in tool_headers if node.get("style", {}).get("overflow") == "hidden" and node["style"]["minWidth"] == 0
    ]
    assert wrappers == ["1 tool call · Bash1.0 s10:00", "Bashecho long command"]


@needs_node
def test_tool_row_tag_and_extra_do_not_shrink(tool_headers):
    """D1: keep the name tag and the tool metadata from shrinking."""
    tag = next(n for n in tool_headers if "ant-tag" in n["classes"] and n["text"] == "Bash")
    extra = next(n for n in tool_headers if n["text"] == "10:001.0 sok")
    assert tag["style"]["flexShrink"] == extra["style"]["flexShrink"] == 0


@needs_node
def test_tool_row_command_span_truncates_with_flex_room(tool_headers):
    """D1: allow the command summary to truncate within available space."""
    command = next(n for n in tool_headers if n["text"] == "echo long command")
    assert "pk-truncate" in command["classes"]
    assert command["style"]["minWidth"] == 0
    assert command["style"]["flex"] == "1 1 0%"


# ---- D1: styles.css rules


def test_styles_css_constrains_chat_tools_collapse_title_and_extra():
    """D1: frontend/src/styles.css defines .flotilla-chat-tools .ant-collapse-title (min-width: 0; overflow: hidden)
    and .flotilla-chat-tools .ant-collapse-extra (flex-shrink: 0)."""
    rules = _css_rules(STYLES_CSS.read_text())

    title_sel = ".flotilla-chat-tools .ant-collapse-title"
    assert title_sel in rules, f"missing CSS rule {title_sel}"
    assert rules[title_sel].get("min-width") in ("0", "0px"), rules[title_sel]
    assert rules[title_sel].get("overflow") == "hidden", rules[title_sel]

    extra_sel = ".flotilla-chat-tools .ant-collapse-extra"
    assert extra_sel in rules, f"missing CSS rule {extra_sel}"
    assert rules[extra_sel].get("flex-shrink") == "0", rules[extra_sel]


# ---- D2: docs/roadmap.md


def test_roadmap_removes_running_tool_overlap_bug():
    """D2: docs/roadmap.md no longer lists 'Bug: a running tool call\'s command runs under its \"running\" tag'."""
    roadmap_doc = ROADMAP_DOC.read_text()
    assert ROADMAP_BUG_TEXT not in roadmap_doc
