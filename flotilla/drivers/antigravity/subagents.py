"""Read background steps, subagent descriptors and out-of-band wakeups."""

import json
import os
import re
import sqlite3
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path

from flotilla.lifecycle import codebase_memory
from flotilla.lifecycle.chat import ACTIVITY_CHARS, one_line
from flotilla.telemetry.host_telemetry import local_pids, proc_stat, read_text

from .common import _MAX_EPOCH_SECONDS, _epoch_timestamp, _summary_field

STEP_TYPE_PLANNER_RESPONSE = 15
STEP_STATUS_DONE = 3
_TERMINAL_DONE_STEP_TYPES = (STEP_TYPE_PLANNER_RESPONSE, 17)
_TERMINAL_ANY_STEP_STATUSES = (6, 7)

_DbSig = tuple[int, int, int, int | None, int | None]


def format_agy_subagent_label(descriptor: object, sub_id: str) -> str:
    """Format a running Antigravity subagent's display label from subagentDescriptor and sub_id."""
    role = _summary_field(descriptor, ("role",)) or ""
    type_name = _summary_field(descriptor, ("typeName",)) or ""
    if role and type_name and type_name.lower() not in role.lower():
        return f"{role} ({type_name})"
    if role or type_name:
        return role or type_name
    fallback = " ".join(sub_id.split())[:8].strip() if isinstance(sub_id, str) else ""
    return fallback or "subagent"


def _is_safe_agy_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value != "."
        and not any(part in value for part in ("/", "\\", "..", "\x00"))
    )


def _format_epoch_mtime(mtime: float) -> str | None:
    if 0 <= mtime <= _MAX_EPOCH_SECONDS:
        return _epoch_timestamp(mtime)


def _db_stat_key(
    db_path: Path, wal_path: Path
) -> tuple[int | None, int | None, int | None, int | None]:
    def key(path):
        with suppress(OSError):
            stat = os.stat(path)
            return stat.st_mtime_ns, stat.st_size
        return None, None

    db = key(db_path)
    return db + (key(wal_path) if db[0] is not None else (None, None))


@dataclass(frozen=True, slots=True)
class _ParentDbState:
    step_count: int
    max_idx: int
    active_non_bg: int
    latest_non_bg: tuple[int, int | None, int | None] | None
    bg_rows: tuple[tuple[int, object], ...]


@dataclass(frozen=True, slots=True)
class _SubagentScanState:
    running: dict[str, int]
    extra_oob_work: int
    pop_preexisting: frozenset[str]


_DB_ERRORS = (sqlite3.Error, ValueError, TypeError)
_ACTIVE_STEPS = "SELECT idx FROM steps WHERE status IN (1, 2, 8)"


def _read_steps(path, query, *, immutable_without_wal=False):
    """Use a read-only connection and preserve WAL visibility on active databases."""
    if not os.path.isfile(path):
        return None
    resolved = path.resolve()
    uri = resolved.as_uri() + "?mode=ro"

    def read(target):
        with closing(sqlite3.connect(target, uri=True, timeout=0.1)) as con:
            return query(con)

    with suppress(*_DB_ERRORS):
        if not immutable_without_wal or os.path.exists(f"{resolved}-wal"):
            try:
                return read(uri)
            except sqlite3.OperationalError as error:
                if not immutable_without_wal or not any(
                    msg in str(error).lower() for msg in ("readonly", "unable to open")
                ):
                    return None
        return read(uri + "&immutable=1")
    return None


def _read_parent_db_state_sync(db_path: Path) -> _ParentDbState | None:
    return _read_steps(db_path, _parent_steps)


def _step_summary(con, *, foreground=False, ignored=frozenset()):
    """Read counts and the last step in one snapshot, optionally excluding background tasks."""
    cols = {row[1] for row in con.execute("PRAGMA table_info(steps)")}
    if foreground and not {"task_details", "status", "idx"} <= cols:
        return None
    if not con.in_transaction:
        con.execute("BEGIN")
    condition = "task_details IS NULL AND " if foreground else ""
    totals = "SELECT COUNT(*), COALESCE(MAX(idx), -1)"
    if ignored:
        count, last = con.execute(totals + " FROM steps").fetchone()
        active = sum(int(idx) not in ignored for (idx,) in con.execute(_ACTIVE_STEPS))
    else:
        count, last, active = con.execute(
            totals
            + f", COALESCE(SUM(CASE WHEN {condition}status IN (1, 2, 8) THEN 1 ELSE 0 END), 0) FROM steps"
        ).fetchone()
    latest = None
    if "step_type" in cols:
        query = "SELECT idx, step_type, status FROM steps"
        if foreground:
            query += " WHERE task_details IS NULL"
        if row := con.execute(query + " ORDER BY idx DESC LIMIT 1").fetchone():
            step, status = (
                int(value) if value is not None else None for value in row[1:]
            )
            latest = (int(row[0]), step, status) if foreground else (step, status)
    return int(count), int(last), int(active), latest


