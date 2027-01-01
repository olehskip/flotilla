"""Tests for specs/manager-control-and-reload-prompts.md (D9-D12):
Codex SessionStart hook reload prompt propagation, Antigravity append_file change detection,
codebase-memory.md nudges & deterministic project/worktree slug injection, and Hypothesis
properties for project_slug and append change detection.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path

from acp_fake import acp_requests, acp_sid_of
from codex_fake import observations as codex_observations
from codex_fake import requests as codex_requests
from conftest import REPO, needs_screen
from ctl_fixtures import start
from hypothesis import given
from hypothesis import strategies as st
from sdk_fixtures import sdk, sdk_new  # noqa: F401
from test_agy_background_tasks import agy_bg_env  # noqa: F401
from test_antigravity_driver import DriverEnv
from test_codebase_memory import (
    _install_fake_cbm,
    _make_scratch_server,
    _parse_codex_c_args,
    _path_without_cbm,
    _session_new,
)
from test_codex_steer_visibility import CodexDriverEnv
from test_opencode_driver import eventually

from flotilla.lifecycle import codebase_memory as cbm
from flotilla import control, runner
from flotilla.coordination import graph
from flotilla.drivers.antigravity import AcpDelegateClient, AntigravityDriver
from flotilla.drivers.claude import ClaudeDelegateClient
from flotilla.drivers.codex import CodexDelegateClient, CodexDriver

PROMPT_CBM_PATH = REPO / "prompts" / "codebase-memory.md"
T0 = "2026-12-25T10:00:00.000Z"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _codex_mapping(env: CodexDriverEnv, session_id: str) -> dict:
    return json.loads((env.state / "codex" / f"{session_id}.json").read_text(encoding="utf-8"))


def _agy_meta(env, session_id: str) -> dict:
    return json.loads((env.state / "antigravity" / f"{session_id}.json").read_text(encoding="utf-8"))


def _run_codex_hook(
    stdin_text: str,
    *,
    prompt_file: Path | str | None = None,
    ack_file: Path | str | None = None,
) -> subprocess.CompletedProcess:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FLOTILLA_CODEX_PROMPT_FILE", "FLOTILLA_CODEX_PROMPT_ACK")
    }
    env["PYTHONPATH"] = str(REPO)
    if prompt_file is not None:
        env["FLOTILLA_CODEX_PROMPT_FILE"] = str(prompt_file)
    if ack_file is not None:
        env["FLOTILLA_CODEX_PROMPT_ACK"] = str(ack_file)
    return subprocess.run(
        [sys.executable, "-P", "-m", "flotilla", "codex-session-start-hook"],
        input=stdin_text,
        capture_output=True,
        text=True,
        cwd=str(REPO),
        env=env,
        timeout=15,
    )


def _init_git_repo_and_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=main_repo, env=git_env, check=True)
    (main_repo / "README.md").write_text("hello\n")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, env=git_env, check=True)
    wt_dir = tmp_path / "wt-branch"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feat-1", str(wt_dir)],
        cwd=main_repo,
        env=git_env,
        check=True,
    )
    return main_repo, wt_dir


# =============================================================================
# D9: Codex Reload Prompt Propagation via SessionStart hook
# =============================================================================


def test_d9_codex_session_start_hook_cli(tmp_path):
    """D9: flotilla codex-session-start-hook outputs SessionStart additionalContext and writes
    sha256 ack for source in ('resume', 'fork'), and outputs nothing for other sources or empty/missing files."""
    prompt_file = tmp_path / "prompt.md"
    raw_text = "# Speaking contract (flotilla)\nUpdated rules v2.\n"
    prompt_file.write_text(raw_text, encoding="utf-8")
    want_sha = _sha256(raw_text)

    # resume & fork emit valid single-line JSON with superseding preamble + exact raw_text and write ack
    for source in ("resume", "fork"):
        ack_file = tmp_path / f"{source}.prompt-ack"
        proc = _run_codex_hook(
            json.dumps({"source": source}),
            prompt_file=prompt_file,
            ack_file=ack_file,
        )
        assert proc.returncode == 0, proc.stderr
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        assert len(lines) == 1, proc.stdout
        payload = json.loads(lines[0])
        hso = payload["hookSpecificOutput"]
        assert hso["hookEventName"] == "SessionStart"
        ctx = hso["additionalContext"]
        assert ctx.endswith(f"\n\n{raw_text}"), ctx
        assert ctx[: -len(f"\n\n{raw_text}")].strip() != "", ctx
        assert ack_file.read_text(encoding="utf-8").strip() == want_sha

    # Works without FLOTILLA_CODEX_PROMPT_ACK set
    proc_no_ack = _run_codex_hook(json.dumps({"source": "resume"}), prompt_file=prompt_file)
    assert proc_no_ack.returncode == 0, proc_no_ack.stderr
    assert json.loads(proc_no_ack.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"

    # Non-resume/fork sources or missing/empty prompt file emit nothing and write no ack
    empty_file = tmp_path / "empty.md"
    empty_file.write_text("", encoding="utf-8")
    silent_cases = [
        (json.dumps({"source": "startup"}), prompt_file),
        (json.dumps({"source": "clear"}), prompt_file),
        (json.dumps({}), prompt_file),
        (json.dumps({"source": "resume"}), None),
        (json.dumps({"source": "resume"}), tmp_path / "does-not-exist.md"),
        (json.dumps({"source": "resume"}), empty_file),
    ]
    for idx, (stdin_text, pf) in enumerate(silent_cases):
        ack = tmp_path / f"silent-{idx}.ack"
        proc = _run_codex_hook(stdin_text, prompt_file=pf, ack_file=ack)
        assert proc.returncode == 0, (idx, proc.stderr)
        assert proc.stdout == "", (idx, proc.stdout)
        assert not ack.exists(), idx


def test_d9_codex_driver_fresh_start_and_unchanged_resume_omit_hook(tmp_path, monkeypatch):
    """D9: fresh Codex start saves append_sha256 without hook; resume with unchanged append_file
    also omits -c hooks.SessionStart and makes no hooks/list or config/batchWrite calls."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    prompt = tmp_path / "contract.md"
    prompt.write_text("contract v1\n", encoding="utf-8")
    cfg = replace(env.config(), append_file=prompt)

    async def exercise():
        drv = CodexDriver(lambda _: None)
        await drv.start(cfg)
        try:
            assert _codex_mapping(env, cfg.session_id).get("append_sha256") == _sha256("contract v1\n")
        finally:
            await drv.stop()

        drv2 = CodexDriver(lambda _: None)
        await drv2.start(replace(cfg, resume=True))
        await drv2.stop()

    asyncio.run(exercise())

    starts_log = codex_observations(env, "app-server-starts")
    assert len(starts_log) == 2
    for entry in starts_log:
        parsed = _parse_codex_c_args(entry["argv"])
        assert "hooks" not in parsed, entry["argv"]
        assert "FLOTILLA_CODEX_PROMPT_FILE" not in entry.get("env", {})
        assert "FLOTILLA_CODEX_PROMPT_ACK" not in entry.get("env", {})
    assert not codex_requests(env, "hooks/list")
    assert not codex_requests(env, "config/batchWrite")
    assert codex_requests(env, "thread/start")[0]["params"]["developerInstructions"] == "contract v1\n"
    assert codex_requests(env, "thread/resume")[0]["params"]["developerInstructions"] == "contract v1\n"


