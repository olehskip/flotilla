"""Board tools for SDK sessions: dispatch tool calls made over the socket by FLOTILLA_ID."""

import asyncio
import json
from contextlib import nullcontext, suppress
from inspect import isawaitable as _isawaitable
from pathlib import Path

from flotilla import control
from flotilla.coordination import approvals, bug_reports, questions, workspaces
from flotilla.coordination.delegates import (
    DEFAULT_ACCESS,
    DELEGATE_QUESTION_REFUSAL,
    MAX_TIMEOUT_MINUTES,
    PROMPT_HEAD_CHARS,
    default_timeout_seconds,
    delegate_enabled,
    delegate_identity,
    delegate_transcript_answer,
    max_wait_seconds,
)
from flotilla.coordination.graph import ANY, load_edges, pair_manages, speaks_to
from flotilla.coordination.interactive_requests import (
    optional_fields,
    stopping_sessions,
)
from flotilla.coordination.messages import (
    board_items,
    filter_messages,
    flotilla_items,
    involves,
)
from flotilla.coordination.say import add_card, reply, say
from flotilla.coordination.tool_results import bound_result, unknown_tool
from flotilla.coordination.tools import (
    DELEGATE_CONTROL_TOOLS,
    MANAGER_ACTION_TOOLS,
    MANAGER_TOOLS,
    TOOLS,
)
from flotilla.lifecycle import worktrees
from flotilla.lifecycle.auto_hibernate import is_sleeping
from flotilla.log import _pick, flotilla_code, now_ts
from flotilla.safety import secret_requests
from flotilla.sdk import (
    delegate_send_snapshot,
    fail_delegate_launch,
    is_sdk,
    runner_call,
)
from flotilla.server import Server
from flotilla.telemetry import processes, remote_processes, runs
from flotilla.telemetry.run_parsers import DEFAULT_PARSER
from flotilla.telemetry.watchers import InvalidWatch, UnavailableWatch, UnknownWatch

NOT_A_SESSION = "not a flotilla session"
OPEN = ("open", "overdue")
MAX_CHAT_ITEMS = 200
# The kind each message tool sends; the reply tools name the message they answer.
SAY_KINDS = {"tell": "info", "ask": "ask", "task": "task"}
REPLY_KINDS = {"answer": "answer", "ack": "ack", "refuse": "refuse"}


async def call_sdk_tool(server: Server, request: dict) -> tuple[int, str]:
    """Answer a board tool call of an SDK session's runner or MCP tool server, naming its session by FLOTILLA_ID."""
    name = server.log.name_of(request["id"]) if request.get("id") else None
    if name is None or not is_sdk(server.log.board["sessions"][name]):
        return 2, NOT_A_SESSION
    code, message = await answer_tool(server, name, request)
    return code, await bound_result(
        server.config.state,
        request["id"],
        request["tool"],
        message,
        server.tool_output_cap,
    )


_WORKTREE_ARGS = {
    name: params.keys()
    for name, (_, params) in TOOLS.items()
    if name.startswith("worktree_")
}
_SECRET_FIELDS = tuple(TOOLS["request_secret"][1])
_WATCH_ERRORS = (InvalidWatch, UnavailableWatch, UnknownWatch)
_PUBLIC_ERRORS = {
    **dict.fromkeys(_WORKTREE_ARGS, (worktrees.WorktreeError, OSError)),
    **dict.fromkeys(("watch", "unwatch", "watches"), _WATCH_ERRORS),
    **dict.fromkeys(
        ("track_run", "untrack_run", "run_status", "run_dependency"),
        (control.Refused, ValueError),
    ),
    **dict.fromkeys(
        (
            "messages",
            "ask_user",
            "dismiss_question",
            "alert_user",
            "report_flotilla_bug",
            "request_secret",
            "describe_process",
        ),
        (control.Refused,),
    ),
}
_FORMATTED = {
    "session",
    "workspace_facts",
    "add_workspace_fact",
    "delegate_result",
    *DELEGATE_CONTROL_TOOLS,
}


def _owned_delegate(board, session, run_id):
    """Look up a delegate only within its owning session."""
    row = board["delegates"].get(run_id)
    return row if row is not None and row["session"] == session["id"] else None


