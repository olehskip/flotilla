"""The board tools, defined once for every driver: name, description, JSON schema, and a call answered by flotilla serve."""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from flotilla.drivers import DEFAULT_DRIVER, DELEGATE_DRIVERS
from flotilla.lifecycle.agents import EFFORTS
from flotilla.safety.guardrails import GUARDRAIL_MODES
from flotilla.sdk import LINE_LIMIT
from flotilla.telemetry.run_parsers import DEFAULT_PARSER, PARSERS
from flotilla.telemetry.watchers import KINDS as WATCH_KINDS

STRING = {"type": "string"}
NULLABLE_STRING = {"type": ["string", "null"]}
REQUIRED = object()
# Each tool: its description and its parameters, each with its JSON schema and its default (REQUIRED if none).
type Parameters = dict[str, tuple[dict, object]]
type ToolRegistry = dict[str, tuple[str, Parameters]]

_TEXT = (STRING, REQUIRED)
_OPTIONAL = (NULLABLE_STRING, None)
_TARGET = {"name": _TEXT}


def _flag():
    """Give each opt-in flag an independent schema."""
    return {"type": "boolean"}, False


def _nullable(kind="string", **schema):
    """Build a distinct mutable schema for each nullable argument."""
    return {"type": [kind, "null"], **schema}, None


LIST_OPTIONS: Parameters = {
    "all": _flag(),
    "limit": _nullable("integer", minimum=0, maximum=100),
}


