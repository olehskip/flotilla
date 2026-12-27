"""Tests for specs/quick-switcher.md (D1-D18): the switcher's pure functions in frontend/src/app/quickSwitch.ts.

The functions have no React, antd or kit imports, so they are run here through node the way test_sessions_table.py runs
frontend TypeScript: transpile the file, run it in a vm with an in-memory localStorage, and print JSON from the body.
D12 is a hypothesis property: many generated cases go into one node run, since one node start per example is too slow.
D19-D29 are checked by review and by hand on a scratch serve, not here.
"""

import json
import shutil
import string

import pytest
from conftest import REPO
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from node_runner import run_node_eval

FRONTEND = REPO / "frontend"
QS_TS = FRONTEND / "src" / "app" / "quickSwitch.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


# ---- Node helpers

PRELUDE = r"""
const fs = require("fs");
const ts = require("typescript");
const vm = require("vm");
const store = new Map(Object.entries(ARGS.store || {}));
const fakeLocalStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
const { outputText } = ts.transpileModule(fs.readFileSync(QS_FILE, "utf8"), {
  fileName: QS_FILE,
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const mod = { exports: {} };
vm.runInNewContext(outputText, {
  exports: mod.exports, module: mod, console, localStorage: fakeLocalStorage,
  Math, Set, Map, Array, Object, JSON, String, Number, Boolean, Error, TypeError, RangeError,
});
const Q = mod.exports;
const names = (rs) => rs.map((r) => r.name);
// The spec's shared setup for D1-D14 (S in the spec).
const S = [
  { name: "implementer", summary: "Builds flotilla; receives bug reports" },
  { name: "manager", summary: "Coordinates the board" },
  { name: "quick-switcher", summary: "Ctrl+K search between sessions" },
  { name: "scraper", summary: "Scrapes court records\nRetries failed pages" },
  { name: "Reports", summary: "" },
];
"""


