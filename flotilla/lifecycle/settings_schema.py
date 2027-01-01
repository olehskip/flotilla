"""Declare the settings shared by board requests, session overrides and replay."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Annotated, Any, Literal

import pydantic

from flotilla.lifecycle import auto_hibernate as hibernate
from flotilla.safety import native_spawn
from flotilla.usage import cold_cache

AUTO_BACKGROUND_MINUTES = (0, 1, 2, 3, 5, 10)
BOARD_EVENT = "setting"


def _background_minutes(minutes: int) -> int:
    """Accept only the choices offered on the board."""
    if minutes not in AUTO_BACKGROUND_MINUTES:
        raise ValueError(
            f"must be one of {', '.join(map(str, AUTO_BACKGROUND_MINUTES))}"
        )
    return minutes


def _toggle():
    """Require a JSON boolean."""
    return pydantic.StrictBool


def _integer(low: int, high: int):
    """Build a bounded strict integer annotation."""
    return lambda: Annotated[pydantic.StrictInt, pydantic.Field(ge=low, le=high)]


def _threshold(percent: bool = False):
    """Allow disabling a resource threshold with null."""
    return lambda: (
        Annotated[
            pydantic.StrictFloat,
            pydantic.Field(gt=0, le=100 if percent else None, allow_inf_nan=False),
        ]
        | None
    )


# These policies import the event log. Resolve their types only when building requests.
def _manager_mode():
    """Use the manager policy's supported modes."""
    from flotilla.coordination.manager_actions import Mode

    return Mode


def _guardrail_mode():
    """Use the guardrail policy's supported modes."""
    from flotilla.safety.guardrails import GuardrailMode

    return GuardrailMode


def _alert_minutes():
    """Use the alert scheduler's maximum delay."""
    from flotilla.coordination.unread_alerts import MAX_DELAY_MINUTES

    return _integer(0, MAX_DELAY_MINUTES)()


def _delegate_models():
    """Restrict keys to delegate drivers and strip each model name."""
    from flotilla.drivers import DELEGATE_DRIVERS

    return dict[
        Literal[DELEGATE_DRIVERS],
        Annotated[
            pydantic.StrictStr,
            pydantic.StringConstraints(strip_whitespace=True, min_length=1),
        ],
    ]


@dataclass(frozen=True)
class SessionSettings:
    """Describe one atomic session override request and event."""

    key: str
    capability: (
        Literal[
            "runner",
            "manager",
            "native_spawn",
            "compact_clear",
            "child",
            "native_auto_compact",
        ]
        | None
    ) = None
    requirement: str = ""
    locked: bool = False
    strict: bool = False
    after: str | None = None
    event: str | None = None

    @property
    def event_type(self) -> str:
        """Return the persisted event name, including historical exceptions."""
        return self.event or f"session_{self.key}_settings"

    @property
    def slug(self) -> str:
        """Return the final segment of the session endpoint."""
        return self.key.replace("_", "-") + "-settings"


@dataclass(frozen=True)
class SettingSpec:
    """Describe a persisted value and how new input is validated."""

    key: str
    default: Any
    section: Literal["general", "lifecycle", "managers", "safety", "tools"]
    validator: Callable[[], Any] = _toggle
    session: SessionSettings | None = None
    optional: bool = False
    timer: Callable[[Any], Any] | None = None
    clear_bypass: bool = False
    after: str | None = None
    board_event: str | None = BOARD_EVENT

    @property
    def scope(self) -> Literal["board", "both", "session"]:
        """Identify which endpoints accept this setting."""
        if self.board_event is None:
            return "session"
        return "both" if self.session else "board"

    @property
    def type(self) -> Any:
        """Resolve the field's annotated type after the event log is loaded."""
        return self.validator()

    def metadata(self) -> dict:
        """Describe public constraints without exposing server hooks or current values."""
        schema = pydantic.TypeAdapter(self.type).json_schema()
        return {
            "key": self.key,
            "type": schema.get("type") or schema["anyOf"][0]["type"],
            "default": self.default,
            "validation": schema,
            "scope": self.scope,
            "section": self.section,
            "capability": self.session.capability if self.session else None,
            "event_type": self.board_event or self.session.event_type,
            "session_event_type": self.session.event_type if self.session else None,
            "session_route": self.session.slug if self.session else None,
            "session_required": not self.optional if self.session else None,
        }