def test_d9_codex_driver_changed_append_arms_hook_trusts_and_advances_only_on_ack(tmp_path, monkeypatch):
    """D9: changed append_file on resume passes TOML-valid -c hooks.SessionStart, sets env vars,
    calls hooks/list + config/batchWrite before thread/resume, keeps hook armed across reload with
    no turn, advances append_sha256 and unlinks .prompt-ack on turn completion, and omits hook on
    the next unchanged reload."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    prompt = tmp_path / "contract.md"
    prompt.write_text("contract v1\n", encoding="utf-8")
    cfg = replace(env.config(), append_file=prompt)
    ack_path = env.state / "codex" / f"{cfg.session_id}.prompt-ack"
    sha_v1 = _sha256("contract v1\n")
    sha_v2 = _sha256("contract v2\n")

    async def exercise():
        # 1. Fresh start with v1
        drv = CodexDriver(lambda _: None)
        await drv.start(cfg)
        await drv.stop()
        assert _codex_mapping(env, cfg.session_id)["append_sha256"] == sha_v1

        # 2. Edit prompt to v2; Reload 1 without running a turn
        prompt.write_text("contract v2\n", encoding="utf-8")
        drv_r1 = CodexDriver(lambda _: None)
        await drv_r1.start(replace(cfg, resume=True))
        await drv_r1.stop()
        # No turn ran -> hook did not execute -> saved append_sha256 must STILL be sha_v1
        assert _codex_mapping(env, cfg.session_id)["append_sha256"] == sha_v1
        assert not ack_path.exists()

        # 3. Reload 2 (still v2) -> hook still armed, already trusted; run a turn -> ack advances sha
        events = []
        drv_r2 = CodexDriver(events.append)
        await drv_r2.start(replace(cfg, resume=True))
        try:
            await drv_r2.send("hello after reload", [])
            await eventually(lambda: any(e.get("type") == "status" and e.get("phase") == "idle" for e in events))
            await eventually(lambda: _codex_mapping(env, cfg.session_id).get("append_sha256") == sha_v2)
        finally:
            await drv_r2.stop()
        assert not ack_path.exists()

        # 4. Reload 3 (unchanged v2) -> hook must NOT be armed
        drv_r3 = CodexDriver(lambda _: None)
        await drv_r3.start(replace(cfg, resume=True))
        await drv_r3.stop()

    asyncio.run(exercise())

    starts_log = codex_observations(env, "app-server-starts")
    assert len(starts_log) == 4

    # Reload 1 and Reload 2 armed the exact SessionStart hook and env vars
    expected_cmd = f"{sys.executable} -P -m flotilla codex-session-start-hook"
    for idx in (1, 2):
        entry = starts_log[idx]
        parsed = _parse_codex_c_args(entry["argv"])
        groups = parsed["hooks"]["SessionStart"]
        assert len(groups) == 1
        assert groups[0]["matcher"] == "resume|fork"
        assert groups[0]["hooks"] == [
            {
                "type": "command",
                "command": expected_cmd,
                "additionalContextLimit": 100000,
            }
        ]
        assert entry["env"]["FLOTILLA_CODEX_PROMPT_FILE"] == str(prompt)
        assert entry["env"]["FLOTILLA_CODEX_PROMPT_ACK"] == str(ack_path)

    # Reload 3 omitted the hook
    assert "hooks" not in _parse_codex_c_args(starts_log[3]["argv"])

    # RPC sequence check: hooks/list + config/batchWrite happened before first thread/resume;
    # Reload 2 saw trusted status so did not call config/batchWrite again; Reload 3 did neither.
    all_reqs = codex_observations(env, "requests")
    methods = [r.get("method") for r in all_reqs]
    first_resume_idx = methods.index("thread/resume")
    hooks_list_reqs = codex_requests(env, "hooks/list")
    batch_write_reqs = codex_requests(env, "config/batchWrite")
    assert len(hooks_list_reqs) == 2
    assert hooks_list_reqs[0]["params"] == {"cwd": str(env.cwd)}
    assert len(batch_write_reqs) == 1
    assert methods.index("hooks/list") < methods.index("config/batchWrite") < first_resume_idx
    edits = batch_write_reqs[0]["params"]["edits"]
    assert len(edits) == 1
    assert edits[0]["keyPath"].startswith("hooks.state.") and edits[0]["keyPath"].endswith(".trusted_hash")
    assert edits[0]["mergeStrategy"] == "upsert"
    assert isinstance(edits[0]["value"], str) and len(edits[0]["value"]) > 0

    # Hook actually ran on Reload 2's first turn and printed v2 in additionalContext
    hook_runs = codex_observations(env, "hook-runs")
    assert len(hook_runs) == 1
    assert hook_runs[0]["returncode"] == 0
    hook_out = json.loads(hook_runs[0]["stdout"])
    assert "contract v2\n" in hook_out["hookSpecificOutput"]["additionalContext"]


def test_d9_codex_missing_sha_preexisting_ack_handoff_restore_and_rpc_error_fallback(
    tmp_path, monkeypatch, caplog
):
    """D9: missing saved append_sha256 arms hook; pre-existing matching .prompt-ack advances on
    next start(); handoff never arms hook or calls hooks/list; restore_snapshot omits append_sha256;
    hooks/list and config/batchWrite JSON-RPC errors log warnings without failing startup."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    prompt = tmp_path / "contract.md"
    prompt.write_text("contract v1\n", encoding="utf-8")
    cfg = replace(env.config(), append_file=prompt)
    mapping_path = env.state / "codex" / f"{cfg.session_id}.json"
    ack_path = env.state / "codex" / f"{cfg.session_id}.prompt-ack"
    sha_v1 = _sha256("contract v1\n")
    sha_v2 = _sha256("contract v2\n")

    async def exercise():
        # Fresh start
        drv = CodexDriver(lambda _: None)
        await drv.start(cfg)
        await drv.stop()

        # 1. Pre-existing session lacking append_sha256 -> resume arms hook
        raw = json.loads(mapping_path.read_text(encoding="utf-8"))
        raw.pop("append_sha256", None)
        mapping_path.write_text(json.dumps(raw), encoding="utf-8")

        drv_missing = CodexDriver(lambda _: None)
        await drv_missing.start(replace(cfg, resume=True))
        await drv_missing.stop()
        assert "hooks" in _parse_codex_c_args(codex_observations(env, "app-server-starts")[-1]["argv"])

        # 2. If .prompt-ack already holds current_sha at next start(), it advances & unlinks without arming hook
        ack_path.write_text(sha_v1 + "\n", encoding="utf-8")
        drv_acked = CodexDriver(lambda _: None)
        await drv_acked.start(replace(cfg, resume=True))
        await drv_acked.stop()
        assert _codex_mapping(env, cfg.session_id)["append_sha256"] == sha_v1
        assert not ack_path.exists()
        assert "hooks" not in _parse_codex_c_args(codex_observations(env, "app-server-starts")[-1]["argv"])

        # 3. handoff=True with changed prompt NEVER arms hook or calls hooks/list/config/batchWrite
        prompt.write_text("contract v2\n", encoding="utf-8")
        before_hooks_list = len(codex_requests(env, "hooks/list"))
        before_batch_write = len(codex_requests(env, "config/batchWrite"))
        drv_handoff = CodexDriver(lambda _: None)
        await drv_handoff.connect_app_server(replace(cfg, resume=True, handoff=True))
        await drv_handoff.stop()
        assert "hooks" not in _parse_codex_c_args(codex_observations(env, "app-server-starts")[-1]["argv"])
        assert len(codex_requests(env, "hooks/list")) == before_hooks_list
        assert len(codex_requests(env, "config/batchWrite")) == before_batch_write

        # 4. hooks/list JSON-RPC error logs warning and continues startup
        (env.out / "codex" / "fail-hooks-list").touch()
        with caplog.at_level(logging.WARNING):
            drv_err1 = CodexDriver(lambda _: None)
            await drv_err1.start(replace(cfg, resume=True))
            await drv_err1.stop()
        (env.out / "codex" / "fail-hooks-list").unlink()
        assert any("hook" in r.getMessage().lower() for r in caplog.records), [
            r.getMessage() for r in caplog.records
        ]

        # 5. config/batchWrite JSON-RPC error logs warning and continues startup
        caplog.clear()
        (env.out / "codex" / "trusted-hooks.json").unlink(missing_ok=True)
        (env.out / "codex" / "fail-config-batch-write").touch()
        with caplog.at_level(logging.WARNING):
            drv_err2 = CodexDriver(lambda _: None)
            await drv_err2.start(replace(cfg, resume=True))
            await drv_err2.stop()
        (env.out / "codex" / "fail-config-batch-write").unlink()
        assert any("hook" in r.getMessage().lower() or "trust" in r.getMessage().lower() for r in caplog.records), [
            r.getMessage() for r in caplog.records
        ]

        # 6. restore_snapshot omits append_sha256 from restored/forked mapping
        snap_dir = tmp_path / "snap"
        snap_dir.mkdir()
        codex_dir = env.state / "codex"
        # Save v1 snapshot with append_sha256 present in source mapping
        src_map = json.loads(mapping_path.read_text(encoding="utf-8"))
        src_map["append_sha256"] = sha_v2
        (snap_dir / f"{cfg.session_id}.json").write_text(json.dumps(src_map), encoding="utf-8")
        (snap_dir / f"{cfg.session_id}.jsonl").write_text("", encoding="utf-8")
        for is_fork in (False, True):
            new_sid = str(uuid.uuid4())
            CodexDriver.restore_snapshot(snap_dir, cfg.session_id, codex_dir, new_sid, fork=is_fork)
            restored = json.loads((codex_dir / f"{new_sid}.json").read_text(encoding="utf-8"))
            assert "append_sha256" not in restored, (is_fork, restored)

    asyncio.run(exercise())