async def answer_tool(server: Server, name: str, request: dict) -> tuple[int, str]:
    """Authorize a tool call and return its exit code and JSON or refusal."""
    tool, args = request["tool"], request["args"]
    board = server.log.board
    session = board["sessions"][name]
    delegate = None
    if (run_id := request.get("delegate")) is not None:
        if (
            not isinstance(run_id, str)
            or not run_id
            or (delegate := _owned_delegate(board, session, run_id)) is None
        ):
            return 2, "unknown delegate"
        if tool == "ask_user":
            return 2, DELEGATE_QUESTION_REFUSAL
        if tool == "dismiss_question":
            return 2, "delegates cannot dismiss questions"
        if tool in DELEGATE_CONTROL_TOOLS:
            return 2, "delegates cannot start, resume, or stop delegates"
    if tool in MANAGER_TOOLS and session["role"] != "manager":
        return 2, f"{tool} is for the manager only"
    if tool in MANAGER_ACTION_TOOLS:
        from flotilla.coordination import manager_actions

        if delegate is not None:
            actions = {
                "start_session": "start sessions",
                "set_pair": "edit peers",
                "forget_session": "forget sessions",
            }
            return 2, f"delegates cannot {actions.get(tool, 'control sessions')}"
        try:
            return 0, json.dumps(
                await manager_actions.request(server, session["id"], tool, args)
            )
        except (control.Refused, worktrees.WorktreeError, OSError) as refusal:
            return 2, str(refusal)
        except control.Failed as failure:
            return 1, str(failure)
    if tool in ("session", "task"):
        target = args["name"] if tool == "session" else args["to"]
        if target in board["sessions"] and target not in managed_sessions(server, name):
            return 2, f"{target} is not a session you manage"
    if tool in SAY_KINDS or tool in REPLY_KINDS:
        stopping = stopping_sessions(server)
        async with server.lock:
            return await send(server, name, tool, args, stopping)
    if tool in ("runs", "delegates"):
        full, limit = args.get("all", False), args.get("limit")
        if not isinstance(full, bool):
            return 2, "all must be a boolean"
        if limit is not None and (type(limit) is not int or not 0 <= limit <= 100):
            return 2, "limit must be an integer from 0 to 100"
        listing = runs.runs_for_session if tool == "runs" else list_delegates
        return 0, json.dumps(
            listing(
                server,
                name,
                full=full,
                limit=5 if limit is None and not full else limit,
            )
        )

    operations = {
        "identity": lambda: {"name": name, "role": session["role"]},
        "whoami": lambda: whoami(server, name, delegate=delegate),
        "peers": lambda: peers(server, name),
        "inbox": lambda: inbox(server, name),
        "processes": lambda: processes.processes_tool(server, name),
        "workspaces": lambda: managed_workspaces(server, name),
        "board": lambda: managed_board(server, name),
        "workspace_facts": lambda: call_workspace_facts(server, session, args),
        "add_workspace_fact": lambda: call_add_workspace_fact(
            server, name, session, delegate, args
        ),
        "session": lambda: session_view(
            server, args["name"], args["chat_items"], args.get("before"), args.get("q")
        ),
        "delegate": lambda: call_delegate(server, name, args),
        "delegate_send": lambda: call_delegate_send(server, name, args),
        "delegate_result": lambda: call_delegate_result(
            server,
            name,
            args["id"],
            summary=args.get("summary", False),
            tail=args.get("tail"),
        ),
        "delegate_stop": lambda: call_delegate_stop(server, name, args["id"]),
        "messages": lambda: query_messages(server, name, args),
        "ask_user": lambda: questions.ask_or_route(
            server, name, args["question"], args["options"], args["multi"]
        ),
        "dismiss_question": lambda: questions.dismiss_by_session(
            server, name, args.get("id"), args.get("reason")
        ),
        "report_flotilla_bug": lambda: bug_reports.report(server, name, args),
        "alert_user": lambda: {
            "id": questions.alert(server, name, args["text"], args.get("level"))
        },
        "request_secret": lambda: _secret(server, name, delegate, args),
        "watch": lambda: server.watchers.create(session["id"], args),
        "unwatch": lambda: server.watchers.cancel(args.get("id"), session["id"]),
        "watches": lambda: server.watchers.list(session["id"]),
        "track_run": lambda: _track(server, name, args),
        "run_dependency": lambda: runs.run_dependency(
            server, args.get("id"), session["id"]
        ),
        "run_status": lambda: runs.report_status(
            server,
            args.get("id"),
            args.get("status"),
            session["id"],
            supervisor_pid=args.get("supervisor_pid"),
        ),
        "untrack_run": lambda: {
            "id": runs.untrack_run(server, name, args["id"]),
            "untracked": True,
        },
        "describe_process": lambda: _describe(server, name, args),
    }
    if tool in _WORKTREE_ARGS:
        operations[tool] = lambda: call_worktree(server, session, delegate, tool, args)
    if tool not in operations:
        return 2, unknown_tool(tool)
    lock = (
        server.lock
        if tool in ("dismiss_question", "unwatch", "untrack_run", "run_status")
        else nullcontext()
    )
    try:
        async with lock:
            result = operations[tool]()
            if _isawaitable(result):
                result = await result
    except _PUBLIC_ERRORS.get(tool, ()) as refusal:
        return 2, str(refusal)
    if tool in _FORMATTED:
        return result
    return 0, json.dumps(result, indent=1 if tool == "board" else None)


