"""Specification tests for Private In-Thread Secret Request Cards (specs/secret-requests.md D1-D16)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import urlencode

import pytest
from _server_fixtures import _add_sdk_session, _answer_tool, tg as tg, link, processed, start_tg
from hypothesis import example, given
from hypothesis import strategies as st

from board_fixtures import at
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import assistant, events_of, now_ts, post, result, start, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import alert_lines, mcp_session, stable_id
from night_helpers import seed_events
from sdk_fixtures import inbox
from telegram_fixtures import CHAT, TOPICS
from test_auto_hibernate import sleep_event
from test_auto_reload import W1, _fake_link, _make_server, _session_new, _session_state, _stale_events, _ts
from test_r3_images import RED
from test_r3_mcp import RawStdio
from test_reload_runner import pause_screen_launch, release_screen_launch
from test_telegram import REPLY_HINT, board_link, find_kinds, tg_quiet, wait_sent

from flotilla.infra import artifacts
from flotilla.lifecycle import auto_hibernate, auto_reload
from flotilla import control
from flotilla.coordination import delegates
from flotilla.safety import secret_requests
from flotilla.lifecycle.chat import ChatReader
from flotilla.log import NAME_FIELDS, empty_board
from flotilla.coordination.messages import epoch
from flotilla.sdk import LINE_LIMIT
from flotilla.coordination.tools import TOOLS, tool, tools_for

SENTINEL = "FLOTILLA_SENTINEL_SECRET_9f8e7d6c5b4a"
ECHO_SENTINEL = "ECHO_SENTINEL_XYZ987"
CLAUDE_TOOL = "mcp__flotilla__request_secret"
AGY_TOOL = "Run mcp_flotilla_request_secret"

# Bash readonly or auto-mutated special variables that cannot hold an arbitrary user string across `source`.
_BASH_RESERVED_VARS = frozenset(
    "_ UID EUID PPID BASHOPTS SHELLOPTS BASH_VERSINFO LINENO SECONDS RANDOM SRANDOM EPOCHSECONDS EPOCHREALTIME "
    "BASHPID BASH_SUBSHELL SHLVL OPTIND OPTARG PWD OLDPWD IFS PATH".split()
)


# ---- Shared helpers


def _clock(hh: int, mm: int, ss: int) -> str:
    return f"2026-12-25T{hh:02d}:{mm:02d}:{ss:02d}.000Z"


def _bash_source_var(path: Path, env_var: str) -> str:
    """Source a secret .env file in bash and print the exact variable value without trailing newline."""
    proc = subprocess.run(
        ["bash", "-c", 'set -a; source "$1"; set +a; printf "%s" "${!2}"', "_", str(path), env_var],
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"bash failed ({proc.returncode}): {proc.stderr!r}"
    return proc.stdout.decode("utf-8")


def _perm_mcp_params(tool_name: str) -> dict:
    return {
        "sessionId": "acp-test",
        "toolCall": {
            "toolCallId": "tc1",
            "name": tool_name,
            "title": f"Run {tool_name}",
            "kind": "other",
            "status": "pending",
            "rawInput": {},
        },
        "options": [
            {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "reject_once", "name": "Reject once", "kind": "reject_once"},
        ],
    }


@asynccontextmanager
async def _socket_for(board):
    server = await asyncio.start_unix_server(board._server.handle_client, path=board.sock, limit=LINE_LIMIT)
    try:
        async with server:
            yield board.sock
    finally:
        board.sock.unlink(missing_ok=True)


async def _unix_request(sock: Path, payload: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(sock), limit=LINE_LIMIT)
    try:
        writer.write((json.dumps(payload) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        return json.loads(line.decode())
    finally:
        writer.close()
        await writer.wait_closed()


@contextmanager
def _stdio_mcp_tools(flotilla, caller: str):
    proc = subprocess.Popen(
        [sys.executable, "-m", "flotilla", "mcp-tools", "--role", "worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=REPO,
        env=flotilla.env(FLOTILLA_ID=stable_id(flotilla, caller), FLOTILLA_NAME=caller),
    )
    flotilla.procs.append(proc)
    try:
        rpc = RawStdio(proc)
        init = rpc.request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "secret-req-test", "version": "1"},
            },
        )
        assert "result" in init, init
        rpc.notify("notifications/initialized")
        yield rpc
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        if proc.stdout:
            proc.stdout.close()


# =============================================================================
# Pure unit tests: D2, D3, D8, D12, D14, D15, D16
# =============================================================================


@pytest.mark.parametrize(
    "name, expected",
    [
        ("stripe_key", "STRIPE_KEY"),
        ("9lives-key", "_9LIVES_KEY"),
        ("my.api-token_1", "MY_API_TOKEN_1"),
        ("9" + "a" * 130, "_9" + "A" * 126),
    ],
)
def test_d2_derive_env_var_rules(name, expected):
    """D2: Normalize names, prefix leading digits and truncate at 128."""
    derived = secret_requests.derive_env_var(name)
    assert derived == expected
    assert len(derived) == len(expected) <= 128
    assert secret_requests.ENV_VAR.fullmatch(derived)


def test_d2_safe_session_dir_name_is_single_safe_component():
    """D2/D4: safe_session_dir_name produces a safe single directory component with no slashes or dot traversal."""
    for raw in ("sid_alpha", "a/b/c", ".", "..", "weird:id?1"):
        encoded = secret_requests.safe_session_dir_name(raw)
        assert encoded and "/" not in encoded and "\\" not in encoded and encoded not in (".", ".."), (raw, encoded)
    assert secret_requests.safe_session_dir_name("a/b") != secret_requests.safe_session_dir_name("a_b")


def test_d2_validate_target_file_valid_and_rejected(tmp_path):
    """D2: validate_target_file accepts relative/absolute .env paths inside session_dir and rejects escapes and bad names."""
    session_dir = tmp_path / "workspace"
    (session_dir / "backend").mkdir(parents=True)
    (session_dir / ".git").mkdir()
    (session_dir / "state").mkdir()
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.env").write_text("X=1\n")

    for relative in (".env", ".env.local", "service.env", "backend/.env", "backend/.env.test"):
        target = session_dir / relative
        supplied = str(target) if relative == "backend/.env.test" else relative
        rel, resolved = secret_requests.validate_target_file(str(session_dir), state, supplied)
        assert (rel, resolved) == (relative, target.resolve())

    # Symlinks escaping session_dir (at target and above target)
    sym_file = session_dir / ".env.symlink"
    sym_file.symlink_to(outside / "real.env")
    sym_dir = session_dir / "linkdir"
    sym_dir.symlink_to(outside, target_is_directory=True)

    rejected = [
        "../.env",
        "backend/../../.env",
        "backend\\.env",
        ".env\x00",
        ".env\n",
        "pyproject.toml",
        ".bashrc",
        "env",
        "my.env.bak",
        ".git/.env",
        "state/.env",
        str(state / ".env"),
        str(state / "secrets" / ".env"),
        str(outside / ".env"),
        "missing_dir/.env",
        ".env.symlink",
        "linkdir/.env",
    ]
    for bad in rejected:
        with pytest.raises(control.Refused):
            secret_requests.validate_target_file(str(session_dir), state, bad)

    # Sessions without an existing dir are rejected
    for bad_dir in (None, "", str(tmp_path / "does_not_exist")):
        with pytest.raises(control.Refused):
            secret_requests.validate_target_file(bad_dir, state, ".env")


def test_d2_d3_tool_definition_schema_and_tool_call_unknown_args(tmp_path):
    """D2/D3: request_secret is exposed to workers, managers, and delegates with additionalProperties=False, and Tool.call rejects unknown keys."""
    assert "request_secret" in TOOLS
    for role in ("worker", "manager"):
        by_name = {t.name: t for t in tools_for(role)}
        assert "request_secret" in by_name, role
        schema = by_name["request_secret"].schema
        assert schema.get("additionalProperties") is False, schema
        assert set(schema.get("properties", {})) == {"name", "label", "description", "env_var", "target_file"}
        assert set(schema.get("required", ())) == {"name", "label"}

        del_names = {t.name for t in tools_for(role, delegate_id="d1")}
        assert "request_secret" in del_names, (role, del_names)

    # Tool.call rejects extra unknown keys locally without needing a live socket
    ok, msg = asyncio.run(
        tool("request_secret").call(
            tmp_path / "never.sock", "sid-1", {"name": "stripe_key", "label": "Stripe", "bogus": "nope"}
        )
    )
    assert (ok, msg) == (False, "invalid request_secret arguments")


@pytest.mark.parametrize(
    "access, claude_allowed, acp_allowed",
    [
        ("full", True, False),  # Full ACP delegates bypass prompts and deny unexpected requests.
        ("edit", True, True),
        ("read", False, False),
    ],
)
def test_d3_delegate_permission_decisions(tmp_path, access, claude_allowed, acp_allowed):
    """D3: Check request_secret decisions and denial reasons for each delegate mode."""
    for expected, (allowed, reason) in (
        (
            claude_allowed,
            delegates.claude_permission_decision(access, CLAUDE_TOOL, {"name": "k", "label": "L"}, str(tmp_path)),
        ),
        (
            acp_allowed,
            delegates.permission_decision(access, _perm_mcp_params("mcp_flotilla_request_secret"), str(tmp_path)),
        ),
    ):
        assert allowed is expected
        if allowed:
            assert reason is None
        else:
            assert isinstance(reason, str) and reason


@contextmanager
def _expect_erasure(path):
    """Verify removal and inspect the original inode after unlink."""
    size = path.stat().st_size
    assert size > 0
    with path.open("rb", buffering=0) as original:
        yield
        assert not path.exists()
        original.seek(0)
        assert original.read(size + 64) == b"\x00" * size


def test_d8_secure_unlink_zero_overwrites_and_removes_empty_parent(tmp_path):
    """D8: secure_unlink overwrites regular file bytes with NULs before unlinking, removes empty parent dir, and ignores missing/symlinks."""
    state = tmp_path / "state"
    p1 = secret_requests.write_secret_file(state, "sid-a", "sr1", "k1", "K1", "super-secret-value-1")
    p2 = secret_requests.write_secret_file(state, "sid-a", "sr2", "k2", "K2", "super-secret-value-2")
    parent = p1.parent
    with _expect_erasure(p1):
        assert secret_requests.secure_unlink(p1) is True
        assert parent.exists()  # p2 is still inside

    # Unlinking the last file removes the empty session directory
    assert secret_requests.secure_unlink(p2) is True
    assert not p2.exists()
    assert not parent.exists()

    # Missing file returns False
    assert secret_requests.secure_unlink(p2) is False

    # Symlink returns False and does not touch target
    real_target = tmp_path / "keep.txt"
    real_target.write_text("keep-me")
    sym = tmp_path / "sym.env"
    sym.symlink_to(real_target)
    assert secret_requests.secure_unlink(sym) is False
    assert real_target.read_text() == "keep-me"


def test_d12_protected_roots_and_secret_path(tmp_path):
    """D12: protected_roots includes state/secrets and its resolved path; secret_path flags state/secrets and .env.*."""
    state = tmp_path / "state"
    state.mkdir()
    roots = set(artifacts.protected_roots(state))
    assert state / "secrets" in roots
    assert (state / "secrets").resolve() in roots

    for sensitive in (
        state / "secrets" / "sid-1" / "sr1-key.env",
        Path("/tmp/work/state/secrets/a/b.env"),
        Path("/repo/.env"),
        Path("/repo/.env.local"),
        Path("/repo/.env.production"),
    ):
        assert artifacts.secret_path(sensitive) is True, sensitive

    for safe in (Path("/repo/README.md"), Path("/repo/docs/design.md"), Path("/repo/src/env_helper.py")):
        assert artifacts.secret_path(safe) is False, safe


def test_d14_chat_reader_recognizes_all_request_secret_forms():
    """D14: ChatReader attaches unlinked secret_request metadata for Claude, Antigravity, and call_mcp_tool forms."""
    args = {
        "name": "stripe_key",
        "label": "Stripe API key",
        "description": "Checkout",
        "env_var": "STRIPE_KEY",
        "target_file": ".env",
    }
    cases = [
        ("u1", CLAUDE_TOOL, args),
        ("u2", AGY_TOOL, {**args, "toolSummary": "Ask for stripe key"}),
        ("u3", "call_mcp_tool", {"ServerName": "flotilla", "ToolName": "request_secret", "Arguments": args}),
        ("u4", "Run call_mcp_tool", {"ServerName": "flotilla", "ToolName": "request_secret", "Arguments": args}),
    ]
    reader = ChatReader()
    for idx, (uid, tool_name, tool_input) in enumerate(cases):
        reader.add(
            assistant(
                _clock(10, 0, idx), f"m{idx}", [{"type": "tool_use", "id": uid, "name": tool_name, "input": tool_input}]
            )
        )
    # Unrelated calls that must NOT receive secret_request
    reader.add(
        assistant(
            _clock(10, 1, 0),
            "m_other",
            [
                {"type": "tool_use", "id": "u_tell", "name": "mcp__flotilla__tell", "input": args},
                {
                    "type": "tool_use",
                    "id": "u_other_srv",
                    "name": "call_mcp_tool",
                    "input": {"ServerName": "other", "ToolName": "request_secret", "Arguments": args},
                },
                {
                    "type": "tool_use",
                    "id": "u_other_tool",
                    "name": "call_mcp_tool",
                    "input": {"ServerName": "flotilla", "ToolName": "tell", "Arguments": args},
                },
            ],
        )
    )

    by_id = {item["id"]: item for item in reader.items if item.get("kind") == "tool"}
    for uid, _, _ in cases:
        sr = by_id[uid].get("secret_request")
        assert isinstance(sr, dict), (uid, by_id[uid])
        assert sr["id"] is None, sr
        assert sr["name"] == "stripe_key"
        assert sr["label"] == "Stripe API key"

    for uid in ("u_tell", "u_other_srv", "u_other_tool"):
        assert "secret_request" not in by_id[uid], by_id[uid]


def test_d14_chat_secret_requests_linking_rules():
    """D14: chat_secret_requests links by result id first, falls back to (name, label) within 60s, skips errors, and links each request once."""

    def item(
        ts: str,
        res: str | None,
        *,
        name: str = "stripe_key",
        label: str = "Stripe API key",
        error: bool = False,
        uid: str = "t1",
    ):
        return {
            "kind": "tool",
            "ts": ts,
            "tool": CLAUDE_TOOL,
            "input": json.dumps({"name": name, "label": label}),
            "result": res,
            "result_ts": ts if res is not None else None,
            "error": error,
            "id": uid,
            "secret_request": {"id": None, "name": name, "label": label},
        }

    def req(rid: str, ts: str, *, name: str = "stripe_key", label: str = "Stripe API key"):
        return {
            "id": rid,
            "session": "alpha",
            "session_id": "sid-alpha",
            "name": name,
            "label": label,
            "description": None,
            "env_var": "STRIPE_KEY",
            "target_file": None,
            "state": "pending",
            "file_path": None,
            "target_file_written": False,
            "ts": ts,
            "provided_ts": None,
            "declined_ts": None,
            "decline_reason": None,
            "revoked_ts": None,
        }

    # Result id takes precedence over earlier fallback call with identical (name, label)
    items = [item(_clock(10, 0, 0), "", uid="a"), item(_clock(10, 0, 5), '{"id": "sr1", "state": "pending"}', uid="b")]
    reqs = [req("sr1", _clock(10, 0, 6)), req("sr2", _clock(10, 0, 7))]
    linked = secret_requests.chat_secret_requests(items, reqs)
    assert {idx: v["id"] for idx, v in linked.items()} == {0: "sr2", 1: "sr1"}, linked

    # 60s slack boundary: 60s before call links; 61s before does not
    assert 0 in secret_requests.chat_secret_requests([item(_clock(10, 1, 0), "")], [req("sr1", _clock(10, 0, 0))])
    assert secret_requests.chat_secret_requests([item(_clock(10, 1, 0), "")], [req("sr1", _clock(9, 59, 59))]) == {}

    # Error tool call never links
    assert (
        secret_requests.chat_secret_requests(
            [item(_clock(10, 0, 0), "invalid", error=True)], [req("sr1", _clock(10, 0, 1))]
        )
        == {}
    )


def test_d15_auto_reload_and_auto_hibernate_blocked_by_pending_secrets(tmp_path, monkeypatch):
    """D15: pending secret requests block auto_reload and auto_hibernate with singular/plural reasons and clear once resolved."""
    import shutil

    minute = 60
    events = [
        *_stale_events(),
        {"type": "setting", "key": "auto_hibernate", "value": True, "ts": _ts(5)},
        {"type": "setting", "key": "auto_hibernate_minutes", "value": 1, "ts": _ts(5)},
    ]
    server, home = _make_server(tmp_path, events, prefix="sr-auto-")
    try:
        now_mono = 2000.0
        idle_age = max(getattr(auto_reload, "IDLE_SECONDS", 360), 10 * minute) + 60
        now_epoch = epoch(_ts(5)) + idle_age
        link = _fake_link(now_mono - idle_age)
        link.hibernate_safe = True
        link.input_queue = []
        link.add_dirs = None
        link.questions = {}
        link.running_subagents = []
        link.background_tasks = []
        link.running_delegates = []
        monkeypatch.setattr(server, "link", lambda name: link if name == "w1" else None)

        def check_pending(count):
            assert secret_requests.pending_count(server.log.board, W1) == count
            for policy in (auto_reload, auto_hibernate):
                args = server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch
                assert policy.eligible(*args) is (count == 0)
                status = policy.status(*args)
                if count:
                    assert status["state"] == "blocked", status
                    assert f"{count} open secret request{'s' if count > 1 else ''}" in status["reasons"], status
                else:
                    assert not any("secret request" in reason for reason in status["reasons"])

        check_pending(0)
        first = dict(session=W1, id="sr1", name="k1", label="Key 1", env_var="K1")
        second = dict(session=W1, id="sr2", name="k2", label="Key 2", env_var="K2")
        for count, fields in enumerate((first, second), 1):
            server.log.append(
                dict(type="secret_request", **fields, description=None, target_file=None, ts=_ts(9 + count))
            )
            check_pending(count)
        path = home / "state" / "secrets" / W1 / "sr1-k1.env"
        server.log.append(
            dict(
                type="secret_provided",
                **first,
                file_path=str(path),
                target_file=None,
                target_file_written=False,
                ts=_ts(12),
            )
        )
        check_pending(1)
        server.log.append(dict(type="secret_declined", **second, reason="mock", ts=_ts(13)))
        check_pending(0)
    finally:
        shutil.rmtree(home, ignore_errors=True)


_ENV_VAR_ST = st.from_regex(r"\A[A-Za-z_][A-Za-z0-9_]{0,31}\Z", fullmatch=True).filter(
    lambda v: v not in _BASH_RESERVED_VARS
)
_SECRET_VALUE_ST = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), min_size=1, max_size=1024
).filter(lambda s: 1 <= len(s.encode("utf-8")) <= 4096)


@given(env_var=_ENV_VAR_ST, value=_SECRET_VALUE_ST)
@example(env_var="STRIPE_KEY", value="single'quote\"double$HOME`id`\\slash")
@example(env_var="_KEY_1", value="line1\nline2\t  trailing \n")
@example(env_var="UNICODE_KEY", value="pässwörd-🔑-中文-Ω")
@example(env_var="MAX_4096", value="x" * 4096)
@example(env_var="DASH_VAL", value="-n -e --option")
def test_d16_property_write_secret_file_roundtrips_through_bash_and_secure_unlinks(env_var: str, value: str):
    """D16: write_secret_file writes a mode 0600 file inside 0700 dirs that bash sources to the exact original value, and secure_unlink removes it."""
    with tempfile.TemporaryDirectory(prefix="sr-prop-") as td:
        state = Path(td) / "state"
        path = secret_requests.write_secret_file(state, "sid-prop", "sr1", "prop_secret", env_var, value)
        assert path.is_file() and not path.is_symlink()
        assert stat.S_IMODE((state / "secrets").stat().st_mode) == 0o700
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert _bash_source_var(path, env_var) == value
        assert secret_requests.secure_unlink(path) is True
        assert not path.exists()


# =============================================================================
# In-process Server & HTTP API tests: D2-D10, D12, D14
# =============================================================================


def _request(board, name, label, *, session="alpha", **extra):
    """Create one pending secret through the real tool handler."""
    args = dict(name=name, label=label, **extra)
    code, message = _answer_tool(board, session, "request_secret", args)
    assert code == 0, message


def test_d2_answer_tool_validation_and_extremes(inproc):
    """D2: request_secret validates name, label, description, env_var, target_file, and unknown args without logging events on refusal."""
    inproc.start_server()
    sid, session_dir = _add_sdk_session(inproc, "alpha")
    (session_dir / "backend").mkdir()
    (session_dir / ".git").mkdir()
    (session_dir / "state").mkdir()

    def count_secret_events() -> int:
        return len(
            [
                e
                for e in inproc.events()
                if e["type"] in secret_requests.SECRET_EVENTS or e.get("kind") == "secret_request"
            ]
        )

    valid = {"name": "ok_name", "label": "Valid"}
    invalid = {
        "name": (
            "",
            "   ",
            "a" * 65,
            "../foo",
            "a/b",
            ".hidden",
            "-lead",
            "_lead",
            "bad\x00x",
            "bad\nx",
            "a b",
            123,
            None,
        ),
        "label": ("", "   \n\t ", "L" * 201, 42, None),
        "description": ("D" * 1001, 99, ["x"]),
        "env_var": ("1BAD", "FOO=BAR", "", "A" * 129, "FOO-BAR", "FOO BAR", 123),
        "target_file": (
            "../.env",
            "backend\\.env",
            ".env\x00",
            "pyproject.toml",
            ".bashrc",
            ".git/.env",
            "state/.env",
            "missing/.env",
        ),
    }
    for field, values in invalid.items():
        for value in values:
            code, msg = _answer_tool(inproc, "alpha", "request_secret", {**valid, field: value})
            assert code == 2 and msg, (field, value, code, msg)
        assert count_secret_events() == 0

    for malformed in ({**valid, "unexpected": True}, ["not", "a", "dict"]):
        assert _answer_tool(inproc, "alpha", "request_secret", malformed) == (2, "invalid request_secret arguments")
    assert count_secret_events() == 0

    # Boundary valid calls: trimmed name, 64-char name, 200-char label, 1000-char desc, whitespace desc -> None,
    # digit-leading name -> auto env_var, explicit 128-char env_var, blank target_file -> None, absolute target_file -> relative POSIX
    code, out1 = _answer_tool(
        inproc,
        "alpha",
        "request_secret",
        {"name": "  9lives-key  ", "label": "  " + "L" * 200 + "  ", "description": "   \t\n  ", "target_file": "   "},
    )
    assert code == 0, out1
    assert json.loads(out1) == {
        "id": "sr1",
        "name": "9lives-key",
        "label": "L" * 200,
        "description": None,
        "env_var": "_9LIVES_KEY",
        "target_file": None,
        "state": "pending",
    }

    code, out2 = _answer_tool(
        inproc,
        "alpha",
        "request_secret",
        {
            "name": "a" + "b" * 63,
            "label": "Max boundaries",
            "description": "D" * 1000,
            "env_var": "_" + "X" * 127,
            "target_file": str(session_dir / "backend" / ".env.local"),
        },
    )
    assert code == 0, out2
    assert json.loads(out2) == {
        "id": "sr2",
        "name": "a" + "b" * 63,
        "label": "Max boundaries",
        "description": "D" * 1000,
        "env_var": "_" + "X" * 127,
        "target_file": "backend/.env.local",
        "state": "pending",
    }

    # Session without an existing dir refuses target_file
    gone_dir = inproc.base / "gone_dir"
    assert not gone_dir.exists()
    _add_sdk_session(inproc, "nodir", session_dir=gone_dir)
    code, msg = _answer_tool(inproc, "nodir", "request_secret", {"name": "k", "label": "K", "target_file": ".env"})
    assert code == 2 and msg


def test_d3_server_delegate_and_non_sdk_session_enforcement(inproc):
    """D3: full and edit delegates succeed; read delegates, legacy screen sessions, and unknown session IDs are refused."""
    inproc.start_server()
    sid_alpha, session_dir = _add_sdk_session(inproc, "alpha")
    sid_screen, _ = _add_sdk_session(inproc, "legacy", kind="screen")

    for did, access in (("d_full", "full"), ("d_edit", "edit"), ("d_read", "read")):
        inproc._server.log.append(
            {
                "type": "delegate_start",
                "id": did,
                "session": sid_alpha,
                "agent": "claude",
                "access": access,
                "cwd": str(session_dir),
                "prompt_head": f"test {access}",
            }
        )

    # Direct answer_tool checks
    for mode, rid in (("full", "sr1"), ("edit", "sr2")):
        args = {"name": f"k_{mode}", "label": mode.title()}
        code, out = _answer_tool(inproc, "alpha", "request_secret", args, delegate=f"d_{mode}")
        assert code == 0 and json.loads(out)["id"] == rid, (code, out)

    code_read, out_read = _answer_tool(
        inproc, "alpha", "request_secret", {"name": "k_read", "label": "Read"}, delegate="d_read"
    )
    assert (code_read, out_read) == (2, "read-only delegates cannot request secrets")

    # Wire-level sdk_tool checks over the unix socket for legacy screen and unknown session IDs
    async def check_socket():
        async with _socket_for(inproc) as sock:

            async def submit(sid, name, label, **extra):
                return await _unix_request(
                    sock, dict(op="sdk_tool", id=sid, tool="request_secret", args=dict(name=name, label=label), **extra)
                )

            return (
                await submit(sid_alpha, "k_read2", "Read2", delegate="d_read"),
                await submit(sid_screen, "k_scr", "Legacy"),
                await submit("no-such-stable-id", "k_unk", "Unknown"),
            )

    res_read, res_screen, res_unknown = asyncio.run(check_socket())
    assert res_read == {"code": 2, "message": "read-only delegates cannot request secrets"}
    assert res_screen == {"code": 2, "message": "not a flotilla session"}
    assert res_unknown == {"code": 2, "message": "not a flotilla session"}


def test_d4_provide_creates_0600_file_logs_metadata_and_queues_non_secret_notice(inproc):
    """D4: POST /provide creates 0700/0600 secret file, logs secret_provided + user_alert_resolved, and queues non-secret notice."""
    inproc.start_server()
    sid_alpha, _ = _add_sdk_session(inproc, "alpha")
    _request(inproc, "stripe_key", "Stripe API key", description="Needed for checkout tests")
    [alert_ev] = [e for e in events_of(inproc, "user_alert") if e.get("kind") == "secret_request"]

    status, headers, raw = inproc.post_json("/api/secret-requests/sr1/provide", {"value": "sk-test-value-123"})
    assert status == 200, (status, raw)
    assert headers.get("Cache-Control") == "private, no-store"
    body = json.loads(raw)

    expected_dir = inproc.state / "secrets" / secret_requests.safe_session_dir_name(sid_alpha)
    expected_path = expected_dir / "sr1-stripe_key.env"

    assert body["id"] == "sr1"
    assert body["session"] == "alpha"
    assert body["session_id"] == sid_alpha
    assert body["name"] == "stripe_key"
    assert body["label"] == "Stripe API key"
    assert body["description"] == "Needed for checkout tests"
    assert body["env_var"] == "STRIPE_KEY"
    assert body["target_file"] is None
    assert body["state"] == "provided"
    assert body["file_path"] == str(expected_path)
    assert body["target_file_written"] is False
    assert isinstance(body["provided_ts"], str) and body["provided_ts"]
    assert body["declined_ts"] is None
    assert body["decline_reason"] is None
    assert body["revoked_ts"] is None
    assert "sk-test-value-123" not in raw.decode()
    assert not (set(body) & {"value", "length", "prefix", "suffix", "hash", "sha256"})

    # Directory & file modes and contents
    assert stat.S_IMODE((inproc.state / "secrets").stat().st_mode) == 0o700
    assert stat.S_IMODE(expected_dir.stat().st_mode) == 0o700
    assert expected_path.is_file() and not expected_path.is_symlink()
    assert stat.S_IMODE(expected_path.stat().st_mode) == 0o600
    assert _bash_source_var(expected_path, "STRIPE_KEY") == "sk-test-value-123"

    # Event log contains secret_provided and user_alert_resolved for sr1's alert
    ev_provided = events_of(inproc, "secret_provided")
    ev_resolved = [e for e in events_of(inproc, "user_alert_resolved") if e.get("id") == alert_ev["id"]]
    assert len(ev_provided) == 1 and len(ev_resolved) == 1
    assert strip_ts(ev_provided[0]) == {
        "type": "secret_provided",
        "id": "sr1",
        "session": sid_alpha,
        "name": "stripe_key",
        "label": "Stripe API key",
        "env_var": "STRIPE_KEY",
        "file_path": str(expected_path),
        "target_file": None,
        "target_file_written": False,
    }
    assert "sk-test-value-123" not in inproc.export()

    # Queued user_send contains non-secret delivery notice with exact shell load command
    [send_ev] = [e for e in events_of(inproc, "user_send") if e.get("to") == sid_alpha]
    text = send_ev["text"]
    assert "sr1" in text
    assert "Stripe API key" in text
    assert str(expected_path) in text
    assert f"set -a; source {shlex.quote(str(expected_path))}; set +a" in text
    assert "STRIPE_KEY" in text
    assert "Never print, echo, log, paste into chat, or commit" in text
    assert "sk-test-value-123" not in text


def test_d5_provide_with_target_file_create_replace_skip_and_symlink_409(inproc):
    """D5: target_file writes .env on default/true, replaces existing/export lines in place, skips on false, and 409s on symlink swap."""
    inproc.start_server()
    sid_alpha, session_dir = _add_sdk_session(inproc, "alpha")
    env_file = session_dir / ".env"

    # 1. Default write_target_file (omitted -> True) creates .env mode 0600
    _request(inproc, "stripe_key", "Stripe", env_var="STRIPE_KEY", target_file=".env")
    status, _, raw = inproc.post_json("/api/secret-requests/sr1/provide", {"value": "s1"})
    assert status == 200, raw
    body1 = json.loads(raw)
    assert body1["target_file_written"] is True
    assert env_file.is_file() and stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert _bash_source_var(Path(body1["file_path"]), "STRIPE_KEY") == "s1"
    assert _bash_source_var(env_file, "STRIPE_KEY") == "s1"
    sends1 = [e["text"] for e in events_of(inproc, "user_send") if e.get("to") == sid_alpha]
    assert "Also updated .env with STRIPE_KEY." in sends1[-1]

    # 2. Replaces existing export STRIPE_KEY= and plain STRIPE_KEY= lines in place, keeping other lines intact
    env_file.write_text("# header comment\nOTHER=keep\nexport STRIPE_KEY=old_val\nTAIL=also_keep\n")
    _request(inproc, "stripe_key2", "Stripe 2", env_var="STRIPE_KEY", target_file=".env")
    status, _, raw = inproc.post_json(
        "/api/secret-requests/sr2/provide", {"value": "s2-new", "write_target_file": True}
    )
    assert status == 200, raw
    assert json.loads(raw)["target_file_written"] is True
    lines = env_file.read_text().splitlines()
    assert lines[0] == "# header comment"
    assert lines[1] == "OTHER=keep"
    assert lines[3] == "TAIL=also_keep"
    assert len(lines) == 4
    assert _bash_source_var(env_file, "STRIPE_KEY") == "s2-new"

    # Also test plain (non-export) replacement and appending to an existing file without the var
    env_file.write_text("KEEP_A=1\nSTRIPE_KEY=plain_old\nKEEP_B=2\n")
    _request(inproc, "stripe_key2b", "Stripe 2b", env_var="STRIPE_KEY", target_file=".env")
    assert inproc.post_json("/api/secret-requests/sr3/provide", {"value": "s2b-new"})[0] == 200
    lines_b = env_file.read_text().splitlines()
    assert lines_b[0] == "KEEP_A=1" and lines_b[2] == "KEEP_B=2" and len(lines_b) == 3
    assert _bash_source_var(env_file, "STRIPE_KEY") == "s2b-new"

    # 3. write_target_file=False does not touch target_file
    env_local = session_dir / ".env.local"
    _request(inproc, "local_key", "Local", env_var="LOCAL_KEY", target_file=".env.local")
    status, _, raw = inproc.post_json("/api/secret-requests/sr4/provide", {"value": "s3", "write_target_file": False})
    assert status == 200, raw
    body3 = json.loads(raw)
    assert body3["target_file_written"] is False
    assert not env_local.exists()
    assert _bash_source_var(Path(body3["file_path"]), "LOCAL_KEY") == "s3"
    sends3 = [e["text"] for e in events_of(inproc, "user_send") if e.get("to") == sid_alpha]
    assert "Also updated .env.local" not in sends3[-1]

    # 4. Symlink swapped in between request and provide -> 409, neither file written, no secret_provided
    outside_target = inproc.base / "outside_victim"
    outside_target.write_text("UNTOUCHED\n")
    sym_env = session_dir / ".env.swap"
    _request(inproc, "swap_key", "Swap", env_var="SWAP_KEY", target_file=".env.swap")
    sym_env.symlink_to(outside_target)
    provided_before = len(events_of(inproc, "secret_provided"))
    status, _, raw = inproc.post_json("/api/secret-requests/sr5/provide", {"value": "should-not-write"})
    assert status == 409, (status, raw)
    assert "should-not-write" not in raw.decode()
    assert outside_target.read_text() == "UNTOUCHED\n"
    expected_sr5_file = inproc.state / "secrets" / secret_requests.safe_session_dir_name(sid_alpha) / "sr5-swap_key.env"
    assert not expected_sr5_file.exists()
    assert len(events_of(inproc, "secret_provided")) == provided_before


def test_d6_provide_errors_and_zero_echo_validation(inproc):
    """D6: POST /provide returns 404/409/422 appropriately and never echoes any part of submitted value."""
    inproc.start_server()
    _add_sdk_session(inproc, "alpha")
    for idx in range(1, 5):
        _request(inproc, f"k{idx}", f"Key {idx}")

    # 404 unknown id
    st_404, hdr_404, raw_404 = inproc.post_json("/api/secret-requests/sr999/provide", {"value": ECHO_SENTINEL})
    assert st_404 == 404 and ECHO_SENTINEL not in raw_404.decode()
    assert hdr_404.get("Cache-Control") == "private, no-store"

    # 422 cases (all must not echo ECHO_SENTINEL)
    bad_payloads: list[tuple[bytes | dict | list, str]] = [
        ({"value": ""}, "empty"),
        ({"value": "   \t\n  "}, "whitespace-only"),
        ({"value": f"{ECHO_SENTINEL}\x00tail"}, "nul-byte"),
        ({"value": ECHO_SENTINEL + "a" * (65537 - len(ECHO_SENTINEL))}, "over-65536-ascii"),
        ({"value": "é" * 32768 + "a"}, "over-65536-utf8"),
        (b"{not-json-" + ECHO_SENTINEL.encode(), "non-json"),
        ([ECHO_SENTINEL], "json-array"),
        ({"value": 12345}, "int-value"),
        ({"value": [ECHO_SENTINEL]}, "list-value"),
        ({"value": None}, "null-value"),
        ({"value": ECHO_SENTINEL, "write_target_file": "true"}, "str-bool"),
        ({"value": ECHO_SENTINEL, "write_target_file": 1}, "int-bool"),
        ({"value": ECHO_SENTINEL, "extra_field": "x"}, "extra-key"),
    ]
    for payload, desc in bad_payloads:
        st_422, hdr_422, raw_422 = inproc.post_json("/api/secret-requests/sr1/provide", payload)
        assert st_422 == 422, (desc, st_422, raw_422)
        assert ECHO_SENTINEL not in raw_422.decode(), (desc, raw_422)
        assert hdr_422.get("Cache-Control") == "private, no-store"

    # Exact 65,536 UTF-8 bytes succeeds
    max_utf8 = "é" * 32768
    assert len(max_utf8.encode("utf-8")) == 65536
    st_ok, _, _ = inproc.post_json("/api/secret-requests/sr1/provide", {"value": max_utf8})
    assert st_ok == 200

    # 409 already provided
    st_prov, _, raw_prov = inproc.post_json("/api/secret-requests/sr1/provide", {"value": ECHO_SENTINEL})
    assert st_prov == 409 and ECHO_SENTINEL not in raw_prov.decode()

    # 409 already revoked
    assert inproc.post_json("/api/secret-requests/sr1/revoke", {})[0] == 200
    st_rev, _, raw_rev = inproc.post_json("/api/secret-requests/sr1/provide", {"value": ECHO_SENTINEL})
    assert st_rev == 409 and ECHO_SENTINEL not in raw_rev.decode()

    # 409 already declined
    assert inproc.post_json("/api/secret-requests/sr2/decline", {})[0] == 200
    st_dec, _, raw_dec = inproc.post_json("/api/secret-requests/sr2/provide", {"value": ECHO_SENTINEL})
    assert st_dec == 409 and ECHO_SENTINEL not in raw_dec.decode()

    # 409 forgotten session
    alpha_row = inproc._server.log.board["sessions"]["alpha"]
    inproc._server.log.append(
        {
            "type": "session_state",
            "name": "alpha",
            "running": False,
            "at_shell": False,
            "attached": False,
            "status": "stopped",
            "session_id": alpha_row["session_id"],
            "cwd": alpha_row["dir"],
        }
    )
    assert inproc.post_json("/api/sessions/alpha/forget", {})[0] == 200
    st_gone, _, raw_gone = inproc.post_json("/api/secret-requests/sr3/provide", {"value": ECHO_SENTINEL})
    assert st_gone == 409 and ECHO_SENTINEL not in raw_gone.decode()


def test_d7_decline_happy_path_and_errors(inproc):
    """D7: POST /decline marks declined, resolves alert, writes no secret file, queues notice, and validates errors."""
    inproc.start_server()
    sid_alpha, _ = _add_sdk_session(inproc, "alpha")
    for idx, label in enumerate(("Stripe Key", "PayPal Key", "AWS Key"), 1):
        _request(inproc, f"k{idx}", label)
    alerts = [e for e in events_of(inproc, "user_alert") if e.get("kind") == "secret_request"]
    assert len(alerts) == 3

    # Empty body -> declined without reason
    st1, hdr1, raw1 = inproc.request("POST", "/api/secret-requests/sr1/decline", b"", headers={"Origin": inproc.origin})
    assert st1 == 200, raw1
    assert hdr1.get("Cache-Control") == "private, no-store"
    b1 = json.loads(raw1)
    assert b1["state"] == "declined" and b1["declined_ts"] and b1["decline_reason"] is None

    # Reason supplied
    st2, hdr2, raw2 = inproc.post_json("/api/secret-requests/sr2/decline", {"reason": "Use mock mode instead"})
    assert st2 == 200, raw2
    assert hdr2.get("Cache-Control") == "private, no-store"
    b2 = json.loads(raw2)
    assert b2["state"] == "declined" and b2["declined_ts"] and b2["decline_reason"] == "Use mock mode instead"

    # No file written under state/secrets/
    secrets_dir = inproc.state / "secrets"
    assert not secrets_dir.exists() or list(secrets_dir.rglob("*")) == []

    # Events & queued notices
    assert len(events_of(inproc, "secret_declined")) == 2
    resolved_ids = {e["id"] for e in events_of(inproc, "user_alert_resolved")}
    assert {alerts[0]["id"], alerts[1]["id"]} <= resolved_ids

    sends = [e["text"] for e in events_of(inproc, "user_send") if e.get("to") == sid_alpha]
    assert len(sends) == 2
    assert "sr1" in sends[0] and "declined" in sends[0].lower()
    assert "sr2" in sends[1] and "Use mock mode instead" in sends[1]

    # Error responses
    assert inproc.post_json("/api/secret-requests/sr999/decline", {})[0] == 404
    assert inproc.post_json("/api/secret-requests/sr1/decline", {})[0] == 409
    assert inproc.post_json("/api/secret-requests/sr3/decline", {"reason": "r" * 501})[0] == 422
    assert inproc.post_json("/api/secret-requests/sr3/decline", {"reason": 123})[0] == 422
    assert inproc.post_json("/api/secret-requests/sr3/decline", {"reason": "ok", "extra": 1})[0] == 422
    assert inproc.post_json("/api/secret-requests/sr3/decline", b"{bad-json")[0] == 422

    # Provided request cannot be declined
    assert inproc.post_json("/api/secret-requests/sr3/provide", {"value": "val"})[0] == 200
    assert inproc.post_json("/api/secret-requests/sr3/decline", {})[0] == 409


def test_d8_revoke_unlinks_secret_cleans_target_file_and_errors(inproc):
    """D8: POST /revoke securely unlinks file_path, removes env_var line from target_file, logs secret_revoked, and enforces states."""
    inproc.start_server()
    sid_alpha, session_dir = _add_sdk_session(inproc, "alpha")
    env_file = session_dir / ".env"
    env_file.write_text("# keep top\nOTHER=1\n")

    _request(inproc, "stripe_key", "Stripe", env_var="STRIPE_KEY", target_file=".env")
    _request(inproc, "pending_key", "Pending")
    _request(inproc, "declined_key", "Declined")
    assert inproc.post_json("/api/secret-requests/sr3/decline", {})[0] == 200

    # Pending & declined cannot be revoked
    assert inproc.post_json("/api/secret-requests/sr999/revoke", {})[0] == 404
    assert inproc.post_json("/api/secret-requests/sr2/revoke", {})[0] == 409
    assert inproc.post_json("/api/secret-requests/sr3/revoke", {})[0] == 409

    # Provide sr1 (writes both secret file and .env)
    st_p, _, raw_p = inproc.post_json("/api/secret-requests/sr1/provide", {"value": "top-secret-999"})
    assert st_p == 200, raw_p
    file_path = Path(json.loads(raw_p)["file_path"])
    assert file_path.is_file()
    assert _bash_source_var(env_file, "STRIPE_KEY") == "top-secret-999"

    # Hold open fd to verify zero-overwrite on revoke
    with _expect_erasure(file_path):
        st_r, hdr_r, raw_r = inproc.post_json("/api/secret-requests/sr1/revoke", {})
        assert st_r == 200, raw_r
        assert hdr_r.get("Cache-Control") == "private, no-store"
        body_r = json.loads(raw_r)
        assert body_r["state"] == "revoked" and body_r["revoked_ts"]
        assert not file_path.parent.exists()

    # STRIPE_KEY line removed from .env while other lines remain intact
    assert env_file.read_text() == "# keep top\nOTHER=1\n"

    # secret_revoked logged (metadata only)
    [rev_ev] = events_of(inproc, "secret_revoked")
    assert strip_ts(rev_ev) == {
        "type": "secret_revoked",
        "id": "sr1",
        "session": sid_alpha,
        "name": "stripe_key",
        "label": "Stripe",
        "env_var": "STRIPE_KEY",
        "file_path": str(file_path),
    }

    # Already revoked -> 409
    assert inproc.post_json("/api/secret-requests/sr1/revoke", {})[0] == 409

    # Symlink swapped into target_file before revoke must not modify the outside target
    outside_keep = inproc.base / "outside_revoke_keep"
    outside_keep.write_text("STRIPE_KEY=must-stay\n")
    _request(inproc, "sym_rev", "Sym Rev", env_var="STRIPE_KEY", target_file=".env.symrev")
    assert inproc.post_json("/api/secret-requests/sr4/provide", {"value": "v4"})[0] == 200
    sym_rev_path = session_dir / ".env.symrev"
    sym_rev_path.unlink()
    sym_rev_path.symlink_to(outside_keep)
    assert inproc.post_json("/api/secret-requests/sr4/revoke", {})[0] == 200
    assert outside_keep.read_text() == "STRIPE_KEY=must-stay\n"


def test_d9_session_forget_securely_unlinks_and_revokes_secrets(inproc):
    """D9: control.forget securely unlinks state/secrets/<sid>/, logs secret_revoked for provided requests, and resolves pending secret_request alerts."""
    inproc.start_server()
    sid_alpha, _ = _add_sdk_session(inproc, "alpha", running=False)
    _add_sdk_session(inproc, "beta", running=True)

    _request(inproc, "a_prov", "Alpha Provided")
    _request(inproc, "a_pend", "Alpha Pending")
    _request(inproc, "b_prov", "Beta Provided", session="beta")

    st_a, _, raw_a = inproc.post_json("/api/secret-requests/sr1/provide", {"value": "alpha-secret"})
    st_b, _, raw_b = inproc.post_json("/api/secret-requests/sr3/provide", {"value": "beta-secret"})
    assert st_a == 200 and st_b == 200
    alpha_file = Path(json.loads(raw_a)["file_path"])
    beta_file = Path(json.loads(raw_b)["file_path"])
    alpha_pending_alert = next(
        e["id"]
        for e in events_of(inproc, "user_alert")
        if e.get("kind") == "secret_request" and (e.get("data") or {}).get("secret_request_id") == "sr2"
    )

    with _expect_erasure(alpha_file):
        asyncio.run(control.forget(inproc._server, "alpha"))
        assert not alpha_file.parent.exists()

    # Beta's secret file is untouched
    assert beta_file.is_file() and _bash_source_var(beta_file, "B_PROV") == "beta-secret"

    # D1. Forget revokes provided secrets and closes pending requests in the fold.
    revoked_ids = [e["id"] for e in events_of(inproc, "secret_revoked")]
    assert revoked_ids == ["sr1"]
    [forget] = events_of(inproc, "session_forget")
    board = inproc._server.log.board
    pending = board["secret_requests"]["sr2"]
    assert pending["state"] == "declined"
    assert pending["declined_ts"] == forget["ts"]
    assert board["user_alerts"][alpha_pending_alert]["resolved_ts"] == forget["ts"]


def test_d10_rename_filtering_replay_timeline_and_alert_cursor(inproc):
    """D10: GET /secret-requests handles rename, open filter, ?at= replay (422 invalid), /timeline marks, and /user-alerts?after= updates."""
    inproc.start_server()
    sid_alpha = "sid-alpha-d10"
    session_dir = inproc.base / "work" / "alpha_d10"
    session_dir.mkdir(parents=True, exist_ok=True)

    # Verify NAME_FIELDS and empty_board
    for kind in secret_requests.SECRET_EVENTS:
        assert NAME_FIELDS.get(kind) == (), kind
    assert empty_board().get("secret_requests") == {}

    t0, t1, t2, t3, t4 = (_clock(10, minute, 0) for minute in range(5))
    fields = dict(id="sr1", session=sid_alpha, name="k1", label="Key 1", env_var="K1")
    path = str(inproc.state / "secrets" / sid_alpha / "sr1-k1.env")
    inproc._server.log.append_many(
        [
            {
                "type": "session_new",
                "id": sid_alpha,
                "name": "alpha",
                "kind": "sdk",
                "driver": "claude",
                "agent": "claude",
                "role": "worker",
                "screen": "flotilla_alpha",
                "dir": str(session_dir),
                "session_id": "conv-alpha-d10",
                "ts": t0,
            },
            {
                "type": "session_state",
                "name": "alpha",
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": "conv-alpha-d10",
                "cwd": str(session_dir),
                "ts": t0,
            },
            dict(fields, type="secret_request", description="First", target_file=None, ts=t1),
            dict(fields, type="secret_provided", file_path=path, target_file=None, target_file_written=False, ts=t2),
            {"type": "session_rename", "old": "alpha", "new": "beta", "ts": t3},
            dict(fields, type="secret_revoked", file_path=path, ts=t4),
        ]
    )

    # Also create live requests sr2 (provided -> revoked) and sr3 (declined) and sr4 (pending) via tool + API
    for idx in range(2, 5):
        _request(inproc, f"k{idx}", f"Key {idx}", session="beta")

    # Rename preservation & filtering
    st_old, _, _ = inproc.http("/api/secret-requests?session=alpha")
    assert st_old == 404

    st_beta, hdr_beta, raw_beta = inproc.http("/api/secret-requests?session=beta")
    assert st_beta == 200
    assert hdr_beta.get("Cache-Control") == "private, no-store"
    rows_beta = json.loads(raw_beta)
    assert [r["id"] for r in rows_beta] == ["sr1", "sr2", "sr3", "sr4"]
    assert all(r["session"] == "beta" and r["session_id"] == sid_alpha for r in rows_beta)

    open_rows = inproc.get_json("/api/secret-requests?open=1")
    assert [r["id"] for r in open_rows] == ["sr2", "sr3", "sr4"]

    # Alert cursor updates across provide, revoke, decline
    cursor = inproc.get_json("/api/user-alerts?after=")["cursor"]

    def transition(rid, action, payload):
        nonlocal cursor
        status, _, raw = inproc.post_json(f"/api/secret-requests/{rid}/{action}", payload)
        assert status == 200
        page = inproc.get_json(f"/api/user-alerts?{urlencode({'after': cursor})}")
        cursor = page["cursor"]
        [alert] = [a for a in page["items"] if (a.get("data") or {}).get("secret_request_id") == rid]
        return json.loads(raw), alert

    view, alert = transition("sr2", "provide", {"value": "val2"})
    assert alert["kind"] == "secret_request"
    assert alert["resolved_ts"] is not None
    data = alert["data"]
    assert data["state"] == "provided"
    assert data["file_path"] == view["file_path"]
    assert data["target_file_written"] is False
    assert data["provided_ts"] == view["provided_ts"]
    for field in ("declined_ts", "decline_reason", "revoked_ts"):
        assert data[field] is None

    view, alert = transition("sr2", "revoke", {})
    assert alert["data"]["state"] == "revoked"
    assert alert["data"]["revoked_ts"] == view["revoked_ts"]

    view, alert = transition("sr3", "decline", {"reason": "Not needed"})
    assert alert["data"]["state"] == "declined"
    assert alert["data"]["declined_ts"] == view["declined_ts"]
    assert alert["data"]["decline_reason"] == "Not needed"


def test_d12_http_artifact_star_image_socket_run_and_inspector_isolation(inproc, monkeypatch):
    """D12: artifact, star, image, socket artifacts, track_run, and inspector all block state/secrets and .env.*."""
    inproc.start_server()
    sid_alpha, session_dir = _add_sdk_session(inproc, "alpha")
    (session_dir / "docs").mkdir(exist_ok=True)
    (session_dir / "docs" / "guide.md").write_text("# Guide\n")
    env_local = session_dir / ".env.local"
    env_local.write_text("LOCAL_SECRET=should-not-leak\n")

    # Create a real secret file and a PNG inside state/secrets/<safe_sid>/
    secret_file = secret_requests.write_secret_file(
        inproc.state, sid_alpha, "sr1", "api_key", "API_KEY", "secret-content-d12"
    )
    secret_png = secret_file.parent / "secret.png"
    secret_png.write_bytes(RED)

    # Also symlink inside docs/ pointing to the secret file to test ?path=
    docs_sym = session_dir / "docs" / "leak.md"
    docs_sym.symlink_to(secret_file)

    # Even if FLOTILLA_ARTIFACT_ROOTS and --add-dir try to expose state/secrets, it MUST stay forbidden
    monkeypatch.setenv("FLOTILLA_ARTIFACT_ROOTS", f"{inproc.state.parent}:{session_dir}")
    inproc._server.argvs["alpha"] = [
        "claude",
        "--add-dir",
        str(inproc.state),
        "--add-dir",
        str(inproc.state / "secrets"),
    ]

    # 1. GET /artifact?abs= and ?path= -> 403
    assert inproc.http(f"/api/sessions/alpha/artifact?{urlencode({'abs': str(secret_file)})}")[0] == 403
    assert inproc.http(f"/api/sessions/alpha/artifact?{urlencode({'path': 'docs/leak.md'})}")[0] == 403
    assert inproc.http(f"/api/sessions/alpha/artifact?{urlencode({'abs': str(env_local)})}")[0] == 403

    # 2. POST /artifacts/star -> 403
    for path in (secret_file, env_local):
        payload = dict(kind="abs", value=str(path), starred=True, expected_session_id=sid_alpha)
        assert inproc.post_json("/api/sessions/alpha/artifacts/star", payload)[0] == 403

    # 3. GET /image?path= -> 403
    assert inproc.http(f"/api/sessions/alpha/image?{urlencode({'path': str(secret_png)})}")[0] == 403

    # 4. GET /artifacts and socket {"op": "artifacts"} never list state/secrets or .env.*
    http_arts = inproc.get_json("/api/sessions/alpha/artifacts")
    assert "secret-content-d12" not in json.dumps(http_arts)
    assert ".env.local" not in json.dumps(http_arts)
    assert "leak.md" not in json.dumps(http_arts)

    async def check_socket_artifacts():
        async with _socket_for(inproc) as sock:
            return await _unix_request(sock, {"op": "artifacts", "name": "alpha"})

    sock_reply = asyncio.run(check_socket_artifacts())
    assert sock_reply["code"] == 0, sock_reply
    assert ".env.local" not in sock_reply["message"]
    assert "leak.md" not in sock_reply["message"]
    assert "secrets" not in sock_reply["message"]

    # 5. runs.track_run refuses a log path resolving inside state/secrets/ (direct and via symlink)
    log_sym = session_dir / "run.log"
    log_sym.symlink_to(secret_file)
    for bad_log in (str(secret_file), str(log_sym)):
        code, msg = _answer_tool(inproc, "alpha", "track_run", {"name": "bad-run", "log": bad_log, "stall_minutes": 15})
        assert code == 2 and msg, (bad_log, code, msg)

    # 6. inspector withholds any document under state/secrets/ or .env.*
    for path, sensitive in ((secret_file, "secret-content-d12"), (env_local, "should-not-leak")):
        server = inproc._server
        monkeypatch.setattr(server, "config", dataclasses.replace(server.config, harness=path))
        inspector = inproc.get_json("/api/sessions/alpha/inspector")
        assert sensitive not in json.dumps(inspector)
        assert all(not d["sections"] for d in inspector["instructions"])


def test_d14_event_log_index_excludes_secret_request_from_chat_timeline(inproc):
    """D14: EventLog.index_chat_event excludes kind=='secret_request' so chat timeline has no duplicate generic alert row."""
    inproc.start_server()
    sid_alpha, _ = _add_sdk_session(inproc, "alpha")

    _request(inproc, "stripe_key", "Stripe API key")
    assert _answer_tool(inproc, "alpha", "alert_user", {"text": "Normal agent alert"})[0] == 0

    page = inproc.get_json("/api/sessions/alpha/chat")
    timeline_items = [row["item"] for row in page.get("timeline", [])]
    assert any(
        item.get("kind") == "alert" and "Normal agent alert" in item.get("text", "") for item in timeline_items
    ), timeline_items
    assert not any(
        item.get("kind") == "alert"
        and ("Stripe API key" in item.get("text", "") or item.get("alert_kind") == "secret_request")
        for item in timeline_items
    ), timeline_items


# =============================================================================
# Real scratch `flotilla serve` + Fake SDK / Fake Telegram E2E tests: D1, D3, D4, D7, D8, D11, D13, D14
# =============================================================================


@needs_screen
def test_d1_d3_mcp_request_secret_happy_path_and_stdio_reachability(mc):
    """D1/D3: calling request_secret via SDK MCP logs exact secret_request + user_alert events and increments IDs; mcp-tools exposes it."""
    start(mc)
    name, _, client = mcp_session(mc, "alpha")
    sid_alpha = stable_id(mc, name)

    # First call
    res1 = client.call(
        "request_secret", name="stripe_key", label="Stripe API key", description="Needed for checkout tests"
    )
    expected = dict(
        name="stripe_key",
        label="Stripe API key",
        description="Needed for checkout tests",
        env_var="STRIPE_KEY",
        target_file=None,
    )
    assert res1 == dict(expected, id="sr1", state="pending")
    [event] = events_of(mc, "secret_request")
    assert strip_ts(event) == dict(expected, type="secret_request", id="sr1", session=sid_alpha)
    [alert] = [e for e in events_of(mc, "user_alert") if e.get("kind") == "secret_request"]
    assert alert["session"] == sid_alpha
    assert alert["text"] == "Secret requested: Stripe API key"
    assert alert["data"] == dict(expected, secret_request_id="sr1")

    # Second call gets sr2
    res2 = client.call("request_secret", name="second_key", label="Second key")
    assert res2["id"] == "sr2" and res2["env_var"] == "SECOND_KEY" and res2["state"] == "pending"

    # Stdio mcp-tools server (used by Antigravity and Codex) exposes request_secret
    with _stdio_mcp_tools(mc, name) as rpc:
        tools_res = rpc.request(2, "tools/list", {})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        assert "request_secret" in tool_names


@needs_screen
def test_d4_d7_d8_hibernated_wakeup_and_running_revoke_alert(mc):
    """D4/D7/D8: provide/decline wake hibernated sessions with SESSION_WAKING; revoke alerts running sessions and never wakes sleeping ones."""
    conv_prov = "0f2cac1c-8577-4835-8324-61966cec4201"
    conv_dec = "0f2cac1c-8577-4835-8324-61966cec4202"
    conv_rev = "0f2cac1c-8577-4835-8324-61966cec4203"
    sid_prov, sid_dec, sid_rev = "sid-sleep-prov", "sid-sleep-dec", "sid-sleep-rev"

    def dormant(name: str, sid: str, conv_id: str) -> list[dict]:
        return [
            {**_session_new(name=name, sid=sid, conv_id=conv_id), "dir": str(mc.base)},
            {**_session_state(name=name, conv_id=conv_id, running=False), "cwd": str(mc.base)},
            {**sleep_event(True, 3, sid=sid), "add_dirs": None},
        ]

    def pending_events(index, sid, name, label):
        fields = dict(name=name, label=label, description=None, env_var=name.upper(), target_file=None)
        rid = f"sr{index}"
        common = dict(session=sid, ts=_ts(9 + index))
        return [
            dict(common, type="secret_request", id=rid, **fields),
            dict(
                common,
                type="user_alert",
                id=f"ua{index}",
                kind="secret_request",
                text=f"Secret requested: {label}",
                data=dict(fields, secret_request_id=rid),
            ),
        ]

    # Pre-create a provided secret so revoke can run while sleep_rev stays sleeping
    rev_file = secret_requests.write_secret_file(mc.state, sid_rev, "sr3", "rev_key", "REV_KEY", "rev-secret-val")
    seed_events(
        mc,
        [
            *dormant("sleep_prov", sid_prov, conv_prov),
            *dormant("sleep_dec", sid_dec, conv_dec),
            *dormant("sleep_rev", sid_rev, conv_rev),
            *pending_events(1, sid_prov, "k1", "Wake Provide"),
            *pending_events(2, sid_dec, "k2", "Wake Decline"),
            *pending_events(3, sid_rev, "rev_key", "No Wake Revoke"),
            {
                "type": "secret_provided",
                "id": "sr3",
                "session": sid_rev,
                "name": "rev_key",
                "label": "No Wake Revoke",
                "env_var": "REV_KEY",
                "file_path": str(rev_file),
                "target_file": None,
                "target_file_written": False,
                "ts": _ts(13),
            },
            {"type": "user_alert_resolved", "id": "ua3", "ts": _ts(13)},
        ],
    )
    start(mc)

    # 1. D4: Provide wakes sleep_prov and records SESSION_WAKING ("waking session") on the queued send
    gate, entered = pause_screen_launch(mc, "sleep_prov")
    try:
        st, body = post(mc, "/api/secret-requests/sr1/provide", {"value": "wake-secret-1"})
        assert st == 200, body
        assert wait_for(entered.exists, 10, 0.05), "ensure_awake did not start waking sleep_prov"
        row = mc.wait_session("sleep_prov", {"waking": True}, timeout=5)
        assert row and row["waking"] is True, row
        queue = mc.get_json("/api/sessions/sleep_prov/queue")
        assert len(queue) == 1 and queue[0]["reason"] == "waking session", queue
    finally:
        release_screen_launch(gate, "start")

    row_awake = mc.wait_session("sleep_prov", {"running": True, "waking": False}, timeout=20)
    assert row_awake and row_awake["running"] is True, row_awake
    assert wait_for(lambda: any("sr1" in t for t in inbox(mc, conv_prov)), 15, 0.05)
    assert all("wake-secret-1" not in t for t in inbox(mc, conv_prov))

    # 2. D7: Decline wakes sleep_dec and delivers the decline notice
    st_d, body_d = post(mc, "/api/secret-requests/sr2/decline", {"reason": "Use fake"})
    assert st_d == 200, body_d
    row_dec = mc.wait_session("sleep_dec", {"running": True, "waking": False}, timeout=20)
    assert row_dec and row_dec["running"] is True, row_dec
    assert wait_for(lambda: any("sr2" in t and "Use fake" in t for t in inbox(mc, conv_dec)), 15, 0.05)

    # 3. D8: Revoke on sleeping session does NOT wake it
    st_r, body_r = post(mc, "/api/secret-requests/sr3/revoke", {})
    assert st_r == 200, body_r
    assert not rev_file.exists()
    quiet(10)
    row_rev = mc.board()["sessions"]["sleep_rev"]
    assert (row_rev["running"], row_rev["hibernated"], row_rev["waking"]) == (False, True, False), row_rev

    # 4. D8: Revoke on a running session queues a `secret` board alert
    live_name, _, live_client = mcp_session(mc, "live_alpha")
    live_req = live_client.call("request_secret", name="live_key", label="Live Key")
    assert post(mc, f"/api/secret-requests/{live_req['id']}/provide", {"value": "live-val"})[0] == 200
    assert wait_for(lambda: any(live_req["id"] in t for t in mc.typed(f"flotilla_{live_name}")), 15, 0.05)
    assert post(mc, f"/api/secret-requests/{live_req['id']}/revoke", {})[0] == 200
    assert wait_for(
        lambda: any(live_req["id"] in ln for ln in alert_lines(mc, f"flotilla_{live_name}", "secret")), 15, 0.05
    ), mc.typed(f"flotilla_{live_name}")


@needs_screen
def test_d11_zero_plaintext_secret_leakage_full_lifecycle(tg):
    """D11: sentinel secret appears in 0 bytes of DB, export, logs, API responses, transcripts, and Telegram across full lifecycle."""
    start_tg(tg)
    link(tg)
    name, _, client = mcp_session(tg, "alpha")

    # 1. Request secret
    req = client.call("request_secret", name="stripe_key", label="Stripe API key")
    rid = req["id"]
    wait_sent(tg.telegram, lambda t: "Stripe API key" in t)

    # 2. Malformed 422 provides containing sentinel
    for bad in ({"value": SENTINEL, "extra": 1}, {"value": SENTINEL + "\x00"}, b"{bad-" + SENTINEL.encode()):
        st, _, raw = tg.post_json(f"/api/secret-requests/{rid}/provide", bad)
        assert st == 422, (st, raw)
        assert SENTINEL.encode() not in raw

    # 3. Valid 200 provide
    st, _, raw = tg.post_json(f"/api/secret-requests/{rid}/provide", {"value": SENTINEL})
    assert st == 200, raw
    assert SENTINEL.encode() not in raw

    # Wait for non-secret delivery to hit SDK agent & transcript
    assert wait_for(lambda: any(rid in t for t in tg.typed(f"flotilla_{name}")), 15, 0.05)

    # Snapshot session endpoints before forget
    chat_before = json.dumps(tg.get_json(f"/api/sessions/{name}/chat"))
    queue_before = json.dumps(tg.get_json(f"/api/sessions/{name}/queue"))

    # 4. Revoke
    assert tg.post_json(f"/api/secret-requests/{rid}/revoke", {})[0] == 200

    # 5. Stop & forget session
    assert post(tg, f"/api/sessions/{name}/stop", {})[0] == 200
    assert tg.wait_session(name, {"running": False}, timeout=15)
    assert wait_for(lambda: tg.runner_pid(name) is None, 15, 0.2)
    assert post(tg, f"/api/sessions/{name}/forget", {})[0] == 200

    # Snapshot global endpoints after full lifecycle
    sr_api = json.dumps(tg.get_json("/api/secret-requests"))
    alerts_api = json.dumps(tg.get_json("/api/user-alerts"))
    tg_calls = json.dumps(tg.telegram.calls)
    exported = tg.export()

    for path in (
        tg.db_path,
        Path(f"{tg.db_path}-wal"),
        Path(f"{tg.db_path}-shm"),
        tg.server_log,
        tg.state / "serve.log",
        tg.state / "access.log",
        tg.state / "client-errors.log",
    ):
        if path.exists():
            assert SENTINEL.encode() not in path.read_bytes(), path

    # Check all session transcript files
    for transcript_file in tg.claude_home.rglob("*.jsonl"):
        assert SENTINEL.encode() not in transcript_file.read_bytes(), transcript_file

    # Check export, HTTP endpoints, and Telegram traffic
    for label, blob in (
        ("export", exported),
        ("secret-requests", sr_api),
        ("user-alerts", alerts_api),
        ("chat", chat_before),
        ("queue", queue_before),
        ("telegram", tg_calls),
    ):
        assert SENTINEL not in blob, label


@needs_screen
def test_d13_telegram_notification_only_reply_ignored_and_mute(tg):
    """D13: Telegram sends notification-only secret alert to Questions topic, ignores replies completely, and respects kinds.secret_request mute."""
    start_tg(tg)
    link(tg)

    settings = tg.get_json("/api/telegram")
    kinds = find_kinds(settings)
    assert kinds is not None and kinds.get("secret_request") is True, settings

    name, _, client = mcp_session(tg, "alpha")
    before_calls = len(tg.telegram.sent(CHAT))
    req = client.call("request_secret", name="db_pass", label="Staging DB Password")
    rid = req["id"]

    sent = wait_sent(tg.telegram, lambda t: "Staging DB Password" in t, after=before_calls)
    assert len(sent) == 1, sent
    params = sent[0]["params"]
    expected_prefix = f"[secret] {name}\nSession {name} requested secret Staging DB Password — enter it on the board\n"
    assert params["message_thread_id"] == TOPICS["Questions"]
    assert params["text"].startswith(expected_prefix), params["text"]
    assert board_link(tg, name) in params["text"][len(expected_prefix) :], params["text"]
    assert not params.get("reply_markup"), params
    assert REPLY_HINT not in params["text"]

    # Verify telegram.json tracks the card in secret_cards (D10) and NEVER in questions
    secret_entry = wait_for(
        lambda: (json.loads((tg.state / "telegram.json").read_text()).get("secret_cards") or {}).get(rid),
        timeout=5,
        interval=0.05,
    )
    tg_state = json.loads((tg.state / "telegram.json").read_text())
    sent_mid = next(mid for p, mid in tg.telegram.delivered if "Staging DB Password" in p.get("text", ""))
    assert str(sent_mid) not in (tg_state.get("questions") or {}), tg_state
    assert secret_entry is not None, tg_state
    assert secret_entry["message_id"] == sent_mid
    assert secret_entry["text"] == params["text"]
    assert secret_entry.get("alert_id")

    # User replies on Telegram with a secret value -> must be completely ignored (D10, D11)
    tg_secret = "my-top-secret-password"
    before_reply_sends = len(tg.telegram.calls)
    upd = tg.telegram.message(CHAT, tg_secret, reply_to=sent_mid)
    processed(tg.telegram, upd)
    tg_quiet()

    # Secret remains pending, no send queued, no file created, no echo or delete in Telegram or DB
    [sr_row] = tg.get_json("/api/secret-requests")
    assert sr_row["id"] == rid and sr_row["state"] == "pending", sr_row
    assert [e for e in events_of(tg, "user_send") if e.get("to") == stable_id(tg, name)] == []
    secrets_dir = tg.state / "secrets"
    assert not secrets_dir.exists() or list(secrets_dir.rglob("*")) == []
    bot_outbound = [
        c
        for c in tg.telegram.calls[before_reply_sends:]
        if c["method"] in ("sendMessage", "editMessageText", "deleteMessage")
    ]
    assert bot_outbound == [], bot_outbound
    assert tg_secret not in tg.export()

    # Muting kinds.secret_request suppresses Telegram notifications
    st_mute, _, body_mute = tg.post_json("/api/telegram", {"kinds": {"secret_request": False}})
    assert st_mute == 200, body_mute
    assert find_kinds(tg.get_json("/api/telegram")).get("secret_request") is False

    before_muted = len(tg.telegram.sent(CHAT))
    client.call("request_secret", name="muted_key", label="Muted Secret Key")
    tg_quiet()
    assert not any("Muted Secret Key" in c["params"].get("text", "") for c in tg.telegram.sent(CHAT)[before_muted:])


@needs_screen
def test_d14_chat_api_links_main_and_subagent_request_secret(mc):
    """D14: GET /chat and /subagents/{agent}/chat link request_secret tool calls, return secret_request_updates, and update after cursor."""
    start(mc)
    name, fake, client = mcp_session(mc, "alpha")
    sid_alpha = stable_id(mc, name)

    main = dict(name="stripe_key", label="Stripe API key", description="Main chat secret")
    sub = dict(name="sub_key", label="Subagent secret")
    req1 = client.call("request_secret", **main)
    req2 = client.call("request_secret", **sub)
    t0 = now_ts()

    def records(offset, message_id, uid, args, response, *, error=False):
        call = dict(type="tool_use", id=uid, name=CLAUDE_TOOL, input=args)
        content = response if error else [{"type": "text", "text": json.dumps(response)}]
        return [assistant(at(t0, offset), message_id, [call]), result(at(t0, offset + 1), uid, content, is_error=error)]

    mc.fake_append(
        f"flotilla_{name}",
        [
            *records(1, "m_sr1", "toolu_sr1", main, req1),
            *records(
                3,
                "m_err",
                "toolu_sr_err",
                dict(name="bad", label="Err"),
                "invalid request_secret arguments",
                error=True,
            ),
        ],
    )

    def _find_item(page: dict, uid: str):
        for pos, it in enumerate(page["items"]):
            if it.get("id") == uid:
                return page.get("from", 0) + pos, it
        return None, None

    assert wait_for(
        lambda: _find_item(mc.get_json(f"/api/sessions/{name}/chat"), "toolu_sr_err")[1] is not None, 10, 0.05
    )
    page = mc.get_json(f"/api/sessions/{name}/chat")
    idx1, item1 = _find_item(page, "toolu_sr1")
    _, item_err = _find_item(page, "toolu_sr_err")
    assert item1["secret_request"]["id"] == "sr1"
    assert item1["secret_request"]["state"] == "pending"
    assert item1["secret_request"]["session_id"] == sid_alpha
    assert page["secret_request_updates"] == [{"index": idx1, "secret_request": item1["secret_request"]}]
    assert item_err.get("secret_request", {}).get("id") is None

    # After providing sr1, ?after=<cursor> returns updated secret_request_updates
    st_p, body_p = post(mc, "/api/secret-requests/sr1/provide", {"value": "main-secret-1"})
    assert st_p == 200, body_p
    after_page = mc.get_json(f"/api/sessions/{name}/chat?after={page['cursor']}")
    assert idx1 not in [after_page.get("from", 0) + i for i in range(len(after_page["items"]))]
    assert after_page["secret_request_updates"] == [{"index": idx1, "secret_request": body_p}]

    # Subagent chat links against parent session's secret requests
    sub_records = [
        dict(record, isSidechain=True, agentId="h1") for record in records(5, "s1", "toolu_sub_sr2", sub, req2)
    ]
    sub_path = mc.claude_home / "projects" / "x" / fake["session_id"] / "subagents" / "agent-h1.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    sub_path.write_text("".join(json.dumps(r) + "\n" for r in sub_records))

    assert wait_for(
        lambda: _find_item(mc.get_json(f"/api/sessions/{name}/subagents/h1/chat"), "toolu_sub_sr2")[1] is not None,
        10,
        0.05,
    )
    sub_page = mc.get_json(f"/api/sessions/{name}/subagents/h1/chat")
    sub_idx, sub_item = _find_item(sub_page, "toolu_sub_sr2")
    assert sub_item["secret_request"]["id"] == "sr2"
    assert sub_page["secret_request_updates"] == [{"index": sub_idx, "secret_request": sub_item["secret_request"]}]

    st_d, body_d = post(mc, "/api/secret-requests/sr2/decline", {"reason": "No subagent secret"})
    assert st_d == 200, body_d
    sub_after = mc.get_json(f"/api/sessions/{name}/subagents/h1/chat?after={sub_page['cursor']}")
    assert sub_after["secret_request_updates"] == [{"index": sub_idx, "secret_request": body_d}]