# =============================================================================
# D10: Antigravity Reload Prompt Propagation via append_file change detection
# =============================================================================


def test_d10_antigravity_append_sha256_lifecycle_set_model_and_handoff(agy_bg_env):
    """D10: AntigravityDriver saves append_sha256, preserves it across set_model, omits _meta when
    unchanged, injects updated appendix with superseding notice when changed or missing saved sha,
    omits again on next unchanged resume, and never injects on handoff."""
    env, _ = agy_bg_env
    path = env.state / "prompt.md"
    path.write_text("rules v1\n", encoding="utf-8")
    cfg = env.config(append_file=path)
    sha_v1 = _sha256("rules v1\n")
    sha_v2 = _sha256("rules v2\n")

    async def exercise():
        # 1. session/new sends append and persists append_sha256; set_model preserves it
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        try:
            native = acp_sid_of(env, cfg.session_id)
            assert _agy_meta(env, cfg.session_id).get("append_sha256") == sha_v1
            await drv.set_model("gemini-2.5-pro")
            assert _agy_meta(env, cfg.session_id).get("append_sha256") == sha_v1
        finally:
            await drv.stop()

        [new_req] = acp_requests(env, native, "session/new")
        assert new_req["params"]["_meta"]["antigravity"]["systemPrompt"]["append"] == "rules v1\n"

        # 2. Resume with unchanged file -> omits _meta.antigravity.systemPrompt.append
        drv_same = AntigravityDriver(lambda _: None)
        await drv_same.start(replace(cfg, resume=True))
        await drv_same.stop()

        # 3. Edit append_file to v2 -> resume injects updated appendix and saves sha_v2
        path.write_text("rules v2\n", encoding="utf-8")
        drv_changed = AntigravityDriver(lambda _: None)
        await drv_changed.start(replace(cfg, resume=True))
        await drv_changed.stop()
        assert _agy_meta(env, cfg.session_id).get("append_sha256") == sha_v2

        # 4. Subsequent resume with unchanged v2 -> omits _meta again
        drv_after = AntigravityDriver(lambda _: None)
        await drv_after.start(replace(cfg, resume=True))
        await drv_after.stop()

        # 5. Pre-existing session missing append_sha256 -> resume injects v2 and records sha_v2
        meta_path = env.state / "antigravity" / f"{cfg.session_id}.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("append_sha256", None)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        drv_legacy = AntigravityDriver(lambda _: None)
        await drv_legacy.start(replace(cfg, resume=True))
        await drv_legacy.stop()
        assert _agy_meta(env, cfg.session_id).get("append_sha256") == sha_v2

        # 6. handoff=True with edited v3 -> NEVER sends _meta.antigravity.systemPrompt.append
        path.write_text("rules v3\n", encoding="utf-8")
        drv_handoff = AntigravityDriver(lambda _: None)
        await drv_handoff.start(replace(cfg, resume=True, handoff=True))
        await drv_handoff.stop()

        resumes = acp_requests(env, native, "session/resume")
        assert len(resumes) == 5

        def resume_append(index: int) -> str | None:
            return (
                resumes[index]["params"]
                .get("_meta", {})
                .get("antigravity", {})
                .get("systemPrompt", {})
                .get("append")
            )

        assert resume_append(0) is None
        assert resume_append(1) is not None and "rules v2\n" in resume_append(1)
        assert resume_append(1) != "rules v2\n", "changed resume should include a concise superseding notice"
        assert resume_append(2) is None
        assert resume_append(3) is not None and "rules v2\n" in resume_append(3)
        assert resume_append(4) is None

    asyncio.run(exercise())