_shared: ToolRegistry = {
    "whoami": (
        "Return your name, your summary (what you are responsible for) and the sessions you may message.",
        {},
    ),
    "worktree_create": (
        "Create a managed Git worktree owned by your session.",
        {"name": _TEXT, "base": _nullable(), "repo": _nullable()},
    ),
    "worktree_list": (
        "List your managed Git worktrees, optionally filtered by local repository.",
        {"repo": _nullable()},
    ),
    "worktree_remove": (
        "Remove an inactive worktree you own by its exact path or branch. Force allows discarding changes.",
        {"path_or_branch": _TEXT, "force": _flag()},
    ),
    "workspace_facts": (
        "List shared facts and shared starred files for the workspace(s) your session belongs to.",
        {"workspace": _OPTIONAL},
    ),
    "add_workspace_fact": (
        "Add a shared fact to a workspace your session belongs to, with an optional source reference.",
        {"text": _TEXT, "source": _OPTIONAL, "workspace": _OPTIONAL},
    ),
    "peers": (
        "List the sessions you may message, with their summaries, state and the open messages between you.",
        {},
    ),
    "tell": (
        "Send an FYI to a peer without a reply, or set require_ack=true for explicit confirmation.",
        {"to": _TEXT, "text": _TEXT, "require_ack": _flag()},
    ),
    "ask": (
        "Ask a peer session a question; it answers with answer(id, text).",
        {"to": _TEXT, "question": _TEXT},
    ),
    "answer": (
        "Answer a question by its message id. The answer satisfies the question and needs no acknowledgment.",
        {"id": _TEXT, "text": _TEXT},
    ),
    "ack": (
        "Confirm an explicit action request or accept an assignment by its message id.",
        {"id": _TEXT, "text": (STRING, "")},
    ),
    "refuse": (
        "Refuse a message or task by its id, saying why and which peer fits better if you know.",
        {"id": _TEXT, "reason": _TEXT},
    ),
    "inbox": (
        "List the open or overdue messages to you, oldest first, with their full texts.",
        {},
    ),
    "messages": (
        (
            "Query messages visible to you (your own or involving peers you can speak with), newest first, with optional sender, "
            "receiver, date range and pagination."
        ),
        {
            "sender": _nullable(),
            "receiver": _nullable(),
            "since": _nullable(),
            "until": _nullable(),
            "limit": ({"type": "integer"}, 50),
            "cursor": _nullable(),
        },
    ),
    "ask_user": (
        (
            'Ask your user a question that is not urgent and keep working: it returns {"id"} at once, and the answer reaches you '
            "later as a message from your user. Give options to offer choices, and multi to allow several."
        ),
        {
            "question": _TEXT,
            "options": _nullable("array", items=STRING),
            "multi": _flag(),
        },
    ),
    "dismiss_question": (
        "Dismiss your own open ask_user question when you no longer need an answer.",
        {"id": _TEXT, "reason": _OPTIONAL},
    ),
    "request_secret": (
        (
            'Request a sensitive credential, API key, token, or login from the user through a private board card. Returns {"id", '
            '"name", "label", "description", "env_var", "target_file", "state"} at once. The user enters the value on the board '
            "(never in chat or Telegram), and flotilla delivers only a mode 0600 file path and env_var name to load in your shell."
        ),
        {
            "name": _TEXT,
            "label": _TEXT,
            "description": _OPTIONAL,
            "env_var": _OPTIONAL,
            "target_file": _OPTIONAL,
        },
    ),
    "report_flotilla_bug": (
        "Report a Flotilla bug or UX gap directly to the board. Omit secrets.",
        {
            "summary": ({**STRING, "minLength": 1, "maxLength": 200}, REQUIRED),
            "details": ({**STRING, "minLength": 1, "maxLength": 4000}, REQUIRED),
            "severity": (
                {**STRING, "enum": ["low", "medium", "high", "critical"]},
                "medium",
            ),
            "repro": _nullable(maxLength=2000),
        },
    ),
    "alert_user": (
        (
            'Alert your user at once, on the board and on their phone through Telegram, and keep working: it returns {"id"} and '
            "expects no answer. Optional level: 'default' (default; popup auto-hides after 5 active seconds) or 'urgent' "
            "(stays visible until handled, for critical blockers, data loss risk, or host/production danger). "
            "Use it only when your user asked to be alerted or in a critical situation; ask questions with ask_user."
        ),
        {
            "text": _TEXT,
            "level": ({**STRING, "enum": ["default", "urgent"]}, "default"),
        },
    ),
    "track_run": (
        (
            "Track a detached job and alert on stalls or completion. The default parser (auto) accepts log growth "
            "or a live PID and recognizes common progress bars and pytest. FLOTILLA_PROGRESS and FLOTILLA_STATUS "
            "are optional. Choose progress to require a structured report within stall_minutes. Set telegram=true to "
            "request Telegram alerts even for short jobs."
        ),
        {
            "name": _TEXT,
            "log": _TEXT,
            "pid": _nullable("integer"),
            "stall_minutes": ({"type": "number", "exclusiveMinimum": 0, "default": 15}, 15),
            "parser": (
                {"type": "string", "enum": list(PARSERS), "default": DEFAULT_PARSER},
                DEFAULT_PARSER,
            ),
            "telegram": _flag(),
        },
    ),
    "untrack_run": (
        "Stop tracking a detached run of yours by its run id.",
        {"id": _TEXT},
    ),
    "runs": (
        (
            "List your active runs and five recent completions with latest progress. all=true gives full rows and all retained "
            "history. limit caps completions in either mode."
        ),
        LIST_OPTIONS,
    ),
    "watch": (
        (
            "Register a server-side watch with an optional bounded repeat count. max_minutes is required except for "
            "one-shot timer watches, which derive it from the target delay or timestamp. See the speaking contract "
            "for each kind's params."
        ),
        {
            "kind": ({"type": "string", "enum": list(WATCH_KINDS)}, REQUIRED),
            "max_minutes": _nullable("number", exclusiveMinimum=0, maximum=1440),
            "params": ({"type": "object"}, REQUIRED),
            "max_fires": ({"type": "integer", "minimum": 1, "maximum": 100}, 1),
        },
    ),
    "unwatch": ("Cancel an active watch of yours by ID.", {"id": _TEXT}),
    "watches": ("List your active watches and up to 20 recent terminal results.", {}),
    "processes": (
        (
            "Return this host's CPU and memory use, your own jobs (processes and containers, on this host and on hosts you reached "
            "with ssh, with host, age, CPU, memory, summary and whether they look forgotten) and the CPU and memory of those other "
            "hosts. Processes of no session are not listed."
        ),
        {},
    ),
    "describe_process": (
        (
            "Attach a one-line summary (what it is, why it runs) to a running process of yours and its tree; it shows on the board "
            "until the process ends. Calling it again replaces it; give host for a process on another machine (as the board lists "
            "it)."
        ),
        {
            "pid": ({"type": "integer"}, REQUIRED),
            "summary": _TEXT,
            "host": (STRING, None),
        },
    ),
    "delegate": (
        (
            "Start a subagent run on the board (acting as you with your flotilla tools). The default "
            "driver is Antigravity. An explicit model wins, followed by the caller's current model on the same driver, the board "
            "default for the target driver, then the driver's native default. Returns immediately unless wait_seconds is set."
        ),
        {
            "prompt": _TEXT,
            "driver": _nullable(
                description=f"Supported drivers: {', '.join(DELEGATE_DRIVERS)}"
            ),
            "model": _nullable(),
            "access": ({"type": ["string", "null"]}, "full"),
            "wait_seconds": _nullable("number"),
            "cwd": _nullable(),
            "worktree": ({"type": ["boolean", "string"]}, False),
            "timeout_minutes": _nullable("number"),
        },
    ),
    "delegate_result": (
        (
            "Return a delegate run's full final answer, status, tokens, duration, cost, context ({used, window, pct}, as a "
            "session's) and changed files; while it runs, its tokens, cost and context so far and its progress: latest ({ts, kind: "
            "tool, text or thinking, text: a one-line summary}), steps and updated. "
            "Use summary=true to omit the answer and changed files or tail=N to keep only the last N answer lines."
        ),
        {"id": _TEXT, "summary": _flag(), "tail": _nullable("integer", minimum=1)},
    ),
    "delegate_send": (
        (
            "Send a follow-up message to an existing delegate run (queuing it if still running, or resuming its conversation if "
            "finished); accepts optional wait_seconds and timeout_minutes."
        ),
        {
            "id": _TEXT,
            "text": _TEXT,
            "wait_seconds": _nullable("number"),
            "timeout_minutes": _nullable("number"),
        },
    ),
    "delegate_stop": (
        "Cancel an active delegate turn and stop that delegate run.",
        {"id": _TEXT},
    ),
    "delegates": (
        (
            "List your active delegates and five recent completions with tokens, cost and context. all=true gives full rows and all "
            "history. limit caps completions in either mode. Use delegate_result for answers."
        ),
        LIST_OPTIONS,
    ),
}
_manager_actions: ToolRegistry = {
    "start_session": (
        "Manager only: start a board worker or request approval according to the user's policy. Omit guardrails to inherit the board, or choose a mode at least as strict as your own.",
        {
            "name": _TEXT,
            "summary": _TEXT,
            "driver": (
                {"type": "string", "enum": list(DELEGATE_DRIVERS)},
                DEFAULT_DRIVER,
            ),
            "model": _OPTIONAL,
            "effort": _nullable(enum=[*EFFORTS, None]),
            "dir": _OPTIONAL,
            "repo": _OPTIONAL,
            "base": _OPTIONAL,
            "prompt": _OPTIONAL,
            "speaks_to": ({"type": "array", "items": STRING}, []),
            "workspace": _OPTIONAL,
            "guardrails": _nullable(enum=[*GUARDRAIL_MODES, None]),
        },
    ),
    "set_pair": (
        "Manager only: add or remove a direct in-scope speaking pair, preserving management authority.",
        {
            "a": _TEXT,
            "b": _TEXT,
            "action": ({"type": "string", "enum": ["add", "remove"]}, REQUIRED),
        },
    ),
    "forget_session": (
        "Manager only: forget a stopped managed session from the board without removing its files or worktree.",
        _TARGET.copy(),
    ),
}
_session_controls: ToolRegistry = {
    "compact_session": (
        "Manager only: run Safe compact or Safe clear on a managed SDK session, saving a snapshot first.",
        {
            "name": _TEXT,
            "prompt": _OPTIONAL,
            "mode": ({"type": "string", "enum": ["compact", "clear"]}, "compact"),
            "interrupt": _flag(),
        },
    ),
    "interrupt_session": (
        "Manager only: interrupt a running managed SDK session's current turn.",
        _TARGET.copy(),
    ),
    "reload_session": (
        "Manager only: reload a running managed SDK session to pick up updated prompts and code.",
        {**_TARGET, "interrupt": _flag()},
    ),
    "rename_session": (
        "Manager only: rename a managed session on the board and graph.json.",
        {**_TARGET, "new_name": _TEXT},
    ),
    "resume_session": (
        "Manager only: resume a stopped or hibernated managed SDK session.",
        _TARGET.copy(),
    ),
    "set_session_guardrails": (
        "Manager only: set a managed worker's guardrails at least as strict as your own (off < observe < ask).",
        {
            **_TARGET,
            "mode": ({"type": "string", "enum": list(GUARDRAIL_MODES)}, REQUIRED),
        },
    ),
    "set_session_model_effort": (
        "Manager only: update the model and/or effort of a running managed SDK session.",
        {
            "name": _TEXT,
            "model": _OPTIONAL,
            "effort": _nullable(enum=[*EFFORTS, None]),
            "interrupt": _flag(),
        },
    ),
    "set_session_summary": (
        "Manager only: set or clear the summary of a managed session.",
        {**_TARGET, "summary": _TEXT},
    ),
    "stop_session": (
        "Manager only: stop a running or hibernated managed SDK session.",
        _TARGET.copy(),
    ),
}
_manager_only: ToolRegistry = {
    "board": (
        (
            "Manager only: the board as flotilla board gives it (sessions, cards, open messages), limited to you and the sessions "
            "you manage (your graph.json pairs with Manages enabled, including your own * pair when enabled), their cards and the "
            "open messages that involve them."
        ),
        {},
    ),
    "workspaces": (
        (
            "Manager only: the workspaces holding a session you manage, each listing only the sessions you manage, with the user's "
            "notes (read-only)."
        ),
        {},
    ),
    "session": (
        (
            "Manager only: the board entry of a session you manage and a page of its chat (the user's messages to it, its replies, "
            "peer messages, tool calls), up to 200 items, with chat_from, the index of its first item. Give before (a chat index) "
            "to page back: the items just before it. Give q to search the whole chat instead: it returns the matches, newest first, "
            "each with its index, time, kind and a snippet."
        ),
        {
            "name": _TEXT,
            "chat_items": ({"type": "integer"}, 30),
            "before": _nullable("integer"),
            "q": _nullable(),
        },
    ),
    "task": (
        "Manager only: create a card and send it to a session you manage as a task.",
        {"to": _TEXT, "card_title": _TEXT, "text": _TEXT},
    ),
}
TOOLS = _shared | _manager_actions | _session_controls | _manager_only
SESSION_CONTROL_TOOLS = tuple(_session_controls)
MANAGER_ACTION_TOOLS = (*_manager_actions, *SESSION_CONTROL_TOOLS)
MANAGER_TOOLS = (*_manager_only, *MANAGER_ACTION_TOOLS)
DELEGATE_CONTROL_TOOLS = ("delegate", "delegate_send", "delegate_stop")
_DELEGATE_HIDDEN = (*DELEGATE_CONTROL_TOOLS, *MANAGER_ACTION_TOOLS)
_STRICT_ACTIONS = (*MANAGER_ACTION_TOOLS, "request_secret")
_STRICT_TOOLS = (*_STRICT_ACTIONS, "report_flotilla_bug", "watch", "unwatch", "watches")
# Parameters sent to flotilla serve under another name, as flotilla mcp sends them.
REQUEST_NAMES = {("ask", "question"): "text", ("refuse", "reason"): "text"}


