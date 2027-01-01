"""Validate and execute manager actions, with durable decisions and outcome delivery."""

import asyncio
import inspect
import logging
import uuid
from collections.abc import Callable as _Callable
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from typing import NamedTuple as _NamedTuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
)

from flotilla import control
from flotilla.coordination.graph import has_edge, is_pair, load_edges, pair_manages
from flotilla.coordination.tools import SESSION_CONTROL_TOOLS
from flotilla.drivers import DEFAULT_DRIVER, DELEGATE_DRIVERS, DRIVERS
from flotilla.lifecycle import worktrees
from flotilla.lifecycle.agents import EFFORTS, session_role
from flotilla.log import _optional
from flotilla.safety.guardrails import GuardrailMode
from flotilla.sdk import is_sdk
from flotilla.server import NAME, NAME_RULE
from flotilla.telemetry.alarm_base import seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

Mode = Literal["off", "ask", "on"]
Decision = Literal["allow", "deny"]
_EXPECTED = (control.Refused, control.Failed, worktrees.WorktreeError, OSError)
_FAILURE = "could not complete the manager action"
SETTINGS = {
    "session_start": "manager_start_session",
    "peer_graph": "manager_edit_peers",
    "session_control": "manager_control_sessions",
    "session_forget": "manager_forget_sessions",
}
DISABLED = {
    "session_start": "manager session creation is disabled",
    "peer_graph": "manager peer editing is disabled",
    "session_control": "manager session control is disabled",
    "session_forget": "manager session forgetting is disabled",
}
logger = logging.getLogger(__name__)


class StartInput(BaseModel):
    """Options for a manager-created, top-level worker."""

    model_config = ConfigDict(extra="forbid")
    name: StrictStr
    summary: StrictStr
    driver: Literal[DELEGATE_DRIVERS] = DEFAULT_DRIVER
    model: StrictStr | None = None
    effort: Literal[EFFORTS] | None = None
    dir: StrictStr | None = None
    repo: StrictStr | None = None
    base: StrictStr | None = None
    prompt: StrictStr | None = None
    speaks_to: list[StrictStr] = Field(default_factory=list)
    workspace: StrictStr | None = None
    guardrails: GuardrailMode | None = None


class PairInput(BaseModel):
    """One direct change to who may speak to whom."""

    model_config = ConfigDict(extra="forbid")
    a: StrictStr
    b: StrictStr
    action: Literal["add", "remove"]


class SessionNameInput(BaseModel):
    """Target a single managed session."""

    model_config = ConfigDict(extra="forbid")
    name: StrictStr


class CompactSessionInput(SessionNameInput):
    """Options for Safe compact or Safe clear on a managed SDK session."""

    prompt: StrictStr | None = None
    mode: Literal["compact", "clear"] = "compact"
    interrupt: StrictBool = False


class ReloadSessionInput(SessionNameInput):
    """Options for reloading a managed SDK session."""

    interrupt: StrictBool = False


class ModelEffortInput(SessionNameInput):
    """Options for updating model and/or effort on a managed SDK session."""

    model: StrictStr | None = None
    effort: Literal[EFFORTS] | None = None
    interrupt: StrictBool = False


class GuardrailsInput(SessionNameInput):
    """Set an explicit guardrail mode on a managed worker."""

    mode: GuardrailMode


class SummaryInput(SessionNameInput):
    """Options for setting or clearing a managed session's summary."""

    summary: StrictStr


class RenameSessionInput(SessionNameInput):
    """Options for renaming a managed session."""

    new_name: StrictStr


def _refuse_if(condition, reason):
    """Report the first failed manager precondition to the caller."""
    if condition:
        raise control.Refused(reason)


def manager_name(server: "Server", manager: str) -> str:
    """Resolve a stable, eligible manager identity."""
    name = server.log.name_of(manager)
    if name is None:
        raise control.Refused("the requesting manager is no longer on the board")
    session = server.log.board["sessions"][name]
    if session["role"] != "manager" or not is_sdk(session) or session.get("isolated"):
        raise control.Refused("the requesting session is no longer an eligible manager")
    return name