async def _secret(server, name, delegate, args):
    """Validate secret requests before taking the board lock."""
    if delegate is not None and delegate["access"] == "read":
        raise control.Refused("read-only delegates cannot request secrets")
    if not isinstance(args, dict) or args.keys() - _SECRET_FIELDS:
        raise control.Refused("invalid request_secret arguments")
    async with server.lock:
        return secret_requests.request_secret(
            server, name, *(args.get(key) for key in _SECRET_FIELDS)
        )


async def _track(server, name, args):
    """Validate the notification flag and return the new run id."""
    telegram = args.get("telegram", False)
    if not isinstance(telegram, bool):
        raise control.Refused("telegram must be a boolean")
    run_id = await runs.track_run(
        server,
        name,
        args["name"],
        args["log"],
        args.get("pid"),
        args.get("stall_minutes", 15),
        telegram,
        args.get("parser", DEFAULT_PARSER),
        unit=args.get("unit"),
        supervised=args.get("supervised", False),
    )
    return {"id": run_id}


def _describe(server, name, args):
    """Route a description to the host running the process."""
    if args.get("host"):
        return remote_processes.describe_remote(
            server, name, args["host"], args["pid"], args["summary"]
        )
    return processes.describe_process(server, name, args["pid"], args["summary"])


def query_messages(server: Server, name: str, args: dict) -> dict:
    """Return a filtered, paginated page of messages visible to session name."""
    board, observed, flotilla, user = server.log.snapshot()
    edges = load_edges(server.config.home)
    sessions = board["sessions"]
    items = board_items(
        observed,
        flotilla,
        user,
        sessions,
        edges,
        now_ts(),
        closed=board["closed_messages"],
        redelivered=board["redelivered"],
    )
    try:
        scope = (
            {name, *managed_sessions(server, name)}
            if sessions[name]["role"] == "manager"
            else None
        )
        return filter_messages(items, name, edges, sessions, args, scope)
    except ValueError as error:
        raise control.Refused(str(error)) from error


def _escalate(server, args, routed, escalate, key):
    """Escalate a manager's refusal of a routed question or permission request."""
    try:
        escalate(server, routed["id"], args["text"], by="manager", close_by="manager")
    except control.Refused as refusal:
        return 2, f"refused: {refusal}"
    return 0, json.dumps({"id": args["id"], "escalated": True, key: routed["id"]})


async def send(
    server: Server, name: str, tool: str, args: dict, stopping: frozenset[str]
) -> tuple[int, str]:
    """Route replies and send messages, creating a card for a task."""
    request = {"from": name, "card": None, "re": None}
    if tool in REPLY_KINDS:
        message = args["id"]
        board = server.log.board
        session = board["sessions"].get(name)
        approval = approvals.find_open_routed_approval(server, message)
        if (
            approval is not None
            and session is not None
            and approval.get("routed_to") == session["id"]
        ):
            if message in board["closed_messages"]:
                return 2, f"refused: {message} is closed"
            if tool == "ack":
                return (
                    2,
                    f"refused: {message} is a permission approval; use answer(id, text) or refuse(id, reason)",
                )
            if tool == "refuse":
                return _escalate(
                    server, args, approval, approvals.escalate, "approval_id"
                )
            return await approvals.answer_routed_approval(
                server, name, message, args["text"]
            )
        routed = (
            questions.find_open_routed_question(server, message)
            if tool != "ack"
            else None
        )
        if (
            tool == "refuse"
            and routed is not None
            and session is not None
            and routed.get("routed_to") == session["id"]
            and message not in board["closed_messages"]
        ):
            return _escalate(server, args, routed, questions.escalate, "question_id")
        request.update(kind=REPLY_KINDS[tool], re=message, text=args["text"])
        if tool == "answer":
            request["reply_required"] = False
        code, output = await reply(server, request, stopping)
        if (
            tool == "answer"
            and code == 0
            and routed is not None
            and questions.closed_reason(routed) is None
        ):
            manager = server.log.board["sessions"][name]
            questions.complete_manager_answer(
                server,
                routed["id"],
                manager["id"],
                name,
                args["text"],
                json.loads(output)["id"],
            )
        return code, output
    if tool == "tell":
        request["reply_required"] = args.get("require_ack", False)
        if not isinstance(request["reply_required"], bool):
            return 2, "require_ack must be a boolean"
    elif tool == "ask":
        request["reply_required"] = True
    elif tool == "task":
        _, request["card"] = await add_card(
            server, {"title": args["card_title"], "spec": None, "from": name}
        )
    request.update(to=args["to"], kind=SAY_KINDS[tool], text=args["text"])
    return await say(server, request, stopping)


