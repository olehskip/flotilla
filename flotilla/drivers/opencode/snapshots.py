"""Preserve normalized history and fork the native source on first launch."""

import json
import shutil
from pathlib import Path

from flotilla.drivers.base import Snapshot


class _Snapshots:
    """Keep the saved native session untouched by children and handoff turns."""

    NATIVE_ID_KEY = "acp_session_id"
    SNAPSHOT_MARKER = ".jsonl"

    @classmethod
    def _save_snapshot(cls, source: Snapshot, dest: Path) -> tuple[int, None]:
        """Save the transcript and its ACP mapping together."""
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in (source.mapping, source.transcript):
            shutil.copyfile(path, dest / path.name)
        return 2, None

    @classmethod
    def _restore_snapshot(
        cls, source: Snapshot, project_dir: Path, new_id: str
    ) -> None:
        """Defer session/fork until the new runner knows its own cwd and servers."""
        from flotilla.lifecycle.snapshots import restored_jsonl, write_exclusive

        mapping = json.loads(source.mapping.read_text())
        native = mapping.pop(cls.NATIVE_ID_KEY, None)
        if not isinstance(native, str) or not native:
            raise ValueError("Missing OpenCode snapshot session ID")
        mapping["fork_from"] = native
        mapping["child"] = source.fork
        data = restored_jsonl(
            source.transcript, source.session_id, new_id, fork=source.fork
        )
        project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        made = []
        try:
            write_exclusive(project_dir / f"{new_id}.jsonl", data, made)
            write_exclusive(
                project_dir / f"{new_id}.json", json.dumps(mapping).encode(), made
            )
        except OSError:
            for path in made:
                path.unlink(missing_ok=True)
            raise