def test_d10_antigravity_restore_snapshot_fork_vs_non_fork(agy_bg_env, tmp_path):
    """D10: non-fork restore_snapshot preserves append_sha256; fork restore_snapshot sets
    fork_append_pending=True and omits append_sha256, then session/resume sends fork preamble,
    clears fork_append_pending, and saves append_sha256."""
    env, _ = agy_bg_env
    project_dir = env.state / "antigravity"
    project_dir.mkdir(parents=True, exist_ok=True)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(exist_ok=True)

    # Create a real fake Antigravity session so acp_fake registers a1 for session/resume
    orig_prompt = env.state / "orig-prompt.md"
    orig_prompt.write_text("original rules\n", encoding="utf-8")
    s1 = str(uuid.uuid4())
    orig_cfg = env.config(session_id=s1, append_file=orig_prompt, resume=False)

    async def create_source():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(orig_cfg)
        await drv.stop()

    asyncio.run(create_source())
    a1 = acp_sid_of(env, s1)
    sha_saved = _sha256("original rules\n")
    snap_dir = tmp_path / "snap-v1"
    snap_dir.mkdir()
    (snap_dir / f"{s1}.jsonl").write_bytes((project_dir / f"{s1}.jsonl").read_bytes())
    (snap_dir / f"{s1}.json").write_text(
        json.dumps(
            {
                "session_id": s1,
                "acp_session_id": a1,
                "model": "gemini-2.5-flash",
                "append_sha256": sha_saved,
            }
        ),
        encoding="utf-8",
    )

    # Non-fork restore preserves append_sha256
    s_nonfork = str(uuid.uuid4())
    AntigravityDriver.restore_snapshot(snap_dir, s1, project_dir, s_nonfork, agy_home=agy_home, fork=False)
    nf_meta = json.loads((project_dir / f"{s_nonfork}.json").read_text(encoding="utf-8"))
    assert nf_meta.get("append_sha256") == sha_saved
    assert not nf_meta.get("fork_append_pending")

    # Fork restore sets fork_append_pending=True and omits append_sha256
    s_fork = str(uuid.uuid4())
    AntigravityDriver.restore_snapshot(snap_dir, s1, project_dir, s_fork, agy_home=agy_home, fork=True)
    fk_meta = json.loads((project_dir / f"{s_fork}.json").read_text(encoding="utf-8"))
    assert fk_meta.get("fork_append_pending") is True
    assert "append_sha256" not in fk_meta

    # Resuming the forked session sends append with fork preamble, clears fork_append_pending, saves append_sha256
    prompt = env.state / "fork-prompt.md"
    prompt.write_text("forked contract\n", encoding="utf-8")
    fork_cfg = env.config(session_id=s_fork, append_file=prompt, resume=True)

    async def resume_fork():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(fork_cfg)
        await drv.stop()

    asyncio.run(resume_fork())
    after_meta = json.loads((project_dir / f"{s_fork}.json").read_text(encoding="utf-8"))
    assert not after_meta.get("fork_append_pending")
    assert after_meta.get("append_sha256") == _sha256("forked contract\n")
    [fork_res] = acp_requests(env, fk_meta["acp_session_id"], "session/resume")
    fork_append = fork_res["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert "forked contract\n" in fork_append
    assert fork_append != "forked contract\n"


# =============================================================================
# D11: prompts/codebase-memory.md nudges & deterministic project slug injection
# =============================================================================


def test_d11_codebase_memory_prompt_file_nudges_and_slug_rule():
    """D11: prompts/codebase-memory.md has required heading, line budget, all 9 tools,
    Claude/Codex/Antigravity call hints, and deterministic slug rule."""
    text = PROMPT_CBM_PATH.read_text(encoding="utf-8")
    non_empty = [ln for ln in text.strip().splitlines() if ln.strip()]
    assert text.startswith("# Codebase memory")
    assert 4 <= len(non_empty) <= 20, f"expected 4..20 non-empty lines, got {len(non_empty)}"
    for tool in (
        "index_repository",
        "list_projects",
        "index_status",
        "search_graph",
        "trace_path",
        "get_file_outline",
        "get_code_snippet",
        "get_architecture",
        "search_code",
    ):
        assert tool in text, tool
    assert "ToolSearch" in text and "codebase-memory-mcp" in text
    assert "Codex" in text
    assert "Antigravity" in text and "call_mcp_tool" in text
    assert "/" in text and "-" in text and "slug" in text.lower()


def test_d11_project_slug_and_worktree_main_repo(tmp_path):
    """D11: project_slug matches exact documented paths; worktree_main_repo resolves linked git
    worktrees and returns None for normal repos, plain dirs, missing dirs, and malformed .git files."""
    assert (
        cbm.project_slug("/home/alice/flotilla-wt/sprint-backend-ops")
        == "home-alice-flotilla-wt-sprint-backend-ops"
    )
    assert (
        cbm.project_slug("/home/alice/rematching/faiss_indexes/")
        == "home-alice-rematching-faiss_indexes"
    )
    assert cbm.project_slug("/") == ""

    main_repo, wt_dir = _init_git_repo_and_worktree(tmp_path)
    assert cbm.worktree_main_repo(wt_dir) == main_repo.resolve()
    assert cbm.worktree_main_repo(main_repo) is None

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    assert cbm.worktree_main_repo(plain_dir) is None
    assert cbm.worktree_main_repo(tmp_path / "nonexistent") is None

    # Malformed .git files
    bad1 = tmp_path / "bad-no-gitdir"
    bad1.mkdir()
    (bad1 / ".git").write_text("not a gitdir line\n")
    assert cbm.worktree_main_repo(bad1) is None

    bad2 = tmp_path / "bad-missing-target"
    bad2.mkdir()
    (bad2 / ".git").write_text("gitdir: /nonexistent/path/worktrees/x\n")
    assert cbm.worktree_main_repo(bad2) is None

    bad3 = tmp_path / "bad-no-commondir"
    bad3.mkdir()
    fake_gd = tmp_path / "fake-gd"
    fake_gd.mkdir()
    (bad3 / ".git").write_text(f"gitdir: {fake_gd}\n")
    assert cbm.worktree_main_repo(bad3) is None

    # commondir whose parent equals cwd.resolve() -> None
    bad4 = tmp_path / "bad-self-commondir"
    bad4.mkdir()
    sub_gd = bad4 / ".git-inner"
    sub_gd.mkdir()
    (sub_gd / "commondir").write_text(str(sub_gd) + "\n")
    (bad4 / ".git").write_text(f"gitdir: {sub_gd}\n")
    assert cbm.worktree_main_repo(bad4) is None


def test_d11_prompt_appendix_contract_write_prompt_and_delegates(tmp_path, monkeypatch):
    """D11: prompt_appendix(cwd) appends exact slug/worktree bullet; contract_text & write_prompt
    & delegates pass cwd; _delegate_contract excludes the entire # Codebase memory section."""
    raw_cbm = PROMPT_CBM_PATH.read_text(encoding="utf-8")
    assert cbm.prompt_appendix(None) == raw_cbm
    assert cbm.prompt_appendix("/") == raw_cbm

    main_repo, wt_dir = _init_git_repo_and_worktree(tmp_path)
    main_slug = cbm.project_slug(main_repo)
    wt_slug = cbm.project_slug(wt_dir)

    # Normal repo: appends one bullet with project="<slug>", no main repo mention
    normal_app = cbm.prompt_appendix(main_repo)
    assert normal_app.startswith(raw_cbm.rstrip())
    extra_normal = [ln for ln in normal_app[len(raw_cbm.rstrip()) :].splitlines() if ln.strip()]
    assert len(extra_normal) == 1, extra_normal
    assert f'project="{main_slug}"' in extra_normal[0]
    assert "main repo" not in extra_normal[0]

    # Linked worktree: appends one bullet with project="<wt_slug>" and (main repo: "<main_slug>")
    wt_app = cbm.prompt_appendix(wt_dir)
    extra_wt = [ln for ln in wt_app[len(raw_cbm.rstrip()) :].splitlines() if ln.strip()]
    assert len(extra_wt) == 1, extra_wt
    assert f'project="{wt_slug}"' in extra_wt[0]
    assert f'(main repo: "{main_slug}")' in extra_wt[0]

    # graph.contract_text: cwd=None preserves byte identity; cwd=wt_dir includes slugs
    ct_none = graph.contract_text("w1", role="worker", codebase_memory=True, cwd=None)
    ct_default = graph.contract_text("w1", role="worker", codebase_memory=True)
    assert ct_none == ct_default
    assert f'project="{wt_slug}"' not in ct_none

    ct_wt = graph.contract_text("w1", role="worker", codebase_memory=True, cwd=wt_dir)
    assert f'project="{wt_slug}"' in ct_wt
    assert f'(main repo: "{main_slug}")' in ct_wt

    # runner._delegate_contract excludes entire # Codebase memory section including slug bullet
    pf = tmp_path / "w1.md"
    pf.write_text(ct_wt, encoding="utf-8")
    del_contract = runner._delegate_contract(pf)
    assert del_contract is not None
    assert "# Codebase memory" not in del_contract
    assert wt_slug not in del_contract
    assert main_slug not in del_contract

    # control.write_prompt passes cwd=session.get("dir")
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    bin_dir = tmp_path / "cbm-bin"
    cbm_bin = _install_fake_cbm(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{_path_without_cbm()}")
    srv = _make_scratch_server(tmp_path / "srv", [_session_new("w1", "id-w1", cwd=str(wt_dir), ts=T0)])
    try:
        written = control.write_prompt(srv, "w1", srv.log.board["sessions"]["w1"]).read_text(encoding="utf-8")
        assert f'project="{wt_slug}"' in written
        assert f'(main repo: "{main_slug}")' in written
    finally:
        srv.log.db.close()

    # delegate_prompt forwards cwd
    dp = cbm.delegate_prompt("Base task", str(cbm_bin), cwd=wt_dir)
    assert dp is not None and f'project="{wt_slug}"' in dp and f'(main repo: "{main_slug}")' in dp

    # ClaudeDelegateClient passes cwd=self.cwd to delegate_prompt
    fake_claude = bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\nexit 0\n")
    fake_claude.chmod(0o755)
    claude_del = ClaudeDelegateClient(
        transcript_path=tmp_path / "c-del.jsonl",
        emit=lambda _: None,
        cwd=str(wt_dir),
        add_dirs=[],
        role="worker",
        access="full",
        model=None,
        system_prompt="Base",
        serve_socket=tmp_path / "flotilla.sock",
        caller_id="caller-1",
        run_id="d1",
        codebase_memory=True,
    )
    c_append = claude_del._options().system_prompt["append"]
    assert f'project="{wt_slug}"' in c_append and f'(main repo: "{main_slug}")' in c_append

    # CodexDelegateClient passes cwd=self.cwd
    codex_env = CodexDriverEnv(tmp_path / "codex-del", monkeypatch)
    codex_cbm = _install_fake_cbm(codex_env.bin)
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(codex_cbm))
    codex_del = CodexDelegateClient(
        transcript_path=codex_env.state / "d.jsonl",
        emit=lambda _: None,
        cwd=str(wt_dir),
        add_dirs=[],
        role="worker",
        access="full",
        model=None,
        system_prompt="Base",
        serve_socket=codex_env.state / "flotilla.sock",
        caller_id="caller-1",
        run_id="d1",
        codebase_memory=True,
    )

    async def run_codex_del():
        await codex_del.start_delegate_thread()
        await codex_del.stop_run()

    asyncio.run(run_codex_del())
    dev_instr = codex_requests(codex_env, "thread/start")[-1]["params"]["developerInstructions"]
    assert f'project="{wt_slug}"' in dev_instr and f'(main repo: "{main_slug}")' in dev_instr

    # AcpDelegateClient passes cwd=self.cwd
    acp_env = DriverEnv(tmp_path / "acp-del", monkeypatch)
    acp_cbm = _install_fake_cbm(acp_env.bin)
    monkeypatch.setenv("FLOTILLA_CODEBASE_MEMORY_BIN", str(acp_cbm))
    acp_del = AcpDelegateClient(
        transcript_path=acp_env.state / "delegates" / "c1" / "d1.jsonl",
        emit=lambda _: None,
        cwd=str(wt_dir),
        add_dirs=[],
        role="worker",
        access="full",
        model=None,
        system_prompt="Base",
        on_permission=lambda _: (True, None),
        on_tool_check=lambda _: None,
        run_id="d1",
        codebase_memory=True,
    )
    (acp_env.state / "delegates" / "c1").mkdir(parents=True, exist_ok=True)

    async def run_acp_del():
        acp_sid, _ = await acp_del.start_session("hi")
        await acp_del.stop_run()
        return acp_sid

    del_acp_sid = asyncio.run(run_acp_del())
    [del_new] = acp_requests(acp_env, del_acp_sid, "session/new")
    acp_append = del_new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert f'project="{wt_slug}"' in acp_append and f'(main repo: "{main_slug}")' in acp_append


@needs_screen
def test_d11_server_new_writes_prompt_with_folder_slug(sdk, tmp_path):
    """D11: Server.new(...) passes cwd=str(folder) so the session prompt file contains the folder's
    deterministic project slug when codebase-memory-mcp is active."""
    cbm_bin = _install_fake_cbm(sdk.bin)
    main_repo, wt_dir = _init_git_repo_and_worktree(tmp_path)
    start(sdk, FLOTILLA_CODEBASE_MEMORY_BIN=str(cbm_bin))
    name, _ = sdk_new(sdk, "--dir", str(wt_dir), name="w-slug")
    written = (sdk.state / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    assert f'project="{cbm.project_slug(wt_dir)}"' in written
    assert f'(main repo: "{cbm.project_slug(main_repo)}")' in written


# =============================================================================
# D12 (Properties): Project slug normalization & Append change detection
# =============================================================================


@given(
    segments=st.lists(
        st.text(
            alphabet=st.characters(
                whitelist_categories=("Lu", "Ll", "Nd"),
                whitelist_characters="_-.",
            ),
            min_size=1,
            max_size=12,
        ).filter(lambda s: s not in (".", "..")),
        min_size=1,
        max_size=6,
    )
)
def test_d12_project_slug_normalization_property(segments):
    """D12 (property): project_slug never contains '/', matches Path.resolve().lstrip('/').replace('/', '-'),
    and is invariant to trailing slashes and './' segments."""
    raw = "/" + "/".join(segments)
    with_trailing = raw + "///"
    with_dots = "/" + "/./".join(segments) + "/."
    expected = str(Path(raw).resolve()).lstrip("/").replace("/", "-")

    got = cbm.project_slug(raw)
    assert "/" not in got
    assert got == expected
    assert cbm.project_slug(with_trailing) == got
    assert cbm.project_slug(with_dots) == got


@given(
    prompts=st.lists(
        st.text(
            alphabet=st.characters(min_codepoint=32, max_codepoint=126),
            min_size=1,
            max_size=80,
        ),
        min_size=2,
        max_size=5,
    )
)
def test_d12_append_change_detection_property(prompts):
    """D12 (property): over arbitrary prompt sequences across start + reloads, change detection
    triggers re-injection on resume iff sha256(p_i) != last_applied_sha256."""
    with tempfile.TemporaryDirectory(prefix="append-prop-") as tmp:
        root = Path(tmp)
        saved_path = os.environ.get("PATH")
        saved_home = os.environ.get("HOME")
        saved_agy_home = os.environ.get("FLOTILLA_AGY_HOME")
        try:
            env = DriverEnv(root)
            os.environ["PATH"] = f"{env.bin}:/usr/bin:/bin"
            os.environ["HOME"] = str(env.home)
            agy_home = root / "agy_home"
            agy_home.mkdir()
            os.environ["FLOTILLA_AGY_HOME"] = str(agy_home)

            prompt_file = env.state / "prompt.md"
            prompt_file.write_text(prompts[0], encoding="utf-8")
            cfg = env.config(append_file=prompt_file)

            async def exercise():
                drv = AntigravityDriver(lambda _: None)
                await drv.start(cfg)
                try:
                    native = acp_sid_of(env, cfg.session_id)
                    last_sha = _sha256(prompts[0])
                    for idx, text in enumerate(prompts[1:]):
                        prompt_file.write_text(text, encoding="utf-8")
                        await drv.resume(cfg.session_id)
                        req = acp_requests(env, native, "session/resume")[idx]
                        sent_append = (
                            req["params"]
                            .get("_meta", {})
                            .get("antigravity", {})
                            .get("systemPrompt", {})
                            .get("append")
                        )
                        cur_sha = _sha256(text)
                        if cur_sha != last_sha:
                            assert sent_append is not None and text in sent_append, (idx, text, sent_append)
                            last_sha = cur_sha
                        else:
                            assert sent_append is None, (idx, text, sent_append)
                finally:
                    await drv.stop()

            asyncio.run(exercise())
        finally:
            if saved_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = saved_path
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home
            if saved_agy_home is None:
                os.environ.pop("FLOTILLA_AGY_HOME", None)
            else:
                os.environ["FLOTILLA_AGY_HOME"] = saved_agy_home
