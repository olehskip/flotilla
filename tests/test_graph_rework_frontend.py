"""Node-backed unit tests for specs/graph-rework.md (G1-G5): pure helpers in graph/model.ts and graph/graphPrefs.ts."""

import json
import os
import shutil
import subprocess

import pytest
from conftest import REPO
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE

FRONTEND = REPO / "frontend"
GRAPH_DIR = FRONTEND / "src" / "entities" / "graph"
MODEL_TS = GRAPH_DIR / "model.ts"
PREFS_TS = GRAPH_DIR / "graphPrefs.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

FIXTURES_JS = r"""
const makeNode = (id, { flotilla = true, running = true } = {}) => ({
  id,
  flotilla,
  running: flotilla ? running : null,
});

const makeSession = (name, {
  running = true,
  status = "idle",
  reloading = false,
  error = null,
  runs = [],
  attention = [],
  activity = null,
} = {}) => ({
  name,
  id: name,
  driver: "claude",
  role: "worker",
  screen: `flotilla_${name}`,
  dir: `/work/${name}`,
  started: "2026-12-06T08:00:00.000Z",
  running,
  reloading,
  status,
  session_id: null,
  harness: { state: "current", behind: null, since: null, loaded: null },
  usage: {
    busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0,
    tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 },
    cost_usd: null,
  },
  attention,
  activity,
  flags: [],
  claude_name: null,
  model: null,
  effort: null,
  workspaces: [],
  notes: [],
  context: null,
  summary: "",
  compactions: 0,
  error,
  runs: runs.map((state, idx) => ({
    id: `run-${idx}`,
    name: `run-${idx}`,
    log: "/tmp/run.log",
    pid: 100 + idx,
    stall_minutes: 15,
    started_ts: "2026-12-06T09:00:00.000Z",
    state,
    progress: null,
    last_progress_ts: null,
    last_line_ts: null,
    ended_ts: null,
    outcome: null,
    last_lines: null,
  })),
});

const makeEdge = (from, to, {
  count = 1,
  last = "2026-12-06T12:00:00.000Z",
  open = 0,
  overdue = 0,
  allowed = true,
} = {}) => ({
  from,
  to,
  count,
  last,
  open,
  overdue,
  allowed,
});

function needExport(mod, name) {
  if (!(name in mod)) throw new Error(`${name} is not exported`);
  return mod[name];
}
"""


def _run_graph_node(body: str, args: dict | None = None, *, tz: str = "UTC"):
    """Load graph/model.ts via NODE_PREAMBLE and execute `body` under `TZ=tz`."""
    assert MODEL_TS.is_file(), f"graph model module is missing: {MODEL_TS}"
    script = (
        f"const MODEL_PATH = {json.dumps(str(MODEL_TS))};\n"
        f"const PREFS_PATH = {json.dumps(str(PREFS_TS))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_PREAMBLE
        + FIXTURES_JS
        + "\nconst model = loadModule(MODEL_PATH);\n"
        + body
    )
    proc = run_node_eval(script, FRONTEND, tz=tz)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- G1: splitPairs


@needs_node
def test_split_pairs_normalizes_direct_extracts_star_and_has_all():
    """G1: splitPairs sorts & dedups direct pairs [min, max], extracts * sessions to raw pairs, and sets hasAllPair for ['*', '*']."""
    got = _run_graph_node(
        r"""
const splitPairs = needExport(model, "splitPairs");
console.log(JSON.stringify({
  empty: splitPairs([]),
  dedup: splitPairs([["beta", "alpha"], ["alpha", "beta"]]),
  mixed: splitPairs([
    ["worker-b", "worker-a"],
    ["worker-a", "worker-b"],
    ["manager", "*"],
    ["*", "reviewer"],
    ["*", "*"],
    ["worker-c", "worker-a"],
  ]),
}));
"""
    )
    assert got["empty"] == {"direct": [], "starSessions": {}, "hasAllPair": False}
    assert got["dedup"] == {"direct": [["alpha", "beta"]], "starSessions": {}, "hasAllPair": False}

    mixed = got["mixed"]
    assert mixed["hasAllPair"] is True
    assert mixed["starSessions"] == {
        "manager": ["manager", "*"],
        "reviewer": ["*", "reviewer"],
    }
    assert "*" not in mixed["starSessions"]
    assert all(len(p) == 2 and p[0] <= p[1] and "*" not in p for p in mixed["direct"])
    assert sorted(mixed["direct"]) == [["worker-a", "worker-b"], ["worker-a", "worker-c"]]