@dataclass
class Tool:
    """One board tool as a driver offers it to its agent."""

    name: str
    description: str
    schema: dict

    async def call(
        self,
        serve_socket: Path,
        flotilla_id: str | None,
        args: dict,
        *,
        delegate_id: str | None = None,
    ) -> tuple[bool, str]:
        """Answer a call of the agent: (True, the JSON result) or (False, the refusal or failure)."""
        parameters = TOOLS[self.name][1]
        if args.keys() - parameters.keys():
            if self.name.startswith("worktree_"):
                return False, "invalid worktree arguments"
            if self.name in _STRICT_ACTIONS:
                return False, f"invalid {self.name} arguments"
            if self.schema.get("additionalProperties") is False:
                return False, "unknown tool arguments"
        sent = {
            REQUEST_NAMES.get((self.name, parameter), parameter): args.get(
                parameter, None if default is REQUIRED else default
            )
            for parameter, (_, default) in parameters.items()
            if not (
                self.name == "start_session"
                and parameter == "guardrails"
                and parameter not in args
            )
        }
        return await call_serve(
            serve_socket, flotilla_id, self.name, sent, delegate_id=delegate_id
        )


def tool(name: str) -> Tool:
    """Return the board tool name with its schema built from its parameters."""
    description, parameters = TOOLS[name]
    schema = {
        "type": "object",
        "properties": {parameter: kind for parameter, (kind, _) in parameters.items()},
        "required": [
            parameter
            for parameter, (_, default) in parameters.items()
            if default is REQUIRED
        ],
    }
    if name in _STRICT_TOOLS:
        schema["additionalProperties"] = False
    return Tool(name, description, schema)