def mode_for(server: "Server", name: str, kind: str) -> Mode:
    """Resolve the action's effective board or session policy."""
    board = server.log.board
    key = SETTINGS[kind]
    return board["sessions"][name][key] or board["settings"][key]


def checked_input(tool: str, args: dict) -> dict:
    """Validate the entire MCP payload and reject unencodable strings."""
    prefix = f"invalid {tool} arguments:"
    try:
        values = INPUT_MODELS[tool].model_validate(args).model_dump()
    except ValidationError as error:
        issue = error.errors(include_url=False, include_input=False)[0]
        field = ".".join(str(item) for item in issue["loc"])
        raise control.Refused(
            f"{prefix} {field or 'request'} {issue['msg']}"
        ) from error
    for field, value in values.items():
        for item in value if isinstance(value, list) else (value,):
            if not isinstance(item, str):
                continue
            try:
                item.encode("utf-8")
            except UnicodeEncodeError as error:
                raise control.Refused(
                    f"{prefix} {field} must be valid Unicode text"
                ) from error
            _refuse_if("\0" in item, f"{prefix} {field} cannot contain a NUL character")
    return values


def workspace_id(server: "Server", value: str | None) -> str | None:
    """Resolve an exact workspace name or ID without changing membership."""
    if value is None:
        return None
    rows = server.log.board["workspaces"].values()
    matches = [row["id"] for row in rows if value in (row["id"], row["name"])]
    if len(matches) != 1:
        reason = "unknown" if not matches else "ambiguous"
        raise control.Refused(f"{reason} workspace {value}")
    return matches[0]


def session_names(server: "Server", ids: list[str]) -> list[str]:
    """Resolve approved endpoints without transferring authority to name reuses."""
    names = []
    for identity in ids:
        name = server.log.name_of(identity)
        if name is None:
            raise control.Refused("an approved peer is no longer on the board")
        names.append(name)
    return names


def check_start_peers(server: "Server", manager: str, peers: list[str]) -> list[str]:
    """Check all requested peers against the manager's current visible edges."""
    sessions = server.log.board["sessions"]
    edges = load_edges(server.config.home, sessions, write=False)
    identities = []
    for name in dict.fromkeys(peers):
        _refuse_if(name not in sessions, f"unknown session {name} in speaks_to")
        _refuse_if(
            name == manager or not has_edge(edges, manager, name, sessions),
            f"cannot add {name} in speaks_to",
        )
        identities.append(sessions[name]["id"])
    return identities


def _available(board, name, request_id=None, *, starting=False):
    """Check both active names and pending reservations."""
    _refuse_if(not NAME.fullmatch(name), NAME_RULE)
    _refuse_if(
        starting and session_role(name, "worker") != "worker",
        f"{name} is reserved for a manager session",
    )
    _refuse_if(name in board["sessions"], f"the name {name} is taken")
    for row in board["manager_actions"].values():
        if starting and row["id"] == request_id:
            continue
        if (
            row["kind"] == "session_start"
            and row["status"] in ("pending_approval", "starting")
            and row["input"]["name"] == name
        ):
            raise control.Refused(f"a start request already exists for {name}")


async def check_start(
    server: "Server", args: dict, request_id: str | None = None
) -> None:
    """Check current name, path and Git availability before approval or launch."""
    name = args["name"]
    _available(server.log.board, name, request_id, starting=True)
    directory, repo, base = args["dir"], args["repo"], args["base"]
    folder = Path(directory) if directory is not None else None
    _refuse_if(base is not None and repo is None, "base requires a Git repository")
    if repo is not None:
        await worktrees.check_creation(server, name, repo, base=base, folder=folder)
    elif folder is not None and not folder.is_dir():
        raise control.Refused(f"not a directory: {directory}")
    elif folder is None:
        target = server.config.home / "sessions" / name
        _refuse_if(
            target.exists() and not target.is_dir(), f"not a directory: {target}"
        )


