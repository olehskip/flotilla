"""Daily retro event attribution, privacy and saved history."""

import asyncio
import json
from datetime import datetime

import pytest
from board_fixtures import T0, at
from inproc_fixtures import inproc as _inproc
from test_daily_retro import NOW, audit, run_events
from test_daily_retro_metrics import assert_metrics, evidence

inproc = _inproc


def test_run_reasons():
    """D7, D10. Group repeated failures by safe name and sanitized cause."""
    report = audit(events=run_events())
    assert_metrics(report, failed_runs=3)
    findings = [f for f in report["findings"] if f.get("category") == "runs_resources"]
    assert len(findings) == 1
    detail = json.dumps(findings[0]["evidence"]).lower().replace("_", " ")
    assert "ingest" in detail and "connection refused" in detail and "3" in detail
    for private in ("PRIVATE_", "10.77.22.91"):
        assert private not in json.dumps(report)


def test_one_failed_run():
    """D7. Retain an isolated pytest failure in totals without an action."""
    report = audit(events=run_events("pytest", 1))
    assert_metrics(report, failed_runs=1)
    assert report["findings"] == []


def test_resource_ownership():
    """D7. Resolve pre-window registrations, stalls and OOMs through a rename."""
    track = dict(run_events()[0], ts=at(T0, -87000))
    report = audit(
        events=[
            track,
            {"type": "session_rename", "old": "alpha", "new": "beta", "ts": at(T0, -5)},
            *[
                {"type": "run_state", "id": "r1", "state": "stalled", "ts": at(T0, i)}
                for i in (-4, -3)
            ],
            {
                "type": "oom_kill",
                "id": "oom1",
                "session": "id-alpha",
                "session_name": "beta",
                "dedup_key": "k",
                "command": "PRIVATE_OOM",
                "ts": T0,
            },
        ]
    )
    assert list(report["sessions"]) == ["beta"]
    for row in (report["sessions"]["beta"], report["summary"]):
        assert (row.get("oom_kills"), row["stalled_runs"]) == (1, 1)
    assert "oom" in evidence(report, "runs_resources")
    assert "PRIVATE_" not in json.dumps(report)


def test_coordination():
    """D7, D10. Count declined requests and distinct overdue threads privately."""
    events = []
    for i in (1, 2):
        fields = {
            "id": f"sr{i}",
            "session": "id-alpha",
            "name": "PRIVATE_KEY",
            "env_var": "PRIVATE_KEY",
            "label": "PRIVATE_LABEL",
        }
        events.extend(
            [
                dict(
                    type="secret_request",
                    **fields,
                    description="PRIVATE_HINT",
                    target_file=None,
                    ts=at(T0, i * 2 - 12),
                ),
                dict(
                    type="secret_declined",
                    **fields,
                    reason="PRIVATE_REASON",
                    ts=at(T0, i * 2 - 11),
                ),
            ]
        )
    events.extend(
        [
            {"type": "overdue_reminded", "to": "alpha", "ids": ids, "ts": at(T0, i)}
            for i, ids in [(-2, ["m1"]), (-1, ["m1", "m2"])]
        ]
    )
    events.append(
        {
            "type": "refused",
            "from": "alpha",
            "to": "beta",
            "kind": "tell",
            "text": "PRIVATE_BODY",
            "reason": "PRIVATE_REASON",
            "ts": T0,
        }
    )
    report = audit(events=events)
    assert_metrics(report, declined_secrets=2, overdue=2, refused=1)
    detail = evidence(report, "coordination_ux")
    assert "overdue" in detail and "refus" in detail
    assert "PRIVATE_" not in json.dumps(report)


@pytest.mark.parametrize("unreadable", [False, True])
def test_local_client_errors(inproc, unreadable):
    """D7. Ignore malformed and old lines and tolerate inaccessible log paths."""
    inproc.start_server()
    path = inproc.state / "client-errors.log"
    if unreadable:
        path.mkdir()
    else:
        path.write_text(
            "bad json\n"
            + "".join(
                json.dumps({"ts": at(T0, i), "message": "PRIVATE_CLIENT"}) + "\n"
                for i in (-86401, -4, -3, -2, -1, 0, 1)
            )
        )
    report = asyncio.run(inproc._server.retro.run(now=datetime.fromtimestamp(NOW)))
    assert report["summary"].get("client_errors") == (0 if unreadable else 5)
    if not unreadable:
        assert "client" in evidence(report, "coordination_ux")
    assert "PRIVATE_" not in json.dumps(report)


def test_saved_legacy_report(inproc):
    """D11. Preserve the exact old private report across history and detail requests."""
    inproc.start_server()
    report_id = "2026-01-03-080000000000-2316b1f0f9cb"
    summary = {"sessions": 1, "tool_calls": 8, "failed_tools": 1, "cost_usd": 2}
    legacy = {
        "id": report_id,
        "created_at": "2026-01-03T08:00:00+00:00",
        "hours": 24,
        "scheduled": False,
        "synthesized": False,
        "summary": summary,
        "markdown": "# Saved legacy audit\n",
        "sessions": {},
        "findings": [],
    }
    folder = inproc.state / "retro"
    folder.mkdir(exist_ok=True)
    path = folder / f"{report_id}.json"
    value = json.dumps(legacy, indent=2)
    path.write_text(value)
    path.chmod(0o600)
    assert inproc.get_json("/api/retro")["reports"][0]["summary"] == summary
    assert inproc.get_json("/api/retro/" + report_id) == legacy
    assert path.read_text() == value
