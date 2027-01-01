"""Protect attribution and readability across the daily report and its JSON."""

import json
import re

import pytest
from board_fixtures import T0, assistant, at, tool_result, tool_use, usage, user_prompt
from test_daily_retro import audit, call
from test_daily_retro_metrics import assert_metrics, step


@pytest.mark.parametrize(
    ("title", "args", "expected"),
    [
        (
            "File /PRIVATE_FILE",
            {"Path": "/PRIVATE_FILE", "StartLine": 1, "EndLine": 8},
            "read_file",
        ),
        (
            "File /PRIVATE_FILE",
            {"Path": "/PRIVATE_FILE", "Content": "PRIVATE_TEXT", "Overwrite": True},
            "write_file",
        ),
        (
            "File /PRIVATE_FILE",
            {"Path": "/PRIVATE_FILE", "Target": "PRIVATE_TEXT", "Replacement": "x"},
            "edit_file",
        ),
        (
            "File /PRIVATE_FILE",
            {"Path": "/PRIVATE_FILE", "Edits": [{"Target": "PRIVATE_TEXT"}]},
            "edit_file",
        ),
        (
            "cat /PRIVATE_FILE",
            {"CommandLine": "cat /PRIVATE_FILE", "WaitMsBeforeAsync": 100},
            "run_command",
        ),
        ("apply_patch", {"patch": "PRIVATE_TEXT"}, "apply_patch"),
        ("mcp__flotilla__watch", {"pattern": "PRIVATE_TEXT"}, "watch"),
        (
            "mcp__flotilla__request_secret",
            {
                "name": "PRIVATE_NAME",
                "label": "PRIVATE_LABEL",
                "env_var": "PRIVATE_VAR",
            },
            "request_secret",
        ),
    ],
)
def test_safe_tool_attribution(title, args, expected):
    """D1. Attribute the paired result once and discard private call details."""
    record = assistant(at(T0, -1), "step", [tool_use("t", title, args)], {})
    result = tool_result(T0, "t")
    result["message"]["content"][0].update(is_error=True, content="PRIVATE_é")
    report = audit([record, result, result], driver="antigravity")
    assert "PRIVATE_" not in json.dumps(report)
    for row in (report["sessions"]["alpha"], report["summary"]):
        assert set(row["tools"]) == {expected}
        stats = row["tools"][expected]
        assert (stats["calls"], stats["failures"], stats["bytes"]) == (1, 1, 10)


@pytest.mark.parametrize(
    "command",
    [
        "cp a b && pytest -q",
        "cd src; export X=1; set -e; mkdir -p tmp && env -u PRIVATE_ARG pytest -q",
        "cp 'a && b' dest && uv run pytest -k 'test_a; echo PRIVATE_ARG'",
        "bash -lc 'git status; sed -i s/a/b/ PRIVATE_ARG; uv run pytest'",
    ],
)
def test_setup_does_not_own_test_failure(command):
    """D2. Ignore setup commands and quoted separators when attributing retries."""
    rows = []
    for offset in (-6, -4, -2):
        key = str(offset)
        block = tool_use(key, "Bash", {"command": command})
        result = tool_result(at(T0, offset + 1), key)
        result["message"]["content"][0].update(is_error=True, content="AssertionError")
        rows.extend([assistant(at(T0, offset), key, [block], {}), result])
    report = audit(rows)
    assert "PRIVATE_ARG" not in json.dumps(report)
    assert_metrics(report, command_loops=1)
    (issue,) = [f for f in report["findings"] if f["kind"] == "command_loops"]
    facts = issue["evidence"]
    assert (facts["tool"], facts["reason"], facts["count"]) == (
        "pytest",
        "assertion failure",
        3,
    )


def test_partial_pricing_and_true_zero():
    """D3, D5. Separate unknown charges from free usage and show priced coverage."""
    unknown = assistant(T0, "unknown", [], usage(100, 0, 0, 0), model="unlisted-model")
    missing = assistant(at(T0, -1), "missing", [], usage(100, 0, 0, 0))
    del missing["message"]["model"]
    paid = step(0, dict(usage(100, 0, 0, 0), cost_usd=1.25))
    free = step(0, dict(usage(100, 0, 0, 0), cost_usd=0))
    report = audit([unknown], beta=[free], gamma=[missing, paid])
    summary = report["summary"]
    assert (summary["tokens"], summary["cost_usd"]) == (400, 1.25)
    assert "## Sessions" in report["markdown"]
    table = report["markdown"].split("## Sessions", 1)[1]
    rows = {
        line.split("|")[1].strip(): line
        for line in table.splitlines()
        if line.startswith("|")
    }
    assert "n/a" in rows["alpha"].lower() and "$0.00" not in rows["alpha"]
    assert "$0.00" in rows["beta"]
    assert "$1.25" in rows["gamma"] and re.search(
        r"partial|known|unpriced|\+|\*", rows["gamma"], re.IGNORECASE
    )
    assert summary["unpriced_tokens"] == 200
    assert "## Snapshot" in report["markdown"]
    snapshot = report["markdown"].split("## Snapshot", 1)[1].split("## ", 1)[0]
    assert "$1.25" in snapshot and "gamma" in snapshot
    assert re.search(r"50(?:\.0)?%", snapshot) and "unpriced" in snapshot.lower()


