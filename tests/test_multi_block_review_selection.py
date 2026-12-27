"""Tests for specs/multi-block-review-selection.md (D1-D10): multi-block selection and file comments."""

import atexit
import json
import re
import shutil
import subprocess
from collections import Counter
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

# Persistent Node/Vite ssrLoadModule bridge for pure TS helpers (D9, D10).
_SSR_BRIDGE_JS = r"""
import path from 'node:path';
import readline from 'node:readline';
import { createServer } from 'vite';

const server = await createServer({
  configFile: false,
  logLevel: 'error',
  server: { middlewareMode: true, ws: false },
});

const MODULES = {
  selection: '/src/entities/sessions/useReviewSelection.ts',
  drafts: '/src/entities/sessions/reviewDrafts.ts',
};
const loaded = {};
const resolvedFiles = {};

for (const [key, specifier] of Object.entries(MODULES)) {
  loaded[key] = await server.ssrLoadModule(specifier);
  resolvedFiles[key] = path.resolve(process.cwd(), specifier.slice(1));
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', (line) => {
  if (!line.trim()) return;
  try {
    const req = JSON.parse(line);
    if (req.fn === '__files__') {
      process.stdout.write(JSON.stringify({ ok: true, result: resolvedFiles }) + '\n');
      return;
    }
    const mod = loaded[req.mod];
    if (!mod) {
      process.stdout.write(JSON.stringify({ ok: false, error: `Unknown module ${req.mod}` }) + '\n');
      return;
    }
    if (req.fn === 'exports') {
      process.stdout.write(JSON.stringify({ ok: true, result: Object.keys(mod).sort() }) + '\n');
      return;
    }
    const target = mod[req.fn];
    if (typeof target !== 'function') {
      process.stdout.write(
        JSON.stringify({
          ok: false,
          error: `Export ${req.fn} from ${MODULES[req.mod]} is not a function (got ${typeof target})`,
        }) + '\n',
      );
      return;
    }
    const result = target(...req.args);
    if (req.mod === 'drafts' && req.fn === 'placeReviewDrafts') {
      process.stdout.write(
        JSON.stringify({
          ok: true,
          result: {
            hasFile: Array.isArray(result?.file),
            file: result?.file ?? null,
            isMap: result?.placement instanceof Map,
            placement:
              result?.placement instanceof Map ? Array.from(result.placement.entries()) : null,
            unplaced: result?.unplaced ?? null,
          },
        }) + '\n',
      );
      return;
    }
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

    def call(self, mod: str, fn: str, *args: object) -> object:
        proc = self._ensure()
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps({"mod": mod, "fn": fn, "args": list(args)}) + "\n")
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

# ECMAScript String.prototype.trim whitespace pattern.
_JS_WS_RE = re.compile(r"^[\t\n\v\f\r \u00a0\ufeff]+|[\t\n\v\f\r \u00a0\ufeff]+$")


def _js_trim(text: str) -> str:
    return _JS_WS_RE.sub("", text)


# ---- D9: Property — joinReviewBlocks

_WS_ONLY = st.text(alphabet=" \t\n\r\u00a0", min_size=0, max_size=10)
_SAFE_CHARS = st.characters(
    blacklist_categories=("Cs", "Cc"),
    blacklist_characters="\u0085\u2028\u2029",
)
_SEGMENT_TEXT = st.one_of(
    st.just(""),
    _WS_ONLY,
    st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=60),
    st.lists(
        st.text(alphabet="abc123 \t_*[]()<>`#π—", min_size=0, max_size=25),
        min_size=1,
        max_size=5,
    ).map("\n".join),
    st.builds(
        lambda pre, body, post: f"{pre}{body}{post}",
        _WS_ONLY,
        st.text(alphabet="abcXYZ012!?. ", min_size=1, max_size=20),
        _WS_ONLY,
    ),
)

_SEGMENTS_STRATEGY = st.lists(
    st.fixed_dictionaries(
        {
            "block": st.integers(min_value=0, max_value=50),
            "text": _SEGMENT_TEXT,
        }
    ),
    min_size=0,
    max_size=12,
)


@needs_node_vite
def test_d9_use_review_selection_exports():
    """D9: useReviewSelection exports joinReviewBlocks, extractMarkdownSelection, extractLiteralSelection, useReviewSelection."""
    exports = _BRIDGE.call("selection", "exports")
    for expected in (
        "joinReviewBlocks",
        "extractMarkdownSelection",
        "extractLiteralSelection",
        "useReviewSelection",
    ):
        assert expected in exports, f"missing export {expected} in {exports}"


@needs_node_vite
@example(segments=[])
@example(segments=[{"block": 0, "text": ""}, {"block": 1, "text": "   \t\n\r\u00a0"}])
@example(segments=[{"block": 4, "text": "  keep leading/trailing\n\nand blank line  "}])
@example(
    segments=[
        {"block": 0, "text": "   "},
        {"block": 2, "text": "First block"},
        {"block": 3, "text": "\n\t"},
        {"block": 5, "text": "Second\nblock"},
        {"block": 9, "text": ""},
    ]
)
@example(
    segments=[
        {"block": 10, "text": "Alpha"},
        {"block": 2, "text": "Beta"},
    ]
)
@given(segments=_SEGMENTS_STRATEGY)
def test_d9_join_review_blocks_property(segments):
    """D9: joinReviewBlocks returns null iff all segments are whitespace; otherwise attaches to last non-whitespace block with \\n\\n join."""
    result = _BRIDGE.call("selection", "joinReviewBlocks", segments)
    non_ws = [seg for seg in segments if _js_trim(seg["text"]) != ""]

    if not non_ws:
        assert result is None
        return

    assert isinstance(result, dict)
    assert result["block"] == non_ws[-1]["block"]
    expected_quote = "\n\n".join(seg["text"] for seg in non_ws)
    assert result["quote"] == expected_quote
    assert len(_js_trim(result["quote"])) > 0
    if len(non_ws) == 1:
        assert result["quote"] == non_ws[0]["text"]


# ---- D10: Property — fileReviewAnchor, placeReviewDrafts & reviewMessage


@needs_node_vite
def test_d10_review_drafts_exports_and_file_anchor():
    """D10: reviewDrafts exports fileReviewAnchor, placeReviewDrafts, reviewMessage and fileReviewAnchor returns exact shape."""
    exports = _BRIDGE.call("drafts", "exports")
    for expected in (
        "fileReviewAnchor",
        "placeReviewDrafts",
        "reviewMessage",
        "reviewAnchor",
        "newReviewId",
    ):
        assert expected in exports, f"missing export {expected} in {exports}"

    assert _BRIDGE.call("drafts", "fileReviewAnchor", "deadbeef") == {
        "kind": "file",
        "index": -1,
        "source": "",
        "heading": "File comment",
        "hash": "deadbeef",
        "excerpt": "",
    }
    assert _BRIDGE.call("drafts", "fileReviewAnchor", "") == {
        "kind": "file",
        "index": -1,
        "source": "",
        "heading": "File comment",
        "hash": "",
        "excerpt": "",
    }


_HASH_ST = st.text(alphabet="0123456789abcdef", min_size=4, max_size=16)
_HEADING_ST = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -_", min_size=1, max_size=24).filter(
    lambda s: s.strip() != ""
)
_LINE_TEXT_ST = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,_-*()[]",
    min_size=1,
    max_size=40,
).filter(lambda s: s.strip() != "" and not s.lstrip().startswith(">") and not s.lstrip().startswith("#"))
_COMMENT_TEXT_ST = st.lists(_LINE_TEXT_ST, min_size=1, max_size=3).map("\n".join)


@st.composite
def _place_drafts_case(draw):
    doc_hash = draw(_HASH_ST)
    other_hash = draw(_HASH_ST)
    block_count = draw(st.integers(min_value=0, max_value=7))
    blocks = []
    for idx in range(block_count):
        body = draw(_LINE_TEXT_ST)
        heading = draw(_HEADING_ST)
        blocks.append(
            {
                "index": idx,
                "source": f"Block {idx}: {body}",
                "heading": heading,
            }
        )
    use_source = draw(st.booleans())
    source_text = (
        "\n".join(f"line_{i} = {draw(_LINE_TEXT_ST)}" for i in range(max(1, block_count)))
        if use_source
        else None
    )

    draft_count = draw(st.integers(min_value=0, max_value=12))
    drafts = []
    for i in range(draft_count):
        draft_kind = draw(st.sampled_from(["file", "block_match", "block_stale", "legacy_block", "text_line"]))
        text = draw(_COMMENT_TEXT_ST)
        if draft_kind == "file":
            anchor = {
                "kind": "file",
                "index": -1,
                "source": "",
                "heading": "File comment",
                "hash": draw(st.sampled_from([doc_hash, other_hash])),
                "excerpt": "",
            }
        elif draft_kind in ("block_match", "legacy_block") and blocks:
            blk = draw(st.sampled_from(blocks))
            anchor = {
                "index": blk["index"],
                "source": blk["source"],
                "heading": blk["heading"],
                "hash": draw(st.sampled_from([doc_hash, other_hash])),
                "excerpt": blk["source"],
            }
            if draw(st.booleans()):
                anchor["quote"] = draw(_LINE_TEXT_ST)
        elif draft_kind == "text_line" and source_text:
            start = draw(st.integers(min_value=0, max_value=max(0, len(source_text) - 1)))
            end = draw(st.integers(min_value=start + 1, max_value=len(source_text)))
            quote = source_text[start:end]
            anchor = {
                "index": 0,
                "source": json.dumps({"start": start, "end": end}),
                "heading": "Line 1",
                "hash": draw(st.sampled_from([doc_hash, other_hash])),
                "excerpt": quote,
                "quote": quote,
            }
        else:
            anchor = {
                "index": draw(st.integers(min_value=0, max_value=10)),
                "source": f"Unmatched source {i}",
                "heading": draw(_HEADING_ST),
                "hash": other_hash,
                "excerpt": f"Unmatched excerpt {i}",
            }
        drafts.append(
            {
                "id": f"draft-{i}",
                "revision": f"rev-{i}",
                "text": text,
                "anchor": anchor,
            }
        )
    return drafts, doc_hash, blocks, source_text


@needs_node_vite
@example(case=([], "abc12345", [], None))
@example(
    case=(
        [
            {
                "id": "f1",
                "revision": "r1",
                "text": "File level note",
                "anchor": {
                    "kind": "file",
                    "index": -1,
                    "source": "",
                    "heading": "File comment",
                    "hash": "stalehash",
                    "excerpt": "",
                },
            },
            {
                "id": "b1",
                "revision": "r2",
                "text": "Block note",
                "anchor": {
                    "index": 0,
                    "source": "# Title",
                    "heading": "Title",
                    "hash": "curhash",
                    "excerpt": "# Title",
                },
            },
        ],
        "curhash",
        [{"index": 0, "source": "# Title", "heading": "Title"}],
        None,
    )
)
@given(case=_place_drafts_case())
def test_d10_place_review_drafts_property(case):
    """D10: placeReviewDrafts routes all kind==='file' drafts to file in order and partitions non-file drafts cleanly."""
    drafts, doc_hash, blocks, source_text = case
    if source_text is None:
        res = _BRIDGE.call("drafts", "placeReviewDrafts", drafts, doc_hash, blocks)
    else:
        res = _BRIDGE.call("drafts", "placeReviewDrafts", drafts, doc_hash, blocks, source_text)

    assert res["hasFile"] is True, f"placeReviewDrafts must return a file array: {res}"
    assert res["isMap"] is True, f"placeReviewDrafts placement must be a JS Map: {res}"

    expected_file = [d for d in drafts if d["anchor"].get("kind") == "file"]
    expected_non_file = [d for d in drafts if d["anchor"].get("kind") != "file"]

    assert [d["id"] for d in res["file"]] == [d["id"] for d in expected_file]
    assert res["file"] == expected_file

    placed_drafts = []
    for key, group in res["placement"]:
        assert isinstance(key, int) and key >= 0, f"unexpected placement key {key!r}"
        assert isinstance(group, list)
        placed_drafts.extend(group)

    unplaced_drafts = res["unplaced"]
    assert isinstance(unplaced_drafts, list)

    file_ids = {d["id"] for d in expected_file}
    assert all(d["id"] not in file_ids for d in placed_drafts)
    assert all(d["id"] not in file_ids for d in unplaced_drafts)

    actual_non_file_ids = [d["id"] for d in placed_drafts] + [d["id"] for d in unplaced_drafts]
    expected_non_file_ids = [d["id"] for d in expected_non_file]
    assert Counter(actual_non_file_ids) == Counter(expected_non_file_ids)


@st.composite
def _review_message_case(draw):
    path = draw(
        st.sampled_from(
            [
                "specs/plan.md",
                "specs/review note #1.md",
                "/fixture/project/source.py",
                "docs/design.md",
            ]
        )
    )
    count = draw(st.integers(min_value=1, max_value=8))
    drafts = []
    for i in range(count):
        is_file = draw(st.booleans())
        text = draw(_COMMENT_TEXT_ST)
        if is_file:
            anchor = {
                "kind": "file",
                "index": -1,
                "source": "",
                "heading": "File comment",
                "hash": "abc123",
                "excerpt": "",
            }
        else:
            heading = draw(_HEADING_ST)
            quote_lines = draw(st.lists(_LINE_TEXT_ST, min_size=1, max_size=3))
            quote = "\n\n".join(quote_lines)
            anchor = {
                "index": i,
                "source": quote,
                "heading": heading,
                "hash": "abc123",
                "excerpt": quote,
            }
            if draw(st.booleans()):
                anchor["quote"] = quote
        drafts.append(
            {
                "id": f"msg-{i}",
                "revision": f"r-{i}",
                "text": text,
                "anchor": anchor,
            }
        )
    return path, drafts


@needs_node_vite
@example(
    case=(
        "specs/plan.md",
        [
            {
                "id": "f1",
                "revision": "r1",
                "text": "General note on the whole spec",
                "anchor": {
                    "kind": "file",
                    "index": -1,
                    "source": "",
                    "heading": "File comment",
                    "hash": "abc123",
                    "excerpt": "",
                },
            }
        ],
    )
)
@given(case=_review_message_case())
def test_d10_review_message_property(case):
    """D10: reviewMessage formats every file draft as '### File comment\\n\\n<text>' with no anchor blockquote."""
    path, drafts = case
    msg = _BRIDGE.call("drafts", "reviewMessage", path, drafts)
    assert isinstance(msg, str) and len(msg) > 0

    parts = re.split(r"\n\n(?=### )", msg)
    sections = [p.rstrip("\n") for p in parts[1:]]
    assert len(sections) == len(drafts), f"expected {len(drafts)} sections, got {len(sections)}:\n{msg}"

    for draft, section in zip(drafts, sections):
        if draft["anchor"].get("kind") == "file":
            assert section == f"### File comment\n\n{draft['text']}"
            assert not re.search(r"^>", section, re.MULTILINE), f"unexpected quote line in file section:\n{section}"
        else:
            assert section.startswith("### ")
            assert section.endswith(f"\n\n{draft['text']}")


@needs_node_vite
def test_d10_review_message_multiline_block_quote_and_legacy_draft():
    """D1/D8/D10: reviewMessage formats multi-block quotes with > separators and file comments without blockquotes."""
    drafts = [
        {
            "id": "file-1",
            "revision": "r1",
            "text": "Top-level feedback",
            "anchor": _BRIDGE.call("drafts", "fileReviewAnchor", "h1"),
        },
        {
            "id": "multi-1",
            "revision": "r2",
            "text": "Clarify benchmark paragraph",
            "anchor": {
                "index": 2,
                "source": "Paragraph alpha",
                "heading": "TikTok benchmark",
                "hash": "h1",
                "excerpt": "Paragraph alpha",
                "quote": "TikTok benchmark\n\nParagraph alpha [source]",
            },
        },
        {
            "id": "legacy-1",
            "revision": "r3",
            "text": "Legacy comment without kind",
            "anchor": {
                "index": 0,
                "source": "# Main plan",
                "heading": "Main plan",
                "hash": "h1",
                "excerpt": "# Main plan",
            },
        },
    ]
    msg = _BRIDGE.call("drafts", "reviewMessage", "specs/multi.md", drafts)
    sections = [p.rstrip("\n") for p in re.split(r"\n\n(?=### )", msg)[1:]]
    assert len(sections) == 3
    assert sections[0] == "### File comment\n\nTop-level feedback"
    assert sections[1].startswith("### TikTok benchmark\n\n> TikTok benchmark\n> ")
    assert sections[1].endswith("\n\nClarify benchmark paragraph")
    assert sections[2].startswith("### Main plan\n\n> ")
    assert sections[2].endswith("\n\nLegacy comment without kind")


# Chromium smoke checks


@pytest.fixture(scope="module")
def multi_block_browser_report(tmp_path_factory):
    """Run frontend/e2e/multi-block-review-selection.mjs once in Chromium and return per-scenario outcomes."""
    out_dir = tmp_path_factory.mktemp("multi_block_review")
    report_path = out_dir / "report.json"
    result = subprocess.run(
        [
            "node",
            "e2e/multi-block-review-selection.mjs",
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


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@needs_browser
def test_d2_no_ui_leakage_across_intervening_elements(multi_block_browser_report):
    """Quote fragments across paragraphs without the intervening comment controls."""
    result = multi_block_browser_report["d2_no_ui_leakage"]
    assert result["ok"], result["error"]


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@needs_browser
def test_d7_file_comment_lifecycle_stability_and_hide_comments(multi_block_browser_report):
    """Reopen a saved file comment after reloading the document."""
    result = multi_block_browser_report["d7_file_lifecycle_desktop"]
    assert result["ok"], result["error"]


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@needs_browser
def test_d8_review_message_formatting_batch_order_and_legacy_drafts(multi_block_browser_report):
    """Send file and paragraph comments in review order with exact formatting."""
    result = multi_block_browser_report["d8_message_order_and_legacy"]
    assert result["ok"], result["error"]
