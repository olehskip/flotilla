"""Build isolated driver sessions and wire-format fixtures for the driver tests."""

import asyncio
import json
import os
import sqlite3
import struct
import time
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path

from acp_fake import install_acp_fake
from codex_fake import codex_id, codex_op, install_codex_fake
from flotilla.drivers.codex import CodexDriver
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers.base import Driver, SessionConfig


EXPECTED_CAPABILITIES = {
    "streaming": True,
    "images": True,
    "questions": True,
    "native_spawn": True,
    "native_auto_compact": True,
    "subagents": True,
    "interrupt_subagent": False,
    "recent_subagents": False,
    "tasks_cover_reload_work": False,
    "interrupt": True,
    "set_model": True,
    "usage_left": True,
    "thinking": False,
    "compaction": False,
    "snapshots": True,
    "compact_clear": False,
    "set_effort": False,
    "background_tool": False,
    "delegates": True,
    "peer_input": True,
    "fork": True,
}


class _DriverEnv:
    """Give each fake a private working directory and runner state."""

    def __init__(self, root: Path):
        self.base = root
        self.bin = root / "bin"
        self.out = root / "out"
        self.state = root / "state"
        self.cwd = root / "cwd"
        self.home = root / "home"
        for directory in (self.bin, self.out, self.state, self.cwd, self.home):
            directory.mkdir(parents=True, exist_ok=True)

    def config(self, session_id: str | None = None, **settings) -> SessionConfig:
        """Build a session with a fresh ID unless the scenario resumes an existing one."""
        if "add_dirs" in settings:
            settings["add_dirs"] = list(settings["add_dirs"] or [])
        return SessionConfig(
            session_id=session_id or str(uuid.uuid4()), cwd=str(self.cwd), serve_socket=self.state / "flotilla.sock", **settings
        )


class DriverEnv(_DriverEnv):
    """Install fake agy and its interactive Claude companion."""

    def __init__(self, root: Path, monkeypatch=None):
        super().__init__(root)
        self.claude_home = root / "claude_home"
        self.claude_home.mkdir(exist_ok=True)
        self.harness = root / "harness.md"
        self.harness.write_text("rules v1\n")
        install_acp_fake(self)
        if monkeypatch is not None:
            monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
            monkeypatch.setenv("HOME", str(self.home))


class CodexDriverEnv(_DriverEnv):
    """Install the fake app-server in a private Codex home."""

    def __init__(self, root: Path, monkeypatch=None):
        super().__init__(root)
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(exist_ok=True)
        install_codex_fake(self)
        if monkeypatch is not None:
            for key, value in self._settings().items():
                monkeypatch.setenv(key, value)

    def env(self):
        """Return the full environment for a subprocess."""
        return {**os.environ, **self._settings()}

    def _settings(self):
        """Return only the overrides for this fake."""
        return {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "FLOTILLA_HOME": str(self.base),
        }

    def codex_out(self) -> Path:
        d = self.out / "codex"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def jsonl_path(self, sid: str) -> Path:
        return self.state / "codex" / f"{sid}.jsonl"

    def jsonl_records(self, sid: str) -> list[dict]:
        return read_jsonl(self.jsonl_path(sid))

    def chat_items(self, sid: str) -> list[dict]:
        reader = ChatReader()
        for rec in self.jsonl_records(sid):
            reader.add(rec)
        return reader.items


