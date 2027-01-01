"""Delivery and presentation policy keyed by the event log's alert kinds."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flotilla.safety.telegram import Telegram
    from flotilla.server import Server

AGENT_ALERT = "agent_alert"
INTRUDER = "telegram_intruder"
NEW_MESSAGE_ALERT = "new_message"
DRIVER_SOURCE = "driver"


def is_driver_prompt(alert: dict) -> bool:
    """Include legacy question alerts without a durable ask_user ID."""
    data = alert["data"]
    return alert["kind"] == "question" and (
        data.get("source") == DRIVER_SOURCE or not data.get("question_id")
    )


def _secret(server: Server, data: dict) -> None:
    """Refresh only public request fields."""
    request = server.log.board["secret_requests"].get(data.get("secret_request_id"))
    if request is not None:
        fields = (
            "state",
            "file_path",
            "target_file_written",
            "provided_ts",
            "declined_ts",
            "decline_reason",
            "revoked_ts",
        )
        data.update({field: request[field] for field in fields})


def _incident(server: Server, data: dict, limit: int | None) -> str:
    """Render a current notice and enrich the API copy of its data."""
    from flotilla.telemetry.provider_incidents import affected_sessions, notice_text

    incident = server.log.board["provider_incidents"][data["incident_id"]]
    members = affected_sessions(server, incident)
    if limit is None:
        data.update(
            {
                key: incident[key]
                for key in ("scope", "status", "cause", "resets_at", "hold_generation")
            }
        )
        data["affected_sessions"] = members
    return notice_text(incident, members, limit)


def _start(manager: str, data: dict) -> tuple[list[str], dict]:
    """Describe a proposed session."""
    return [f"[session_start] {manager} requests {data['name']}"], {
        "Driver": data["driver"],
        "Model": data["model"] or "Default",
        "Effort": data["effort"] or "Default",
        "Directory": data["dir"] or "Default",
        "Repository": data["repo"] or "None",
        "Base": data["base"] or ("Default" if data["repo"] else "None"),
        "Summary": data["summary"],
        "Peers": ", ".join(data["speaks_to"]) or "None",
        "Workspace": data["workspace"] or "None",
        "Prompt preview": data["prompt_preview"] or "None",
    }


def _control(manager: str, data: dict) -> tuple[list[str], dict]:
    """Describe requested changes to a session."""
    lines = [
        f"[session_control] {manager}",
        f"Action: {data['tool']}",
        f"Target: {data['name']}",
    ]
    return lines, {
        "Mode": data.get("mode"),
        "Model": data.get("model"),
        "Effort": data.get("effort"),
        "Interrupt": ("Yes" if data["interrupt"] else "No")
        if "interrupt" in data
        else None,
        "Summary": (data["summary"] or "(clear)") if "summary" in data else None,
        "New name": data.get("new_name"),
        "Prompt preview": data.get("prompt_preview"),
    }


def _graph(manager: str, data: dict) -> tuple[list[str], dict]:
    """Describe a proposed pair change."""
    return [
        f"[peer_graph] {manager}",
        f"{data['action'].capitalize()} direct pair {data['a']} ↔ {data['b']}",
    ], {}


@dataclass(frozen=True)
class AlertKindSpec:
    """Describe one alert's optional overrides to ordinary delivery."""

    telegram_default: bool = True
    telegram_topic: str = "Alerts"
    empty_topic: str | None = None
    telegram_tag: Callable[[dict], str] | None = None
    send_card: Callable[[Telegram, int, str | None, dict, str], bool] | None = None
    approval: Callable[[str, dict], tuple[list[str], dict]] | None = None
    control: bool = False
    enrich: Callable[[Server, dict], None] | None = None
    notice: Callable[[Server, dict, int | None], str] | None = None
    await_attribution: bool = False
    check_eligibility: bool = False
    also_to_session: bool = False
    wakes_session: bool = False
    bypass_draft_wait: bool = False
    holdable_cold_cache: bool = False
    individual: bool = False


