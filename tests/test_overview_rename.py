"""Tests for specs/overview-rename.md D1-D3: Overview route/tab rename, /starred redirect, and GET /api/starred + docs contract."""

import re
from pathlib import Path

from tests.test_starred import AUTH, REQUIRED_CARD_KEYS, add_session, cards_by_name, make_starred_app, utc_today_t0

REPO = Path(__file__).resolve().parent.parent


def _read_text(rel_path: str) -> str:
    return (REPO / rel_path).read_text(encoding="utf-8")


def _overview_page_source() -> str:
    """Read OverviewPage.tsx or StarredPage.tsx (whichever implements the Overview page)."""
    for candidate in (
        "frontend/src/entities/starred/OverviewPage.tsx",
        "frontend/src/entities/overview/OverviewPage.tsx",
        "frontend/src/entities/starred/StarredPage.tsx",
    ):
        path = REPO / candidate
        if path.exists():
            return path.read_text(encoding="utf-8")
    raise AssertionError("No OverviewPage.tsx or StarredPage.tsx found in frontend/src/entities/")


def test_d1_shell_view_switch_and_route_map_use_overview():
    """D1: map Overview to its page without a separate Starred page."""
    shell_src = _read_text("frontend/src/app/Shell.tsx")
    assert re.search(r"\boverview:\s*[^\n]*\b(?:OverviewPage|StarredPage)\b", shell_src)
    assert not re.search(r"^\s*starred\s*:", shell_src, re.MULTILINE)


def test_d1_tab_strip_page_heading_and_title_display_overview():
    """D1: title.ts does not reference Starred, and the Overview page heading renders <h1>Overview</h1>. The tab strip lists no pages (N2 of specs/nav-not-tabs.md), so it shows no star for Overview."""
    title_src = _read_text("frontend/src/app/title.ts")

    assert "Starred" not in title_src, "title.ts must not reference 'Starred'"

    page_src = _overview_page_source()
    assert re.search(r"<h1[^>]*>\s*Overview\s*</h1>", page_src), (
        "Overview page heading must render <h1>Overview</h1>"
    )
    assert not re.search(r"<h1[^>]*>\s*Starred\s*</h1>", page_src), (
        "Overview page heading must no longer render <h1>Starred</h1>"
    )


# ---- D2: Direct /starred visit or saved /starred tab redirects/resolves to /overview preserving query + hash with replace


def test_d2_starred_redirect_and_saved_tab_migration_preserve_query_and_hash_with_replace():
    """D2: /starred routes and saved /starred tabs resolve/redirect to /overview, preserving query string and hash and using replace semantics."""
    tabs_src = _read_text("frontend/src/app/tabs.ts")
    tab_routes_src = _read_text("frontend/src/app/tabRoutes.ts")
    shell_src = _read_text("frontend/src/app/Shell.tsx")
    router_src = _read_text("frontend/src/app/router.tsx")
    combined_src = "\n".join((tabs_src, tab_routes_src, shell_src, router_src))

    # 1. Must explicitly translate /starred to /overview in routing / tab store
    assert re.search(
        r"['\"]/starred['\"]|\\/starred|view\s*===\s*['\"]starred['\"]|startsWith\(\s*['\"]/starred",
        combined_src,
    ), "Frontend router/tab store must handle legacy '/starred' URLs and saved tabs"
    assert "/overview" in combined_src, "Frontend router/tab store must rewrite '/starred' to '/overview'"

    # 2. Saved tabs loaded from localStorage in tabs.ts / tabRoutes.ts must normalize /starred (or routeKey/load/here must normalize it)
    assert re.search(
        r"starred|/overview",
        tabs_src + "\n" + tab_routes_src,
    ), "tabs.ts / tabRoutes.ts must normalize saved '/starred' tab URLs (and/or initial URL / popstate) to '/overview'"

    # 3. Query string and hash preservation: check that normalization preserves search/query and hash (or suffix after /starred)
    preserves_query_and_hash = (
        "window.location.hash" in combined_src
        or ".hash" in combined_src
        or re.search(r"slice\(\s*(['\"]/starred['\"]\.length|8)\s*\)", combined_src) is not None
        or re.search(r"replace\(\s*/?\^?\\/starred", combined_src) is not None
    )
    assert preserves_query_and_hash, (
        "Redirecting/normalizing '/starred?x=1#y' to '/overview?x=1#y' must preserve both query string and hash"
    )

    # 4. Must use replace semantics (replaceState / replaceActive / replace: true) so browser Back is not trapped
    uses_replace = (
        "replaceState" in combined_src
        or "replaceActive" in combined_src
        or re.search(r"replace\s*:\s*true", combined_src) is not None
    )
    assert uses_replace, "Redirect from /starred to /overview must use replace semantics so Back is not trapped"


# ---- D3: Backend GET /api/starred compatibility and documentation updates


def test_d3_get_api_starred_returns_200_with_required_contract(tmp_path, monkeypatch):
    """D3: GET /api/starred continues to return 200 with summary, cards, and feed (and optional generated_at)."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    add_session(server, tmp_path, "w_overview", running=True, busy=True, ts=today)

    unauth = client.get("/api/starred")
    assert unauth.status_code == 401

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert {"summary", "cards", "feed"} <= set(body)
    assert set(body) <= {"summary", "cards", "feed", "generated_at", "order", "settings"}
    assert body["summary"]["working"] == 1
    cards = cards_by_name(body)
    assert "w_overview" in cards
    assert REQUIRED_CARD_KEYS <= set(cards["w_overview"])
    assert isinstance(body["feed"], list)


def test_d3_docs_reference_overview_cleanly_and_keep_api_starred():
    """D3: docs/api.md keeps GET /starred and describes the Overview tab; docs/behaviour.md, docs/roadmap.md, and frontend/docs/panel-ui.md reference Overview and /overview."""
    api_doc = _read_text("docs/api.md")
    behaviour_doc = _read_text("docs/behaviour.md")
    design_doc = _read_text("docs/design.md")
    roadmap_doc = _read_text("docs/roadmap.md")
    panel_doc = _read_text("frontend/docs/panel-ui.md")

    # docs/api.md keeps GET /starred route and references Overview
    assert "`GET /starred`" in api_doc
    starred_line = next((line for line in api_doc.splitlines() if "`GET /starred`" in line), "")
    assert "overview" in starred_line.lower(), "docs/api.md GET /starred row must reference the Overview tab/page"
    assert "Starred overview" not in starred_line, "docs/api.md GET /starred row must replace 'Starred overview' with 'Overview'"

    # frontend/docs/panel-ui.md lists /overview in Routes and no longer calls the route "/starred overview"
    assert "`/overview`" in panel_doc, "frontend/docs/panel-ui.md must document the `/overview` route"
    assert "the `/starred` overview" not in panel_doc, (
        "frontend/docs/panel-ui.md must update 'the `/starred` overview' to `/overview`"
    )

    # docs/behaviour.md and docs/roadmap.md must not refer to the top-level page as "Starred card"
    assert "Starred card" not in roadmap_doc, "docs/roadmap.md must replace 'Starred card' with 'Overview card'"
    assert "Starred" not in re.sub(r"\bStarred [Ff]iles\b", "", behaviour_doc), (
        "docs/behaviour.md must not refer to the page as Starred"
    )
    assert "Starred" not in design_doc, "docs/design.md must not refer to the page as Starred"
