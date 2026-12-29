"""Public HTTP contracts for opening text artifacts by absolute path."""

import hashlib
import json
import os
from datetime import datetime
from urllib.parse import urlencode

from conftest import wait_for
from night_helpers import seed_events
from test_review_artifacts import (
    LIMIT,
    artifact,
    assert_error,
    entries,
    entry,
    index,
    put,
    session_event,
)


def boot(flotilla, directory, *sessions, **environment):
    """Start scratch serve with optional absolute-root settings."""
    seeded = [session_event("writer", directory), *sessions]
    seed_events(flotilla, seeded)
    flotilla.start_server(**environment)
    names = {s["name"] for s in seeded if s.get("type") == "session_new"}
    assert wait_for(
        lambda: names
        <= {e.get("name") for e in flotilla.events() if e.get("type") == "session_state"},
        timeout=10,
    )


def read(flotilla, file, content, *, name="writer", path=None):
    """Check the existing artifact shape with an exact response identity and text."""
    status, headers, raw = artifact(flotilla, name=name, abs=str(file))
    assert status == 200, raw[:200]
    assert headers["Cache-Control"] == "private, no-store"
    document = json.loads(raw)
    assert set(document) == {"path", "mtime", "hash", "content"}
    assert document["path"] == (str(file) if path is None else path)
    assert datetime.fromisoformat(document["mtime"]) == entry(file.name)[1]
    assert document["hash"] == hashlib.sha256(content).hexdigest()
    assert document["content"] == content.decode()
    return document


def test_text_artifact_picker_stays_local(flotilla, tmp_path):
    """D1/D2: External files and local source text do not expand the picker."""
    workspace = tmp_path / ".worktrees" / "writer"
    spec = put(workspace, "specs/a.md")
    put(workspace, "decision_log.md")
    put(workspace, "README.md")
    put(workspace, "docs/design.md")
    local = put(workspace, "specs/source.py", b"print('review')\n")
    put(flotilla.user_home, "sibling/specs/b.md")
    boot(flotilla, workspace)

    discovered = index(flotilla)
    assert entries(discovered["specs"]) == [entry("specs/a.md")]
    assert entries([discovered["decision_log"]]) == [entry("decision_log.md")]
    assert entries(discovered["docs"]) == [entry("README.md"), entry("docs/design.md")]
    assert json.loads(artifact(flotilla, path="specs/a.md")[2]) == read(
        flotilla, spec, b"# Review\n", path="specs/a.md"
    )
    assert_error(artifact(flotilla, path="specs/source.py"), 400)
    read(flotilla, local, b"print('review')\n")


def test_text_artifact_home_reads_and_auth(flotilla, tmp_path):
    """D2/D5: Read exact text from sibling worktrees under the scratch serve home."""
    workspace = tmp_path / "writer"
    workspace.mkdir()
    stale = session_event("stale", tmp_path / "missing")
    content = "text π\r\n\tline two\r\n".encode()
    paths = [
        "peer/specs/cross-worktree.md",
        "peer/source #.py",
        "peer/config.json",
        "peer/rules.yaml",
        "peer/main.ts",
        "peer/script.sh",
        "peer/Makefile",
    ]
    files = [put(flotilla.user_home, relative, content) for relative in paths]
    boot(flotilla, workspace, stale)
    before = flotilla.events()

    for file in files:
        read(flotilla, file, content)
    read(flotilla, files[0], content, name="stale")
    assert_error(artifact(flotilla, name="unknown", abs=str(files[0])), 404)
    query = urlencode({"abs": str(files[0])})
    assert flotilla.http(f"/api/sessions/writer/artifact?{query}", auth=False)[0] == 401
    assert flotilla.events() == before