def check_pair(server: "Server", manager: str, args: dict) -> tuple[bool, bool]:
    """Validate scope and return whether the edit changes a pair and its safe grant."""
    from flotilla.coordination.tool_ops import managed_sessions

    a, b = args["a"], args["b"]
    sessions = server.log.board["sessions"]
    _refuse_if(a == b, "a pair needs two different sessions")
    for name in (a, b):
        _refuse_if(not NAME.fullmatch(name), f"invalid peer session {name}")
        _refuse_if(name not in sessions, f"unknown session {name}")
        _refuse_if(
            sessions[name].get("isolated"),
            f"cannot edit a pair for isolated session {name}",
        )
    edges = load_edges(server.config.home, sessions, write=False)
    managed = {manager, *managed_sessions(server, manager, edges=edges)}
    _refuse_if(
        a not in managed or b not in managed,
        "both endpoints must be in your managed scope",
    )
    pair = next((edge for edge in edges if is_pair(edge, a, b)), None)
    remove = args["action"] == "remove"
    if remove == (pair is None):
        return False, False
    managers = [(x, y) for x, y in ((a, b), (b, a)) if sessions[x]["role"] == "manager"]
    if remove:
        _refuse_if(
            pair_manages(pair) and managers, "cannot remove an enabled management pair"
        )
        remaining = [edge for edge in edges if edge is not pair]
        if any(
            peer in managed_sessions(server, name, edges=remaining)
            for name, peer in managers
        ):
            raise control.Refused(
                "removing this pair would change management authority"
            )
        return True, False
    flags = {
        peer in managed_sessions(server, name, edges=edges) for name, peer in managers
    }
    _refuse_if(len(flags) > 1, "adding this pair would change management authority")
    return True, flags == {True}


def apply_pair(server: "Server", args: dict, changed: bool, manages: bool) -> dict:
    """Apply one validated direct graph edit with existing graph notices."""
    a, b, action = (args[key] for key in ("a", "b", "action"))
    if changed:
        if action == "add":
            control.add_pair(server, a, b, manages=manages)
        else:
            control.remove_pair(server, a, b)
    return {"status": "applied", "a": a, "b": b, "action": action, "changed": changed}


async def launch(
    server: "Server", name: str, row: dict, mode: Mode, request_id: str | None = None
) -> dict:
    """Start the worker under the manager's current name and record its lineage."""
    args = row["input"]
    peers = session_names(server, args["speaks_to"])
    check_start_peers(server, name, peers)
    workspace = args["workspace"]
    if workspace is not None and workspace not in server.log.board["workspaces"]:
        raise control.Refused("the requested workspace is no longer on the board")
    worker = args["name"]
    origin = {
        "session_id": row["manager"],
        "session_name": row["manager_name"],
        "mode": mode,
    }
    guardrails = args.get("guardrails")
    control.worker_guardrails(server.log.board, name, guardrails)
    with control.starting_guardrails(name, worker, guardrails):
        code, message = await server.new(
            worker,
            args["dir"],
            args["prompt"],
            args["model"] or DRIVERS[args["driver"]].DEFAULT_MODEL,
            args["effort"],
            speaks=[name, *peers],
            repo=args["repo"],
            role="worker",
            driver=args["driver"],
            summary=args["summary"],
            base=args["base"],
            started_by=origin,
            start_request_id=request_id,
            workspace=workspace,
        )
    if code == 2:
        raise control.Refused(message.removeprefix("refused: "))
    if code:
        raise control.Failed(message)
    result = {
        "status": "started",
        "name": worker,
        "session_id": server.log.board["sessions"][worker]["id"],
    }
    if guardrails is not None:
        mode = control.worker_guardrails(
            server.log.board, name, guardrails, launched=True
        )
        result["guardrails"] = await control.set_guardrails(server, worker, mode)
    return result


def prompt_preview(prompt: str | None) -> str | None:
    """Return a prompt capped at 240 characters with a trailing ellipsis."""
    return prompt if prompt is None or len(prompt) <= 240 else prompt[:239] + "…"


def redacted_control_input(args: dict) -> dict:
    """Redact prompts and internal identifiers from audits and alerts."""
    data = {
        key: value
        for key, value in args.items()
        if key not in ("prompt", "target_id", "tool")
    }
    if "prompt" in args:
        data["prompt_preview"] = prompt_preview(args["prompt"])
    return data