def on_board(server: Server, names: list[str]) -> list[str]:
    """Return the names that are sessions on the board."""
    return [name for name in names if name in server.log.board["sessions"]]


def _memberships(board, session):
    """Select workspaces by stable session id."""
    return [
        ws for ws in board["workspaces"].values() if session["id"] in ws["sessions"]
    ]


def _matches(ws, target):
    """Match either a workspace id or its display name."""
    return isinstance(target, str) and target in (ws["id"], ws["name"])


async def whoami(server: Server, name: str, *, delegate: dict | None = None) -> dict:
    """Return the caller's identity and its visible managed checkouts."""
    board = server.log.board
    session = board["sessions"][name]
    visible = on_board(
        server, speaks_to(name, load_edges(server.config.home), board["sessions"])
    )
    cwd = (delegate or session).get("cwd" if delegate else "dir")
    current = worktrees.current(board, cwd)
    if delegate:
        current = server.pending_delegate_worktrees.get(delegate["id"], current)
    allowed_ids = {board["sessions"][peer]["id"] for peer in visible}
    if current and current["owner_session_id"] not in allowed_ids | {session["id"]}:
        current = None
    repo = current["repo"] if current else None
    if repo is None and cwd:
        with suppress(worktrees.WorktreeError):
            repo = await worktrees.repository(cwd)
    owned, siblings = [], []
    for row in board["worktrees"].values():
        owner = row["owner_session_id"]
        if owner == session["id"]:
            owned.append(row)
        elif (
            owner in allowed_ids
            and row["repo"] == repo
            and worktrees.active(board, row["path"])
        ):
            siblings.append(row)
    summaries = []
    for ws in _memberships(board, session):
        view = workspaces.workspace_view(board, ws)
        summaries.append(
            {
                "id": view["id"],
                "name": view["name"],
                "facts_count": len(view["facts"]),
                "starred_files_count": len(view["starred_files"]),
            }
        )
    return {
        "name": name,
        "summary": session["summary"],
        "speaks_to": visible,
        "worktree": {"current": current, "owned": owned, "siblings": siblings},
        "workspaces": summaries,
    }


def call_workspace_facts(server: Server, session: dict, args: dict) -> tuple[int, str]:
    """Return shared facts and files for workspaces containing session."""
    board = server.log.board
    fields = ("id", "name", "sessions", "facts", "starred_files")
    views = [
        workspaces.workspace_view(board, ws) for ws in _memberships(board, session)
    ]
    if (target := args.get("workspace")) is not None:
        views = [view for view in views if _matches(view, target)]
        if not views:
            return 2, f"you are not in workspace {target}"
    return 0, json.dumps(
        {"workspaces": [{key: view[key] for key in fields} for view in views]}
    )


def call_add_workspace_fact(
    server: Server, name: str, session: dict, delegate: dict | None, args: dict
) -> tuple[int, str]:
    """Add a shared fact to a workspace containing session."""
    if delegate is not None and delegate["access"] == "read":
        return 2, "read-only delegates cannot add workspace facts"
    members = _memberships(server.log.board, session)
    if (ref := args.get("workspace")) is None:
        if not members:
            return 2, "this session is not in any workspace"
        if len(members) > 1:
            return (
                2,
                "this session is in multiple workspaces; pass workspace id or name",
            )
        target = members[0]
    else:
        target = next((ws for ws in members if _matches(ws, ref)), None)
        if target is None:
            return 2, f"you are not in workspace {ref}"
    try:
        fact = workspaces.add_fact(
            server,
            target["id"],
            args.get("text"),
            args.get("source"),
            author_session=session["id"],
            author_name=name,
        )
    except control.Refused as refusal:
        return 2, str(refusal)
    return 0, json.dumps({"id": fact["id"], "workspace": target["id"], "fact": fact})


