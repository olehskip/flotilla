"""Tests for specs/chat-quotes-mentions.md (D1-D14): chat quotes, citations, and @mentions autocomplete.

Pure TypeScript helpers in quotes.ts (D1-D6) and mentions.ts (D7-D10) run through tests/node_runner.py in a strict
vm sandbox with zero React/antd/kit imports (TZ=UTC for Europe/Kyiv verification). Hypothesis properties (D6, D10)
batch generated cases per example into the persistent Node worker. UI component and wiring tests (D11-D14) exercise
ChatItems.tsx, ThinkingBlock.tsx, MentionMenu.tsx, ChatTab.tsx, AgentsTab.tsx, MarkdownText.tsx, and styles.css.
"""

import random
import re
import string

from hypothesis import given
from hypothesis import strategies as st
from support.frontend_harness import FRONTEND, needs_node
from support.frontend_harness import run_pure as _run_pure
from support.frontend_harness import run_react as _run_react

SESSIONS = FRONTEND / "src" / "entities" / "sessions"
QUOTES_TS = SESSIONS / "quotes.ts"
MENTIONS_TS = SESSIONS / "mentions.ts"
MENTION_MENU_TSX = SESSIONS / "MentionMenu.tsx"
CHAT_TAB_TSX = SESSIONS / "ChatTab.tsx"
CHAT_COMPOSER_TSX = SESSIONS / "chat/ChatComposer.tsx"
AGENTS_TAB_TSX = SESSIONS / "AgentsTab.tsx"
MARKDOWN_TEXT_TSX = FRONTEND / "src" / "ui" / "MarkdownText.tsx"
STYLES_CSS = FRONTEND / "src" / "styles.css"


# Shared setup constants from specs/chat-quotes-mentions.md
TS_WINTER = "2026-12-15T10:34:00Z"  # Kyiv 12:34
TS_SUMMER = "2026-07-15T10:34:00Z"  # Kyiv 13:34
TS_MIDNIGHT = "2026-12-15T22:00:00Z"  # Kyiv 00:00
Q1 = "> [12:34 · assistant #42]\n> Cache invalidates on write."
Q2 = "> [12:35 · manager #45]\n> Deploy after suite passes."

SPEC_SESSIONS = [
    {"name": "implementer", "running": True, "status": "idle", "summary": "Builds flotilla"},
    {
        "name": "implementer-rev",
        "parent": "implementer",
        "title": "Reviewer",
        "running": True,
        "status": "busy",
        "summary": "Reviews diffs",
    },
    {"name": "manager", "running": True, "status": "idle", "summary": "Coordinates cards\nSecond line"},
    {"name": "scraper", "running": False, "status": "idle", "summary": "Scrapes court records"},
]

SPEC_SUBAGENTS = [
    {
        "id": "d1",
        "kind": "delegate",
        "type": "antigravity · gemini",
        "description": "Check CSS contrast",
        "state": "running",
        "status": "running",
    },
    {
        "id": "a9f2",
        "type": "Explore",
        "description": "Old search",
        "state": "finished",
    },
]


# ---- Shared purity check (D1-D10)


@needs_node
def test_d1_d10_pure_modules_have_no_react_antd_or_kit_imports():
    """D1-D10: quotes.ts and mentions.ts contain zero React, antd, or #board-ui imports and load cleanly in a pure sandbox."""
    for path in (QUOTES_TS, MENTIONS_TS):
        assert path.is_file(), f"missing pure module: {path}"
        src = path.read_text(encoding="utf-8")
        for forbidden in ("from 'react'", 'from "react"', "from 'antd'", 'from "antd"', "#board-ui", "@ant-design/icons"):
            assert forbidden not in src, f"forbidden UI import {forbidden!r} found in {path.name}"

    q_exports = _run_pure(
        QUOTES_TS,
        "console.log(JSON.stringify(Object.keys(M).filter((k) => typeof M[k] === 'function').sort()));",
    )
    assert {
        "formatQuoteTime",
        "formatQuote",
        "insertQuoteAt",
        "parseCitationHeader",
        "parseCitations",
        "resolveCitationTarget",
    } <= set(q_exports), q_exports

    m_exports = _run_pure(
        MENTIONS_TS,
        "console.log(JSON.stringify(Object.keys(M).filter((k) => typeof M[k] === 'function').sort()));",
    )
    assert {
        "findMentionQuery",
        "buildMentionCandidates",
        "filterMentionCandidates",
        "applyMention",
    } <= set(m_exports), m_exports


# ---- D1: formatQuoteTime


@needs_node
def test_d1_format_quote_time_kyiv_winter_summer_and_midnight():
    """D1: formatQuoteTime formats UTC ISO timestamps in Europe/Kyiv HH:MM for winter, summer, and midnight (00:00, never 24:00)."""
    got = _run_pure(
        QUOTES_TS,
        r"""
console.log(JSON.stringify({
  winter: M.formatQuoteTime(ARGS.winter),
  summer: M.formatQuoteTime(ARGS.summer),
  midnight: M.formatQuoteTime(ARGS.midnight),
  summerMidnight: M.formatQuoteTime("2026-07-15T21:00:00Z"),
}));
""",
        {"winter": TS_WINTER, "summer": TS_SUMMER, "midnight": TS_MIDNIGHT},
        tz="UTC",
    )
    assert got == {
        "winter": "12:34",
        "summer": "13:34",
        "midnight": "00:00",
        "summerMidnight": "00:00",
    }


@needs_node
def test_d1_format_quote_time_invalid_and_missing_return_null():
    """D1: formatQuoteTime returns null for null, undefined, empty string, and unparseable date strings."""
    got = _run_pure(
        QUOTES_TS,
        r"""
console.log(JSON.stringify({
  n: M.formatQuoteTime(null),
  u: M.formatQuoteTime(undefined),
  e: M.formatQuoteTime(""),
  bad: M.formatQuoteTime("not-a-date"),
}));
""",
    )
    assert got == {"n": None, "u": None, "e": None, "bad": None}


# ---- D2: formatQuote


@needs_node
def test_d2_format_quote_trims_outer_blanks_normalizes_newlines_and_preserves_internal_lines():
    """D2: formatQuote trims leading/trailing blank lines, normalizes CRLF/CR, maps empty internal lines to '>', and preserves internal whitespace-only lines and indentation."""
    got = _run_pure(
        QUOTES_TS,
        r"""
console.log(JSON.stringify({
  specCase: M.formatQuote({ text: "\n  Line 1\r\n\r\n  Line 2\n\n", ts: ARGS.ts, source: "assistant", index: 42 }),
  internalWs: M.formatQuote({ text: "Line 1\n  \nLine 2", ts: ARGS.ts, source: "assistant", index: 42 }),
  crOnly: M.formatQuote({ text: "A\rB", ts: ARGS.ts, source: "assistant", index: 1 }),
  whitespaceOnly: M.formatQuote({ text: "   \n\t\n ", ts: ARGS.ts, source: "assistant", index: 1 }),
  emptyText: M.formatQuote({ text: "", ts: ARGS.ts, source: "assistant", index: 1 }),
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["specCase"] == "> [12:34 · assistant #42]\n>   Line 1\n>\n>   Line 2"
    assert got["internalWs"] == "> [12:34 · assistant #42]\n> Line 1\n>   \n> Line 2"
    assert got["crOnly"] == "> [12:34 · assistant #1]\n> A\n> B"
    assert got["whitespaceOnly"] == ""
    assert got["emptyText"] == ""


@needs_node
def test_d2_format_quote_header_variants_sanitization_and_invalid_index():
    """D2: formatQuote formats partial/empty headers, omits empty sanitized source, sanitizes special chars in source, and omits negative/non-integer index."""
    got = _run_pure(
        QUOTES_TS,
        r"""
console.log(JSON.stringify({
  noTs: M.formatQuote({ text: "err", ts: null, source: "Bash", index: 7 }),
  tsOnly: M.formatQuote({ text: "note", ts: ARGS.ts, source: null, index: null }),
  emptySrc: M.formatQuote({ text: "note", ts: ARGS.ts, source: "", index: 42 }),
  strippedSrc: M.formatQuote({ text: "note", ts: ARGS.ts, source: "[]#·", index: 42 }),
  strippedSrcNoTs: M.formatQuote({ text: "note", ts: null, source: "[]#·", index: 42 }),
  raw: M.formatQuote({ text: "raw", ts: null, source: null, index: null }),
  rawStrippedSrc: M.formatQuote({ text: "raw", ts: null, source: "[]#·", index: null }),
  sanitized: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "a[b]#1·\nc", index: 3 }),
  negIdx: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "you", index: -1 }),
  floatIdx: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "you", index: 1.5 }),
  nanIdx: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "you", index: Number.NaN }),
  infIdx: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "you", index: Infinity }),
  zeroIdx: M.formatQuote({ text: "hi", ts: ARGS.ts, source: "you", index: 0 }),
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["noTs"] == "> [Bash #7]\n> err"
    assert got["tsOnly"] == "> [12:34]\n> note"
    assert got["emptySrc"] == "> [12:34 #42]\n> note"
    assert got["strippedSrc"] == "> [12:34 #42]\n> note"
    assert got["strippedSrcNoTs"] == "> [#42]\n> note"
    assert got["raw"] == "> raw"
    assert got["rawStrippedSrc"] == "> raw"
    assert got["sanitized"] == "> [12:34 · a b 1 c #3]\n> hi"
    assert got["negIdx"] == "> [12:34 · you]\n> hi"
    assert got["floatIdx"] == "> [12:34 · you]\n> hi"
    assert got["nanIdx"] == "> [12:34 · you]\n> hi"
    assert got["infIdx"] == "> [12:34 · you]\n> hi"
    assert got["zeroIdx"] == "> [12:34 · you #0]\n> hi"


# ---- D3: insertQuoteAt


@needs_node
def test_d3_insert_quote_at_empty_gather_append_mid_and_replace():
    """D3: insertQuoteAt handles empty draft, gathering two quotes without triple newlines, appending, mid-draft insertion, and replacing selected text."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const { Q1, Q2 } = ARGS;
const r1 = M.insertQuoteAt("", 0, 0, Q1);
const r2 = M.insertQuoteAt(r1.text, r1.caret, r1.caret, Q2);
const appended = M.insertQuoteAt("Hello", 5, 5, Q1);
const mid = M.insertQuoteAt("BeforeAfter", 6, 6, Q1);
const replaced = M.insertQuoteAt("Before old After", 7, 10, Q1);
console.log(JSON.stringify({ r1, r2, appended, mid, replaced }));
""",
        {"Q1": Q1, "Q2": Q2},
    )
    assert got["r1"] == {"text": Q1 + "\n\n", "caret": len(Q1) + 2}
    assert got["r2"] == {"text": Q1 + "\n\n" + Q2 + "\n\n", "caret": len(Q1 + "\n\n" + Q2 + "\n\n")}
    assert "\n\n\n" not in got["r2"]["text"]
    assert got["appended"] == {"text": "Hello\n\n" + Q1 + "\n\n", "caret": len("Hello\n\n" + Q1 + "\n\n")}
    assert got["mid"] == {"text": "Before\n\n" + Q1 + "\n\nAfter", "caret": len("Before\n\n" + Q1 + "\n\n")}
    assert got["replaced"] == {"text": "Before \n\n" + Q1 + "\n\n After", "caret": len("Before \n\n" + Q1 + "\n\n")}


