"""Tests for specs/delegate-times.md (DT1-DT3): sub-0.1 s formatting, ToolGroup header layout/timing, and ChatTime/ThinkingBlock."""

import json
import os
import re
import shutil
import subprocess

import pytest
from board_ui_loader import BOARD_UI_LOADER
from conftest import REPO
from test_sessions_table import NODE_PREAMBLE, TS_DIR
from test_tool_cmd_overlap import _opening_tag_end, _style_objects, tool_headers  # noqa: F401

FRONTEND = REPO / "frontend"
SESSIONS = FRONTEND / "src" / "entities" / "sessions"
CHAT_ITEMS = SESSIONS / "ChatItems.tsx"
CHAT_TIME = SESSIONS / "ChatTime.tsx"
THINKING_BLOCK = SESSIONS / "ThinkingBlock.tsx"
LIVE_BUBBLE = SESSIONS / "LiveBubble.tsx"
AGENTS_TAB = SESSIONS / "AgentsTab.tsx"
STYLES_CSS = FRONTEND / "src" / "styles.css"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _run_node(body: str, args: dict | None = None, *, with_board_ui: bool = False):
    preamble = NODE_PREAMBLE.replace(", globalThis: undefined", "") + ("\n" + BOARD_UI_LOADER if with_board_ui else "")
    script = (
        f"const CHAT_ITEMS = {json.dumps(str(CHAT_ITEMS))};\n"
        f"const CHAT_TIME = {json.dumps(str(CHAT_TIME))};\n"
        f"const THINKING_BLOCK = {json.dumps(str(THINKING_BLOCK))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + preamble
        + "\n"
        + body
    )
    env = {**os.environ, "TZ": "UTC"}
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(FRONTEND),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _tool(
    tool: str,
    input_obj: dict | str,
    *,
    ts: str = "2026-12-08T10:00:00.000Z",
    result: str | None = "ok",
    result_ts: str | None = "2026-12-08T10:00:01.000Z",
    error: bool = False,
    uid: str = "t1",
) -> dict:
    raw_input = input_obj if isinstance(input_obj, str) else json.dumps(input_obj)
    return {
        "kind": "tool",
        "ts": ts,
        "tool": tool,
        "input": raw_input,
        "result": result,
        "result_ts": result_ts,
        "error": error,
        "id": uid,
    }


def _has_prop(obj_text: str, name: str, value_pattern: str) -> bool:
    return bool(
        re.search(rf"\b{re.escape(name)}\s*:\s*(?:{value_pattern})(?=[,\s}}\];]|$)", obj_text)
    )


def _matching_flex_close(src: str, open_start: int) -> int:
    """Return the index of the matching '</Flex>' for the '<Flex' starting at open_start."""
    depth = 0
    for match in re.finditer(r"<Flex\b[^>]*?(/?)>|</Flex>", src[open_start:]):
        token = match.group(0)
        if token.startswith("</"):
            depth -= 1
            if depth == 0:
                return open_start + match.start()
        elif match.group(1) != "/":
            depth += 1
    raise AssertionError("unclosed <Flex> in JSX")


@needs_node
def test_dt2_group_summary_running_and_completed_counts():
    """DT2: groupSummary shows the first running tool's summary, or call count and tools sorted by count descending without duration."""
    body = r"""
const mod = loadModule(CHAT_ITEMS);
if (typeof mod.groupSummary !== "function") {
  throw new Error("groupSummary is not exported from ChatItems.tsx");
}
console.log(JSON.stringify(ARGS.cases.map((tools) => mod.groupSummary(tools))));
"""
    cases = [
        # Single running tool
        [_tool("Bash", {"command": "git status"}, result=None, result_ts=None)],
        # Completed tool followed by running tool -> picks the running tool
        [
            _tool("Read", {"file_path": "/a.py"}, result="contents", uid="t1"),
            _tool("Grep", {"pattern": "needle"}, result=None, result_ts=None, uid="t2"),
        ],
        # Single completed tool
        [_tool("Read", {"file_path": "/a.py"}, result="contents")],
        # Single completed tool with empty result and null result_ts
        [_tool("Read", {"file_path": "/a.py"}, result="", result_ts=None)],
        # Multiple completed tools sorted by count descending (Bash x3, Read x2, Grep x1)
        [
            _tool("Read", {"file_path": "/1.py"}, uid="t1"),
            _tool("Bash", {"command": "ls"}, uid="t2"),
            _tool("Grep", {"pattern": "x"}, uid="t3"),
            _tool("Bash", {"command": "pwd"}, uid="t4"),
            _tool("Read", {"file_path": "/2.py"}, uid="t5"),
            _tool("Bash", {"command": "date"}, uid="t6"),
        ],
    ]
    got = _run_node(body, {"cases": cases})
    assert got == [
        "running Bash: git status",
        "running Grep: needle",
        "1 tool call · Read",
        "1 tool call · Read",
        "6 tool calls · Bash ×3, Read ×2, Grep",
    ]


