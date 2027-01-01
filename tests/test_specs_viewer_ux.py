"""Tests for specs/specs-viewer-ux.md (D1-D14): Rendered Markdown line links, layout, wrap, and pure helpers."""

import atexit
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import example, given
from hypothesis import strategies as st
from test_phone_shake import _has_chromium, _has_playwright

FRONTEND = REPO / "frontend"
VITE_DIR = FRONTEND / "node_modules" / "vite"

HAS_NODE_VITE = shutil.which("node") is not None and VITE_DIR.exists()
needs_node_vite = pytest.mark.skipif(
    not HAS_NODE_VITE, reason="node or frontend vite missing"
)
needs_browser = pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()),
    reason="Playwright Chromium required",
)

# Persistent Node/Vite ssrLoadModule bridge for pure TS helper properties (D13, D14).
_SSR_BRIDGE_JS = r"""
import readline from 'node:readline';
import { createServer } from 'vite';

const server = await createServer({
  configFile: false,
  logLevel: 'error',
  server: { middlewareMode: true, ws: false },
});

const mod = await server.ssrLoadModule('/src/entities/sessions/reviewArtifactPath.ts');
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', (line) => {
  if (!line.trim()) return;
  try {
    const req = JSON.parse(line);
    if (req.fn === 'exports') {
      process.stdout.write(JSON.stringify({ ok: true, result: Object.keys(mod).sort() }) + '\n');
      return;
    }
    const target = mod[req.fn];
    if (typeof target !== 'function') {
      process.stdout.write(
        JSON.stringify({ ok: false, error: `Export ${req.fn} is not a function (got ${typeof target})` }) + '\n',
      );
      return;
    }
    const result = target(...req.args);
    process.stdout.write(JSON.stringify({ ok: true, result }) + '\n');
  } catch (err) {
    process.stdout.write(
      JSON.stringify({ ok: false, error: err instanceof Error ? err.message : String(err) }) + '\n',
    );
  }
});

rl.on('close', async () => {
  await server.close();
  process.exit(0);
});
"""


class _ViteHelperBridge:
    def __init__(self, cwd: Path):
        self._cwd = cwd
        self._proc: subprocess.Popen | None = None

    def _ensure(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                ["node", "--input-type=module", "-e", _SSR_BRIDGE_JS],
                cwd=str(self._cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        return self._proc

    def call(self, fn: str, *args: object) -> object:
        proc = self._ensure()
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps({"fn": fn, "args": list(args)}) + "\n")
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Vite SSR bridge exited unexpectedly:\n{stderr}")
        payload = json.loads(raw)
        if not payload.get("ok"):
            raise AssertionError(payload.get("error", "Unknown Vite SSR bridge error"))
        return payload["result"]

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=5)
        self._proc = None


_BRIDGE = _ViteHelperBridge(FRONTEND)
atexit.register(_BRIDGE.close)


# ---- D13: Property (splitSourceLines)

_LF_CHARS = st.characters(blacklist_categories=("Cs",), blacklist_characters="\r")
_LF_TEXT = st.one_of(
    st.just(""),
    st.text(alphabet=_LF_CHARS, max_size=200),
    st.lists(
        st.text(alphabet="abc123\t π🔥—", max_size=40),
        min_size=1,
        max_size=15,
    ).map("\n".join),
    st.builds(
        lambda count, trailing: "\n" * count + ("x" if not trailing else ""),
        st.integers(min_value=1, max_value=12),
        st.booleans(),
    ),
    st.builds(
        lambda width, trailing: "L" * width + ("\n" if trailing else ""),
        st.integers(min_value=150, max_value=320),
        st.booleans(),
    ),
)


@needs_node_vite
@example(s="")
@example(s="\n")
@example(s="\n\n")
@example(s="single line")
@example(s="single line\n")
@example(s="a\nb\n\nc")
@example(s="a\nb\n\nc\n")
@example(s="\tindented\n🔥 unicode π\n\n")
@example(s="x" * 260)
@given(s=_LF_TEXT)
def test_d13_split_source_lines_property(s: str):
    """D13: splitSourceLines(s) round-trips s with exact line count and trailing-LF placement."""
    result = _BRIDGE.call("splitSourceLines", s)
    assert isinstance(result, list)
    assert all(isinstance(chunk, str) for chunk in result)
    assert "".join(result) == s
    if s == "":
        assert len(result) == 0
    else:
        expected_len = len(s.split("\n")) - int(s.endswith("\n"))
        assert len(result) == expected_len
        for chunk in result:
            assert "\n" not in chunk[:-1], f"unexpected internal newline in {chunk!r}"
        for chunk in result[:-1]:
            assert chunk.endswith("\n"), f"non-final chunk missing trailing LF: {chunk!r}"


# ---- D14: Property (matchedMarkdownBlocks)


@st.composite
def _markdown_blocks_case(draw):
    total_lines = draw(st.integers(min_value=0, max_value=80))
    blocks: list[dict[str, int]] = []
    if total_lines > 0:
        pos = 1
        idx = 0
        count = draw(st.integers(min_value=0, max_value=12))
        for _ in range(count):
            if pos > total_lines:
                break
            gap = draw(st.integers(min_value=0, max_value=min(5, total_lines - pos)))
            start = pos + gap
            if start > total_lines:
                break
            span = draw(st.integers(min_value=0, max_value=min(6, total_lines - start)))
            end = start + span
            blocks.append({"index": idx, "startLine": start, "endLine": end})
            idx += 1
            pos = end + 1
    line = draw(st.integers(min_value=1, max_value=max(total_lines + 15, 20)))
    has_end = draw(st.booleans())
    end = draw(st.integers(min_value=line, max_value=line + 30)) if has_end else None
    lines = {"line": line} if end is None else {"line": line, "end": end}
    return blocks, lines, total_lines


