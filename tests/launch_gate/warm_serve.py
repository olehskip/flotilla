"""Preload server imports once per worker, then fork a new SDK test server per request."""

import json
import os
import select
import signal
import subprocess
import sys
import threading


def fork_servers():
    """Run in sitecustomize before the watchdog thread and the real -m flotilla entry point."""
    import flotilla.app  # noqa: F401
    import flotilla.cli  # noqa: F401

    if threading.active_count() != 1:
        raise RuntimeError("server imports started a thread")
    print("ready", flush=True)
    for line in sys.stdin.buffer:
        env, log = json.loads(line)
        pid = os.fork()
        if pid == 0:
            os.setsid()
            with open(os.devnull, "rb") as stdin, open(log, "ab") as output:
                os.dup2(stdin.fileno(), 0)
                os.dup2(output.fileno(), 1)
                os.dup2(output.fileno(), 2)
            os.environ.clear()
            os.environ.update(env)
            return
        print(pid, flush=True)
        # Keep the PID reserved until the worker knows it can no longer signal this child.
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        print("exited", flush=True)
        sys.stdin.buffer.read(1)
        _, status = os.waitpid(pid, 0)
        print(os.waitstatus_to_exitcode(status), flush=True)
    os._exit(0)


class WarmServe:
    """Own a single-threaded preloader and at most one running child."""

    def __init__(self, repo, env):
        self.parent = subprocess.Popen(
            [sys.executable, "-m", "flotilla", "serve"],
            cwd=repo,
            env=dict(env, FLOTILLA_HOME=env["HOME"], FLOTILLA_FRONTEND_DIST=env["HOME"], FLOTILLA_TEST_PRELOAD="1"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        try:
            if self._read() != b"ready\n":
                raise RuntimeError("serve preloader did not start")
        except BaseException:
            self.parent.kill()
            self.parent.wait(timeout=5)
            raise
        self.returncode = 0

    def _read(self):
        """Bound the initial import and fork handshake."""
        if not select.select([self.parent.stdout], [], [], 30)[0]:
            raise subprocess.TimeoutExpired(self.parent.args, 30)
        return self.parent.stdout.readline()

    def start(self, env, log):
        """Pass only this launch's environment and log to a fresh child."""
        assert self.poll() is not None
        self.parent.stdin.write(json.dumps([env, str(log)]).encode() + b"\n")
        self.pid = int(self._read())
        self.returncode = None
        return self

    def poll(self):
        """Read the real exit status when the preloader reaps its child."""
        if self.returncode is None and select.select([self.parent.stdout], [], [], 0)[0]:
            if self.parent.stdout.readline() != b"exited\n":
                raise RuntimeError("serve preloader exited while running a test")
            self.parent.stdin.write(b"\n")
            self.returncode = int(self._read())
        return self.returncode

    def wait(self, timeout):
        """Wait for the child's status with the same bound as Popen.wait."""
        if self.returncode is None and not select.select([self.parent.stdout], [], [], timeout)[0]:
            raise subprocess.TimeoutExpired(self.parent.args, timeout)
        return self.poll()

    def send_signal(self, sig):
        """Signal only the exact child that was started."""
        try:
            if self.poll() is None:
                os.kill(self.pid, sig)
        except ProcessLookupError:
            pass

    def close(self):
        """Close the command pipe and reap the preloader."""
        try:
            if self.poll() is None:
                self.send_signal(signal.SIGKILL)
                self.wait(5)
            self.parent.stdin.close()
            self.parent.wait(timeout=5)
        except BaseException:
            if self.returncode is None and hasattr(self, "pid"):
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                self.parent.kill()
                self.parent.wait(timeout=5)
            except BaseException:
                pass
            raise
        finally:
            for pipe in (self.parent.stdin, self.parent.stdout):
                try:
                    if pipe and not pipe.closed:
                        pipe.close()
                except OSError:
                    pass