def test_text_artifact_configured_roots_check_both_spellings(flotilla, tmp_path):
    """D3: Authorize configured roots and refuse outside paths before reporting existence."""
    workspace = tmp_path / "writer"
    workspace.mkdir()
    shared = tmp_path / "shared"
    source = put(shared, "code.txt", b"First")
    second_root = tmp_path / "other"
    second = put(second_root, "test.json", b"{}")
    alias_root = tmp_path / "visible-shared"
    alias_root.symlink_to(shared, target_is_directory=True)
    outside = put(tmp_path / "shared-lookalike", "code.txt", b"OUTSIDE_FIXTURE")
    home_file = put(flotilla.user_home, "stray.txt", b"OUTSIDE_FIXTURE")
    missing = outside.with_name("absent.txt")
    (shared / "dangling.txt").symlink_to(missing)
    (shared / "away.txt").symlink_to(outside)
    bad_root = put(tmp_path, "not-a-directory", b"OUTSIDE_FIXTURE")
    roots = os.pathsep.join(map(str, (alias_root, second_root, bad_root)))
    boot(flotilla, workspace, FLOTILLA_ARTIFACT_ROOTS=roots)

    read(flotilla, alias_root / source.name, b"First", path=str(source))
    read(flotilla, source, b"First")
    read(flotilla, second, b"{}")
    for file in (
        outside,
        home_file,
        missing,
        shared / "dangling.txt",
        shared / "away.txt",
        bad_root,
    ):
        assert_error(
            artifact(flotilla, abs=str(file)),
            403,
            private=[tmp_path, "OUTSIDE_FIXTURE"],
        )
    assert_error(
        artifact(flotilla, abs=str(shared / "missing.txt")), 404, private=[tmp_path]
    )


def test_text_artifact_empty_roots_only_allow_session_files(flotilla, tmp_path):
    """D3: An explicit empty setting disables expansion but allows session source files."""
    workspace = tmp_path / "writer"
    file = put(workspace, "main.ts", b"const ready = true;\n")
    outside = put(flotilla.user_home, "other/main.ts", b"OUTSIDE_FIXTURE")
    boot(flotilla, workspace, FLOTILLA_ARTIFACT_ROOTS="")
    read(flotilla, file, b"const ready = true;\n")
    assert_error(artifact(flotilla, abs=str(outside)), 403, private=[outside])