def context_sample(offset, tokens):
    """Emit one measured context window independent of cumulative token counts."""
    return dict(
        step(offset, dict(usage(tokens, 1, 0, 0), context={"used": tokens})),
        usageOnly=True,
    )


@pytest.mark.parametrize("with_event", [False, True])
def test_native_reset_counted_once(with_event):
    """D4. Count a large measured reset once even with a matching event."""
    rows = [context_sample(i, 500000) for i in range(-102, -2)]
    rows.extend([context_sample(-2, 54000), context_sample(-1, 58000)])
    event = {
        "type": "session_compaction",
        "session": "id-alpha",
        "conversation": "s",
        "index": 0,
        "auto": True,
        "pre_tokens": 500000,
        "post_tokens": 54000,
        "ts": at(T0, -2),
    }
    report = audit(rows, driver="antigravity", events=[event] if with_event else [])
    assert_metrics(
        report,
        compacts=1,
        native_compacts=1,
        safe_compacts=0,
        inferred_compacts=0 if with_event else 1,
    )
    assert not any(f["kind"] == "context" for f in report["findings"])


def test_boundaries_and_quoted_summaries_do_not_compact():
    """D4. Exclude old resets, independent transcripts and quoted marker text."""
    rows = [
        context_sample(-90000, 500000),
        context_sample(-89999, 54000),
        context_sample(-3, 500000),
        {"type": "retro_boundary"},
        user_prompt(at(T0, -2), "Explain the <CONTEXT_SUMMARY> marker."),
        context_sample(-1, 54000),
    ]
    assert_metrics(audit(rows, driver="antigravity"), compacts=0, native_compacts=0)


def test_wake_sources_and_tools_have_inline_actions():
    """D6, D7. Pair shared advice with its evidence and label both activity tables."""
    rows = [
        step(-4000, usage(10, 0, 0, 0)),
        user_prompt(
            at(T0, -2),
            '<flotilla-peer from="worker" kind="tell" id="m1">Update</flotilla-peer>',
        ),
        assistant(
            at(T0, -1), "call", [tool_use("t", "Read", {})], usage(50000, 0, 0, 0)
        ),
        tool_result(T0, "t"),
    ]
    report = audit(rows, beta=rows)
    assert report["schema_version"] == 2
    (issue,) = [f for f in report["findings"] if f["kind"] == "cold_wakes"]
    assert issue["evidence"]["trigger"] == "peer"
    markdown = report["markdown"]
    assert "## Findings" in markdown and "## Sessions" in markdown
    detail = markdown.split("## Findings", 1)[1].split("## Sessions", 1)[0]
    for label in (
        "alpha",
        "beta",
        "Why it matters",
        "What to do",
        issue["recommendation"],
    ):
        assert label in detail
    assert not re.search(r"\bpeer:", detail, re.IGNORECASE)
    assert "## What woke sessions up" in markdown and "## Top tools" in markdown
    wakes, tools = (
        markdown.lower()
        .split("## what woke sessions up", 1)[1]
        .split("## top tools", 1)
    )
    assert "turns" in wakes and "cold wakes" in wakes
    assert re.search(r"peer[^\n]*\b2\b[^\n]*\b2\b", wakes)
    assert "calls" in tools and "fail" in tools and "byte" in tools
    assert re.search(r"read[^\n]*\b2\b[^\n]*\b0\b[^\n]*\b4\b", tools)


@pytest.mark.parametrize(
    ("command", "diagnostic", "program"),
    [
        (
            "sed -n '1p' source.py PRIVATE_FILE",
            (
                "raise AssertionError('PRIVATE_TEXT')\n"
                "sed: can't read PRIVATE_FILE: No such file or directory"
            ),
            "sed",
        ),
        (
            "cp PRIVATE_FILE dest && pytest -q",
            "cp: cannot stat PRIVATE_FILE: No such file or directory",
            "cp",
        ),
        (
            "git status; ls PRIVATE_FILE",
            "ls: cannot access PRIVATE_FILE: No such file or directory",
            "ls",
        ),
    ],
)
def test_command_diagnostic_takes_precedence(command, diagnostic, program):
    """D2. Prefer the failing stage's diagnostic to order or printed source."""
    rows = []
    for offset in (-6, -4, -2):
        result = tool_result(at(T0, offset + 1), str(offset))
        result["message"]["content"][0].update(
            is_error=True,
            content=diagnostic,
        )
        rows.extend([call(offset, command), result])
    report = audit(rows)
    assert "PRIVATE_" not in json.dumps(report)
    (issue,) = [f for f in report["findings"] if f["kind"] == "command_loops"]
    facts = issue["evidence"]
    assert (facts["tool"], facts["reason"], facts["count"]) == (
        program,
        "file not found",
        3,
    )


