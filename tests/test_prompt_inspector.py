"""Read-only session and delegate inspection through the authenticated board."""

import json
import os
import subprocess

import pytest
from hypothesis import example, given, strategies as st
from inproc_fixtures import InprocFlotilla, inproc  # noqa: F401
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

SESSION = "/api/sessions/alpha/inspector"
DELEGATE = "/api/sessions/alpha/delegates/d1/inspector"


@pytest.fixture
def board(inproc):
    """Seed an SDK session and a finished delegate with distinct workspace roots."""
    f = inproc
    f.start_server()
    f.root = f.base / "R"
    f.delegate_root = f.base / "D"
    f.root.mkdir()
    f.delegate_root.mkdir()
    f.prompt = f.state / "prompts" / "alpha.md"
    f.prompt.parent.mkdir(exist_ok=True)
    f.harness.write_text("abcd")
    log = f._server.log
    log.append(
        dict(
            type="session_new",
            id="A",
            name="alpha",
            kind="sdk",
            driver="claude",
            agent="claude",
            session_id="conv-alpha",
            screen="flotilla_alpha",
            dir=str(f.root),
            argv=["--model", "argv-canary"],
            mcp_servers={"other": {"token": "mcp-canary"}},
        )
    )
    f.add_session("beta", "B")
    log.append(
        dict(
            type="delegate_start",
            id="d1",
            session="A",
            agent="codex",
            model="delegate-model",
            access="read",
            cwd=str(f.delegate_root),
            prompt_head="task-canary",
        )
    )
    log.append(
        dict(
            type="delegate_end",
            id="d1",
            status="done",
            duration=1,
            tokens={},
            cost_usd=0,
        )
    )
    return f


def section(text):
    """Return exact counts for one expected chunk."""
    size = len(text.encode())
    return {"text": text, "bytes": size, "tokens": (size + 3) // 4}


def test_saved_prompt(board):
    """D2, D5, D11, D13, D14. Keep disk bytes separate from unknown launch evidence."""
    board.prompt.write_bytes("# A\né\n# B\nx\n".encode())
    data = board.get_json(SESSION)
    assert data["name"] == "alpha"
    assert data["delegate"] is None
    assert data["prompt"] == {
        "path": str(board.prompt),
        "source": "disk",
        "status": "available",
        "harness": None,
        "bytes": 13,
        "tokens": 4,
        "sections": [section("# A\né\n"), section("# B\nx\n")],
    }
    for key in ("channel", "mcp", "shims", "model", "effort"):
        assert data[key] is None


@given(st.lists(st.text(alphabet="aΩ😀中 \t", max_size=25), max_size=5))
@example([])
@example(["é"])
@example(["a", "b", "c"])
def test_prompt_sections(lines):
    """D3. Preserve preamble, CRLF, whitespace and independent UTF-8 count rounding."""
    chunks = []
    if lines:
        chunks = [lines[0] + "  \r\n## nested\r\n"]
        chunks.extend("# Heading\r\n" + line + " \t\r\n" for line in lines[1:])
    text = "".join(chunks)
    f = InprocFlotilla()
    try:
        f.start_server()
        f.add_session("alpha", "A")
        path = f.state / "prompts" / "alpha.md"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())
        doc = f.get_json(SESSION)["prompt"]
        assert doc["status"] == "available"
        assert doc["sections"] == [section(chunk) for chunk in chunks]
        assert (doc["bytes"], doc["tokens"]) == (
            len(text.encode()),
            (len(text.encode()) + 3) // 4,
        )
    finally:
        f.cleanup()


def test_no_reconstruction(board):
    """D4, D8. Never substitute a task or the caller's current prompt for missing evidence."""
    for route in (SESSION, DELEGATE):
        if route == DELEGATE:
            board.prompt.write_text("caller-only")
            board._server.log.append(
                dict(type="session_model", name="alpha", model="other")
            )
        data = board.get_json(route)
        doc = data["prompt"]
        assert doc["status"] == "unavailable"
        assert (doc["bytes"], doc["tokens"], doc["sections"]) == (None, None, [])
        assert "task-canary" not in json.dumps(data)
        assert "caller-only" not in json.dumps(data)
    assert (
        data["name"],
        data["delegate"],
        data["driver"],
        data["model"],
        data["access"],
        data["cwd"],
    ) == ("alpha", "d1", "codex", "delegate-model", "read", str(board.delegate_root))
    for key in ("channel", "mcp", "shims", "effort", "policy"):
        assert data[key] is None