def test_text_artifact_denies_secret_names_aliases_and_config_roots(flotilla, tmp_path):
    """D4: Check alias spellings and targets, hardlinks, and active credential roots."""
    home = flotilla.user_home
    workspace = home / "writer"
    canonical = put(workspace, "specs/a.md")
    local_alias = workspace / "specs" / "alias.txt"
    local_alias.symlink_to(canonical)
    forbidden = [
        put(home, name, b"PRIVATE_FIXTURE")
        for name in (
            ".env",
            "PROJECT.ENV",
            ".ssh/id_rsa",
            ".ssh/id_ed25519.pub",
            "Identity.PEM",
            "Identity.KEY",
            "cache/OAuth-Token.backup",
            "backup/CREDENTIALS.json",
            "state/passwd",
            "state/flotilla.db-wal",
            "config/CREDENTIALS-cache/report.md",
            "codex-runtime/auth.json",
            "claude-runtime/auth.json",
            "agy-runtime/auth.json",
        )
    ]
    # Flotilla state exists outside HOME, so configure it as an otherwise reachable root.
    live_like_state = put(flotilla.state, "private-artifact.md", b"PRIVATE_FIXTURE")
    disguised = workspace / "specs" / "public.md"
    disguised.symlink_to(live_like_state)
    hardlink = workspace / "specs" / "innocent.md"
    hardlink.hardlink_to(forbidden[0])
    key_alias = workspace / "review.txt"
    key_alias.symlink_to(home / ".ssh" / "id_rsa")
    directory_alias = workspace / "archive"
    directory_alias.symlink_to(home / ".ssh", target_is_directory=True)
    forbidden_alias_name = workspace / "comment.PEM"
    forbidden_alias_name.symlink_to(canonical)
    native_sessions = {
        agent: put(
            home, f"{agent}-runtime/project/specs/a.md", b"PRIVATE_FIXTURE"
        ).parents[1]
        for agent in ("codex", "claude", "agy")
    }
    boot(
        flotilla,
        workspace,
        *(
            session_event(agent, directory)
            for agent, directory in native_sessions.items()
        ),
        FLOTILLA_ARTIFACT_ROOTS=os.pathsep.join(
            map(str, (home, flotilla.state.parent))
        ),
        CODEX_HOME=str(home / "codex-runtime"),
        CLAUDE_CONFIG_DIR=str(home / "claude-runtime"),
        FLOTILLA_AGY_HOME=str(home / "agy-runtime"),
    )

    for file in (
        *forbidden,
        live_like_state,
        disguised,
        hardlink,
        key_alias,
        directory_alias / "id_rsa",
        forbidden_alias_name,
    ):
        assert_error(
            artifact(flotilla, abs=str(file)),
            403,
            private=[flotilla.base, "PRIVATE_FIXTURE"],
        )
    for agent in native_sessions:
        assert_error(
            artifact(flotilla, name=agent, path="specs/a.md"),
            403,
            private=[home, "PRIVATE_FIXTURE"],
        )
        assert_error(
            flotilla.http(f"/api/sessions/{agent}/artifacts"),
            403,
            private=[home, "PRIVATE_FIXTURE"],
        )
    read(flotilla, local_alias, b"# Review\n", path="specs/a.md")
    assert_error(
        artifact(flotilla, path="specs/innocent.md"),
        403,
        private=[workspace, "PRIVATE_FIXTURE"],
    )
    assert_error(artifact(flotilla, path="specs/public.md"), 403)
    assert_error(artifact(flotilla, path="specs/alias.txt"), 400)
    assert entries(index(flotilla)["specs"]) == [entry("specs/a.md")]


def test_text_artifact_default_codex_root_is_protected_inside_session(flotilla):
    """D4: A recorded session root does not authorize default Codex credentials."""
    codex_root = flotilla.user_home / ".codex"
    file = put(codex_root, "auth.json", b"PRIVATE_FIXTURE")
    put(codex_root, "specs/a.md", b"PRIVATE_FIXTURE")
    boot(flotilla, codex_root, CODEX_HOME=None)

    for result in (
        artifact(flotilla, abs=str(file)),
        artifact(flotilla, path="specs/a.md"),
        flotilla.http("/api/sessions/writer/artifacts"),
    ):
        assert_error(result, 403, private=[codex_root, "PRIVATE_FIXTURE"])


def test_text_artifact_bounds_and_nonregular_sources(flotilla, tmp_path):
    """D5: Absolute non-Markdown reads share the byte bound and refuse nonregular files."""
    workspace = tmp_path / "writer"
    workspace.mkdir()
    home = flotilla.user_home
    valid = "π".encode() * (LIMIT // 2)
    max_file = put(home, "max.txt", valid)
    oversized = put(home, "oversized.json", b"a" * (LIMIT + 1))
    invalid_utf8 = put(home, "binary.sh", b"bad\xff")
    bad_nul = put(home, "binary.md", b"bad\0")
    fifo = home / "stream.ts"
    os.mkfifo(fifo)
    directory = home / "folder.txt"
    directory.mkdir()
    boot(flotilla, workspace)

    read(flotilla, max_file, valid)
    for file in (oversized, invalid_utf8, bad_nul):
        assert_error(artifact(flotilla, abs=str(file)), 400, private=[home])
    for file in (fifo, directory):
        assert_error(artifact(flotilla, abs=str(file)), 403, private=[home])
    assert_error(artifact(flotilla, abs=str(home / "missing.txt")), 404, private=[home])
    assert_error(
        artifact(flotilla, abs=str(home) + "/../read.txt"), 403, private=[home]
    )
    assert_error(artifact(flotilla, abs=str(home) + "//read.txt"), 400, private=[home])