# ---- G2: windowSince, edgeWidth, isEdgeRecent, edgeVisualKind


@needs_node
@pytest.mark.parametrize(
    "window, now_iso, tz, want",
    [
        ("all", "2026-12-06T14:23:45.123Z", "UTC", None),
        ("1h", "2026-12-06T14:23:45.123Z", "UTC", "2026-12-06T13:23:45.123Z"),
        ("1h", "2026-12-06T00:30:00.000Z", "UTC", "2026-12-05T23:30:00.000Z"),
        ("7d", "2026-12-06T14:23:45.123Z", "UTC", "2026-11-29T14:23:45.123Z"),
        ("today", "2026-12-06T14:23:45.123Z", "UTC", "2026-12-06T00:00:00.000Z"),
        ("today", "2026-12-06T03:00:00.000Z", "America/New_York", "2026-12-05T05:00:00.000Z"),
    ],
)
def test_window_since_computes_cutoffs(window, now_iso, tz, want):
    """G2: windowSince maps 'all' to undefined, '1h' and '7d' to exact UTC offsets, and 'today' to local midnight as ISO UTC."""
    got = _run_graph_node(
        r"""
const windowSince = needExport(model, "windowSince");
const res = windowSince(ARGS.window, new Date(ARGS.now_iso));
console.log(JSON.stringify({ res: res === undefined ? null : res }));
""",
        args={"window": window, "now_iso": now_iso},
        tz=tz,
    )
    assert got["res"] == want


@needs_node
def test_edge_width_scales_logarithmically_with_minimum_and_safe_max():
    """G2: edgeWidth returns 1.5 for zero-count edges (even when maxCount <= 1), handles maxCount <= 1 cleanly, and grows sublinearly with count."""
    got = _run_graph_node(
        r"""
const edgeWidth = needExport(model, "edgeWidth");
console.log(JSON.stringify({
  w0_0: edgeWidth(0, 0),
  w0_1: edgeWidth(0, 1),
  w0_10: edgeWidth(0, 10),
  w0_100: edgeWidth(0, 100),
  w1_1: edgeWidth(1, 1),
  w1_0: edgeWidth(1, 0),
  w1_100: edgeWidth(1, 100),
  w10_100: edgeWidth(10, 100),
  w50_100: edgeWidth(50, 100),
  w100_100: edgeWidth(100, 100),
}));
"""
    )
    for key, val in got.items():
        assert isinstance(val, (int, float)), (key, val)
        assert val >= 1.5, (key, val)
        assert val < 50, f"{key} collapsed to extreme width: {val}"
    for key in ("w0_0", "w0_1", "w0_10", "w0_100"):
        assert got[key] == 1.5, (key, got[key])
    assert got["w1_100"] < got["w10_100"] < got["w50_100"] < got["w100_100"]
    assert (got["w50_100"] - got["w1_100"]) > (got["w100_100"] - got["w50_100"])


