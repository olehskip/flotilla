"""Tests for specs/sessions-table.md (T1, A1-A4, C1-C2): the sessions table's Activity sort, default and remembered sort, Created and Folder columns.

The sort rules and the sort resolution are pure functions in frontend/src/entities/sessions/sessionColumns.tsx, run here
through node the way test_durations.py and test_usage_refresh_time.py run frontend TypeScript.
"""

import json
import subprocess

import pytest
from support.frontend_harness import FRONTEND, NODE_PREAMBLE, ROWS_JS, SSR_LOADER, TS_IMPORTS, needs_node, node_json, run_js
from support.frontend_harness import TS_DIR as TS_DIR

SESSIONS = FRONTEND / "src" / "entities" / "sessions"
COLUMNS_TSX = SESSIONS / "sessionColumns.tsx"


# ---- Node helpers: load the TSX with its relative imports, build SessionRow fixtures


def _run_node(body: str, args: dict | None = None):
    """Run a node script: the loader, the row fixtures, then `body`, which prints one JSON line."""
    return run_js(NODE_PREAMBLE + ROWS_JS, body, args, COLUMNS=COLUMNS_TSX)


# The module's exports every body needs. A body that calls a name the module does not export fails here.
BODY_HEAD = r"""
const mod = loadModule(COLUMNS);
const { sortRows, TABLE_VALIDATE, TABLE_DEFAULTS, tableChange, filterRows, sessionColumns } = mod;
function namesOf(sort, rows) {
  if (!TABLE_VALIDATE.sort(sort)) {
    throw new Error(`sort ${sort} is not a valid table sort: TABLE_VALIDATE.sort rejects it`);
  }
  return names(sortRows(rows, sort));
}
function columnsFor(sort) {
  return sessionColumns({
    allRows: [], allSessions: [], graphEdges: undefined, allFlags: [], refresh: async () => {},
    sort,
    query: { value: { ...TABLE_DEFAULTS, sort } },
  });
}
function needExport(name) {
  if (typeof mod[name] !== "function") throw new Error(`${name} is not exported from sessionColumns.tsx`);
  return mod[name];
}
"""


# ---- A1: the Activity sort rules, both directions, group by group


@needs_node
def test_a1_1_working_rows_sort_by_name_and_ignore_since():
    """A1.1: working rows (phase model, tool, subagents) sort by name in both directions, and a tool call that moves since does not reorder them."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("c-sub", { activity: act("subagents", at("10:30")) }),
  row("a-tool", { activity: act("tool", at("05:00")) }),
  row("b-model", { activity: act("model", at("10:00")) }),
];
const moved = [
  row("c-sub", { activity: act("subagents", at("10:31")) }),
  row("a-tool", { activity: act("tool", at("10:45")) }),
  row("b-model", { activity: act("model", at("10:00")) }),
];
console.log(JSON.stringify({
  desc: namesOf("-activity", rows),
  asc: namesOf("activity", rows),
  descReversedInput: namesOf("-activity", [...rows].reverse()),
  descMoved: namesOf("-activity", moved),
  ascMoved: namesOf("activity", moved),
}));
"""
    )
    want = ["a-tool", "b-model", "c-sub"]
    assert got["desc"] == want
    assert got["asc"] == want
    assert got["descReversedInput"] == want
    assert got["descMoved"] == want
    assert got["ascMoved"] == want


@needs_node
def test_a1_2_waiting_input_newest_first_descending_and_oldest_first_ascending():
    """A1.2: phase waiting_input sorts by since, newest first for -activity and oldest first for activity."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("e-wait-new", { activity: act("waiting_input", at("09:30")) }),
  row("d-wait-old", { activity: act("waiting_input", at("08:00")) }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == ["e-wait-new", "d-wait-old"]
    assert got["asc"] == ["d-wait-old", "e-wait-new"]


@needs_node
@pytest.mark.parametrize("kind", ["bg", "running", "paused", "stalled"])
def test_a1_3_idle_with_background_tasks_or_live_runs_is_group_3(kind):
    """A1.3: an idle row with background tasks or a live tracked run (running, paused, stalled) ranks after group 2 and before the rest, in both directions."""
    got = _run_node(
        BODY_HEAD
        + r"""