async def call_worktree(
    server: Server, session: dict, delegate: dict | None, tool: str, args: dict
) -> dict | list:
    """Dispatch one worktree operation within the caller's stable ownership."""
    if not isinstance(args, dict) or args.keys() - _WORKTREE_ARGS[tool]:
        raise worktrees.WorktreeError("invalid worktree arguments")
    if delegate and delegate["access"] == "read" and tool != "worktree_list":
        raise worktrees.WorktreeError("read-only delegates cannot change worktrees")
    cwd = (delegate or session).get("cwd" if delegate else "dir")
    repo = args.get("repo")
    if repo is not None and (
        not isinstance(repo, str) or not repo.strip() or "\0" in repo
    ):
        raise worktrees.WorktreeError("repo must be a local Git directory")
    if repo and cwd and not Path(repo).is_absolute() and not repo.startswith("~"):
        repo = str(Path(cwd) / repo)
    async with server.lock:
        owned = [
            row
            for row in server.log.board["worktrees"].values()
            if row["owner_session_id"] == session["id"]
        ]
        if tool == "worktree_list":
            identity = await worktrees.repository(repo) if repo is not None else None
            return [row for row in owned if identity is None or row["repo"] == identity]
        if tool == "worktree_create":
            if not (repo or cwd):
                raise worktrees.WorktreeError("a Git working directory is required")
            row = await worktrees.create(
                server,
                args.get("name"),
                repo or cwd,
                session["id"],
                base=args.get("base"),
                kind="delegate" if delegate else "session",
                delegate_id=delegate["id"] if delegate else None,
            )
            server.log.append(worktrees.created(row))
            return row
        target, force = args.get("path_or_branch"), args.get("force", False)
        if (
            not isinstance(target, str)
            or not target.strip()
            or "\0" in target
            or type(force) is not bool
        ):
            raise worktrees.WorktreeError(
                "expected an exact path or branch and a boolean force"
            )
        matches = [row for row in owned if target in (row["path"], row["branch"])]
        if len(matches) != 1:
            raise worktrees.WorktreeError("unknown or ambiguous owned worktree")
        return await worktrees.remove(server, matches[0], force=force, cwd=cwd)


def _open_messages(server):
    """Select open messages using current closure and redelivery state."""
    board = server.log.board
    items = flotilla_items(
        server.log.flotilla_messages,
        now_ts(),
        closed=board["closed_messages"],
        redelivered=board["redelivered"],
    )
    return [item for item in items if item["state"] in OPEN]


def peers(server: Server, name: str) -> list[dict]:
    """List visible peers with state and open message counts."""
    sessions = server.log.board["sessions"]
    edges = load_edges(server.config.home)
    items = _open_messages(server)
    found = []
    for peer in on_board(server, speaks_to(name, edges, sessions)):
        session = sessions[peer]
        state = "running" if session["running"] else "stopped"
        found.append(
            {
                "name": peer,
                "summary": session["summary"],
                "agent": session["agent"],
                "state": "sleeping" if is_sleeping(session) else state,
                "status": server.board_status(peer, session),
                "flotilla_code": flotilla_code(server.log.board, session),
                "open_from_me": sum(
                    (item["from"], item["to"]) == (name, peer) for item in items
                ),
                "open_to_me": sum(
                    (item["from"], item["to"]) == (peer, name) for item in items
                ),
            }
        )
    return found


def inbox(server: Server, name: str) -> list[dict]:
    """Return open messages to the caller, oldest first."""
    fields = ("id", "from", "kind", "card", "re", "text")
    return [
        {
            **{key: item[key] for key in fields},
            "ts": item["sent"],
            "state": item["state"],
        }
        for item in _open_messages(server)
        if item["to"] == name
    ]


def managed_sessions(
    server: Server, name: str, *, edges: list[list] | None = None
) -> list[str]:
    """Return managed peers, honoring explicit overrides and isolation."""
    sessions = server.log.board["sessions"]
    if sessions.get(name, {}).get("isolated"):
        return []
    direct = {}
    for pair in (
        edges if edges is not None else load_edges(server.config.home, sessions)
    ):
        a, b = pair[:2]
        if a == name:
            direct[b] = pair_manages(pair)
        elif b == name:
            direct[a] = pair_manages(pair)
    everyone = direct.get(ANY, False)
    return sorted(
        peer
        for peer in sessions
        if peer != name
        and not sessions[peer].get("isolated")
        and direct.get(peer, everyone)
    )