class _Target(_NamedTuple):
    """Validate lifecycle operations against the session resolved under the lock."""

    server: "Server"
    name: str
    session: dict
    manager: str

    def idle(self, allow_wake=False):
        server, name, session, _ = self
        if name in server.busy and not (allow_wake and server.busy[name] == "wake"):
            raise control.Refused(f"{name} is busy with a {server.busy[name]}")
        control._check_pending(server, name, session, waking=allow_wake)

    def running(self):
        _refuse_if(not self.session["running"], f"{self.name} is not running")

    def conversation(self):
        _refuse_if(
            self.server.log.session_ids.get(self.name) is None,
            f"{self.name} has no known conversation ID",
        )

    def confirm(self, args, message="confirm to interrupt its turn"):
        if (
            self.server.board_status(self.name, self.session) == "busy"
            and not args["interrupt"]
        ):
            raise control.Refused(f"{self.name} is busy; {message}")

    def capabilities(self):
        from flotilla.server import driver_capabilities

        return driver_capabilities(self.session["driver"])

    def guardrails(self, args):
        """Restrict overrides to managed workers and the manager's current authority."""
        _refuse_if(
            self.session["role"] != "worker", "guardrails require a managed worker"
        )
        control.worker_guardrails(self.server.log.board, self.manager, args["mode"])

    def summary(self, args):
        args["summary"] = control.summary_text(args["summary"])

    def rename(self, args):
        new_name = args["new_name"]
        _refuse_if(new_name == self.name, "new_name must differ from current name")
        _available(self.server.log.board, new_name)
        self.idle()

    def interrupt(self, _args):
        control.require_quiet(self.server, self.name)
        self.running()
        if not self.capabilities().get("interrupt", True):
            raise control.Refused(
                f"the {self.session['driver']} driver cannot interrupt turns"
            )

    def configure(self, args):
        model, effort = args["model"], args["effort"]
        _refuse_if(model is None and effort is None, "model or effort is required")
        _refuse_if(model is not None and not model.strip(), "empty model")
        caps = self.capabilities()
        for field, label in (("model", "models"), ("effort", "effort")):
            if args[field] is not None and not caps.get(f"set_{field}"):
                raise control.Refused(
                    f"the {self.session['driver']} driver cannot switch {label}"
                )
        self.running()
        if effort is not None:
            self.idle()
            self.confirm(args, "switch the effort with interrupt, or when it is idle")

    def reload(self, args):
        self.idle()
        self.running()
        self.confirm(args)
        self.conversation()

    def stop(self, _args):
        from flotilla.lifecycle.auto_hibernate import is_sleeping

        self.idle()
        _refuse_if(
            not self.session["running"] and not is_sleeping(self.session),
            f"{self.name} is not running",
        )

    def resume(self, _args):
        from flotilla.lifecycle.auto_hibernate import is_sleeping

        sleeping = self.session["id"] in self.server.wake_tasks or is_sleeping(
            self.session
        )
        self.idle(allow_wake=sleeping)
        if not sleeping:
            _refuse_if(self.session["running"], f"{self.name} is running")
            self.conversation()

    def compact(self, args):
        compact = args["mode"] == "compact"
        self.idle()
        caps = self.capabilities()
        if not caps.get("snapshots"):
            raise control.Refused(
                f"{self.name}: Safe compact is not available for driver {self.session['driver']}"
            )
        if compact and not caps.get("compact_clear"):
            raise control.Refused(
                f"{self.name}: Compact is not available for driver {self.session['driver']}"
            )
        self.running()
        self.confirm(args)

    def forget(self, _args):
        return control.check_forget(self.server, self.name, self.session)


async def _configure(server, name, args):
    """Apply changes in model-first order."""
    model, effort, interrupt = args["model"], args["effort"], args["interrupt"]
    if model is not None:
        await control.set_model(server, name, model)
    if effort is not None:
        await control.set_effort(server, name, effort, interrupt)
    return {key: args[key] for key in ("model", "effort") if args[key] is not None}


async def _compact(server, name, args):
    from flotilla.lifecycle import snapshots

    mode = args["mode"]
    message, version = await snapshots.safe_clear(
        server, name, args["prompt"], args["interrupt"], compact=mode == "compact"
    )
    return {"mode": mode, "snapshot": version, "message": message}