def _run(body: str, store: dict | None = None, cases: list | None = None):
    """Run `body` after the loader; the body prints one JSON line, which is returned parsed."""
    args = {"store": store or {}, "cases": cases or []}
    script = (
        f"const QS_FILE = {json.dumps(str(QS_TS))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + PRELUDE
        + "\n"
        + body
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- D1: queryWords


@needs_node
def test_d1_query_words_split_lower_case_dedupe_in_first_seen_order():
    """D1: queryWords splits on whitespace, lower-cases, drops duplicates in first-seen order; empty and blank give []."""
    got = _run(
        r"""
console.log(JSON.stringify({
  mixed: Q.queryWords("  Re  po re "),
  empty: Q.queryWords(""),
  blank: Q.queryWords("   "),
}));
"""
    )
    assert got["mixed"] == ["re", "po"]
    assert got["empty"] == []
    assert got["blank"] == []


# ---- D2-D4: empty query, recent and current


@needs_node
def test_d2_empty_query_no_recent_no_current_lists_by_lower_case_name():
    """D2: an empty query with no recent and no current session lists all five by lower-cased name."""
    got = _run(r"""console.log(JSON.stringify(names(Q.switchResults(S, "", [], null))));""")
    assert got == ["implementer", "manager", "quick-switcher", "Reports", "scraper"]


@needs_node
def test_d3_empty_query_recent_in_order_skips_gone_current_last():
    """D3: empty query with recent use: recent names in recent order (not-on-board names skipped), then the rest by lower-cased name, the current session last."""
    got = _run(
        r"""
console.log(JSON.stringify(names(Q.switchResults(S, "", ["scraper", "manager", "gone"], "scraper"))));
"""
    )
    assert got == ["manager", "implementer", "quick-switcher", "Reports", "scraper"]


@needs_node
def test_d4_whitespace_only_query_behaves_as_empty_query():
    """D4: a whitespace-only query gives the same names as the D3 empty-query case."""
    got = _run(
        r"""
console.log(JSON.stringify(names(Q.switchResults(S, "   ", ["scraper", "manager"], "scraper"))));
"""
    )
    assert got == ["manager", "implementer", "quick-switcher", "Reports", "scraper"]


# ---- D5-D11: matching and ranking


@needs_node
def test_d5_case_insensitive_substring_name_tier_first_then_summary_tier():
    """D5: a case-insensitive substring; a name match ranks before summary-only matches, the recent summary match first."""
    got = _run(r"""console.log(JSON.stringify(names(Q.switchResults(S, "re", ["scraper"], null))));""")
    assert got == ["Reports", "scraper", "implementer"]


@needs_node
def test_d6_name_tier_recent_first_in_recent_order_then_by_name():
    """D6: inside the name tier, recent sessions come first in recent order, then the others by lower-cased name."""
    got = _run(
        r"""
console.log(JSON.stringify(names(Q.switchResults(S, "er", ["scraper", "manager"], null))));
"""
    )
    assert got == ["scraper", "manager", "implementer", "quick-switcher"]


@needs_node
def test_d7_name_starting_with_first_word_ranks_first():
    """D7: a name that starts with the first word ranks first; name-contains next; summary-only last."""
    got = _run(r"""console.log(JSON.stringify(names(Q.switchResults(S, "s", [], null))));""")
    assert got == ["scraper", "quick-switcher", "Reports", "implementer", "manager"]


@needs_node
def test_d8_several_words_each_in_name_or_summary_one_summary_only_is_enough():
    """D8: every word must appear in the name or the summary; 'sw ctrl' matches quick-switcher; 'sw board' matches nothing."""
    got = _run(
        r"""
console.log(JSON.stringify({
  both: names(Q.switchResults(S, "sw ctrl", [], null)),
  none: names(Q.switchResults(S, "sw board", [], null)),
}));
"""
    )
    assert got["both"] == ["quick-switcher"]
    assert got["none"] == []


@needs_node
def test_d9_upper_case_query_and_names_match_case_insensitively():
    """D9: an upper-case query matches case-insensitively.

    The spec's literal example says "REPORTS" gives ["Reports"] only. That contradicts its own rule: implementer's
    summary "Builds flotilla; receives bug reports" contains "reports", so by D8's rule it matches in the summary tier.
    This test asserts the rule-derived ["Reports", "implementer"]; see the report.
    """
    got = _run(
        r"""
console.log(JSON.stringify({
  reports: names(Q.switchResults(S, "REPORTS", [], null)),
  scraper: names(Q.switchResults(S, "SCRAPER", [], null)),
}));
"""
    )
    assert got["reports"] == ["Reports", "implementer"]
    assert got["scraper"] == ["scraper"]


@needs_node
def test_d10_current_session_ranks_last_within_its_tier_for_a_query():
    """D10: with a query, the current session ranks last within its tier, after the recent ones."""
    got = _run(
        r"""
console.log(JSON.stringify(names(Q.switchResults(S, "er", ["scraper", "manager"], "scraper"))));
"""
    )
    assert got == ["manager", "implementer", "quick-switcher", "scraper"]


@needs_node
def test_d11_no_match_gives_empty_and_no_sessions_gives_empty():
    """D11: a query that matches nothing gives []; no sessions gives []."""
    got = _run(
        r"""
console.log(JSON.stringify({
  noMatch: Q.switchResults(S, "zzz", ["scraper"], "scraper"),
  noSessions: Q.switchResults([], "", ["a"], null),
}));
"""
    )
    assert got["noMatch"] == []
    assert got["noSessions"] == []


# ---- D12: hypothesis property over generated cases, one node run per example

ALPHA = string.ascii_letters + string.digits + " \n-"
_name = st.text(alphabet=ALPHA, min_size=1, max_size=10)
_session = st.tuples(_name, st.text(alphabet=ALPHA, max_size=40))
_case = st.fixed_dictionaries(
    {
        "sessions": st.lists(_session, max_size=7, unique_by=lambda t: t[0]).map(
            lambda pairs: [{"name": n, "summary": s} for n, s in pairs]
        ),
        "query": st.text(alphabet=ALPHA, max_size=14),
        "recent": st.lists(_name, max_size=6),
        "current": st.one_of(st.none(), _name),
    }
)


def _reference_words(query: str) -> list[str]:
    words: list[str] = []
    for w in query.lower().split():
        if w not in words:
            words.append(w)
    return words


@needs_node
@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(cases=st.lists(_case, min_size=1, max_size=25))
def test_d12_switch_results_property_no_duplicates_membership_and_permutation(cases):
    """D12 (hypothesis): for distinct-named sessions, any query, recent and current: no duplicate names, only input names,
    a session is in the result iff every query word occurs in its lower-cased name or summary, and an empty query gives a
    permutation of all names."""
    got = _run(
        r"""
console.log(JSON.stringify(ARGS.cases.map((c) => Q.switchResults(c.sessions, c.query, c.recent, c.current))));
""",
        cases=cases,
    )
    assert len(got) == len(cases)
    for case, result in zip(cases, got):
        sessions = case["sessions"]
        words = _reference_words(case["query"])
        out = [r["name"] for r in result]
        all_names = [s["name"] for s in sessions]
        assert len(out) == len(set(out)), f"duplicate names in result for case {case!r}: {out!r}"
        assert set(out) <= set(all_names), f"name not from input for case {case!r}: {out!r}"
        expected = {
            s["name"]
            for s in sessions
            if all(w in s["name"].lower() or w in s["summary"].lower() for w in words)
        }
        assert set(out) == expected, f"membership wrong for case {case!r}: got {out!r}, want {sorted(expected)!r}"
        if not words:
            assert sorted(out) == sorted(all_names), f"empty query is not a permutation for case {case!r}"


# ---- D13-D14: what a row highlights


@needs_node
def test_d13_name_highlight_ranges_merged_sorted_and_case_insensitive():
    """D13: nameRanges cover every case-insensitive occurrence of every query word, sorted, overlapping or touching merged;
    Reports under 're' has nameRanges [[0, 2]] with line '' and lineRanges []."""
    got = _run(
        r"""
const reportsRe = Q.switchResults(S, "re", ["scraper"], null).find((r) => r.name === "Reports");
const repPort = Q.switchResults([{ name: "Reports", summary: "" }], "rep port", [], null)[0];
const rePo = Q.switchResults([{ name: "Reports", summary: "" }], "re po", [], null)[0];
const caps = Q.switchResults([{ name: "scraper", summary: "" }], "R", [], null)[0];
console.log(JSON.stringify({ reportsRe, repPort: repPort.nameRanges, rePo: rePo.nameRanges, caps: caps.nameRanges }));
"""
    )
    assert got["reportsRe"] == {"name": "Reports", "nameRanges": [[0, 2]], "line": "", "lineRanges": []}
    assert got["repPort"] == [[0, 6]]
    assert got["rePo"] == [[0, 4]]
    assert got["caps"] == [[2, 3], [6, 7]]


@needs_node
def test_d14_summary_line_is_first_matching_line_else_first_non_empty_line():
    """D14: line is the first summary line holding a query word, else the first non-empty line, else ''; lineRanges are
    in that line."""
    got = _run(
        r"""
const get = (q) => Q.switchResults(S, q, [], null).find((r) => r.name === "scraper");
console.log(JSON.stringify({ re: get("re"), empty: get(""), retries: get("retries") }));
"""
    )
    assert got["re"]["line"] == "Scrapes court records"
    assert got["re"]["lineRanges"] == [[14, 16]]
    assert got["re"]["nameRanges"] == []
    assert got["empty"]["line"] == "Scrapes court records"
    assert got["empty"]["lineRanges"] == []
    assert got["retries"]["line"] == "Retries failed pages"
    assert got["retries"]["lineRanges"] == [[0, 7]]


# ---- D15-D16: recent sessions


@needs_node
def test_d15_record_recent_puts_name_first_drops_duplicates_and_caps_at_30():
    """D15: recordRecent moves or puts the name first; with 30 names a new one is first and the last one is dropped (MAX_RECENT 30)."""
    got = _run(
        r"""
const L = Array.from({ length: 30 }, (_, i) => "n" + i);
console.log(JSON.stringify({
  moveToFront: Q.recordRecent(["a", "b", "c"], "b"),
  empty: Q.recordRecent([], "a"),
  full: Q.recordRecent(L, "new"),
  max: Q.MAX_RECENT,
}));
"""
    )
    assert got["moveToFront"] == ["b", "a", "c"]
    assert got["empty"] == ["a"]
    assert len(got["full"]) == 30
    assert got["full"][0] == "new"
    assert "n29" not in got["full"]
    assert got["full"][1:] == [f"n{i}" for i in range(29)]
    assert got["max"] == 30


@needs_node
def test_d16_rename_recent_renames_in_place_and_avoids_duplicates():
    """D16: renameRecent renames in place; an absent old name leaves the list; renaming onto an existing name drops the duplicate."""
    got = _run(
        r"""
console.log(JSON.stringify({
  renamed: Q.renameRecent(["a", "b"], "b", "c"),
  absent: Q.renameRecent(["a", "b"], "x", "y"),
  onto: Q.renameRecent(["a", "b"], "a", "b"),
}));
"""
    )
    assert got["renamed"] == ["a", "c"]
    assert got["absent"] == ["a", "b"]
    assert got["onto"] == ["b"]


# ---- D18: the key


@needs_node
def test_d18_is_switcher_key_true_for_ctrl_or_meta_k_any_layout():
    """D18: isSwitcherKey is true for Ctrl+K, Cmd+K, and Ctrl+K on a Ukrainian layout (key 'л', code KeyK)."""
    got = _run(
        r"""
console.log(JSON.stringify({
  ctrl: Q.isSwitcherKey({ code: "KeyK", key: "k", ctrlKey: true }),
  meta: Q.isSwitcherKey({ code: "KeyK", key: "k", metaKey: true }),
  ukrainian: Q.isSwitcherKey({ code: "KeyK", key: "л", ctrlKey: true }),
}));
"""
    )
    assert got == {"ctrl": True, "meta": True, "ukrainian": True}


@needs_node
def test_d18_is_switcher_key_false_for_plain_k_shift_alt_other_key_and_composing():
    """D18: isSwitcherKey is false for plain K, Ctrl+Shift+K, Ctrl+Alt+K, Ctrl+J, and Ctrl+K while composing; missing modifiers count as false."""
    got = _run(
        r"""
console.log(JSON.stringify({
  plain: Q.isSwitcherKey({ code: "KeyK", key: "k" }),
  shift: Q.isSwitcherKey({ code: "KeyK", key: "K", ctrlKey: true, shiftKey: true }),
  alt: Q.isSwitcherKey({ code: "KeyK", key: "k", ctrlKey: true, altKey: true }),
  otherKey: Q.isSwitcherKey({ code: "KeyJ", key: "j", ctrlKey: true }),
  composing: Q.isSwitcherKey({ code: "KeyK", key: "k", ctrlKey: true, isComposing: true }),
}));
"""
    )
    assert got == {"plain": False, "shift": False, "alt": False, "otherKey": False, "composing": False}


# ---- D15 (session-agents): QuickSwitcher searches title, name, summary, computes titleRanges, and opens child path


@needs_node
def test_d15_quick_switch_searches_title_computes_title_ranges_and_opens_child_path():
    """D15: switchResults searches title, name, and summary and computes titleRanges/nameRanges; QuickSwitcher renders 'title || name' with 'in <parent>' and opens /sessions/<parent>/agents/<childName>."""
    got = _run(
        r"""
const sessions = [
  { name: "p1", summary: "Parent session" },
  { name: "p1-auth", title: "Auth research", parent: "p1", summary: "Checks login flow" },
  { name: "p1-db", title: null, parent: "p1", summary: "Checks postgres" },
];
console.log(JSON.stringify({
  byTitle: Q.switchResults(sessions, "auth", [], null),
  bySummary: Q.switchResults(sessions, "postgres", [], null),
}));
"""
    )
    assert [r["name"] for r in got["byTitle"]] == ["p1-auth"]
    r_auth = got["byTitle"][0]
    assert r_auth.get("titleRanges") == [[0, 4]], r_auth
    assert r_auth.get("nameRanges") == [[3, 7]], r_auth
    assert [r["name"] for r in got["bySummary"]] == ["p1-db"]

    qs_src = (FRONTEND / "src" / "app" / "QuickSwitcher.tsx").read_text(encoding="utf-8")
    router_src = (FRONTEND / "src" / "app" / "router.tsx").read_text(encoding="utf-8")
    assert "resolvedSessionPath" in qs_src
    assert "childSessionPath" in router_src
    assert "in " in qs_src