def _parent_steps(con):
    summary = _step_summary(con, foreground=True)
    if summary is None:
        return None
    rows = con.execute(
        "SELECT idx, task_details FROM steps WHERE status IN (1, 2) AND task_details IS NOT NULL ORDER BY idx"
    )
    return _ParentDbState(*summary, tuple((int(idx), blob) for idx, blob in rows))


def _read_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            return None
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    return None


def _proto_values(data: bytes) -> dict:
    """Read varints and byte strings up to the first malformed protobuf field."""
    fields = {}
    pos = 0
    fixed_sizes = {1: 8, 5: 4}
    while pair := _read_varint(data, pos):
        key, pos = pair
        field, wire = divmod(key, 8)
        if not field:
            break
        if wire in (0, 2):
            if not (pair := _read_varint(data, pos)):
                break
            size, pos = pair
            if wire == 0:
                fields[field, wire] = size
                continue
        elif (size := fixed_sizes.get(wire)) is None:
            break
        if pos + size > len(data):
            break
        if wire == 2:
            fields[field, wire] = data[pos : pos + size]
        pos += size
    return fields


def _decode_proto_timestamp(data: bytes, fallback: str) -> str:
    fields = _proto_values(data)
    secs, nanos = fields.get((1, 0), -1), fields.get((2, 0), 0)
    secs, nanos = (v - (1 << 64) if v >= (1 << 63) else v for v in (secs, nanos))
    if not 0 <= secs <= _MAX_EPOCH_SECONDS:
        return fallback
    micro = nanos // 1000 if 0 <= nanos < 1_000_000_000 else 0
    return _epoch_timestamp(secs, micro, fallback)


def parse_agy_task_details(
    blob: object, step_idx: int, fallback_started_at: str
) -> tuple[dict, bool]:
    """Decode a best-effort background task and daemon flag from steps.task_details."""
    data = bytes(blob) if isinstance(blob, (bytes, bytearray, memoryview)) else b""
    fields = _proto_values(data)
    raw_id, desc, summ = (
        fields.get((key, 2), b"").decode("utf-8", errors="replace") for key in (1, 4, 7)
    )
    is_daemon = bool(fields.get((6, 0)))
    started_at = _decode_proto_timestamp(fields.get((8, 2), b""), fallback_started_at)
    task_id = raw_id if raw_id.strip() else f"step-{step_idx}"
    desc, summ = desc.strip(), summ.strip()
    if desc.startswith(("Cron:", "Timer:")):
        prefix, _, rest = desc.partition(":")
        kind = prefix.lower()
        schedule, _, prompt = rest.strip().partition(", Prompt:")
        waits_for = schedule.strip() or summ or None
        command = prompt.strip() or waits_for or ""
    elif not desc and summ.lower().startswith("cron"):
        kind, waits_for, command = "cron", summ, summ
    else:
        kind = "shell"
        command = desc or summ
        waits_for = summ if summ and summ != command else None

    return (
        {
            "id": task_id,
            "kind": kind,
            "command": command,
            "waits_for": waits_for,
            "started_at": started_at,
        },
        is_daemon,
    )


def _background_rows(state, excluded=()):
    """Decode active steps, omitting tasks already present on resume."""
    for idx, blob in state.bg_rows if state is not None else ():
        task, daemon = parse_agy_task_details(blob, idx, "")
        if (idx, task["id"]) not in excluded:
            yield idx, task, daemon


def _subagent_status(con) -> tuple[bool, dict | None]:
    """Separate terminal foreground evidence from work a live child is waiting on."""
    state = _parent_steps(con)
    if state is None or state.latest_non_bg is None or state.latest_non_bg[1] is None:
        count, last, active, latest = _step_summary(con)
        return _is_finished_sig((count, last, active, *(latest or (None, None)))), None
    idx, step, status = state.latest_non_bg
    if not _is_finished_sig((state.step_count, idx, state.active_non_bg, step, status)):
        return False, None
    if not state.bg_rows:
        return True, None
    task = next((task for _, task, _ in _background_rows(state) if task["command"]), {})
    return True, {
        "phase": "background",
        "kind": "idle",
        "tool": None,
        "count": len(state.bg_rows),
        "input": one_line(task.get("command", ""), ACTIVITY_CHARS),
        "since": task.get("started_at") or None,
    }


