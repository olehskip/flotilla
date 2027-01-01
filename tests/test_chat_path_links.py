"""Browser and classifier coverage for Markdown file paths in chat."""

import json
import os
import subprocess

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright
from test_text_artifacts import boot


def test_chat_path_classifier():
    """D1–D4 and D7: Classify supported path forms and preserve reserved link destinations."""
    result = subprocess.run(
        ["node", "--test", "e2e/chat-path-classifier.mjs"],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("surface", ["phone", "desktop", "agents", "live"])
def test_chat_path_links_in_chromium(vite_cache, surface):
    """D4–D6: Open eligible file links and source lines from mobile and desktop chat."""
    result = subprocess.run(
        ["node", "e2e/chat-path-links.mjs", str(vite_cache), surface],
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("configured", [False, True])
def test_chat_path_roots_follow_artifact_configuration(flotilla, tmp_path, configured):
    """D7: Publish the classification roots through the authenticated board."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    if configured:
        roots = [tmp_path / "first", tmp_path / "second"]
        for root in roots:
            root.mkdir()
        boot(flotilla, checkout, FLOTILLA_ARTIFACT_ROOTS=os.pathsep.join(map(str, roots)))
    else:
        roots = [flotilla.user_home]
        boot(flotilla, checkout)

    assert flotilla.http("/api/board", auth=False)[0] == 401
    status, _, raw = flotilla.http("/api/board")
    assert status == 200
    assert set(json.loads(raw).get("artifact_roots", ())) == set(map(str, roots))