@needs_node
def test_d3_insert_quote_at_reversed_clamped_newlines_and_empty_quote():
    """D3: insertQuoteAt normalizes reversed/out-of-range offsets, prevents triple newlines around surrounding newlines, and preserves draft on empty quote."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const { Q1 } = ARGS;
console.log(JSON.stringify({
  reversed: M.insertQuoteAt("Before old After", 10, 7, Q1),
  normal: M.insertQuoteAt("Before old After", 7, 10, Q1),
  reversedOutOfRange: M.insertQuoteAt("Hello", 99, -5, Q1),
  clampedEnd: M.insertQuoteAt("Hello", 100, 100, Q1),
  clampedStart: M.insertQuoteAt("Hello", -5, -5, Q1),
  afterSingleNl: M.insertQuoteAt("A\n", 2, 2, Q1),
  afterDoubleNl: M.insertQuoteAt("A\n\n", 3, 3, Q1),
  beforeSingleNl: M.insertQuoteAt("\nB", 0, 0, Q1),
  beforeDoubleNl: M.insertQuoteAt("\n\nB", 0, 0, Q1),
  betweenNls: M.insertQuoteAt("A\n\nB", 2, 2, Q1),
  emptyQuote: M.insertQuoteAt("Hello", 2, 4, ""),
  emptyQuoteClamped: M.insertQuoteAt("Hello", -5, 99, ""),
  emptyQuoteReversed: M.insertQuoteAt("Hello", 4, 2, ""),
}));
""",
        {"Q1": Q1},
    )
    assert got["reversed"] == got["normal"]
    assert got["reversedOutOfRange"] == {"text": Q1 + "\n\n", "caret": len(Q1) + 2}
    assert got["clampedEnd"] == {"text": "Hello\n\n" + Q1 + "\n\n", "caret": len("Hello\n\n" + Q1 + "\n\n")}
    assert got["clampedStart"] == {"text": Q1 + "\n\nHello", "caret": len(Q1 + "\n\n")}

    assert got["afterSingleNl"] == {"text": "A\n\n" + Q1 + "\n\n", "caret": len("A\n\n" + Q1 + "\n\n")}
    assert got["afterDoubleNl"] == {"text": "A\n\n" + Q1 + "\n\n", "caret": len("A\n\n" + Q1 + "\n\n")}
    for key in ("beforeSingleNl", "beforeDoubleNl"):
        assert got[key]["text"] == Q1 + "\n\nB", (key, got[key])
        assert "\n\n\n" not in got[key]["text"]
        assert 0 <= got[key]["caret"] <= len(got[key]["text"])
    assert got["betweenNls"]["text"] == "A\n\n" + Q1 + "\n\nB"
    assert "\n\n\n" not in got["betweenNls"]["text"]

    assert got["emptyQuote"] == {"text": "Hello", "caret": 4}
    assert got["emptyQuoteClamped"] == {"text": "Hello", "caret": 5}
    assert got["emptyQuoteReversed"] == {"text": "Hello", "caret": 4}


# ---- D4: parseCitationHeader & parseCitations


@needs_node
def test_d4_parse_citation_header_valid_and_rejected_cases():
    """D4: parseCitationHeader parses valid header variants and rejects Markdown links, references, out-of-range times, and plain text."""
    got = _run_pure(
        QUOTES_TS,
        r"""
console.log(JSON.stringify({
  full: M.parseCitationHeader("[12:34 · assistant #42]"),
  timeIdx: M.parseCitationHeader("[12:34 #42]"),
  inline: M.parseCitationHeader("[12:34] Inline line"),
  idxOnly: M.parseCitationHeader("[#42]"),
  timeSrc: M.parseCitationHeader("[12:34 · manager]"),
  srcIdx: M.parseCitationHeader("[Bash #7]"),
  zero: M.parseCitationHeader("[00:00 · you #0]"),
  rejected: [
    "[#42](https://example.com)",
    "[12:34](https://youtu.be/x)",
    "[12:34]: https://example.com",
    "[TODO] fix",
    "[25:99] bad",
    "[24:00] bad",
    "[12:60] bad",
    "plain text",
    "",
  ].map((s) => M.parseCitationHeader(s)),
}));
""",
    )
    assert got["full"] == {"time": "12:34", "source": "assistant", "index": 42, "inlineText": ""}
    assert got["timeIdx"] == {"time": "12:34", "source": None, "index": 42, "inlineText": ""}
    assert got["inline"] == {"time": "12:34", "source": None, "index": None, "inlineText": "Inline line"}
    assert got["idxOnly"] == {"time": None, "source": None, "index": 42, "inlineText": ""}
    assert got["timeSrc"] == {"time": "12:34", "source": "manager", "index": None, "inlineText": ""}
    assert got["srcIdx"] == {"time": None, "source": "Bash", "index": 7, "inlineText": ""}
    assert got["zero"] == {"time": "00:00", "source": "you", "index": 0, "inlineText": ""}
    assert got["rejected"] == [None] * 9


@needs_node
def test_d4_parse_citations_valid_blocks_and_non_citation_preservation():
    """D4: parseCitations splits citations cleanly, strips at most one leading space after '>', and leaves non-citations, links, header-only blocks, fenced code blocks, and mid-blockquote lines untouched."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const { Q1, Q2 } = ARGS;
console.log(JSON.stringify({
  twoPlusText: M.parseCitations(Q1 + "\n\n" + Q2 + "\n\nCan we keep it warm?"),
  inlineMulti: M.parseCitations("> [12:34] First\n> Second"),
  preserveSpaces: M.parseCitations("> [12:34 · assistant #42]\n>   indented\n>\n>   "),
  ordinary: M.parseCitations("> ordinary quote"),
  mdLink: M.parseCitations("> [#42](https://example.com)\n> details"),
  headerOnly: M.parseCitations("> [12:34 · assistant #42]"),
  backtickFence: M.parseCitations("```md\n" + Q1 + "\n```"),
  tildeFence: M.parseCitations("~~~\n" + Q1 + "\n~~~"),
  midBlockquote: M.parseCitations("> normal line\n> [12:34 · assistant #42]\n> nested"),
  empty: M.parseCitations(""),
  afterClosedFence: M.parseCitations("```\ncode\n```\n\n" + Q1),
}));
""",
        {"Q1": Q1, "Q2": Q2},
    )
    assert got["twoPlusText"] == [
        {
            "kind": "citation",
            "citation": {
                "time": "12:34",
                "source": "assistant",
                "index": 42,
                "text": "Cache invalidates on write.",
                "raw": Q1,
            },
        },
        {
            "kind": "citation",
            "citation": {
                "time": "12:35",
                "source": "manager",
                "index": 45,
                "text": "Deploy after suite passes.",
                "raw": Q2,
            },
        },
        {"kind": "text", "text": "Can we keep it warm?"},
    ]
    assert got["inlineMulti"] == [
        {
            "kind": "citation",
            "citation": {
                "time": "12:34",
                "source": None,
                "index": None,
                "text": "First\nSecond",
                "raw": "> [12:34] First\n> Second",
            },
        }
    ]
    assert got["preserveSpaces"][0]["kind"] == "citation"
    assert got["preserveSpaces"][0]["citation"]["text"] == "  indented\n\n  "
    assert got["ordinary"] == [{"kind": "text", "text": "> ordinary quote"}]
    assert got["mdLink"] == [{"kind": "text", "text": "> [#42](https://example.com)\n> details"}]
    assert got["headerOnly"] == [{"kind": "text", "text": "> [12:34 · assistant #42]"}]
    assert got["backtickFence"] == [{"kind": "text", "text": "```md\n" + Q1 + "\n```"}]
    assert got["tildeFence"] == [{"kind": "text", "text": "~~~\n" + Q1 + "\n~~~"}]
    assert got["midBlockquote"] == [{"kind": "text", "text": "> normal line\n> [12:34 · assistant #42]\n> nested"}]
    assert got["empty"] == []
    assert len(got["afterClosedFence"]) == 2
    assert got["afterClosedFence"][0]["kind"] == "text"
    assert "```\ncode\n```" in got["afterClosedFence"][0]["text"]
    assert got["afterClosedFence"][1]["kind"] == "citation"
    assert got["afterClosedFence"][1]["citation"]["index"] == 42


# ---- D5: resolveCitationTarget


@needs_node
def test_d5_resolve_citation_target_index_live_tail_and_away_page():
    """D5: resolveCitationTarget enforces inPage = index >= from && index < from + items.length on both live tail and away pages, returning null for < 0 or >= totalEnd."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const five = Array.from({ length: 5 }, (_, i) => ({ kind: "assistant", ts: ARGS.ts, text: "item " + i }));
const cite = (index) => ({ index, time: "12:34", text: "x" });
console.log(JSON.stringify({
  tailIn: M.resolveCitationTarget(cite(22), five, 20, 25, 24),
  tailLo: M.resolveCitationTarget(cite(20), five, 20, 25, 24),
  tailHi: M.resolveCitationTarget(cite(24), five, 20, 25, null),
  tailOlder: M.resolveCitationTarget(cite(5), five, 20, 25, 24),
  tailAtEnd: M.resolveCitationTarget(cite(25), five, 20, 25, 24),
  tailNeg: M.resolveCitationTarget(cite(-1), five, 20, 25, 24),
  awayIn: M.resolveCitationTarget(cite(3), five, 0, 25, 24),
  awayAtPageEnd: M.resolveCitationTarget(cite(5), five, 0, 25, 24),
  awayNewer: M.resolveCitationTarget(cite(20), five, 0, 25, 24),
  awayOutOfTotal: M.resolveCitationTarget(cite(25), five, 0, 25, 24),
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["tailIn"] == {"index": 22, "inPage": True}
    assert got["tailLo"] == {"index": 20, "inPage": True}
    assert got["tailHi"] == {"index": 24, "inPage": True}
    assert got["tailOlder"] == {"index": 5, "inPage": False}
    assert got["tailAtEnd"] is None
    assert got["tailNeg"] is None
    assert got["awayIn"] == {"index": 3, "inPage": True}
    assert got["awayAtPageEnd"] == {"index": 5, "inPage": False}
    assert got["awayNewer"] == {"index": 20, "inPage": False}
    assert got["awayOutOfTotal"] is None


@needs_node
def test_d5_resolve_citation_target_timestamp_fallback_and_exclusions():
    """D5: timestamp-only fallback prefers text match over recency, skips turn/compaction items, excludes citingIndex and later items, and returns null when unmatched or missing time."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const sampleTs = ARGS.ts;
