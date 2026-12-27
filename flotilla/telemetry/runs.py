"""Tracked detached runs: log tailing, FLOTILLA_PROGRESS parsing, stall/end/fail detection."""

import json
import math
import os
import stat
import time
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from flotilla.coordination import alerts as _alerts
from flotilla.coordination.board_alerts import queue_alert
from flotilla.coordination.messages import epoch
from flotilla.infra.timing import format_duration, seconds
from flotilla.log import _optional, _pick, _session_entry, now_ts
from flotilla.telemetry.alarm_base import AlertLifecycle

if TYPE_CHECKING:
    from flotilla.server import Server

raise_alert = _alerts.raise_alert
PROGRESS_PREFIX = "FLOTILLA_PROGRESS "
PROGRESS_PREFIX_BYTES = PROGRESS_PREFIX.encode()
# the fields of an active run serve keeps in memory (Server.run_live) while they are newer than the logged ones
LIVE_FIELDS = ("progress", "last_progress_ts", "last_line_ts")
# the stall_minutes of runs registered before it had to be a number (their events hold null)
DEFAULT_STALL_MINUTES = 15
RUN_CHECK_SECONDS = seconds(
    "FLOTILLA_RUN_CHECK_SECONDS", seconds("FLOTILLA_POLL_SECONDS", 2)
)
RUN_TELEGRAM_MIN_SECONDS = seconds("FLOTILLA_RUN_TELEGRAM_MIN_SECONDS", 1200)
RUN_KEEP_SECONDS = seconds("FLOTILLA_RUN_KEEP_SECONDS", 86400)
# a new progress line of an active run is logged only when its last logged progress is at least this old
RUN_PROGRESS_LOG_SECONDS = seconds("FLOTILLA_RUN_PROGRESS_LOG_SECONDS", 60)
MAX_RUNS_PER_SESSION = 20
MAX_RUNS_TOTAL = 100
TAIL_LINES = 20
TAIL_CHARS = 2000
ACTIVE_STATES = ("running", "paused", "stalled")


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def parse_progress_line(line: str) -> dict | None:
    """Normalize a progress report, accepting missing counts only on final reports."""
    if not line.startswith(PROGRESS_PREFIX):
        return None
    try:
        raw = json.loads(line[len(PROGRESS_PREFIX) :])
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None

    def number(key):
        value = raw.get(key)
        return value if _finite_number(value) else None

    done = number("done")
    flags = {key: raw.get(key) is True for key in ("finished", "failed")}
    if done is None and not any(flags.values()):
        return None

    total, eta = number("total"), number("eta_seconds")

    def field(key, expected=str):
        """Ignore optional fields of the wrong type."""
        value = raw.get(key)
        return value if isinstance(value, expected) else None

    return {
        "done": done,
        "total": total,
        **{key: field(key) for key in ("unit", "rate", "eta", "note")},
        "eta_seconds": eta if eta is not None and eta >= 0 else None,
        "paused": raw.get("paused") is True,
        "pause_reason": (field("pause_reason") or "").strip() or None,
        **flags,
        "summary": field("summary", dict),
    }


def _reports(lines):
    return filter(None, map(parse_progress_line, lines))


def merge_final_progress(previous: dict | None, progress: dict) -> dict:
    if not (progress["finished"] or progress["failed"]) or not isinstance(
        previous, dict
    ):
        return progress
    merged = dict(progress)
    for field in ("done", "total", "unit"):
        if merged.get(field) is None and previous.get(field) is not None:
            merged[field] = previous[field]
    return merged


