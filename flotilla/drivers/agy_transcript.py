"""agy's own transcript (transcript_full.jsonl), read-only: the forms of its lines that the live reader and Take over's history share."""

import os
from pathlib import Path

from flotilla.drivers.base import stripped
from flotilla.infra.jsonl import as_mapping

PATH_TOOLS = frozenset({"read_file", "edit_file", "write_file"})
TIME_HEADERS = ("Created At: ", "Completed At: ")
RESULT_ERRORS = ("ERROR", "INVALID")


def transcript_path(agy_home: Path, acp_sid: str) -> Path:
    """Return <agy_home>/brain/<acp_sid>/.system_generated/logs/transcript_full.jsonl."""
    logs = agy_home / "brain" / acp_sid / ".system_generated" / "logs"
    return logs / "transcript_full.jsonl"


def item_id(acp_sid: str, step: int, index: int | None = None) -> str:
    """Identify a planner step or one of its tool calls."""
    prefix = f"agy_{acp_sid}_{step}"
    return prefix if index is None else f"{prefix}_{index}"


def tool_name(name: str, args: dict, cwd: str) -> str:
    """Return the name flotilla stores for a call, as agy's ACP title has it: the command, File <path from cwd>, or Run <name>."""
    command, path = args.get("CommandLine"), args.get("Path")
    if name == "run_command" and isinstance(command, str) and command:
        return command
    if name in PATH_TOOLS and isinstance(path, str) and path:
        return f"File {os.path.relpath(os.path.join(cwd, path), cwd)}"
    return f"Run {name}"


def result_of(record: dict) -> tuple[str, bool]:
    """Return a GENERIC line's result text without its leading time headers, and whether it is an error."""
    content, error = record.get("content"), record.get("error")
    text = content if isinstance(content, str) else ""
    while text.startswith(TIME_HEADERS):
        text = text.partition("\n")[2]
    if not text and isinstance(error, str):
        text = error
    return text, record.get("status") in RESULT_ERRORS


def planner_items(record: dict) -> tuple[str, list[tuple[int, str, dict]]]:
    """Return a PLANNER_RESPONSE line's stripped text and its valid calls as (index, name, args), or an ERROR_MESSAGE line's warning and no calls; ("", []) for any other line."""
    kind = record.get("type")
    if kind == "ERROR_MESSAGE":
        warning = stripped(record.get("error"))
        return f"⚠ {warning}" if warning else "", []
    if kind != "PLANNER_RESPONSE":
        return "", []
    content, tool_calls = record.get("content"), record.get("tool_calls")
    calls = []
    for index, call in enumerate(tool_calls if isinstance(tool_calls, list) else []):
        if isinstance(call, dict) and isinstance(call.get("name"), str):
            calls.append((index, call["name"], as_mapping(call.get("args"))))
    return stripped(content), calls
