"""Policy shared by native subagent hooks and runner delivery."""

from typing import Literal, get_args

Mode = Literal["allow", "ask", "off"]
MODES = get_args(Mode)
OFF_REASON = "Spawning native subagents is turned off for this session by the user."


def effective_mode(board: dict, session: dict) -> str:
    """Resolve the stable session override against the current board default."""
    override = session.get("native_spawn")
    return (
        board["settings"].get("native_spawn", "allow") if override is None else override
    )


def question(tool: str, args: object) -> str:
    """Describe only the proposed role, type and task for a one-time decision."""
    lines = [f"Spawn native subagent ({tool})?"]
    lines.extend(f"{label}: {value}" for label, value in details(args).items())
    return "\n".join(lines)


def details(args: object) -> dict[str, str]:
    """Normalize the spawn fields shared by hooks and ACP permissions."""
    fields = {}
    if isinstance(args, dict):
        for label, keys in (
            ("Role", ("role", "Role", "description", "Description")),
            ("Type", ("subagent_type", "SubagentType")),
            (
                "Prompt",
                (
                    "prompt",
                    "Prompt",
                    "task",
                    "Task",
                    "instructions",
                    "Instructions",
                    "workflow",
                    "Workflow",
                    "task_description",
                    "TaskDescription",
                    "workflow_description",
                    "WorkflowDescription",
                ),
            ),
        ):
            for key in keys:
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    fields[label] = value.strip()
                    break
    return fields
