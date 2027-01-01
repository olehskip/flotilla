"""Tests for specs/nav-not-tabs.md (N1-N12): the top navigation's pages are shown without a tab.

isTabRoute (the helper the spec suggests; loaded from frontend/src/app/tabRoutes.ts, where routeKey lives) decides
which addresses are tabs. The tab store (frontend/src/app/tabs.ts) runs through node with the fake browser of
tests/test_tab_dupes.py. A page shows as the browser address with no tab highlighted: the highlighted tab is the id
stored under flotilla.active-tab. The spec does not name how the page slot is held in the state, so these tests read
the page through the address and through the absence of a highlighted tab.
Not tested here: N5 (Ctrl click on nav items, a DOM link), N6 ('+' opens the quick switcher, a DOM item), N9 (the stored
format of the page slot is not in the spec), N11 (phones), N12's back links (DOM), N13 (docs), and the server's
acceptance of the state (N10), which tests/test_shared_state.py covers for the shape.
"""

import json
import shutil

import pytest
from conftest import REPO
from node_runner import run_node_eval
from test_tab_dupes import PRELUDE

FRONTEND = REPO / "frontend"
TABS_TS = FRONTEND / "src" / "app" / "tabs.ts"
TAB_ROUTES_TS = FRONTEND / "src" / "app" / "tabRoutes.ts"
UI_STATE_TS = FRONTEND / "src" / "app" / "uiState.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

ACTIVE_KEY = "flotilla.active-tab"

# N1: a session page and its inner tabs, a subagent, a workspace page and a grid are tabs
TAB_URLS = ["/sessions/a", "/sessions/a?tab=usage", "/sessions/a/agents/x1", "/workspaces/w1", "/grid?s=a,b"]
# N2: the top navigation's pages (the Sessions list, the Workspaces list, Overview, ...) and any other address
PAGE_URLS = [
    "/",
    "/sessions",
    "/sessions?q=1",
    "/workspaces",
    "/overview",
    "/runs",
    "/processes",
    "/files",
    "/messages",
    "/graph",
    "/stats",
    "/harness",
    "/usage",
    "/settings",
]

# A fake browser with the tab store loaded. `view()` is the strip, the highlighted tab (by flotilla.active-tab), the
# closed list (addresses only) and the browser address; a page shows when no tab is highlighted.
HEAD = r"""
const b = makeBrowser(ARGS.start || "/sessions");
for (const [k, v] of Object.entries(ARGS.saved || {})) b.store.set(k, v);
const { T, U } = loadTabs(b, ARGS.file, ARGS.uiStateFile);
U.applyRemoteUiState(ARGS.remote || {}, undefined, ARGS.remoteRevs || {});
const view = () => {
  const shared = U.getSharedValue("session_tabs") || { tabs: [], closed: [] };
  const key = b.store.get("flotilla.active-tab") ?? null;
  const active = shared.tabs.find((t) => t.id === key) || null;
  return {
    tabs: shared.tabs.map((t) => ({ id: t.id, url: t.url, pinned: t.pinned })),
    closed: shared.closed.map((t) => t.url),
    active: active ? { id: active.id, url: active.url } : null,
    address: b.location.pathname + b.location.search,
  };
};
const out = (x) => console.log(JSON.stringify(x));
"""

ROUTE_HEAD = r"""
const out = (x) => console.log(JSON.stringify(x));
const b = makeBrowser("/");
const { T } = loadTabs(b, ARGS.file, ARGS.file);
out(typeof T.isTabRoute === "function" ? ARGS.urls.map((u) => [u, T.isTabRoute(u)]) : { missing: "isTabRoute" });
"""


def _run(body: str, **args):
    """Run `body` against tabs.ts with the fake browser (starting at ARGS.start); return the last JSON line."""
    assert TABS_TS.is_file(), f"{TABS_TS} does not exist: the module under test is missing"
    assert UI_STATE_TS.is_file(), f"{UI_STATE_TS} does not exist: uiState module is missing"
    args = {"file": str(TABS_TS), "uiStateFile": str(UI_STATE_TS), **args}
    script = "const ARGS = " + json.dumps(args) + ";\n" + PRELUDE + HEAD + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _is_tab_route(urls: list[str]) -> list[tuple[str, bool]]:
    """isTabRoute for each address, from frontend/src/app/tabRoutes.ts."""
    assert TAB_ROUTES_TS.is_file(), f"{TAB_ROUTES_TS} does not exist: the module under test is missing"
    args = {"file": str(TAB_ROUTES_TS), "urls": urls}
    script = "const ARGS = " + json.dumps(args) + ";\n" + PRELUDE + ROUTE_HEAD
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert not isinstance(got, dict), "isTabRoute is not exported from frontend/src/app/tabRoutes.ts (the helper the spec names)"
    return [(u, bool(v)) for u, v in got]