def _runner(key: str, requirement: str, **options) -> SessionSettings:
    """Declare a runner-only setting with its refusal wording."""
    return SessionSettings(key, "runner", requirement, **options)


def _manager(key: str, event: str | None = None) -> SettingSpec:
    """Declare a policy restricted to manager sessions."""
    return SettingSpec(
        key,
        "off",
        "managers",
        _manager_mode,
        SessionSettings(key, "manager", locked=True, strict=True, event=event),
    )


def _resource(key: str, default: Any, validator: Callable = _toggle) -> SettingSpec:
    """Reconfigure both host monitors once after a batch of resource changes."""
    return SettingSpec(
        f"resource_{key}", default, "safety", validator, after="resources"
    )


CONTINUE = _runner("continue", "Automatic continue needs")
HIBERNATE = _runner("hibernate", "Automatic hibernate needs")
MESSAGE_ALERT = SessionSettings("message_alert")
TOKENS = _integer(0, 2**53 - 1)
PAUSE_PCT = _integer(0, 100)


def _retro_driver():
    """Accept the default or a registered driver."""
    from flotilla.drivers import DRIVERS

    return Literal[("", *DRIVERS)]


RetroHours = Annotated[pydantic.StrictInt, pydantic.Field(ge=1, le=168)]

_GENERAL = (
    SettingSpec("retro_enabled", False, "general"),
    SettingSpec(
        "retro_time",
        "08:00",
        "general",
        lambda: Annotated[
            pydantic.StrictStr,
            pydantic.Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$"),
        ],
    ),
    SettingSpec("retro_hours", 24, "general", lambda: RetroHours),
    SettingSpec("retro_synthesis", False, "general"),
    SettingSpec("retro_driver", "", "general", _retro_driver),
    SettingSpec(
        "retro_model",
        "",
        "general",
        lambda: Annotated[
            pydantic.StrictStr,
            pydantic.StringConstraints(strip_whitespace=True, max_length=200),
        ],
    ),
    SettingSpec("retro_telegram", False, "general"),
    SettingSpec(
        "draft_wait_seconds",
        60,
        "general",
        _integer(0, 86400),
        _runner("draft_wait", "Draft wait needs", locked=True, strict=True),
    ),
    SettingSpec(
        "auto_background_minutes",
        0,
        "general",
        lambda: Annotated[
            pydantic.StrictInt,
            pydantic.AfterValidator(_background_minutes),
            pydantic.Field(json_schema_extra={"enum": list(AUTO_BACKGROUND_MINUTES)}),
        ],
        after="push_auto_background",
    ),
    SettingSpec(
        "compact_context_tokens",
        0,
        "lifecycle",
        TOKENS,
        SessionSettings("compact", "compact_clear"),
    ),
    SettingSpec("auto_continue", False, "lifecycle", session=CONTINUE),
    SettingSpec("continue_week_left_pct", 0, "lifecycle", _integer(0, 99), CONTINUE),
    SettingSpec(
        "pause_five_hour_pct",
        0,
        "lifecycle",
        PAUSE_PCT,
        CONTINUE,
        optional=True,
        clear_bypass=True,
    ),
    SettingSpec(
        "pause_weekly_pct",
        0,
        "lifecycle",
        PAUSE_PCT,
        CONTINUE,
        optional=True,
        clear_bypass=True,
    ),
    SettingSpec(
        "auto_reload",
        False,
        "lifecycle",
        session=_runner("reload", "Automatic reload needs"),
    ),
    SettingSpec(
        "auto_hibernate",
        False,
        "lifecycle",
        session=HIBERNATE,
        timer=lambda value: value,
    ),
    SettingSpec(
        "auto_hibernate_minutes",
        hibernate.DEFAULT_IDLE_MINUTES,
        "lifecycle",
        _integer(hibernate.MIN_IDLE_MINUTES, hibernate.MAX_IDLE_MINUTES),
        HIBERNATE,
    ),
    SettingSpec(
        "delegate_agy",
        True,
        "managers",
        session=_runner("delegate", "Delegating needs"),
    ),
    SettingSpec("delegate_models", {}, "managers", _delegate_models),
    SettingSpec("delegate_codebase_memory", False, "managers"),
    SettingSpec(
        "codebase_memory",
        True,
        "tools",
        session=_runner("codebase_memory", "Codebase memory needs"),
    ),
)
_POLICIES = (
    SettingSpec(
        "native_spawn",
        "allow",
        "managers",
        lambda: Annotated[
            native_spawn.Mode,
            pydantic.Field(
                description=(
                    "Control native subagents on supporting drivers, including Claude Agent, "
                    "Codex spawn_agent and Antigravity invoke_subagent and define_subagent. "
                    "Codex treats ask as off because it cannot prompt for each spawn."
                )
            ),
        ],
        SessionSettings("native_spawn", "native_spawn", after="push_native_spawn"),
    ),
    _manager("manager_start_session", "session_manager_start_settings"),
    _manager("manager_edit_peers"),
    _manager("manager_control_sessions"),
    _manager("manager_forget_sessions"),
)
_RESOURCES_AND_ALERTS = (
    _resource("mode", "alert", lambda: Literal["off", "alert", "auto_stop"]),
    _resource("warn_mem_pct", 15, _threshold(percent=True)),
    _resource("warn_swap_gib", 8, _threshold()),
    _resource("warn_load", 1.5, _threshold()),
    _resource("warn_rss_pct", 25, _threshold(percent=True)),
    _resource("warn_cpu_pct", 50, _threshold(percent=True)),
    _resource("critical_mem_pct", 5, _threshold(percent=True)),
    _resource("critical_swap_gib", 32, _threshold()),
    _resource("critical_load", 4, _threshold()),
    _resource("oom_kill", True),
    _resource("auto_stop", False),
    SettingSpec(
        "new_message_alert", False, "general", session=MESSAGE_ALERT, timer=bool
    ),
    SettingSpec(
        "new_message_alert_minutes", 5, "general", _alert_minutes, MESSAGE_ALERT
    ),
)
_CONTROLS = (
    SettingSpec(
        "guardrails",
        "off",
        "safety",
        _guardrail_mode,
        _runner("guardrail", "Guardrails need", after="push_guardrails"),
    ),
    SettingSpec(
        "rtk_filter", False, "tools", session=_runner("rtk", "RTK command filter needs")
    ),
    SettingSpec(
        "redirect_questions_to_manager",
        False,
        "managers",
        session=_runner("question_redirect", "Question redirect needs"),
    ),
    SettingSpec(
        "redirect_approvals_to_manager",
        False,
        "managers",
        session=_runner("approval_redirect", "Approval redirect needs"),
    ),
    SettingSpec(
        "cold_cache_guard",
        False,
        "lifecycle",
        session=_runner("cold_cache", "Cold-Cache Guard needs", locked=True),
    ),
    SettingSpec(
        "cold_cache_min_tokens", cold_cache.DEFAULT_MIN_TOKENS, "lifecycle", TOKENS
    ),
    SettingSpec(
        "cold_cache_idle_seconds",
        cold_cache.DEFAULT_IDLE_SECONDS,
        "lifecycle",
        _integer(cold_cache.MIN_IDLE_SECONDS, cold_cache.MAX_IDLE_SECONDS),
    ),
)