const items = [
  { kind: "assistant", ts: sampleTs, text: "unrelated" },
  { kind: "assistant", ts: sampleTs, text: "The cache invalidates here" },
  { kind: "turn", ts: sampleTs },
  { kind: "user", ts: sampleTs, text: "> [12:34]\n> cache invalidates" },
];
const itemsTextOnOlder = [
  { kind: "assistant", ts: sampleTs, text: "needle matches older item" },
  { kind: "assistant", ts: sampleTs, text: "newer unrelated item" },
  { kind: "compaction", ts: sampleTs },
  { kind: "user", ts: sampleTs, text: "citing msg" },
];
const itemsWithTool = [
  { kind: "tool", ts: sampleTs, tool: "Bash", result: "exit 0: cache warmed" },
  { kind: "compaction", ts: sampleTs },
  { kind: "user", ts: sampleTs, text: "citing tool" },
];
console.log(JSON.stringify({
  textMatch: M.resolveCitationTarget({ index: null, time: "12:34", text: "cache invalidates" }, items, 10, 14, 13),
  textBeatsRecency: M.resolveCitationTarget({ index: null, time: "12:34", text: "needle matches" }, itemsTextOnOlder, 10, 14, 13),
  recencySkipsTurn: M.resolveCitationTarget({ index: null, time: "12:34", text: "no substring match" }, items, 10, 14, 13),
  recencySkipsCompaction: M.resolveCitationTarget({ index: null, time: "12:34", text: "no match" }, itemsTextOnOlder, 10, 14, 13),
  selfOrLaterExcluded: M.resolveCitationTarget({ index: null, time: "12:34", text: "unrelated" }, items, 10, 14, 10),
  noTimeMatch: M.resolveCitationTarget({ index: null, time: "19:00", text: "cache invalidates" }, items, 10, 14, 13),
  noIndexNoTime: M.resolveCitationTarget({ index: null, time: null, text: "cache invalidates" }, items, 10, 14, 13),
  pendingNullCitingIndex: M.resolveCitationTarget({ index: null, time: "12:34", text: "cache invalidates" }, items.slice(0, 3), 10, 13, null),
  toolResultMatch: M.resolveCitationTarget({ index: null, time: "12:34", text: "cache warmed" }, itemsWithTool, 10, 13, 12),
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["textMatch"] == {"index": 11, "inPage": True}
    assert got["textBeatsRecency"] == {"index": 10, "inPage": True}
    assert got["recencySkipsTurn"] == {"index": 11, "inPage": True}
    assert got["recencySkipsCompaction"] == {"index": 11, "inPage": True}
    assert got["selfOrLaterExcluded"] is None
    assert got["noTimeMatch"] is None
    assert got["noIndexNoTime"] is None
    assert got["pendingNullCitingIndex"] == {"index": 11, "inPage": True}
    assert got["toolResultMatch"] == {"index": 10, "inPage": True}


# ---- D6: Hypothesis property tests for quotes.ts

_QUOTE_LINE_CHARS = string.ascii_letters + string.digits + " \t>[]#·`~():-_./!?,;\"'" + "ПривітКиїв日本語—…"
_QUOTE_PREFIXES = st.sampled_from(["", "> ", ">", "  ", "\t", "[12:34 · a #1] ", "# ", "```", "~~~"])
_NONBLANK_LINE = st.builds(
    lambda p, body: p + body,
    _QUOTE_PREFIXES,
    st.text(alphabet=_QUOTE_LINE_CHARS, min_size=1, max_size=24).filter(lambda s: bool(s.strip(" \t"))),
)
_ANY_LINE = st.one_of(
    st.just(""),
    st.sampled_from([" ", "  ", "\t", " \t "]),
    _NONBLANK_LINE,
)
_LINE_SEP = st.sampled_from(["\n", "\r\n", "\r"])


@st.composite
def _quote_roundtrip_case(draw):
    lines = draw(st.lists(_ANY_LINE, min_size=1, max_size=8))
    if not any(ln.strip(" \t") for ln in lines):
        lines.insert(draw(st.integers(0, len(lines))), draw(_NONBLANK_LINE))
    seps = [draw(_LINE_SEP) for _ in range(len(lines) - 1)]
    text = lines[0] + "".join(sep + ln for sep, ln in zip(seps, lines[1:]))
    epoch_s = draw(st.integers(0, 2_000_000_000))
    source = draw(
        st.one_of(
            st.sampled_from(["", "   ", "[]#·", "assistant", "a[b]#1·\nc"]),
            st.text(alphabet=string.ascii_letters + string.digits + " []#·\n-_", max_size=40),
        )
    )
    index = draw(st.integers(0, 100_000))
    return {"text": text, "epochS": epoch_s, "source": source, "index": index}


def _expected_normalized_quote_text(s: str) -> str:
    lines = re.sub(r"\r\n?", "\n", s).split("\n")
    while lines and re.fullmatch(r"[ \t]*", lines[0]):
        lines.pop(0)
    while lines and re.fullmatch(r"[ \t]*", lines[-1]):
        lines.pop()
    return "\n".join(lines)


@needs_node
@given(cases=st.lists(_quote_roundtrip_case(), min_size=1, max_size=25))
def test_d6_property_format_quote_parse_citations_round_trip(cases):
    """D6 (hypothesis): formatQuote -> parseCitations round-trips arbitrary non-empty strings (including '>', '[', '#', spaces, blank & whitespace-only internal lines, Unicode), any source, valid UTC timestamps, and non-negative integer indices."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const results = ARGS.cases.map((c) => {
  const ts = new Date(c.epochS * 1000).toISOString();
  const formatted = M.formatQuote({ text: c.text, ts, source: c.source, index: c.index });
  const segs = M.parseCitations(formatted);
  return { formatted, segs, expectedTime: M.formatQuoteTime(ts) };
});
console.log(JSON.stringify(results));
""",
        {"cases": cases},
        tz="UTC",
    )
    assert len(got) == len(cases)
    for case, res in zip(cases, got):
        segs = res["segs"]
        assert len(segs) == 1, (case, res)
        assert segs[0]["kind"] == "citation", (case, res)
        cit = segs[0]["citation"]
        assert cit["index"] == case["index"], (case, cit)
        assert cit["time"] == res["expectedTime"], (case, cit, res["expectedTime"])
        assert cit["text"] == _expected_normalized_quote_text(case["text"]), (case, cit)


_INSERT_CASE = st.fixed_dictionaries(
    {
        "draft": st.text(alphabet=string.ascii_letters + " \n", max_size=30),
        "selStart": st.integers(-10, 45),
        "selEnd": st.integers(-10, 45),
        "quote": st.one_of(
            st.just(""),
            st.just(Q1),
            st.just(Q2),
            st.text(alphabet=string.ascii_letters + " >[]#·\n", min_size=1, max_size=40).map(
                lambda s: "> [12:34 #1]\n> " + s.replace("\n", "\n> ")
            ),
        ),
    }
)


@needs_node
@given(cases=st.lists(_INSERT_CASE, min_size=1, max_size=25))
def test_d6_property_insert_quote_at_invariants(cases):
    """D6 (hypothesis): insertQuoteAt preserves caret bounds, prefix/suffix around clamped sorted [lo, hi], and includes non-empty quote."""
    got = _run_pure(
        QUOTES_TS,
        r"""
const results = ARGS.cases.map((c) => M.insertQuoteAt(c.draft, c.selStart, c.selEnd, c.quote));
console.log(JSON.stringify(results));
""",
        {"cases": cases},
    )
    assert len(got) == len(cases)
    for case, res in zip(cases, got):
        draft = case["draft"]
        n = len(draft)
        a = max(0, min(n, case["selStart"]))
        b = max(0, min(n, case["selEnd"]))
        lo, hi = (a, b) if a <= b else (b, a)
        text = res["text"]
        caret = res["caret"]
        assert isinstance(caret, int) and 0 <= caret <= len(text), (case, res)
        if case["quote"] == "":
            assert text == draft, (case, res)
        else:
            assert text.startswith(draft[:lo]), (case, res)
            assert text.endswith(draft[hi:]), (case, res)
            assert case["quote"] in text, (case, res)


# ---- D7: findMentionQuery


@needs_node
def test_d7_find_mention_query_triggers_non_triggers_and_caret_clamping():
    """D7: findMentionQuery matches valid @queries at start/whitespace/punctuation boundaries, ignores emails/mid-word/spaces, and clamps out-of-range carets."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
console.log(JSON.stringify({
  atOnly: M.findMentionQuery("@", 1),
  askMan: M.findMentionQuery("ask @man", 8),
  midSentence: M.findMentionQuery("ask @man about X", 8),
  afterParen: M.findMentionQuery("(@d1", 4),
  afterQuote: M.findMentionQuery("> [12:34 · assistant #1]\n> hi\n\n@sub", 35),
  nonTriggers: [
    M.findMentionQuery("alice@example.com", 17),
    M.findMentionQuery("foo@bar", 7),
    M.findMentionQuery("@man", 0),
    M.findMentionQuery("@ man", 5),
    M.findMentionQuery("@man ago", 8),
    M.findMentionQuery("hello", 5),
  ],
  clampNeg: M.findMentionQuery("@man", -1),
  clampHigh: M.findMentionQuery("@man", 999),
}));
""",
    )
    assert got["atOnly"] == {"start": 0, "end": 1, "query": ""}
    assert got["askMan"] == {"start": 4, "end": 8, "query": "man"}
    assert got["midSentence"] == {"start": 4, "end": 8, "query": "man"}
    assert got["afterParen"] == {"start": 1, "end": 4, "query": "d1"}
    assert got["afterQuote"] == {"start": 31, "end": 35, "query": "sub"}
    assert got["nonTriggers"] == [None] * 6
    assert got["clampNeg"] is None
    assert got["clampHigh"] == {"start": 0, "end": 4, "query": "man"}


# ---- D8: buildMentionCandidates & filterMentionCandidates


@needs_node
def test_d8_build_mention_candidates_shapes_dedupe_and_parent_family():
    """D8: buildMentionCandidates excludes current session, sets exact candidate fields and subagent detail, deduplicates by subagent > child > session, and marks a child session's parent as kind 'child'."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
const base = M.buildMentionCandidates("implementer", ARGS.sessions, ARGS.subagents);
const byToken = Object.fromEntries(base.map((c) => [c.token, c]));

const nullTypeSub = M.buildMentionCandidates("implementer", [], [
  { id: "sub9", type: null, description: "Task", state: "running" },
]);

const collidingSessions = [
  ...ARGS.sessions,
  { name: "d1", running: true, status: "idle", summary: "Session named d1" },
  { name: "shared-x", running: true, status: "idle", summary: "Plain session" },
  { name: "shared-x", parent: "implementer", title: "Child X", running: true, status: "idle", summary: "Child session" },
];
const collidingSubs = [
  ...ARGS.subagents,
  { id: "implementer-rev", type: "Explore", description: "Sub colliding with child", state: "running" },
];
const deduped = M.buildMentionCandidates("implementer", collidingSessions, collidingSubs);
const dedupedByToken = Object.fromEntries(deduped.map((c) => [c.token, c]));

const fromChild = M.buildMentionCandidates("implementer-rev", ARGS.sessions, []);
const fromChildByToken = Object.fromEntries(fromChild.map((c) => [c.token, c]));

console.log(JSON.stringify({
  count: base.length,
  hasSelf: "implementer" in byToken,
  byToken,
  nullTypeSub,
  dedupedTokens: deduped.map((c) => c.token),
  dedupedD1Kind: dedupedByToken["d1"]?.kind,
  dedupedRevKind: dedupedByToken["implementer-rev"]?.kind,
  dedupedSharedKind: dedupedByToken["shared-x"]?.kind,
  fromChildHasSelf: "implementer-rev" in fromChildByToken,
  parentCandidate: fromChildByToken["implementer"],
}));
""",
        {"sessions": SPEC_SESSIONS, "subagents": SPEC_SUBAGENTS},
    )
    assert got["count"] == 5
    assert got["hasSelf"] is False
    assert got["byToken"]["d1"] == {
        "kind": "subagent",
        "token": "d1",
        "label": "Check CSS contrast",
        "detail": "antigravity · gemini · d1",
        "status": "running",
        "active": True,
    }
    assert got["byToken"]["a9f2"] == {
        "kind": "subagent",
        "token": "a9f2",
        "label": "Old search",
        "detail": "Explore · a9f2",
        "status": "finished",
        "active": False,
    }
    assert got["byToken"]["implementer-rev"] == {
        "kind": "child",
        "token": "implementer-rev",
        "label": "Reviewer",
        "detail": "Reviews diffs",
        "status": "busy",
        "active": True,
    }
    assert got["byToken"]["manager"] == {
        "kind": "session",
        "token": "manager",
        "label": "manager",
        "detail": "Coordinates cards",
        "status": "idle",
        "active": True,
    }
    assert got["byToken"]["scraper"] == {
        "kind": "session",
        "token": "scraper",
        "label": "scraper",
        "detail": "Scrapes court records",
        "status": "stopped",
        "active": False,
    }
    assert got["nullTypeSub"][0]["detail"] == "sub9"

    assert len(got["dedupedTokens"]) == len(set(got["dedupedTokens"]))
    assert got["dedupedD1Kind"] == "subagent"
    assert got["dedupedRevKind"] == "subagent"
    assert got["dedupedSharedKind"] == "child"

    assert got["fromChildHasSelf"] is False
    assert got["parentCandidate"]["kind"] == "child"


@needs_node
def test_d8_filter_mention_candidates_exact_sort_tuple_and_queries():
    """D8: filterMentionCandidates ranks by exact (matchTier, active ? 0 : 1, kindRank, tokenLower) across empty, prefix, substring, detail, and unmatched queries."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
const all = M.buildMentionCandidates("implementer", ARGS.sessions, ARGS.subagents);
const tokens = (xs) => xs.map((c) => c.token);

// Explicit tie-breaking fixture exercising all 4 tuple levels for query "q":
// - tier 0 (startsWith token/label): active subagent/child/session, then inactive subagent
// - tier 1 (includes token/label): active child, active session alpha vs beta
// - tier 2 (includes detail): active subagent, inactive session
const tieFixture = [
  { kind: "session", token: "z-det-inactive", label: "Z", detail: "has q here", status: "stopped", active: false },
  { kind: "subagent", token: "a-det-active", label: "A", detail: "has q here", status: "running", active: true },
  { kind: "session", token: "b-mid-beta", label: "xqx", detail: "", status: "idle", active: true },
  { kind: "session", token: "a-mid-alpha", label: "xqx", detail: "", status: "idle", active: true },
  { kind: "child", token: "c-mid-child", label: "xqx", detail: "", status: "busy", active: true },
  { kind: "subagent", token: "q-inactive-sub", label: "qsub", detail: "", status: "finished", active: false },
  { kind: "session", token: "Q-sess-B", label: "q", detail: "", status: "idle", active: true },
  { kind: "session", token: "q-sess-a", label: "q", detail: "", status: "idle", active: true },
  { kind: "child", token: "q-child", label: "q", detail: "", status: "idle", active: true },
  { kind: "subagent", token: "q-sub", label: "q", detail: "", status: "running", active: true },
  { kind: "session", token: "nomatch", label: "nope", detail: "nothing", status: "idle", active: true },
];

console.log(JSON.stringify({
  empty: tokens(M.filterMentionCandidates(all, "")),
  ws: tokens(M.filterMentionCandidates(all, "   ")),
  rev: tokens(M.filterMentionCandidates(all, "rev")),
  court: tokens(M.filterMentionCandidates(all, "court")),
  m: tokens(M.filterMentionCandidates(all, "m")),
  none: tokens(M.filterMentionCandidates(all, "zzzz")),
  tieBreak: tokens(M.filterMentionCandidates(tieFixture, "Q")),
}));
""",
        {"sessions": SPEC_SESSIONS, "subagents": SPEC_SUBAGENTS},
    )
    assert got["empty"] == ["d1", "implementer-rev", "manager", "a9f2", "scraper"]
    assert got["ws"] == ["d1", "implementer-rev", "manager", "a9f2", "scraper"]
    assert got["rev"] == ["implementer-rev"]
    assert got["court"] == ["scraper"]
    assert got["m"] == ["manager", "implementer-rev", "d1"]
    assert got["none"] == []
    assert got["tieBreak"] == [
        "q-sub",
        "q-child",
        "q-sess-a",
        "Q-sess-B",
        "q-inactive-sub",
        "c-mid-child",
        "a-mid-alpha",
        "b-mid-beta",
        "a-det-active",
        "z-det-inactive",
    ]


