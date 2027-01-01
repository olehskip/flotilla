"""Nav groups, tab rules and shell source contracts, including D1–D4 of specs/nav-other-group.md.

D1-D10 transpile frontend/src/app/navGroups.ts with the frontend's TypeScript and run it in a node vm with an
in-memory localStorage (matching tests/test_quick_switcher.py).
D11-D14 drive frontend/src/app/tabs.ts through the fake browser of tests/test_tab_dupes.py.
D15-D17 check view icons, Shell options, and routes parsed by router.tsx.
D18-D27 are manual page checks and command/doc checks, not tested here.
"""

import json
import re

import pytest
from conftest import REPO
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from support.frontend_harness import FRONTEND, PROXY_MODULES, TS_IMPORTS, needs_node, run_js
from test_usage_refresh_time import _run_node

NAV_GROUPS_TS = FRONTEND / "src" / "app" / "navGroups.ts"
TABS_TS = FRONTEND / "src" / "app" / "tabs.ts"
UI_STATE_TS = FRONTEND / "src" / "app" / "uiState.ts"


TABS_KEY = "flotilla.tabs"
NAV_RESOURCES_KEY = "flotilla.nav.resources"
NAV_OTHER_KEY = "flotilla.nav.other"


# ---- Node helpers for navGroups.ts (D1-D10)

NAV_PRELUDE = r"""
const store = new Map(Object.entries(ARGS.store || {}));
const writtenKeys = new Set();
const fakeLocalStorage = {
  getItem: (k) => {
    if (ARGS.throwOnGet) throw new Error("localStorage.getItem disabled");
    return store.has(k) ? store.get(k) : null;
  },
  setItem: (k, v) => {
    if (ARGS.throwOnSet) throw new Error("localStorage.setItem quota exceeded");
    writtenKeys.add(k);
    store.set(k, String(v));
  },
  removeItem: (k) => { store.delete(k); },
};
const N = makeLoader(makeBrowser("/", fakeLocalStorage))(NG_FILE);
"""


def _run_nav(
    body: str,
    store: dict | None = None,
    sequences: list | None = None,
    throw_on_get: bool = False,
    throw_on_set: bool = False,
):
    """Transpile navGroups.ts and run `body` in node; return the last stdout line parsed as JSON."""
    assert NAV_GROUPS_TS.is_file(), f"{NAV_GROUPS_TS} does not exist: the module under test is missing"
    args = {
        "store": store or {},
        "sequences": sequences or [],
        "throwOnGet": throw_on_get,
        "throwOnSet": throw_on_set,
    }
    return run_js(BROWSER_PRELUDE + NAV_PRELUDE, body, args, NG_FILE=NAV_GROUPS_TS)


# ---- Node helpers for tabs.ts (D11-D14, same setup as tests/test_tab_dupes.py)