ALERT_SPECS = {
    "question": AlertKindSpec(
        telegram_topic="Questions",
        empty_topic="Approvals",
        send_card=lambda bot, *args: bot._question_card(*args),
    ),
    "secret_request": AlertKindSpec(
        telegram_topic="Questions",
        send_card=lambda bot, *args: bot._secret_card(*args),
        enrich=_secret,
    ),
    "long_tool": AlertKindSpec(),
    "usage": AlertKindSpec(),
    "session_error": AlertKindSpec(),
    "provider_incident": AlertKindSpec(notice=_incident),
    "run": AlertKindSpec(
        check_eligibility=True, also_to_session=True, wakes_session=True
    ),
    AGENT_ALERT: AlertKindSpec(
        telegram_topic="Agent alerts",
        telegram_tag=lambda data: f"{AGENT_ALERT}: urgent"
        if data.get("level") == "urgent"
        else AGENT_ALERT,
    ),
    "bug_report": AlertKindSpec(telegram_default=False),
    "resource": AlertKindSpec(
        await_attribution=True, also_to_session=True, bypass_draft_wait=True
    ),
    "oom_kill": AlertKindSpec(also_to_session=True, bypass_draft_wait=True),
    NEW_MESSAGE_ALERT: AlertKindSpec(),
    "guardrail": AlertKindSpec(telegram_default=False),
    INTRUDER: AlertKindSpec(),
    "messages": AlertKindSpec(telegram_default=False),
    "session_start": AlertKindSpec(telegram_topic="Approvals", approval=_start),
    "peer_graph": AlertKindSpec(telegram_topic="Approvals", approval=_graph),
    "session_control": AlertKindSpec(
        telegram_topic="Approvals", approval=_control, control=True
    ),
}
BOARD_ALERT_SPECS = {
    **{
        kind: AlertKindSpec(holdable_cold_cache=True)
        for kind in (
            "graph",
            "summary",
            "session",
            "peer_stopped",
            "role",
            "process_ping",
        )
    },
    "child_agent": AlertKindSpec(wakes_session=True, individual=True),
    "delegate": AlertKindSpec(individual=True),
    **{
        kind: spec
        for kind, spec in ALERT_SPECS.items()
        if spec.also_to_session or spec.approval
    },
    **{
        kind: AlertKindSpec()
        for kind in (
            "overdue",
            "secret",
            "file_ping",
            "watch",
            "fork",
            "process_stopped",
            "usage_reset",
            "worktree_conflict",
        )
    },
}
DEFAULT_KINDS = {
    kind: spec.telegram_default
    for kind, spec in ALERT_SPECS.items()
    if not spec.approval
}
MANAGER_APPROVALS = tuple(kind for kind, spec in ALERT_SPECS.items() if spec.approval)
DRAFT_BYPASS_KINDS = frozenset(
    kind for kind, spec in BOARD_ALERT_SPECS.items() if spec.bypass_draft_wait
)
WAKING_ALERT_KINDS = frozenset(
    kind for kind, spec in BOARD_ALERT_SPECS.items() if spec.wakes_session
)
HOLDABLE_ALERT_KINDS = frozenset(
    kind for kind, spec in BOARD_ALERT_SPECS.items() if spec.holdable_cold_cache
)
INDIVIDUAL_ALERT_KINDS = frozenset(
    kind for kind, spec in BOARD_ALERT_SPECS.items() if spec.individual
)


_TITLES = {"secret_request": "SECRET", AGENT_ALERT: "ALERT", "peer_graph": "PEER EDIT"}


def alert_metadata() -> dict[str, dict]:
    """Serialize presentation and routing policy without leaking callbacks."""
    return {
        kind: {
            "title": _TITLES.get(kind, kind.replace("_", " ").upper()),
            "telegram_default": DEFAULT_KINDS.get(
                "question" if spec.approval else kind
            ),
            "telegram_topic": spec.telegram_topic if kind in ALERT_SPECS else None,
            "empty_topic": spec.empty_topic,
            "capabilities": {
                "user": kind in ALERT_SPECS,
                "session": kind in BOARD_ALERT_SPECS,
                "card": spec.send_card is not None,
                "approval": spec.approval is not None,
                "control": spec.control,
                "await_attribution": spec.await_attribution,
                "check_eligibility": spec.check_eligibility,
                "wakes_session": spec.wakes_session,
                "holdable_cold_cache": spec.holdable_cold_cache,
                "individual": spec.individual,
            },
        }
        for kind, spec in (ALERT_SPECS | BOARD_ALERT_SPECS).items()
    }
