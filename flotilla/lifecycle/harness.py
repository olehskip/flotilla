"""Compare each session's instruction load with the current harness version."""

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path


def text_sha(text: str) -> str:
    """Hash text without surrounding whitespace."""
    return hashlib.sha1(text.strip().encode()).hexdigest()


def _visible(name: str) -> bool:
    """Exclude hidden and environment files and directories from the hash."""
    return not name.startswith(".") and not name.endswith(".env")


def _read_error(error: OSError) -> None:
    """Reject an incomplete directory walk."""
    raise error


def harness_fingerprint(
    path: Path, *, tree: bool | None = None
) -> tuple[str, str] | None:
    """Return version and instruction hashes when the instructions exist."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    instructions = text_sha(raw.decode().replace("\r\n", "\n").replace("\r", "\n"))
    root = path.parent
    if tree is None:
        tree = (root / ".git").exists()
    if not tree:
        return instructions, instructions
    digest = hashlib.sha1()
    for folder, dirs, files in os.walk(root, onerror=_read_error):
        dirs[:] = sorted(filter(_visible, dirs))
        for name in sorted(filter(_visible, files)):
            file = Path(folder) / name
            if file.is_symlink() or not file.is_file():
                continue
            try:
                content = raw if file == path else file.read_bytes()
            except FileNotFoundError:
                continue
            for part in (os.fsencode(file.relative_to(root)), content):
                digest.update(len(part).to_bytes(8) + part)
    return digest.hexdigest(), instructions


def transcript_loads(transcript: Path, harness: Path) -> list[tuple[str, str]]:
    """Collect harness loads from a transcript."""
    if not transcript.exists():
        return []
    with transcript.open(encoding="utf-8", errors="replace") as lines:
        return lines_loads(lines, harness)


def lines_loads(lines: Iterable[str], harness: Path) -> list[tuple[str, str]]:
    """Collect the timestamp and hash of each matching instruction attachment."""
    harness_path = str(harness.expanduser())
    loads = []
    for line in lines:
        if '"instructions"' not in line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        attachment = record.get("attachment") or {}
        if (
            record.get("type") == "attachment"
            and attachment.get("type") == "instructions"
        ):
            loads.extend(
                (record["timestamp"], text_sha(file["content"]))
                for file in attachment.get("files", [])
                if file.get("path") == harness_path
            )
    return loads


def harness_status(
    loads: list[tuple[str, str]],
    current_sha: str,
    versions: list[tuple[str, str]],
    instructions: dict[str, str] | None = None,
) -> dict:
    """Match the latest load to a harness version and count later revisions."""
    if not loads:
        return {"state": "unknown", "behind": None, "since": None, "loaded": None}
    loaded_ts, loaded_sha = loads[-1]
    if instructions:
        observed = next(
            (sha for ts, sha in reversed(versions) if ts <= loaded_ts), None
        )
        if observed is not None and instructions.get(observed, observed) == loaded_sha:
            loaded_sha = observed
        else:
            matches = (
                sha
                for ts, sha in versions
                if ts > loaded_ts and instructions.get(sha, sha) == loaded_sha
            )
            loaded_sha = next(matches, loaded_sha)
    if loaded_sha == current_sha:
        return {"state": "current", "behind": 0, "since": None, "loaded": loaded_ts}
    for index in reversed(range(len(versions))):
        if versions[index][1] == loaded_sha:
            return {
                "state": "stale",
                "behind": len(versions) - index - 1,
                "since": versions[index + 1][0],
                "loaded": loaded_ts,
            }
    return {"state": "stale", "behind": None, "since": None, "loaded": loaded_ts}
