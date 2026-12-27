"""Save and restore Antigravity conversation files and SQLite summaries."""

import base64
import json
import shutil
import sqlite3
import uuid
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from flotilla.drivers import base as _base
from flotilla.drivers.base import DriverError, SessionConfig

from .common import _as_mapping


def _snapshot_metadata(src, session_id):
    path = src / f"{session_id}.json"
    return (
        _read_snapshot_json(path, default_acp=session_id)
        if path.is_file()
        else (session_id, None, None)
    )


def _ensure_dir(path: Path, made_dirs: list[Path]) -> None:
    missing = [folder for folder in [path, *path.parents] if not folder.exists()]
    for folder in reversed(missing):
        folder.mkdir(mode=0o700)
        made_dirs.append(folder)


def _read_snapshot_json(
    path: Path, default_acp: str | None
) -> tuple[str | None, str | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise OSError(f"corrupt antigravity state at {path}") from error
    if not isinstance(data, dict):
        raise OSError(f"invalid antigravity state at {path}")
    acp_id, model, sha = (
        data.get(key) for key in ("acp_session_id", "model", "append_sha256")
    )
    return (
        acp_id if isinstance(acp_id, str) and acp_id else default_acp,
        model if isinstance(model, str) else None,
        sha if isinstance(sha, str) and sha else None,
    )


@contextmanager
def _snapshot_db(path):
    try:
        with closing(sqlite3.connect(path)) as con:
            yield con
    except sqlite3.Error as error:
        raise OSError(str(error)) from error


def _backup_sqlite(src: Path, dst: Path) -> None:
    with _snapshot_db(src) as source, _snapshot_db(dst) as target:
        source.backup(target)


def _update_cascade_id(db_path: Path, cascade_id: str) -> None:
    with _snapshot_db(db_path) as con, con:
        con.execute("UPDATE trajectory_meta SET cascade_id = ?", (cascade_id,))


def _summary_schema(con):
    return con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversation_summaries'"
    ).fetchone()


def _delete_summary_row(path: Path, acp_session_id: str) -> None:
    with closing(sqlite3.connect(path)) as con, con:
        if _summary_schema(con):
            con.execute(
                "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                (acp_session_id,),
            )