@needs_node
def test_is_edge_recent_uses_last_and_5m_default_boundary():
    """G2: isEdgeRecent uses edge.last, defaults to 5 min window with strict < boundary, and rejects invalid dates."""
    got = _run_graph_node(
        r"""
const isEdgeRecent = needExport(model, "isEdgeRecent");
const nowMs = Date.parse("2026-12-06T12:05:00.000Z");
console.log(JSON.stringify({
  withinDefault: isEdgeRecent({ last: "2026-12-06T12:00:00.001Z" }, nowMs),
  exactBoundary: isEdgeRecent({ last: "2026-12-06T12:00:00.000Z" }, nowMs),
  pastDefault: isEdgeRecent({ last: "2026-12-06T11:59:59.999Z" }, nowMs),
  customInside: isEdgeRecent({ last: "2026-12-06T12:04:50.001Z" }, nowMs, 10_000),
  customBoundary: isEdgeRecent({ last: "2026-12-06T12:04:50.000Z" }, nowMs, 10_000),
  invalidTs: isEdgeRecent({ last: "" }, nowMs),
}));
"""
    )
    assert got == {
        "withinDefault": True,
        "exactBoundary": False,
        "pastDefault": False,
        "customInside": True,
        "customBoundary": False,
        "invalidTs": False,
    }


@needs_node
def test_edge_count_label_formats_counts_and_open_overdue():
    """G2: edgeCountLabel returns count normally, 'count · N open' when open>0 & overdue==0, and 'count · N overdue' when overdue>0 (including count==0)."""
    got = _run_graph_node(
        r"""
const edgeCountLabel = needExport(model, "edgeCountLabel");
console.log(JSON.stringify({
  normal: edgeCountLabel(makeEdge("a", "b", { count: 3, open: 0, overdue: 0 })),
  omitted: edgeCountLabel({ from: "a", to: "b", count: 3, last: "2026-12-06T12:00:00.000Z", allowed: true }),
  openOnly: edgeCountLabel(makeEdge("a", "b", { count: 3, open: 1, overdue: 0 })),
  overdueWins: edgeCountLabel(makeEdge("a", "b", { count: 3, open: 4, overdue: 2 })),
  zeroCountOverdue: edgeCountLabel(makeEdge("a", "b", { count: 0, open: 1, overdue: 1 })),
  zeroCountOpen: edgeCountLabel(makeEdge("a", "b", { count: 0, open: 2, overdue: 0 })),
}));
"""
    )
    assert got == {
        "normal": "3",
        "omitted": "3",
        "openOnly": "3 · 1 open",
        "overdueWins": "3 · 2 overdue",
        "zeroCountOverdue": "0 · 1 overdue",
        "zeroCountOpen": "0 · 2 open",
    }


@needs_node
def test_edge_visual_kind_precedence():
    """G2: edgeVisualKind prioritizes overdue > open > !allowed > normal."""
    got = _run_graph_node(
        r"""
const edgeVisualKind = needExport(model, "edgeVisualKind");
console.log(JSON.stringify({
  overdueWins: edgeVisualKind(makeEdge("a", "b", { overdue: 1, open: 2, allowed: false })),
  openWins: edgeVisualKind(makeEdge("a", "b", { overdue: 0, open: 2, allowed: false })),
  disallowed: edgeVisualKind(makeEdge("a", "b", { overdue: 0, open: 0, allowed: false })),
  normal: edgeVisualKind(makeEdge("a", "b", { overdue: 0, open: 0, allowed: true })),
  omittedCountsDisallowed: edgeVisualKind({ from: "a", to: "b", count: 1, last: "2026-12-06T12:00:00.000Z", allowed: false }),
  omittedCountsAllowed: edgeVisualKind({ from: "a", to: "b", count: 1, last: "2026-12-06T12:00:00.000Z", allowed: true }),
}));
"""
    )
    assert got == {
        "overdueWins": "overdue",
        "openWins": "open",
        "disallowed": "disallowed",
        "normal": "normal",
        "omittedCountsDisallowed": "disallowed",
        "omittedCountsAllowed": "normal",
    }


# ---- G3: nodeStatusDisplay, owedMessagesByNode, nodeNeighborhood, layoutGraphNodes


