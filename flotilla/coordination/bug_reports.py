"""Record session reports and their board alerts together."""

import time

from flotilla.control import Refused
from flotilla.coordination.messages import _session_model, epoch
from flotilla.coordination.questions import (
    ALERT_LIMIT,
    ALERT_WINDOW_SECONDS,
    alert_limit_until,
)
from flotilla.coordination.tools import TOOLS
from flotilla.log import _pick
from flotilla.telemetry.alarm_base import AlertLifecycle


def _validated(args: dict) -> dict:
    """Validate direct socket calls against the same limits offered over MCP."""
    fields = TOOLS["report_flotilla_bug"][1]
    if not isinstance(args, dict) or args.keys() - fields.keys():
        raise Refused("invalid report_flotilla_bug arguments")
    schema, default = fields["severity"]
    severity = args.get("severity", default)
    if severity not in schema["enum"]:
        raise Refused("severity must be low, medium, high or critical")
    values = {"severity": severity}
    for key in ("summary", "details", "repro"):
        value = args.get(key)
        if key == "repro" and value is None:
            values[key] = None
            continue
        limit = fields[key][0]["maxLength"]
        if not isinstance(value, str) or len(value) > limit:
            raise Refused(f"{key} must be a string of at most {limit} characters")
        if key != "repro" and not value.strip():
            raise Refused(f"{key} must not be empty")
        values[key] = value.strip()
    return values


def report(server, name: str, args: dict) -> dict:
    """Deduplicate open reports before charging the reporting session's quota."""
    fields = _validated(args)
    board = server.log.board
    session = board["sessions"][name]
    previous = []
    for row in board["bug_reports"].values():
        if row["session"] != session["id"]:
            continue
        if row["status"] == "open" and all(row[k] == v for k, v in fields.items()):
            return _pick(row, "id status severity summary")
        previous.append(epoch(row["ts"]))
    if (
        alert_limit_until(previous, time.time(), ALERT_WINDOW_SECONDS, ALERT_LIMIT)
        is not None
    ):
        raise Refused(
            f"too many bug reports: limit {ALERT_LIMIT} in {ALERT_WINDOW_SECONDS:g} seconds"
        )

    alerts = AlertLifecycle(server, "bug_report")
    bug_id = f"b{server.log.made['bug_report'] + 1}"
    alerts.trigger(
        session["id"],
        f"Flotilla bug {bug_id} ({fields['severity']}): {fields['summary']}",
        {"bug_id": bug_id, "severity": fields["severity"]},
        linked={
            "type": "bug_report",
            "id": bug_id,
            "alert_id": alerts.next_id,
            "session": session["id"],
            "session_name": name,
            "driver": session["driver"],
            "model": _session_model(session),
            "cwd": session["dir"],
            "commit": board["serve_revision"],
            **fields,
        },
    )
    return _pick(board["bug_reports"][bug_id], "id status severity summary")