def _read_summary_row(sum_db: Path, acp_session_id: str) -> dict | None:
    with _snapshot_db(sum_db) as con:
        schema_row = _summary_schema(con)
        if not schema_row or not schema_row[0]:
            return None
        cur = con.execute(
            "SELECT * FROM conversation_summaries WHERE conversation_id = ?",
            (acp_session_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        values = {desc[0]: value for desc, value in zip(cur.description, row)}
    blobs = [
        key
        for key, value in values.items()
        if isinstance(value, (bytes, bytearray, memoryview))
    ]
    for key in blobs:
        values[key] = base64.b64encode(values[key]).decode("ascii")
    return {"schema": schema_row[0], "row": values, "blobs": blobs}


def _insert_summary_row(sum_db: Path, summary_path: Path, new_acp: str) -> None:
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        schema, row, blobs = data["schema"], data["row"], set(data.get("blobs", []))
        if not isinstance(schema, str) or not isinstance(row, dict):
            raise TypeError("invalid summary payload")
        values = [
            new_acp
            if key == "conversation_id"
            else base64.b64decode(value.encode("ascii"))
            if key in blobs and value is not None
            else value
            for key, value in row.items()
        ]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise OSError(f"corrupt summary snapshot at {summary_path}") from error
    with _snapshot_db(sum_db) as con:
        if _summary_schema(con) is None:
            con.execute(schema)
        cols_sql = ", ".join(f'"{col.replace(chr(34), chr(34) * 2)}"' for col in row)
        placeholders = ", ".join("?" for _ in row)
        with con:
            con.execute(
                f"INSERT INTO conversation_summaries ({cols_sql}) VALUES ({placeholders})",
                values,
            )


class _Snapshots:
    """Save and restore Antigravity conversation files and SQLite summaries."""

    SNAPSHOT_MARKER = ".jsonl"

    @classmethod
    def restore_reuses(
        cls, src: Path, session_id: str, agy_home: Path | None = None
    ) -> str | None:
        try:
            old_acp, _, _ = _snapshot_metadata(src, session_id)
        except (OSError, ValueError):
            return None
        if old_acp is None:
            return None
        if agy_home is not None and (src / "agy" / f"{old_acp}.db").is_file():
            return None
        return old_acp

    @classmethod
    def _save_snapshot(
        cls, source: _base.Snapshot, dest: Path
    ) -> tuple[int, str | None]:
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        agy_home = source.agy_home
        shutil.copyfile(source.transcript, dest / source.transcript.name)
        acp_session_id = None
        if source.mapping.is_file():
            shutil.copyfile(source.mapping, dest / source.mapping.name)
            acp_session_id, _, _ = _read_snapshot_json(source.mapping, default_acp=None)
        if acp_session_id and agy_home is not None:
            src_db = agy_home / "conversations" / f"{acp_session_id}.db"
            if src_db.is_file():
                agy_dest = dest / "agy"
                agy_dest.mkdir(mode=0o700, parents=True, exist_ok=True)
                _backup_sqlite(src_db, agy_dest / f"{acp_session_id}.db")
                brain_src = agy_home / "brain" / acp_session_id
                if brain_src.is_dir():
                    shutil.copytree(brain_src, agy_dest / "brain" / acp_session_id)
                sum_db = agy_home / "conversation_summaries.db"
                if sum_db.is_file():
                    summary = _read_summary_row(sum_db, acp_session_id)
                    if summary is not None:
                        (agy_dest / "summary.json").write_text(
                            json.dumps(summary, ensure_ascii=False), encoding="utf-8"
                        )
        file_count = sum(1 for path in dest.rglob("*") if path.is_file())
        return file_count, None

    @classmethod
    def _restore_snapshot(
        cls, source: _base.Snapshot, project_dir: Path, new_id: str
    ) -> None:
        from flotilla.lifecycle.snapshots import restored_jsonl, write_exclusive

        made_files: list[Path] = []
        made_trees: list[Path] = []
        made_dirs: list[Path] = []
        summary_created: Path | None = None
        summary_inserted: tuple[Path, str] | None = None
        try:
            _ensure_dir(project_dir, made_dirs)
            src, agy_home = source.folder, source.agy_home
            jsonl_data = restored_jsonl(
                source.transcript, source.session_id, new_id, fork=source.fork
            )
            write_exclusive(project_dir / f"{new_id}.jsonl", jsonl_data, made_files)

            old_acp, saved_model, saved_append_sha256 = _snapshot_metadata(
                src, source.session_id
            )
            assert old_acp is not None

            src_db = src / "agy" / f"{old_acp}.db"
            if src_db.is_file() and agy_home is not None:
                new_acp = str(uuid.uuid4())
                conv_dir = agy_home / "conversations"
                _ensure_dir(conv_dir, made_dirs)
                dst_db = conv_dir / f"{new_acp}.db"
                write_exclusive(dst_db, b"", made_files)
                _backup_sqlite(src_db, dst_db)
                _update_cascade_id(dst_db, new_acp)

                src_brain = src / "agy" / "brain" / old_acp
                if src_brain.is_dir():
                    dst_brain = agy_home / "brain" / new_acp
                    if dst_brain.exists():
                        raise FileExistsError(f"{dst_brain} already exists")
                    _ensure_dir(dst_brain.parent, made_dirs)
                    made_trees.append(dst_brain)
                    shutil.copytree(src_brain, dst_brain)

                src_summary = src / "agy" / "summary.json"
                if src_summary.is_file():
                    sum_db = agy_home / "conversation_summaries.db"
                    existed = sum_db.exists()
                    _ensure_dir(sum_db.parent, made_dirs)
                    if not existed:
                        summary_created = sum_db
                    _insert_summary_row(sum_db, src_summary, new_acp)
                    if existed:
                        summary_inserted = (sum_db, new_acp)
            else:
                new_acp = old_acp

            meta_payload: dict[str, object] = {
                "session_id": new_id,
                "acp_session_id": new_acp,
                "model": saved_model,
            }
            if source.fork:
                meta_payload["fork_append_pending"] = True
            elif saved_append_sha256 is not None:
                meta_payload["append_sha256"] = saved_append_sha256
            meta_bytes = json.dumps(meta_payload).encode("utf-8")
            write_exclusive(project_dir / f"{new_id}.json", meta_bytes, made_files)
        except BaseException:
            for path in reversed(made_files):
                path.unlink(missing_ok=True)
            for tree in reversed(made_trees):
                shutil.rmtree(tree, ignore_errors=True)
            if summary_created is not None:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    summary_created.with_name(summary_created.name + suffix).unlink(
                        missing_ok=True
                    )
            elif summary_inserted is not None:
                sum_db, acp_id = summary_inserted
                with suppress(sqlite3.Error, OSError):
                    _delete_summary_row(sum_db, acp_id)
            for folder in reversed(made_dirs):
                with suppress(OSError):
                    folder.rmdir()
            raise

    @classmethod
    def discard_fork(
        cls, project_dir: Path, session_id: str, agy_home: Path | None = None
    ) -> None:
        assert agy_home is not None
        acp_id, _, _ = _read_snapshot_json(
            project_dir / f"{session_id}.json", default_acp=None
        )
        assert acp_id is not None
        try:
            for suffix in ("", "-journal", "-wal", "-shm"):
                (agy_home / "conversations" / f"{acp_id}.db{suffix}").unlink(
                    missing_ok=True
                )
            brain = agy_home / "brain" / acp_id
            if brain.is_dir():
                shutil.rmtree(brain)
            summary = agy_home / "conversation_summaries.db"
            if summary.is_file():
                _delete_summary_row(summary, acp_id)
        except sqlite3.Error as error:
            raise OSError(str(error)) from error
        finally:
            super().discard_fork(project_dir, session_id, agy_home)

    def _state_path(self, suffix: str, config: SessionConfig | None = None) -> Path:
        cfg = config or self.config
        assert cfg is not None
        return cfg.serve_socket.parent / "antigravity" / f"{cfg.session_id}{suffix}"

    def _save_meta(
        self,
        config: SessionConfig,
        acp_session_id: str,
        model: str | None,
        *,
        append_sha256: str | None = None,
    ) -> None:
        if append_sha256 is not None:
            self._append_sha256 = append_sha256
        path = self._state_path(".json", config)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "session_id": config.session_id,
            "acp_session_id": acp_session_id,
            "model": model,
            "append_sha256": self._append_sha256,
        }
        path.write_text(json.dumps(data), encoding="utf-8")

    def _load_meta(
        self, config: SessionConfig
    ) -> tuple[str, str | None, bool, str | None]:
        path = self._state_path(".json", config)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise DriverError(
                f"missing or corrupt antigravity session state at {path}"
            ) from error
        acp_id = _as_mapping(data).get("acp_session_id")
        if not isinstance(acp_id, str) or not acp_id:
            raise DriverError(f"missing acp_session_id in {path}")
        saved_model = data.get("model") if isinstance(data.get("model"), str) else None
        raw_sha = data.get("append_sha256")
        saved_sha = raw_sha if isinstance(raw_sha, str) and raw_sha else None
        return acp_id, saved_model, data.get("fork_append_pending") is True, saved_sha