def managed_board(server: Server, name: str) -> dict:
    """Filter sessions, cards and open messages to the manager's scope."""
    scope = {name, *managed_sessions(server, name)}
    board = server.board()
    sessions = board["sessions"]
    isolated = {
        peer
        for peer, entry in sessions.items()
        if entry.get("isolated") and peer != name
    }
    return {
        "sessions": {peer: entry for peer, entry in sessions.items() if peer in scope},
        "cards": [
            card
            for card in board["cards"]
            if card["by"] in scope or card["owner"] in scope
        ],
        "messages": [
            item
            for item in _open_messages(server)
            if any(involves(item, each) for each in scope)
            and not any(involves(item, peer) for peer in isolated)
        ],
    }


def managed_workspaces(server: Server, name: str) -> list[dict]:
    """Restrict workspace membership and starred files to managed sessions."""
    managed = set(managed_sessions(server, name))
    found = []
    for workspace in workspaces.workspaces(server):
        listed = [each for each in workspace["sessions"] if each in managed]
        if listed:
            starred = [
                {**entry, "sessions": kept}
                for entry in workspace["starred_files"]
                if (kept := [s for s in entry["sessions"] if s in managed])
            ]
            found.append({**workspace, "sessions": listed, "starred_files": starred})
    return found


async def session_view(
    server: Server,
    name: str,
    chat_items: int,
    before: int | None = None,
    q: str | None = None,
) -> tuple[int, str]:
    """Show search matches or a page of chat, indexing without turn items."""
    entry = server.board()["sessions"].get(name)
    if entry is None:
        return 2, f"unknown session {name}"
    if q or before is not None:
        _, items, _, _, _ = await control.chat_items(server, name)
        items = [item for item in items if item["kind"] != "turn"]
        if q:
            return 0, json.dumps(
                {"name": name, **entry, "matches": control.search_items(items, q)}
            )
    limit = max(0, min(chat_items, MAX_CHAT_ITEMS))
    after = None
    if before is not None:
        end = max(0, min(before, len(items)))
        after = max(0, end - limit)
        limit = end - after
    chat = await control.chat(server, name, after, limit, turns=False)
    return 0, json.dumps(
        {"name": name, **entry, "chat": chat["items"], "chat_from": chat["from"]}
    )


def _timing(args):
    """Check optional wait and timeout values and convert them to seconds."""
    wait, timeout = args.get("wait_seconds"), args.get("timeout_minutes")
    if wait is not None:
        if isinstance(wait, bool) or not isinstance(wait, (int, float)):
            raise control.Refused("wait_seconds must be a number")
        limit = max_wait_seconds()
        if wait < 0 or wait > limit:
            raise control.Refused(f"wait_seconds must be between 0 and {limit:g}")
        wait = float(wait)
    if timeout is None:
        return wait, default_timeout_seconds()
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise control.Refused("timeout_minutes must be a number")
    if timeout <= 0 or timeout > MAX_TIMEOUT_MINUTES:
        raise control.Refused(
            f"timeout_minutes must be > 0 and <= {MAX_TIMEOUT_MINUTES}"
        )
    return wait, float(timeout) * 60


def _delegate_metrics(server, row):
    """Read context from the transcript and overlay live totals and progress while running."""
    from flotilla.lifecycle.doing import claude_context

    name = server.log.name_of(row["session"])
    session_id = server.log.session_ids.get(name) if name else None
    transcripts = server.transcripts.get(session_id) if session_id else None
    transcript = (
        transcripts.subagents.get(row["id"]) if transcripts is not None else None
    )
    tokens, cost, context = (
        dict(row.get("tokens") or {}),
        row.get("cost_usd"),
        row.get("context"),
    )
    progress = {}
    if transcript is not None:
        usage = transcript.usage
        if row["status"] == "running":
            result = usage.result()
            counts = result["tokens"]
            if any(counts.values()):
                live = {key: counts[key] for key in ("input", "output", "cache_read")}
                live["cache_write"] = (
                    counts["cache_write_5m"] + counts["cache_write_1h"]
                )
                tokens.update(
                    live, total=sum(live.values()) + (tokens.get("thought") or 0)
                )
                if result["cost_usd"] is not None:
                    cost = result["cost_usd"]
            if transcript.watch is not None:
                progress = transcript.watch.progress()
        latest = usage.reported_context or claude_context(usage.last_usage)
        if latest is not None:
            context = latest
    return tokens, cost, context, progress


