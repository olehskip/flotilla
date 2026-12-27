"""Public install and browser contracts for the local board UI."""

import json
import subprocess
from urllib.parse import urlparse

import pytest
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


def test_public_frontend_dependencies():
    """D1. Require public tarballs and no private registry or token configuration."""
    manifest = (FRONTEND / "package.json").read_text()
    lock = (FRONTEND / "package-lock.json").read_text()
    npmrc = FRONTEND / ".npmrc"
    config = npmrc.read_text() if npmrc.exists() else ""
    for source, contents in [
        ("package.json", manifest),
        ("package-lock.json", lock),
        (".npmrc", config),
    ]:
        if (
            ("@example-private/") in contents
            or ("git.example.invalid") in contents
            or "NPM_TOKEN" in contents
        ):
            pytest.fail(
                f"{source} still references a private package, registry or token"
            )
    for line in config.splitlines():
        key, _, value = line.partition("=")
        if key.strip().endswith("registry"):
            assert value.strip().rstrip("/") == "https://registry.npmjs.org"
    for package, meta in json.loads(lock)["packages"].items():
        if "resolved" in meta:
            url = urlparse(meta["resolved"])
            assert (url.scheme, url.netloc) == ("https", "registry.npmjs.org"), package


@pytest.fixture(scope="module")
def browser_results(tmp_path_factory):
    """Bundle the real hooks once and run each scenario in a fresh Chromium page."""
    proc = subprocess.run(
        ["node", "e2e/board-ui.mjs", str(tmp_path_factory.mktemp("board-ui"))],
        cwd=FRONTEND,
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize(
    "case",
    [
        "resource",
        "poll",
        "ownership",
        "refresh",
        "status",
        "snapshot",
        "clock",
        "retry",
        "actions",
        "refreshDeadline",
        "confirm",
        "background",
        "query",
        "popups",
    ],
)
def test_board_ui(browser_results, case):
    """D4–D11, D13–D14. Exercise the local UI with real React and browser events."""
    assert browser_results[case] == "ok", browser_results[case]
