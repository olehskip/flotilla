"""Reusable builders for isolated server, runner, Telegram and manager tests."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import wait_for
from ctl_fixtures import events_of, post, start
from mcp_fixtures import mcp_session, stable_id
from sdk_fixtures import FakeServe, RunnerConn, runner_sock, start_runner
from telegram_fixtures import CHAT, TOKEN, FakeTelegram, buttons
from test_ctl_new import git, make_repo
from test_serve_socket_requests import ask as socket_request

from flotilla.coordination import tool_ops
from flotilla.safety.auth import AuthConfig
from flotilla.server import Config, Server


def basic_header(user="flotilla", password="pw"):
    """Build the HTTP Basic credentials used by local login tests."""
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def password_auth(harness, mode="local", **options):
    """Use the harness's isolated password file and state directory."""
    return AuthConfig(mode=mode, passwd=harness.passwd, state_dir=harness.state, **options)


def local_login(client, origin="http://testserver", next_path="/"):
    """Submit the standard local credentials to the auth endpoint."""
    return client.post(
        "/auth/login", json={"username": "flotilla", "password": "pw", "next": next_path}, headers={"Origin": origin}
    )


@contextmanager
def running_runner(sdk, *args, **kwargs):
    """Stop the SDK runner even when a test fails."""
    runner = start_runner(sdk, *args, **kwargs)
    try:
        yield runner
    finally:
        runner.stop()


@contextmanager
def connected_runner(sdk):
    """Close the socket before stopping the standalone runner."""
    with running_runner(sdk) as runner, closing(RunnerConn(runner_sock(sdk, runner.sid))) as conn:
        yield runner, conn


@contextmanager
def fake_serve(sdk, **kwargs):
    """Record runner requests on the isolated board socket."""
    serve = FakeServe(sdk.sock, **kwargs)
    try:
        yield serve
    finally:
        serve.close()


TG_WAIT = 30
WAITING = "Waiting for approval on the flotilla board."
LINKED = "Linked to flotilla."


@pytest.fixture
def tg(mc):
    """The mc flotilla (board MCP fakes) plus a fake Telegram API; .telegram is the fake."""
    fake = FakeTelegram()
    mc.telegram = fake
    yield mc
    fake.close()


def start_tg(flotilla, token=True, chat_id=CHAT, **extra):
    env = {"FLOTILLA_TELEGRAM_API": flotilla.telegram.url}
    if token:
        env["FLOTILLA_TELEGRAM_TOKEN"] = TOKEN
    if chat_id is not None:
        env["FLOTILLA_TELEGRAM_CHAT_ID"] = str(chat_id)
    env.update(extra)
    start(flotilla, **env)


def texts_to(fake, chat):
    return [c["params"].get("text", "") for c in fake.sent(chat)]


def pending(flotilla):
    """The pending link requests listed by GET /api/telegram (the list of dicts with a chat_id)."""

    def find(obj):
        if isinstance(obj, list) and obj and all(isinstance(x, dict) and "chat_id" in x for x in obj):
            return obj
        if isinstance(obj, dict):
            for k, v in obj.items():
                if "pending" in k and isinstance(v, list):
                    return v
            for v in obj.values():
                got = find(v)
                if got is not None:
                    return got
        return None

    return find(flotilla.get_json("/api/telegram")) or []


def pending_ids(flotilla):
    return sorted(int(r["chat_id"]) for r in pending(flotilla))


def processed(fake, update):
    """Wait for the poll following this update."""
    assert wait_for(
        lambda: any(int(c["params"].get("offset", 0)) > update["update_id"] for c in fake.of("getUpdates")),
        TG_WAIT,
        0.03,
    )


def request(flotilla, chat=CHAT, **kw):
    """Request approval and capture the identity displayed on the board."""
    fake = flotilla.telegram
    before = len(fake.sent(chat))
    processed(fake, fake.message(chat, "/status", **kw))
    assert pending_ids(flotilla) == [chat]
    assert wait_for(lambda: WAITING in texts_to(fake, chat)[before:], TG_WAIT, 0.03)
    [req] = pending(flotilla)
    assert req.get("request_id")
    return {"chat_id": chat, "request_id": req["request_id"]}


def approve(flotilla, identity):
    """Approve a pending request and wait for a fresh acknowledgement."""
    chat = identity["chat_id"]
    before = len(flotilla.telegram.sent(chat))
    status, _, body = flotilla.post_json("/api/telegram/approve", identity)
    assert status == 200, body[:300]
    assert wait_for(lambda: LINKED in texts_to(flotilla.telegram, chat)[before:], TG_WAIT, 0.03)


def link(flotilla, chat=CHAT):
    approve(flotilla, request(flotilla, chat))