@pytest.mark.parametrize("corroborated", [False, True])
def test_summary_marker_and_updated_event_count_once(corroborated):
    """D4. Count a native summary once with or without corroborating telemetry."""
    rows = [
        context_sample(-4, 500000),
        user_prompt(at(T0, -3), "<CONTEXT_SUMMARY>PRIVATE_TEXT</CONTEXT_SUMMARY>"),
    ]
    events = []
    if corroborated:
        rows.append(context_sample(-2, 30000))
        event = {
            "type": "session_compaction",
            "session": "id-alpha",
            "conversation": "s",
            "index": 1,
            "auto": True,
            "pre_tokens": 500000,
            "post_tokens": None,
            "ts": at(T0, -3),
        }
        events = [event, dict(event, post_tokens=30000, ts=at(T0, -1))]
    report = audit(rows, driver="antigravity", events=events)
    assert_metrics(
        report, compacts=1, native_compacts=1, safe_compacts=0, inferred_compacts=0
    )
    assert "PRIVATE_" not in json.dumps(report)
    assert report["summary"]["triggers"].get("user", {}).get("turns", 0) == 0


@pytest.mark.parametrize("with_boundary", [False, True])
def test_native_summary_is_not_a_user_turn(with_boundary):
    """D4. Count a flagged summary once, with or without a system boundary."""
    rows = []
    if with_boundary:
        rows.append(
            {"type": "system", "subtype": "compact_boundary", "timestamp": at(T0, -2)}
        )
    rows.append(
        dict(user_prompt(at(T0, -1), "Prior work summary"), isCompactSummary=True)
    )
    report = audit(rows)
    assert_metrics(report, compacts=1, native_compacts=1, inferred_compacts=0)
    assert report["summary"]["triggers"].get("user", {}).get("turns", 0) == 0


def test_incomplete_summary_tag_starts_an_ordinary_question():
    """D4. A question beginning with a literal opening tag stays a user turn."""
    report = audit(
        [user_prompt(T0, "<CONTEXT_SUMMARY> is the marker I saw. What does it mean?")]
    )
    assert_metrics(report, compacts=0, native_compacts=0)
    assert report["summary"]["triggers"]["user"]["turns"] == 1


def test_delayed_measurement_confirms_an_existing_compaction():
    """D4. A delayed post-compact measurement corroborates the intervening event."""
    rows = [context_sample(-190, 500000), context_sample(-5, 30000)]
    event = {
        "type": "session_compaction",
        "session": "id-alpha",
        "conversation": "s",
        "index": 0,
        "auto": True,
        "pre_tokens": 500000,
        "post_tokens": 30000,
        "ts": at(T0, -120),
    }
    assert_metrics(
        audit(rows, events=[event]), compacts=1, native_compacts=1, inferred_compacts=0
    )


def test_bare_assignment_stage_does_not_mask_following_command():
    """Bare VAR=1 stages count as setup so subsequent pytest/rg stages keep attribution."""
    rows = [
        item
        for offset in (-6, -4, -2)
        for item in (
            assistant(
                at(T0, offset),
                str(offset),
                [tool_use(str(offset), "Bash", {"command": "FOO=1; pytest -q"})],
                {},
            ),
            {
                **tool_result(at(T0, offset + 1), str(offset)),
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(offset),
                            "is_error": True,
                            "content": "ImportError: No module named foo",
                        }
                    ],
                },
            },
        )
    ]
    report = audit(rows)
    assert report["summary"]["command_loops"] == 1
    assert any(
        f["kind"] == "command_loops" and f["evidence"]["tool"] == "pytest"
        for f in report["findings"]
    )
    searches = audit([call(i, "DIR=src; rg foo src/app.py") for i in range(-5, 0)])
    assert searches["summary"]["raw_searches"] == 5


def test_pre_window_compaction_event_is_not_re_inferred_in_window():
    """A pre-window session_compaction corroborates an across-boundary context drop without adding a new in-window compact."""
    since_offset = -24 * 3600
    rows = [
        context_sample(since_offset - 10, 500000),
        context_sample(since_offset + 10, 50000),
    ]
    event = {
        "type": "session_compaction",
        "session": "id-alpha",
        "conversation": "s",
        "index": 0,
        "auto": True,
        "pre_tokens": 500000,
        "post_tokens": 50000,
        "ts": at(T0, since_offset - 5),
    }
    assert_metrics(
        audit(rows, events=[event]), compacts=0, native_compacts=0, inferred_compacts=0
    )