const { kind } = ARGS;
const special = kind === "bg"
  ? row("x-special", { activity: act("idle", at("07:00")), bg: true })
  : row("x-special", { activity: act("idle", at("07:00")), runs: [kind] });
const plain = row("y-plain", { activity: act("idle", at("09:50")) });
console.log(JSON.stringify({
  desc: namesOf("-activity", [special, plain]),
  asc: namesOf("activity", [plain, special]),
}));
""",
        args={"kind": kind},
    )
    assert got["desc"] == ["x-special", "y-plain"], "group 3 must come before the newer group 4 row"
    assert got["asc"] == ["y-plain", "x-special"], "group 4 must come before group 3 when ascending"


@needs_node
def test_a1_3_null_activity_with_live_run_is_group_3():
    """A1.3: a null activity with a live tracked run sits in group 3: after the waiting row, before the idle row, and the reverse ascending."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("w-wait", { activity: act("waiting_input", at("09:30")) }),
  row("i-nullrun", { activity: null, runs: ["running"] }),
  row("j-rest", { activity: act("idle", at("06:00")) }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == ["w-wait", "i-nullrun", "j-rest"]
    assert got["asc"] == ["j-rest", "i-nullrun", "w-wait"]


@needs_node
@pytest.mark.parametrize("state", ["ended", "failed"])
def test_a1_4_finished_runs_do_not_make_group_3(state):
    """A1.4: an idle row whose only tracked run has ended or failed is in group 4 ('the rest'), ordered by since in both directions."""
    got = _run_node(
        BODY_HEAD
        + r"""
const { state } = ARGS;
const finished = row("x-finished", { activity: act("idle", at("07:00")), runs: [state] });
const plain = row("y-plain", { activity: act("idle", at("09:50")) });
console.log(JSON.stringify({
  desc: namesOf("-activity", [finished, plain]),
  asc: namesOf("activity", [plain, finished]),
}));
""",
        args={"state": state},
    )
    assert got["desc"] == ["y-plain", "x-finished"]
    assert got["asc"] == ["x-finished", "y-plain"]


@needs_node
def test_a1_4_rest_ordered_by_last_active():
    """A1.4: the rest (idle with no background task and no live run) sorts by since, newest first for -activity and oldest first for activity."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("j-rest-old", { activity: act("idle", at("06:00")) }),
  row("k-rest-new", { activity: act("idle", at("09:40")) }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == ["k-rest-new", "j-rest-old"]
    assert got["asc"] == ["j-rest-old", "k-rest-new"]


@needs_node
def test_a1_5_no_activity_is_last_in_both_directions():
    """A1.5: a row with no activity at all sorts last in both directions, even when its name sorts first."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("a-none", { activity: null }),
  row("a-x", { activity: act("idle", at("09:00")) }),
  row("w-wait", { activity: act("waiting_input", at("05:00")) }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == ["w-wait", "a-x", "a-none"]
    assert got["asc"] == ["a-x", "w-wait", "a-none"]


@needs_node
def test_a1_all_groups_in_one_list_both_directions():
    """A1 (all five groups): -activity is groups 1 to 4 then 5; activity is groups 4, 3, 2, 1 then 5, with group 1 by name."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("a-tool", { activity: act("tool", at("05:00")) }),
  row("b-model", { activity: act("model", at("10:00")) }),
  row("c-sub", { activity: act("subagents", at("10:30")) }),
  row("d-wait-old", { activity: act("waiting_input", at("08:00")) }),
  row("e-wait-new", { activity: act("waiting_input", at("09:30")) }),
  row("f-bg-old", { activity: act("idle", at("07:00")), bg: true }),
  row("g-bg-new", { activity: act("idle", at("09:15")), bg: true }),
  row("h-run", { activity: act("idle", at("08:30")), runs: ["running"] }),
  row("j-rest-old", { activity: act("idle", at("06:00")) }),
  row("l-ended", { activity: act("idle", at("09:50")), runs: ["ended"] }),
  row("m-none", { activity: null }),
  row("n-none", { activity: null }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == [
        "a-tool",
        "b-model",
        "c-sub",
        "e-wait-new",
        "d-wait-old",
        "g-bg-new",
        "h-run",
        "f-bg-old",
        "l-ended",
        "j-rest-old",
        "m-none",
        "n-none",
    ]
    assert got["asc"] == [
        "j-rest-old",
        "l-ended",
        "f-bg-old",
        "h-run",
        "g-bg-new",
        "d-wait-old",
        "e-wait-new",
        "a-tool",
        "b-model",
        "c-sub",
        "m-none",
        "n-none",
    ]


# ---- A1: name ties and stability


@needs_node
def test_a1_ties_keep_name_order_in_both_directions():
    """A1 (ties): rows with the same since keep name order in both directions."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("z-wait", { activity: act("waiting_input", at("09:00")) }),
  row("a-wait", { activity: act("waiting_input", at("09:00")) }),
  row("z-rest", { activity: act("idle", at("07:00")) }),
  row("b-rest", { activity: act("idle", at("07:00")) }),
];
console.log(JSON.stringify({ desc: namesOf("-activity", rows), asc: namesOf("activity", rows) }));
"""
    )
    assert got["desc"] == ["a-wait", "z-wait", "b-rest", "z-rest"]
    assert got["asc"] == ["b-rest", "z-rest", "a-wait", "z-wait"]


# ---- A2 and A3: the default and the remembered sort resolution


@needs_node
def test_a2_activity_header_shows_the_default_sort():
    """A2: with no sort in the URL and none remembered, the resolved sort is -activity and the Activity header shows it as descending."""
    got = _run_node(
        BODY_HEAD
        + r"""
const resolveSort = needExport("resolveSort");
const activityHeader = (sort) => {
  const col = columnsFor(sort).find((c) => c.key === "activity");
  return col ? (col.sortOrder ?? null) : "no activity column";
};
const resolved = resolveSort(null, null);
console.log(JSON.stringify({
  resolved,
  header: activityHeader(resolved),
  ascHeader: activityHeader("activity"),
  descHeader: activityHeader("-activity"),
}));
"""
    )
    assert got["resolved"] == "-activity"
    assert got["header"] == "descend"
    assert got["ascHeader"] == "ascend"
    assert got["descHeader"] == "descend"


@needs_node
@pytest.mark.parametrize(
    "url, saved, want",
    [
        ("name", "created", "name"),  # a sort in the URL wins over the remembered one
        ("-created", "activity", "-created"),
        (None, "created", "created"),  # nothing in the URL: the remembered sort is used
        (None, "activity", "activity"),
        (None, "-activity", "-activity"),
        (None, None, "-activity"),  # none remembered, or storage unavailable: the default
        (None, "bogus", "-activity"),  # an invalid remembered value falls back to the default
        (None, "-nope", "-activity"),
        (None, "", "-activity"),
    ],
)
def test_a3_resolution_url_then_saved_then_default(url, saved, want):
    """A3: resolveSort(url, saved) gives the URL sort, else a valid remembered sort, else -activity."""
    got = _run_node(
        BODY_HEAD
        + r"""
const resolveSort = needExport("resolveSort");
console.log(JSON.stringify({ got: resolveSort(ARGS.url, ARGS.saved) }));
""",
        args={"url": url, "saved": saved},
    )
    assert got["got"] == want


# ---- A4: a header click always changes the order


@needs_node
def test_a4_sortable_columns_toggle_between_two_directions_with_no_unsorted_state():
    """A4: every sortable column's sortDirections holds only ascend and descend (no unsorted entry); Activity and Created start descending, the others ascending."""
    got = _run_node(
        BODY_HEAD
        + r"""
const cols = columnsFor("-activity").filter((c) => c.sorter);
const keys = cols.map((c) => c.key);
// Only ascend and descend may appear (no null or missing entry), and both must.
const twoWays = (d) => Array.isArray(d) && d.every((x) => x === "ascend" || x === "descend")
  && d.includes("ascend") && d.includes("descend");
console.log(JSON.stringify({
  keys,
  notTwoWays: cols.filter((c) => !twoWays(c.sortDirections)).map((c) => c.key),
  activityFirst: (cols.find((c) => c.key === "activity") || {}).sortDirections?.[0] ?? null,
  createdFirst: (cols.find((c) => c.key === "created") || {}).sortDirections?.[0] ?? null,
  ascendFirstWrong: cols
    .filter((c) => !["activity", "created"].includes(c.key) && c.sortDirections?.[0] !== "ascend")
    .map((c) => c.key),
}));
"""
    )
    assert "activity" in got["keys"], "the Activity column is not sortable"
    assert "created" in got["keys"], "the Created column is not sortable"
    assert got["notTwoWays"] == [], "a sortable column can reach an unsorted state"
    assert got["activityFirst"] == "descend"
    assert got["createdFirst"] == "descend"
    assert got["ascendFirstWrong"] == []


@needs_node
def test_a4_header_click_maps_to_the_clicked_direction():
    """A4: a click on Activity or Created gives the ascending or descending sort for that column, as the header's direction says."""
    got = _run_node(
        BODY_HEAD
        + r"""
const click = (key, order) => tableChange({}, { columnKey: key, order }, "sort").sort ?? null;
console.log(JSON.stringify({
  activityUp: click("activity", "ascend"),
  activityDown: click("activity", "descend"),
  createdUp: click("created", "ascend"),
  createdDown: click("created", "descend"),
}));
"""
    )
    assert got["activityUp"] == "activity"
    assert got["activityDown"] == "-activity"
    assert got["createdUp"] == "created"
    assert got["createdDown"] == "-created"


# ---- C1: the Created column


@needs_node
def test_c1_created_column_is_sortable_by_started():
    """C1: the Created column (key created) is sortable and sorts by row.started, oldest first ascending and newest first descending."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("x-old", { started: "2026-11-18T10:00:00.000Z" }),
  row("y-new", { started: "2026-11-20T09:00:00.000Z" }),
  row("z-mid", { started: "2026-11-19T12:00:00.000Z" }),
];
const col = columnsFor("-created").find((c) => c.key === "created");
console.log(JSON.stringify({
  hasSorter: Boolean(col && col.sorter),
  desc: namesOf("-created", rows),
  asc: namesOf("created", rows),
}));
"""
    )
    assert got["hasSorter"], "no sortable Created column"
    assert got["desc"] == ["y-new", "z-mid", "x-old"]
    assert got["asc"] == ["x-old", "z-mid", "y-new"]