@needs_node_vite
@example(case=([], {"line": 1}, 0))
@example(case=([], {"line": 2}, 5))
@example(case=([{"index": 0, "startLine": 1, "endLine": 3}], {"line": 10}, 5))
@example(
    case=(
        [
            {"index": 0, "startLine": 4, "endLine": 5},
            {"index": 1, "startLine": 9, "endLine": 10},
        ],
        {"line": 2},
        12,
    )
)
@example(
    case=(
        [
            {"index": 0, "startLine": 4, "endLine": 5},
            {"index": 1, "startLine": 9, "endLine": 10},
        ],
        {"line": 6, "end": 7},
        12,
    )
)
@example(
    case=(
        [
            {"index": 0, "startLine": 4, "endLine": 5},
            {"index": 1, "startLine": 9, "endLine": 10},
        ],
        {"line": 11, "end": 12},
        12,
    )
)
@example(
    case=(
        [
            {"index": 0, "startLine": 27, "endLine": 29},
            {"index": 1, "startLine": 31, "endLine": 34},
            {"index": 2, "startLine": 36, "endLine": 36},
        ],
        {"line": 28, "end": 35},
        40,
    )
)
@example(
    case=(
        [
            {"index": 0, "startLine": 1, "endLine": 3},
            {"index": 1, "startLine": 20, "endLine": 21},
            {"index": 2, "startLine": 23, "endLine": 24},
        ],
        {"line": 20, "end": 500},
        25,
    )
)
@given(case=_markdown_blocks_case())
def test_d14_matched_markdown_blocks_property(case):
    """D14: matchedMarkdownBlocks satisfies exact overlap, gap snapping, ordering, and OOB invariants."""
    blocks, lines, total_lines = case
    result = _BRIDGE.call("matchedMarkdownBlocks", blocks, lines, total_lines)
    assert isinstance(result, list)
    assert all(isinstance(i, int) and not isinstance(i, bool) for i in result)
    assert all(a < b for a, b in zip(result, result[1:])), f"not strictly increasing: {result}"

    block_indices = {b["index"] for b in blocks}
    assert set(result).issubset(block_indices)

    req_start = lines["line"]
    req_end = lines.get("end", req_start)
    if len(blocks) == 0 or req_start > total_lines:
        assert result == []
        return

    assert len(result) > 0
    overlaps = [
        b["index"]
        for b in blocks
        if b["startLine"] <= req_end and b["endLine"] >= req_start
    ]
    if overlaps:
        assert result == overlaps
    else:
        following = [b["index"] for b in blocks if b["startLine"] > req_end]
        expected = [following[0]] if following else [blocks[-1]["index"]]
        assert result == expected


@needs_node_vite
def test_d14_matched_markdown_blocks_undefined_and_exports():
    """D14: matchedMarkdownBlocks returns [] when lines is undefined and preserves existing exports."""
    exports = _BRIDGE.call("exports")
    for expected in (
        "matchedMarkdownBlocks",
        "splitSourceLines",
        "reviewLines",
        "reviewArtifactPath",
        "reviewFileLink",
    ):
        assert expected in exports, f"missing export {expected} in {exports}"
    blocks = [{"index": 0, "startLine": 1, "endLine": 3}]
    assert _BRIDGE.call("matchedMarkdownBlocks", blocks, None, 10) == []


# ---- Chromium Specs smoke tests


@pytest.fixture(scope="module")
def specs_links_browser_report(tmp_path_factory):
    """Run the Specs browser scenarios once and return their outcomes."""
    out_dir = tmp_path_factory.mktemp("specs_viewer_ux")
    report_path = out_dir / "report.json"
    result = subprocess.run(
        [
            "node",
            "e2e/specs-viewer-ux.mjs",
            str(out_dir / "vite"),
            f"--report={report_path}",
            "--allow-failures",
        ],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, f"harness crashed:\n{result.stdout}\n{result.stderr}"
    assert report_path.is_file(), f"harness wrote no report:\n{result.stdout}\n{result.stderr}"
    return json.loads(report_path.read_text(encoding="utf-8"))["scenarios"]


def _assert_scenarios(report: dict, *scenario_ids: str) -> None:
    failures = []
    for sid in scenario_ids:
        entry = report.get(sid)
        assert entry is not None, f"missing scenario {sid} in report"
        if not entry["ok"]:
            failures.append(f"[{sid}]\n{entry['error']}")
    assert not failures, "\n\n".join(failures)


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.browser
@needs_browser
def test_d1_md_single_line_opens_rendered_highlighted_and_scrolled(specs_links_browser_report):
    """D1: .md with single line ref from chat (#L28) opens Rendered Markdown highlighted and scrolled."""
    _assert_scenarios(specs_links_browser_report, "d1_md_single_line_desktop")


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.browser
@needs_browser
def test_d5_rendered_source_toggle(specs_links_browser_report):
    """D5: Markdown view Rendered/Source toggle, URL preservation, highlight and scroll."""
    _assert_scenarios(specs_links_browser_report, "d5_rendered_source_toggle")


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.browser
@needs_browser
def test_d8_phone_zero_horizontal_overflow(specs_links_browser_report):
    """D8: Phone 390x844 has zero horizontal overflow in Rendered, Wrap Off, and Wrap On."""
    _assert_scenarios(specs_links_browser_report, "d8_phone_zero_overflow")