async def _resume(server, name, _args):
    return await control.resume(server, name)


class _Action(_NamedTuple):
    model: type[BaseModel]
    check: _Callable
    run: _Callable
    sdk: bool = True
    field: str | None = "message"
    policy: str = "session_control"


_ACTIONS = {
    "compact_session": _Action(
        CompactSessionInput, _Target.compact, _compact, field=None
    ),
    "forget_session": _Action(
        SessionNameInput,
        _Target.forget,
        lambda s, n, a: control.forget(s, n, expected_session_id=a.get("target_id")),
        sdk=False,
        policy="session_forget",
    ),
    "interrupt_session": _Action(
        SessionNameInput, _Target.interrupt, lambda s, n, a: control.interrupt(s, n)
    ),
    "reload_session": _Action(
        ReloadSessionInput,
        _Target.reload,
        lambda s, n, a: control.reload(s, n, interrupt=a["interrupt"]),
    ),
    "rename_session": _Action(
        RenameSessionInput,
        _Target.rename,
        lambda s, n, a: control.rename(s, n, a["new_name"]),
        sdk=False,
    ),
    "resume_session": _Action(SessionNameInput, _Target.resume, _resume),
    "set_session_guardrails": _Action(
        GuardrailsInput,
        _Target.guardrails,
        lambda s, n, a: control.set_guardrails(s, n, a["mode"]),
        field="guardrails",
    ),
    "set_session_model_effort": _Action(
        ModelEffortInput, _Target.configure, _configure, field=None
    ),
    "set_session_summary": _Action(
        SummaryInput,
        _Target.summary,
        lambda s, n, a: control.set_summary(s, n, a["summary"]),
        sdk=False,
        field="summary",
    ),
    "stop_session": _Action(
        SessionNameInput, _Target.stop, lambda s, n, a: control.stop(s, n)
    ),
}
SDK_ONLY_CONTROL_TOOLS = frozenset(
    tool for tool in SESSION_CONTROL_TOOLS if _ACTIONS[tool].sdk
)
INPUT_MODELS: dict[str, type[BaseModel]] = {
    "start_session": StartInput,
    "set_pair": PairInput,
    **{tool: spec.model for tool, spec in _ACTIONS.items()},
}


async def check_session_control(
    server: "Server", manager: str, tool: str, args: dict
) -> dict:
    """Check managed scope before applying any action-specific preconditions."""
    from flotilla.coordination.tool_ops import managed_sessions

    target = args["name"]
    session = server.log.board["sessions"].get(target)
    if session is None:
        raise control.Refused(f"unknown session {target}")
    _refuse_if(
        target not in managed_sessions(server, manager),
        f"{target} is not a session you manage",
    )
    _refuse_if(
        tool in SDK_ONLY_CONTROL_TOOLS and not is_sdk(session),
        f"{target} is not an SDK session",
    )
    if spec := _ACTIONS.get(tool):
        checked = spec.check(_Target(server, target, session, manager), args)
        if inspect.isawaitable(checked):
            await checked
            _refuse_if(
                target not in managed_sessions(server, manager),
                f"{target} is not a session you manage",
            )
    return session


async def run_session_control(
    server: "Server", tool: str, args: dict, *, target_id: str | None = None
) -> dict:
    """Execute one validated session-control tool with server.lock released."""
    name = args["name"]
    if tool not in _ACTIONS:
        tool = "compact_session"
    spec = _ACTIONS[tool]
    run_args = args if target_id is None else {**args, "target_id": target_id}
    value = await spec.run(server, name, run_args)
    result = {"status": "applied", "action": tool}
    if tool == "rename_session":
        result["old_name"], name = name, args["new_name"]
    result["name"] = name
    result.update({spec.field: value} if spec.field else value)
    return result