@needs_node
def test_node_status_display_returns_state_label_and_color():
    """G3: nodeStatusDisplay returns { state, label, color } for all five states aligned with Sessions table sessionStatusInfo."""
    got = _run_graph_node(
        r"""
const nodeStatusDisplay = needExport(model, "nodeStatusDisplay");
console.log(JSON.stringify({
  outside: nodeStatusDisplay(makeNode("ext", { flotilla: false })),
  outsideWithSession: nodeStatusDisplay(makeNode("ext", { flotilla: false }), makeSession("ext", { running: true, status: "busy" })),
  stoppedNode: nodeStatusDisplay(makeNode("s1", { running: false })),
  stoppedSession: nodeStatusDisplay(makeNode("s2", { running: true }), makeSession("s2", { running: false })),
  waitingStatus: nodeStatusDisplay(makeNode("w1"), makeSession("w1", { status: "waiting" })),
  stalledRun: nodeStatusDisplay(makeNode("w2"), makeSession("w2", { status: "idle", runs: ["stalled"] })),
  idleWithError: nodeStatusDisplay(makeNode("w3"), makeSession("w3", { status: "idle", error: { text: "boom", ts: "2026-12-06T12:00:00.000Z" } })),
  busyStatus: nodeStatusDisplay(makeNode("k1"), makeSession("k1", { status: "busy" })),
  busyWithError: nodeStatusDisplay(makeNode("k4"), makeSession("k4", { status: "busy", error: { text: "old", ts: "2026-12-06T12:00:00.000Z" } })),
  reloading: nodeStatusDisplay(makeNode("k2"), makeSession("k2", { status: "idle", reloading: true })),
  activeRun: nodeStatusDisplay(makeNode("k3"), makeSession("k3", { status: "idle", runs: ["running"] })),
  idleSession: nodeStatusDisplay(makeNode("i1"), makeSession("i1", { status: "idle", runs: ["ended"] })),
  idleNoSession: nodeStatusDisplay(makeNode("i2", { running: true })),
}));
"""
    )
    for key, val in got.items():
        assert set(val) == {"state", "label", "color"}, (key, val)
        assert isinstance(val["label"], str) and val["label"], (key, val)
        assert isinstance(val["color"], str) and val["color"], (key, val)

    assert got["outside"]["state"] == "outside"
    assert got["outsideWithSession"]["state"] == "outside"
    assert got["stoppedNode"]["state"] == "stopped"
    assert got["stoppedNode"]["label"] == "stopped"
    assert got["stoppedSession"]["state"] == "stopped"
    assert got["stoppedSession"]["label"] == "stopped"
    assert got["waitingStatus"] == {"state": "waiting", "label": "waiting", "color": "warning"}
    assert got["stalledRun"] == {"state": "waiting", "label": "idle · 1 run", "color": "warning"}
    assert got["idleWithError"] == {"state": "idle", "label": "idle", "color": "default"}
    assert got["busyStatus"] == {"state": "busy", "label": "busy", "color": "processing"}
    assert got["busyWithError"] == {"state": "busy", "label": "busy", "color": "processing"}
    assert got["reloading"] == {"state": "busy", "label": "reloading", "color": "processing"}
    assert got["activeRun"] == {"state": "busy", "label": "idle · 1 run", "color": "processing"}
    assert got["idleSession"] == {"state": "idle", "label": "idle", "color": "default"}
    assert got["idleNoSession"] == {"state": "idle", "label": "idle", "color": "default"}