def _subagent_names(directory):
    return sorted(name for name in os.listdir(directory) if name.endswith(".json"))


def _subagent_rows(sub_dir, conv_dir, names):
    """Yield each unique descriptor and database signature, retaining corrupt entries."""
    seen = set()
    for name in names:
        path = sub_dir / name
        data = _read_json_dict(path)
        if data is None:
            yield path.stem, None, None
            continue
        sub_id, state = _descriptor_identity(path, data)
        if sub_id in seen:
            continue
        seen.add(sub_id)
        sig = (
            None
            if state == "SUBAGENT_STATE_KILLED"
            else _read_db_sig_sync(conv_dir / f"{sub_id}.db")
        )
        yield sub_id, data, sig


def _pending_subagents(sub_dir, conv_dir, state, removed, blocked, unchanged=None):
    """Filter unchanged children and count unreadable work for both reload and wakeup scans."""
    previous, woken = state.previous, state.woken
    try:
        names = _subagent_names(sub_dir)
    except FileNotFoundError:
        return
    except OSError:
        blocked.append(None)
        return
    for sub_id, data, sig in _subagent_rows(sub_dir, conv_dir, names):
        if data is None:
            blocked.append(sub_id)
        elif data.get("state") == "SUBAGENT_STATE_KILLED":
            removed.add(sub_id)
            continue
        else:
            if sub_id in previous:
                if sig is None or sig == previous[sub_id]:
                    if sig is None and previous[sub_id] is not None:
                        blocked.append(sub_id)
                    continue
                removed.add(sub_id)
            if sub_id in woken and (sig is None or sig == woken[sub_id]):
                if not _is_finished_sig(sig):
                    blocked.append(sub_id)
                elif unchanged is not None:
                    unchanged[sub_id] = sig
                continue
        yield sub_id, data, sig


@dataclass
class _WakeState:
    """Track message delivery and child signatures across scans of one conversation."""

    messages: set[str] = field(default_factory=set)
    delivered: set[str] = field(default_factory=set)
    woken: dict[str, _DbSig] = field(default_factory=dict)
    delegate_wakes: dict[str, _DbSig] = field(default_factory=dict)
    previous: dict[str, _DbSig | None] = field(default_factory=dict)
    waiting: dict[str, _DbSig | None] = field(default_factory=dict)

    def snapshot(self, *, messages=True):
        """Isolate a worker scan from updates made while its thread runs."""
        state = _WakeState(previous=self.previous.copy(), woken=self.woken.copy())
        if messages:
            state.delegate_wakes = self.delegate_wakes.copy()
            state.messages = self.messages.copy()
            state.delivered = self.delivered.copy()
            state.waiting = self.waiting.copy()
        return state


def _scan_subagents_sync(
    agy_home: Path,
    acp_sid: str,
    state: _WakeState,
) -> _SubagentScanState:
    _, _, sub_dir, conv_dir = _agy_brain_dirs(agy_home, acp_sid)
    removed, blocked, running = set(), [], {}
    for sub_id, data, sig in _pending_subagents(
        sub_dir, conv_dir, state, removed, blocked
    ):
        if data is None:
            continue
        if _is_finished_sig(sig):
            blocked.append(sub_id)
        else:
            spawn = data.get("spawnStepIndex")
            running[sub_id] = spawn if type(spawn) is int else -1
    return _SubagentScanState(
        running,
        len(blocked),
        frozenset(removed.intersection(state.previous)),
    )


def _poll_bg_and_subagents_sync(
    agy_home: Path,
    acp_sid: str,
    state: _WakeState,
) -> tuple[_ParentDbState | None, _SubagentScanState]:
    db_state = _read_parent_db_state_sync(agy_home / "conversations" / f"{acp_sid}.db")
    sub_state = _scan_subagents_sync(agy_home, acp_sid, state)
    return db_state, sub_state


def _count_total_reload_work_sync(
    agy_home: Path,
    acp_sid: str,
    state: _WakeState,
    preexisting_bg_steps: frozenset[tuple[int, str]],
) -> int:
    parent, children = _poll_bg_and_subagents_sync(agy_home, acp_sid, state)
    active = sum(1 for _ in _background_rows(parent, preexisting_bg_steps))
    return active + len(children.running) + children.extra_oob_work


