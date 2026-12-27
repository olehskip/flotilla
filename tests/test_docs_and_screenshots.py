"""Verify public README, guides, screenshots, and Playwright capture script."""

from __future__ import annotations

import re
import struct
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
GUIDES_DIR = REPO_ROOT / "docs" / "guides"
IMAGES_DIR = REPO_ROOT / "docs" / "images"
CAPTURE_SCRIPT = REPO_ROOT / "frontend" / "scripts" / "capture-screenshots.mjs"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
EXPECTED_GUIDES = (
    "getting-started.md",
    "multi-agent-and-handoff.md",
    "safety-and-watchdogs.md",
    "auth-and-remote.md",
)
EXPECTED_IMAGES = (
    "board-sessions.png",
    "session-chat.png",
    "overview-grid.png",
    "worktrees.png",
    "mobile-chat.png",
)

# Match Markdown links and image embeds, skipping fenced code blocks.
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _strip_code_fences(text: str) -> str:
    """Remove triple-backtick code fences so code examples are not parsed as links."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _local_targets(doc: Path) -> list[str]:
    """Return all relative local file/image targets referenced in a Markdown document."""
    text = _strip_code_fences(doc.read_text(encoding="utf-8"))
    targets: list[str] = []
    for raw in LINK_RE.findall(text):
        target = raw.strip().split()[0].strip("<>")
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        path_part = target.split("#", 1)[0].split("?", 1)[0]
        if path_part:
            targets.append(path_part)
    return targets


def test_expected_guides_exist() -> None:
    """All user-facing guides exist with non-empty content."""
    for name in EXPECTED_GUIDES:
        guide = GUIDES_DIR / name
        assert guide.is_file(), f"missing guide: {guide}"
        assert len(guide.read_text(encoding="utf-8").strip()) >= 400


def test_all_markdown_links_and_images_resolve() -> None:
    """Every local markdown link and image path in README.md and docs/guides/*.md exists on disk."""
    docs = [README, *sorted(GUIDES_DIR.glob("*.md"))]
    broken: list[str] = []
    for doc in docs:
        for target in _local_targets(doc):
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{doc.relative_to(REPO_ROOT)} -> {target}")
    assert not broken, "Broken local markdown links/images:\n" + "\n".join(broken)


def test_screenshots_are_valid_high_res_pngs() -> None:
    """Every PNG in docs/images/ is a valid non-blank PNG with dimensions >= 300px."""
    actual = sorted(p.name for p in IMAGES_DIR.glob("*.png"))
    for name in EXPECTED_IMAGES:
        assert name in actual, f"missing expected screenshot: docs/images/{name}"

    for png in sorted(IMAGES_DIR.glob("*.png")):
        data = png.read_bytes()
        assert len(data) >= 10_000, f"{png.name} looks too small ({len(data)} bytes)"
        assert data[:8] == PNG_SIGNATURE, f"{png.name} has invalid PNG header"
        assert data[12:16] == b"IHDR", f"{png.name} missing IHDR chunk"
        width, height = struct.unpack(">II", data[16:24])
        assert width >= 300 and height >= 300, (
            f"{png.name} dimensions too small: {width}x{height}"
        )


def test_readme_core_requirements() -> None:
    """README.md has no stale conflict radar text, links guides, embeds all screenshots, and states AGPL-3.0-only."""
    text = README.read_text(encoding="utf-8")
    assert "conflict radar" not in text.lower()
    assert "AGPL-3.0-only" in text
    assert "Copyright (C) 2026 Oleh Skip" in text
    for name in EXPECTED_IMAGES:
        assert f"docs/images/{name}" in text, f"README.md missing screenshot {name}"
    for name in EXPECTED_GUIDES:
        assert f"docs/guides/{name}" in text, f"README.md missing guide link {name}"


def test_capture_screenshots_script_syntax() -> None:
    """frontend/scripts/capture-screenshots.mjs exists and passes `node --check`."""
    assert CAPTURE_SCRIPT.is_file()
    result = subprocess.run(
        ["node", "--check", str(CAPTURE_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