def open_log(path: str | Path) -> BinaryIO:
    """Open only regular logs, even if a FIFO replaces a registered file."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def validate_log_path(log: object) -> Path:
    path = Path(log) if isinstance(log, str) else None
    if path is None or not path.is_absolute():
        raise ValueError("log must be an absolute path")
    if path.exists():
        if not path.is_file():
            raise ValueError(f"log must be a regular file: {log}")
        try:
            with open_log(path):
                pass
        except OSError as error:
            raise ValueError(
                f"cannot read log {log}: {error.strerror or error}"
            ) from error
    return path


def _valid_pid(pid):
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def pid_alive(pid: int) -> bool:
    if not _valid_pid(pid):
        return False
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return False
    except PermissionError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    _, separator, rest = text.rpartition(")")
    return bool(separator and rest.strip()) and rest.lstrip()[0] not in ("Z", "X")


def has_traceback(lines: list[str] | str) -> bool:
    marker = "Traceback (most recent call last):"
    return (
        marker in lines
        if isinstance(lines, str)
        else any(marker in line for line in lines)
    )


def read_tail_lines(
    path: Path, count: int = TAIL_LINES, skip_progress: bool = False
) -> list[str]:
    """Search the last MiB, ignoring progress lines when selecting a display tail."""
    return _tails(path, count, skip_progress)[1]


def _tails(path, count, skip_progress):
    """Select the diagnostic and display tails from the same bounded read."""
    if count <= 0:
        return [], []
    try:
        with open_log(path) as file:
            size = file.seek(0, os.SEEK_END)
            window = 65536
            while True:
                pos = file.seek(max(0, size - window))
                raw = file.read(size - pos).splitlines()
                if pos:
                    del raw[:1]  # The first line may be incomplete.
                shown = raw
                if skip_progress:
                    shown = [s for s in raw if not s.startswith(PROGRESS_PREFIX_BYTES)]
                if not pos or len(shown) >= count or window >= 1024 * 1024:
                    tail = _decode(raw[-count:])
                    return tail, _decode(shown[-count:]) if skip_progress else tail
                window *= 2
    except OSError:
        return [], []


def _decode(lines):
    return [line.decode("utf-8", errors="replace") for line in lines]


def format_tail(lines: list[str], max_chars: int = TAIL_CHARS) -> str:
    if not lines or max_chars <= 0:
        return ""
    if len(lines[-1]) > max_chars:
        return "…" + lines[-1][len(lines[-1]) - max_chars + 1 :]
    remaining = max_chars
    for i in range(len(lines) - 1, -1, -1):
        remaining -= len(lines[i])
        if remaining < 0:
            return "\n".join(lines[i + 1 :])
        remaining -= 1
    return "\n".join(lines)


def _format_summary_value(value: object) -> str:
    if isinstance(value, str):
        single = " ".join(value.split())
        if single and not any(ch in single for ch in (",", "=", '"')):
            return single
        return json.dumps(single, ensure_ascii=False)
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def format_summary(summary: dict | None, max_chars: int = TAIL_CHARS) -> str:
    if not summary:
        return ""
    body = ", ".join(
        f"{key}={_format_summary_value(value)}" for key, value in summary.items()
    )
    text = f"Summary: {body}"
    if len(text) > max_chars:
        return text[: max(0, max_chars - 3)] + "..."
    return text


def _alert_detail(
    summary_text: str, tail_lines: list[str], tail_label: str = ""
) -> str:
    available = (
        TAIL_CHARS - len(summary_text) - 1 - len(tail_label)
        if summary_text
        else TAIL_CHARS
    )
    tail = format_tail(tail_lines, available) if available > 0 else ""
    return "\n".join(
        part for part in (summary_text, tail_label + tail if tail else "") if part
    )


class LogTail:
    """Track appended bytes across rotation and truncation without consuming partial lines."""

    def __init__(self, path: Path, from_end: bool = True):
        self.path = path
        self.inode = 0
        self.mtime_ns = 0
        self.offset = 0
        if from_end:
            self.seek_end()

    def seek_end(self) -> None:
        try:
            st = os.stat(self.path)
        except OSError:
            return
        self.inode = st.st_ino
        self.mtime_ns = st.st_mtime_ns
        self.offset = st.st_size

    def read(self, to_end: bool = False) -> tuple[bool, list[str]]:
        """Return (restarted, lines). Only read an unterminated line when to_end is set."""
        try:
            st = os.stat(self.path)
        except OSError:
            return False, []
        if st.st_ino == self.inode and st.st_size == self.offset:
            self.mtime_ns = st.st_mtime_ns
            return False, []
        try:
            file = open_log(self.path)
        except OSError:
            return False, []
        with file:
            # Rotation can race the open, so check both stat snapshots.
            fst = os.fstat(file.fileno())
            restarted = any(
                (self.inode != 0 and info.st_ino != self.inode)
                or info.st_size < self.offset
                for info in (st, fst)
            )
            if restarted:
                self.offset = 0
            file.seek(self.offset)
            data = file.read()
        self.inode, self.mtime_ns = fst.st_ino, fst.st_mtime_ns
        if not to_end:
            data = data[: data.rfind(b"\n") + 1]
        self.offset += len(data)
        return restarted, _decode(data.splitlines())


def _newest(server: "Server", run: dict) -> dict:
    newest = {field: run[field] for field in LIVE_FIELDS}
    newest.update(server.run_live.get(run["id"], {}))
    return newest


def active_runs(board: dict) -> list[dict]:
    """Snapshot the runs still monitored by serve."""
    return [run for run in board["runs"].values() if run["state"] in ACTIVE_STATES]


def _check_limits(board: dict, session_id: str) -> None:
    active = active_runs(board)
    if sum(1 for run in active if run["session"] == session_id) >= MAX_RUNS_PER_SESSION:
        raise ValueError(
            f"session already has {MAX_RUNS_PER_SESSION} active tracked runs"
        )
    if len(active) >= MAX_RUNS_TOTAL:
        raise ValueError(f"board already has {MAX_RUNS_TOTAL} active tracked runs")


def _run_dict(server: "Server", run: dict, board: dict | None = None) -> dict:
    """Include the session name and log tail only for board views."""
    item = _pick(run, "id name log pid started_ts state ended_ts outcome")
    item.update(_newest(server, run))
    for key in ("pid_start", "pause_reason", "summary", "oom_kill_id"):
        item[key] = run.get(key)
    item.update(
        stall_minutes=_stall_minutes(run),
        oom_killed=bool(run.get("oom_killed")),
        from_before_restart=run["id"] in server.runs_from_before_restart,
    )
    if board is not None:
        item["session"] = _session_entry(board, run["session"])[0]
        item["last_lines"] = run["last_lines"]
    return item


def session_runs(server: "Server", board: dict, session_id: str) -> list[dict]:
    return [
        _run_dict(server, run, board)
        for run in active_runs(board)
        if run["session"] == session_id
    ]


def kept_run(run: dict, now_epoch: float) -> bool:
    if run["state"] in ACTIVE_STATES:
        return True
    ended = run.get("ended_ts")
    return bool(
        ended and AlertLifecycle.within(now_epoch, epoch(ended), RUN_KEEP_SECONDS)
    )


def _selected_runs(
    board: dict, session_id: str | None = None, limit: int | None = None
) -> list[dict]:
    active, ended = [], []
    for run in _kept_runs(board, session_id):
        group = active if run["state"] in ACTIVE_STATES else ended
        group.append(run)
    active.sort(key=itemgetter("started_ts", "id"), reverse=True)
    ended.sort(key=itemgetter("ended_ts", "id"), reverse=True)
    return active + ended[:limit]


def all_runs_view(server: "Server") -> list[dict]:
    board = server.log.board
    return [_run_dict(server, run, board) for run in _selected_runs(board)]


def runs_for_session(
    server: "Server", session_name: str, *, full: bool = True, limit: int | None = None
) -> list[dict]:
    board = server.log.board
    selected = _selected_runs(board, board["sessions"][session_name]["id"], limit)
    if full:
        return [_run_dict(server, run) for run in selected]
    rows = []
    for run in selected:
        progress = _newest(server, run)["progress"]
        if progress is not None:
            fields = _optional(progress, "done total unit rate eta eta_seconds note")
            progress = {
                key: value[:160] if isinstance(value, str) else value
                for key, value in fields.items()
                if value is not None
            }
        rows.append(
            {
                **_pick(run, "id name state"),
                "progress": progress,
                "outcome": run["outcome"] and run["outcome"][:160],
            }
        )
    return rows


def _kept_runs(board, session_id):
    """Iterate retained runs in registration order for listing and name reuse."""
    now = time.time()
    for run in board["runs"].values():
        if (session_id is None or run["session"] == session_id) and kept_run(run, now):
            yield run


async def track_run(
    server: "Server",
    session_name: str,
    name: object,
    log: object,
    pid: object = None,
    stall_minutes: object = 15,
    telegram: bool = False,
) -> str:
    from flotilla.telemetry.processes import read_one

    if not isinstance(name, str) or not name.strip():
        raise ValueError("run name cannot be empty")
    clean_name = name.strip()
    if pid is not None and not _valid_pid(pid):
        raise ValueError("pid must be a positive integer")
    if stall_minutes is None:
        raise ValueError(
            "tracked runs must report progress; stall_minutes can't be off"
        )
    if not _finite_number(stall_minutes) or stall_minutes <= 0:
        raise ValueError("stall_minutes must be a positive number")
    path = validate_log_path(log)
    secrets_root = (server.config.state / "secrets").resolve()
    if path.resolve().is_relative_to(secrets_root):
        raise ValueError("log path cannot be inside state/secrets")
    async with server.lock:
        board = server.log.board
        session = board["sessions"].get(session_name)
        if session is None:
            raise ValueError(f"unknown session {session_name}")
        session_id = session["id"]
        candidates = (
            r for r in _kept_runs(board, session_id) if r["name"] == clean_name
        )
        existing = max(
            candidates,
            default=None,
            key=lambda r: (r["state"] in ACTIVE_STATES, r["started_ts"]),
        )
        if existing is None or existing["state"] not in ACTIVE_STATES:
            _check_limits(board, session_id)
        if existing is not None:
            run_id = existing["id"]
            _clear_run(server, run_id)
        else:
            run_id = f"r{server.log.made['run_track'] + 1}"
        proc = read_one(pid) if pid is not None else None
        server.log.append(
            {
                "type": "run_track",
                "telegram": telegram,
                "pid_start": proc.start if proc else None,
                "id": run_id,
                "session": session_id,
                "name": clean_name,
                "log": str(path),
                "pid": pid,
                "stall_minutes": float(stall_minutes),
            }
        )
        server.run_tails[run_id] = LogTail(path, from_end=path.exists())
        if pid is not None and (oom := getattr(server, "oom", None)) is not None:
            oom.record_run(run_id, clean_name, session_id, session_name, pid, str(path))
    return run_id


def _resolve_stalled_alerts(server, run_id=None):
    board = server.log.board
    lifecycle = AlertLifecycle(server, "run")
    for alert in lifecycle.open(state="stalled"):
        target = alert["data"].get("run_id")
        matches = target not in board["runs"] if run_id is None else target == run_id
        if matches:
            lifecycle.resolve(alert["id"])


def _has_run_alert(
    server: "Server", run_id: str, states: tuple[str, ...], *, only_open: bool = False
) -> bool:
    """Stop at the latest registration because a name can reuse a previous run ID."""
    alerts = server.log.board["user_alerts"]
    for event in reversed(server.log.events):
        if event["type"] == "run_track" and event["id"] == run_id:
            return False
        if (
            event["type"] == "user_alert"
            and event["kind"] == "run"
            and event["data"].get("run_id") == run_id
            and event["data"].get("state") in states
        ):
            alert = alerts.get(event["id"])
            if not only_open or (alert is not None and alert["resolved_ts"] is None):
                return True
    return False


def untrack_run(server: "Server", session_name: str, run_id: object) -> str:
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run id cannot be empty")
    run = server.log.board["runs"].get(run_id)
    if run is None:
        raise ValueError(f"unknown run {run_id}")
    session_id = server.log.board["sessions"][session_name]["id"]
    if run["session"] != session_id:
        raise ValueError(f"run {run_id} belongs to another session")
    _clear_run(server, run_id, untrack=True)
    return run_id


def _clear_run(server, run_id, *, untrack=False):
    """Discard transient state before replacing or removing a registration."""
    _resolve_stalled_alerts(server, run_id)
    if untrack:
        server.log.append({"type": "run_untrack", "id": run_id})
        server.run_tails.pop(run_id, None)
    server.run_live.pop(run_id, None)
    server.runs_from_before_restart.discard(run_id)


def _stall_minutes(run: dict) -> float:
    minutes = run["stall_minutes"]
    return DEFAULT_STALL_MINUTES if minutes is None else minutes


def _telegram_eligible(run: dict) -> bool:
    return run.get("telegram", False) or AlertLifecycle.due(
        time.time(), epoch(run["started_ts"]), RUN_TELEGRAM_MIN_SECONDS
    )


def _notify(server, run, name, state, user_text, session_text, **details):
    run_id = run["id"]
    stalled = state == "stalled"
    states = ("stalled",) if stalled else ("ended", "failed")
    meta = None
    if not _has_run_alert(server, run_id, states, only_open=stalled):
        data = {
            "run_id": run_id,
            "run_name": run["name"],
            "telegram_eligible": details.get("oom_killed") or _telegram_eligible(run),
            "state": state,
            **details,
        }
        meta = {
            "id": AlertLifecycle(server, "run").trigger(
                run["session"], user_text, data
            ),
            "state": state,
        }
    if name is not None:
        queue_alert(server, name, "run", session_text, meta=meta)


def _oom_detail(record):
    parts = []
    if record is not None:
        if record.get("pid") is not None:
            parts.append(f"PID {record['pid']}")
        if record.get("rss_bytes") is not None:
            from flotilla.telemetry.processes import format_bytes

            parts.append(f"{format_bytes(record['rss_bytes'])} RSS")
    return f" ({', '.join(parts)})" if parts else ""


def _terminal_result(server, run, latest, lines):
    """Resolve the terminal state and its explanation from the same evidence."""
    # Raw tail includes progress lines. An explicit finish overrides traceback and OOM evidence.
    reports = list(_reports(reversed(lines)))
    failed = next((p for p in reports if p["failed"]), None)
    finished = next((p for p in reports if p["finished"]), None)
    flags = dict(latest) if isinstance(latest, dict) else {}
    if finished and not (flags.get("finished") or flags.get("failed")):
        flags["finished"] = True
        for key in ("note", "summary"):
            if finished.get(key) and not flags.get(key):
                flags[key] = finished[key]
    oom = getattr(server, "oom", None)
    record = (
        oom.match_run(run)
        if oom is not None and run["pid"] is not None and not flags.get("finished")
        else None
    )
    tb = has_traceback(lines)
    failure = (
        record is not None
        or failed is not None
        or flags.get("failed")
        or (tb and not flags.get("finished"))
    )
    note = flags.get("note")
    if record is not None:
        if not flags.get("failed") and not failed:
            note = None
        elif not note and failed:
            note = failed.get("note")
        outcome = f"OOM-killed: {note}" if note else "OOM-killed"
    elif flags.get("failed"):
        outcome = f"failed: {note}" if note else "reported failed"
    elif failure:
        outcome = "traceback in log" if tb else "failed"
    elif flags.get("finished"):
        outcome = f"finished: {note}" if note else "finished"
    else:
        outcome = "process exited" if run["pid"] is not None else "ended"
    summary = flags.get("summary")
    summary = summary if isinstance(summary, dict) and summary else None
    return "failed" if failure else "ended", outcome, summary, record


def _transition_terminal(
    server: "Server", run: dict, session_name: str | None, now: str
) -> None:
    run_id, path = run["id"], Path(run["log"])
    raw, shown = _tails(path, TAIL_LINES, True)
    live = server.run_live.pop(run_id, {})
    state, outcome, summary, record = _terminal_result(
        server, run, live.get("progress", run["progress"]), raw
    )
    details = {
        "outcome": outcome,
        "summary": summary,
        "last_lines": format_tail(shown, TAIL_CHARS),
        "oom_killed": record is not None,
        "oom_kill_id": record["id"] if record is not None else None,
    }
    if run["state"] == "stalled":
        _resolve_stalled_alerts(server, run_id)
    _record_state(
        server, run_id, state, live=live, pause_reason=None, ended_ts=now, **details
    )
    server.run_tails.pop(run_id, None)
    server.runs_from_before_restart.discard(run_id)
    result = f"{state}: {outcome}{_oom_detail(record)}"
    summary_text = format_summary(summary, TAIL_CHARS)
    lines = shown if state == "failed" else []
    user = f"Run {run['name']} ({run_id}) {result}"
    session = f"Tracked run {run_id} ({run['name']}) {result}."
    if detail := _alert_detail(summary_text, lines):
        user += f"\n{detail}"
    if detail := _alert_detail(summary_text, lines, tail_label="Last lines:\n"):
        session += f"\n{detail}"
    _notify(server, run, session_name, state, user, session, **details)


def _record_state(server, run_id, state, *, live=None, **fields):
    """Commit a transition with the latest unlogged progress."""
    if live is None:
        live = server.run_live.pop(run_id, {})
    event = {"type": "run_state", "id": run_id, "state": state}
    server.log.append({**event, **fields, **live})


def poll_runs(server: "Server") -> None:
    """Sweep orphaned state every poll and throttle active log reads separately."""
    board = server.log.board
    runs = board["runs"]
    # Clean up tails, unlogged values and open stalled alerts for runs removed via untrack or session_forget.
    for stale_id in server.run_tails.keys() - runs.keys():
        server.run_tails.pop(stale_id, None)
    active = active_runs(board)
    for stale_id in server.run_live.keys() - {run["id"] for run in active}:
        server.run_live.pop(stale_id, None)
    server.runs_from_before_restart.intersection_update(runs)
    _resolve_stalled_alerts(server)
    if not active:
        return
    now_mono = time.monotonic()
    if (
        server.last_run_check is not None
        and now_mono - server.last_run_check < RUN_CHECK_SECONDS
    ):
        return
    server.last_run_check = now_mono

    now = now_ts()
    now_epoch = time.time()
    for run in active:
        _poll_run(server, run, now, now_epoch)


def _poll_run(server, run, now, now_epoch):
    run_id, pid = run["id"], run["pid"]
    name = server.log.name_of(run["session"])
    tail = server.run_tails.get(run_id)
    if tail is None:
        path = Path(run["log"])
        server.run_tails[run_id] = tail = LogTail(path, from_end=path.exists())
    # Only consume an unterminated final line once the process has exited.
    exited = pid is not None and not pid_alive(pid)
    _, lines = tail.read(to_end=exited)
    newest = _newest(server, run)
    progress = None
    if lines:
        live = server.run_live.setdefault(run_id, {})
        live["last_line_ts"] = now
        for report in _reports(lines):
            progress = merge_final_progress(progress or newest["progress"], report)
        if progress is not None:
            live.update(progress=progress, last_progress_ts=now)
            server.runs_from_before_restart.discard(run_id)
    if exited or (
        pid is None and progress and (progress["finished"] or progress["failed"])
    ):
        _transition_terminal(server, run, name, now)
        return
    timeout = _stall_minutes(run) * 60
    elapsed = now_epoch - epoch(run["started_ts"])
    if progress is None and newest["last_progress_ts"] is None and elapsed >= timeout:
        _clear_run(server, run_id, untrack=True)
        if name is not None:
            text = (
                f"Tracked run {run_id} ({run['name']}) was untracked because it printed no FLOTILLA_PROGRESS "
                f"line in {format_duration(timeout)}; only runs printing progress lines are tracked."
            )
            queue_alert(server, name, "run", text)
    elif lines:
        _resume(server, run, progress, now_epoch)
    elif run["state"] == "running":
        last = newest["last_line_ts"] or run["started_ts"]
        if now_epoch - epoch(last) >= timeout:
            duration = format_duration(timeout)
            _record_state(server, run_id, "stalled")
            user = f"{name or run['session']}: run {run['name']} ({run_id}) stalled (no log output for {duration})"
            session = f"Tracked run {run_id} ({run['name']}) stalled: no new lines in {run['log']} for {duration}."
            _notify(server, run, name, "stalled", user, session)


def _resume(server, run, progress, now_epoch):
    previous = run["state"]
    paused = progress["paused"] if progress is not None else previous == "paused"
    state = "paused" if paused else "running"
    reason = (progress or run).get("pause_reason") if paused else None
    changed = state != previous or reason != run.get("pause_reason")
    logged = run["last_progress_ts"]
    due = logged is None or now_epoch - epoch(logged) >= RUN_PROGRESS_LOG_SECONDS
    if changed or (progress is not None and due):
        _record_state(server, run["id"], state, pause_reason=reason)
    if previous == "stalled":
        _resolve_stalled_alerts(server, run["id"])