def _read_db_sig_sync(
    db_path: Path,
    *,
    immutable_without_wal: bool = False,
    ignore_active_idxs: frozenset[int] = frozenset(),
) -> _DbSig | None:
    def signature(con):
        count, last, active, latest = _step_summary(con, ignored=ignore_active_idxs)
        return count, last, active, *(latest or (None, None))

    return _read_steps(db_path, signature, immutable_without_wal=immutable_without_wal)


@dataclass(slots=True)
class _OobScanResult:
    """Collect changes on the worker and apply them only if the turn is still current."""

    state: _WakeState
    pop_preexisting: set[str] = field(default_factory=set)
    delivered_children: set[str] = field(default_factory=set)
    unchanged: dict[str, _DbSig] = field(default_factory=dict)
    finished_subagents: dict[str, _DbSig] = field(default_factory=dict)
    pending_msgs: list[tuple[str, dict, bool]] = field(default_factory=list)
    running_sub_ids: set[str] = field(default_factory=set)
    corrupt_sub_ids: set[str] = field(default_factory=set)
    blocked: list[str | None] = field(default_factory=list)

    @property
    def any_running(self):
        return bool(self.running_sub_ids)


def _agy_brain_dirs(agy_home: Path, acp_sid: str) -> tuple[Path, Path, Path, Path]:
    brain_sys = agy_home / "brain" / acp_sid / ".system_generated"
    msg_dir = brain_sys / "messages"
    return (
        msg_dir,
        msg_dir / "undelivered",
        brain_sys / "subagents",
        agy_home / "conversations",
    )


