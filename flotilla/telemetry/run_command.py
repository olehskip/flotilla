"""Launch detached tracked commands and publish status through the board socket."""

import asyncio
import fcntl
import json
import math
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from flotilla.coordination.tools import call_serve
from flotilla.infra.artifacts import forbidden, protected_roots
from flotilla.telemetry.run_parsers import DEFAULT_PARSER
from flotilla.telemetry.runs import ACTIVE_STATES


def _call(state, tool, **args):
    """Call a board tool as the current session."""
    ok, reply = asyncio.run(
        call_serve(
            state / "flotilla.sock",
            os.environ["FLOTILLA_ID"],
            tool,
            args,
            delegate_id=os.environ.get("FLOTILLA_DELEGATE"),
        )
    )
    if not ok:
        raise ValueError(reply)
    return json.loads(reply)


def _number(value):
    """Parse a finite CLI number before sending JSON."""
    try:
        number = float(value)
    except ValueError:
        number = math.nan
    if not math.isfinite(number):
        raise ValueError("expected a finite number")
    return number


def update(state, run_id, status, *, supervisor_pid=None):
    """Publish a structured run status."""
    if "state" not in status:
        raise ValueError("--state is required")
    for field in ("done", "total", "eta_seconds"):
        if field in status:
            status[field] = _number(status[field])
    if "summary" in status:
        status["summary"] = json.loads(status["summary"])
    return _call(
        state, "run_status", id=run_id, status=status, supervisor_pid=supervisor_pid
    )


def launch(state, command, options):
    """Pass the command privately and wait only for the registration response."""
    if not options.get("name", "").strip():
        raise ValueError("--name is required")
    if options["after_any"] and not options.get("after"):
        raise ValueError("--after-any requires --after")
    options["stall_minutes"] = _number(options.pop("stall", 15))
    options.setdefault("parser", DEFAULT_PARSER)
    supervisor = subprocess.Popen(
        [sys.executable, "-P", "-m", "flotilla.telemetry.run_command"],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    with supervisor.stdin, supervisor.stdout:
        json.dump([str(state), command, options], supervisor.stdin)
        supervisor.stdin.close()
        line = supervisor.stdout.readline()
    if not line:
        raise ValueError("could not register run")
    reply = json.loads(line)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply


def _open_log(state, path):
    """Append to a regular log or create a private, unique default."""
    target = (
        Path(tempfile.gettempdir() if path is None else path).expanduser().absolute()
    )
    if forbidden(target.resolve(), protected_roots(state)):
        raise ValueError("cannot write a protected log path")
    created = False
    if path is None:
        fd, path = tempfile.mkstemp(prefix="flotilla-run-", suffix=".log", dir=target)
        created = True
    else:
        path = target
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | flags, 0o600)
            created = True
        except FileExistsError:
            fd = os.open(path, flags, 0o600)
    output = os.fdopen(fd, "ab", buffering=0)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected a regular log without hard links")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        output.close()
        if created:
            Path(path).unlink(missing_ok=True)
        raise
    return output, str(path), created


_TRANSIENT_CALL_ERRORS = frozenset(
    {
        "flotilla serve is not running",
        "flotilla serve failed on this request",
    }
)


def _call_until(state, tool, is_terminated, **args):
    """Retry transient board socket outages while waiting for a dependency."""
    while not is_terminated():
        try:
            return _call(state, tool, **args)
        except OSError:
            pass
        except ValueError as error:
            if str(error) not in _TRANSIENT_CALL_ERRORS:
                raise
        if is_terminated():
            return None
        time.sleep(0.5)
    return None


def _still_owned(state, run_id, pid, is_terminated):
    """Return False once the run registration has been replaced, ended, or removed."""
    try:
        own = _call_until(state, "run_dependency", is_terminated, id=run_id)
    except ValueError:
        return False
    if own is None:
        return True
    return (
        own["state"] in ACTIVE_STATES
        and bool(own.get("supervised"))
        and own.get("pid") == pid
    )


def _supervise(
    state, command, *, after=None, after_any=False, cwd=None, log=None, **track
):
    """Register before launch and record the child's exit even on launch failure."""
    child = None
    terminated = False

    def terminate(signum, frame):
        """Forward termination to the whole command group."""
        nonlocal terminated
        terminated = True
        if child is not None:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, terminate)
    dependency = _call(state, "run_dependency", id=after) if after is not None else None
    if dependency and dependency["name"] == track["name"].strip():
        raise ValueError("a run cannot replace its own dependency")
    output, path, created = _open_log(state, log)
    with output:
        pid = os.getpid()
        try:
            registered = _call(
                state, "track_run", log=path, pid=pid, supervised=True, **track
            )
        except (ValueError, OSError):
            if created:
                Path(path).unlink(missing_ok=True)
            raise
        run_id = registered["id"]
        started = time.monotonic()
        code = 1
        write_final = True
        try:
            waiting = dependency and dependency["state"] in ACTIVE_STATES
            if waiting:
                update(
                    state,
                    run_id,
                    {"state": "paused", "pause_reason": f"Waiting for {after}"},
                    supervisor_pid=pid,
                )
            print(
                json.dumps(
                    {
                        "id": run_id,
                        "pid": pid,
                        "name": track["name"].strip(),
                        "log": path,
                        "status": "paused" if waiting else "running",
                    }
                ),
                flush=True,
            )
            sys.stdout.close()
            is_terminated = lambda: terminated  # noqa: E731
            if waiting:
                original = dependency["started_ts"]
                while dependency["state"] in ACTIVE_STATES and not terminated:
                    time.sleep(0.5)
                    if terminated:
                        return
                    if not _still_owned(state, run_id, pid, is_terminated):
                        write_final = False
                        return
                    dependency = _call_until(
                        state, "run_dependency", is_terminated, id=after
                    )
                    if dependency is None:
                        return
                    if dependency["started_ts"] != original:
                        return
            if dependency and dependency["state"] != "ended" and not after_any:
                return
            if waiting and not terminated:
                try:
                    updated = _call_until(
                        state,
                        "run_status",
                        is_terminated,
                        id=run_id,
                        status={"state": "working"},
                        supervisor_pid=pid,
                    )
                except ValueError:
                    write_final = False
                    return
                if updated is None:
                    return
            if terminated:
                return
            code = 127
            child = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            if terminated:
                terminate(signal.SIGTERM, None)
            code = child.wait()
        finally:
            if write_final:
                result = {
                    "finished" if code == 0 else "failed": True,
                    "summary": {
                        "exit": code,
                        "elapsed_seconds": time.monotonic() - started,
                    },
                }
                output.write(
                    ("\nFLOTILLA_PROGRESS " + json.dumps(result) + "\n").encode()
                )


if __name__ == "__main__":
    state, command, options = json.load(sys.stdin)
    try:
        _supervise(Path(state), command, **options)
    except (ValueError, OSError) as error:
        if not sys.stdout.closed:
            message = (
                str(error)
                if isinstance(error, ValueError)
                else "cannot open log or contact serve"
            )
            print(json.dumps({"error": message}))