def _server_tab(tab_id: str, url: str, pinned: bool, from_: str | None = None) -> dict:
    """A tab in the shape the server keeps under the shared `tabs` key (no used, no scroll)."""
    return {"id": tab_id, "url": url, "pinned": pinned, "from": from_}


# ---- N1, N2: which addresses are tabs


@needs_node
def test_n1_session_subagent_workspace_and_grid_addresses_are_tabs():
    """N1: a session page and its inner tabs, a subagent page, a workspace page and a grid are tabs: isTabRoute is true."""
    got = _is_tab_route(TAB_URLS)
    wrong = [u for u, is_tab in got if not is_tab]
    assert wrong == [], f"these must be tabs (isTabRoute true): {wrong}"


@needs_node
def test_n2_top_navigation_pages_and_other_addresses_are_not_tabs():
    """N2: the Sessions list, the Workspaces list, Overview, Runs, Processes, Files, Messages, Graph, Stats, Harness,
    Usage and Settings are pages: isTabRoute is false for them."""
    got = _is_tab_route(PAGE_URLS)
    wrong = [u for u, is_tab in got if is_tab]
    assert wrong == [], f"these must be pages (isTabRoute false): {wrong}"


# ---- N3: a page shows in the page slot and no tab is highlighted


@needs_node
def test_n3_opening_a_page_shows_it_with_no_tab():
    """N3: openUrl('/overview') from an empty strip adds no tab, shows the page address, and highlights no tab."""
    got = _run(
        r"""
T.openUrl("/overview");
out(view());
""",
        start="/sessions",
    )
    assert got["tabs"] == [], f"a page must not add a tab: {got['tabs']}"
    assert got["active"] is None, f"no tab may be highlighted on a page: {got}"
    assert got["address"] == "/overview", f"the page must show: {got}"


@needs_node
def test_n3_a_page_leaves_open_tabs_in_the_strip_and_highlights_none():
    """N3: with tab A open, openUrl('/overview') shows the page, A stays in the strip, and no tab is highlighted."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
const before = view();
T.openUrl("/overview");
out({ before, after: view() });
""",
    )
    assert [t["url"] for t in got["before"]["tabs"]] == ["/sessions/a"]
    assert got["after"]["tabs"] == got["before"]["tabs"], f"the open tab must stay in the strip: {got['after']}"
    assert got["after"]["active"] is None, f"no tab may be highlighted on a page: {got['after']}"
    assert got["after"]["address"] == "/overview", f"the page must show: {got['after']}"


# ---- N4: opening a tab address from the page slot adds or shows a tab


@needs_node
def test_n4_session_opened_from_a_page_adds_and_shows_a_tab():
    """N4: openUrl('/sessions/a') from the page slot adds one tab at /sessions/a and shows it."""
    got = _run(
        r"""
T.openUrl("/overview");
T.openUrl("/sessions/a");
out(view());
""",
        start="/sessions",
    )
    assert [t["url"] for t in got["tabs"]] == ["/sessions/a"], f"one tab must be added: {got['tabs']}"
    assert got["active"] is not None and got["active"]["url"] == "/sessions/a", f"the new tab must be shown: {got}"
    assert got["address"] == "/sessions/a", f"the address must be the tab's: {got}"


@needs_node
def test_n4_existing_tab_of_the_route_is_shown_without_a_duplicate():
    """N4: with tab A at /sessions/a, a page is shown, then openUrl('/sessions/a') shows A again; no second tab for the route."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
const first = view().tabs[0].id;
T.openUrl("/overview");
T.openUrl("/sessions/a");
out({ first, after: view() });
""",
    )
    tabs = got["after"]["tabs"]
    assert len(tabs) == 1, f"no second tab for /sessions/a: {tabs}"
    assert tabs[0]["id"] == got["first"], f"the existing tab must be the one shown: {tabs}"
    assert got["after"]["active"] == {"id": got["first"], "url": "/sessions/a"}, f"A must be shown: {got['after']}"


@needs_node
def test_n4_new_tab_from_the_page_slot_goes_at_the_end_of_the_strip():
    """N4: with tabs A and B and the page slot shown, a new tab C from the page slot goes at the end: [A, B, C]."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/overview");
T.openUrl("/sessions/b");
T.openUrl("/overview");
T.openUrl("/sessions/c");
out(view());
""",
    )
    assert [t["url"] for t in got["tabs"]] == ["/sessions/a", "/sessions/b", "/sessions/c"], f"C must be last: {got['tabs']}"
    assert got["active"]["url"] == "/sessions/c", f"C must be shown: {got}"