@pytest.mark.parametrize("route", [SESSION, DELEGATE])
def test_instruction_roots(board, route):
    """D9, D10. List only this target's files and mark unobserved harness evidence unknown."""
    (board.root / "AGENTS.md").write_text("é\n")
    (board.delegate_root / "CLAUDE.md").write_text("delegate")
    path, text = (
        (board.root / "AGENTS.md", "é\n")
        if route == SESSION
        else (board.delegate_root / "CLAUDE.md", "delegate")
    )
    docs = board.get_json(route)["instructions"]
    assert sorted(d["path"] for d in docs) == sorted([str(path), str(board.harness)])
    for d in docs:
        harness = d["path"] == str(board.harness)
        expected = section("abcd" if harness else text)
        assert d["harness"] == ("unknown" if harness else None)
        assert (d["status"], d["source"]) == ("available", "disk")
        assert (d["bytes"], d["tokens"], d["sections"]) == (
            expected["bytes"],
            expected["tokens"],
            [expected],
        )
    board.harness.unlink()
    path.unlink()
    assert board.get_json(route)["instructions"] == []


def test_policy_overrides(board):
    """D12. Preserve false and zero overrides independently of board defaults."""
    defaults = dict(
        guardrails="observe",
        auto_reload=True,
        auto_continue=True,
        continue_week_left_pct=20,
        delegate_agy=True,
    )
    for key, value in defaults.items():
        board._server.log.append(dict(type="setting", key=key, value=value))
    assert board.get_json(SESSION)["policy"] == defaults
    for kind, values in [
        ("guardrail", dict(guardrails="off")),
        ("reload", dict(auto_reload=False)),
        ("continue", dict(auto_continue=False, continue_week_left_pct=0)),
        ("delegate", dict(delegate_agy=False)),
    ]:
        board._server.log.append(
            dict(type=f"session_{kind}_settings", session="A", **values)
        )
        defaults.update(values)
        assert board.get_json(SESSION)["policy"] == defaults


def test_owner_survives_name_reuse(board):
    """D15. Bind d1 to the stable owner even after the old name is reassigned."""
    assert board.get_json(DELEGATE)["delegate"] == "d1"
    board._server.log.append(dict(type="session_rename", old="alpha", new="renamed"))
    board.add_session("alpha", "C")
    assert board.http(DELEGATE)[0] == 404
    assert board.get_json(DELEGATE.replace("alpha", "renamed"))["name"] == "renamed"


def test_access_and_read_only(board):
    """D15. Authenticate both routes, reject unrelated identities, and leave the board unchanged."""
    board.prompt.write_text("alpha-only")
    before = list(board._server.log.events)
    original = board.prompt.stat()
    for route in (SESSION, DELEGATE):
        assert board.http(route, auth=False)[0] == 401
        code, headers, body = board.http(route)
        assert code == 200
        assert "no-store" in headers.get("Cache-Control", "")
        assert board.http(route)[2] == body
    for route in (
        SESSION.replace("alpha", "missing"),
        DELEGATE.replace("alpha", "beta"),
        DELEGATE.replace("d1", "native-agent"),
        DELEGATE.replace("d1", "d999"),
    ):
        code, _, body = board.http(route)
        assert code == 404
        assert b"alpha-only" not in body
    assert list(board._server.log.events) == before
    assert board.prompt.read_text() == "alpha-only"
    assert board.prompt.stat().st_mtime_ns == original.st_mtime_ns


def test_path_is_never_an_input(board):
    """D15. Disallow selecting a file by query, include directive or encoded traversal."""
    outside = board.base / "outside.md"
    outside.write_text("outside-canary")
    board.prompt.write_text("@../outside.md")
    assert board.get_json(SESSION)["prompt"]["sections"] == [section("@../outside.md")]
    for route in (
        SESSION + "?path=" + str(outside),
        DELEGATE + "?path=..%2Foutside.md",
        SESSION.replace("alpha", "..%2Foutside"),
    ):
        code, _, body = board.http(route)
        assert code in (200, 400, 404, 422)
        assert b"outside-canary" not in body