def _delegate_worktree(server: Server, row: dict) -> dict:
    """Return managed metadata associated with this delegate launch."""
    managed = row.get("worktree") or server.pending_delegate_worktrees.get(row["id"])
    return {"worktree": managed, "branch": managed["branch"]} if managed else {}


def _delegate_summary(server, row):
    """Project identity, current usage and workspace for both result and list views."""
    tokens, cost, context, progress = _delegate_metrics(server, row)
    return {
        "id": row["id"],
        "status": row["status"],
        **delegate_identity(server.config.state, row),
        **optional_fields(row, "access cwd"),
        "duration": row.get("duration") or 0.0,
        "tokens": tokens,
        "cost_usd": cost,
        "context": context,
        **progress,
        **_delegate_worktree(server, row),
    }


def _delegate_result_payload(
    server: Server,
    caller_id: str,
    row: dict,
    *,
    summary: bool = False,
    tail: int | None = None,
) -> dict:
    """Build a delegate result, loading the answer only when requested."""
    payload = _delegate_summary(server, row)
    if row.get("error") or row["status"] == "stopped":
        payload["error"] = row.get("error")
    if summary:
        return payload
    answer = delegate_transcript_answer(server.config.state, caller_id, row["id"]) or str(
        row.get("answer_head") or ""
    )
    payload["answer"] = (
        answer if tail is None else "\n".join(answer.splitlines()[-tail:])
    )
    payload["files_changed"] = list(row.get("files_changed") or ())
    if "worktree" in payload and row["status"] != "running":
        payload["changed_files"] = payload["files_changed"]
    return payload


async def _wait_for_delegate_turn(server, caller_id, run_id, wait_sec):
    """Wait for a turn if requested, then return a running summary or final result."""
    row = server.log.board["delegates"][run_id]
    if wait_sec is not None and not wait_sec <= 0 and row["status"] == "running":
        waiter = server.delegate_waiters.get(run_id)
        if waiter is None:
            waiter = server.delegate_waiters[run_id] = asyncio.Event()
        with suppress(TimeoutError):
            await asyncio.wait_for(waiter.wait(), timeout=wait_sec)
        row = server.log.board["delegates"].get(run_id, row)
    if row["status"] != "running":
        return _delegate_result_payload(server, caller_id, row)
    return {
        "id": run_id,
        "status": "running",
        "agent": row["agent"],
        "model": row.get("model"),
        "access": row.get("access"),
        "cwd": row.get("cwd"),
        **_delegate_worktree(server, row),
    }


async def call_delegate(server: Server, name: str, args: dict) -> tuple[int, str]:
    """Start a delegate run for the calling session."""
    try:
        wait, timeout = _timing(args)
        cwd = args.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise control.Refused("cwd is required")
        created = await control.start_delegate(
            server,
            name,
            prompt=args.get("prompt") or "",
            driver=args.get("driver"),
            model=args.get("model"),
            access=args.get("access") or DEFAULT_ACCESS,
            cwd=cwd or None,
            worktree=args.get("worktree", False),
            timeout_seconds=timeout,
            started_by="agent",
            notify_session=True,
            call_runner=runner_call,
        )
        caller_id = server.log.board["delegates"][created["id"]]["session"]
    except control.Refused as refusal:
        return 2, str(refusal)
    return 0, json.dumps(
        await _wait_for_delegate_turn(server, caller_id, created["id"], wait)
    )


def _runner_error(response, name, op):
    """Translate a missing or negative runner acknowledgement."""
    if response is None:
        return f"the runner of {name} is not reachable"
    if not response.get("ok"):
        return str(response.get("error") or f"{op} failed")
    return None