@needs_node
def test_n4_background_open_from_the_page_adds_a_tab_and_keeps_the_page():
    """N4: a background open (Ctrl or middle click) of /sessions/a from the page slot adds the tab in the background: the
    page stays shown and no tab is highlighted."""
    got = _run(
        r"""
T.openUrl("/overview");
T.openUrl("/sessions/a", { background: true });
out(view());
""",
        start="/sessions",
    )
    assert [t["url"] for t in got["tabs"]] == ["/sessions/a"], f"the tab must be added: {got['tabs']}"
    assert got["active"] is None, f"the page must stay shown: {got}"
    assert got["address"] == "/overview", f"the page must stay shown: {got}"


# ---- N7: closing tabs


@needs_node
def test_n7_closing_the_last_tab_shows_the_last_page():
    """N7: with the page /overview opened before tab A, closing A shows the page slot with /overview."""
    got = _run(
        r"""
T.openUrl("/overview");
T.openUrl("/sessions/a");
T.closeTab(view().tabs[0].id);
out(view());
""",
        start="/sessions",
    )
    assert got["tabs"] == [], f"the strip must be empty: {got['tabs']}"
    assert got["active"] is None, f"no tab may be highlighted: {got}"
    assert got["address"] == "/overview", f"the last page must show: {got}"


@needs_node
def test_n7_closing_the_last_tab_with_no_page_opened_shows_the_sessions_list():
    """N7: with no page opened after the start (the Sessions list), closing the last tab shows the Sessions list."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.closeTab(view().tabs[0].id);
out(view());
""",
        start="/sessions",
    )
    assert got["tabs"] == [], f"the strip must be empty: {got['tabs']}"
    assert got["address"] == "/sessions", f"the Sessions list must show: {got}"


@needs_node
def test_n7_closing_the_active_tab_shows_a_neighbouring_tab():
    """N7: with tabs A, B, C and B shown, closing B shows a neighbour (A or C) and its address."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/overview");
T.openUrl("/sessions/b");
T.openUrl("/overview");
T.openUrl("/sessions/c");
const ids = view().tabs.map((t) => t.id);
T.activate(ids[1]);
T.closeTab(ids[1]);
out({ ids, after: view() });
""",
    )
    after = got["after"]
    assert [t["url"] for t in after["tabs"]] == ["/sessions/a", "/sessions/c"], f"B must be closed: {after['tabs']}"
    assert after["active"] is not None and after["active"]["url"] in ("/sessions/a", "/sessions/c"), (
        f"a neighbour must be shown: {after}"
    )
    assert after["address"] == after["active"]["url"], f"the neighbour's address must show: {after}"


@needs_node
def test_n7_reopen_closed_brings_back_a_closed_session_tab():
    """N7: after closing tab B from the strip, reopenClosed() adds /sessions/b back as a tab and shows it."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/overview");
T.openUrl("/sessions/b");
T.closeTab(view().tabs[1].id);
T.reopenClosed();
out(view());
""",
    )
    assert "/sessions/b" in [t["url"] for t in got["tabs"]], f"B must come back: {got['tabs']}"
    assert got["active"] is not None and got["active"]["url"] == "/sessions/b", f"B must be shown: {got}"


# ---- N8: Back and Forward between pages and tabs, in visit order


@needs_node
def test_n8_back_from_a_tab_to_a_page_shows_the_page_slot():
    """N8: after /overview then tab A, Back to /overview shows the page with no tab highlighted."""
    got = _run(
        r"""
T.openUrl("/overview");
T.openUrl("/sessions/a");
b.popstate("/overview");
out(view());
""",
        start="/sessions",
    )
    assert got["address"] == "/overview", f"Back must show the page: {got}"
    assert got["active"] is None, f"no tab may be highlighted on a page: {got}"


