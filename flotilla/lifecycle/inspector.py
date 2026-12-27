"""Read the board's prompt sources and project only safe launch observations."""

import json
import re
from pathlib import Path

from flotilla.coordination import delegates
from flotilla.infra import artifacts
from flotilla.lifecycle import auto_continue, auto_reload
from flotilla.safety import guardrails

SENSITIVE = re.compile(
    r"-----BEGIN [^-\n]*PRIVATE KEY|\bbearer\s+\S+|\bbasic\s+[A-Za-z0-9+/]{12,}={0,2}"
    r"|(?:token|secret|password|passwd|passphrase|api[ _-]?key|access[ _-]?key|authorization|private[ _-]?key|cookie|secret[ _-]?key|credentials?|auth[ _-]?key)"
    r"""["']?\s*[:=]\s*\S+|://[^\s/]+:[^\s/]+@"""
    r"|\b(?:sk-|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AKIA)[a-zA-Z0-9_-]{8,}",
    re.IGNORECASE,
)
HEADING = re.compile(r"(?m)(?=^#(?:[ \t]|\r?$))")
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")


def safe(value: object) -> str | None:
    """Suppress untrusted metadata carrying credential patterns."""
    return value if isinstance(value, str) and not SENSITIVE.search(value) else None


def read(path: Path) -> str | None:
    """Pin each component and decode a single regular file without newline conversion."""
    if (
        not path.is_absolute()
        or ".." in path.parts
        or artifacts.secret_path(path)
        or any(part.startswith(".env.") for part in path.parts)
        or not safe(str(path))
    ):
        return None
    try:
        with (
            artifacts.open_root(Path("/")) as root,
            artifacts.open_folder(root, path.parts[1:-1]) as folder,
        ):
            info, data = artifacts.pinned_bytes(
                Path("/"), folder, path.relative_to("/")
            )
            return data.decode() if info.st_mode & 0o444 else None
    except (artifacts.ArtifactError, OSError, ValueError):
        return None


def metadata(path: Path) -> dict | None:
    """Read the recorded delegate model through the same pinned file checks."""
    try:
        data = json.loads(read(path) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def counts(text: str) -> dict:
    """Estimate tokens independently for each byte string."""
    size = len(text.encode())
    return {"bytes": size, "tokens": (size + 3) // 4}


def document(
    text: str | None, path: Path | None = None, harness: str | None = None
) -> dict:
    """Keep exact heading boundaries and withhold the entire body on a match."""
    result = {
        "path": safe(str(path)) if path else None,
        "source": "disk" if path else "captured",
        "status": "unavailable",
        "harness": harness,
        "bytes": None,
        "tokens": None,
        "sections": [],
    }
    if text is None:
        result["source"] = "unknown"
    elif SENSITIVE.search(text):
        result["status"] = "withheld"
    else:
        result.update(status="available", **counts(text))
        result["sections"] = [
            {"text": part, **counts(part)} for part in HEADING.split(text) if part
        ]
    return result


def instructions(roots: list, harness: Path | None, observation: str) -> list:
    """Read distinct candidates, associating observations only with the harness."""
    paths = dict.fromkeys(
        Path(root) / name for root in roots if root for name in INSTRUCTIONS
    )
    if harness is not None and harness.suffix.lower() == ".md":
        paths[harness] = None
    return [
        document(text, path, observation if path == harness else None)
        for path in paths
        if (text := read(path)) is not None
    ]


def inspect_target(
    server, name: str, session: dict, row: dict | None, evidence: dict
) -> dict:
    """Project only the public fields of runner and board records."""
    board, state = server.log.board, server.config.state
    launch, shims = evidence.get("launch") or {}, evidence.get("shims")
    cwd = safe(row["cwd"] if row else session["dir"]) or None
    if cwd and artifacts.secret_path(Path(cwd)):
        cwd = None
    roots = [cwd]
    observation = "unknown"
    if row:
        identity = delegates.delegate_identity(state, row, read_meta=metadata)
        meta = metadata(delegates.delegate_meta_path(state, row["session"], row["id"]))
        driver, model = identity["agent"], identity["model"]
        effort = safe((meta or {}).get("effort")) or None
        policy = None
        prompt = document(launch.get("appendix"))
        if launch.get("withheld"):
            prompt.update(source="captured", status="withheld")
    else:
        driver = session["driver"]
        settings = server.settings(name, session, allow_argv=False)
        model, effort = settings.get("model"), settings.get("effort")
        enabled, threshold = auto_continue.effective(board, session)
        policy = {
            "guardrails": guardrails.effective_mode(board, session),
            "auto_reload": auto_reload.effective(board, session),
            "auto_continue": enabled,
            "continue_week_left_pct": threshold,
            "delegate_agy": delegates.delegate_enabled(board, session),
        }
        roots.append(session.get("repo"))
        observed = session["harness"]["state"]
        if observed in ("current", "stale"):
            observation = observed
        path = state / "prompts" / f"{name}.md"
        prompt = document(read(path), path)
    return dict(
        name=safe(name),
        delegate=safe(row["id"]) if row else None,
        cwd=cwd,
        driver=safe(driver),
        model=safe(model),
        effort=safe(effort),
        access=safe(row["access"]) if row else None,
        policy=policy,
        channel=safe(launch.get("channel")),
        mcp=[key for key in launch["mcp"] if key in ("flotilla", "codebase-memory-mcp")]
        if launch
        else None,
        shims={key: shims[key] is True for key in ("rtk", "docker", "ssh")}
        if shims
        else None,
        prompt=prompt,
        instructions=instructions(roots, server.config.harness, observation),
        **{
            key: session[key]
            for key in ("forked_from", "started_by")
            if not row and key in session
        },
    )