BROWSER_PRELUDE = (
    TS_IMPORTS
    + PROXY_MODULES
    + r"""
// A fake browser: an address with a history, a localStorage, and popstate listeners on the window.
function makeBrowser(initialUrl = "/", storage) {
  const store = new Map();
  const localStorage = storage ?? {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
    clear: () => store.clear(),
  };
  const listeners = {};
  const location = { href: "/", pathname: "/", search: "", hash: "" };
  const setAddress = (url) => {
    const u = new URL(url, "http://localhost");
    Object.assign(location, { href: u.href.replace("http://localhost", ""), pathname: u.pathname, search: u.search, hash: u.hash });
  };
  setAddress(initialUrl);
  const history = {
    replaceState(_s, _t, url) { setAddress(url); },
    pushState(_s, _t, url) { setAddress(url); },
    back() {}, forward() {}, go() {},
  };
  const win = {
    location, history, localStorage, sessionStorage: localStorage,
    scrollX: 0, scrollY: 0, innerWidth: 1024, innerHeight: 768,
    scrollTo() {}, scrollBy() {},
    requestAnimationFrame: (f) => { f(0); return 0; }, cancelAnimationFrame() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) { listeners[type] = (listeners[type] || []).filter((f) => f !== fn); },
    dispatchEvent(e) { (listeners[e.type] || []).forEach((f) => f(e)); return true; },
  };
  // the browser's Back or forward: the address changes, then popstate fires on the window
  const popstate = (url) => {
    setAddress(url);
    (listeners.popstate || []).forEach((f) => f({ type: "popstate", state: null }));
  };
  return { store, win, location, history, localStorage, popstate };
}
function makeLoader(browser) {
  const reactStub = {
    Fragment: Symbol.for("react.fragment"),
    createElement: (type, props, ...children) => ({ type, props: { ...(props || {}), children } }),
    jsx: (type, props) => ({ type, props: props || {} }),
    jsxs: (type, props) => ({ type, props: props || {} }),
    createContext: (def) => ({ _v: def, Provider: ({ children }) => children }),
    useContext: (ctx) => ctx._v,
    useMemo: (fn) => fn(),
    useSyncExternalStore: (_sub, getSnapshot) => getSnapshot(),
  };
  const doc = {
    visibilityState: "visible",
    addEventListener() {},
    removeEventListener() {},
  };
  const sandbox = {
    console, window: browser.win, localStorage: browser.localStorage, sessionStorage: browser.localStorage,
    location: browser.location, history: browser.history, document: doc, navigator: fakeProxy,
    fetch: async (_url, init) => ({
      ok: true,
      status: 200,
      json: async () => ({ state: init && init.body ? (JSON.parse(init.body).state || {}) : {}, revs: {} }),
    }),
    AbortController: typeof AbortController !== "undefined" ? AbortController : function () { this.signal = {}; this.abort = () => {}; },
    AbortSignal: typeof AbortSignal !== "undefined" ? AbortSignal : function () {},
    setTimeout: () => 0, clearTimeout() {}, queueMicrotask: (f) => f(),
    requestAnimationFrame: (f) => { f(0); return 0; }, cancelAnimationFrame() {},
    Event: class { constructor(type) { this.type = type; } },
    CustomEvent: class { constructor(type, o) { this.type = type; this.detail = o && o.detail; } },
    Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean, Error, TypeError, RangeError,
    Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
  };
  const context = vm.createContext(sandbox);
  const loaded = new Map();
  // relative imports load for real; packages other than react are inert proxies
  const load = (abs) => {
    const norm = path.resolve(abs);
    if (loaded.has(norm)) return loaded.get(norm).exports;
    const outputText = transpileTsx(norm);
    const mod = { exports: {} };
    loaded.set(norm, mod);
    const req = (id) => {
      if (id === "react" || id === "react/jsx-runtime") return reactStub;
      if (id.startsWith(".")) return load(resolveFile(path.dirname(norm), id));
      return fakeProxy;
    };
    const wrapper = vm.runInContext("(function (exports, module, require) {" + outputText + "\n})", context, { filename: norm });
    wrapper(mod.exports, mod, req);
    return mod.exports;
  };
  return load;
}
"""
)

TABS_HEAD = r"""
const b = makeBrowser(ARGS.start || "/sessions");
for (const [k, v] of Object.entries(ARGS.saved || {})) b.store.set(k, v);
const load = makeLoader(b);
const T = load(ARGS.file), U = load(ARGS.uiStateFile);
U.applyRemoteUiState({});
const st = () => {
  const shared = U.getSharedValue("tabs");
  if (!shared) return T.useTabs();
  return {
    tabs: shared.tabs,
    closed: shared.closed,
    active: b.store.get("flotilla.active-tab") ?? shared.tabs[0]?.id ?? null,
  };
};
const out = (x) => console.log(JSON.stringify(x));
"""


def _run_tabs(body: str, **args):
    """Run `body` against tabs.ts with a fake browser; return the last stdout line parsed as JSON."""
    assert TABS_TS.is_file(), f"{TABS_TS} does not exist: the module under test is missing"
    assert UI_STATE_TS.is_file(), f"{UI_STATE_TS} does not exist: uiState module is missing"
    args = {"file": str(TABS_TS), "uiStateFile": str(UI_STATE_TS), **args}
    return run_js(BROWSER_PRELUDE + TABS_HEAD, body, args)