@needs_node
def test_n8_back_and_forward_between_a_page_and_a_tab_keep_one_tab_per_route():
    """N8: visit /sessions (page), open tab A, open /overview (page); Back to /sessions/a shows exactly one tab for that
    route, highlighted; Forward to /overview shows the page; Back again shows the same one tab."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/overview");
b.popstate("/sessions/a");
const backToTab = view();
b.popstate("/overview");
const forwardToPage = view();
b.popstate("/sessions/a");
out({ backToTab, forwardToPage, backAgain: view() });
""",
        start="/sessions",
    )
    back = got["backToTab"]
    a_tabs = [t for t in back["tabs"] if t["url"] == "/sessions/a"]
    assert len(a_tabs) == 1, f"one tab must hold /sessions/a after Back: {back['tabs']}"
    assert back["active"] == {"id": a_tabs[0]["id"], "url": "/sessions/a"}, f"Back must show that tab: {back}"
    assert back["address"] == "/sessions/a", f"Back must show the tab's address: {back}"

    fwd = got["forwardToPage"]
    assert fwd["active"] is None, f"Forward to the page must highlight no tab: {fwd}"
    assert fwd["address"] == "/overview", f"Forward must show the page: {fwd}"

    again = got["backAgain"]
    a_again = [t for t in again["tabs"] if t["url"] == "/sessions/a"]
    assert len(a_again) == 1, f"one tab must hold /sessions/a after the second Back: {again['tabs']}"
    assert again["active"] == {"id": a_again[0]["id"], "url": "/sessions/a"}, f"the tab must be shown again: {again}"


# ---- N6, N8: the closed list holds only tab addresses


@needs_node
def test_closed_list_holds_only_tab_addresses():
    """N6: with pages and tabs visited and tab B closed, the closed list holds B and only tab addresses; a page is never
    in it."""
    got = _run(
        r"""
T.openUrl("/sessions/a");
T.openUrl("/overview");
T.openUrl("/sessions/b");
T.closeTab(view().tabs.find((t) => t.url === "/sessions/b").id);
b.popstate("/overview");
b.popstate("/sessions/a");
b.popstate("/grid?s=a,b");
out(view());
""",
        start="/sessions",
    )
    closed = got["closed"]
    assert "/sessions/b" in closed, f"the closed tab must be in the list: {closed}"
    assert "/overview" not in closed and "/sessions" not in closed, f"a page must not be in the closed list: {closed}"
    tab_check = _is_tab_route(closed)
    assert all(is_tab for _, is_tab in tab_check), f"every closed address must be a tab address: {tab_check}"


# ---- N10: the old shared `tabs` key is copied once into session_tabs, without page addresses


@needs_node
def test_n10_copy_from_tabs_drops_page_addresses_from_tabs_and_closed_list():
    """N10: the server's old `tabs` key (no session_tabs yet) loads with its pinned Sessions page, Overview and graph
    pages dropped, from the tab list and the closed list; the session tab keeps its id, its pin and its place."""
    remote = {
        "tabs": {
            "tabs": [
                _server_tab("p1", "/sessions", True),
                _server_tab("o1", "/overview", False),
                _server_tab("a1", "/sessions/a", False),
            ],
            "closed": [_server_tab("g1", "/graph", False), _server_tab("c1", "/sessions/b", False)],
        }
    }
    got = _run(
        "out(view());",
        saved={ACTIVE_KEY: "a1"},
        remote=remote,
        remoteRevs={"tabs": 1},
        start="/sessions/a",
    )
    assert got["tabs"] == [{"id": "a1", "url": "/sessions/a", "pinned": False}], f"only the session tab may remain: {got['tabs']}"
    assert got["closed"] == ["/sessions/b"], f"only the tab address may remain in the closed list: {got['closed']}"
    assert got["active"] == {"id": "a1", "url": "/sessions/a"}, f"the session tab must stay active: {got['active']}"


@needs_node
def test_n10_active_page_address_shows_the_page_slot_after_copy():
    """N10: the old `tabs` key whose active tab was Overview: after the copy the Overview tab is dropped, the page slot
    shows its address, and the session tab stays in the strip."""
    remote = {
        "tabs": {
            "tabs": [_server_tab("a1", "/sessions/a", False), _server_tab("o1", "/overview", False)],
            "closed": [],
        }
    }
    got = _run(
        "out(view());",
        saved={ACTIVE_KEY: "o1"},
        remote=remote,
        remoteRevs={"tabs": 1},
        start="/overview",
    )
    assert [t["url"] for t in got["tabs"]] == ["/sessions/a"], f"Overview must be dropped from the strip: {got['tabs']}"
    assert got["active"] is None, f"no tab may be highlighted: {got}"
    assert got["address"] == "/overview", f"the page slot must show Overview's address: {got}"


# ---- N12: the Sessions list's address is the last Sessions page's address


@needs_node
def test_n12_sessions_list_url_is_the_last_sessions_page_address():
    """N12: after the Sessions page /sessions?q=x and then a tab /sessions/a, sessionsListUrl() is /sessions?q=x (the list
    keeps its filters in the query, kept by the page slot)."""
    got = _run(
        r"""
T.openUrl("/sessions?q=x");
T.openUrl("/sessions/a");
out({ list: T.sessionsListUrl() });
""",
    )
    assert got["list"] == "/sessions?q=x", f"the Sessions list must go to its last address: {got}"