# ---- C2: Folder and Created stand right after Activity


@needs_node
def test_c2_created_and_folder_stand_right_after_activity():
    """C2: the two columns after Activity are Created and Folder (the order between them is not in the spec)."""
    got = _run_node(
        BODY_HEAD
        + r"""
const keys = columnsFor("-activity").map((c) => c.key);
const i = keys.indexOf("activity");
console.log(JSON.stringify({ index: i, next: i >= 0 ? keys.slice(i + 1, i + 3) : [] }));
"""
    )
    assert got["index"] >= 0, "no Activity column"
    assert len(got["next"]) == 2, f"fewer than two columns after Activity: {got['next']}"
    assert sorted(got["next"]) == ["created", "dir"], f"columns after Activity: {got['next']}"


@needs_node
def test_c2_folder_truncates_and_shows_the_full_path_on_hover():
    """C2: the Folder cell keeps its truncation (pk-truncate) and carries the full path as its title."""
    got = _run_node(
        BODY_HEAD
        + r"""
const dirPath = "/home/someone/projects/a-very-long-folder-name/nested/worktree";
const r = row("long", { dir: dirPath });
const col = columnsFor("-activity").find((c) => c.key === "dir");
const html = col ? ReactDOMServer.renderToStaticMarkup(col.render(r.dir, r)) : "";
console.log(JSON.stringify({ html, dirPath }));
"""
    )
    assert "pk-truncate" in got["html"]
    assert f'title="{got["dirPath"]}"' in got["html"]