def _tab(tab_id: str, url: str, pinned: bool, from_: str | None = None) -> dict:
    return {"id": tab_id, "url": url, "pinned": pinned, "from": from_, "used": 1, "scroll": 0}


def _saved(tabs: list[dict], active: str) -> dict:
    return {TABS_KEY: json.dumps({"tabs": tabs, "active": active, "closed": []})}


# ---- Source parsing helpers (D15-D17)


def _read_text(rel_path: str) -> str:
    return (REPO / rel_path).read_text(encoding="utf-8")


def _skip_string_or_comment(src: str, idx: int) -> int | None:
    """If `idx` starts a string literal or comment, return the index after it; otherwise None."""
    ch = src[idx]
    if ch in ("'", '"', "`"):
        i = idx + 1
        while i < len(src):
            if src[i] == "\\":
                i += 2
                continue
            if src[i] == ch:
                return i + 1
            i += 1
        return len(src)
    if src.startswith("//", idx):
        nl = src.find("\n", idx)
        return len(src) if nl < 0 else nl + 1
    if src.startswith("/*", idx):
        end = src.find("*/", idx + 2)
        return len(src) if end < 0 else end + 2
    return None


def _extract_delimited(src: str, open_idx: int, open_ch: str, close_ch: str) -> str:
    """Return the substring from `open_idx` through its matching `close_ch`."""
    assert src[open_idx] == open_ch
    depth = 0
    i = open_idx
    while i < len(src):
        skipped = _skip_string_or_comment(src, i)
        if skipped is not None:
            i = skipped
            continue
        ch = src[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return src[open_idx : i + 1]
        i += 1
    raise AssertionError(f"Unclosed {open_ch!r} starting at index {open_idx}")


def _split_top_level(inner: str) -> list[str]:
    """Split comma-separated items at depth 0, respecting {}, [], (), strings, and comments."""
    items: list[str] = []
    start = 0
    depth = 0
    i = 0
    while i < len(inner):
        skipped = _skip_string_or_comment(inner, i)
        if skipped is not None:
            i = skipped
            continue
        ch = inner[i]
        if ch in "{[(":
            depth += 1
        elif ch in "}])":
            depth -= 1
        elif ch == "," and depth == 0:
            part = inner[start:i].strip()
            if part:
                items.append(part)
            start = i + 1
        i += 1
    tail = inner[start:].strip()
    if tail:
        items.append(tail)
    return items


def _find_assigned_literal(src: str, name: str, open_ch: str, close_ch: str) -> str:
    """Find `name (: Type)? = <open_ch>...<close_ch>` and return the delimited literal."""
    m = re.search(rf"\b{re.escape(name)}\b(?:\s*:[^=]*?)?\s*=\s*\{open_ch}", src)
    assert m is not None, f"Could not find assignment to {name} starting with {open_ch!r}"
    return _extract_delimited(src, m.end() - 1, open_ch, close_ch)


def _object_entries(obj_src: str) -> dict[str, str]:
    """Parse top-level `key: value` entries from a `{ ... }` JS/TS object literal."""
    assert obj_src.startswith("{") and obj_src.endswith("}")
    entries: dict[str, str] = {}
    for item in _split_top_level(obj_src[1:-1]):
        m = re.match(r"^(?:(['\"])([^'\"]+)\1|([A-Za-z_$][A-Za-z0-9_$]*))\s*:\s*([\s\S]+)$", item)
        if m:
            key = m.group(2) if m.group(2) is not None else m.group(3)
            entries[key] = m.group(4).strip()
    return entries


# ---- D1-D10: frontend/src/app/navGroups.ts


@needs_node
def test_d1_nav_items_exact_order():
    """Needs me D1 / Other D1: NAV_ITEMS lists the nine top-level items in order with Needs me after Overview and Other last."""
    got = _run_nav("console.log(JSON.stringify(N.NAV_ITEMS));")
    assert got == [
        "sessions",
        "overview",
        "needs-me",
        "resources",
        "worktrees",
        "harness",
        "usage-left",
        "settings",
        "other",
    ]


@needs_node
def test_d2_nav_groups_exact_shape():
    """Other D1 and D3, Retro D11: Show Retro fourth in Other and preserve the remaining groups."""
    got = _run_nav("console.log(JSON.stringify(N.NAV_GROUPS));")
    assert got == {
        "sessions": {
            "label": "Sessions",
            "remember": False,
            "views": [
                {"view": "sessions", "label": "Sessions"},
                {"view": "workspaces", "label": "Workspaces"},
            ],
        },
        "resources": {
            "label": "Resources",
            "remember": True,
            "views": [
                {"view": "runs", "label": "Runs"},
                {"view": "processes", "label": "Processes"},
                {"view": "files", "label": "Files"},
                {"view": "watches", "label": "Watches"},
            ],
        },
        "other": {
            "label": "Other",
            "remember": True,
            "views": [
                {"view": "messages", "label": "Messages"},
                {"view": "graph", "label": "Graph"},
                {"view": "stats", "label": "Stats"},
                {"view": "retro", "label": "Retro"},
            ],
        },
    }


@needs_node
def test_d3_nav_item_of_maps_views_and_rejects_unknown():
    """Needs me D1 / Other D1 / Retro D11: Select Needs me and Other on their member routes and ignore group IDs as routes."""
    inputs = [
        "sessions",
        "workspaces",
        "runs",
        "processes",
        "files",
        "watches",
        "overview",
        "needs-me",
        "messages",
        "graph",
        "stats",
        "retro",
        "harness",
        "usage-left",
        "settings",
        "cards",
        "grid",
        "resources",
        "other",
        "nope",
        None,
    ]
    got = _run_nav(f"const inputs = {json.dumps(inputs)};\nconsole.log(JSON.stringify(inputs.map((v) => N.navItemOf(v))));")
    assert dict(zip(inputs, got)) == {
        "sessions": "sessions",
        "workspaces": "sessions",
        "runs": "resources",
        "processes": "resources",
        "files": "resources",
        "watches": "resources",
        "overview": "overview",
        "needs-me": "needs-me",
        "messages": "other",
        "graph": "other",
        "stats": "other",
        "retro": "other",
        "harness": "harness",
        "usage-left": "usage-left",
        "settings": "settings",
        "cards": None,
        "grid": None,
        "resources": None,
        "other": None,
        "nope": None,
        None: None,
    }


@needs_node
def test_d4_group_of_maps_sub_views_and_returns_null_otherwise():
    """Other D1 / Retro D11: Group the Other sub-views without treating the group ID as one."""
    inputs = [
        "sessions",
        "workspaces",
        "runs",
        "processes",
        "files",
        "watches",
        "messages",
        "graph",
        "stats",
        "retro",
        "overview",
        "cards",
        "grid",
        "resources",
        "other",
        None,
    ]
    got = _run_nav(f"const inputs = {json.dumps(inputs)};\nconsole.log(JSON.stringify(inputs.map((v) => N.groupOf(v))));")
    assert dict(zip(inputs, got)) == {
        "sessions": "sessions",
        "workspaces": "sessions",
        "runs": "resources",
        "processes": "resources",
        "files": "resources",
        "watches": "resources",
        "messages": "other",
        "graph": "other",
        "stats": "other",
        "retro": "other",
        "overview": None,
        "cards": None,
        "grid": None,
        "resources": None,
        "other": None,
        None: None,
    }


@needs_node
def test_d5_empty_storage_defaults():
    """Needs me D1 / Other D3: Empty storage opens Messages and preserves the existing defaults including /needs-me."""
    got = _run_nav(
        r"""
console.log(JSON.stringify({
  resourcesPath: N.navItemPath("resources"),
  resourcesLast: N.lastView("resources"),
  sessionsPath: N.navItemPath("sessions"),
  otherPath: N.navItemPath("other"),
  overviewPath: N.navItemPath("overview"),
  needsMePath: N.navItemPath("needs-me"),
  usageLeftPath: N.navItemPath("usage-left"),
  settingsPath: N.navItemPath("settings"),
}));
"""
    )
    assert got == {
        "resourcesPath": "/runs",
        "resourcesLast": "runs",
        "sessionsPath": "/sessions",
        "otherPath": "/messages",
        "overviewPath": "/overview",
        "needsMePath": "/needs-me",
        "usageLeftPath": "/usage-left",
        "settingsPath": "/settings",
    }


@needs_node
def test_d6_remember_view_persists_and_updates_resources_path():
    """D6: rememberView stores 'processes', 'files' and 'runs' under 'flotilla.nav.resources' and updates navItemPath('resources')."""
    got = _run_nav(
        r"""
N.rememberView("processes");
const afterProcesses = {
  stored: fakeLocalStorage.getItem("flotilla.nav.resources"),
  path: N.navItemPath("resources"),
  last: N.lastView("resources"),
};
N.rememberView("files");
const afterFiles = {
  stored: fakeLocalStorage.getItem("flotilla.nav.resources"),
  path: N.navItemPath("resources"),
  last: N.lastView("resources"),
};
N.rememberView("runs");
const afterRuns = {
  stored: fakeLocalStorage.getItem("flotilla.nav.resources"),
  path: N.navItemPath("resources"),
  last: N.lastView("resources"),
};
console.log(JSON.stringify({ afterProcesses, afterFiles, afterRuns }));
"""
    )
    assert got["afterProcesses"] == {"stored": "processes", "path": "/processes", "last": "processes"}
    assert got["afterFiles"] == {"stored": "files", "path": "/files", "last": "files"}
    assert got["afterRuns"] == {"stored": "runs", "path": "/runs", "last": "runs"}


@needs_node
def test_d7_remember_view_writes_nothing_for_non_remembering_views():
    """D7: rememberView writes nothing for sessions/non-group/unknown/null views and leaves navItemPath('sessions') as '/sessions'."""
    got = _run_nav(
        r"""
for (const v of ["workspaces", "sessions", "overview", "cards", "nope", null]) {
  N.rememberView(v);
}
console.log(JSON.stringify({
  keys: [...store.keys()],
  written: [...writtenKeys],
  sessionsPath: N.navItemPath("sessions"),
}));
"""
    )
    assert got["keys"] == []
    assert got["written"] == []
    assert got["sessionsPath"] == "/sessions"


@needs_node
def test_d8_invalid_stored_values_and_storage_errors_fall_back():
    """D8: Invalid stored values fall back to 'runs'; getItem/setItem exceptions are swallowed."""
    for bad in ("unregistered", "", "sessions", '{"x":1}'):
        got = _run_nav(
            'console.log(JSON.stringify({ path: N.navItemPath("resources"), last: N.lastView("resources") }));',
            store={NAV_RESOURCES_KEY: bad},
        )
        assert got == {"path": "/runs", "last": "runs"}, f"bad value {bad!r} did not fall back: {got}"

    got_get_err = _run_nav(
        'console.log(JSON.stringify({ path: N.navItemPath("resources"), last: N.lastView("resources") }));',
        throw_on_get=True,
    )
    assert got_get_err == {"path": "/runs", "last": "runs"}

    got_set_err = _run_nav(
        r"""
N.rememberView("processes");
console.log(JSON.stringify({ path: N.navItemPath("resources"), keys: [...store.keys()] }));
""",
        throw_on_set=True,
    )
    assert got_set_err == {"path": "/runs", "keys": []}


@needs_node
@pytest.mark.parametrize("stored", ["", "runs", "unknown"])
def test_other_memory_defaults_to_messages_for_invalid_values(stored):
    """Other D3: Invalid Other destinations fall back to Messages."""
    got = _run_nav(
        'console.log(JSON.stringify(N.navItemPath("other")));',
        store={NAV_OTHER_KEY: stored},
    )
    assert got == "/messages"


# ---- D9: Hypothesis property over sequences of rememberView calls in a single node process

_D3_VIEWS = [
    "sessions",
    "workspaces",
    "runs",
    "processes",
    "watches",
    "overview",
    "messages",
    "graph",
    "stats",
    "retro",
    "harness",
    "replay",
    "usage-left",
    "settings",
    "cards",
    "grid",
    "resources",
    "nope",
]
_ARG = st.one_of(st.sampled_from(_D3_VIEWS), st.none(), st.just("files"), st.text(max_size=20))
_SEQ = st.lists(_ARG, min_size=0, max_size=30)


@needs_node
@settings(suppress_health_check=[HealthCheck.too_slow])
@given(sequences=st.lists(_SEQ, min_size=1, max_size=25))
def test_d9_remember_view_sequence_property(sequences):
    """Other D3 / Retro D11: Navigation memory follows the last member of each group independently."""
    got = _run_nav(
        r"""
const results = ARGS.sequences.map((seq) => {
  store.clear();
  writtenKeys.clear();
  for (const arg of seq) N.rememberView(arg);
  return {
    resourcesPath: N.navItemPath("resources"),
    otherPath: N.navItemPath("other"),
    keys: [...store.keys()],
    written: [...writtenKeys],
  };
});
console.log(JSON.stringify(results));
""",
        sequences=sequences,
    )
    assert len(got) == len(sequences)
    for seq, res in zip(sequences, got):
        expected_keys = set()
        for key, path_field, members in (
            (NAV_RESOURCES_KEY, "resourcesPath", ("runs", "processes", "files", "watches")),
            (NAV_OTHER_KEY, "otherPath", ("messages", "graph", "stats", "retro")),
        ):
            last_member = next((arg for arg in reversed(seq) if arg in members), None)
            assert res[path_field] == f"/{last_member or members[0]}", f"wrong path for {seq!r}: {res}"
            if last_member is not None:
                expected_keys.add(key)
        assert set(res["written"]) == set(res["keys"]) == expected_keys, f"wrong keys for {seq!r}: {res}"


@needs_node
def test_d10_runtime_push_adds_subview_to_resources():
    """D10: Pushing { view: 'sample', label: 'Sample' } onto NAV_GROUPS.resources.views at runtime updates navItemOf, groupOf, rememberView, and navItemPath."""
    got = _run_nav(
        r"""
N.rememberView("sample");
const before = {
  navItem: N.navItemOf("sample"),
  group: N.groupOf("sample"),
  path: N.navItemPath("resources"),
  keys: [...store.keys()],
};
N.NAV_GROUPS.resources.views.push({ view: "sample", label: "Sample" });
const afterPush = {
  navItem: N.navItemOf("sample"),
  group: N.groupOf("sample"),
};
N.rememberView("sample");
const afterRemember = {
  stored: fakeLocalStorage.getItem("flotilla.nav.resources"),
  path: N.navItemPath("resources"),
  last: N.lastView("resources"),
};
console.log(JSON.stringify({ before, afterPush, afterRemember }));
"""
    )
    assert got["before"] == {"navItem": None, "group": None, "path": "/runs", "keys": []}
    assert got["afterPush"] == {"navItem": "resources", "group": "resources"}
    assert got["afterRemember"] == {"stored": "sample", "path": "/sample", "last": "sample"}


# ---- D11-D14: frontend/src/app/tabs.ts


@needs_node
def test_d11_route_key_unchanged_for_moved_routes():
    """D11: routeKey is unchanged for workspaces, runs, processes, files, and sessions routes."""
    urls = [
        "/workspaces",
        "/workspaces/w1/notes",
        "/runs?state=failed",
        "/processes",
        "/files",
        "/sessions?sort=name",
    ]
    got = _run_tabs(
        f'const urls = {json.dumps(urls)};\nout({{ keys: urls.map((u) => T.routeKey(u)), sessions: T.routeKey("/sessions") }});'
    )
    assert dict(zip(urls, got["keys"])) == {
        "/workspaces": "workspaces",
        "/workspaces/w1/notes": "workspaces/w1",
        "/runs?state=failed": "runs",
        "/processes": "processes",
        "/files": "files",
        "/sessions?sort=name": "sessions",
    }
    assert got["sessions"] != got["keys"][0]


@needs_node
def test_d12_tab_addresses_focus_their_tab_and_a_workspace_page_opens_no_tab():
    """D12 of specs/nav-groups.md, as N3 and N4 of specs/nav-not-tabs.md: openUrl of a workspace tab address adds it and
    shows it, a second open of that address focuses the existing tab, and the workspace list (a page) opens no tab."""
    got = _run_tabs(
        r"""
T.openUrl("/workspaces/w1");
const step1 = st();
T.openUrl("/sessions");
T.openUrl("/sessions/a");
T.openUrl("/workspaces/w1");
const step3 = st();
T.openUrl("/workspaces");
out({
  step1,
  step3,
  step4Tabs: st().tabs,
  address: b.location.pathname,
  active: b.store.get("flotilla.active-tab") ?? null,
});
"""
    )
    s1 = got["step1"]
    assert [(t["url"], t["pinned"]) for t in s1["tabs"]] == [("/workspaces/w1", False)], f"step 1: {s1['tabs']}"
    assert s1["active"] == s1["tabs"][0]["id"], f"step 1: the new tab must be shown: {s1}"

    s3 = got["step3"]
    assert [t["url"] for t in s3["tabs"]] == ["/workspaces/w1", "/sessions/a"], f"step 3: {s3['tabs']}"
    assert s3["active"] == s3["tabs"][0]["id"], f"step 3: the existing workspace tab must be focused: {s3}"

    assert [t["url"] for t in got["step4Tabs"]] == ["/workspaces/w1", "/sessions/a"], "the page must add no tab"
    assert got["address"] == "/workspaces", f"the workspace list must show: {got}"
    assert got["active"] not in [t["id"] for t in got["step4Tabs"]], f"no tab may be highlighted on a page: {got}"


@needs_node
def test_d13_unpinned_tab_navigates_to_another_address_and_back_via_popstate():
    """D13 of specs/nav-groups.md, as N4 and N8 of specs/nav-not-tabs.md: in an unpinned /sessions/a tab, openUrl('/sessions/b')
    reuses that tab with from='/sessions/a', and popstate('/sessions/a') takes it back without a new tab."""
    got = _run_tabs(
        r"""
T.openUrl("/sessions/a");
const opened = st();
const aId = opened.active;
T.openUrl("/sessions/b");
const afterOpen = st();
b.popstate("/sessions/a");
const afterBack = st();
out({ aId, opened, afterOpen, afterBack });
"""
    )
    assert [t["url"] for t in got["opened"]["tabs"]] == ["/sessions/a"]

    after_open = got["afterOpen"]
    assert len(after_open["tabs"]) == 1, f"the tab must be reused: {after_open['tabs']}"
    assert after_open["active"] == got["aId"]
    tab = after_open["tabs"][0]
    assert tab["url"] == "/sessions/b", f"the tab must move to /sessions/b: {tab}"
    assert tab["from"] == "/sessions/a", f"the tab must remember its origin: {tab}"

    after_back = got["afterBack"]
    assert len(after_back["tabs"]) == 1, f"Back must not add a tab: {after_back['tabs']}"
    assert after_back["active"] == got["aId"]
    back_tab = after_back["tabs"][0]
    assert back_tab["url"] == "/sessions/a", f"Back must take the tab to /sessions/a: {back_tab}"


@needs_node
def test_d14_saved_tabs_for_tab_addresses_load_with_urls_pins_and_order():
    """D14 of specs/nav-groups.md, as N10 of specs/nav-not-tabs.md: saved state with pinned /workspaces/w1 and unpinned
    /sessions/p1, /grid?s=a,b and /sessions/q1/agents/x1 loads with the same URLs, pins and order."""
    saved = _saved(
        [
            _tab("w1", "/workspaces/w1", True),
            _tab("p1", "/sessions/p1", False),
            _tab("g1", "/grid?s=a,b", False),
            _tab("q1", "/sessions/q1/agents/x1", False),
        ],
        active="p1",
    )
    got = _run_tabs("out(st());", saved=saved, start="/")
    assert [(t["id"], t["url"], t["pinned"]) for t in got["tabs"]] == [
        ("w1", "/workspaces/w1", True),
        ("p1", "/sessions/p1", False),
        ("g1", "/grid?s=a,b", False),
        ("q1", "/sessions/q1/agents/x1", False),
    ]
    assert got["active"] == "p1"


# ---- D15-D17: Source checks on TabStrip.tsx, viewIcons.tsx, Shell.tsx


def test_d15_tab_titles_and_view_icons():
    """D15: viewIcons.tsx keeps the nav icons of Workspaces, Runs, Processes and Files and adds resources (HddOutlined). The tab strip lists no pages (N2 of specs/nav-not-tabs.md), so it has no page titles or view icons to check."""
    icons_src = _read_text("frontend/src/app/viewIcons.tsx")
    for icon in ("FolderOutlined", "FieldTimeOutlined", "DashboardOutlined", "HddOutlined"):
        assert re.search(
            rf"import\s*\{{[^}}]*\b{icon}\b[^}}]*\}}\s*from\s*['\"]@ant-design/icons['\"]",
            icons_src,
        ), f"viewIcons.tsx must import {icon} from '@ant-design/icons'"

    view_icons = _object_entries(_find_assigned_literal(icons_src, "VIEW_ICONS", "{", "}"))
    assert re.search(r"\bFolderOutlined\b", view_icons.get("workspaces", ""))
    assert re.search(r"\bFieldTimeOutlined\b", view_icons.get("runs", ""))
    assert re.search(r"\bDashboardOutlined\b", view_icons.get("processes", ""))
    assert re.search(r"\bHddOutlined\b", view_icons.get("resources", ""))
    assert "files" in view_icons


@needs_node
def test_d16_shell_views_list_nav_items_in_order_with_labels_and_overview_star():
    """Needs me D1 / D16: evaluate the Shell navigation options, including Needs me and the Overview star."""
    views = _run_node(r"""
const {exports: nav} = loadTs("src/app/navGroups.ts");
const {exports: shell} = loadTs("src/app/Shell.tsx", "\nexports.views = VIEWS;", {
  "./navGroups": nav,
  "@ant-design/icons": {StarFilled: "star"},
});
console.log(JSON.stringify(shell.views.map(({value, label, icon}) =>
  [value, label, icon?.type === "star"])));
""")
    assert views == [
        ["sessions", "Sessions", False],
        ["overview", "Overview", True],
        ["needs-me", "Needs me", False],
        ["resources", "Resources", False],
        ["worktrees", "Worktrees", False],
        ["harness", "Harness", False],
        ["usage-left", "Usage", False],
        ["settings", "Settings", False],
        ["other", "Other", False],
    ]


@needs_node
def test_d17_shell_routing_accepts_group_views_cards_grid_and_rejects_resources():
    """D17 and Retro D11: route grouped views including Retro, cards, grid and workspace details, but reject /resources."""
    pages = _object_entries(_find_assigned_literal(_read_text("frontend/src/app/Shell.tsx"), "PAGES", "{", "}"))
    views = ["sessions", "workspaces", "runs", "processes", "files", "overview", "cards", "grid", "retro"]
    assert set(views) <= pages.keys()
    assert "resources" not in pages
    paths = [f"/{view}" for view in views] + ["/resources", "/workspaces/w1/notes"]
    routes = _run_tabs(f"""
const router = load("src/app/router.tsx");
console.log(JSON.stringify({json.dumps(paths)}.map(path => router.parseRoute(path))));
""")
    assert [route["view"] for route in routes[:-1]] == [*views, None]
    assert routes[-1] == {"view": "workspaces", "workspace": "w1", "tab": "notes"}