@needs_node
def test_layout_graph_nodes_keeps_phone_spacing_and_desktop_span():
    """G3: layoutGraphNodes keeps >= 36px center-to-center spacing on phone (340px) and >= 0.55 horizontal span on wide desktop (1840px)."""
    got = _run_graph_node(
        r"""
const layoutGraphNodes = needExport(model, "layoutGraphNodes");
const phone = [19, 26, 35].map((count) => {
  const res = layoutGraphNodes(count, 340);
  let minDist = Infinity;
  for (let i = 0; i < res.positions.length; i += 1) {
    for (let j = i + 1; j < res.positions.length; j += 1) {
      const dx = res.positions[i].x - res.positions[j].x;
      const dy = res.positions[i].y - res.positions[j].y;
      const d = Math.hypot(dx, dy);
      if (d < minDist) minDist = d;
    }
  }
  return {
    count,
    viewW: res.viewW,
    viewH: res.viewH,
    nodeR: res.nodeR,
    posLen: res.positions.length,
    normLen: res.normals.length,
    minDist,
  };
});

const deskRes = layoutGraphNodes(19, 1840);
const xs = deskRes.positions.map((p) => p.x);
const spanRatio = (Math.max(...xs) - Math.min(...xs)) / deskRes.viewW;
console.log(JSON.stringify({
  phone,
  desktop: {
    viewW: deskRes.viewW,
    viewH: deskRes.viewH,
    nodeR: deskRes.nodeR,
    posLen: deskRes.positions.length,
    normLen: deskRes.normals.length,
    spanRatio,
  },
}));
"""
    )
    for row in got["phone"]:
        assert row["viewW"] == 340, row
        assert row["viewH"] > 0 and row["nodeR"] > 0, row
        assert row["posLen"] == row["count"], row
        assert row["normLen"] == row["count"], row
        assert row["minDist"] >= 36, row

    desk = got["desktop"]
    assert desk["viewW"] > 0 and desk["viewH"] > 0 and desk["nodeR"] > 0, desk
    assert desk["posLen"] == 19 and desk["normLen"] == 19, desk
    assert desk["spanRatio"] >= 0.55, desk


@needs_node
def test_owed_messages_by_node_sums_incoming_open_and_overdue():
    """G3: owedMessagesByNode groups incoming open and overdue by edge.to and omits nodes with zero open and overdue."""
    got = _run_graph_node(
        r"""
const owedMessagesByNode = needExport(model, "owedMessagesByNode");
console.log(JSON.stringify({
  empty: owedMessagesByNode([]),
  grouped: owedMessagesByNode([
    makeEdge("a", "c", { open: 2, overdue: 1 }),
    makeEdge("b", "c", { open: 3, overdue: 0 }),
    makeEdge("c", "a", { open: 1, overdue: 1 }),
    makeEdge("a", "d", { open: 0, overdue: 0 }),
    { from: "b", to: "e", count: 2, last: "2026-12-06T12:00:00.000Z", allowed: true },
    makeEdge("a", "f", { open: 0, overdue: 1 }),
  ]),
}));
"""
    )
    assert got["empty"] == {}
    assert got["grouped"] == {
        "c": {"open": 5, "overdue": 1},
        "a": {"open": 1, "overdue": 1},
        "f": {"open": 0, "overdue": 1},
    }


@needs_node
def test_node_neighborhood_includes_self_edges_direct_and_star_peers():
    """G3: nodeNeighborhood includes hovered node, incoming/outgoing edge peers, direct pairs, and * flotilla peers (not outside nodes)."""
    got = _run_graph_node(
        r"""
const nodeNeighborhood = needExport(model, "nodeNeighborhood");
const nodes = [
  makeNode("manager"),
  makeNode("a"),
  makeNode("b"),
  makeNode("c"),
  makeNode("d"),
  makeNode("ext", { flotilla: false }),
];
const edges = [
  makeEdge("a", "b"),
  makeEdge("ext", "a"),
];
const directPairs = [["a", "c"]];
const starSessions = { manager: ["manager", "*"] };

const sortedSet = (s) => [...s].sort();
console.log(JSON.stringify({
  forA: sortedSet(nodeNeighborhood("a", nodes, edges, directPairs, starSessions)),
  forManager: sortedSet(nodeNeighborhood("manager", nodes, edges, directPairs, starSessions)),
  forDNoStar: sortedSet(nodeNeighborhood("d", nodes, edges, directPairs, {})),
}));
"""
    )
    # a connects to: self (a), edge to b, edge from ext, direct pair c, star peer manager; NOT d
    assert got["forA"] == ["a", "b", "c", "ext", "manager"]
    # manager has * pair: self + all flotilla nodes (a, b, c, d), NOT outside node ext
    assert got["forManager"] == ["a", "b", "c", "d", "manager"]
    # d with no edges/pairs/star: only itself
    assert got["forDNoStar"] == ["d"]


