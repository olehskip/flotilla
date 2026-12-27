"""Tests for public OSS configuration, neutral defaults, licensing, docs, and CI."""

import asyncio
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st

from flotilla import app, cli, control, runner, server
from flotilla.coordination import delegates, graph, mcp_tools
from flotilla.lifecycle import git_work, harness, inspector
from flotilla.infra import local_env
from flotilla.telemetry import remote_processes
from flotilla.safety import telegram
from flotilla.lifecycle.harness import harness_fingerprint, text_sha
from flotilla.server import SERVE_ONLY_ENV, Config, Server, session_env
from flotilla.lifecycle.transcripts import SessionTranscripts

LEGACY_HARNESS_DIR = "example-workspace"


def _make_inproc_server(tmp_path: Path, *, harness_path: Path | None = None) -> Server:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    return Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness_path,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )


# ---- D1: Local env overlay loader


def test_d1_missing_local_env_returns_empty(tmp_path):
    """D1: missing <repo>/local/flotilla.env returns {} without error and leaves environ unchanged."""
    env: dict[str, str] = {"EXISTING": "1"}
    applied = local_env.load_local_env(env, repo=tmp_path)
    assert applied == {}
    assert env == {"EXISTING": "1"}


def test_d1_parse_env_lines_and_load_syntax(tmp_path):
    """D1: parses blank lines, comments, export prefix, single/double quotes, trailing comments, and ignores invalid lines."""
    lines = [
        "",
        "   # full line comment",
        "PLAIN=value",
        "export EXPORTED=yes",
        "SINGLE='literal # keep  spaces'",
        'DOUBLE="quoted # keep"',
        "TRAILING=unquoted # trailing comment",
        "WITH_HASH_NO_SPACE=abc#def",
        "NO_EQUALS_LINE",
        "1INVALID_KEY=nope",
        "BAD-KEY=nope",
        "=missing_key",
        "EMPTY_VAL=",
    ]
    parsed = local_env.parse_env_lines(lines)
    assert parsed == {
        "PLAIN": "value",
        "EXPORTED": "yes",
        "SINGLE": "literal # keep  spaces",
        "DOUBLE": "quoted # keep",
        "TRAILING": "unquoted",
        "WITH_HASH_NO_SPACE": "abc#def",
        "EMPTY_VAL": "",
    }

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    (local_dir / "flotilla.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    env: dict[str, str] = {}
    applied = local_env.load_local_env(env, repo=tmp_path)
    assert applied == parsed
    assert env == parsed


def test_d1_does_not_override_existing_or_empty_keys(tmp_path):
    """D1: keys already present in environ (including '') are never overwritten and omitted from returned dict."""
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    (local_dir / "flotilla.env").write_text(
        "A=from_file\nB=from_file\nC=from_file\n",
        encoding="utf-8",
    )
    env = {"A": "already", "B": ""}
    applied = local_env.load_local_env(env, repo=tmp_path)
    assert applied == {"C": "from_file"}
    assert env == {"A": "already", "B": "", "C": "from_file"}


def test_d1_skips_when_no_local_env_flag_set(tmp_path):
    """D1: FLOTILLA_NO_LOCAL_ENV=1 skips <repo>/local/flotilla.env and returns {}."""
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    (local_dir / "flotilla.env").write_text("FLOTILLA_PORT=9999\n", encoding="utf-8")
    env = {"FLOTILLA_NO_LOCAL_ENV": "1"}
    applied = local_env.load_local_env(env, repo=tmp_path)
    assert applied == {}
    assert env == {"FLOTILLA_NO_LOCAL_ENV": "1"}


def test_d1_flotilla_home_isolation_rules(tmp_path):
    """D1: skips local/flotilla.env when FLOTILLA_HOME is outside repo, loads when unset, equal to repo, or inside repo."""
    repo = tmp_path / "repo"
    (repo / "local").mkdir(parents=True)
    (repo / "local" / "flotilla.env").write_text("FLOTILLA_BIND=127.0.0.2\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    inside = repo / "sub"
    inside.mkdir()

    env_outside = {"FLOTILLA_HOME": str(outside)}
    assert local_env.load_local_env(env_outside, repo=repo) == {}
    assert "FLOTILLA_BIND" not in env_outside

    env_unset: dict[str, str] = {}
    assert local_env.load_local_env(env_unset, repo=repo) == {"FLOTILLA_BIND": "127.0.0.2"}

    env_equal = {"FLOTILLA_HOME": str(repo)}
    assert local_env.load_local_env(env_equal, repo=repo) == {"FLOTILLA_BIND": "127.0.0.2"}

    env_inside = {"FLOTILLA_HOME": str(inside)}
    assert local_env.load_local_env(env_inside, repo=repo) == {"FLOTILLA_BIND": "127.0.0.2"}


# ---- D2: Property — local env round-trip and non-override


_ENV_KEY_ST = st.from_regex(r"\A[A-Za-z_][A-Za-z0-9_]{1,20}\Z", fullmatch=True).filter(
    lambda k: k not in {"FLOTILLA_HOME", "FLOTILLA_NO_LOCAL_ENV"}
)
_ENV_VAL_ST = st.text(
    st.characters(min_codepoint=32, max_codepoint=126, exclude_characters="'"),
    min_size=0,
    max_size=40,
)


@given(
    file_vars=st.dictionaries(_ENV_KEY_ST, _ENV_VAL_ST, min_size=0, max_size=12),
    existing=st.dictionaries(_ENV_KEY_ST, st.one_of(st.just(""), _ENV_VAL_ST), min_size=0, max_size=12),
)
def test_d2_local_env_round_trip_and_non_override(file_vars, existing):
    """D2: writing KEY='VAL' lines and calling load_local_env preserves every pre-existing key and sets every new key exactly."""
    with tempfile.TemporaryDirectory() as td:
        tmp_repo = Path(td)
        (tmp_repo / "local").mkdir()
        body = "".join(f"{k}='{v}'\n" for k, v in file_vars.items())
        (tmp_repo / "local" / "flotilla.env").write_text(body, encoding="utf-8")

        environ = dict(existing)
        applied = local_env.load_local_env(environ, repo=tmp_repo)

        expected_applied = {k: v for k, v in file_vars.items() if k not in existing}
        expected_environ = {**file_vars, **existing}
        assert applied == expected_applied
        assert environ == expected_environ


# ---- D3: Config.from_env() and CLI inheritance of local/flotilla.env


def test_d3_config_from_env_loads_local_overlay_and_respects_explicit_env(tmp_path, monkeypatch):
    """D3: Config.from_env() loads <repo>/local/flotilla.env when FLOTILLA_HOME is unset without overriding explicit vars."""
    tmp_repo = tmp_path / "repo"
    (tmp_repo / "local").mkdir(parents=True)
    harness_file = tmp_path / "CLAUDE.md"
    harness_file.write_text("rules\n", encoding="utf-8")
    prot_dir = tmp_path / "prot"
    prot_dir.mkdir()
    gl_env = tmp_path / "gl.env"
    gl_env.write_text("GITLAB_URL=https://gitlab.example.com\n", encoding="utf-8")
    overlay_file = tmp_path / "overlay.md"
    overlay_file.write_text("local notes\n", encoding="utf-8")

    (tmp_repo / "local" / "flotilla.env").write_text(
        "\n".join(
            [
                "FLOTILLA_BIND=127.0.0.2",
                "FLOTILLA_PORT=8123",
                f"FLOTILLA_HARNESS={harness_file}",
                "FLOTILLA_SSH_HOSTS=*.remote.example.com",
                f"FLOTILLA_PROTECTED_DIRS={prot_dir}",
                f"FLOTILLA_GITLAB_ENV={gl_env}",
                "FLOTILLA_TELEGRAM_CHAT_ID=-1001234567890",
                f"FLOTILLA_PROMPT_OVERLAY={overlay_file}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(server, "REPO", tmp_repo)
    if hasattr(local_env, "REPO"):
        monkeypatch.setattr(local_env, "REPO", tmp_repo)

    for key in (
        "FLOTILLA_NO_LOCAL_ENV",
        "FLOTILLA_HOME",
        "FLOTILLA_BIND",
        "FLOTILLA_PORT",
        "FLOTILLA_HARNESS",
        "FLOTILLA_HARNESS_TREE",
        "FLOTILLA_SSH_HOSTS",
        "FLOTILLA_PROTECTED_DIRS",
        "FLOTILLA_GITLAB_ENV",
        "FLOTILLA_TELEGRAM_CHAT_ID",
        "FLOTILLA_PROMPT_OVERLAY",
    ):
        monkeypatch.delenv(key, raising=False)

    # Explicitly set FLOTILLA_PORT to verify overlay does not override it.
    monkeypatch.setenv("FLOTILLA_PORT", "8456")

    cfg = Config.from_env()
    assert cfg.bind == "127.0.0.2"
    assert cfg.port == 8456
    assert cfg.harness == harness_file
    assert os.environ["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"
    assert os.environ["FLOTILLA_PROTECTED_DIRS"] == str(prot_dir)
    assert os.environ["FLOTILLA_GITLAB_ENV"] == str(gl_env)
    assert os.environ["FLOTILLA_TELEGRAM_CHAT_ID"] == "-1001234567890"
    assert os.environ["FLOTILLA_PROMPT_OVERLAY"] == str(overlay_file)


def test_d3_config_from_env_skips_local_overlay_when_home_outside_repo(tmp_path, monkeypatch):
    """D3: Config.from_env() skips <repo>/local/flotilla.env when FLOTILLA_HOME is an isolated temp dir outside REPO."""
    tmp_repo = tmp_path / "repo"
    (tmp_repo / "local").mkdir(parents=True)
    (tmp_repo / "local" / "flotilla.env").write_text(
        "FLOTILLA_BIND=127.0.0.9\nFLOTILLA_SSH_HOSTS=*.remote.example.com\n",
        encoding="utf-8",
    )
    isolated_home = tmp_path / "isolated-home"
    isolated_home.mkdir()

    monkeypatch.setattr(server, "REPO", tmp_repo)
    if hasattr(local_env, "REPO"):
        monkeypatch.setattr(local_env, "REPO", tmp_repo)
    monkeypatch.delenv("FLOTILLA_NO_LOCAL_ENV", raising=False)
    monkeypatch.delenv("FLOTILLA_BIND", raising=False)
    monkeypatch.delenv("FLOTILLA_SSH_HOSTS", raising=False)
    monkeypatch.setenv("FLOTILLA_HOME", str(isolated_home))

    cfg = Config.from_env()
    assert cfg.bind == "127.0.0.1"
    assert "FLOTILLA_SSH_HOSTS" not in os.environ


def test_d3_serve_only_env_and_session_env_inheritance(monkeypatch):
    """D3/D10: SERVE_ONLY_ENV blocks serve-only vars (including FLOTILLA_TELEGRAM_CHAT_ID) while session_env keeps runner vars."""
    expected_serve_only = {
        "FLOTILLA_BIND",
        "FLOTILLA_PORT",
        "FLOTILLA_TELEGRAM_TOKEN",
        "FLOTILLA_TELEGRAM_API",
        "FLOTILLA_TELEGRAM_CHAT_ID",
    }
    assert expected_serve_only <= set(SERVE_ONLY_ENV)

    monkeypatch.setenv("FLOTILLA_BIND", "127.0.0.2")
    monkeypatch.setenv("FLOTILLA_PORT", "8123")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", "123456:fake")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_API", "http://127.0.0.1:9999")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setenv("FLOTILLA_SSH_HOSTS", "*.remote.example.com")
    monkeypatch.setenv("FLOTILLA_PROTECTED_DIRS", "/tmp/prot")
    monkeypatch.setenv("FLOTILLA_GITLAB_ENV", "/tmp/gl.env")
    monkeypatch.setenv("FLOTILLA_PROMPT_OVERLAY", "/tmp/overlay.md")

    senv = session_env()
    for key in expected_serve_only:
        assert key not in senv, key
    assert senv["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"
    assert senv["FLOTILLA_PROTECTED_DIRS"] == "/tmp/prot"
    assert senv["FLOTILLA_GITLAB_ENV"] == "/tmp/gl.env"
    assert senv["FLOTILLA_PROMPT_OVERLAY"] == "/tmp/overlay.md"


def test_d3_cli_runner_and_mcp_tools_do_not_reload_serve_only_env(tmp_path, monkeypatch):
    """D3: cli.main for runner and mcp-tools does not reload SERVE_ONLY_ENV from <repo>/local/flotilla.env when FLOTILLA_HOME == repo."""
    tmp_repo = tmp_path / "repo"
    (tmp_repo / "local").mkdir(parents=True)
    serve_only_values = {
        "FLOTILLA_BIND": "127.0.0.2",
        "FLOTILLA_PORT": "8123",
        "FLOTILLA_TELEGRAM_CHAT_ID": "-1001234567890",
        "FLOTILLA_TELEGRAM_TOKEN": "123456:fake-token",
        "FLOTILLA_TELEGRAM_API": "http://127.0.0.1:9999",
    }
    (tmp_repo / "local" / "flotilla.env").write_text(
        "\n".join(
            [*(f"{k}={v}" for k, v in serve_only_values.items()), "FLOTILLA_SSH_HOSTS=*.remote.example.com"]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(server, "REPO", tmp_repo)
    if hasattr(local_env, "REPO"):
        monkeypatch.setattr(local_env, "REPO", tmp_repo)

    for key, val in serve_only_values.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("FLOTILLA_SSH_HOSTS", "*.remote.example.com")
    monkeypatch.setenv("FLOTILLA_HOME", str(tmp_repo))
    monkeypatch.delenv("FLOTILLA_NO_LOCAL_ENV", raising=False)

    child_env = session_env()
    for key in SERVE_ONLY_ENV:
        assert key not in child_env, key
    assert child_env["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"

    def _apply_child_env(*, with_session_ids: bool) -> None:
        for key in set(SERVE_ONLY_ENV) | set(serve_only_values):
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)
        monkeypatch.delenv("FLOTILLA_NO_LOCAL_ENV", raising=False)
        monkeypatch.setenv("FLOTILLA_HOME", str(tmp_repo))
        monkeypatch.setenv("FLOTILLA_SSH_HOSTS", child_env["FLOTILLA_SSH_HOSTS"])
        if with_session_ids:
            monkeypatch.setenv("FLOTILLA_NAME", "w1")
            monkeypatch.setenv("FLOTILLA_ID", "sid1")
        else:
            monkeypatch.delenv("FLOTILLA_NAME", raising=False)
            monkeypatch.delenv("FLOTILLA_ID", raising=False)

    captured_runner: list[dict[str, str]] = []
    captured_mcp: list[dict[str, str]] = []

    def fake_runner_run(config, session_id, options):
        captured_runner.append(dict(os.environ))
        return 0

    def fake_mcp_run(config, role="worker"):
        captured_mcp.append(dict(os.environ))
        return 0

    monkeypatch.setattr(runner, "run", fake_runner_run)
    monkeypatch.setattr(mcp_tools, "run", fake_mcp_run)

    # runner with FLOTILLA_NAME / FLOTILLA_ID inherited from session_env()
    _apply_child_env(with_session_ids=True)
    assert cli.main(["runner", "--driver", "claude", "sid1"]) == 0
    assert len(captured_runner) == 1
    for key in SERVE_ONLY_ENV:
        assert key not in captured_runner[-1], f"runner reloaded {key}"
        assert key not in os.environ, f"runner leaked {key}"
    assert captured_runner[-1]["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"

    # runner without FLOTILLA_NAME / FLOTILLA_ID
    _apply_child_env(with_session_ids=False)
    assert cli.main(["runner", "--driver", "claude", "sid1"]) == 0
    assert len(captured_runner) == 2
    for key in SERVE_ONLY_ENV:
        assert key not in captured_runner[-1], f"runner (without session ids) reloaded {key}"
        assert key not in os.environ, f"runner (without session ids) leaked {key}"
    assert captured_runner[-1]["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"

    # mcp-tools without FLOTILLA_NAME / FLOTILLA_ID
    _apply_child_env(with_session_ids=False)
    assert cli.main(["mcp-tools", "--role", "worker"]) == 0
    assert len(captured_mcp) == 1
    for key in SERVE_ONLY_ENV:
        assert key not in captured_mcp[-1], f"mcp-tools reloaded {key}"
        assert key not in os.environ, f"mcp-tools leaked {key}"
    assert captured_mcp[-1]["FLOTILLA_SSH_HOSTS"] == "*.remote.example.com"


def test_d3_cli_up_and_serve_load_local_env_even_inside_session(tmp_path, monkeypatch):
    """D3: cli.main(['up']) and cli.main(['serve']) still load <repo>/local/flotilla.env when FLOTILLA_NAME/FLOTILLA_ID are set."""
    tmp_repo = tmp_path / "repo"
    (tmp_repo / "local").mkdir(parents=True)
    overlay_values = {
        "FLOTILLA_BIND": "127.0.0.2",
        "FLOTILLA_PORT": "8123",
        "FLOTILLA_TELEGRAM_CHAT_ID": "-1001234567890",
        "FLOTILLA_TELEGRAM_TOKEN": "123456:fake-token",
        "FLOTILLA_SSH_HOSTS": "*.remote.example.com",
    }
    (tmp_repo / "local" / "flotilla.env").write_text(
        "\n".join(f"{k}={v}" for k, v in overlay_values.items()) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(server, "REPO", tmp_repo)
    if hasattr(local_env, "REPO"):
        monkeypatch.setattr(local_env, "REPO", tmp_repo)

    def _reset_session_env() -> None:
        for key in overlay_values:
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)
        monkeypatch.delenv("FLOTILLA_NO_LOCAL_ENV", raising=False)
        monkeypatch.setenv("FLOTILLA_HOME", str(tmp_repo))
        monkeypatch.setenv("FLOTILLA_NAME", "implementer")
        monkeypatch.setenv("FLOTILLA_ID", "sid-impl")

    up_calls: list[tuple[Config, dict[str, str]]] = []
    serve_calls: list[tuple[Config, dict[str, str]]] = []

    def fake_up(config: Config) -> int:
        up_calls.append((config, dict(os.environ)))
        return 0

    async def fake_serve(config: Config) -> int:
        serve_calls.append((config, dict(os.environ)))
        return 0

    monkeypatch.setattr(cli, "up", fake_up)
    monkeypatch.setattr(app, "serve", fake_serve)

    # cli.main(["up"]) inside a session loads local/flotilla.env into Config and os.environ
    _reset_session_env()
    assert cli.main(["up"]) == 0
    assert len(up_calls) == 1
    up_cfg, up_env = up_calls[0]
    assert up_cfg.bind == "127.0.0.2"
    assert up_cfg.port == 8123
    for key, val in overlay_values.items():
        assert up_env[key] == val
        assert os.environ[key] == val

    # cli.main(["serve"]) inside a session loads local/flotilla.env into Config and os.environ
    _reset_session_env()
    assert cli.main(["serve"]) == 0
    assert len(serve_calls) == 1
    serve_cfg, serve_env = serve_calls[0]
    assert serve_cfg.bind == "127.0.0.2"
    assert serve_cfg.port == 8123
    for key, val in overlay_values.items():
        assert serve_env[key] == val
        assert os.environ[key] == val


# ---- D4: FLOTILLA_HARNESS defaults to disabled None across all callers


@pytest.mark.parametrize("raw", [None, "", "   "], ids=["unset", "empty", "whitespace"])
def test_d4_config_from_env_harness_disabled_by_default(monkeypatch, raw):
    """D4: Config.from_env().harness is None when FLOTILLA_HARNESS is unset, empty, or whitespace."""
    if raw is None:
        monkeypatch.delenv("FLOTILLA_HARNESS", raising=False)
    else:
        monkeypatch.setenv("FLOTILLA_HARNESS", raw)
    assert Config.from_env().harness is None


def test_d4_server_poll_and_harness_info_when_harness_disabled(tmp_path, monkeypatch):
    """D4: Server.poll() and control.harness_info with harness=None skip fingerprinting, log no harness_file, and report unknown sessions."""
    srv = _make_inproc_server(tmp_path, harness_path=None)
    srv.log.append(
        {
            "ts": "2026-11-19T01:00:00.000Z",
            "type": "session_new",
            "id": "sid-1",
            "name": "w1",
            "agent": "claude",
            "dir": str(tmp_path),
            "screen": "flotilla_w1",
            "session_id": "conv-1",
            "role": "worker",
        }
    )

    calls: list[Path] = []

    def spy_fp(path, **kw):
        calls.append(path)
        return ("sha", "sha")

    monkeypatch.setattr(harness, "harness_fingerprint", spy_fp)
    if hasattr(server, "harness_fingerprint"):
        monkeypatch.setattr(server, "harness_fingerprint", spy_fp)

    asyncio.run(srv.poll())
    assert calls == []
    assert [e for e in srv.log.events if e.get("type") == "harness_file"] == []

    board = srv.board()
    assert board["harness_sha"] is None
    assert board["sessions"]["w1"]["harness"] == {
        "state": "unknown",
        "behind": None,
        "since": None,
        "loaded": None,
    }

    info = control.harness_info(srv)
    assert info == {
        "path": None,
        "sha1": None,
        "changed": None,
        "versions": [],
        "sessions": {"current": 0, "stale": 0, "unknown": 1},
    }


def test_d4_inspector_instructions_with_none_harness(tmp_path):
    """D4: inspector.instructions(roots, None, 'unknown') returns workspace AGENTS.md/CLAUDE.md docs without AttributeError."""
    (tmp_path / "AGENTS.md").write_text("# Workspace rules\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("# Local notes\n", encoding="utf-8")
    docs = inspector.instructions([tmp_path], None, "unknown")
    paths = [d["path"] for d in docs]
    assert paths == [str(tmp_path / "AGENTS.md"), str(tmp_path / "CLAUDE.md")]
    assert all(d["harness"] is None for d in docs)


def test_d4_session_transcripts_update_with_none_harness(tmp_path):
    """D4: SessionTranscripts.update(None) updates transcripts without error and leaves loads empty."""
    claude_home = tmp_path / "claude"
    proj = claude_home / "projects" / "x"
    proj.mkdir(parents=True)
    sid = "sess-none-harness"
    records = [
        {
            "type": "attachment",
            "timestamp": "2026-11-19T01:00:00.000Z",
            "attachment": {
                "type": "instructions",
                "files": [{"path": str(tmp_path / "CLAUDE.md"), "type": "User", "content": "rules"}],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-11-19T01:00:01.000Z",
            "message": {"role": "user", "content": "hello"},
        },
    ]
    (proj / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    tr = SessionTranscripts(claude_home, sid)
    tr.update(None)
    assert tr.loads() == []


def test_d4_frontend_harness_model_and_page_handle_null_path():
    """D4: HarnessInfo types path as string | null and HarnessPage handles null path cleanly."""
    model_src = (REPO / "frontend" / "src" / "entities" / "harness" / "model.ts").read_text(encoding="utf-8")
    assert re.search(r"\bpath\s*:\s*string\s*\|\s*null\b", model_src), model_src
    page_src = (REPO / "frontend" / "src" / "entities" / "harness" / "HarnessPage.tsx").read_text(encoding="utf-8")
    assert "path === null" in page_src and "No harness file configured" in page_src


# ---- D5: harness_fingerprint auto-detection and overrides


def test_d5_harness_fingerprint_missing_returns_none(tmp_path):
    """D5: harness_fingerprint(missing_path) returns None."""
    assert harness_fingerprint(tmp_path / "does-not-exist.md") is None


def test_d5_harness_fingerprint_standalone_ignores_siblings(tmp_path):
    """D5: standalone file without .git and tree=None hashes only the instructions file and ignores siblings."""
    instructions = tmp_path / "harness.md"
    instructions.write_text("rules v1\n", encoding="utf-8")
    want = (text_sha("rules v1\n"), text_sha("rules v1\n"))
    assert harness_fingerprint(instructions) == want

    (tmp_path / "sibling.md").write_text("unrelated sibling\n", encoding="utf-8")
    nested = tmp_path / "sub" / "other.md"
    nested.parent.mkdir()
    nested.write_text("unrelated nested\n", encoding="utf-8")
    assert harness_fingerprint(instructions) == want


def test_d5_harness_fingerprint_git_repo_any_folder_name(tmp_path):
    """D5: git-tracked harness dir under any name hashes visible non-.env non-symlink files and reacts to edits/renames."""
    root = tmp_path / "workspace-rules"
    (root / ".git").mkdir(parents=True)
    instructions = root / "CLAUDE.md"
    instructions.write_text("rules v1\n", encoding="utf-8")
    nested = root / "guides" / "style.md"
    nested.parent.mkdir()
    nested.write_text("style v1\n", encoding="utf-8")

    first_tree, first_inst = harness_fingerprint(instructions)
    assert first_inst == text_sha("rules v1\n")
    assert first_tree != first_inst

    # Ignored entries must not change tree_sha1.
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".hidden").write_text("dotfile\n", encoding="utf-8")
    (root / ".dotdir").mkdir()
    (root / ".dotdir" / "inside.md").write_text("ignored\n", encoding="utf-8")
    (root / "secrets.env").write_text("TOKEN=1\n", encoding="utf-8")
    (nested.parent / ".env").write_text("TOKEN=2\n", encoding="utf-8")
    (root / "link.md").symlink_to(instructions)
    assert harness_fingerprint(instructions) == (first_tree, first_inst)

    # Modifying a visible nested file changes tree_sha1 while keeping instructions_sha1 unchanged.
    nested.write_text("style v2\n", encoding="utf-8")
    second_tree, second_inst = harness_fingerprint(instructions)
    assert second_tree != first_tree
    assert second_inst == first_inst

    # Renaming a visible nested file changes tree_sha1 while keeping instructions_sha1 unchanged.
    nested.rename(nested.with_name("renamed.md"))
    third_tree, third_inst = harness_fingerprint(instructions)
    assert third_tree not in (first_tree, second_tree)
    assert third_inst == first_inst


def test_d5_harness_fingerprint_explicit_tree_override_and_config(tmp_path, monkeypatch):
    """D5: tree=True forces tree hashing without .git; tree=False forces single-file hashing with .git; Config parses FLOTILLA_HARNESS_TREE."""
    # Non-git dir with tree=True
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    inst1 = plain_dir / "CLAUDE.md"
    inst1.write_text("rules\n", encoding="utf-8")
    extra1 = plain_dir / "note.md"
    extra1.write_text("v1\n", encoding="utf-8")
    t1, i1 = harness_fingerprint(inst1, tree=True)
    assert i1 == text_sha("rules\n")
    extra1.write_text("v2\n", encoding="utf-8")
    t2, i2 = harness_fingerprint(inst1, tree=True)
    assert t2 != t1 and i2 == i1

    # Git dir with tree=False
    git_dir = tmp_path / "git-harness"
    (git_dir / ".git").mkdir(parents=True)
    inst2 = git_dir / "CLAUDE.md"
    inst2.write_text("rules\n", encoding="utf-8")
    extra2 = git_dir / "note.md"
    extra2.write_text("v1\n", encoding="utf-8")
    want_single = (text_sha("rules\n"), text_sha("rules\n"))
    assert harness_fingerprint(inst2, tree=False) == want_single
    extra2.write_text("v2\n", encoding="utf-8")
    assert harness_fingerprint(inst2, tree=False) == want_single

    # Config.from_env().harness_tree
    for raw, expected in [
        (None, None),
        ("", None),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("maybe", None),
    ]:
        if raw is None:
            monkeypatch.delenv("FLOTILLA_HARNESS_TREE", raising=False)
        else:
            monkeypatch.setenv("FLOTILLA_HARNESS_TREE", raw)
        assert Config.from_env().harness_tree is expected, raw


# ---- D6: FLOTILLA_PROTECTED_DIRS in flotilla/coordination/delegates.py


def test_d6_configured_protected_dirs_parsing_and_dedup(tmp_path):
    """D6: configured_protected_dirs returns () when unset/empty/colons-only and deduplicates resolved paths in order."""
    assert delegates.configured_protected_dirs({}) == ()
    assert delegates.configured_protected_dirs({"FLOTILLA_PROTECTED_DIRS": ""}) == ()
    assert delegates.configured_protected_dirs({"FLOTILLA_PROTECTED_DIRS": "   "}) == ()
    assert delegates.configured_protected_dirs({"FLOTILLA_PROTECTED_DIRS": "::: : :"}) == ()

    one = tmp_path / "one"
    one.mkdir()
    raw = f"{one}: ~/two : {one}"
    got = delegates.configured_protected_dirs({"FLOTILLA_PROTECTED_DIRS": raw})
    assert got == (one.resolve(), Path("~/two").expanduser().resolve())


def test_d6_default_protected_paths_and_edit_enforcement(tmp_path, monkeypatch):
    """D6, D7: Enforce default and configured paths while leaving the legacy directory editable."""
    cwd = tmp_path / "work"
    cwd.mkdir()
    prot = cwd / "prot"
    prot.mkdir()
    legacy = cwd / LEGACY_HARNESS_DIR
    legacy.mkdir()

    # Unset FLOTILLA_PROTECTED_DIRS
    monkeypatch.delenv("FLOTILLA_PROTECTED_DIRS", raising=False)
    defaults = delegates._protected_paths(())
    assert (Path.home() / "flotilla" / "state").resolve() in defaults
    assert (Path.home() / "flotilla" / "graph.json").resolve() in defaults
    assert not any(p.name == LEGACY_HARNESS_DIR for p in defaults), defaults

    legacy_note = str(legacy / "note.md")
    cmd_legacy = {"toolCall": {"title": "Bash", "kind": "execute", "rawInput": {"command": f"echo hi > {legacy_note}"}}}
    assert delegates.permission_decision("edit", cmd_legacy, str(cwd)) == (True, None)
    assert delegates.path_violation("edit", "write_file", "edit", {"TargetFile": legacy_note}, None, str(cwd)) is None
    assert delegates.claude_permission_decision("edit", "Write", {"file_path": legacy_note}, str(cwd)) == (True, None)

    # Set FLOTILLA_PROTECTED_DIRS to prot
    monkeypatch.setenv("FLOTILLA_PROTECTED_DIRS", str(prot))
    with_prot = delegates._protected_paths(())
    assert prot.resolve() in with_prot

    prot_file = str(prot / "secret.md")
    cmd_prot = {"toolCall": {"title": "Bash", "kind": "execute", "rawInput": {"command": f"echo hi > {prot_file}"}}}
    ok_perm, reason_perm = delegates.permission_decision("edit", cmd_prot, str(cwd))
    assert ok_perm is False and reason_perm

    pv = delegates.path_violation("edit", "write_file", "edit", {"TargetFile": prot_file}, None, str(cwd))
    assert pv is not None and pv != ""

    ok_claude, reason_claude = delegates.claude_permission_decision("edit", "Write", {"file_path": prot_file}, str(cwd))
    assert ok_claude is False and reason_claude


def test_d6_delegate_system_prompt_protected_dirs(tmp_path, monkeypatch):
    """D6: delegate_system_prompt omits legacy dir when FLOTILLA_PROTECTED_DIRS is empty and lists configured dirs when set."""
    cwd = tmp_path / "work"
    cwd.mkdir()
    prot = tmp_path / "protected-rules"
    prot.mkdir()

    monkeypatch.delenv("FLOTILLA_PROTECTED_DIRS", raising=False)
    prompt_default = delegates.delegate_system_prompt("caller", None, "edit", str(cwd))
    assert LEGACY_HARNESS_DIR not in prompt_default

    monkeypatch.setenv("FLOTILLA_PROTECTED_DIRS", str(prot))
    prompt_from_env = delegates.delegate_system_prompt("caller", None, "edit", str(cwd))
    assert str(prot.resolve()) in prompt_from_env

    explicit = tmp_path / "explicit-prot"
    explicit.mkdir()
    prompt_explicit = delegates.delegate_system_prompt("caller", None, "edit", str(cwd), protected_dirs=[explicit])
    assert str(explicit.resolve()) in prompt_explicit


# ---- D7: GitLab credentials from env or FLOTILLA_GITLAB_ENV only (Python)


def test_d7_gitlab_credentials_env_and_file_precedence(tmp_path, monkeypatch):
    """D7: gitlab_credentials prefers non-empty env vars over FLOTILLA_GITLAB_ENV and fills missing fields from the file."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    env_file = cfg / "gitlab.env"
    env_file.write_text(
        "# comment\n"
        'export GITLAB_URL="https://file.gitlab.example.com"\n'
        "GITLAB_TOKEN='glpat-file-tok'\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FLOTILLA_GITLAB_ENV", "~/cfg/gitlab.env")
    monkeypatch.setenv("GITLAB_URL", "https://env.gitlab.example.com")
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-env-tok")
    assert git_work.gitlab_credentials() == ("https://env.gitlab.example.com", "glpat-env-tok")

    # Partial env: missing token filled from file, non-empty env URL still wins.
    monkeypatch.setenv("GITLAB_TOKEN", "   ")
    assert git_work.gitlab_credentials() == ("https://env.gitlab.example.com", "glpat-file-tok")

    # Both unset: both come from FLOTILLA_GITLAB_ENV.
    monkeypatch.delenv("GITLAB_URL", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    assert git_work.gitlab_credentials() == ("https://file.gitlab.example.com", "glpat-file-tok")


def test_d7_gitlab_credentials_never_reads_legacy_internal_path(tmp_path, monkeypatch):
    """D7: when FLOTILLA_GITLAB_ENV is unset or blank, gitlab_credentials never reads ~/agents-.../gitlab.env."""
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = tmp_path / LEGACY_HARNESS_DIR
    legacy.mkdir()
    (legacy / "gitlab.env").write_text(
        "GITLAB_URL=https://legacy.example.com\nGITLAB_TOKEN=glpat-legacy-tok\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("FLOTILLA_GITLAB_ENV", raising=False)
    monkeypatch.delenv("GITLAB_URL", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    assert git_work.gitlab_credentials() == ("", "")

    monkeypatch.setenv("FLOTILLA_GITLAB_ENV", "  ")
    monkeypatch.setenv("GITLAB_URL", "https://only-url.example.com")
    assert git_work.gitlab_credentials() == ("https://only-url.example.com", "")


def test_d7_gitlab_credentials_strips_whitespace_only_env_vars(tmp_path, monkeypatch):
    """D7: gitlab_credentials strips whitespace-only GITLAB_URL/GITLAB_TOKEN to '' when FLOTILLA_GITLAB_ENV is unset or lacks those fields."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FLOTILLA_GITLAB_ENV", raising=False)
    monkeypatch.setenv("GITLAB_URL", "   ")
    monkeypatch.setenv("GITLAB_TOKEN", "  \t ")
    assert git_work.gitlab_credentials() == ("", "")

    empty_env = tmp_path / "empty.env"
    empty_env.write_text("# no gitlab credentials\nOTHER_KEY=value\n", encoding="utf-8")
    monkeypatch.setenv("FLOTILLA_GITLAB_ENV", str(empty_env))
    assert git_work.gitlab_credentials() == ("", "")

    partial_env = tmp_path / "partial.env"
    partial_env.write_text("GITLAB_URL=https://partial.gitlab.example.com\n", encoding="utf-8")
    monkeypatch.setenv("FLOTILLA_GITLAB_ENV", str(partial_env))
    assert git_work.gitlab_credentials() == ("https://partial.gitlab.example.com", "")


# ---- D9: FLOTILLA_SSH_HOSTS defaults to empty


def test_d9_host_patterns_and_read_records_default_disabled(tmp_path, monkeypatch):
    """D9: host_patterns() returns [] when FLOTILLA_SSH_HOSTS is unset/empty, and read_records returns {}."""
    monkeypatch.delenv("FLOTILLA_SSH_HOSTS", raising=False)
    assert remote_processes.host_patterns() == []

    monkeypatch.setenv("FLOTILLA_SSH_HOSTS", "")
    assert remote_processes.host_patterns() == []

    folder = tmp_path / "ssh-hosts"
    folder.mkdir()
    (folder / "root@worker1.remote.example.com_22").write_text(
        "host=worker1.remote.example.com\nuser=root\nport=22\nidentity=\nidentities_only=\nsession=s1\nts=100\nend\n",
        encoding="utf-8",
    )
    assert remote_processes.read_records(folder, remote_processes.host_patterns()) == {}

    monkeypatch.setenv("FLOTILLA_SSH_HOSTS", "*.remote.example.com, box*.example.com ")
    assert remote_processes.host_patterns() == ["*.remote.example.com", "box*.example.com"]
    recs = remote_processes.read_records(folder, remote_processes.host_patterns())
    assert list(recs) == ["worker1.remote.example.com"]


# ---- D10: FLOTILLA_TELEGRAM_CHAT_ID replaces hardcoded FORUM_ID


def test_d10_read_chat_id_env_dotenv_and_validation(tmp_path, monkeypatch):
    """D10: read_chat_id reads negative int from env or <home>/.env and returns None for unset/invalid/non-negative values."""
    assert telegram.CHAT_ID_NAME == "FLOTILLA_TELEGRAM_CHAT_ID"
    cfg = Config(
        home=tmp_path,
        claude_home=tmp_path / "claude",
        harness=None,
        port=0,
        bind="127.0.0.1",
        frontend_dist=tmp_path / "dist",
    )
    monkeypatch.delenv("FLOTILLA_TELEGRAM_CHAT_ID", raising=False)
    assert telegram.read_chat_id(cfg) is None

    # Reads from <home>/.env when unset in env
    (tmp_path / ".env").write_text("FLOTILLA_TELEGRAM_CHAT_ID=-1001234567890\n", encoding="utf-8")
    assert telegram.read_chat_id(cfg) == -1001234567890

    # Env takes precedence over <home>/.env
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", "-1009876543210")
    assert telegram.read_chat_id(cfg) == -1009876543210

    # Invalid or non-negative values -> None (even if .env had a valid value? test without .env first)
    (tmp_path / ".env").unlink()
    for bad in ("", "   ", "abc", "0", "12345"):
        monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", bad)
        assert telegram.read_chat_id(cfg) is None, bad

    # Invalid value in .env -> None
    monkeypatch.delenv("FLOTILLA_TELEGRAM_CHAT_ID", raising=False)
    (tmp_path / ".env").write_text("FLOTILLA_TELEGRAM_CHAT_ID=12345\n", encoding="utf-8")
    assert telegram.read_chat_id(cfg) is None


def test_d10_telegram_enabled_and_load_discards_mismatched_chat_id(tmp_path, monkeypatch):
    """D10: Telegram.enabled requires both token and negative forum_id; load() discards linked chat_id != forum_id."""
    srv = _make_inproc_server(tmp_path, harness_path=None)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", "123456789:test-token")
    monkeypatch.delenv("FLOTILLA_TELEGRAM_CHAT_ID", raising=False)

    tg_off = telegram.Telegram(srv)
    assert tg_off.forum_id is None
    assert tg_off.enabled is False
    assert tg_off.view()["enabled"] is False

    # Write saved state with a different chat_id, then reload with configured chat_id.
    srv.config.state.mkdir(parents=True, exist_ok=True)
    (srv.config.state / "telegram.json").write_text(
        json.dumps(
            {
                "linked": {"chat_id": -1009999999999, "user_id": 42, "name": "Alice", "username": "alice"},
                "pending": [],
                "topics": {"Alerts": 1},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", "-1001234567890")
    tg_on = telegram.Telegram(srv)
    assert tg_on.forum_id == -1001234567890
    assert tg_on.enabled is True
    assert tg_on.view()["enabled"] is True
    assert tg_on.state.get("linked") is None


def test_d10_bell_off_state_mentions_token_and_chat_id():
    """D10: Bell.tsx off-state guidance mentions both FLOTILLA_TELEGRAM_TOKEN and FLOTILLA_TELEGRAM_CHAT_ID."""
    bell_src = (REPO / "frontend" / "src" / "entities" / "notify" / "Bell.tsx").read_text(encoding="utf-8")
    assert "FLOTILLA_TELEGRAM_TOKEN" in bell_src
    assert "FLOTILLA_TELEGRAM_CHAT_ID" in bell_src


# ---- D11: prompts/contract-mcp.md neutral SSH wording + FLOTILLA_PROMPT_OVERLAY


def test_d11_contract_mcp_has_neutral_ssh_bullet():
    """D11: prompts/contract-mcp.md contains the exact neutral FLOTILLA_SSH_HOSTS bullet."""
    expected = (
        "* On remote hosts matching `FLOTILLA_SSH_HOSTS`, the `ssh` on your PATH tags the remote command, "
        "so its processes show on the board as yours and carry `FLOTILLA_NAME` and `FLOTILLA_ID`. "
        "A `docker run` written in the command, or in a bash script it runs, gets the labels; under `nohup` "
        "or `setsid`, give `--name` or the labels yourself. Run `/usr/bin/ssh` only when the tagging breaks "
        "a command (a remote shell that is not sh or bash, a forced command)."
    )
    lines = (REPO / "prompts" / "contract-mcp.md").read_text(encoding="utf-8").splitlines()
    # Join wrapped continuation lines under bullets to match either single-line or wrapped formatting.
    bullets: list[str] = []
    for ln in lines:
        if ln.startswith("* "):
            bullets.append(ln)
        elif ln.startswith("  ") and bullets and ln.strip():
            bullets[-1] += " " + ln.strip()
    assert expected in bullets, bullets


def test_d11_contract_text_prompt_overlay(tmp_path, monkeypatch):
    """D11: contract_text appends FLOTILLA_PROMPT_OVERLAY or explicit prompt_overlay, and skips when empty/missing/blank."""
    monkeypatch.delenv("FLOTILLA_PROMPT_OVERLAY", raising=False)
    base = graph.contract_text("w1")

    overlay = tmp_path / "overlay.md"
    overlay.write_text("\n  ## Local Rules\nKeep deploys safe.\n  ", encoding="utf-8")

    # From env when prompt_overlay is None
    monkeypatch.setenv("FLOTILLA_PROMPT_OVERLAY", str(overlay))
    assert graph.contract_text("w1") == base + "\n## Local Rules\nKeep deploys safe."

    # Explicit empty string skips overlay even when env var is set
    assert graph.contract_text("w1", prompt_overlay="") == base

    # Explicit path overrides env var
    other = tmp_path / "other.md"
    other.write_text("Explicit overlay", encoding="utf-8")
    assert graph.contract_text("w1", prompt_overlay=other) == base + "\nExplicit overlay"

    # Missing file -> appends nothing
    assert graph.contract_text("w1", prompt_overlay=tmp_path / "missing.md") == base

    # Whitespace-only file -> appends nothing
    blank = tmp_path / "blank.md"
    blank.write_text("   \n\t\n", encoding="utf-8")
    assert graph.contract_text("w1", prompt_overlay=blank) == base


# ---- D13: Licensing, packaging, flotilla.env.example, and documentation


def test_d13_license_and_package_metadata():
    """D13: LICENSE has verbatim GNU AGPL v3.0 text and package manifests set AGPL-3.0-only with author Oleh Skip."""
    license_path = REPO / "LICENSE"
    assert license_path.is_file(), "LICENSE file is missing"
    license_text = license_path.read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3, 19 November 2007" in license_text

    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license"] == "AGPL-3.0-only"
    assert pyproject["project"]["authors"] == [{"name": "Oleh Skip"}]

    frontend_pkg = json.loads((REPO / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert frontend_pkg["license"] == "AGPL-3.0-only"

    vscode_pkg = json.loads((REPO / "vscode-ext" / "package.json").read_text(encoding="utf-8"))
    assert vscode_pkg["license"] == "AGPL-3.0-only"


def test_d13_env_example_contributing_security_and_readme():
    """D13, D7: Verify public documentation and the setup guides linked from the README."""
    gitignore_lines = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/local/" in gitignore_lines

    env_example = REPO / "flotilla.env.example"
    assert env_example.is_file(), "flotilla.env.example is missing"
    env_text = env_example.read_text(encoding="utf-8")
    for var in (
        "FLOTILLA_BIND",
        "FLOTILLA_PORT",
        "FLOTILLA_HARNESS",
        "FLOTILLA_HARNESS_TREE",
        "FLOTILLA_PROTECTED_DIRS",
        "FLOTILLA_SSH_HOSTS",
        "FLOTILLA_GITLAB_ENV",
        "FLOTILLA_TELEGRAM_CHAT_ID",
        "FLOTILLA_PROMPT_OVERLAY",
    ):
        assert var in env_text, f"{var} missing from flotilla.env.example"

    contributing = REPO / "CONTRIBUTING.md"
    assert contributing.is_file(), "CONTRIBUTING.md is missing"
    contrib_text = contributing.read_text(encoding="utf-8")
    assert "pytest tests/test_docs_and_screenshots.py" in contrib_text
    assert "npm run typecheck" in contrib_text

    security = REPO / "SECURITY.md"
    assert security.is_file(), "SECURITY.md is missing"
    sec_text = security.read_text(encoding="utf-8")
    assert len(sec_text.strip()) > 100

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    setup = "docs/guides/getting-started.md"
    auth = "docs/guides/auth-and-remote.md"
    assert f"]({setup})" in readme
    assert f"]({auth})" in readme
    assert "```mermaid" in (REPO / setup).read_text(encoding="utf-8")
    config_guide = (REPO / auth).read_text(encoding="utf-8")
    for driver_name in ("Claude Code", "Antigravity", "Codex", "OpenCode"):
        assert driver_name in readme, driver_name
    assert "flotilla.env.example" in config_guide
    assert "local/flotilla.env" in config_guide
    assert "FLOTILLA_TELEGRAM_TOKEN" in config_guide
    assert "FLOTILLA_TELEGRAM_CHAT_ID" in config_guide
    assert "GNU Affero General Public License v3.0" in readme
    assert "AGPL-3.0-only" in readme
    assert "Copyright (C) 2026 Oleh Skip" in readme


# ---- D14: GitHub Actions CI workflow


def test_d14_github_actions_ci_workflow():
    """D14: .github/workflows/ci.yml triggers on push to main and pull_request and defines hygiene, frontend, vscode-ext, and pytest jobs."""
    ci_path = REPO / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file(), ".github/workflows/ci.yml is missing"
    text = ci_path.read_text(encoding="utf-8")

    # Triggers on push to main and pull_request
    assert re.search(r"^\s*push\s*:", text, re.MULTILINE)
    assert re.search(r"main", text)
    assert re.search(r"^\s*pull_request\s*:", text, re.MULTILINE)

    # All four jobs exist on ubuntu-latest
    for job in ("hygiene", "frontend", "vscode-ext", "pytest"):
        assert re.search(rf"^  {re.escape(job)}\s*:", text, re.MULTILINE), f"job {job} missing"
    assert text.count("ubuntu-latest") >= 4

    # Required commands and versions
    assert "uv sync" in text
    assert "uv run pytest tests/test_docs_and_screenshots.py" in text
    assert "22" in text
    assert "npm ci" in text
    assert "npm run typecheck" in text
    assert "npm run lint" in text
    assert "npm run format:check" in text
    assert "npm run build" in text
    assert "npm test" in text
    assert "screen" in text
    assert "3.13" in text
    assert re.search(r"CI\s*[:=]\s*['\"]?true['\"]?", text)
    assert re.search(r"uv run pytest\s*$", text, re.MULTILINE) or re.search(r"uv run pytest\b(?!\s+tests/test_docs_and_screenshots\.py)", text)
