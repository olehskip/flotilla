"""Deterministic verified state packet compiler for cross-driver handoff."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla.control import Unknown, known_session
from flotilla.lifecycle import git_work
from flotilla.log import _pick

if TYPE_CHECKING:
    from flotilla.server import Server

MAX_STATUS_LINES = 40
MAX_DIFF_STAT_LINES = 40
MAX_DIFF_STAT_CHARS = 3000
MAX_STARRED_FILES = 30


def _inspect_git(directory: str) -> dict | None:
    if not directory or not (path := Path(directory)).is_dir():
        return None

    git = partial(git_work.run_git_status, path)

    rev = git(
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-dir",
        "--git-common-dir",
    )
    if not rev or len(parts := rev.splitlines()) < 3:
        return None
    root, git_dir, common = parts[:3]
    worktree = Path(git_dir).resolve() != Path(common).resolve()
    branch = git("symbolic-ref", "--short", "-q", "HEAD") or "HEAD (detached)"
    head = git("log", "-1", "--format=%h %s") or None
    raw = git("status", "--porcelain", strip=False) or ""
    status = list(filter(None, raw.splitlines()))
    diff = git("diff", "--stat", "HEAD")
    if diff is None:
        diff = git("diff", "--stat") or ""
    if len(lines := diff.splitlines()) > MAX_DIFF_STAT_LINES:
        diff = "\n".join(lines[:MAX_DIFF_STAT_LINES])
    return {
        "repo_root": root,
        "branch": branch,
        "head": head,
        "is_worktree": worktree,
        "status": status[:MAX_STATUS_LINES],
        "status_truncated": max(0, len(status) - MAX_STATUS_LINES),
        "diff_stat": diff[:MAX_DIFF_STAT_CHARS],
    }


async def compile_state_packet(server: Server, name: str) -> dict:
    """Gather board fields before yielding to concurrent filesystem reads."""
    from flotilla.coordination import workspaces
    from flotilla.coordination.tool_ops import inbox
    from flotilla.lifecycle import snapshots
    from flotilla.telemetry.runs import active_runs

    board = server.log.board
    session = known_session(server, name)
    session_id = server.log.session_ids.get(name) or session.get("session_id")
    stable_id = session["id"]
    directory = session.get("dir") or ""
    info = {
        "name": name,
        "driver": session["driver"],
        "model": server.settings(name, session)["model"],
        "dir": directory,
        "summary": session.get("summary") or "",
    }
    cards = [
        {**_pick(c, "id title state"), "spec": c.get("spec")}
        for c in sorted(board["cards"].values(), key=lambda card: card["id"])
        if c.get("owner") == name and c.get("state") != "done"
    ]
    notes = [_pick(n, "id text") for n in session["notes"] if not n.get("done")][:25]
    stars = [
        _pick(f, "kind value")
        for f in board["session_file_stars"].get(stable_id, [])[:MAX_STARRED_FILES]
    ]
    shared = []
    for ws in board["workspaces"].values():
        if stable_id in ws["sessions"]:
            view = workspaces.workspace_view(board, ws)
            shared.append(
                {
                    **_pick(view, "id name"),
                    "facts": view["facts"][-40:],
                    "starred_files": view["starred_files"][:MAX_STARRED_FILES],
                }
            )
    runs = [
        _pick(run, "id name state log pid")
        for run in active_runs(board)
        if run["session"] == stable_id
    ]
    incoming = inbox(server, name)
    transcript = server.transcripts.get(session_id) if session_id else None

    async def read_tasks():
        """Skip the executor when the session has no transcript."""
        return [] if transcript is None else await asyncio.to_thread(transcript.tasks)

    def read_recent_handoff():
        """Cap the latest saved handoff without exposing its full transcript."""
        try:
            latest = snapshots.read_handoff(server, name)
        except Unknown:
            return None
        return {
            **_pick(latest, "version ts"),
            "excerpt": latest["text"].partition("\n\n<flotilla-state-packet>")[0][:600],
        }

    git, tasks, recent = await asyncio.gather(
        asyncio.to_thread(_inspect_git, directory),
        read_tasks(),
        asyncio.to_thread(read_recent_handoff),
    )
    packet = {
        "session": info,
        "git": git,
        "cards": cards,
        "runs": runs,
        "inbox": incoming,
        "tasks": [
            {"subject": t.get("subject", ""), "status": t.get("status", "")}
            for t in tasks
            if t.get("status") != "completed"
        ][:25],
        "notes": notes,
        "starred_files": stars,
        "workspaces": shared,
        "recent_handoff": recent,
    }
    packet["formatted"] = format_state_packet(packet)
    return packet


def _rows(data, field):
    return (row for row in data.get(field) or [] if isinstance(row, dict))


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _suffix(*parts):
    meta = ", ".join(str(part) for part in parts if part)
    return f" ({meta})" if any(parts) else ""


def _session_lines(session):
    if name := session.get("name"):
        yield f"- Session: `{name}`"
    model = session.get("model")
    if driver := session.get("driver"):
        yield f"- Driver: `{driver}`" + (f" (model: `{model}`)" if model else "")
    elif model:
        yield f"- Model: `{model}`"
    if directory := session.get("dir"):
        yield f"- Directory: `{directory}`"
    if summary := _text(session.get("summary")):
        yield f"- Summary: {summary}"


def _git_lines(git):
    if root := git.get("repo_root"):
        yield f"- Repo: `{root}`"
    if branch := git.get("branch"):
        yield f"- Branch: `{branch}`" + (
            " (worktree)" if git.get("is_worktree") else ""
        )
    elif git.get("is_worktree"):
        yield "- Worktree: yes"
    if head := git.get("head"):
        yield f"- HEAD: `{head}`"
    status = [s for s in git.get("status") or [] if isinstance(s, str) and s]
    if status:
        count = git.get("status_truncated")
        extra = count if isinstance(count, int) and count > 0 else 0
        yield f"- Dirty files ({len(status) + extra}):\n```"
        yield from status
        if extra:
            yield f"... ({extra} more)"
        yield "```"
    else:
        yield "- Working tree: clean"
    if diff := _text(git.get("diff_stat")):
        yield f"- Diff stat:\n```\n{diff}\n```"


def _cards(packet):
    for card in _rows(packet, "cards"):
        state, spec = card.get("state"), card.get("spec")
        parts = card.get("id"), f"[{state}]" if state else "", card.get("title")
        if title := " ".join(filter(None, parts)):
            yield f"- {title}" + (f" (spec: `{spec}`)" if spec else "")


def _tasks(packet):
    for task in _rows(packet, "tasks"):
        subject, status = task.get("subject") or "", task.get("status")
        if subject or status:
            prefix = f"[{status}] " if status else ""
            yield f"- {prefix}{subject}".rstrip()


def _notes(packet):
    for note in _rows(packet, "notes"):
        if text := note.get("text"):
            prefix = f"`{note['id']}`: " if note.get("id") else ""
            yield f"- {prefix}{text}"


def _stars(data, shared=False):
    for entry in _rows(data, "starred_files"):
        if value := entry.get("value"):
            names = entry.get("sessions") or [] if shared else []
            by = ", ".join(s for s in names if isinstance(s, str))
            yield f"- `{value}`" + (f" (starred by: {by})" if by else "")


def _workspaces(packet):
    for ws in _rows(packet, "workspaces"):
        facts = []
        for fact in _rows(ws, "facts"):
            if text := fact.get("text"):
                source = f"source: `{fact['source']}`" if fact.get("source") else ""
                by = f"by {fact['by']}" if fact.get("by") else ""
                facts.append(f"- {text}" + _suffix(source, by))
        stars = list(_stars(ws, shared=True))
        lines = [f"### {ws.get('name') or ws.get('id') or 'Workspace'}"]
        if facts:
            lines.extend(["Shared facts:", *facts])
        if stars:
            lines.extend(["Shared starred files:", *stars])
        if facts or stars:
            yield "\n".join(lines)


def format_state_packet(packet: dict) -> str:
    """Omit empty sections while keeping deterministic Markdown order."""
    if not isinstance(packet, dict):
        return ""
    sections = []

    def section(title, rows, sep="\n"):
        if body := sep.join(rows):
            sections.append(f"## {title}\n{body}")

    for key, render in (("session", _session_lines), ("git", _git_lines)):
        if isinstance(data := packet.get(key), dict):
            section(key.title(), render(data))
    section("Open Cards", _cards(packet))
    section("Open Tasks", _tasks(packet))
    section(
        "Active Runs",
        (
            f"- {r.get('id')} [{r.get('state')}] {r.get('name')} (log: {r.get('log')})"
            for r in _rows(packet, "runs")
        ),
    )
    section(
        "Open Inbox",
        (
            f"- {m.get('id')} {m.get('kind')} from {m.get('from')}: {m.get('text')}"
            for m in _rows(packet, "inbox")
        ),
    )
    section("Unchecked Notes", _notes(packet))
    section("Starred Files", _stars(packet))
    section("Workspaces", _workspaces(packet), "\n\n")
    recent = packet.get("recent_handoff")
    if isinstance(recent, dict) and (excerpt := _text(recent.get("excerpt"))):
        section(
            "Recent Handoff" + _suffix(recent.get("version"), recent.get("ts")),
            [excerpt],
        )
    return "\n\n".join(sections)