# ---- G4: hasDirectPair


@needs_node
def test_has_direct_pair_checks_both_orders_and_ignores_star():
    """G4: hasDirectPair returns true iff [a, b] or [b, a] is present directly, ignoring * pairs."""
    got = _run_graph_node(
        r"""
const hasDirectPair = needExport(model, "hasDirectPair");
const pairs = [["a", "b"], ["manager", "*"], ["*", "*"]];
console.log(JSON.stringify({
  sameOrder: hasDirectPair(pairs, "a", "b"),
  reverseOrder: hasDirectPair(pairs, "b", "a"),
  viaStar: hasDirectPair(pairs, "manager", "a"),
  starArg: hasDirectPair(pairs, "manager", "*"),
  bothStar: hasDirectPair(pairs, "*", "*"),
  missing: hasDirectPair(pairs, "a", "c"),
}));
"""
    )
    assert got == {
        "sameOrder": True,
        "reverseOrder": True,
        "viaStar": False,
        "starArg": False,
        "bothStar": False,
        "missing": False,
    }


# ---- G5: filterGraphData, searchMatches


@needs_node
def test_filter_graph_data_filters_stopped_workspace_edges_and_star_badges():
    """G1/G5: filterGraphData hides stopped nodes, restricts to workspaceSessions, drops edges/directPairs/starSessions of hidden nodes, and falls back to fallbackGraphPairs."""
    got = _run_graph_node(
        r"""
const filterGraphData = needExport(model, "filterGraphData");
const nodes = [
  makeNode("a", { running: true }),
  makeNode("b", { running: false }),
  makeNode("c", { running: true }),
  makeNode("ext", { flotilla: false }),
];
const edges = [
  makeEdge("a", "b"),
  makeEdge("a", "c"),
  makeEdge("ext", "a"),
];
const pairs = [
  ["a", "b"],
  ["a", "c"],
  ["b", "*"],
  ["c", "*"],
  ["*", "*"],
];
const sessions = {
  a: makeSession("a", { running: true }),
  b: makeSession("b", { running: false }),
  c: makeSession("c", { running: true }),
};

const hideStopped = filterGraphData({
  nodes, edges, pairs, sessions, hideStopped: true,
});
const workspaceOnly = filterGraphData({
  nodes, edges, pairs, sessions, hideStopped: false, workspaceSessions: ["a", "b"],
});
const both = filterGraphData({
  nodes, edges, pairs, sessions, hideStopped: true, workspaceSessions: ["a", "b"],
});
const fallback = filterGraphData({
  nodes, edges, fallbackGraphPairs: [["c", "a"]], sessions,
});

console.log(JSON.stringify({ hideStopped, workspaceOnly, both, fallback }));
"""
    )
    hs = got["hideStopped"]
    assert [n["id"] for n in hs["nodes"]] == ["a", "c", "ext"]
    assert [(e["from"], e["to"]) for e in hs["edges"]] == [("a", "c"), ("ext", "a")]
    assert hs["directPairs"] == [["a", "c"]]
    assert hs["starSessions"] == {"c": ["c", "*"]}
    assert hs["hasAllPair"] is True

    ws = got["workspaceOnly"]
    assert [n["id"] for n in ws["nodes"]] == ["a", "b"]
    assert [(e["from"], e["to"]) for e in ws["edges"]] == [("a", "b")]
    assert ws["directPairs"] == [["a", "b"]]
    assert ws["starSessions"] == {"b": ["b", "*"]}
    assert ws["hasAllPair"] is True

    both = got["both"]
    assert [n["id"] for n in both["nodes"]] == ["a"]
    assert both["edges"] == []
    assert both["directPairs"] == []
    assert both["starSessions"] == {}

    fb = got["fallback"]
    assert fb["directPairs"] == [["a", "c"]]


