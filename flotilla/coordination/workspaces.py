"""Workspaces, shared facts and session or workspace checklist items."""

from flotilla.control import Refused, Unknown
from flotilla.server import Server

NAME_CHARS = 64
TEXT_CHARS = 2000
SOURCE_CHARS = 300


def _session_names(board: dict) -> dict[str, str]:
    return {session["id"]: name for name, session in board["sessions"].items()}


def fact_view(fact: dict, names: dict[str, str]) -> dict:
    sid, author = fact["author_session"], fact["author_name"]
    by = names.get(sid, author) if sid else author
    return {
        "id": fact["id"],
        "workspace": fact["workspace"],
        "text": fact["text"],
        "source": fact["source"],
        "by": by,
        "by_session": sid,
        "ts": fact["ts"],
        "updated_ts": fact["updated_ts"],
    }


def shared_starred_files(
    board: dict, workspace: dict, names: dict[str, str]
) -> list[dict]:
    """Group stars by kind and value in first-seen order, keeping session order."""
    stars = board["session_file_stars"]
    merged = {}
    for sid in workspace["sessions"]:
        if (name := names.get(sid)) is None:
            continue
        for entry in stars.get(sid, ()):
            owners = merged.setdefault((entry["kind"], entry["value"]), [])
            if name not in owners:
                owners.append(name)
    return [
        {"kind": k, "value": v, "sessions": owners} for (k, v), owners in merged.items()
    ]


def _view(board, workspace, names):
    return {
        "id": workspace["id"],
        "name": workspace["name"],
        "sessions": [names[sid] for sid in workspace["sessions"]],
        "notes": workspace["notes"],
        "facts": [fact_view(fact, names) for fact in workspace["facts"]],
        "starred_files": shared_starred_files(board, workspace, names),
    }


def workspace_view(board: dict, workspace: dict) -> dict:
    return _view(board, workspace, _session_names(board))


def workspaces(server: Server) -> list[dict]:
    board = server.log.board
    groups = board["workspaces"].values()
    names = _session_names(board) if groups else {}
    return [_view(board, ws, names) for ws in groups]


def _known(entries, kind, key, error=Unknown):
    if (entry := entries.get(key)) is None:
        raise error(f"unknown {kind} {key}")
    return entry


def known_workspace(server: Server, workspace_id: str) -> dict:
    return _known(server.log.board["workspaces"], "workspace", workspace_id)


def session_id(server: Server, name: str) -> str:
    return _known(server.log.board["sessions"], "session", name, Refused)["id"]


def checked_name(server: Server, name: str, workspace_id: str | None = None) -> str:
    name = name.strip()
    if not 1 <= len(name) <= NAME_CHARS:
        raise Refused(f"name must be 1-{NAME_CHARS} characters")
    for ws in server.log.board["workspaces"].values():
        if ws["name"] == name and ws["id"] != workspace_id:
            raise Refused(f"workspace {name} exists")
    return name


def checked_text(text: str) -> str:
    if not isinstance(text, str) or not 1 <= len(text := text.strip()) <= TEXT_CHARS:
        raise Refused(f"text must be 1-{TEXT_CHARS} characters")
    return text


def checked_source(source: str | None) -> str | None:
    if source is None:
        return None
    if not isinstance(source, str) or len(source := source.strip()) > SOURCE_CHARS:
        raise Refused(f"source must be at most {SOURCE_CHARS} characters")
    return source or None


def add_workspace(server: Server, name: str) -> str:
    name = checked_name(server, name)
    workspace_id = f"w{server.log.made['workspace'] + 1}"
    server.log.append({"type": "workspace", "id": workspace_id, "name": name})
    return workspace_id


def update_workspace(
    server: Server, workspace_id: str, name: str | None, sessions: list[str] | None
) -> dict:
    workspace = known_workspace(server, workspace_id)
    event = {"type": "workspace_update", "id": workspace_id}
    if name is not None:
        event["name"] = checked_name(server, name, workspace_id)
    if sessions is not None:
        event["sessions"] = list(
            dict.fromkeys(session_id(server, each) for each in sessions)
        )
    server.log.append(event)
    return workspace_view(server.log.board, workspace)


def delete_workspace(server: Server, workspace_id: str) -> None:
    known_workspace(server, workspace_id)
    server.log.append({"type": "workspace_delete", "id": workspace_id})


def add_note(
    server: Server, workspace_id: str | None, session: str | None, text: str
) -> str:
    if (workspace_id is None) == (session is None):
        raise Refused("give workspace or session")
    target = (
        {"workspace": known_workspace(server, workspace_id)["id"]}
        if workspace_id is not None
        else {"session": session_id(server, session)}
    )
    text = checked_text(text)
    note_id = f"n{server.log.made['note'] + 1}"
    server.log.append({"type": "note", "id": note_id, **target, "text": text})
    return note_id


def note_list(server: Server, note_id: str) -> list[dict]:
    return _known(server.log.board["note_lists"], "note", note_id)


def _update(kind, key, changes):
    event = {"type": kind, "id": key}
    if changes.get("text") is not None:
        event["text"] = checked_text(changes["text"])
    return event


def update_note(server: Server, note_id: str, changes: dict) -> dict:
    notes = note_list(server, note_id)
    event = _update("note_update", note_id, changes)
    if changes.get("done") is not None:
        event["done"] = changes["done"]
    if "before" in changes:
        before = changes["before"]
        if before is not None and all(note["id"] != before for note in notes):
            raise Refused("before must be a note of the same list")
        event["before"] = before
    server.log.append(event)
    return next(note for note in notes if note["id"] == note_id)


def delete_note(server: Server, note_id: str) -> None:
    note_list(server, note_id)
    server.log.append({"type": "note_delete", "id": note_id})


def fact_list(server: Server, fact_id: str) -> list[dict]:
    return _known(server.log.board["fact_lists"], "fact", fact_id)


def workspace_facts_view(server: Server, workspace_id: str) -> dict:
    view = workspace_view(server.log.board, known_workspace(server, workspace_id))
    return {
        "workspace": workspace_id,
        "facts": view["facts"],
        "starred_files": view["starred_files"],
    }


def _resolved_fact(server, facts, fact_id):
    fact = next(each for each in facts if each["id"] == fact_id)
    return fact_view(fact, _session_names(server.log.board))


def add_fact(
    server: Server,
    workspace_id: str,
    text: str,
    source: str | None = None,
    *,
    author_session: str | None = None,
    author_name: str = "user",
) -> dict:
    known_workspace(server, workspace_id)
    text, source = checked_text(text), checked_source(source)
    fact_id = f"f{server.log.made['workspace_fact'] + 1}"
    by = "session" if author_session is not None else "user"
    server.log.append(
        {
            "type": "workspace_fact",
            "id": fact_id,
            "workspace": workspace_id,
            "text": text,
            "source": source,
            "by": by,
            "author_session": author_session,
            "author_name": author_name,
        }
    )
    return _resolved_fact(server, server.log.board["fact_lists"][fact_id], fact_id)


def update_fact(server: Server, fact_id: str, changes: dict) -> dict:
    facts = fact_list(server, fact_id)
    event = _update("workspace_fact_update", fact_id, changes)
    if "source" in changes:
        event["source"] = checked_source(changes["source"])
    server.log.append(event)
    return _resolved_fact(server, facts, fact_id)


def delete_fact(server: Server, fact_id: str) -> None:
    fact_list(server, fact_id)
    server.log.append({"type": "workspace_fact_delete", "id": fact_id})
