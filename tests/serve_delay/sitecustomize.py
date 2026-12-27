"""Put first on PYTHONPATH by tests/test_up_and_stop_hold.py. In a `flotilla serve` process only (no other process
the tests start), it makes serve slow the way a loaded host does:

- FLOTILLA_TEST_SERVE_DELAY: seconds serve sleeps before it starts at all;
- FLOTILLA_TEST_BIND_DELAY: seconds every TCP (IPv4/IPv6) bind of serve sleeps before it binds.

It changes no flotilla code: it only delays the process start and the OS call."""

import os
import socket
import sys
import time


def _is_serve() -> bool:
    args = list(getattr(sys, "orig_argv", sys.argv))
    names = [os.path.basename(a) for a in args]
    return "serve" in args and "flotilla" in names


if _is_serve():
    _bind_delay = float(os.environ.get("FLOTILLA_TEST_BIND_DELAY") or 0)
    if _bind_delay > 0:
        _bind = socket.socket.bind

        def bind(self, address, _bind=_bind):
            if self.family in (socket.AF_INET, socket.AF_INET6):
                time.sleep(_bind_delay)
            return _bind(self, address)

        socket.socket.bind = bind
    _serve_delay = float(os.environ.get("FLOTILLA_TEST_SERVE_DELAY") or 0)
    if _serve_delay > 0:
        time.sleep(_serve_delay)