def _read_json_dict(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _is_finished_sig(sig: _DbSig | None) -> bool:
    if sig is None or sig[0] <= 0 or sig[2] != 0:
        return False
    step, status = sig[-2:]
    return (
        step is None
        or status in _TERMINAL_ANY_STEP_STATUSES
        or (step in _TERMINAL_DONE_STEP_TYPES and status == STEP_STATUS_DONE)
    )


def _is_subagent_idle_notice(msg: dict) -> bool:
    content = msg.get("content")
    return (
        msg.get("sender") == "system"
        and isinstance(content, str)
        and content.startswith("Subagent ")
        and " has gone idle" in content
    )


def _message_belongs_to_subagent(msg: dict, sub_id: str) -> bool:
    sender, content = msg.get("sender"), msg.get("content")
    if sender == sub_id:
        return True
    if sender != "system":
        return False
    return isinstance(content, str) and bool(
        re.search(rf"(?<![A-Za-z0-9_-]){re.escape(sub_id)}(?![A-Za-z0-9_-])", content)
    )


def _subagent_killed(directory: Path, agent_id: str) -> bool:
    """Find a killed child by conversation id even when its descriptor has another name."""
    for path in directory.glob("*.json"):
        data = _read_json_dict(path)
        if data and _descriptor_identity(path, data) == (
            agent_id,
            "SUBAGENT_STATE_KILLED",
        ):
            return True
    return False


def _descriptor_identity(path, data):
    sid, state = data.get("conversationId"), data.get("state")
    return (sid if isinstance(sid, str) and sid else path.stem), (
        state if isinstance(state, str) else None
    )


def _read_delivered_high_messages_sync(msg_dir, undelivered_names, seen):
    """Match only read messages when the provider maintains a read map."""
    path = msg_dir / "read.json"
    read_map = (_read_json_dict(path) or {}) if os.path.isfile(path) else None
    excluded = seen | undelivered_names | {"read"}
    return [
        (path.stem, data)
        for path in sorted(msg_dir.glob("*.json"))
        if path.stem not in excluded
        and (read_map is None or read_map.get(path.stem) is True)
        and (data := _read_json_dict(path))
        and data.get("priority") == "MESSAGE_PRIORITY_HIGH"
    ]


def _undelivered(directory):
    return (entry.name for entry in directory.iterdir() if entry.is_file())


def _snapshot_startup_sync(agy_home: Path, acp_sid: str) -> _WakeState:
    """Remember messages and children already present when a session opens."""
    msg_dir, undel_dir, sub_dir, conv_dir = _agy_brain_dirs(agy_home, acp_sid)
    state = _WakeState()
    with suppress(OSError):
        state.messages.update(_undelivered(undel_dir))
    with suppress(OSError):
        state.delivered.update(
            path.stem for path in msg_dir.glob("*.json") if path.name != "read.json"
        )
    with suppress(OSError):
        for sub_id, sig in _child_signatures(sub_dir, conv_dir):
            target = state.woken if _is_finished_sig(sig) else state.previous
            target[sub_id] = sig

    return state


def _snapshot_finished_subagents_sync(
    agy_home: Path, acp_sid: str, state: _WakeState
) -> dict[str, _DbSig]:
    _, _, sub_dir, conv_dir = _agy_brain_dirs(agy_home, acp_sid)
    try:
        children = _child_signatures(sub_dir, conv_dir)
    except OSError:
        return {}
    return {
        sid: sig
        for sid, sig in children
        if _is_finished_sig(sig) and sig != state.previous.get(sid)
    }


def _child_signatures(sub_dir, conv_dir):
    rows = _subagent_rows(sub_dir, conv_dir, _subagent_names(sub_dir))
    return (
        (sid, sig)
        for sid, data, sig in rows
        if data is not None and data.get("state") != "SUBAGENT_STATE_KILLED"
    )


def _scan_oob_wakeups_sync(
    agy_home: Path,
    acp_sid: str,
    state: _WakeState,
) -> _OobScanResult:
    msg_dir, undel_dir, sub_dir, conv_dir = _agy_brain_dirs(agy_home, acp_sid)
    undel_list = []
    with suppress(OSError):
        undel_list = sorted(_undelivered(undel_dir))
    delivered_msgs = _read_delivered_high_messages_sync(
        msg_dir, set(undel_list), state.delivered
    )
    result = _OobScanResult(state)
    waiting, state.waiting = state.waiting, {}
    for sub_id, data, sig in _pending_subagents(
        sub_dir,
        conv_dir,
        state,
        result.pop_preexisting,
        result.blocked,
        result.unchanged,
    ):
        if data is None:
            result.corrupt_sub_ids.add(sub_id)
            if sub_id not in waiting:
                continue
            sig = waiting[sub_id]
        if _is_finished_sig(sig):
            # A corrupt descriptor may retain a prior signature, but cannot acknowledge delivery.
            matched = data is not None and [
                mid
                for mid, msg in delivered_msgs
                if _message_belongs_to_subagent(msg, sub_id)
            ]
            if matched:
                result.delivered_children.add(sub_id)
                state.woken[sub_id] = sig
                state.delivered.update(matched)
                continue
            result.finished_subagents[sub_id] = sig
        else:
            result.running_sub_ids.add(sub_id)
        state.waiting[sub_id] = sig

    for msg_id in undel_list:
        if msg_id in state.messages:
            continue
        data = _read_json_dict(msg_dir / f"{msg_id}.json")
        if data is None:
            continue
        if data.get("priority") != "MESSAGE_PRIORITY_HIGH":
            state.messages.add(msg_id)
            continue
        is_idle = _is_subagent_idle_notice(data)
        if is_idle and result.any_running:
            continue
        result.pending_msgs.append((msg_id, data, is_idle))

    return result


def _snapshot_active_step_ids_sync(agy_home: Path, acp_sid: str) -> set[int]:
    path = agy_home / "conversations" / f"{acp_sid}.db"
    return (
        _read_steps(
            path, lambda con: {int(row[0]) for row in con.execute(_ACTIVE_STEPS)}
        )
        or set()
    )


def _has_live_command_child_sync(root_pid: int | None) -> str | None:
    """Return the command line if root_pid has a live non-mcp-tools descendant process, else None."""
    if root_pid is None or root_pid <= 0:
        return None
    children: dict[int, list[int]] = {}
    with suppress(OSError):
        for pid in local_pids():
            with suppress(ValueError, IndexError):
                stat = proc_stat(read_text(f"/proc/{pid}/stat"))
                if not stat.dead:
                    children.setdefault(stat.ppid, []).append(pid)
    stack = list(children.get(root_pid, ()))
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        args = [
            part.decode("utf-8", errors="replace")
            for part in raw.split(b"\x00")
            if part
        ]
        is_mcp = "mcp-tools" in args or codebase_memory.is_machinery_argv(args)
        if not is_mcp:
            return (" ".join(args).strip() or f"pid {pid}")[:200]
        stack.extend(children.get(pid, ()))
    return None


def _scan_delegate_async_sync(
    agy_home: Path,
    acp_sid: str,
    state: _WakeState,
    preexisting_active_steps: frozenset[int],
    root_pid: int | None,
) -> tuple[_DbSig | None, _OobScanResult, int | None, str | None]:
    """Read the delegate's work and the liveness signals used for stall detection."""
    path = agy_home / "conversations" / f"{acp_sid}.db"
    db_sig = _read_db_sig_sync(path, ignore_active_idxs=preexisting_active_steps)
    oob = _scan_oob_wakeups_sync(agy_home, acp_sid, state)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    child = _has_live_command_child_sync(root_pid) if db_sig and db_sig[2] else None
    return db_sig, oob, mtime, child