# ---- D9: applyMention


@needs_node
def test_d9_apply_mention_end_space_punctuation_word_and_newline():
    """D9: applyMention inserts @token with smart spacing at end of text, before space, before punctuation, before word chars, and before newline."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
const cand = { token: "manager" };
console.log(JSON.stringify({
  endOfText: M.applyMention("ask @man", { start: 4, end: 8, query: "man" }, cand),
  beforeSpace: M.applyMention("ask @man about X", { start: 4, end: 8, query: "man" }, cand),
  beforePunct: M.applyMention("ask @man, please", { start: 4, end: 8, query: "man" }, cand),
  beforeWord: M.applyMention("@manfoo", { start: 0, end: 4, query: "man" }, cand),
  beforeNewline: M.applyMention("@man\nnext", { start: 0, end: 4, query: "man" }, cand),
}));
""",
    )
    assert got["endOfText"] == {"text": "ask @manager ", "caret": 13}
    assert got["beforeSpace"] == {"text": "ask @manager about X", "caret": 13}
    assert got["beforePunct"] == {"text": "ask @manager, please", "caret": 12}
    assert got["beforeWord"] == {"text": "@manager foo", "caret": 9}
    assert got["beforeNewline"] == {"text": "@manager\nnext", "caret": 8}


# ---- D10: Hypothesis property tests for mentions.ts

_TOKEN_CHARS = string.ascii_letters + string.digits + "_.:-"
_TEXT_CHARS = string.ascii_letters + string.digits + " _.:-/"

_CANDIDATE_ST = st.fixed_dictionaries(
    {
        "kind": st.sampled_from(["subagent", "child", "session"]),
        "token": st.text(alphabet=_TOKEN_CHARS, min_size=1, max_size=14),
        "label": st.text(alphabet=_TEXT_CHARS, max_size=20),
        "detail": st.text(alphabet=_TEXT_CHARS, max_size=24),
        "status": st.sampled_from(["running", "busy", "idle", "finished", "stopped"]),
        "active": st.booleans(),
    }
)


@st.composite
def _filter_mention_case(draw):
    cands = draw(st.lists(_CANDIDATE_ST, max_size=12, unique_by=lambda c: c["token"].lower()))
    shuffled = list(cands)
    rng = random.Random(draw(st.integers(0, 10**9)))
    rng.shuffle(shuffled)
    query = draw(st.text(alphabet=_TEXT_CHARS, max_size=8))
    return {"candidates": cands, "shuffled": shuffled, "query": query}


@needs_node
@given(cases=st.lists(_filter_mention_case(), min_size=1, max_size=25))
def test_d10_property_filter_mention_candidates_subset_match_and_deterministic_order(cases):
    """D10 (hypothesis): filterMentionCandidates returns a duplicate-free subset where every item matches q in token/label/detail, and order is invariant to input shuffling."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
const results = ARGS.cases.map((c) => ({
  a: M.filterMentionCandidates(c.candidates, c.query),
  b: M.filterMentionCandidates(c.shuffled, c.query),
}));
console.log(JSON.stringify(results));
""",
        {"cases": cases},
    )
    assert len(got) == len(cases)
    for case, res in zip(cases, got):
        a = res["a"]
        b = res["b"]
        tokens_a = [c["token"] for c in a]
        tokens_b = [c["token"] for c in b]
        assert tokens_a == tokens_b, (case, tokens_a, tokens_b)
        assert len(tokens_a) == len(set(tokens_a)), (case, tokens_a)
        input_tokens = {c["token"] for c in case["candidates"]}
        assert set(tokens_a) <= input_tokens, (case, tokens_a)

        q = case["query"].strip().lower()
        expected = {
            c["token"]
            for c in case["candidates"]
            if not q or q in c["token"].lower() or q in c["label"].lower() or q in c["detail"].lower()
        }
        assert set(tokens_a) == expected, (case, tokens_a, expected)


_APPLY_PREFIX = st.one_of(
    st.just(""),
    st.builds(
        lambda head, ws: head + ws,
        st.text(alphabet=string.ascii_letters + " \n", max_size=16),
        st.sampled_from([" ", "\n", "\t"]),
    ),
)
_APPLY_SUFFIX = st.one_of(
    st.just(""),
    st.builds(lambda s: " " + s, st.text(alphabet=string.ascii_letters + " ", max_size=12)),
    st.builds(
        lambda ch, rest: ch + rest,
        st.sampled_from(list(string.ascii_letters + string.digits)),
        st.text(alphabet=string.ascii_letters + string.digits + " ", max_size=10),
    ),
)
_APPLY_CASE = st.fixed_dictionaries(
    {
        "prefix": _APPLY_PREFIX,
        "query": st.text(alphabet=_TOKEN_CHARS, max_size=12),
        "suffix": _APPLY_SUFFIX,
        "token": st.text(alphabet=_TOKEN_CHARS, min_size=1, max_size=14),
    }
)


@needs_node
@given(cases=st.lists(_APPLY_CASE, min_size=1, max_size=25))
def test_d10_property_apply_mention_invariants(cases):
    """D10 (hypothesis): findMentionQuery finds the @query after empty/whitespace prefix, and applyMention preserves prefix, inserts @token, keeps caret in bounds, and yields null findMentionQuery at returned caret."""
    got = _run_pure(
        MENTIONS_TS,
        r"""
const results = ARGS.cases.map((c) => {
  const text = c.prefix + "@" + c.query + c.suffix;
  const caret = c.prefix.length + 1 + c.query.length;
  const match = M.findMentionQuery(text, caret);
  if (!match) return { match: null };
  const res = M.applyMention(text, match, { token: c.token });
  const after = M.findMentionQuery(res.text, res.caret);
  return { match, res, after };
});
console.log(JSON.stringify(results));
""",
        {"cases": cases},
    )
    assert len(got) == len(cases)
    for case, out in zip(cases, got):
        match = out["match"]
        assert match is not None, case
        assert match == {
            "start": len(case["prefix"]),
            "end": len(case["prefix"]) + 1 + len(case["query"]),
            "query": case["query"],
        }, (case, match)
        res = out["res"]
        assert 0 <= res["caret"] <= len(res["text"]), (case, res)
        assert res["text"][: match["start"]] == case["prefix"], (case, res)
        assert res["text"][match["start"] : match["start"] + 1 + len(case["token"])] == "@" + case["token"], (
            case,
            res,
        )
        assert out["after"] is None, (case, res, out["after"])


# ---- D11: Selection quote & whole-item quote in ChatItems / ThinkingBlock / ChatTab


@needs_node
def test_d11_chat_items_and_thinking_block_quotable_attrs_and_quote_callbacks():
    """D11: ChatActionsContext defaults to null; all 5 quotable item kinds render data-chat-index/ts/source and Quote buttons invoking onQuote with exact (source, ts, text, index), while non-quotable items and disabled onQuote omit Quote buttons."""
    got = _run_react(
        r"""
const thinkingOverride = {
  [path.resolve(FRONTEND, "src/entities/sessions/thinking.ts")]: {
    THINKING_MODES: ["off", "short", "full"],
    setThinkingMode: () => {},
    useThinkingMode: () => "full",
  },
};
const env = makeReactEnv({ moduleOverrides: thinkingOverride });
const R = env.ReactStub;
const chatItemsMod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const chatImagesMod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatImages.tsx"));
const chatTabMod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatTab.tsx"));

const defaultCtx = R.useContext(chatItemsMod.ChatActionsContext);
const toBlocks = chatItemsMod.toBlocks;
const ChatBlockView = chatItemsMod.ChatBlockView;
const ChatImagesProvider = chatImagesMod.ChatImagesProvider;
const hitOf = chatTabMod.hitOf;
const sampleTs = ARGS.ts;

const rawItems = [
  { kind: "assistant", ts: sampleTs, text: "Cache invalidates on write." },
  { kind: "user", ts: sampleTs, text: "[image: /tmp/a.png]\nCheck this please" },
  { kind: "user", ts: sampleTs, text: "[image: /tmp/only.png]" },
  { kind: "thinking", ts: sampleTs, text: "Let me trace the cache." },
  { kind: "message", ts: sampleTs, from: "manager", kind_of: "ask", msg_kind: "ask", text: "Deploy after suite passes." },
  { kind: "message", ts: sampleTs, from: "manager", kind_of: "ack", msg_kind: "ack", text: "ok" },
  { kind: "tool", ts: sampleTs, id: "t1", tool: "Bash", input: "ls", result: "file1.ts\nfile2.ts", result_ts: sampleTs, error: false },
  { kind: "tool", ts: sampleTs, id: "t2", tool: "Read", input: "a.ts", result: null, result_ts: null, error: false },
  { kind: "assistant", ts: sampleTs, text: "   " },
];

const blocks = toBlocks(rawItems, 10);
const hitTool = typeof hitOf === "function" ? hitOf(blocks, 16) : null;
const sessionsSet = new Set(["manager"]);

const quoted = [];
const actions = {
  onQuote: (inp) => quoted.push(inp),
  canJumpCitation: () => true,
  onCiteJump: () => {},
};

const tree = env.renderTree(
  R.createElement(
    ChatImagesProvider,
    { session: "implementer", items: rawItems },
    R.createElement(
      chatItemsMod.ChatActionsContext.Provider,
      { value: actions },
      R.createElement(
        "div",
        null,
        blocks.map((block, pos) =>
          R.createElement(ChatBlockView, {
            key: block.key ?? pos,
            block,
            sessions: sessionsSet,
            hit: hitTool && hitTool.position === pos ? hitTool.inner : undefined,
          })
        )
      )
    )
  )
);

const indexedNodes = env.findAll(tree, (n) => n.props["data-chat-index"] !== undefined);
const attrMap = {};
for (const n of indexedNodes) {
  const idx = String(n.props["data-chat-index"]);
  if (!attrMap[idx] || n.props["data-chat-source"]) {
    attrMap[idx] = {
      index: idx,
      ts: n.props["data-chat-ts"] ?? null,
      source: n.props["data-chat-source"] ?? null,
    };
  }
}

const quoteButtons = env.findAll(
  tree,
  (n) =>
    n.tag === "button" &&
    (env.hasClass(n, "flotilla-item-quote") ||
      env.textOf(n).trim() === "Quote" ||
      n.props["aria-label"] === "Quote")
);
for (const btn of quoteButtons) {
  if (typeof btn.props.onClick === "function") {
    btn.props.onClick({ stopPropagation() {}, preventDefault() {} });
  }
}

// Disabled quoting (e.g. stopped session where composerBlocker(session) is non-null): no Quote buttons, citations still render
const envStopped = makeReactEnv({ moduleOverrides: thinkingOverride });
const RStopped = envStopped.ReactStub;
const stoppedItemsMod = envStopped.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const stoppedImagesMod = envStopped.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatImages.tsx"));
const citationItems = [{ kind: "user", ts: sampleTs, text: ARGS.Q1 + "\n\nKeep it?" }];
const citBlocks = stoppedItemsMod.toBlocks(citationItems, 30);
const stoppedTree = envStopped.renderTree(
  RStopped.createElement(
    stoppedImagesMod.ChatImagesProvider,
    { session: "implementer", items: citationItems },
    RStopped.createElement(
      stoppedItemsMod.ChatActionsContext.Provider,
      { value: { onQuote: undefined, canJumpCitation: () => true, onCiteJump: () => {} } },
      RStopped.createElement(
        "div",
        null,
        citBlocks.map((block, pos) =>
          RStopped.createElement(stoppedItemsMod.ChatBlockView, {
            key: block.key ?? pos,
            block,
            sessions: sessionsSet,
            hit: undefined,
          })
        )
      )
    )
  )
);
const stoppedQuoteButtons = envStopped.findAll(
  stoppedTree,
  (n) =>
    n.tag === "button" &&
    (envStopped.hasClass(n, "flotilla-item-quote") || envStopped.textOf(n).trim() === "Quote")
);
const stoppedCitations = envStopped.findAll(stoppedTree, (n) => envStopped.hasClass(n, "flotilla-citation"));

console.log(JSON.stringify({
  defaultCtx,
  isMemoBlockView: Boolean(ChatBlockView && ChatBlockView.$$typeof === env.MEMO_SYM),
  attrMap,
  quoteButtonCount: quoteButtons.length,
  quoted,
  stoppedQuoteButtonCount: stoppedQuoteButtons.length,
  stoppedCitationCount: stoppedCitations.length,
}));
""",
        {"ts": TS_WINTER, "Q1": Q1},
    )
    assert got["defaultCtx"] is None
    assert got["isMemoBlockView"] is True

    # Verify data-chat-index / data-chat-ts / data-chat-source for all 5 quotable kinds
    assert got["attrMap"]["10"] == {"index": "10", "ts": TS_WINTER, "source": "assistant"}
    assert got["attrMap"]["11"] == {"index": "11", "ts": TS_WINTER, "source": "you"}
    assert got["attrMap"]["13"] == {"index": "13", "ts": TS_WINTER, "source": "thinking"}
    assert got["attrMap"]["14"] == {"index": "14", "ts": TS_WINTER, "source": "manager"}
    assert got["attrMap"]["16"] == {"index": "16", "ts": TS_WINTER, "source": "Bash"}

    # Exactly the 5 quotable items produce Quote buttons (not image-only user #12, ack #15, no-result tool #17, empty assistant #18)
    assert got["quoteButtonCount"] == 5, got["quoted"]
    by_idx = {q["index"]: q for q in got["quoted"]}
    assert by_idx == {
        10: {"text": "Cache invalidates on write.", "ts": TS_WINTER, "source": "assistant", "index": 10},
        11: {"text": "Check this please", "ts": TS_WINTER, "source": "you", "index": 11},
        13: {"text": "Let me trace the cache.", "ts": TS_WINTER, "source": "thinking", "index": 13},
        14: {"text": "Deploy after suite passes.", "ts": TS_WINTER, "source": "manager", "index": 14},
        16: {"text": "file1.ts\nfile2.ts", "ts": TS_WINTER, "source": "Bash", "index": 16},
    }, got["quoted"]

    # Stopped session (onQuote undefined): no Quote buttons, existing citations still visible
    assert got["stoppedQuoteButtonCount"] == 0
    assert got["stoppedCitationCount"] == 1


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
    assert "useMemo" in chat_tab and "useRef" in chat_tab
    # Coarse pointer positioning & meta user-select: none in CSS
    assert "(pointer: coarse)" in styles
    assert "user-select: none" in styles