@pytest.mark.parametrize(
    "kind", ["symlink", "hardlink", "fifo", "invalid", "directory"]
)
def test_unsafe_documents(board, kind):
    """D16. Refuse unsafe prompts and instructions without losing independent safe previews."""
    secret = board.base / ".env"
    secret.write_text("file-canary")
    if kind == "directory":
        for folder in (board.root, board.prompt.parent):
            target = folder.with_name(folder.name + "-target")
            folder.rename(target)
            folder.symlink_to(target, target_is_directory=True)
    for path in (board.prompt, board.root / "AGENTS.md"):
        if kind == "symlink":
            path.symlink_to(secret)
        elif kind == "hardlink":
            path.hardlink_to(secret)
        elif kind == "fifo":
            os.mkfifo(path)
        elif kind == "invalid":
            path.write_bytes(b"file-canary\xff")
        else:
            path.write_text("file-canary")
    data = board.get_json(SESSION)
    assert data["prompt"]["status"] == "unavailable"
    assert data["prompt"]["sections"] == []
    assert "file-canary" not in json.dumps(data)
    assert "Traceback" not in json.dumps(data)
    assert [s for d in data["instructions"] for s in d["sections"]] == [section("abcd")]


def test_configured_env_is_not_an_instruction(inproc):
    """D16. Reject even an explicitly configured .env harness."""
    inproc.harness = inproc.base / ".env"
    inproc.harness.write_text("env-file-canary")
    inproc.start_server()
    inproc.add_session("alpha")
    data = inproc.get_json(SESSION)
    assert "env-file-canary" not in json.dumps(data)
    assert all(not d["sections"] for d in data["instructions"])


@pytest.mark.parametrize(
    "template",
    [
        "Authorization: Bearer {}",
        "API_KEY={}",
        "-----BEGIN PRIVATE KEY-----\n{}\n-----END PRIVATE KEY-----",
    ],
)
def test_withhold_whole_document(board, template, monkeypatch, caplog):
    """D17. Withhold the entire sensitive document and omit unrelated private metadata."""
    monkeypatch.setenv("API_TOKEN", "environment-canary")
    for path, token in [
        (board.prompt, "prompt-canary"),
        (board.root / "AGENTS.md", "instruction-canary"),
    ]:
        path.write_text(
            "# Innocent\nprivate-preamble\n# Secret\n" + template.format(token)
        )
    data = board.get_json(SESSION)
    (instruction,) = [
        d for d in data["instructions"] if d["path"] == str(board.root / "AGENTS.md")
    ]
    for doc in (data["prompt"], instruction):
        assert (doc["status"], doc["sections"]) == ("withheld", [])
    for route in (SESSION, DELEGATE, DELEGATE.replace("alpha", "beta")):
        _, _, body = board.http(route)
        for marker in ("-canary", "private-preamble"):
            assert marker not in body.decode()
            assert marker not in caplog.text


@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_literal_inspector(tmp_path):
    """D1, D17. Open the inspector and render HTML-like prompt and instruction text literally."""
    result = subprocess.run(
        ["node", "e2e/prompt-inspector.mjs", str(tmp_path / "vite")],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_shared_harness_path(inproc):
    """D9, D10. Count one file only once when it is also the configured harness."""
    inproc.harness = inproc.home / "CLAUDE.md"
    inproc.harness.write_text("shared")
    inproc.start_server()
    inproc.add_session("alpha")
    docs = inproc.get_json(SESSION)["instructions"]
    assert [(d["path"], d["harness"], d["sections"]) for d in docs] == [
        (str(inproc.harness), "unknown", [section("shared")])
    ]


def test_missing_cwd_never_uses_serve_directory(board, monkeypatch):
    """D9. Do not treat serve's current directory as a missing workspace."""
    monkeypatch.chdir(board.base)
    (board.base / "AGENTS.md").write_text("serve-only")
    board.harness.unlink()
    board._server.log.append(
        dict(
            type="delegate_start",
            id="d2",
            session="A",
            agent="codex",
            access="read",
            model=None,
            cwd=None,
            prompt_head="task",
        )
    )
    data = board.get_json(DELEGATE.replace("d1", "d2"))
    assert data["instructions"] == []