def session_control_audit_event(
    *,
    manager: str,
    manager_name: str,
    target: str,
    target_name: str,
    tool: str,
    mode: Literal["on", "ask"],
    request_id: str | None,
    args: dict,
    status: Literal["applied", "failed"],
    detail: str | None = None,
) -> dict:
    """Build a redacted audit event."""
    return {
        "type": "manager_session_control",
        "manager": manager,
        "manager_name": manager_name,
        "target": target,
        "target_name": target_name,
        "tool": tool,
        "mode": mode,
        "request_id": request_id,
        "input": redacted_control_input(args),
        "status": status,
        "detail": detail,
    }


def store_request(server: "Server", row: dict, data: dict, text: str) -> str:
    """Atomically store one approval and its redacted Bell card."""
    request_id = uuid.uuid4().hex
    alert_id = f"ua{server.log.made['user_alert'] + 1}"
    server.log.append_many(
        [
            {
                "type": "manager_action_requested",
                "id": request_id,
                "alert_id": alert_id,
                **row,
            },
            {
                "type": "user_alert",
                "id": alert_id,
                "kind": row["kind"],
                "session": row["manager"],
                "text": text,
                "data": {
                    "request_id": request_id,
                    "status": "pending_approval",
                    **data,
                },
            },
        ]
    )
    return request_id


def _enabled(server, name, kind):
    """Check policy again after validation that can yield control."""
    mode = mode_for(server, name, kind)
    if mode == "off":
        raise control.Refused(DISABLED[kind])
    return mode


def _start_options(server, name, args):
    """Pin peer and workspace identities and make paths absolute before approval."""
    args["summary"] = control.summary_text(args["summary"])
    _refuse_if(not args["summary"], "summary must not be empty")
    for field in ("model", "dir", "repo", "workspace"):
        _refuse_if(
            args[field] is not None and not args[field].strip(),
            f"{field} must not be empty",
        )
    try:
        paths = {
            key: str(control.absolute(server.config.home, args[key]))
            for key in ("dir", "repo")
            if args[key] is not None
        }
    except (ValueError, RuntimeError) as error:
        raise control.Refused(str(error)) from error
    return {
        **args,
        **paths,
        "speaks_to": check_start_peers(server, name, args["speaks_to"]),
        "workspace": workspace_id(server, args["workspace"]),
    }


def _policy_for(kind: str, tool: str) -> str:
    """Resolve the policy key governing this manager action."""
    if kind == "session_control" and tool in _ACTIONS:
        return _ACTIONS[tool].policy
    return kind


async def request(server: "Server", manager: str, tool: str, args: dict) -> dict:
    """Validate before approval, and either execute or return the durable request ID."""
    kind = {"start_session": "session_start", "set_pair": "peer_graph"}.get(
        tool, "session_control"
    )
    policy = _policy_for(kind, tool)
    async with server.lock:
        name = manager_name(server, manager)
        mode = _enabled(server, name, policy)
        args = checked_input(tool, args)
        row = {"kind": kind, "manager": manager, "manager_name": name}
        if kind == "peer_graph":
            changed, manages = check_pair(server, name, args)
            if not changed or mode == "on":
                return apply_pair(server, args, changed, manages)
            sessions = server.log.board["sessions"]
            row["input"] = {
                **args,
                "a_id": sessions[args["a"]]["id"],
                "b_id": sessions[args["b"]]["id"],
            }
            data = receipt = args
            text = f"{name} requested to {args['action']} a peer pair."
        elif kind == "session_start":
            row["input"] = _start_options(server, name, args)
            await check_start(server, row["input"])
            control.worker_guardrails(server.log.board, name, args["guardrails"])
            if _enabled(server, name, policy) == "on":
                return await launch(server, name, row, "on")
            data = redacted_control_input(args)
            receipt = {"name": args["name"]}
            text = f"{name} requested to start {args['name']}."
        else:
            session = await check_session_control(server, name, tool, args)
            target_id, target = session["id"], args["name"]
            mode = _enabled(server, name, policy)
            if mode == "ask":
                row["input"] = {"tool": tool, "target_id": target_id, **args}
                data = {"tool": tool, **redacted_control_input(args)}
                receipt = {"action": tool, "name": target}
                text = f"{name} requested {tool} on {target}."
        if kind != "session_control" or mode == "ask":
            request_id = store_request(server, row, data, text)
            return {"status": "pending_approval", "request_id": request_id, **receipt}

    return await _run_control(server, manager, name, target_id, tool, args)