def wait_sent(fake, predicate, timeout=TG_WAIT, after=0):
    wait_for(lambda: [c for c in fake.sent(CHAT)[after:] if predicate(c["params"].get("text", ""))], timeout, 0.03)
    return [c for c in fake.sent(CHAT)[after:] if predicate(c["params"].get("text", ""))]


def delivered_id(fake, predicate, after=0):
    return next(mid for params, mid in fake.delivered[after:] if predicate(params.get("text", "")))


def board_link(flotilla, n):
    return f"http://127.0.0.1:{flotilla.port}/sessions/{n}"


def start_linked(tg):
    """Start the bot and approve its group before posting alerts."""
    start_tg(tg)
    link(tg)
    return tg.telegram


def worktree_owner(board, repo, **env):
    """Start the board and create an owner in the repository under test."""
    start(board, **env)
    return mcp_session(board, "owner", "--dir", str(repo))


def commit(repo, content):
    """Commit a change to the shared test file and return the new tip."""
    (repo / "a.txt").write_text(content)
    git("add", "a.txt", cwd=repo)
    git("commit", "-qm", content.strip(), cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo)


@pytest.fixture
def history(sdk_env):
    """Give main, release and the source checkout different tips."""
    repo = make_repo(sdk_env)
    main = git("rev-parse", "HEAD", cwd=repo)
    git("switch", "-qc", "source", cwd=repo)
    release = commit(repo, "release\n")
    git("tag", "release", cwd=repo)
    source = commit(repo, "source\n")
    return repo, main, release, source


def snapshot(repo):
    """Capture registered Git worktrees and refs to detect partial writes."""
    return git("worktree", "list", "--porcelain", cwd=repo), git("show-ref", cwd=repo)


def start_manager(board):
    """Start the board and its creator manager."""
    start(board)
    return manager(board)


def policy(board, key, mode):
    """Set one board policy through the authenticated route."""
    status, payload = post(board, "/api/settings", {key: mode})
    assert status == 200 and payload.get(key) == mode, (status, payload)


def manager(board, name="creator"):
    """Launch a fake SDK manager and return its MCP tools."""
    actual, _, tools = mcp_session(board, name, "--role", "manager")
    assert actual == name
    return tools


def tool_call(board, name, tool, args, **extra):
    """Reach the server-side MCP authorization even when tool discovery hides it."""
    req = {"op": "sdk_tool", "id": stable_id(board, name), "tool": tool, "args": args}
    return socket_request(board, json.dumps({**req, **extra}).encode())


def manager_pending(board, request_id):
    """Read the unique durable approval alert for one request."""
    rows = [
        row for row in board.get_json("/api/user-alerts") if (row.get("data") or {}).get("request_id") == request_id
    ]
    assert len(rows) == 1, rows
    return rows[0]


def decide(board, request_id, decision):
    """Send an authenticated board decision."""
    return post(board, f"/api/session-start-requests/{request_id}/decision", {"decision": decision})


def terminal(board, request_id, outcome):
    """Wait for one durable completed transition."""
    found = wait_for(
        lambda: [event for event in events_of(board, "manager_action_finished") if event["id"] == request_id], 20
    )
    assert found and len(found) == 1 and found[0]["status"] == outcome, found
    assert wait_for(lambda: manager_pending(board, request_id)["resolved_ts"], 10)
    return found[0]


def outcome_notice(board, request_id, kind, status, *, name="creator"):
    """Check that the requesting fake obtains one correlated terminal envelope."""

    sid = board.board()["sessions"][name]["session_id"]

    def matching():
        return [
            line
            for message in board.sdk_inbox(sid)
            if (line := board.as_text(message)).startswith(f'<flotilla-alert kind="{kind}"')
            and f'request_id="{request_id}"' in line.partition(">")[0]
        ]

    delivered = wait_for(matching, 20)
    assert delivered and len(delivered) == 1 and f'status="{status}"' in delivered[0], delivered
    return delivered[0]


def manager_card(fake, prior, request_id, marker=None):
    """Find a new approval card by callback IDs or by the requested worker."""

    def find():
        for params, mid in fake.delivered[prior:]:
            keyboard = dict(buttons({"params": params}))
            if marker is None:
                matches = (
                    keyboard.get("Allow") == f"mgr:a:{request_id}" and keyboard.get("Deny") == f"mgr:d:{request_id}"
                )
            else:
                matches = marker in params.get("text", "") and {"Allow", "Deny"} <= keyboard.keys()
            if matches:
                return mid, params.get("text", ""), keyboard

    card = wait_for(find, 20, 0.05)
    assert card, (request_id, fake.delivered[prior:])
    return card


