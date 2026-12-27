"""Tests for specs/auto-continue.md D26: continuePlanText in frontend/src/entities/sessions/model.ts, run through node the
way tests/test_sessions_table.py runs the sessions table's functions (TZ=UTC, now 2026-11-24T19:00:00Z).
"""

import json
import os
import shutil
import subprocess

import pytest
from conftest import REPO
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE, TS_DIR

FRONTEND = REPO / "frontend"
MODEL = FRONTEND / "src" / "entities" / "sessions" / "model.ts"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

NOW = "2026-11-24T19:00:00Z"


def plan(state, at=None, week_left=None, pct=20, reason=None, windows=("five_hour",)):
    return {"state": state, "at": at, "windows": list(windows), "reason": reason, "week_left": week_left,
            "week_left_pct": pct}


# (label, plan, exact text or a prefix to match)
CASES = [
    ("null", None, None, False),
    ("off", plan("off", "2026-11-24T20:31:00Z", 0.5), "Automatic continue is off", False),
    ("waiting 50 pct 20", plan("waiting", "2026-11-24T20:31:00Z", 0.5, 20),
     "Continues at 20:31 if more than 20% of the week is left (now 50%)", False),
    ("waiting pct 0", plan("waiting", "2026-11-24T20:31:00Z", 0.5, 0), "Continues at 20:31", False),
    ("waiting unknown week", plan("waiting", "2026-11-24T20:31:00Z", None, 20),
     "Continues at 20:31 if more than 20% of the week is left (now unknown)", False),
    ("waiting other day", plan("waiting", "2026-11-28T00:01:00Z", 0.5, 20),
     "Continues Nov 28 00:01 if more than 20% of the week is left", True),
    ("waiting report", plan("waiting_report", None, 0.5, 20),
     "Continues when a usage report shows the limit has reset", False),
    ("due", plan("due", "2026-11-24T20:31:00Z", 0.5, 20), "Continuing now", False),
    ("sent", plan("sent", "2026-11-24T20:31:00Z", 0.5, 20), "Continued automatically", False),
    ("skipped weekly_low", plan("skipped", "2026-11-24T20:31:00Z", 0.159, 20, "weekly_low"),
     "Not continued: 15% of the week left, needs more than 20%", False),
    ("skipped weekly_unknown", plan("skipped", "2026-11-24T20:31:00Z", None, 20, "weekly_unknown"),
     "Not continued: weekly usage unknown", False),
    ("skipped stopped", plan("skipped", "2026-11-24T20:31:00Z", 0.5, 20, "stopped"),
     "Not continued: the session was stopped", False),
    ("skipped repeat", plan("skipped", "2026-11-24T20:31:00Z", 0.5, 20, "repeat"),
     "Not continued: the limit was hit again soon after an automatic continue", False),
]


def run_node(body: str, args: dict):
    script = (
        f"const MODEL = {json.dumps(str(MODEL))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + NODE_PREAMBLE
        + "\n"
        + body
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


BODY = r"""
const mod = loadModule(MODEL);
if (typeof mod.continuePlanText !== "function") throw new Error("continuePlanText is not exported from model.ts");
const now = new Date(ARGS.now);
const out = ARGS.cases.map((c) => mod.continuePlanText(c.plan, now));
console.log(JSON.stringify(out));
"""


@needs_node
def test_d26_continue_plan_text_for_each_plan_state_and_reason():
    """D26: continuePlanText gives the spec's text for null, off, waiting (with and without pct, unknown week, another
    day), waiting_report, due, sent, and each skipped reason, with times in local HH:MM and percents as floor."""
    cases = [{"label": label, "plan": p} for label, p, _, _ in CASES]
    got = run_node(BODY, {"now": NOW, "cases": cases})
    problems = []
    for (label, _p, want, prefix), text in zip(CASES, got):
        if want is None:
            ok = text is None
        elif prefix:
            ok = isinstance(text, str) and text.startswith(want)
        else:
            ok = text == want
        if not ok:
            problems.append(f"{label}: got {text!r}, want {want!r}{' (prefix)' if prefix else ''}")
    assert not problems, "\n".join(problems)


@needs_node
def test_d26_a_null_plan_is_null_text():
    """D26: a null plan gives null."""
    assert run_node(BODY, {"now": NOW, "cases": [{"label": "null", "plan": None}]}) == [None]
