"""Session header back destinations in the component and the phone board."""

import subprocess

import pytest
from test_chat_quotes_mentions import _run_react, needs_node
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

SESSION_PAGE = r"""
const source = path.join(FRONTEND, "src");
const component = path.join(source, "entities", "sessions");
const env = makeReactEnv({
    moduleOverrides: {
        [path.join(source, "app", "tabs.ts")]: {
            sessionsListUrl: () => "/sessions?q=remembered",
            usePageActive: () => true,
            useTab: () => ({ from: ARGS.origin }),
        },
        [path.join(source, "ui", "useNarrow.ts")]: { useNarrow: () => ARGS.narrow },
        [path.join(component, "board.tsx")]: { useBoard: () => ({ workspaces: { data: ARGS.workspaces } }) },
        [path.join(component, "ChatTab.tsx")]: { CHAT_POLL_MS: 2000 },
        [path.join(component, "SessionView.tsx")]: { SessionView: ({ headerStart }) => headerStart },
    },
});
env.antdStub.Typography.Link = (props) => env.ReactStub.createElement("a", props);
const page = env.loadModule(path.join(component, "SessionPage.tsx"));
"""


def targets(origins, routes, *, workspace=True):
    """Call the route helper with the endpoint, origin and fixture workspaces."""
    return _run_react(
        SESSION_PAGE
        + """
console.log(JSON.stringify(ARGS.routes.map((route, i) =>
    page.sessionBackTarget?.(ARGS.workspaces, ARGS.origins[i], { name: "B", ...route }) ?? null
)));
""",
        {
            "origins": origins,
            "routes": routes,
            "workspaces": [{"id": "team", "name": "Team planning"}] if workspace else [],
        },
    )


@needs_node
def test_child_back_steps_precede_parent_and_origin():
    """D1: Go up from child subagent to Agents, Chat and parent Chat."""
    routes = [
        {"childTab": "agents", "childAgent": "helper"},
        {"childTab": "agents"},
        {"childTab": "specs"},
        {"childTab": "git"},
        {"childTab": "chat"},
        {},
    ]
    got = targets(
        ["/sessions/A"] * len(routes),
        [{"tab": "agents", "agent": "parent-helper", "child": "worker", **route} for route in routes],
    )
    assert got == [
        {"to": "/sessions/B/agents/worker/agents", "label": "Agents"},
        *[{"to": "/sessions/B/agents/worker", "label": "Chat"}] * 3,
        *[{"to": "/sessions/B", "label": "B"}] * 2,
    ]


@needs_node
def test_parent_subagent_and_every_inner_tab_step_back():
    """D2: Go from a subagent to Agents and from each inner tab to parent Chat."""
    inner = ["agents", "specs", "git", "overview", "usage", "messages", "memory", "notes", "questions"]
    routes = [{"tab": "agents", "agent": "helper"}, *[{"tab": tab} for tab in inner]]
    got = targets(["/workspaces/team?cols=2"] * len(routes), routes)
    assert got == [
        {"to": "/sessions/B/agents", "label": "Agents"},
        *[{"to": "/sessions/B", "label": "Chat"}] * len(inner),
    ]


@needs_node
def test_chat_uses_remembered_list_for_missing_or_session_origins():
    """D3: Parent Chat never returns to a session origin."""
    origins = [
        None, "/sessions/A", "/sessions/B",
        "/sessions/B/specs?path=docs%2Freport.md",
        "/sessions/A/agents/worker/agents/helper",
    ]
    assert targets(origins, [{"tab": "chat"}] * len(origins)) == [
        {"to": "/sessions?q=remembered", "label": "Sessions"}
    ] * len(origins)


@needs_node
def test_chat_preserves_each_non_session_origin_and_query():
    """D4: Parent Chat preserves the remembered non-session page and label."""
    expected = [
        {"to": "/sessions?q=explicit", "label": "Sessions"},
        {"to": "/workspaces/team?cols=2", "label": "Team planning"},
        {"to": "/messages?after=10", "label": "Messages"},
        {"to": "/cards", "label": "Cards"},
        {"to": "/graph", "label": "Graph"},
        {"to": "/stats", "label": "Stats"},
    ]
    assert targets([item["to"] for item in expected], [{"tab": "chat"}] * len(expected)) == expected
    assert targets(["/workspaces/team?cols=2"], [{"tab": "chat"}], workspace=False) == [
        {"to": "/workspaces/team?cols=2", "label": "Workspace"}
    ]


@needs_node
@pytest.mark.parametrize("narrow, visible", [(True, "←"), (False, "← Chat")])
def test_header_back_link_names_target_in_both_layouts(narrow, visible):
    """D5: Specs exposes one header link with a title and an accessible name."""
    got = _run_react(
        SESSION_PAGE
        + """
const tree = env.renderTree(env.ReactStub.createElement(page.SessionPage, {
    name: "B", tab: "specs", agent: null, openSections: () => {},
}));
const links = env.findAll(tree, node => node.tag === "a" && node.props.className === "flotilla-back");
console.log(JSON.stringify(links.map(node => ({
    href: node.props.href,
    title: node.props.title,
    aria: node.props["aria-label"],
    visible: env.textOf(node),
}))));
""",
        {"origin": "/sessions/A", "narrow": narrow, "workspaces": []},
    )
    assert got == [{
        "href": "/sessions/B",
        "title": "Back to Chat",
        "aria": "Back to Chat",
        "visible": visible,
    }]


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_phone_back_from_a_session_file_returns_to_chat_then_list(vite_cache):
    """D6: Tap into B from A, open B's Specs file and back out through B's Chat."""
    result = subprocess.run(
        ["node", "e2e/session-back-hierarchy.mjs", str(vite_cache)],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@needs_node
def test_grid_origin_helper_keeps_existing_destinations():
    """D7: Grid's origin-based helper still preserves a session or workspace."""
    got = _run_react(
        SESSION_PAGE
        + """
console.log(JSON.stringify(ARGS.origins.map(from => page.backTarget(ARGS.workspaces, from))));
""",
        {
            "origins": ["/sessions/A", "/workspaces/team?cols=2"],
            "workspaces": [{"id": "team", "name": "Team planning"}],
        },
    )
    assert got == [
        {"to": "/sessions/A", "label": "A"},
        {"to": "/workspaces/team?cols=2", "label": "Team planning"},
    ]


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("scenario", ["child-flow", "child-chat"])
def test_phone_back_routes_from_child_session(vite_cache, scenario):
    """D1: Follow the routed child hierarchy and verify direct canonical child Chat."""
    result = subprocess.run(
        ["node", "e2e/session-back-hierarchy.mjs", str(vite_cache), scenario],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