# ---- D12: Citations rendering, clamping, ToolGroup render-time expansion, and jump-to-source


@needs_node
def test_d12_citation_body_renders_clamps_toggles_and_guards_jump():
    """D12: CitationBody renders citations with attribution, non-nested Show more/Show less toggle with stopPropagation, non-empty selection guard, non-clickable card when canJumpCitation is false, and preserves ordinary blockquotes."""
    long_lines = "\n".join(f"Line {i}: " + ("cache invalidation detail " * 3) for i in range(1, 9))
    long_quote = "> [12:34 · assistant #42]\n" + "\n".join(f"> {ln}" for ln in long_lines.splitlines())

    got = _run_react(
        r"""
const env = makeReactEnv();
const R = env.ReactStub;
const mod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const CitationBody = mod.CitationBody;
const ChatActionsContext = mod.ChatActionsContext;

// Detect citingIndex prop name used by CitationBody
const fnSrc = (CitationBody.$$typeof === env.MEMO_SYM ? CitationBody.type : CitationBody).toString();
const idxProp = /\bcitingIndex\b/.test(fnSrc) ? "citingIndex" : /\bitemIndex\b/.test(fnSrc) ? "itemIndex" : "index";

const jumps = [];
const makeActions = (canJump) => ({
  onCiteJump: (cit, idx) => jumps.push({ cit, idx }),
  canJumpCitation: () => canJump,
});

// 1. Clickable citation + plain follow-up
const tree1 = env.renderTree(
  R.createElement(
    ChatActionsContext.Provider,
    { value: makeActions(true) },
    R.createElement(CitationBody, { text: ARGS.Q1 + "\n\nFollow up", [idxProp]: 50 })
  )
);
const citCards1 = env.findAll(tree1, (n) => env.hasClass(n, "flotilla-citation"));
const clickTarget1 = citCards1[0];
const clickableClick = clickTarget1?.props?.onClick
  || env.findAll(clickTarget1, (n) => typeof n.props?.onClick === "function")[0]?.props?.onClick;
if (clickableClick) clickableClick({ stopPropagation() {}, preventDefault() {}, target: {} });

// 2. Non-empty selection suppresses jump
env.setSelectionText("Cache invalidates");
const jumpsBeforeSel = jumps.length;
if (clickableClick) clickableClick({ stopPropagation() {}, preventDefault() {}, target: {} });
const jumpsAfterSel = jumps.length;
env.setSelectionText("");

// 3. Long citation: Show more / Show less toggle is NOT nested inside <button>, calls stopPropagation, toggles label
const envLong = makeReactEnv();
const RLong = envLong.ReactStub;
const modLong = envLong.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
envLong.renderTree(
  RLong.createElement(
    modLong.ChatActionsContext.Provider,
    { value: makeActions(true) },
    RLong.createElement(modLong.CitationBody, { text: ARGS.longQuote, [idxProp]: 51 })
  )
);
envLong.flushEffects();
const treeLong = envLong.renderTree(
  RLong.createElement(
    modLong.ChatActionsContext.Provider,
    { value: makeActions(true) },
    RLong.createElement(modLong.CitationBody, { text: ARGS.longQuote, [idxProp]: 51 })
  )
);
const toggleHits = envLong.findWithAncestors(
  treeLong,
  (n) => n.tag === "button" && /show more/i.test(envLong.textOf(n))
);
const nestedInButton = toggleHits.some((h) => h.ancestors.some((a) => a.tag === "button"));
let stoppedProp = false;
const jumpsBeforeToggle = jumps.length;
if (toggleHits[0]?.node?.props?.onClick) {
  toggleHits[0].node.props.onClick({
    stopPropagation() { stoppedProp = true; },
    preventDefault() {},
  });
}
const treeLongExpanded = envLong.renderTree(
  RLong.createElement(
    modLong.ChatActionsContext.Provider,
    { value: makeActions(true) },
    RLong.createElement(modLong.CitationBody, { text: ARGS.longQuote, [idxProp]: 51 })
  )
);
const showLessBtns = envLong.findAll(
  treeLongExpanded,
  (n) => n.tag === "button" && /show less/i.test(envLong.textOf(n))
);

// 4. Non-clickable when canJumpCitation returns false
const envDis = makeReactEnv();
const RDis = envDis.ReactStub;
const modDis = envDis.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const jumpsBeforeDisabled = jumps.length;
const treeDisabled = envDis.renderTree(
  RDis.createElement(
    modDis.ChatActionsContext.Provider,
    { value: makeActions(false) },
    RDis.createElement(modDis.CitationBody, { text: ARGS.Q1, [idxProp]: 52 })
  )
);
const disabledCard = envDis.findAll(treeDisabled, (n) => envDis.hasClass(n, "flotilla-citation"))[0];
const disabledRole = disabledCard?.props?.role ?? null;
const disabledTabIndex = disabledCard?.props?.tabIndex ?? null;
if (disabledCard?.props?.onClick) {
  disabledCard.props.onClick({ stopPropagation() {}, preventDefault() {} });
}

// 5. Ordinary blockquote renders without .flotilla-citation
const envPlain = makeReactEnv();
const RPlain = envPlain.ReactStub;
const modPlain = envPlain.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const treePlain = envPlain.renderTree(
  RPlain.createElement(
    modPlain.ChatActionsContext.Provider,
    { value: makeActions(true) },
    RPlain.createElement(modPlain.CitationBody, { text: "> ordinary quote", [idxProp]: 53 })
  )
);
const plainCitations = envPlain.findAll(treePlain, (n) => envPlain.hasClass(n, "flotilla-citation"));

console.log(JSON.stringify({
  citCount1: citCards1.length,
  citText1: env.textOf(citCards1[0]),
  jumpsCount1: jumps.length,
  firstJump: jumps[0] || null,
  selectionSuppressed: jumpsAfterSel === jumpsBeforeSel,
  showMoreCount: toggleHits.length,
  nestedInButton,
  stoppedProp,
  toggleDidNotJump: jumps.length === jumpsBeforeToggle,
  showLessCount: showLessBtns.length,
  disabledHasCard: Boolean(disabledCard),
  disabledRole,
  disabledTabIndex,
  disabledDidNotJump: jumps.length === jumpsBeforeDisabled,
  plainCitationCount: plainCitations.length,
  plainText: env.textOf(treePlain),
}));
""",
        {"Q1": Q1, "longQuote": long_quote},
    )
    assert got["citCount1"] == 1
    assert "12:34" in got["citText1"] and "assistant" in got["citText1"]
    assert "Cache invalidates on write." in got["citText1"]
    assert got["firstJump"] is not None
    assert got["firstJump"]["cit"]["index"] == 42
    assert got["firstJump"]["idx"] == 50
    assert got["selectionSuppressed"] is True

    assert got["showMoreCount"] == 1
    assert got["nestedInButton"] is False
    assert got["stoppedProp"] is True
    assert got["toggleDidNotJump"] is True
    assert got["showLessCount"] == 1

    assert got["disabledHasCard"] is True
    assert got["disabledRole"] != "button"
    assert got["disabledTabIndex"] is None
    assert got["disabledDidNotJump"] is True

    assert got["plainCitationCount"] == 0
    assert "> ordinary quote" in got["plainText"]