# Replay and multi-setting requests historically enumerate two blocks differently.
BOARD_SETTINGS = (*_GENERAL, *_POLICIES, *_RESOURCES_AND_ALERTS, *_CONTROLS)
_BOARD_FIELDS = (*_GENERAL, *_RESOURCES_AND_ALERTS, *_POLICIES, *_CONTROLS)
BY_KEY = {spec.key: spec for spec in BOARD_SETTINGS}
SESSION_GROUPS: dict[SessionSettings, list[SettingSpec]] = {}
for _spec in BOARD_SETTINGS:
    if _spec.session:
        SESSION_GROUPS.setdefault(_spec.session, []).append(_spec)
SESSION_EVENTS = {group.event_type: fields for group, fields in SESSION_GROUPS.items()}


# Preserve the session row's historical ordering around lifecycle state fields.
SESSION_DEFAULTS: dict[str, dict[str, None]] = {"preferences": {}}
for _group, _fields in SESSION_GROUPS.items():
    _slot = (
        _group.key
        if _group.key in {"compact", "continue", "reload", "hibernate", "message_alert"}
        else "preferences"
    )
    SESSION_DEFAULTS.setdefault(_slot, {}).update(
        dict.fromkeys(spec.key for spec in _fields)
    )


# These settings have dedicated operations for graph edits and per-driver policies.
CHILD = SessionSettings("child", "child", locked=True, strict=True)
CHILD_FIELDS = (
    SettingSpec(
        "title",
        None,
        "managers",
        lambda: pydantic.StrictStr | None,
        CHILD,
        optional=True,
        board_event=None,
    ),
    SettingSpec(
        "isolated", False, "managers", session=CHILD, optional=True, board_event=None
    ),
    SettingSpec(
        "notify_parent",
        False,
        "managers",
        session=CHILD,
        optional=True,
        board_event=None,
    ),
)