async def _wait_async(predicate, timeout: float = 5.0, interval: float = 0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        val = predicate()
        if val:
            return val
        await asyncio.sleep(interval)
    return predicate()


def agy_jsonl(state: Path, session_id: str) -> Path:
    return state / "antigravity" / f"{session_id}.jsonl"


def agy_meta(state: Path, session_id: str) -> Path:
    return state / "antigravity" / f"{session_id}.json"


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_jsonl(path, records, *, append=False, mtime=None, ensure_ascii=True):
    """Write JSON records, preserving raw strings for malformed and partial lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as stream:
        for record in records:
            stream.write(record if isinstance(record, str) else json.dumps(record, ensure_ascii=ensure_ascii) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@asynccontextmanager
async def running_driver(driver, config):
    """Stop a successfully started fake-backed driver even when a check fails."""
    await driver.start(config)
    try:
        yield driver
    finally:
        await driver.stop()


def events_of_type(events, kind):
    """Select matching events in emission order."""
    return [event for event in events if event.get("type") == kind]


def _encode_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_str(field_num: int, value: str) -> bytes:
    return _pb_bytes(field_num, value.encode("utf-8"))


def _pb_fixed64(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 1) + struct.pack("<Q", val & ((1 << 64) - 1))


def _pb_fixed32(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 5) + struct.pack("<I", val & 0xFFFFFFFF)


def _pb_timestamp(seconds: int | None = None, nanos: int | None = None) -> bytes:
    parts = bytearray()
    if seconds is not None:
        parts += _pb_varint(1, seconds)
    if nanos is not None:
        parts += _pb_varint(2, nanos)
    return bytes(parts)


def _pb_task_details(
    *,
    task_id: str | None = None,
    log_uri: str | None = None,
    output_preview: str | None = None,
    description: str | None = None,
    is_daemon: bool | None = None,
    summary: str | None = None,
    timestamp_secs: int | None = None,
    timestamp_nanos: int | None = None,
    extra: bytes = b"",
) -> bytes:
    buf = bytearray()
    if task_id is not None:
        buf += _pb_str(1, task_id)
    if log_uri is not None:
        buf += _pb_str(2, log_uri)
    if output_preview is not None:
        buf += _pb_str(3, output_preview)
    if description is not None:
        buf += _pb_str(4, description)
    if is_daemon is not None:
        buf += _pb_varint(6, 1 if is_daemon else 0)
    if summary is not None:
        buf += _pb_str(7, summary)
    if timestamp_secs is not None or timestamp_nanos is not None:
        buf += _pb_bytes(8, _pb_timestamp(timestamp_secs, timestamp_nanos))
    if extra:
        buf += extra
    return bytes(buf)


def write_steps(db_path, rows, *, schema="tasks", wal_mode=False, checkpoint=True):
    """Populate native, task, or legacy steps while keeping WAL behaviour observable."""
    columns = {
        "tasks": ("idx", "step_type", "status", "task_details"),
        "legacy": ("idx", "status", "task_details"),
        "native": ("idx", "step_type", "status"),
    }[schema]
    types = {"idx": "INTEGER PRIMARY KEY", "task_details": "BLOB"}
    definition = ", ".join(f"{key} {types.get(key, 'INTEGER')}" for key in columns)
    placeholders = ", ".join("?" for _ in columns)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
            if not checkpoint:
                conn.execute("PRAGMA wal_autocheckpoint=0")
        if schema == "legacy" or (schema == "tasks" and tuple(r[1] for r in conn.execute("PRAGMA table_info(steps)")) != columns):
            conn.execute("DROP TABLE IF EXISTS steps")
        conn.execute(f"CREATE TABLE IF NOT EXISTS steps ({definition})")
        conn.execute("DELETE FROM steps")
        conn.executemany(f"INSERT INTO steps ({', '.join(columns)}) VALUES ({placeholders})", rows)
        conn.commit()
        if wal_mode and checkpoint:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return db_path


def notify_turn(env, tid, method, **params):
    """Send a notification for the current thread and turn unless overridden."""
    fields = {"threadId": "__SELF__", "turnId": "__TURN__", **params}
    codex_op(env, tid, {"op": "notify", "method": method, "params": fields})


def run_codex(env, sid, scenario):
    """Run one scenario with a live fake Codex process and capture all events."""

    async def run():
        events = []
        drv = CodexDriver(events.append)
        async with running_driver(drv, env.config(sid)):
            return await scenario(drv, codex_id(env, sid), events)

    return asyncio.run(run())


class StubDriver(Driver):
    """Implement the inert driver used by runner-only scenarios."""

    name = "stub"
    CAPABILITIES = {}

    @classmethod
    def chat_source(cls, claude_home, session_id, state=None):
        return None

    async def start(self, config):
        pass

    async def resume(self, session_ref):
        pass

    async def send(self, text, images):
        pass

    async def peer(self, text, meta):
        pass

    async def interrupt(self):
        pass

    async def stop(self):
        pass

    async def set_model(self, model):
        pass

    async def answer(self, question_id, answers):
        pass

    def open_questions(self):
        return []

    async def subagent_send(self, agent_id, text, send_id):
        return "main"

    async def stop_subagent(self, agent_id):
        pass