@needs_node
def test_search_matches_case_insensitive_and_blank_returns_null():
    """G5: searchMatches returns null on blank/whitespace, empty Set on non-matching text, and case-insensitive substring matches."""
    got = _run_graph_node(
        r"""
const searchMatches = needExport(model, "searchMatches");
const nodes = [makeNode("manager"), makeNode("worker-Alpha"), makeNode("ext-beta", { flotilla: false })];
const toArr = (s) => (s === null ? null : [...s].sort());
console.log(JSON.stringify({
  empty: toArr(searchMatches(nodes, "")),
  spaces: toArr(searchMatches(nodes, "   \t\n ")),
  upper: toArr(searchMatches(nodes, "MAN")),
  partial: toArr(searchMatches(nodes, "alpha")),
  noMatch: toArr(searchMatches(nodes, "zzz")),
}));
"""
    )
    assert got == {
        "empty": None,
        "spaces": None,
        "upper": ["manager"],
        "partial": ["worker-Alpha"],
        "noMatch": [],
    }


# ---- G2/G5: graphPrefs.ts


@needs_node
def test_graph_prefs_key_and_parse_defaults_and_validation():
    """G2/G5: GRAPH_PREFS_KEY is 'flotilla.graph', parseGraphPrefs validates fields with safe defaults, and GRAPH_WINDOWS/getGraphPrefs are unexported."""
    assert PREFS_TS.is_file(), f"graph prefs module is missing: {PREFS_TS}"
    got = _run_graph_node(
        r"""
const prefs = loadModule(PREFS_PATH);
const key = needExport(prefs, "GRAPH_PREFS_KEY");
const parseGraphPrefs = needExport(prefs, "parseGraphPrefs");
console.log(JSON.stringify({
  key,
  hasGraphWindows: "GRAPH_WINDOWS" in prefs,
  hasGetGraphPrefs: "getGraphPrefs" in prefs,
  nullRaw: parseGraphPrefs(null),
  emptyRaw: parseGraphPrefs(""),
  badJson: parseGraphPrefs("{"),
  arrayJson: parseGraphPrefs("[]"),
  nullJson: parseGraphPrefs("null"),
  validFull: parseGraphPrefs(JSON.stringify({
    window: "1h",
    hideStopped: true,
    workspace: "ws-1",
    search: "mgr",
  })),
  valid7d: parseGraphPrefs(JSON.stringify({ window: "7d", hideStopped: false, workspace: null, search: "" })),
  validAll: parseGraphPrefs(JSON.stringify({ window: "all" })),
  invalidFields: parseGraphPrefs(JSON.stringify({
    window: "30d",
    hideStopped: "yes",
    workspace: 123,
    search: 456,
    extra: "ignored",
  })),
  partialValid: parseGraphPrefs(JSON.stringify({
    window: "7d",
    hideStopped: "bad",
    workspace: "core",
  })),
}));
"""
    )
    default = {"window": "today", "hideStopped": False, "workspace": None, "search": ""}
    assert got["key"] == "flotilla.graph"
    assert got["hasGraphWindows"] is False
    assert got["hasGetGraphPrefs"] is False
    assert got["nullRaw"] == default
    assert got["emptyRaw"] == default
    assert got["badJson"] == default
    assert got["arrayJson"] == default
    assert got["nullJson"] == default
    assert got["validFull"] == {"window": "1h", "hideStopped": True, "workspace": "ws-1", "search": "mgr"}
    assert got["valid7d"] == {"window": "7d", "hideStopped": False, "workspace": None, "search": ""}
    assert got["validAll"] == {**default, "window": "all"}
    assert got["invalidFields"] == default
    assert got["partialValid"] == {"window": "7d", "hideStopped": False, "workspace": "core", "search": ""}