def result_view(row: dict) -> dict:
    """Return a decision receipt without exposing the stored inputs."""
    return {
        "request_id": row["id"],
        "status": row["status"],
        **{field: row[field] for field in ("session_id", "detail") if field in row},
    }


def _terminal(row, **outcome):
    """Always resolve the original alert in the same batch as the outcome."""
    return [
        {"type": "manager_action_finished", "id": row["id"], **outcome},
        {"type": "user_alert_resolved", "id": row["alert_id"]},
    ]


def finish(server: "Server", row: dict, status: str, **result) -> None:
    """Record the terminal result and resolve its original alert together."""
    server.log.append_many(_terminal(row, status=status, **result))


def _detail(error, request_id):
    if isinstance(error, _EXPECTED):
        return str(error)
    logger.exception("manager action %s failed", request_id)
    return _FAILURE


def _control_events(audit, row, target, detail=None, result=None):
    """Build the audit and, for approvals, the receipt and alert resolution."""
    status = "applied" if detail is None else "failed"
    event = session_control_audit_event(
        **audit, target_name=target, status=status, detail=detail
    )
    if row is None:
        return [event]
    outcome = {"status": status}
    if detail is not None:
        outcome["detail"] = detail
    outcome["target_name"] = target
    if result is not None:
        outcome.update(_optional(result, "snapshot model effort summary"))
        if audit["tool"] == "rename_session":
            outcome["new_name"] = target
    return [event, *_terminal(row, **outcome)]


def _audit(manager, name, target_id, tool, args, request_id):
    """Pin audit identifiers for both failed preflight and completed controls."""
    return {
        "manager": manager,
        "manager_name": name,
        "target": target_id,
        "tool": tool,
        "mode": "on" if request_id is None else "ask",
        "request_id": request_id,
        "args": args,
    }


async def _run_control(
    server, manager, name, target_id, tool, args, row=None, request_id=None
):
    """Run outside the lifecycle lock and publish the audit and receipt together."""
    audit = _audit(manager, name, target_id, tool, args, request_id)
    target = args["name"]
    try:
        result = await run_session_control(server, tool, args, target_id=target_id)
        batch = _control_events(audit, row, result["name"], result=result)
    except Exception as error:
        if row is None:
            expected = isinstance(error, _EXPECTED)
            if not expected:
                logger.exception(
                    "manager session control %s on %s failed", tool, target
                )
            server.log.append(
                _control_events(
                    audit, row, target, str(error) if expected else _FAILURE
                )[0]
            )
            if expected:
                raise
            raise control.Failed(_FAILURE)
        batch = _control_events(audit, row, target, _detail(error, request_id))
    if row is None:
        server.log.append(batch[0])
        return result
    async with server.lock:
        server.log.append_many(batch)


async def execute_session_control(server: "Server", request_id: str) -> None:
    """Resolve identities and recheck scope before releasing the lock for execution."""
    async with server.lock:
        row = server.log.board["manager_actions"][request_id]
        args = row["input"].copy()
        tool, target_id = args.pop("tool"), args.pop("target_id")
        manager, name = row["manager"], row["manager_name"]
        try:
            name = manager_name(server, manager)
            policy = _policy_for("session_control", tool)
            _enabled(server, name, policy)
            resolved = server.log.name_of(target_id)
            if resolved is None:
                raise control.Refused("the target session is no longer on the board")
            args["name"] = resolved
            await check_session_control(server, name, tool, args)
            _enabled(server, name, policy)
        except Exception as error:  # noqa: BLE001 - _detail logs unexpected failures
            audit = _audit(manager, name, target_id, tool, args, request_id)
            server.log.append_many(
                _control_events(audit, row, args["name"], _detail(error, request_id))
            )
            return
    await _run_control(server, manager, name, target_id, tool, args, row, request_id)