def press_manager_card(tg, mid, callback, request_id, kind, decision, status):
    """Reject an outsider, accept the linked sender and verify decision replay."""
    fake = tg.telegram
    processed(fake, fake.press(CHAT, mid, callback, from_id=43))
    assert manager_pending(tg, request_id)["data"]["status"] == "pending_approval"
    assert not [e for e in events_of(tg, "manager_action_decided") if e["id"] == request_id]
    processed(fake, fake.press(CHAT, mid, callback))
    terminal(tg, request_id, status)
    outcome_notice(tg, request_id, kind, status)
    assert decide(tg, request_id, decision)[1]["status"] == status
    opposite = "deny" if decision == "allow" else "allow"
    assert decide(tg, request_id, opposite)[0] == 409


def seed_session(
    server, name, directory, session_id, *, driver, kind, running, role="worker", agent=None, sid=None, ts_offset=None
):
    """Append creation and state events, retaining legacy sessions without a driver."""
    created = dict(
        type="session_new",
        id=sid or uuid.uuid4().hex,
        name=name,
        kind=kind,
        agent=agent or driver or "claude",
        role=role,
        screen=f"flotilla_{name}",
        dir=str(directory),
        session_id=session_id,
    )
    if driver is not None:
        created["driver"] = driver
    state = dict(
        type="session_state",
        name=name,
        running=running,
        at_shell=False,
        attached=False,
        status="idle" if running else "stopped",
        session_id=session_id,
        cwd=str(directory),
    )
    if ts_offset is not None:
        created["ts"] = f"2026-12-20T10:00:{ts_offset:02d}.000Z"
        state["ts"] = f"2026-12-20T10:01:{ts_offset:02d}.000Z"
    server.log.append(created)
    server.log.append(state)


def _add_sdk_session(
    board,
    name: str = "alpha",
    *,
    sid: str | None = None,
    session_dir: Path | None = None,
    role: str = "worker",
    kind: str = "sdk",
    driver: str = "claude",
    running: bool = True,
    hibernated: bool = False,
) -> tuple[str, Path]:
    """Seed a session with an isolated working directory on an in-process server."""
    sid = sid or f"sid-{name}-{uuid.uuid4().hex[:8]}"
    if session_dir is None:
        session_dir = board.base / "work" / name
        session_dir.mkdir(parents=True, exist_ok=True)
    conv_id = f"conv-{name}-{uuid.uuid4().hex[:8]}"
    seed_session(
        board._server, name, session_dir, conv_id, driver=driver, kind=kind, running=running, role=role, sid=sid
    )
    if hibernated:
        board._server.log.append(
            {"type": "session_hibernated", "session": sid, "hibernated": True, "reason": "idle", "add_dirs": None}
        )
    return sid, session_dir


def _answer_tool(
    board, session_name: str, tool_name: str, args: object, *, delegate: str | None = None
) -> tuple[int, str]:
    payload: dict = {"tool": tool_name, "args": args}
    if delegate is not None:
        payload["delegate"] = delegate
    return asyncio.run(tool_ops.answer_tool(board._server, session_name, payload))


@dataclass
class NativeStores:
    """Isolated temporary roots for all four native agent stores."""

    claude_home: Path
    codex_home: Path
    xdg_data_home: Path
    agy_home: Path
    user_home: Path

    @classmethod
    def under(cls, root: Path, *, claude_home: Path | None = None, user_home: Path | None = None) -> NativeStores:
        return cls(
            claude_home=claude_home or (root / "claude_home"),
            codex_home=root / "codex_home",
            xdg_data_home=root / "xdg_data",
            agy_home=root / "agy_home",
            user_home=user_home or (root / "user_home"),
        )

    def env_overrides(self) -> dict[str, str | None]:
        return {
            "HOME": str(self.user_home),
            "FLOTILLA_CLAUDE_HOME": str(self.claude_home),
            "CLAUDE_CONFIG_DIR": None,
            "CODEX_HOME": str(self.codex_home),
            "XDG_DATA_HOME": str(self.xdg_data_home),
            "FLOTILLA_AGY_HOME": str(self.agy_home),
        }

    def apply_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in self.env_overrides().items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

    def all_roots(self) -> list[Path]:
        return [self.claude_home, self.codex_home, self.xdg_data_home, self.agy_home]


def make_config(stores: NativeStores, base: Path) -> Config:
    """Build an isolated Config pointing at temp home and native stores."""
    harness = base / "harness.md"
    harness.parent.mkdir(parents=True, exist_ok=True)
    if not harness.exists():
        harness.write_text("rules\n")
    dist = base / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    return Config(
        home=base / "h",
        claude_home=stores.claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
        agy_home=stores.agy_home,
    )


def make_server(stores: NativeStores, base: Path) -> Server:
    """Build an in-memory Server with isolated storage roots."""
    return Server(make_config(stores, base))
