"""In-process FastAPI TestClient harness for pure HTTP/log flotilla tests.

Provides `InprocFlotilla` (same API as `conftest.Flotilla` for server HTTP routes, seed events, restart, and log
inspection) without spawning `uvicorn`/`flotilla serve` subprocesses.
"""

import base64
import json
import logging
import sqlite3
import time
from contextlib import ExitStack
from pathlib import Path

import pytest
from conftest import Flotilla, wait_for
from fastapi.testclient import TestClient

from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.log import import_jsonl
from flotilla.server import Config, Server, make_state

PW_HASH = hash_password("pw") + "\n"


def _basic_header(user: str, password: str) -> str:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return f"Basic {tok}"


class _Headers(dict):
    """Case-insensitive header mapping matching HTTPMessage's get_content_type()."""

    def get(self, key, default=None):
        if key in self:
            return dict.get(self, key)
        lk = key.lower()
        for k, v in self.items():
            if k.lower() == lk:
                return v
        return default

    def get_content_type(self) -> str:
        raw = self.get("content-type", "") or ""
        return raw.split(";", 1)[0].strip().lower()


class InprocFlotilla(Flotilla):
    """Flotilla harness backed by an in-process Server + FastAPI TestClient."""

    def __init__(self):
        super().__init__()
        self._server: Server | None = None
        self._client: TestClient | None = None
        self._lifecycle: ExitStack | None = None

    def start_server(self, password=True, serve_commit=None, **extra_env):
        if extra_env:
            raise AssertionError(f"InprocFlotilla does not apply process env overrides: {extra_env!r}")
        if self._server is not None:
            return
        self.state.mkdir(parents=True, exist_ok=True)
        if password:
            passwd = self.state / "passwd"
            passwd.write_text(PW_HASH)
            passwd.chmod(0o600)
        dist = Path(self.dist).resolve()
        agy_home = self.base / "agy_home"
        agy_home.mkdir(exist_ok=True)
        cfg = Config(
            home=self.home,
            claude_home=self.claude_home,
            harness=self.harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
            agy_home=agy_home,
        )
        previous_registry = (R.settings, R.flotilla)
        access = logging.getLogger("flotilla.access")
        previous_logging = (list(access.handlers), access.level, access.propagate)
        owned_handlers: list[logging.Handler] = []

        def restore_globals():
            R.settings, R.flotilla = previous_registry
            handlers, level, propagate = previous_logging
            for handler in list(access.handlers):
                access.removeHandler(handler)
            for handler in owned_handlers:
                handler.close()
            for handler in handlers:
                access.addHandler(handler)
            access.setLevel(level)
            access.propagate = propagate

        with ExitStack() as lifecycle:
            lifecycle.callback(restore_globals)
            for handler in previous_logging[0]:
                access.removeHandler(handler)
            import_jsonl(make_state(cfg) / "events.jsonl", cfg.db)
            server = Server(cfg)
            server.log.db.close()
            server.log.db = sqlite3.connect(cfg.state / "flotilla.db", check_same_thread=False)
            lifecycle.callback(server.log.db.close)
            server.log.db.row_factory = sqlite3.Row
            server.log.db.execute("PRAGMA journal_mode=WAL")
            server.log.db.execute("PRAGMA synchronous=NORMAL")
            if serve_commit is not None:
                server.log.append({"type": "serve_revision", "commit": serve_commit, "code_commit": serve_commit})
            R.init_sync(cfg)
            R.flotilla = server
            try:
                app = create_app(self.state / "passwd", dist)
            finally:
                owned_handlers.extend(access.handlers)
            client = TestClient(app, raise_server_exceptions=False)
            lifecycle.callback(client.close)
            self._server = server
            self._client = client
            self._lifecycle = lifecycle.pop_all()

    def stop_server(self) -> int | None:
        if self._lifecycle is not None:
            try:
                self._lifecycle.close()
            finally:
                self._lifecycle = None
                self._client = None
                self._server = None
        return 0

    @property
    def origin(self) -> str:
        return "http://testserver"

    def http(self, path, user="flotilla", password="pw", auth=True):
        return self.request("GET", path, user=user, password=password, auth=auth)

    def request(self, method, path, body=None, headers=None, user="flotilla", password="pw", auth=True):
        assert self._client is not None, "call start_server() first"
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        hdrs = dict(headers or {})
        if auth and "Authorization" not in hdrs and "authorization" not in hdrs:
            hdrs["Authorization"] = _basic_header(user, password)
        r = self._client.request(method, path, content=body, headers=hdrs)
        return r.status_code, _Headers(r.headers), r.content

    def add_session(self, name: str, sid: str | None = None, *, agent: str = "claude") -> str:
        import uuid

        assert self._server is not None, "call start_server() first"
        sid = sid or uuid.uuid4().hex
        self._server.log.append(
            {
                "type": "session_new",
                "name": name,
                "id": sid,
                "agent": agent,
                "screen": f"flotilla_{name}",
                "dir": str(self.home),
                "session_id": str(uuid.uuid4()),
            }
        )
        return sid

    def call_tool(self, _session: str, _tool: str, /, **args) -> dict:
        import asyncio

        from flotilla.coordination import tool_ops

        assert self._server is not None, "call start_server() first"
        code, out = asyncio.run(tool_ops.answer_tool(self._server, _session, {"tool": _tool, "args": args}))
        if code != 0:
            raise RuntimeError(out)
        return json.loads(out)

    def call_sdk_tool(self, sid: str, tool: str, arguments: dict) -> dict:
        import asyncio

        from flotilla.coordination import tool_ops

        assert self._server is not None, "call start_server() first"
        code, out = asyncio.run(
            tool_ops.call_sdk_tool(
                self._server, {"op": "tool", "session_id": sid, "tool": tool, "arguments": arguments}
            )
        )
        return {"code": code, "message": out}

    def cleanup(self):
        try:
            self.stop_server()
        finally:
            super().cleanup()


@pytest.fixture
def inproc():
    f = InprocFlotilla()
    try:
        yield f
    finally:
        f.cleanup()