async def call_delegate_send(server: Server, name: str, args: dict) -> tuple[int, str]:
    """Send a follow-up prompt and roll back its turn if the runner refuses."""
    try:
        run_id, text = args.get("id") or "", args.get("text") or ""
        if not isinstance(text, str) or not text.strip():
            raise control.Refused("text must be a non-empty string")
        wait, timeout = _timing(args)
        async with server.lock:
            board = server.log.board
            session = board["sessions"][name]
            if not delegate_enabled(board, session):
                raise control.Refused(
                    "delegating is off for this session (board Settings)"
                )
            row = _owned_delegate(board, session, run_id)
            if row is None:
                raise control.Refused(f"unknown delegate {run_id}")
            if not is_sdk(session) or not session.get("running"):
                raise control.Refused(f"{name} is not running")
            control.require_runner_available(server, name, session)
            await control.require_delegate_worktree(server, session, row)
            caller_id = session["id"]
            prev_state = delegate_send_snapshot(row)
            prev_seq = server.delegate_turn_seqs.get(run_id)
            next_seq = max(prev_seq or 0, row.get("turns") or 0) + 1
            server.delegate_turn_seqs[run_id] = next_seq
            server.delegate_waiters.setdefault(run_id, asyncio.Event())
            server.log.append(
                {
                    "type": "delegate_send",
                    "id": run_id,
                    "prompt_head": text[:PROMPT_HEAD_CHARS],
                }
            )
            link = server.link(name)
            if link is not None and run_id not in link.running_delegates:
                link.running_delegates.append(run_id)
        payload = {
            "op": "delegate_send",
            "id": run_id,
            "text": text,
            "timeout_seconds": timeout,
            "turn_seq": next_seq,
        }
        err = _runner_error(
            await runner_call(server, session, payload), name, "delegate_send"
        )
        if err is not None:
            fail_delegate_launch(
                server,
                name,
                session,
                run_id,
                err,
                prev_state=prev_state,
                prev_turn_seq=prev_seq,
                turn_seq=next_seq,
            )
            raise control.Refused(err)
    except control.Refused as refusal:
        return 2, str(refusal)
    return 0, json.dumps(await _wait_for_delegate_turn(server, caller_id, run_id, wait))


def call_delegate_result(
    server: Server,
    name: str,
    run_id: str,
    *,
    summary: bool = False,
    tail: int | None = None,
) -> tuple[int, str]:
    """Return the requested result for a delegate owned by the caller."""
    session = server.log.board["sessions"][name]
    row = _owned_delegate(server.log.board, session, run_id)
    if row is None:
        return 2, f"unknown delegate {run_id}"
    if not isinstance(summary, bool):
        return 2, "summary must be a boolean"
    if tail is not None and (type(tail) is not int or tail < 1):
        return 2, "tail must be a positive integer"
    if summary and tail is not None:
        return 2, "summary and tail are mutually exclusive"
    payload = _delegate_result_payload(
        server, session["id"], row, summary=summary, tail=tail
    )
    return 0, json.dumps(payload)


async def call_delegate_stop(server: Server, name: str, run_id: str) -> tuple[int, str]:
    """Cancel and stop an active delegate run belonging to session name."""
    session = server.log.board["sessions"][name]
    row = _owned_delegate(server.log.board, session, run_id)
    if row is None:
        return 2, f"unknown delegate {run_id}"
    if row["status"] != "running":
        return 0, json.dumps({"id": run_id, "status": row["status"]})
    if not is_sdk(session) or not session.get("running"):
        return 2, f"{name} is not running"
    reply = await runner_call(server, session, {"op": "delegate_stop", "id": run_id})
    if (error := _runner_error(reply, name, "delegate_stop")) is not None:
        return 2, error
    waiter = server.delegate_waiters.get(run_id)
    if waiter is not None and not waiter.is_set():
        with suppress(TimeoutError):
            await asyncio.wait_for(waiter.wait(), timeout=2.0)
    latest = server.log.board["delegates"].get(run_id, row)
    return 0, json.dumps({"id": run_id, "status": latest["status"]})


def list_delegates(
    server: Server, name: str, *, full: bool = True, limit: int | None = None
) -> list[dict]:
    """Select the caller's delegates before reading live metadata and usage."""
    caller_id = server.log.board["sessions"][name]["id"]
    active, ended = [], []
    for row in server.log.board["delegates"].values():
        if row["session"] == caller_id:
            (active if row["status"] == "running" else ended).append(row)
    active.sort(key=lambda row: (row["started"] or "", row["id"]), reverse=True)
    ended.sort(
        key=lambda row: (row.get("updated") or row["started"] or "", row["id"]),
        reverse=True,
    )
    fields = "id status agent model started updated duration tokens cost_usd context"
    rows = []
    for row in active + ended[:limit]:
        entry = _delegate_summary(server, row)
        entry.update(
            prompt_head=row.get("prompt_head") or "",
            started=row.get("started"),
            updated=entry.get("updated") or row.get("updated"),
            turns=row.get("turns") or 0,
        )
        if row.get("error"):
            entry["error"] = row["error"]
        rows.append(entry if full else _pick(entry, fields))
    return rows