def child_values(event: dict, *, defaults: bool = False) -> dict:
    """Preserve historical boolean coercion for child creation and partial updates."""
    return {
        spec.key: bool(event.get(spec.key, spec.default))
        if spec.default is False
        else event.get(spec.key)
        for spec in CHILD_FIELDS
        if defaults or spec.key in event
    }


@cache
def native_policy_model() -> type[pydantic.BaseModel]:
    """Resolve the driver contract only after registration completes."""
    from flotilla.drivers.base import NativeAutoCompactMode

    return pydantic.create_model(
        "NativeAutoCompactRequest",
        __config__=pydantic.ConfigDict(extra="forbid"),
        mode=NativeAutoCompactMode,
        value=(
            pydantic.StrictInt
            | Annotated[pydantic.FiniteFloat, pydantic.Field(strict=True)]
            | None,
            None,
        ),
    )


NATIVE_GROUP = SessionSettings(
    "native_auto_compact", "native_auto_compact", locked=True, strict=True
)
NATIVE_POLICY = SettingSpec(
    "native_auto_compact",
    {"mode": "default"},
    "lifecycle",
    native_policy_model,
    NATIVE_GROUP,
    board_event="native_auto_compact_settings",
)
SETTINGS = (*BOARD_SETTINGS, *CHILD_FIELDS, NATIVE_POLICY)


def session_request(group: SessionSettings) -> type[pydantic.BaseModel]:
    """Build an override model where explicit null always means inherit."""
    return pydantic.create_model(
        "".join(part.title() for part in group.slug.split("-")) + "Request",
        __config__=pydantic.ConfigDict(extra="forbid") if group.strict else None,
        **{
            spec.key: (spec.type | None, None if spec.optional else ...)
            for spec in SESSION_GROUPS[group]
        },
    )


class _BoardRequest(pydantic.BaseModel):
    """Check consistency across multiple settings in a single request."""

    @pydantic.model_validator(mode="after")
    def consistent_resource_mode(self):
        """Reject contradictory resource_mode and legacy resource_auto_stop."""
        if (
            "resource_mode" in self.model_fields_set
            and "resource_auto_stop" in self.model_fields_set
            and (self.resource_mode == "auto_stop") != self.resource_auto_stop
        ):
            raise ValueError("resource_mode and resource_auto_stop conflict")
        return self


def board_request() -> type[pydantic.BaseModel]:
    """Build the board patch model from the same fields as replay."""
    return pydantic.create_model(
        "SettingsRequest",
        __base__=_BoardRequest,
        **{spec.key: (spec.type, spec.default) for spec in _BOARD_FIELDS},
    )


def apply_board_settings(server, updates: dict) -> None:
    """Persist validated changes before notifying each affected subsystem once."""
    actions = {}
    for key, value in updates.items():
        spec = BY_KEY[key]
        server.log.append({"type": BOARD_EVENT, "key": key, "value": value})
        action = spec.after or (spec.session and spec.session.after)
        if action:
            actions[action] = None
    for action in actions:
        if action != "resources":
            getattr(server, action)()
    if "resources" in actions:
        server.resources.apply_settings()
        server.oom.apply_settings()