def tool_names_for(role: str, *, delegate_id: str | None = None) -> list[str]:
    """List advertised names in registry order without constructing schemas."""
    return [
        name
        for name in (TOOLS if role == "manager" else _shared)
        if not delegate_id or name not in _DELEGATE_HIDDEN
    ]


def tools_for(role: str, *, delegate_id: str | None = None) -> list[Tool]:
    """Return the tools available to this session or delegate."""
    return [tool(name) for name in tool_names_for(role, delegate_id=delegate_id)]


async def call_serve(
    serve_socket: Path,
    flotilla_id: str | None,
    name: str,
    args: dict,
    *,
    delegate_id: str | None = None,
) -> tuple[bool, str]:
    """Send one tool call to flotilla serve as {"op": "sdk_tool", "id", "tool", "args"}; return (ok, its answer or refusal)."""
    request: dict = {"op": "sdk_tool", "id": flotilla_id, "tool": name, "args": args}
    if delegate_id:
        request["delegate"] = delegate_id
    try:
        reader, writer = await asyncio.open_unix_connection(
            serve_socket, limit=LINE_LIMIT
        )
    except OSError:
        return False, "flotilla serve is not running"
    writer.write(json.dumps(request).encode() + b"\n")
    await writer.drain()
    line = await reader.readline()
    writer.close()
    if not line:
        return False, "flotilla serve failed on this request"
    response = json.loads(line)
    if response["code"] != 0:
        return False, response["message"].removeprefix("refused: ")
    return True, response["message"]
