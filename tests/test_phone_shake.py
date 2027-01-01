"""Chromium smoke tests for the phone board."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FRONTEND = REPO / "frontend"
HARNESS = FRONTEND / "e2e" / "phone-shake.mjs"


def _has_playwright() -> bool:
    if shutil.which("node") is None or not HARNESS.is_file():
        return False
    if (FRONTEND / "node_modules" / "playwright").exists():
        return True
    npx_dir = Path.home() / ".npm" / "_npx"
    return npx_dir.is_dir() and any(
        (p / "node_modules" / "playwright" / "index.mjs").is_file()
        for p in npx_dir.iterdir()
    )


def _has_chromium() -> bool:
    cache = Path.home() / ".cache" / "ms-playwright"
    return cache.is_dir() and any(
        p.name.startswith("chromium-") for p in cache.iterdir()
    )


pytestmark = [
    pytest.mark.browser,
    pytest.mark.xdist_group("phone-browser"),
    pytest.mark.skipif(
        not _has_playwright(), reason="node or playwright not available"
    ),
    pytest.mark.skipif(not _has_chromium(), reason="playwright chromium required"),
]


@pytest.fixture(scope="module")
def phone_overhaul_report(tmp_path_factory):
    """Run the three Chromium scenarios once with isolated phone contexts."""
    report = tmp_path_factory.mktemp("phone_overhaul") / "report.json"
    proc = subprocess.run(
        ["node", str(HARNESS), f"--report={report}"],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, (
        f"harness exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    )
    return json.loads(report.read_text(encoding="utf-8"))["checks"]


def test_po1_phone_document_never_scrolls_and_panels_scroll_internally(
    phone_overhaul_report,
):
    """Scroll Settings inside the panel while the document stays fixed."""
    check = phone_overhaul_report["po1"]
    assert check["ok"], check["error"]


def test_po4_phone_no_board_tab_strip_and_header_menu_navigation(phone_overhaul_report):
    """Open Messages from the Sections menu without a board tab strip."""
    check = phone_overhaul_report["po4"]
    assert check["ok"], check["error"]


def test_po5_phone_chat_holds_still_under_live_updates_scroll_and_keyboard(
    phone_overhaul_report,
):
    """Keep a scrolled-up chat in place when a live delta arrives."""
    check = phone_overhaul_report["po5"]
    assert check["ok"], check["error"]
