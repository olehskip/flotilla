"""Frontend contract tests for tracked-run yellow/amber spinner dots (specs/run-yellow-dots.md D1-D3)."""

import re

from conftest import REPO

FRONTEND_SRC = REPO / "frontend" / "src"
CELLS_TSX = FRONTEND_SRC / "entities" / "sessions" / "cells.tsx"
WORKING_LINE_TSX = FRONTEND_SRC / "entities" / "sessions" / "WorkingLine.tsx"
DOING_PANEL_TSX = FRONTEND_SRC / "entities" / "sessions" / "DoingPanel.tsx"
STYLES_CSS = FRONTEND_SRC / "styles.css"


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _css_rules(css: str) -> list[tuple[str, str]]:
    """Return (selector, body) pairs for leaf CSS rule blocks."""
    cleaned = _strip_css_comments(css)
    return [(sel.strip(), body.strip()) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", cleaned)]


def _duration_seconds(body: str) -> float | None:
    """Extract animation duration in seconds from animation-duration or animation shorthand."""
    for prop in (r"animation-duration", r"animation"):
        match = re.search(rf"\b{prop}\s*:\s*([^;]+)", body)
        if match:
            time_match = re.search(r"\b(\d+(?:\.\d+)?)(ms|s)\b", match.group(1))
            if time_match:
                val = float(time_match.group(1))
                return val / 1000.0 if time_match.group(2) == "ms" else val
    return None


def _slice_between(text: str, start_marker: str, end_marker: str | None) -> str:
    start = text.index(start_marker)
    if end_marker is None:
        return text[start:]
    end = text.index(end_marker, start + len(start_marker))
    return text[start:end]


# ---- D1: Shared RunSpin helper and .flotilla-run-spin CSS


def test_d1_cells_exports_run_spin():
    """D1: cells.tsx exports RunSpin rendering <Spin size="small" className="flotilla-run-spin" />, keeping agent activity without it."""
    src = CELLS_TSX.read_text()
    assert re.search(r"import\s*\{[^}]*\bSpin\b[^}]*\}\s*from\s*['\"]antd['\"]", src, re.DOTALL), (
        "Spin must be imported from 'antd' in cells.tsx"
    )
    export_match = re.search(r"export\s+(?:function|const)\s+RunSpin\b", src)
    assert export_match is not None, "RunSpin must be exported from cells.tsx"

    tail = src[export_match.start() :]
    next_export = re.search(r"\nexport\s+", tail[len(export_match.group(0)) :])
    run_spin_body = tail[: len(export_match.group(0)) + next_export.start()] if next_export else tail

    spin_tags = re.findall(r"<Spin\b[^>]*>", run_spin_body, flags=re.DOTALL)
    assert len(spin_tags) == 1, f"expected one <Spin> in RunSpin, got {spin_tags}"
    spin_tag = spin_tags[0]
    assert re.search(r"\bsize\s*=\s*['\"]small['\"]", spin_tag), f"RunSpin must set size='small', got {spin_tag}"
    assert re.search(r"\bclassName\s*=\s*['\"][^'\"]*\bflotilla-run-spin\b[^'\"]*['\"]", spin_tag), (
        f"RunSpin must set className='flotilla-run-spin', got {spin_tag}"
    )

    activity_line = _slice_between(src, "export function ActivityLine", "export function ActivityCell")
    activity_cell = _slice_between(src, "export function ActivityCell", "export function Cost")
    assert "flotilla-run-spin" not in activity_line
    assert "flotilla-run-spin" not in activity_cell
    assert "<RunSpin" not in activity_line
    assert "<RunSpin" not in activity_cell


def test_d1_styles_css_run_spin_warning_color_and_slower_animation():
    """D1: styles.css defines .flotilla-run-spin with var(--ant-color-warning, ...) and slower dot durations (> 1.2s spin, > 1s item), never --ant-color-primary."""
    rules = _css_rules(STYLES_CSS.read_text())
    run_spin_rules = [(sel, body) for sel, body in rules if ".flotilla-run-spin" in sel]
    assert run_spin_rules, "expected .flotilla-run-spin CSS rules in styles.css"

    combined_bodies = "\n".join(body for _, body in run_spin_rules)
    assert "var(--ant-color-warning" in combined_bodies, "expected var(--ant-color-warning in .flotilla-run-spin rules"
    assert "--ant-color-primary" not in combined_bodies, "expected .flotilla-run-spin not to use --ant-color-primary"

    spin_durations = [
        _duration_seconds(body)
        for sel, body in run_spin_rules
        if ".ant-spin-dot-spin" in sel and _duration_seconds(body) is not None
    ]
    assert spin_durations and all(d > 1.2 for d in spin_durations), (
        f"expected .flotilla-run-spin .ant-spin-dot-spin duration > 1.2s, got {spin_durations}"
    )

    item_durations = [
        _duration_seconds(body)
        for sel, body in run_spin_rules
        if ".ant-spin-dot-item" in sel and _duration_seconds(body) is not None
    ]
    assert item_durations and all(d > 1.0 for d in item_durations), (
        f"expected .flotilla-run-spin .ant-spin-dot-item duration > 1.0s, got {item_durations}"
    )

    for sel, _ in rules:
        for part in sel.split(","):
            if ".ant-spin-dot-spin" in part or ".ant-spin-dot-item" in part:
                assert ".flotilla-run-spin" in part, (
                    f"spin selector {part.strip()!r} must be scoped under .flotilla-run-spin so agent activity stays default blue/speed"
                )


# ---- D2: WorkingLine.tsx


def test_d2_working_line_uses_run_spin_for_running_runs_only():
    """D2: WorkingLine.tsx keeps <Spin size="small" /> for busy agent activity, uses <RunSpin /> for runningRuns, and keeps <Badge status="warning" /> for heldRuns."""
    src = WORKING_LINE_TSX.read_text()
    assert re.search(r"import\s*\{[^}]*\bRunSpin\b[^}]*\}\s*from\s*['\"]\./cells['\"]", src, re.DOTALL), (
        "RunSpin must be imported from './cells' in WorkingLine.tsx"
    )

    activity_branch = _slice_between(src, "{hasActivity && (", "{runningRuns.length > 0 && (")
    running_branch = _slice_between(src, "{runningRuns.length > 0 && (", "{heldRuns.map(")
    held_branch = _slice_between(src, "{heldRuns.map(", None)

    assert re.search(r"<Spin\b[^>]*\bsize\s*=\s*['\"]small['\"][^>]*/?>", activity_branch, re.DOTALL), (
        "agent busy branch in WorkingLine must keep <Spin size='small' />"
    )
    assert "<RunSpin" not in activity_branch

    assert re.search(r"<RunSpin\b[^>]*/?>", running_branch, re.DOTALL), (
        "runningRuns branch in WorkingLine must render <RunSpin />"
    )
    assert "<Spin" not in running_branch

    assert re.search(r"<Badge\b[^>]*\bstatus\s*=\s*['\"]warning['\"][^>]*/?>", held_branch, re.DOTALL), (
        "heldRuns branch in WorkingLine must keep <Badge status='warning' />"
    )
    assert "<RunSpin" not in held_branch
    assert "<Spin" not in held_branch


# ---- D3: DoingPanel.tsx


def test_d3_doing_panel_running_and_paused_indicators():
    """Use a spinner for running work and a warning badge for stalled or paused work."""
    src = DOING_PANEL_TSX.read_text()
    indicator = _slice_between(src, "function runIndicator", "function TrackedRunLine")
    assert "run.state === 'running'" in indicator
    assert "<Cells.RunSpin" in indicator
    assert "'stalled' : 'paused'" in indicator
    assert '<Badge status="warning" aria-label={state}' in indicator
    tracked = _slice_between(src, "function TrackedRunLine", "function DoingBody")
    assert "isLiveRun(run) && runIndicator([run])" in tracked


def test_d3_doing_panel_now_section_uses_run_spin_when_idle_with_live_runs():
    """Show the live run indicator next to the activity cell only when idle."""
    body = _slice_between(DOING_PANEL_TSX.read_text(), "function DoingBody", "function DoingLine")
    assert "runs.filter(Model.isLiveRun)" in body
    assert "activity.phase !== 'idle'" in body
    now = _slice_between(body, 'title="Now"', "</Section>")
    assert "!active && live.length > 0 && runIndicator(live)" in now
    assert "<Cells.ActivityCell" in now