@needs_node
def test_d12_tool_group_compaction_indexing_hit_of_bounds_and_render_time_expansion():
    """D12: toBlocks handles skipped compactions without shifting tool indices, hitOf bounds inner < block.tools.length, and ToolGroup expands activeKey during render (before useEffect) so [data-chat-index] is immediately mounted."""
    got = _run_react(
        r"""
const env = makeReactEnv();
const R = env.ReactStub;
const mod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
const chatTabMod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatTab.tsx"));
const toBlocks = mod.toBlocks;
const hitOf = chatTabMod.hitOf;
const ChatBlockView = mod.ChatBlockView;
const sampleTs = ARGS.ts;

const t1 = { kind: "tool", ts: sampleTs, id: "t1", tool: "Read", input: "a.ts", result: "content A", result_ts: sampleTs, error: false };
const comp = { kind: "compaction", ts: sampleTs };
const t2 = { kind: "tool", ts: sampleTs, id: "t2", tool: "Bash", input: "echo ok", result: "ok", result_ts: sampleTs, error: false };

// With compaction hidden (compaction = false), indices are: 10=t1, 11=comp(skipped), 12=t2
const blocks = toBlocks([t1, comp, t2], 10, false);
const hit11 = typeof hitOf === "function" ? hitOf(blocks, 11) : null;
const hit12 = typeof hitOf === "function" ? hitOf(blocks, 12) : null;
const hit99 = typeof hitOf === "function" ? hitOf(blocks, 99) : null;

const targetBlock = hit12 ? blocks[hit12.position] : blocks[0];
const sessionsSet = new Set();

// Render initially with hit = undefined (tools collapsed), then transition to hit = hit12.inner WITHOUT flushing effects
const treeClosed = env.renderTree(
  R.createElement(ChatBlockView, { block: targetBlock, sessions: sessionsSet, hit: undefined })
);
const openBefore = env.findAll(treeClosed, (n) => n.props["data-chat-index"] === "12" || n.props["data-chat-index"] === 12);

const treeTargeted = env.renderTree(
  R.createElement(ChatBlockView, { block: targetBlock, sessions: sessionsSet, hit: hit12 ? hit12.inner : undefined })
);
// Do NOT call env.flushEffects() — ToolGroup must expand during render!
const openImmediately = env.findAll(
  treeTargeted,
  (n) => String(n.props["data-chat-index"]) === "12"
);
const hasResultImmediately = env.textOf(treeTargeted).includes("ok");

// Also verify out-of-bounds inner hit does not crash ToolGroup
let outOfBoundsCrashed = false;
try {
  env.renderTree(
    R.createElement(ChatBlockView, { block: targetBlock, sessions: sessionsSet, hit: 999 })
  );
} catch (e) {
  outOfBoundsCrashed = true;
}

console.log(JSON.stringify({
  hasHitOf: typeof hitOf === "function",
  blockCount: blocks.length,
  blockKeys: blocks.map((b) => b.key),
  hit11,
  hit12,
  hit99,
  openBeforeCount: openBefore.length,
  openImmediatelyCount: openImmediately.length,
  hasResultImmediately,
  outOfBoundsCrashed,
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["hasHitOf"] is True
    assert got["hit11"] is None, f"skipped compaction at 11 must not match a tool: {got}"
    assert got["hit12"] is not None, f"tool at absolute index 12 must resolve via hitOf: {got}"
    assert got["hit99"] is None
    assert got["openImmediatelyCount"] >= 1, f"ToolGroup must expand during render before useEffect: {got}"
    assert got["hasResultImmediately"] is True
    assert got["outOfBoundsCrashed"] is False


@needs_node
def test_d12_chat_tab_opens_out_of_page_citation_from_pending_message():
    """D12: Render a pending message and navigate to its cited item outside the live page."""
    calls = _run_react(
        CHAT_TAB_SETUP_JS
        + r"""
const { env, chatTabMod } = makeChatTabHarness();
const goToCalls = [];
const state = makeChatState({
  items: [{ kind: "assistant", ts: ARGS.ts, text: "More recent reply" }],
  from: 50, goToCalls,
});
state.queue.data = [
  { id: "q1", text: ARGS.quote, state: "queued", ts: ARGS.ts, sent_ts: null, reason: null },
];
const tree = env.renderAndSettle(() => env.ReactStub.createElement(chatTabMod.ChatTab, {
  session: makeSessionRow("implementer"), state, sessions: new Set(["implementer"]),
  refreshBoard: async () => {}, active: true, finder: false, live: false,
}));
const card = env.findAll(tree, n => env.hasClass(n, "flotilla-citation"))[0];
if (!card) throw new Error("Missing citation in pending message: " + env.textOf(tree));
const clickable = card.props.onClick ? card : env.findAll(card, n => n.props.onClick)[0];
fireReactBubble(clickable, "onClick", { target: env.ensureDomEl(clickable) });
console.log(JSON.stringify(goToCalls));
""",
        {"ts": TS_WINTER, "quote": Q1},
    )
    assert calls == [{"around": 42}]


# ---- D13: @mentions autocomplete in MentionMenu & ChatTab


@needs_node
def test_d13_mention_menu_renders_listbox_tags_tokens_and_mouse_down():
    """D13/D8: MentionMenu renders role='listbox' with aria-label, displays parent/agent/subagent/status tags, shows @token only when label !== token, prevents default on mouseDown, and invokes selection callback on click."""
    got = _run_react(
        r"""
const env = makeReactEnv();
const R = env.ReactStub;
const mod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/MentionMenu.tsx"));
const MentionMenu = mod.MentionMenu || mod.default;
const fnSrc = (MentionMenu.$$typeof === env.MEMO_SYM ? MentionMenu.type : MentionMenu).toString();

const listProp = /\bcandidates\b/.test(fnSrc) ? "candidates" : /\bitems\b/.test(fnSrc) ? "items" : "options";
const activeProp = /\bactiveIndex\b/.test(fnSrc) ? "activeIndex" : /\bselectedIndex\b/.test(fnSrc) ? "selectedIndex" : "active";
const selectProp = /\bonSelect\b/.test(fnSrc) ? "onSelect" : /\bonPick\b/.test(fnSrc) ? "onPick" : "onChoose";
const parentProp = /\bcurrentParent\b/.test(fnSrc) ? "currentParent" : "parent";

const candidates = [
  { kind: "subagent", token: "d1", label: "Check CSS contrast", detail: "antigravity · gemini · d1", status: "running", active: true },
  { kind: "child", token: "implementer", label: "implementer", detail: "Builds flotilla", status: "idle", active: true },
  { kind: "child", token: "implementer-rev", label: "Reviewer", detail: "Reviews diffs", status: "busy", active: true },
  { kind: "session", token: "manager", label: "manager", detail: "Coordinates cards", status: "idle", active: true },
  { kind: "session", token: "scraper", label: "scraper", detail: "Scrapes court records", status: "stopped", active: false },
];

const picked = [];
const tree = env.renderTree(
  R.createElement(MentionMenu, {
    [listProp]: candidates,
    [activeProp]: 2,
    [selectProp]: (c) => picked.push(c),
    [parentProp]: "implementer",
  })
);

const listbox = env.findAll(tree, (n) => n.props.role === "listbox")[0] || null;
const options = env.findAll(tree, (n) => n.props.role === "option");
const optionSummaries = options.map((opt) => ({
  text: env.textOf(opt),
  selected: opt.props["aria-selected"] === true || opt.props["aria-selected"] === "true",
  hasMouseDown: typeof opt.props.onMouseDown === "function",
  hasClick: typeof opt.props.onClick === "function",
}));

let mouseDownPrevented = false;
let mouseDownStopped = false;
let curMd = options[0] || null;
while (curMd && !mouseDownStopped) {
  if (typeof curMd.props?.onMouseDown === "function") {
    curMd.props.onMouseDown({
      preventDefault() { mouseDownPrevented = true; },
      stopPropagation() { mouseDownStopped = true; },
    });
  }
  curMd = curMd._parent || null;
}
if (options[0]?.props?.onClick) {
  options[0].props.onClick({ preventDefault() {}, stopPropagation() {} });
}

console.log(JSON.stringify({
  hasListbox: Boolean(listbox),
  ariaLabel: listbox?.props?.["aria-label"] ?? null,
  hasMenuClass: listbox ? env.hasClass(listbox, "flotilla-mention-menu") : false,
  optionCount: options.length,
  optionSummaries,
  mouseDownPrevented,
  pickedTokens: picked.map((c) => c.token),
}));
""",
    )
    assert got["hasListbox"] is True
    assert got["ariaLabel"] == "Mention a session or subagent"
    assert got["hasMenuClass"] is True
    assert got["optionCount"] == 5

    rows = got["optionSummaries"]
    # Active index 2 is selected
    assert [r["selected"] for r in rows] == [False, False, True, False, False]

    # Row 0: subagent d1 (label !== token -> shows both label and @d1 + subagent tag + detail)
    assert "subagent" in rows[0]["text"].lower()
    assert "Check CSS contrast" in rows[0]["text"]
    assert "@d1" in rows[0]["text"]
    assert "antigravity · gemini · d1" in rows[0]["text"]

    # Row 1: parent session (token === currentParent -> "parent" tag)
    assert "parent" in rows[1]["text"].lower()
    assert "implementer" in rows[1]["text"]

    # Row 2: child agent (token !== currentParent -> "agent" tag, label !== token -> shows @implementer-rev)
    assert "agent" in rows[2]["text"].lower()
    assert "Reviewer" in rows[2]["text"]
    assert "@implementer-rev" in rows[2]["text"]

    # Row 3: active session (label === token -> no redundant @manager, shows status tag)
    assert "manager" in rows[3]["text"]
    assert "@manager" not in rows[3]["text"]
    assert "idle" in rows[3]["text"].lower()

    # Row 4: stopped session
    assert "scraper" in rows[4]["text"]
    assert "stopped" in rows[4]["text"].lower()

    assert got["mouseDownPrevented"] is True
    assert got["pickedTokens"] == ["d1"]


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


@needs_node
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


# ---- Regression tests for review fixes (D11, D12, D13)

CHAT_TAB_SETUP_JS = r"""
function makeSessionRow(name, extra = {}) {
  return {
    name,
    id: `id-${name}`,
    driver: "claude",
    role: "worker",
    screen: `flotilla_${name}`,
    dir: `/w/${name}`,
    started: "2026-12-15T09:00:00Z",
    running: true,
    status: "idle",
    session_id: `sid-${name}`,
    capabilities: { streaming: true, images: true, questions: true, subagents: true, delegates: true, interrupt: true },
    harness: { state: "current", behind: 0, since: null, loaded: null },
    usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
    attention: [],
    activity: null,
    flags: [],
    claude_name: null,
    model: "opus",
    effort: null,
    workspaces: [],
    notes: [],
    context: null,
    summary: `Summary for ${name}`,
    compactions: 0,
    background_tasks: [],
    runs: [],
    draft: "",
    draft_ts: null,
    parent: null,
    title: null,
    isolated: false,
    notify_parent: false,
    ...extra,
  };
}

function makeChatTabHarness(opts = {}) {
  const modelPath = path.resolve(FRONTEND, "src/entities/sessions/model.ts");
  const realModel = makeReactEnv().loadModule(modelPath);
  const savedDrafts = [];
  const sessionsList = opts.sessionsList || [
    makeSessionRow("implementer"),
    makeSessionRow("manager", { summary: "Coordinates cards" }),
  ];
  const sessionsObj = Object.fromEntries(sessionsList.map((s) => [s.name, s]));
  const boardValue = {
    board: {
      data: {
        sessions: sessionsObj,
        flags: [],
        graph: { edges: [["manager", "*"]] },
        driver_models: {},
        driver_capabilities: {},
      },
    },
    workspaces: { data: [] },
    graphEdges: { data: { pairs: [] } },
    polling: { running: false, refresh: async () => {} },
    refresh: async () => {},
    renameLocal: () => {},
    updateDraftLocal: () => {},
  };

  const env = makeReactEnv({
    fakeTimers: true,
    trackUnmount: true,
    moduleOverrides: {
      [path.resolve(FRONTEND, "src/entities/sessions/LiveBubble.tsx")]: { LiveBubble: () => null },
      [path.resolve(FRONTEND, "src/entities/sessions/WorkingLine.tsx")]: { WorkingLine: () => null },
      [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
        BOARD_POLL_MS: 2000,
        useBoard: () => boardValue,
        useOptionalBoard: () => boardValue,
      },
      [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
        useNotify: () => ({ alerts: [] }),
      },
      [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { useNarrow: () => false },
      [path.resolve(FRONTEND, "src/ui/useTouchTyping.ts")]: { useTouchTyping: () => false },
      [path.resolve(FRONTEND, "src/entities/sessions/thinking.ts")]: {
        THINKING_MODES: ["off", "short", "full"],
        setThinkingMode: () => {},
        useThinkingMode: () => "full",
      },
      [modelPath]: {
        ...realModel,
        saveSessionDraft: async (name, text) => {
          savedDrafts.push({ name, text });
          return { draft: text };
        },
        fetchSubagents: async () => opts.subagents || [],
        markSessionSeen: async () => ({ changed: false, resolved: 0, chat_seen_ts: null }),
      },
    },
  });

  const chatTabMod = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatTab.tsx"));
  return { env, chatTabMod, savedDrafts, sessionsObj };
}

function makeChatState({ items = [], from = 0, away = null, awayItems = null, awayFrom = 0, goToCalls = [] } = {}) {
  const page = { items, from, cursor: String(from + items.length), session_id: "sid-1", since: "2026-12-15T09:00:00Z" };
  const awayPage = awayItems
    ? { items: awayItems, from: awayFrom, cursor: String(awayFrom + awayItems.length), session_id: "sid-1", since: "2026-12-15T09:00:00Z" }
    : null;
  return {
    chat: { data: page, loading: false, error: null, load: async () => page, clear: () => {} },
    polling: { running: false, refresh: async () => {} },
    queue: { data: [], loading: false, error: null, load: async () => [], clear: () => {} },
    queuePolling: { running: false, refresh: async () => {} },
    away,
    awayChat: { data: awayPage, loading: false, error: null, load: async () => awayPage, clear: () => {} },
    goTo: (at) => { goToCalls.push(at); },
    latest: () => {},
  };
}

function fireReactBubble(vnode, handlerProp, event) {
  let stopped = false;
  const ev = {
    ...event,
    preventDefault() {
      if (typeof event.preventDefault === "function") event.preventDefault();
    },
    stopPropagation() {
      stopped = true;
      if (typeof event.stopPropagation === "function") event.stopPropagation();
    },
  };
  let cur = vnode;
  while (cur && !stopped) {
    const fn = cur.props?.[handlerProp];
    if (typeof fn === "function") fn(ev);
    cur = cur._parent || null;
  }
}
"""


@needs_node
def test_d12_local_jump_keeps_tool_block_mounted_and_expanded_after_hit_expires():
    """D12: Jumping to a tool block expands and highlights it, and when CITATION_HIT_MS expires and .flotilla-chat-hit clears, the ChatBlockView/ToolGroup instance stays mounted (not unmounted/remounted) with its expanded tool state preserved."""
    got = _run_react(
        CHAT_TAB_SETUP_JS
        + r"""
const { env, chatTabMod } = makeChatTabHarness();
const R = env.ReactStub;
const { ChatTab, CITATION_HIT_MS } = chatTabMod;
const sampleTs = ARGS.ts;
const session = makeSessionRow("implementer");
const sessionsSet = new Set(["implementer", "manager"]);

const items = [
  { kind: "tool", ts: sampleTs, id: "t10", tool: "Bash", input: "echo ok", result: "tool-output-10", result_ts: sampleTs, error: false },
  { kind: "assistant", ts: sampleTs, text: "> [12:34 · Bash #10]\n> tool-output-10\n\nSee tool above." },
];
const state = makeChatState({ items, from: 10 });

const render = () =>
  env.renderAndSettle(() =>
    R.createElement(ChatTab, {
      session,
      state,
      sessions: sessionsSet,
      refreshBoard: async () => {},
      active: true,
      finder: false,
      live: false,
    })
  );

const tree0 = render();
const collapseItems0 = env.findAll(tree0, (n) => env.hasClass(n, "ant-collapse-item"));
const openBefore = collapseItems0.map((n) => n.props["data-open"]);
const toolIdxBefore = env.findAll(tree0, (n) => String(n.props["data-chat-index"]) === "10").length;

// Click the citation pointing to tool #10
const citCard = env.findAll(tree0, (n) => env.hasClass(n, "flotilla-citation"))[0];
const clickFn = citCard?.props?.onClick
  || env.findAll(citCard, (n) => typeof n.props?.onClick === "function")[0]?.props?.onClick;
clickFn({ stopPropagation() {}, preventDefault() {}, target: env.ensureDomEl(citCard) });

const treeHit = render();
const hitsDuring = env.findAll(treeHit, (n) => env.hasClass(n, "flotilla-chat-hit")).length;
const openDuring = env.findAll(treeHit, (n) => env.hasClass(n, "ant-collapse-item")).map((n) => n.props["data-open"]);
const toolNodesDuring = env.findAll(treeHit, (n) => String(n.props["data-chat-index"]) === "10");
const toolMountPathsDuring = Array.from(env.mountCounts.entries())
  .filter(([p]) => p.endsWith("/ToolGroup"))
  .map(([p, c]) => ({ path: p, mounts: c }));
const blockViewMountPathsDuring = Array.from(env.mountCounts.entries())
  .filter(([p]) => p.endsWith("/GuardedChatBlock") || p.endsWith("/ChatBlockView"))
  .map(([p, c]) => ({ path: p, mounts: c }));

// Expire CITATION_HIT_MS so .flotilla-chat-hit clears
env.advanceTimers((CITATION_HIT_MS || 2500) + 50);
const treeAfter = render();
const hitsAfter = env.findAll(treeAfter, (n) => env.hasClass(n, "flotilla-chat-hit")).length;
const openAfter = env.findAll(treeAfter, (n) => env.hasClass(n, "ant-collapse-item")).map((n) => n.props["data-open"]);
const toolNodesAfter = env.findAll(treeAfter, (n) => String(n.props["data-chat-index"]) === "10");
const toolMountPathsAfter = Array.from(env.mountCounts.entries())
  .filter(([p]) => p.endsWith("/ToolGroup"))
  .map(([p, c]) => ({ path: p, mounts: c }));
const blockViewMountPathsAfter = Array.from(env.mountCounts.entries())
  .filter(([p]) => p.endsWith("/GuardedChatBlock") || p.endsWith("/ChatBlockView"))
  .map(([p, c]) => ({ path: p, mounts: c }));

console.log(JSON.stringify({
  citationHitMs: CITATION_HIT_MS,
  openBefore,
  toolIdxBefore,
  hitsDuring,
  openDuring,
  toolNodeCountDuring: toolNodesDuring.length,
  toolTextDuring: toolNodesDuring.map((n) => env.textOf(n)),
  toolMountPathsDuring,
  blockViewMountPathsDuring,
  hitsAfter,
  openAfter,
  toolNodeCountAfter: toolNodesAfter.length,
  toolTextAfter: toolNodesAfter.map((n) => env.textOf(n)),
  toolMountPathsAfter,
  blockViewMountPathsAfter,
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["citationHitMs"] == 2500
    assert got["openBefore"] == ["false"]
    assert got["toolIdxBefore"] == 0

    assert got["hitsDuring"] >= 1
    assert len(got["openDuring"]) >= 1 and all(v == "true" for v in got["openDuring"]), got
    assert got["toolNodeCountDuring"] >= 1
    assert any("tool-output-10" in t for t in got["toolTextDuring"])

    # After CITATION_HIT_MS expires: highlight clears, ChatBlockView & ToolGroup stayed mounted at the exact same paths (1 mount each), and tool remains open
    assert got["hitsAfter"] == 0
    assert got["openAfter"] == got["openDuring"], f"ToolGroup collapsed (unmounted/remounted) when hit cleared: {got}"
    assert got["toolNodeCountAfter"] >= 1
    assert any("tool-output-10" in t for t in got["toolTextAfter"])
    assert got["toolMountPathsAfter"] == got["toolMountPathsDuring"]
    assert len(got["toolMountPathsAfter"]) == 1 and got["toolMountPathsAfter"][0]["mounts"] == 1
    assert got["blockViewMountPathsAfter"] == got["blockViewMountPathsDuring"]
    assert all(entry["mounts"] == 1 for entry in got["blockViewMountPathsAfter"]), got["blockViewMountPathsAfter"]


@needs_node
def test_d12_away_page_in_page_citation_jump_does_not_scroll_back_to_around():
    """D12: On an away page (around: 0), clicking an in-page citation (#15) scrolls to #15 without calling goTo, and after CITATION_HIT_MS expires it does NOT scroll back to #0 (awayHit stays cleared until away or session.name changes)."""
    got = _run_react(
        CHAT_TAB_SETUP_JS
        + r"""
const { env, chatTabMod } = makeChatTabHarness();
const R = env.ReactStub;
const { ChatTab, CITATION_HIT_MS } = chatTabMod;
const sampleTs = ARGS.ts;
const sessionsSet = new Set(["implementer", "other"]);

const awayItems = Array.from({ length: 20 }, (_, i) => {
  if (i === 0) return { kind: "assistant", ts: sampleTs, text: "Anchor item zero" };
  if (i === 15) return { kind: "assistant", ts: sampleTs, text: "Target item fifteen" };
  if (i === 19) return { kind: "user", ts: sampleTs, text: "> [12:34 · assistant #15]\n> Target item fifteen\n\nCheck #15" };
  return { kind: "assistant", ts: sampleTs, text: `Away item ${i}` };
});
const liveItems = Array.from({ length: 5 }, (_, i) => ({
  kind: "assistant",
  ts: sampleTs,
  text: `Live item ${20 + i}`,
}));

const goToCalls = [];
let currentSession = makeSessionRow("implementer");
let currentState = makeChatState({
  items: liveItems,
  from: 20,
  away: { around: 0 },
  awayItems,
  awayFrom: 0,
  goToCalls,
});

const render = () =>
  env.renderAndSettle(() =>
    R.createElement(ChatTab, {
      session: currentSession,
      state: currentState,
      sessions: sessionsSet,
      refreshBoard: async () => {},
      active: true,
      finder: false,
      live: false,
    })
  );

const hitIndicesOf = (tree) =>
  env.findAll(tree, (n) => env.hasClass(n, "flotilla-chat-hit"))
    .flatMap((h) => {
      const own = h.props["data-chat-index"];
      if (own !== undefined) return [String(own)];
      return env.findAll(h, (c) => c.props["data-chat-index"] !== undefined).map((c) => String(c.props["data-chat-index"]));
    });

const scrolledIndicesOf = (entries) =>
  entries.map((e) => (e.chatIndex !== null ? e.chatIndex : e.descendantIndices[0] ?? null));

// 1. Initial away page load: highlights and scrolls to #0
const treeInit = render();
const initHitIndices = hitIndicesOf(treeInit);
const initScrolls = scrolledIndicesOf(env.scrollLog);
env.scrollLog.length = 0;

// 2. Click in-page citation pointing to #15
const citCard = env.findAll(treeInit, (n) => env.hasClass(n, "flotilla-citation"))[0];
const clickFn = citCard?.props?.onClick
  || env.findAll(citCard, (n) => typeof n.props?.onClick === "function")[0]?.props?.onClick;
clickFn({ stopPropagation() {}, preventDefault() {}, target: env.ensureDomEl(citCard) });

const treeJump = render();
const jumpHitIndices = hitIndicesOf(treeJump);
const jumpScrolls = scrolledIndicesOf(env.scrollLog);
const jumpBlocks = env.scrollLog.map((e) => e.arg?.block ?? null);
env.scrollLog.length = 0;

// 3. Expire CITATION_HIT_MS: must NOT scroll back to #0 or restore awayHit on #0
env.advanceTimers((CITATION_HIT_MS || 2500) + 50);
const treeExpired = render();
const expiredHitIndices = hitIndicesOf(treeExpired);
const expiredScrolls = scrolledIndicesOf(env.scrollLog);
env.scrollLog.length = 0;

// 4. Changing away (e.g. around: 3) re-enables awayHit and scrolls to #3
currentState = makeChatState({
  items: liveItems,
  from: 20,
  away: { around: 3 },
  awayItems,
  awayFrom: 0,
  goToCalls,
});
const treeNewAway = render();
const newAwayHitIndices = hitIndicesOf(treeNewAway);
const newAwayScrolls = scrolledIndicesOf(env.scrollLog);
env.scrollLog.length = 0;

// 5. Jump in-page to #15 again, expire CITATION_HIT_MS, then change session.name with same away reference -> re-enables awayHit
const citCard2 = env.findAll(treeNewAway, (n) => env.hasClass(n, "flotilla-citation"))[0];
const clickFn2 = citCard2?.props?.onClick
  || env.findAll(citCard2, (n) => typeof n.props?.onClick === "function")[0]?.props?.onClick;
clickFn2({ stopPropagation() {}, preventDefault() {}, target: env.ensureDomEl(citCard2) });
render();
env.advanceTimers((CITATION_HIT_MS || 2500) + 50);
render();
env.scrollLog.length = 0;

currentSession = makeSessionRow("other");
const treeNewSession = render();
const newSessionHitIndices = hitIndicesOf(treeNewSession);
const newSessionScrolls = scrolledIndicesOf(env.scrollLog);

console.log(JSON.stringify({
  goToCalls,
  initHitIndices,
  initScrolls,
  jumpHitIndices,
  jumpScrolls,
  jumpBlocks,
  expiredHitIndices,
  expiredScrolls,
  newAwayHitIndices,
  newAwayScrolls,
  newSessionHitIndices,
  newSessionScrolls,
}));
""",
        {"ts": TS_WINTER},
    )
    assert got["goToCalls"] == []
    assert got["initHitIndices"] == ["0"]
    assert "0" in got["initScrolls"]

    assert got["jumpHitIndices"] == ["15"]
    assert "15" in got["jumpScrolls"]
    assert "center" in got["jumpBlocks"]

    # After CITATION_HIT_MS expires: awayHit stays cleared and does NOT scroll back to #0
    assert got["expiredHitIndices"] == [], f"awayHit must stay cleared after localJump expires: {got}"
    assert got["expiredScrolls"] == [], f"must not scroll back to #0 after localJump expires: {got}"

    # Changing away or session.name re-enables awayHit
    assert got["newAwayHitIndices"] == ["3"]
    assert "3" in got["newAwayScrolls"]
    assert got["newSessionHitIndices"] == ["3"]
    assert "3" in got["newSessionScrolls"]


@needs_node
def test_d13_mention_menu_pointer_release_outside_and_outside_tap_close_menu_and_flush_draft():
    """D13: Releasing pointerup outside .flotilla-mention-menu on window clears the pointer guard so textarea blur closes MentionMenu and flushes draft.onBlur(); tapping outside closes MentionMenu when focus already left the textarea."""
    got = _run_react(
        CHAT_TAB_SETUP_JS
        + r"""
const sampleTs = ARGS.ts;
const sessionsSet = new Set(["implementer", "manager"]);

const flushMicrotasks = async () => {
  for (let i = 0; i < 6; i++) await Promise.resolve();
};

async function runCaseA() {
  // Case A: pointerdown inside .flotilla-mention-menu -> pointerup OUTSIDE on window -> textarea blur
  const { env, chatTabMod, savedDrafts } = makeChatTabHarness();
  const R = env.ReactStub;
  const { ChatTab } = chatTabMod;
  const session = makeSessionRow("implementer");
  const state = makeChatState({ items: [{ kind: "assistant", ts: sampleTs, text: "ready" }], from: 0 });

  const render = () =>
    env.renderAndSettle(() =>
      R.createElement(ChatTab, {
        session,
        state,
        sessions: sessionsSet,
        refreshBoard: async () => {},
        active: true,
        finder: false,
        live: false,
      })
    );

  let tree = render();
  const ta = env.findAll(tree, (n) => n.tag === "textarea")[0];
  const taEl = env.ensureDomEl(ta);
  taEl.focus();
  if (typeof ta.props.onFocus === "function") ta.props.onFocus({ target: taEl, currentTarget: taEl });
  tree = render();
  const taFocused = env.findAll(tree, (n) => n.tag === "textarea")[0];
  taEl.value = "@man";
  taEl.selectionStart = 4;
  taEl.selectionEnd = 4;
  taFocused.props.onChange({ target: taEl, currentTarget: taEl });
  if (typeof taFocused.props.onSelect === "function") taFocused.props.onSelect({ target: taEl, currentTarget: taEl });
  tree = render();
  await flushMicrotasks();

  const listboxOpen = env.findAll(tree, (n) => n.props.role === "listbox");
  const firstOption = env.findAll(tree, (n) => n.props.role === "option")[0];
  const draftsBeforeBlur = savedDrafts.length;

  // Press pointerdown inside .flotilla-mention-menu
  const optEl = env.ensureDomEl(firstOption);
  fireReactBubble(firstOption, "onPointerDown", { target: optEl, pointerId: 1, pointerType: "mouse" });
  env.dispatchDocument("pointerdown", { target: optEl, pointerId: 1, pointerType: "mouse" });
  env.dispatchWindow("pointerdown", { target: optEl, pointerId: 1, pointerType: "mouse" });

  // Release pointerup OUTSIDE the menu on window (menu's own onPointerUp does NOT fire)
  const outsideEl = env.makeOutsideElement("flotilla-outside-release");
  env.dispatchWindow("pointerup", { target: outsideEl, pointerId: 1, pointerType: "mouse" });
  env.dispatchDocument("pointerup", { target: outsideEl, pointerId: 1, pointerType: "mouse" });

  // Now textarea blurs to outside
  tree = render();
  const taNow = env.findAll(tree, (n) => n.tag === "textarea")[0];
  env.documentObj.activeElement = outsideEl;
  taNow.props.onBlur({ target: taEl, currentTarget: taEl, relatedTarget: outsideEl });
  tree = render();
  await flushMicrotasks();

  return {
    openCount: listboxOpen.length,
    draftsBeforeBlur,
    closedCountAfterBlur: env.findAll(tree, (n) => n.props.role === "listbox").length,
    savedDraftsAfterBlur: savedDrafts,
  };
}

async function runCaseB() {
  // Case B: pointerdown inside menu -> textarea blurs during interaction (menu stays open) -> pointerup -> outside tap closes menu even though focus already left textarea
  const { env, chatTabMod, savedDrafts } = makeChatTabHarness();
  const R = env.ReactStub;
  const { ChatTab } = chatTabMod;
  const session = makeSessionRow("implementer");
  const state = makeChatState({ items: [{ kind: "assistant", ts: sampleTs, text: "ready" }], from: 0 });

  const render = () =>
    env.renderAndSettle(() =>
      R.createElement(ChatTab, {
        session,
        state,
        sessions: sessionsSet,
        refreshBoard: async () => {},
        active: true,
        finder: false,
        live: false,
      })
    );

  let tree = render();
  const ta = env.findAll(tree, (n) => n.tag === "textarea")[0];
  const taEl = env.ensureDomEl(ta);
  taEl.focus();
  if (typeof ta.props.onFocus === "function") ta.props.onFocus({ target: taEl, currentTarget: taEl });
  tree = render();
  const taFocused = env.findAll(tree, (n) => n.tag === "textarea")[0];
  taEl.value = "@man";
  taEl.selectionStart = 4;
  taEl.selectionEnd = 4;
  taFocused.props.onChange({ target: taEl, currentTarget: taEl });
  if (typeof taFocused.props.onSelect === "function") taFocused.props.onSelect({ target: taEl, currentTarget: taEl });
  tree = render();
  await flushMicrotasks();

  const firstOption = env.findAll(tree, (n) => n.props.role === "option")[0];
  const optEl = env.ensureDomEl(firstOption);
  const outsideEl = env.makeOutsideElement("flotilla-outside-tap");

  // 1. Touch/pointer down inside .flotilla-mention-menu
  fireReactBubble(firstOption, "onPointerDown", { target: optEl, pointerId: 2, pointerType: "touch" });
  env.dispatchDocument("pointerdown", { target: optEl, pointerId: 2, pointerType: "touch" });
  env.dispatchWindow("pointerdown", { target: optEl, pointerId: 2, pointerType: "touch" });

  // 2. Textarea blurs while pointer is active in menu -> menu stays open so user can scroll/pick
  const taNow = env.findAll(tree, (n) => n.tag === "textarea")[0];
  env.documentObj.activeElement = outsideEl;
  taNow.props.onBlur({ target: taEl, currentTarget: taEl, relatedTarget: null });
  tree = render();
  await flushMicrotasks();
  const openDuringMenuPointer = env.findAll(tree, (n) => n.props.role === "listbox").length;

  // 3. Pointer releases inside menu (focus is still NOT back on textarea)
  fireReactBubble(firstOption, "onPointerUp", { target: optEl, pointerId: 2, pointerType: "touch" });
  env.dispatchDocument("pointerup", { target: optEl, pointerId: 2, pointerType: "touch" });
  env.dispatchWindow("pointerup", { target: optEl, pointerId: 2, pointerType: "touch" });
  tree = render();
  await flushMicrotasks();

  // 4. User taps outside (no new textarea blur since focus already left)
  env.dispatchDocument("pointerdown", { target: outsideEl, pointerId: 3, pointerType: "touch" });
  env.dispatchWindow("pointerdown", { target: outsideEl, pointerId: 3, pointerType: "touch" });
  env.dispatchDocument("pointerup", { target: outsideEl, pointerId: 3, pointerType: "touch" });
  env.dispatchWindow("pointerup", { target: outsideEl, pointerId: 3, pointerType: "touch" });
  tree = render();
  await flushMicrotasks();

  return {
    openDuringMenuPointer,
    closedCountAfterOutsideTap: env.findAll(tree, (n) => n.props.role === "listbox").length,
    savedDraftsAfterOutsideTap: savedDrafts,
  };
}

return (async () => {
  console.log(JSON.stringify({ caseA: await runCaseA(), caseB: await runCaseB() }));
})();
""",
        {"ts": TS_WINTER},
    )
    case_a = got["caseA"]
    assert case_a["openCount"] == 1
    assert case_a["draftsBeforeBlur"] == 0
    assert case_a["closedCountAfterBlur"] == 0, f"MentionMenu stayed stuck open after window pointerup + blur: {case_a}"
    assert case_a["savedDraftsAfterBlur"] == [{"name": "implementer", "text": "@man"}], case_a

    case_b = got["caseB"]
    assert case_b["openDuringMenuPointer"] == 1, f"MentionMenu should stay open during menu pointer interaction: {case_b}"
    assert case_b["closedCountAfterOutsideTap"] == 0, f"MentionMenu must close on outside tap when focus already left textarea: {case_b}"
    assert case_b["savedDraftsAfterOutsideTap"] == [{"name": "implementer", "text": "@man"}], case_b


@needs_node
def test_d11_thinking_block_without_index_omits_data_chat_source_and_with_index_emits_attrs():
    """D11: ThinkingBlock without index (LiveBubble streaming) omits data-chat-source and data-chat-index so mid-stream thinking cannot be selection-quoted; with a numeric index (including 0) it emits data-chat-source='thinking' and data-chat-index."""
    got = _run_react(
        r"""
let currentMode = "full";
const env = makeReactEnv({
  moduleOverrides: {
    [path.resolve(FRONTEND, "src/entities/sessions/thinking.ts")]: {
      THINKING_MODES: ["off", "short", "full"],
      setThinkingMode: () => {},
      useThinkingMode: () => currentMode,
    },
  },
});
const R = env.ReactStub;
const { ThinkingBlock } = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ThinkingBlock.tsx"));
const item = { kind: "thinking", ts: ARGS.ts, text: "Mid-stream thought" };

const inspect = (props, mode = "full") => {
  currentMode = mode;
  const tree = env.renderTree(R.createElement(ThinkingBlock, props));
  const sources = env.findAll(tree, (n) => n.props["data-chat-source"] !== undefined).map((n) => n.props["data-chat-source"]);
  const indices = env.findAll(tree, (n) => n.props["data-chat-index"] !== undefined).map((n) => String(n.props["data-chat-index"]));
  const timestamps = env.findAll(tree, (n) => n.props["data-chat-ts"] !== undefined).map((n) => n.props["data-chat-ts"]);
  const quoteBtns = env.findAll(
    tree,
    (n) => n.tag === "button" && (env.hasClass(n, "flotilla-item-quote") || env.textOf(n).trim() === "Quote")
  );
  return { text: env.textOf(tree), sources, indices, timestamps, quoteBtnCount: quoteBtns.length };
};

console.log(JSON.stringify({
  liveFull: inspect({ item, hit: false }, "full"),
  liveShort: inspect({ item, hit: false }, "short"),
  indexedZero: inspect({ item, hit: false, index: 0, onQuote: () => {} }, "full"),
  indexedSeven: inspect({ item, hit: false, index: 7 }, "full"),
}));
""",
        {"ts": TS_WINTER},
    )
    for key in ("liveFull", "liveShort"):
        res = got[key]
        assert "Mid-stream thought" in res["text"], (key, res)
        assert res["sources"] == [], f"ThinkingBlock without index must not emit data-chat-source: {res}"
        assert res["indices"] == [], f"ThinkingBlock without index must not emit data-chat-index: {res}"
        assert res["quoteBtnCount"] == 0, (key, res)

    assert got["indexedZero"]["sources"] == ["thinking"]
    assert got["indexedZero"]["indices"] == ["0"]
    assert got["indexedZero"]["timestamps"] == [TS_WINTER]
    assert got["indexedZero"]["quoteBtnCount"] == 1

    assert got["indexedSeven"]["sources"] == ["thinking"]
    assert got["indexedSeven"]["indices"] == ["7"]
    assert got["indexedSeven"]["timestamps"] == [TS_WINTER]
    assert got["indexedSeven"]["quoteBtnCount"] == 0
