"""Tests for specs/tab-dupes.md (D1-D8): no second tab for the same page, in frontend/src/app/tabs.ts.

The tab store is driven through node the way test_quick_switcher.py and test_chunk_reload.py run frontend TypeScript:
the module is transpiled with the frontend's typescript and run in a vm context with a fake browser (window, location,
history, scroll, localStorage, fetch). The store hydrates via uiState.applyRemoteUiState({}) (seeding any legacy
`flotilla.tabs` in localStorage), keeps `{tabs, closed}` in uiState and `active` under `flotilla.active-tab`. Back and
forward are a `popstate` on the fake window after its address changes.
Pages are not tabs (specs/nav-not-tabs.md): the session addresses here stand for tabs.
D8 is a hypothesis property: each generated step sequence runs in its own node process and the invariants are checked here.
"""

import json
import shutil

import pytest
from conftest import REPO
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from node_runner import run_node_eval

FRONTEND = REPO / "frontend"
TABS_TS = FRONTEND / "src" / "app" / "tabs.ts"
UI_STATE_TS = FRONTEND / "src" / "app" / "uiState.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

KEY = "flotilla.tabs"  # the saved-state key (spec: "Saved state uses the existing key flotilla.tabs")


# ---- Node helpers

PRELUDE = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const fakeProxy = new Proxy(function () { return fakeProxy; }, {
  get(_t, p) {
    if (p === "__esModule") return true;
    if (p === Symbol.toPrimitive) return () => "";
    return fakeProxy;
  },
  apply() { return fakeProxy; },
});
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c)) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}
// A fake browser: an address with a history, a localStorage, and popstate listeners on the window.
function makeBrowser(initialUrl = "/") {
  const store = new Map();
  const localStorage = {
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
    scrollTo(_x, y) { this.scrollY = y; }, scrollBy() {},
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
function loadTabs(browser, file, uiStateFile) {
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
    const { outputText } = ts.transpileModule(fs.readFileSync(norm, "utf8"), {
      fileName: norm,
      compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
    });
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
  return { T: load(file), U: load(uiStateFile) };
}
"""

# The common head of every body: a fake browser (starting at ARGS.start, with ARGS.saved in its localStorage), the
# store hydrated via U.applyRemoteUiState({}), `st()` reading shared tabs + local active, and `out()` to print JSON.
HEAD = r"""
const b = makeBrowser(ARGS.start || "/sessions");
for (const [k, v] of Object.entries(ARGS.saved || {})) b.store.set(k, v);
const { T, U } = loadTabs(b, ARGS.file, ARGS.uiStateFile);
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


def _node(body: str, **args):
    """Run `body` against the store with the given fake browser; return the one JSON line it prints."""
    assert TABS_TS.is_file(), f"{TABS_TS} does not exist: the module under test is missing"
    assert UI_STATE_TS.is_file(), f"{UI_STATE_TS} does not exist: uiState module is missing"
    args = {"file": str(TABS_TS), "uiStateFile": str(UI_STATE_TS), **args}
    script = "const ARGS = " + json.dumps(args) + ";\n" + PRELUDE + HEAD + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _tab(tab_id: str, url: str, pinned: bool, from_: str | None = None) -> dict:
    """A saved tab in the shape the store writes (id, url, pinned, from, used, scroll)."""
    return {"id": tab_id, "url": url, "pinned": pinned, "from": from_, "used": 1, "scroll": 0}


def _saved(tabs: list[dict], active: str) -> dict:
    """The saved state the store reads at load: the key `flotilla.tabs` with its JSON."""
    return {KEY: json.dumps({"tabs": tabs, "active": active, "closed": []})}


# ---- D1: Back to /sessions from the tab opened from it shows the page, with no tab highlighted


@needs_node
def test_d1_back_to_sessions_shows_the_page_with_no_tab_highlighted():
    """D1 of specs/tab-dupes.md, as N3 and N8 of specs/nav-not-tabs.md: /sessions is a page, so Back to it shows the
    Sessions page in the page slot, no tab is highlighted and no tab takes the page's address."""
    got = _node(
        r"""
T.openUrl("/sessions/a");
b.popstate("/sessions");
out({
  tabs: st().tabs.map((t) => t.url),
  ids: st().tabs.map((t) => t.id),
  address: b.location.pathname,
  active: b.store.get("flotilla.active-tab") ?? null,
});
"""
    )
    assert got["address"] == "/sessions", f"Back must show the Sessions page: {got}"
    assert "/sessions" not in got["tabs"], f"a page must not get a tab: {got['tabs']}"
    assert got["active"] not in got["ids"], f"no tab may be highlighted on a page: {got}"


# ---- D2: Back to /sessions?q=x shows that page with its query, and no tab


@needs_node
def test_d2_back_to_sessions_with_query_shows_the_page_with_its_query():
    """D2 of specs/tab-dupes.md, as N3 of specs/nav-not-tabs.md: Back to /sessions?q=x shows that page address, query
    included, in the page slot; no tab is created for the Sessions list."""
    got = _node(
        r"""
T.openUrl("/sessions/a");
b.popstate("/sessions?q=x");
out({
  tabs: st().tabs.map((t) => t.url),
  ids: st().tabs.map((t) => t.id),
  address: b.location.pathname + b.location.search,
  active: b.store.get("flotilla.active-tab") ?? null,
});
"""
    )
    assert got["address"] == "/sessions?q=x", f"the page must show with its query: {got}"
    assert [u for u in got["tabs"] if u == "/sessions" or u.startswith("/sessions?")] == [], f"no Sessions list tab: {got}"
    assert got["active"] not in got["ids"], f"no tab may be highlighted on a page: {got}"


# ---- D3: Back to a route no other tab has: the active tab takes the address (today's behaviour)


@needs_node
def test_d3_back_to_own_route_is_applied_to_the_active_tab():
    """D3: A goes back from /sessions/a?tab=usage to /sessions/a: no other tab has the route, so A takes the address
    /sessions/a; no tab is added or closed. (Opening A from the page slot adds the one tab.)"""
    got = _node(
        r"""
T.openUrl("/sessions/a?tab=usage");
b.popstate("/sessions/a");
out({ after: st() });
"""
    )
    state = got["after"]
    tabs = state["tabs"]
    assert len(tabs) == 1, f"no tab may be added or closed: {tabs}"
    active = [t for t in tabs if t["id"] == state["active"]]
    assert len(active) == 1 and active[0]["url"] == "/sessions/a", f"the active tab must be at /sessions/a: {state}"
    assert [t["url"] for t in tabs if t["url"].startswith("/sessions/a")] == ["/sessions/a"], "one tab for /sessions/a"
    assert state["closed"] == [], f"nothing may be closed: {state['closed']}"


# ---- D4: a pinned active tab is never closed by Back


@needs_node
def test_d4_back_from_pinned_active_tab_keeps_it_pinned_and_unchanged():
    """D4: tabs [S (/sessions/s), P (pinned, /sessions/p)], P active: Back to /sessions/s makes S active, and P stays
    pinned at /sessions/p; a pinned tab is never closed by this."""
    got = _node(
        r"""
T.openUrl("/sessions/s");
T.openUrl("/sessions/p", { background: true });
const [s, p] = st().tabs.map((t) => t.id);
T.setPinned(p, true);
T.activate(p);
const before = st();
b.popstate("/sessions/s");
out({ before, after: st() });
"""
    )
    before = got["before"]
    assert before["active"] == next(t["id"] for t in before["tabs"] if t["url"] == "/sessions/p"), (
        f"setup: /sessions/p must be the active tab: {before}"
    )
    state = got["after"]
    by_url = {t["url"]: t for t in state["tabs"]}
    assert "/sessions/p" in by_url and by_url["/sessions/p"]["pinned"] is True, f"P must stay pinned at /sessions/p: {state}"
    assert "/sessions/s" in by_url, f"S must still be there: {state}"
    assert state["active"] == by_url["/sessions/s"]["id"], f"S must become active: {state}"
    assert len(state["tabs"]) == 2, f"no tab may be closed: {state['tabs']}"


# ---- D5: two pinned tabs of one route, from old saved state, load as one (D6 at load)


@needs_node
def test_d5_two_pinned_tabs_of_one_route_load_as_the_first_one():
    """D5: saved state with two pinned tabs of /sessions/r: at load one of them is kept, the first pinned one."""
    saved = _saved(
        [_tab("p1", "/sessions/r", True), _tab("p2", "/sessions/r", True), _tab("x1", "/sessions/x", False)],
        active="p2",
    )
    got = _node(
        r"""
T.moveTab("p1", 0);
out({ after: st() });
""",
        saved=saved,
    )
    tabs = got["after"]["tabs"]
    ids = [t["id"] for t in tabs]
    assert ids.count("p1") == 1 and "p2" not in ids, f"the first pinned tab of the route must be kept alone: {tabs}"
    assert [t["url"] for t in tabs].count("/sessions/r") == 1, f"one tab of the route after load: {tabs}"


# ---- D6: load drops duplicates, keeping the first pinned tab of each route


@needs_node
def test_d6_load_keeps_pinned_tab_drops_duplicate_and_moves_active_to_it():
    """D6: saved [P (pinned, /sessions/r), X (/sessions/r, active), Q (/sessions/q)] loads as [P, Q] with P active;
    the order of the kept tabs is unchanged."""
    saved = _saved(
        [_tab("p1", "/sessions/r", True), _tab("x1", "/sessions/r", False), _tab("q1", "/sessions/q", False)],
        active="x1",
    )
    saved["flotilla.active-tab"] = "x1"
    got = _node(
        r"""
T.moveTab("p1", 0);
out({ after: st() });
""",
        saved=saved,
        start="/sessions/r",
    )
    state = got["after"]
    assert [t["id"] for t in state["tabs"]] == ["p1", "q1"], f"load must keep [P, Q] in order: {state['tabs']}"
    assert state["active"] == "p1", f"the kept pinned tab must be active: {state}"


@needs_node
def test_d6_load_without_a_pinned_tab_keeps_the_first_tab_of_each_route():
    """D6: with no pinned tab for a route, the first tab of that route is kept, and it becomes active when the active
    tab is dropped."""
    saved = _saved(
        [_tab("a1", "/sessions/a", False), _tab("a2", "/sessions/a", False), _tab("r1", "/sessions/r", False)],
        active="a2",
    )
    got = _node(
        r"""
T.moveTab("a1", 0);
out({ after: st() });
""",
        saved=saved,
        start="/",
    )
    state = got["after"]
    assert [t["id"] for t in state["tabs"]] == ["a1", "r1"], f"load must keep the first tab of /sessions/a: {state['tabs']}"
    assert state["active"] == "a1", f"the kept tab of the dropped active route must be active: {state}"


# ---- D7: a fresh open of the Sessions page adds no tab (the '+' button opens the quick switcher, not tested here)


@needs_node
def test_d7_fresh_open_of_the_sessions_page_adds_no_tab():
    """D7 of specs/tab-dupes.md, as N6 of specs/nav-not-tabs.md: openUrl('/sessions', { fresh: true }) is a page, so it
    adds no tab and shows the Sessions page; the open tab stays unhighlighted."""
    got = _node(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/sessions", { fresh: true });
out({
  tabs: st().tabs.map((t) => t.url),
  address: b.location.pathname,
  active: b.store.get("flotilla.active-tab") ?? null,
  ids: st().tabs.map((t) => t.id),
});
"""
    )
    assert got["tabs"] == ["/sessions/a"], f"a page must not add a tab: {got['tabs']}"
    assert got["address"] == "/sessions", f"the Sessions page must show: {got}"
    assert got["active"] not in got["ids"], f"no tab may be highlighted on a page: {got}"


# ---- D9: Forward to a tab address after Back to the page: one tab for the route, shown, unpinned


@needs_node
def test_d9_forward_to_a_tab_address_keeps_one_tab_per_route():
    """D9 of specs/tab-dupes.md, as N8 of specs/nav-not-tabs.md: openUrl('/sessions/a') opens A; Back to /sessions shows
    the page; Forward to /sessions/a leaves exactly one tab for that route, shown, unpinned, and no page address is in the
    closed list."""
    got = _node(
        r"""
T.openUrl("/sessions/a");
b.popstate("/sessions");
b.popstate("/sessions/a");
out({
  after: st(),
  address: b.location.pathname,
  active: b.store.get("flotilla.active-tab") ?? null,
});
"""
    )
    state = got["after"]
    a_tabs = [t for t in state["tabs"] if t["url"] == "/sessions/a"]
    assert len(a_tabs) == 1, f"one tab must hold /sessions/a: {state['tabs']}"
    assert a_tabs[0]["pinned"] is False, f"the tab must be unpinned: {a_tabs[0]}"
    assert got["active"] == a_tabs[0]["id"], f"the tab must be shown: {got}"
    assert got["address"] == "/sessions/a", f"the address must be /sessions/a: {got}"
    assert "/sessions" not in [t["url"] for t in state["closed"]], f"a page must not be in the closed list: {state['closed']}"


# ---- D10: popstate to the same route as the pinned active tab updates that tab's address


@needs_node
def test_d10_popstate_to_same_route_updates_the_pinned_active_tab_address():
    """D10 of specs/tab-dupes.md, as N3 of specs/nav-not-tabs.md: a pinned tab at /sessions/p is active; popstate to
    /sessions/p?q=1 (same route) keeps one tab, the pinned one, now at that address, and it stays active."""
    got = _node(
        r"""
T.openUrl("/sessions/p");
const pinId = st().tabs[0].id;
T.setPinned(pinId, true);
const before = st();
b.popstate("/sessions/p?q=1");
out({ pinId, before, after: st() });
"""
    )
    before = got["before"]
    assert before["active"] == got["pinId"], f"setup: the pinned tab must be active: {before}"
    state = got["after"]
    tabs = state["tabs"]
    assert len(tabs) == 1, f"no tab may be added or closed: {tabs}"
    assert tabs[0]["id"] == got["pinId"] and tabs[0]["pinned"] is True, f"the pinned tab must stay pinned: {tabs}"
    assert tabs[0]["url"] == "/sessions/p?q=1", f"the pinned tab's address must become /sessions/p?q=1: {tabs}"
    assert state["active"] == tabs[0]["id"], f"the pinned tab must stay active: {state}"


# ---- D8: property over random step sequences


OPEN_URLS = ["/sessions", "/sessions?q=1", "/sessions/a", "/sessions/b", "/overview", "/grid?s=a,b"]
# any address a popstate may land on: the open addresses, the same routes with other queries or sub-paths, other pages,
# and generated addresses of the page and session shapes
ADDRESS = st.one_of(
    st.sampled_from(OPEN_URLS + ["/", "/sessions/a?tab=usage", "/sessions?q=2"]),
    st.from_regex(r"/(sessions|overview)(/[a-c])?(\?q=[0-9])?", fullmatch=True),
)
INDEX = st.integers(min_value=0, max_value=30)  # a tab's place in the strip now, taken modulo the strip's length
STEP = st.one_of(
    st.fixed_dictionaries({"op": st.just("open"), "url": st.sampled_from(OPEN_URLS), "background": st.booleans()}),
    st.fixed_dictionaries({"op": st.just("activate"), "index": INDEX}),
    st.fixed_dictionaries({"op": st.just("close"), "index": INDEX}),
    st.fixed_dictionaries({"op": st.just("pop"), "url": ADDRESS}),
)

SEQUENCE_BODY = r"""
const state = () => {
  const s = st();
  // the stored active-tab is a tab id, or the page slot's address (starting with "/"): only a tab id is a highlighted tab
  const stored = b.store.get("flotilla.active-tab") ?? null;
  return {
    active: s.tabs.some((t) => t.id === stored) ? stored : null,
    address: b.location.pathname + b.location.search,
    tabs: s.tabs.map((t) => ({ id: t.id, url: t.url, pinned: t.pinned, key: T.routeKey(t.url) })),
    closed: s.closed.map((t) => t.url),
  };
};
const trace = { start: state(), steps: [] };
for (const [n, step] of ARGS.steps.entries()) {
  const before = state();
  const at = (i) => before.tabs[i % before.tabs.length].id;
  // with no tab in the strip there is nothing to activate or close
  if (before.tabs.length === 0 && (step.op === "activate" || step.op === "close")) continue;
  try {
    if (step.op === "open") {
      if (step.background) T.openUrl(step.url, { background: true });
      else T.openUrl(step.url);
    } else if (step.op === "activate") T.activate(at(step.index));
    else if (step.op === "close") T.closeTab(at(step.index));
    else b.popstate(step.url);
  } catch (e) {
    trace.error = { step: n, message: String(e) };
    break;
  }
  trace.steps.push({ step, state: state() });
}
out(trace);
"""

def _is_page_path(path: str) -> bool:
    """N1, N2 of specs/nav-not-tabs.md: a session (and anything under /sessions/), a workspace and a grid are tabs;
    every other address is a page."""
    return not (path.startswith("/sessions/") or path.startswith("/workspaces/") or path == "/grid")


def _check_invariants(trace: dict) -> None:
    """After every step: no two tabs share a routeKey, the highlighted tab (if any) is in the strip, a page address is
    shown with no tab highlighted, a tab address is shown with a tab highlighted, no page is in the closed list, and
    every pinned tab is still there. After every popstate step: every pinned tab keeps its routeKey."""
    assert "error" not in trace, f"a step threw: {trace.get('error')}"
    prev = trace["start"]
    for entry in [{"step": "start", "state": trace["start"]}, *trace["steps"]]:
        state = entry["state"]
        ids = [t["id"] for t in state["tabs"]]
        keys = [t["key"] for t in state["tabs"]]
        where = f"after step {entry['step']}: {json.dumps(state)}"
        assert len(set(ids)) == len(ids), f"tab ids repeat {where}"
        assert state["active"] is None or state["active"] in ids, f"the highlighted tab is not in the strip {where}"
        assert len(set(keys)) == len(keys), f"two tabs share a routeKey {where}"
        path = state["address"].split("?", 1)[0]
        if _is_page_path(path):
            assert state["active"] is None, f"a page is shown and a tab is highlighted {where}"
        else:
            assert state["active"] is not None, f"a tab address is shown with no tab highlighted {where}"
        assert not any(_is_page_path(u.split("?", 1)[0]) for u in state["closed"]), f"a page is in the closed list {where}"
        pinned_before = {t["id"] for t in prev["tabs"] if t["pinned"]}
        pinned_now = {t["id"] for t in state["tabs"] if t["pinned"]}
        assert pinned_before <= pinned_now, f"a pinned tab went missing {where}"
        if isinstance(entry["step"], dict) and entry["step"]["op"] == "pop":
            key_now = {t["id"]: t["key"] for t in state["tabs"]}
            for t in prev["tabs"]:
                if t["pinned"]:
                    assert key_now[t["id"]] == t["key"], f"a pinned tab changed route on popstate {where}"
        prev = state


@needs_node
@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(steps=st.lists(STEP, min_size=1, max_size=20))
def test_d8_random_sequences_keep_one_tab_per_route_and_pages_out_of_the_strip(steps):
    """D8: over random openUrl (plain and background), activate, closeTab and popstate steps (never '+'): after every
    step no two tabs share a routeKey, a page address is shown with no tab highlighted, a tab address with one, and every
    pinned tab is still there (as N3 and N8 of specs/nav-not-tabs.md)."""
    trace = _node(SEQUENCE_BODY, steps=steps)
    _check_invariants(trace)


@needs_node
def test_existing_tab_url_update_preserves_departing_scroll():
    """An updated destination URL restores its own scroll or resets for a new inner view."""
    got = _node(
        r"""
T.openUrl("/sessions/a");
b.win.scrollY = 120;
T.openUrl("/sessions/b/specs", { fresh: true });
b.win.scrollY = 280;
T.openUrl("/sessions/a");
const a = b.win.scrollY;
b.win.scrollY = 150;
T.openUrl("/sessions/b/specs?q=notes");
const bQuery = b.win.scrollY;
T.openUrl("/sessions/b/overview");
const bInner = b.win.scrollY;
T.openUrl("/sessions/a");
out({ a, bQuery, bInner, restored: b.win.scrollY });
"""
    )
    assert got == {"a": 120, "bQuery": 280, "bInner": 0, "restored": 150}