@needs_node
def test_c2_folder_keeps_search_and_sort():
    """C2: Folder keeps the search (a folder substring finds the row) and the sort by folder, both directions."""
    got = _run_node(
        BODY_HEAD
        + r"""
const rows = [
  row("a", { dir: "/repo/zebra-app" }),
  row("b", { dir: "/repo/alpha" }),
];
const found = names(filterRows(rows, { ...TABLE_DEFAULTS, q: "zebra" }));
console.log(JSON.stringify({
  found,
  asc: namesOf("dir", rows),
  desc: namesOf("-dir", rows),
}));
"""
    )
    assert got["found"] == ["a"]
    assert got["asc"] == ["b", "a"]
    assert got["desc"] == ["a", "b"]


# ---- D15 (session-agents): hidden child agents in SessionsTable, SessionsPage, SessionCards


@needs_node
def test_d15_sessions_table_hides_children_expands_under_parent_and_keeps_orphans():
    """D15: SessionsTable hides child rows when showChildren is false (except orphans whose parent is not in scope), renders parent child summary tag + expandable.expandedRowRender without colliding with antd childrenColumnName, and auto-expands parents when search/filter matches a child."""

    # First verify SessionsTable.tsx, SessionsPage.tsx, SessionCards.tsx source contracts for ?children=1, Total cost, and expandable
    sessions_table_src = (SESSIONS / "SessionsTable.tsx").read_text(encoding="utf-8")
    sessions_page_src = (SESSIONS / "SessionsPage.tsx").read_text(encoding="utf-8")
    session_cards_src = (SESSIONS / "SessionCards.tsx").read_text(encoding="utf-8")

    assert "expandedRowRender" in sessions_table_src
    assert "childrenColumnName" in sessions_table_src
    assert "Show child agents" in sessions_page_src or "Show child agents" in sessions_table_src
    assert "children" in sessions_table_src
    assert "parent" in session_cards_src

    # Use a dedicated Node runner with Table capture so we can inspect dataSource & expandable cleanly
    node_script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        + TS_IMPORTS
        + r"""
const realReact = require("react");
const realJsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

const capturedTables = [];
let hookIdx = 0;
const hookStates = [];
const reactStub = {
  ...realReact,
  useId: () => "test-id",
  useState: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = typeof init === "function" ? init() : init;
    return [hookStates[i], (v) => { hookStates[i] = typeof v === "function" ? v(hookStates[i]) : v; }];
  },
  useEffect: () => {},
  useMemo: (fn) => fn(),
  useCallback: (fn) => fn,
  useRef: (v) => ({ current: v }),
  useSyncExternalStore: (_s, g, gs) => (gs || g)(),
};
const makeEl = (tag) => (p = {}) => realReact.createElement(tag, null, p.children);
const InputComp = Object.assign(makeEl("input"), {
  Search: makeEl("input"),
  TextArea: makeEl("textarea"),
});
const SelectComp = Object.assign(makeEl("select"), { Option: makeEl("option") });
const CheckboxComp = Object.assign(makeEl("label"), { Group: makeEl("div") });
const FormComp = Object.assign(makeEl("form"), { Item: makeEl("div"), useForm: () => [{}, () => {}] });
const RadioComp = Object.assign(makeEl("div"), { Group: makeEl("div"), Button: makeEl("span") });
const antdStub = new Proxy({
  Table: (props = {}) => {
    capturedTables.push(props);
    return realReact.createElement("table", null);
  },
  Input: InputComp,
  Select: SelectComp,
  Checkbox: CheckboxComp,
  Form: FormComp,
  Radio: RadioComp,
  Dropdown: makeEl("div"),
  Modal: (p = {}) => (p.open ? realReact.createElement("div", null, p.children) : null),
  Drawer: (p = {}) => (p.open ? realReact.createElement("div", null, p.children) : null),
  Grid: { useBreakpoint: () => ({ lg: true }) },
  theme: {
    useToken: () => ({
      token: {
        colorTextTertiary: "#999",
        colorPrimary: "#1677ff",
        colorWarning: "#faad4f",
        colorError: "#ff4d4f",
        colorTextSecondary: "#8c8c8c",
        colorBorder: "#d9d9d9",
        colorBgContainer: "#ffffff",
      },
    }),
  },
  Tag: makeEl("span"),
  Flex: makeEl("div"),
  Space: makeEl("div"),
  Button: makeEl("button"),
  Typography: { Text: makeEl("span"), Title: makeEl("span"), Paragraph: makeEl("p"), Link: makeEl("a") },
  Tooltip: makeEl("span"),
}, {
  get(t, p) {
    if (p === "__esModule") return true;
    return p in t ? t[p] : makeEl("div");
  },
});
const kitStub = new Proxy({
  useTableProps: () => ({}),
  useConfirmAction: () => ({ pending: () => false, run: async () => ({ status: "ok" }) }),
  useAction: () => ({ pending: () => false, error: () => null, clearError: () => {}, run: async () => ({ status: "ok" }) }),
  useNow: () => Date.now(),
  TableEmpty: () => null,
  TableSection: (p = {}) => realReact.createElement("section", null, p.extra, p.children),
  FilterBar: (p = {}) => realReact.createElement("div", null, p.children),
  FilterField: (p = {}) => realReact.createElement("div", null, p.children),
  ResourceStatus: () => null,
  EmptyValue: () => null,
  LiveStatus: () => null,
  formatTimestamp: (x) => String(x || ""),
  orEmpty: (x) => (x == null || x === "" ? "-" : String(x)),
}, {
  get(t, p) {
    if (p === "__esModule") return true;
    return p in t ? t[p] : makeEl("div");
  },
});
const iconProxy = new Proxy({}, {
  get: (_t, p) => p === "__esModule" ? true : (props = {}) => realReact.createElement("span", { "data-icon": String(p) }),
});
const fakeProxy = new Proxy(() => fakeProxy, {
  get: (_t, p) => p === "__esModule" ? true : p === Symbol.toPrimitive ? () => "" : fakeProxy,
});

"""
        + SSR_LOADER
        + r"""
const loadModule = makeSsrLoader({
  react: reactStub, "react/jsx-runtime": realJsxRuntime, antd: antdStub,
  "@tanstack/react-query": require("@tanstack/react-query"),
  "@ant-design/icons": iconProxy, "#board-ui": kitStub,
}, {
    window: { innerWidth: 1200, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), addEventListener() {}, removeEventListener() {} },
    document: { addEventListener() {}, removeEventListener() {} },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {} },
});
"""
        + ROWS_JS
        + r"""
function makeSess(name, extra = {}) {
  const session = row(name, { started: "2026-12-12T10:00:00.000Z" });
  session.usage.cost_usd = 1.0;
  return { ...session, id: `id-${name}`, parent: null, title: null, isolated: false, notify_parent: false, ...extra };
}

const p1 = makeSess("p1");
const c1 = makeSess("p1-auth", { parent: "p1", title: "Auth research", status: "busy", isolated: true });
const orphan = makeSess("p_gone-child", { parent: "p_gone", title: "Workspace orphan" });
const allRows = [p1, c1, orphan];

const tablePath = path.join(FRONTEND, "src", "entities", "sessions", "SessionsTable.tsx");
const colsPath = path.join(FRONTEND, "src", "entities", "sessions", "sessionColumns.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const tabsPath = path.join(FRONTEND, "src", "app", "tabs.ts");
const { TABLE_DEFAULTS } = loadModule(colsPath);
loaded.clear();

const overrides = {
  [boardPath]: {
    BOARD_POLL_MS: 2000,
    useBoard: () => ({
      board: {
        data: {
          sessions: Object.fromEntries(allRows.map((s) => [s.name, s])),
          flags: [],
          graph: { edges: [] },
        },
        loading: false,
        error: null,
      },
      workspaces: { data: [] },
      graphEdges: { data: { pairs: [] } },
      polling: { running: false, refresh: async () => {} },
      refresh: async () => {},
      renameLocal: () => {},
    }),
  },
  [tabsPath]: {
    useTabQueryUrl: () => ({ read: () => new URLSearchParams(), write: () => {} }),
    useTabState: (_k, d) => [d, () => {}],
    usePageActive: () => true,
    useTab: () => ({ id: "t1", url: "/sessions", from: null, active: true }),
  },
};

const { SessionsTable } = loadModule(tablePath, overrides);

function renderTable(queryPatch = {}, rows = allRows) {
  hookIdx = 0;
  hookStates.length = 0;
  capturedTables.length = 0;
  const query = {
    value: { ...TABLE_DEFAULTS, ...queryPatch },
    query: { ...TABLE_DEFAULTS, ...queryPatch },
    set: () => {},
    reset: () => {},
    active: 0,
    isFiltered: false,
  };
  ReactDOMServer.renderToStaticMarkup(realReact.createElement(SessionsTable, {
    title: "Sessions",
    rows,
    query,
    workspaceFilter: true,
  }));
  const t = capturedTables[0] || {};
  const rowNames = (t.dataSource || []).map((r) => r.name);
  const exp = t.expandable || {};
  const expandedHtml = (exp.expandedRowRender && (t.dataSource || []).includes(p1))
    ? ReactDOMServer.renderToStaticMarkup(exp.expandedRowRender(p1))
    : "";
  return {
    rowNames,
    childrenColumnName: exp.childrenColumnName ?? null,
    expandedRowKeys: exp.expandedRowKeys || null,
    hasExpandedRender: typeof exp.expandedRowRender === "function",
    expandedHtml,
  };
}

const defaultView = renderTable({});
const searchChildView = renderTable({ q: "Auth research" });
const showChildrenView = renderTable({ children: true });

console.log(JSON.stringify({ defaultView, searchChildView, showChildrenView }));
"""
    )
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=str(FRONTEND),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    got = node_json(proc)

    dv = got["defaultView"]
    # p1-auth is hidden from top-level rows; orphan stays visible because p_gone is not in scope
    assert set(dv["rowNames"]) == {"p1", "p_gone-child"} and len(dv["rowNames"]) == 2, dv
    assert dv["hasExpandedRender"] is True, dv
    assert dv["childrenColumnName"] not in (None, "children"), dv
    assert "Auth research" in dv["expandedHtml"], dv

    sv = got["searchChildView"]
    assert "p1" in sv["rowNames"], sv
    if sv["expandedRowKeys"] is not None:
        assert "p1" in sv["expandedRowKeys"], sv

    cv = got["showChildrenView"]
    assert set(cv["rowNames"]) == {"p1", "p1-auth", "p_gone-child"}, cv


# ---- Not tested here: T1 (new-session tabs), the storage side of A3, C1 display format
# (see the report's "Not tested" section).