@needs_node
def test_dt1_dt2_group_duration_sub_50ms_real_and_null_cases():
    """DT1, DT2: groupDuration returns null for running/mixed/null-result_ts groups, '<0.1 s' under 50 ms, and latest result_ts duration otherwise."""
    body = r"""
const mod = loadModule(CHAT_ITEMS);
if (typeof mod.groupDuration !== "function") {
  throw new Error("groupDuration is not exported from ChatItems.tsx");
}
console.log(JSON.stringify(ARGS.cases.map((tools) => mod.groupDuration(tools))));
"""
    t0 = "2026-12-08T10:00:00.000Z"
    cases = [
        # Running single tool -> null
        [_tool("Bash", {"command": "sleep 1"}, ts=t0, result=None, result_ts=None)],
        # Mixed completed + running -> null
        [
            _tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:02.000Z", uid="t1"),
            _tool("Bash", {"command": "pytest"}, ts="2026-12-08T10:00:02.000Z", result=None, result_ts=None, uid="t2"),
        ],
        # Completed tools with all null result_ts -> null
        [
            _tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts=None, uid="t1"),
            _tool("Bash", {"command": "pwd"}, ts=t0, result="/", result_ts=None, uid="t2"),
        ],
        # Sub-50ms (0 ms and 2 ms and 49 ms) -> '<0.1 s'
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts=t0)],
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:00.002Z")],
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:00.049Z")],
        # 50 ms boundary -> '0.1 s'
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:00.050Z")],
        # Real duration 17.6 s
        [_tool("Bash", {"command": "uv run pytest"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:17.600Z")],
        # Real duration 3 min 14 s (194 s)
        [_tool("Bash", {"command": "build"}, ts=t0, result="ok", result_ts="2026-12-08T10:03:14.000Z")],
        # Multiple tools finishing out of order + one null result_ts -> uses latest result_ts relative to tools[0].ts
        [
            _tool("Read", {"file_path": "/1.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:05.000Z", uid="t1"),
            _tool("Bash", {"command": "slow"}, ts="2026-12-08T10:00:01.000Z", result="ok", result_ts="2026-12-08T10:00:17.600Z", uid="t2"),
            _tool("Grep", {"pattern": "x"}, ts="2026-12-08T10:00:02.000Z", result="ok", result_ts=None, uid="t3"),
        ],
    ]
    got = _run_node(body, {"cases": cases})
    assert got == [
        None,
        None,
        None,
        "<0.1 s",
        "<0.1 s",
        "<0.1 s",
        "0.1 s",
        "17.6 s",
        "3 min 14 s",
        "17.6 s",
    ]


@needs_node
def test_dt1_dt2_group_line_combines_summary_and_duration():
    """DT1, DT2: groupLine appends ' · <duration>' only when groupDuration is non-null, and renders sub-50ms as '<0.1 s'."""
    body = r"""
const mod = loadModule(CHAT_ITEMS);
console.log(JSON.stringify(ARGS.cases.map((tools) => mod.groupLine(tools))));
"""
    t0 = "2026-12-08T10:00:00.000Z"
    cases = [
        [_tool("Bash", {"command": "git status"}, ts=t0, result=None, result_ts=None)],
        [
            _tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:01.000Z", uid="t1"),
            _tool("Grep", {"pattern": "foo"}, ts=t0, result=None, result_ts=None, uid="t2"),
        ],
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts=None)],
        [_tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:00.002Z")],
        [
            _tool("Bash", {"command": "ls"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:05.000Z", uid="t1"),
            _tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:10.000Z", uid="t2"),
            _tool("Bash", {"command": "pwd"}, ts=t0, result="ok", result_ts="2026-12-08T10:00:17.600Z", uid="t3"),
        ],
        [
            _tool("Bash", {"command": "build"}, ts=t0, result="ok", result_ts="2026-12-08T10:03:14.000Z", uid="t1"),
            _tool("Read", {"file_path": "/a.py"}, ts=t0, result="ok", result_ts="2026-12-08T10:01:00.000Z", uid="t2"),
        ],
    ]
    got = _run_node(body, {"cases": cases})
    assert got == [
        "running Bash: git status",
        "running Grep: foo",
        "1 tool call · Read",
        "1 tool call · Read · <0.1 s",
        "3 tool calls · Bash ×2, Read · 17.6 s",
        "2 tool calls · Bash, Read · 3 min 14 s",
    ]


# ---- DT2: ChatItems.tsx ToolGroup header structure and ChatTime reuse


@needs_node
def test_dt2_tool_group_header_keeps_duration_and_time_outside_truncate(tool_headers):
    """DT2: truncate only the summary, leaving duration and time visible."""
    summary = next(n for n in tool_headers if n["text"] == "1 tool call · Bash")
    assert "pk-truncate" in summary["classes"]
    assert summary["title"] == "1 tool call · Bash · 1.0 s"
    assert summary["style"]["minWidth"] == 0
    assert summary["style"]["flex"] == "1 1 0%"
    metadata = next(n for n in tool_headers if n["text"] == "1.0 s10:00")
    assert metadata["style"]["flexShrink"] == 0
    durations = [n for n in tool_headers if "flotilla-tool-duration" in n["classes"]]
    assert [n["text"] for n in durations] == ["1.0 s", "1.0 s"]
    assert all("pk-text-secondary" in n["classes"] for n in durations)


def test_dt3_chat_items_reuses_chat_time_without_local_time_helper():
    """DT3: ChatItems.tsx imports ChatTime from ./ChatTime (aliased as Time or directly) and does not define a duplicate Time component."""
    src = CHAT_ITEMS.read_text(encoding="utf-8")
    assert re.search(
        r"import\s*\{[^}]*\bChatTime\b(?:\s+as\s+Time)?[^}]*\}\s*from\s*['\"]\./ChatTime['\"]",
        src,
    ), "ChatItems.tsx must import ChatTime from './ChatTime'"
    assert not re.search(r"\bfunction\s+Time\b", src), "ChatItems.tsx must not define a duplicate function Time"
    assert not re.search(r"\bconst\s+Time\s*=", src), "ChatItems.tsx must not define a duplicate const Time"


# ---- DT3: ChatTime.tsx and ThinkingBlock.tsx rendering & structure


@needs_node
def test_dt3_chat_time_renders_kyiv_hhmm_with_full_title_and_normal_style():
    """DT3: ChatTime renders HH:MM in Europe/Kyiv with full Kyiv timestamp title, pk-text-secondary class, and normal/tabular/nowrap non-shrinking styles."""
    body = r"""
const pk = loadBoardUi();
function loadWithPk(abs) {
  const cached = loaded.get(abs);
  if (cached) return cached.exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
    fileName: abs,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  });
  const mod = { exports: {} };
  loaded.set(abs, mod);
  const req = (id) => {
    if (id === "react" || id === "react/jsx-runtime") return require(id);
    if (id === "#board-ui") return pk;
    if (id.startsWith(".")) return loadWithPk(resolveFile(path.dirname(abs), id));
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
    JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp,
  });
  return mod.exports;
}
const mod = loadWithPk(CHAT_TIME);
if (typeof mod.ChatTime !== "function") throw new Error("ChatTime is not exported from ChatTime.tsx");
const render = (tsVal) => ReactDOMServer.renderToStaticMarkup(React.createElement(mod.ChatTime, { ts: tsVal }));
console.log(JSON.stringify({
  winter: render("2026-12-08T10:15:30.000Z"),
  summer: render("2026-07-08T10:15:30.000Z"),
  empty: render(""),
  invalid: render("not-a-date"),
}));
"""
    got = _run_node(body, with_board_ui=True)
    for key, hhmm, full in [
        ("winter", "12:15", "2026-12-08 12:15:30"),
        ("summer", "13:15", "2026-07-08 13:15:30"),
    ]:
        html = got[key]
        assert 'class="pk-text-secondary"' in html, (key, html)
        assert f'title="{full}"' in html, (key, html)
        assert "font-style:normal" in html, (key, html)
        assert "flex-shrink:0" in html, (key, html)
        assert "white-space:nowrap" in html, (key, html)
        assert "font-variant-numeric:tabular-nums" in html, (key, html)
        assert html.endswith(f">{hhmm}</span>"), (key, html)

    assert got["empty"] == "", got["empty"]
    assert got["invalid"] == "", got["invalid"]


@needs_node
def test_dt3_thinking_block_renders_right_aligned_chat_time_across_modes():
    """DT3: ThinkingBlock renders Thinking body + right-aligned ChatTime in short/full/hit modes and hides when off without hit."""
    body = r"""
const pk = loadBoardUi();
let currentMode = "short";
const thinkingAntdStub = {
  Flex: ({ vertical, justify, align, gap, className, style, children }) =>
    React.createElement("div", {
      className,
      style,
      "data-flex": vertical ? "col" : "row",
      "data-justify": justify,
      "data-align": align,
      "data-gap": gap === undefined ? undefined : String(gap),
    }, children),
  Typography: {
    Text: ({ children, type }) => React.createElement("span", { "data-text-type": type }, children),
  },
  Button: ({ children }) => React.createElement("button", null, children),
  Segmented: () => null,
  Tooltip: ({ children }) => React.createElement("span", null, children),
};
function loadCustom(abs) {
  const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
    fileName: abs,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  });
  const mod = { exports: {} };
  const req = (id) => {
    if (id === "react" || id === "react/jsx-runtime") return require(id);
    if (id === "#board-ui") return pk;
    if (id === "antd") return thinkingAntdStub;
    if (id === "./thinking") {
      return { THINKING_MODES: ["off", "short", "full"], setThinkingMode: () => {}, useThinkingMode: () => currentMode };
    }
    if (id.startsWith(".")) return loadCustom(resolveFile(path.dirname(abs), id));
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
    JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp,
  });
  return mod.exports;
}
const { ThinkingBlock } = loadCustom(THINKING_BLOCK);
const item = { kind: "thinking", ts: "2026-12-08T10:15:30.000Z", text: "Let me check the logs." };
const render = (mode, hit) => {
  currentMode = mode;
  return ReactDOMServer.renderToStaticMarkup(React.createElement(ThinkingBlock, { item, hit }));
};
console.log(JSON.stringify({
  short: render("short", false),
  full: render("full", false),
  off: render("off", false),
  offHit: render("off", true),
}));
"""
    got = _run_node(body, with_board_ui=True)

    for key, expect_clamp in [("short", True), ("full", False), ("offHit", False)]:
        html = got[key]
        assert 'class="flotilla-thinking"' in html, (key, html)
        assert 'data-flex="row"' in html, (key, html)
        assert 'data-justify="space-between"' in html, (key, html)
        assert 'data-align="flex-start"' in html, (key, html)
        assert 'data-flex="col"' in html, (key, html)
        assert "flex:1 1 0%" in html and "min-width:0" in html, (key, html)
        if expect_clamp:
            assert "flotilla-summary-clamp" in html, (key, html)
        else:
            assert "flotilla-summary-clamp" not in html, (key, html)
        assert "Let me check the logs." in html, (key, html)
        assert 'title="2026-12-08 12:15:30"' in html, (key, html)
        assert "font-style:normal" in html, (key, html)
        assert ">12:15</span>" in html, (key, html)

    assert got["off"] == "", got["off"]


def test_dt3_thinking_block_structure_and_call_sites():
    """DT3: ThinkingBlock wraps text+button in flex 1 1 0% minWidth 0 column beside <ChatTime ts={item.ts} /> without an extra bottom row, and ChatTab/AgentsTab/LiveBubble share it."""
    tb_src = THINKING_BLOCK.read_text(encoding="utf-8")
    assert re.search(
        r"import\s*\{[^}]*\bChatTime\b[^}]*\}\s*from\s*['\"]\./ChatTime['\"]",
        tb_src,
    ), "ThinkingBlock.tsx must import ChatTime from './ChatTime'"

    fn_match = re.search(r"export\s+function\s+ThinkingBlock\b([\s\S]*)", tb_src)
    assert fn_match is not None, "ThinkingBlock component not found"
    fn_body = fn_match.group(1)

    outer_match = re.search(r"<Flex\b[^>]*\bflotilla-thinking\b[^>]*>", fn_body)
    assert outer_match is not None, f"outer <Flex className='flotilla-thinking'> not found in ThinkingBlock:\n{fn_body}"
    outer_tag = outer_match.group(0)
    assert not re.search(r"\bvertical\b", outer_tag), f"outer flotilla-thinking <Flex> must be horizontal, got: {outer_tag}"
    assert re.search(r'\bjustify\s*=\s*["\']space-between["\']', outer_tag), outer_tag
    assert re.search(r'\balign\s*=\s*["\']flex-start["\']', outer_tag), outer_tag
    assert re.search(r"\bgap\s*=\s*\{?\s*8\s*\}?", outer_tag), outer_tag

    after_outer = fn_body[outer_match.end() :]
    inner_match = re.search(r"<Flex\b", after_outer)
    assert inner_match is not None, f"inner <Flex> column not found inside flotilla-thinking:\n{after_outer}"
    inner_start = inner_match.start()
    inner_open = after_outer[inner_start : _opening_tag_end(after_outer, inner_start) + 1]
    assert re.search(r"\bvertical\b", inner_open), f"inner <Flex> must be vertical: {inner_open}"
    assert any(
        _has_prop(s, "flex", r"['\"]1 1 0(?:%|px)?['\"]") and _has_prop(s, "minWidth", r"0|['\"]0(?:px)?['\"]")
        for s in _style_objects(inner_open)
    ), f"inner <Flex> missing flex: '1 1 0%' and minWidth: 0: {inner_open}"

    # ChatTime sits inside the outer Flex after the inner column closes (no extra bottom timestamp row)
    inner_close = _matching_flex_close(after_outer, inner_start)
    inner_body = after_outer[inner_start:inner_close]
    assert "flotilla-summary-clamp" in inner_body, inner_body
    assert "<ChatTime" not in inner_body, f"ChatTime should sit beside the column, not inside it:\n{inner_body}"

    outer_start = fn_body.index(outer_tag)
    outer_close = _matching_flex_close(fn_body, outer_start)
    sibling_area = fn_body[outer_match.end() + inner_close + len("</Flex>") : outer_close]
    assert re.search(r"<ChatTime\b[^>]*\bts\s*=\s*\{\s*item\.ts\s*\}", sibling_area), (
        f"missing <ChatTime ts={{item.ts}} /> as right sibling in flotilla-thinking:\n{sibling_area}"
    )

    # All three chat surfaces use the shared ThinkingBlock / ChatItems
    assert "<ThinkingBlock" in CHAT_ITEMS.read_text(encoding="utf-8")
    assert "<ThinkingBlock" in LIVE_BUBBLE.read_text(encoding="utf-8")
    agents_src = AGENTS_TAB.read_text(encoding="utf-8")
    assert re.search(r"import\s*\{[^}]*\buseChatNavigation\b[^}]*\}\s*from\s*['\"]\./ChatTab['\"]", agents_src)
    assert "useChatNavigation(" in agents_src
    chat_src = (SESSIONS / "ChatTab.tsx").read_text(encoding="utf-8")
    assert "useChatNavigation(" in chat_src and "<ChatFrame" in chat_src
    frame_src = (SESSIONS / "chat" / "ChatFrame.tsx").read_text(encoding="utf-8")
    assert "<Chat.ChatBlockView" in frame_src
    assert ".flotilla-thinking" in STYLES_CSS.read_text(encoding="utf-8")