async def execute(server: "Server", request_id: str) -> None:
    """Execute a claimed task under the existing lifecycle lock."""
    row = server.log.board["manager_actions"][request_id]
    if row["kind"] == "session_control":
        await execute_session_control(server, request_id)
        return
    async with server.lock:
        row = server.log.board["manager_actions"][request_id]
        try:
            name = manager_name(server, row["manager"])
            _enabled(server, name, row["kind"])
            args = row["input"]
            if row["kind"] == "session_start":
                await check_start(server, args, request_id)
                _enabled(server, name, row["kind"])
                result = await launch(server, name, row, "ask", request_id)
                outcome = {"status": "started", "session_id": result["session_id"]}
            else:
                a, b = session_names(server, [args["a_id"], args["b_id"]])
                resolved = {**args, "a": a, "b": b}
                apply_pair(server, resolved, *check_pair(server, name, resolved))
                outcome = {"status": "applied", "a": a, "b": b}
        except Exception as error:  # noqa: BLE001 - _detail logs unexpected failures
            outcome = {"status": "failed", "detail": _detail(error, request_id)}
        finish(server, row, **outcome)


def schedule(server: "Server", request_id: str) -> None:
    """Keep a claimed action alive after its HTTP or Telegram caller returns."""
    task = asyncio.create_task(execute(server, request_id))
    server.manager_action_tasks[request_id] = task
    server.tasks.add(task)
    task.add_done_callback(server.tasks.discard)
    task.add_done_callback(lambda _: server.manager_action_tasks.pop(request_id, None))


def decided_view(row: dict, decision: Decision) -> dict | None:
    """Return a claimed request's receipt or refuse an opposite decision."""
    if "decision" not in row:
        return None
    _refuse_if(
        row["decision"] != decision, "this request already has a different decision"
    )
    return result_view(row)


async def decide(server: "Server", request_id: str, decision: Decision) -> dict:
    """Claim the first authenticated decision and return immediately."""
    row = server.log.board["manager_actions"].get(request_id)
    if row is None:
        raise control.Unknown(f"unknown manager action {request_id}")
    if receipt := decided_view(row, decision):
        return receipt
    async with server.lock:
        if receipt := decided_view(row, decision):
            return receipt
        decided = {
            "type": "manager_action_decided",
            "id": request_id,
            "decision": decision,
        }
        alert = server.log.board["user_alerts"].get(row["alert_id"])
        events = [decided, *seen_events(alert)]
        if decision == "deny":
            events.extend(_terminal(row, status="denied"))
        server.log.append_many(events)
        if decision == "allow":
            schedule(server, request_id)
        return result_view(row)


async def advance(server: "Server") -> None:
    """Recover claimed requests and deliver terminal notices by stable manager ID."""
    for row in list(server.log.board["manager_actions"].values()):
        status = row["status"]
        if status == "pending_approval" or row.get("notified"):
            continue
        if status == "starting":
            if row["id"] not in server.manager_action_tasks:
                if row["kind"] == "peer_graph":
                    schedule(server, row["id"])
                elif row["kind"] == "session_control":
                    finish(
                        server,
                        row,
                        "failed",
                        detail="control action was interrupted before completion",
                    )
                elif created := row.get("created_session_id"):
                    finish(server, row, "started", session_id=created)
                else:
                    finish(
                        server,
                        row,
                        "failed",
                        detail="startup was interrupted before the session was recorded",
                    )
            continue
        name = server.log.name_of(row["manager"])
        if name is None:
            continue
        args = row["input"]
        meta = {"kind": row["kind"], "status": status, "request_id": row["id"]}
        if row["kind"] == "session_start":
            meta["name"] = args["name"]
            text = f"Session start request for {args['name']}: {status}."
        elif row["kind"] == "session_control":
            tool = args["tool"]
            target = row.get("target_name", args["name"])
            meta.update(action=tool, name=target)
            text = f"Session control request {tool} on {target}: {status}."
        else:
            a, b = row.get("a", args["a"]), row.get("b", args["b"])
            meta.update(a=a, b=b, action=args["action"])
            text = f"Peer pair request to {args['action']} {a} and {b}: {status}."
        if row.get("detail"):
            text += f" {row['detail']}"
        if await server.push_peer(name, escape(text, quote=False), meta):
            server.log.append({"type": "manager_action_notified", "id": row["id"]})
