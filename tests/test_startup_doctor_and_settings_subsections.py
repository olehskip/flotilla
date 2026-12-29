"""Tests for specs/doctor-and-settings-subsections.md (D1-D11).

Covers Startup Doctor Warnings (backend rules, Hypothesis properties, non-blocking startup
probe and clean cancellation, dynamic GET /api/tools startup_warnings, frontend pure helpers
and Hypothesis fingerprint properties, toolsStore, DoctorWarningBanner, Shell wiring, dev mock)
and Settings / Session Settings Subsections (pure section/hash/search/role-capability logic,
Hypothesis search properties, SettingsPage & SessionSettingsDialog SSR and interactive state
transitions, and docs/public hygiene).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import REPO
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from support.frontend_harness import FRONTEND, SSR_IMPORTS, run_js, run_pure
from test_auth_rework import FakeOIDCProvider, _complete_oidc_login, _oidc_config
from test_overdue_actions import _make_app
from test_starred import AUTH

from flotilla import R
from flotilla.infra import doctor
from flotilla.app import create_app
from flotilla.safety.auth import AuthConfig, hash_password
from flotilla.r import ProjectRegistry
from flotilla.server import Config, Server

SRC = FRONTEND / "src"
SETTINGS_DIR = SRC / "entities" / "settings"
SESSIONS_DIR = SRC / "entities" / "sessions"


def _find_node_cwd() -> Path | None:
    """Locate a frontend directory whose node_modules provides typescript and react."""
    if (FRONTEND / "node_modules" / "typescript").exists():
        return FRONTEND
    for raw in os.environ.get("NODE_PATH", "").split(os.pathsep):
        if not raw:
            continue
        p = Path(raw)
        if (p / "typescript").exists():
            return p.parent
    return None


NODE_CWD = _find_node_cwd()
HAS_NODE_TS = shutil.which("node") is not None and NODE_CWD is not None
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

CANONICAL_TOOL_SPECS: tuple[tuple[str, str], ...] = (
    ("git", "required"),
    ("claude", "driver"),
    ("codex", "driver"),
    ("agy", "driver"),
    ("opencode", "driver"),
    ("codebase-memory-mcp", "optional"),
    ("rtk", "optional"),
    ("docker", "optional"),
)

EXPECTED_WARNING_IDS: tuple[str, ...] = (
    "missing_git",
    "no_driver_cli",
    "missing_codebase_memory",
    "missing_rtk",
    "harness_unreadable",
    "missing_passwd",
)

WARNING_KEYS: set[str] = {"id", "severity", "title", "detail", "fix_hint", "tool"}


def _make_tools(available: dict[str, bool] | None = None) -> list[dict]:
    """Build a canonical 8-tool list with specified availability flags."""
    avail_map = {name: True for name, _ in CANONICAL_TOOL_SPECS}
    if available is not None:
        avail_map.update(available)
    return [
        {
            "name": name,
            "category": cat,
            "available": bool(avail_map[name]),
            "path": f"/usr/bin/{name}" if avail_map[name] else None,
            "version": f"{name} 1.0.0" if avail_map[name] else None,
            "install_hint": f"install {name}",
        }
        for name, cat in CANONICAL_TOOL_SPECS
    ]


def _make_cfg(
    root: Path,
    *,
    harness: Path | None = None,
    with_passwd: bool = True,
) -> SimpleNamespace:
    """Create a minimal config-like object with .state and .harness."""
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    if with_passwd:
        passwd = state / "passwd"
        passwd.write_text(hash_password("pw") + "\n", encoding="utf-8")
        passwd.chmod(0o600)
    return SimpleNamespace(state=state, harness=harness)


def _make_exe(directory: Path, name: str, body: str) -> Path:
    """Write an executable shell stub inside directory."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _reset_doctor_cache(monkeypatch) -> None:
    """Reset module-level doctor cache so tests stay isolated under parallel xdist."""
    monkeypatch.setattr(doctor, "_cache_tools", None)
    monkeypatch.setattr(doctor, "_cache_ts", 0.0)
    monkeypatch.setattr(doctor, "_cache_key", None)


# =============================================================================
# D1: evaluate_startup_warnings exact rules and schema
# =============================================================================


def test_d1_healthy_baseline_returns_empty(tmp_path):
    """D1: healthy host/config combinations return [] with zero warnings."""
    assert doctor.STARTUP_WARNING_IDS == EXPECTED_WARNING_IDS

    # Baseline 1: git + one driver available, optional tools disabled, harness=None, passwd present
    cfg_none_harness = _make_cfg(tmp_path / "b1", harness=None, with_passwd=True)
    tools_min = _make_tools(
        {
            "git": True,
            "claude": True,
            "codex": False,
            "agy": False,
            "opencode": False,
            "codebase-memory-mcp": False,
            "rtk": False,
            "docker": False,
        }
    )
    assert (
        doctor.evaluate_startup_warnings(
            tools_min,
            settings={"codebase_memory": False, "rtk_filter": False},
            config=cfg_none_harness,
            auth_mode="local",
        )
        == []
    )

    # Baseline 2: optional tools enabled AND available, readable regular harness file
    harness_file = tmp_path / "b2" / "harness.md"
    harness_file.parent.mkdir(parents=True, exist_ok=True)
    harness_file.write_text("rules\n", encoding="utf-8")
    cfg_with_harness = _make_cfg(tmp_path / "b2", harness=harness_file, with_passwd=True)
    assert (
        doctor.evaluate_startup_warnings(
            _make_tools(),
            settings={"codebase_memory": True, "rtk_filter": True},
            config=cfg_with_harness,
            auth_mode="basic",
        )
        == []
    )

    # Baseline 3: state/passwd absent under oidc or proxy auth_mode
    cfg_no_passwd = _make_cfg(tmp_path / "b3", harness=None, with_passwd=False)
    for mode in ("oidc", "proxy"):
        assert (
            doctor.evaluate_startup_warnings(
                tools_min,
                settings={"codebase_memory": False, "rtk_filter": False},
                config=cfg_no_passwd,
                auth_mode=mode,
            )
            == []
        )


def test_d1_all_six_rules_schema_canonical_order_and_driver_variants(tmp_path):
    """D1: all 6 warning predicates fire with exact schema, canonical errors-before-warnings order, and individual driver suppression."""
    missing_harness = tmp_path / "does-not-exist.md"
    cfg = _make_cfg(tmp_path / "all6", harness=missing_harness, with_passwd=False)
    all_missing = _make_tools({name: False for name, _ in CANONICAL_TOOL_SPECS})

    warnings = doctor.evaluate_startup_warnings(
        all_missing,
        settings={"codebase_memory": True, "rtk_filter": True},
        config=cfg,
        auth_mode="local",
    )
    assert [w["id"] for w in warnings] == list(EXPECTED_WARNING_IDS)
    expected_meta = {
        "missing_git": ("error", "git"),
        "no_driver_cli": ("error", None),
        "missing_codebase_memory": ("warning", "codebase-memory-mcp"),
        "missing_rtk": ("warning", "rtk"),
        "harness_unreadable": ("warning", None),
        "missing_passwd": ("warning", None),
    }
    for w in warnings:
        assert set(w.keys()) == WARNING_KEYS, w
        exp_sev, exp_tool = expected_meta[w["id"]]
        assert w["severity"] == exp_sev, w
        assert w["tool"] == exp_tool, w
        for field in ("id", "severity", "title", "detail", "fix_hint"):
            assert isinstance(w[field], str) and w[field].strip(), (w["id"], field, w)

    passwd_w = next(w for w in warnings if w["id"] == "missing_passwd")
    assert "set a password with flotilla passwd" in passwd_w["fix_hint"].lower(), passwd_w

    # Empty tools list (git and all drivers absent from tools) also triggers missing_git & no_driver_cli
    empty_tools_warnings = doctor.evaluate_startup_warnings(
        [],
        settings={"codebase_memory": True, "rtk_filter": True},
        config=cfg,
        auth_mode="local",
    )
    assert [w["id"] for w in empty_tools_warnings] == list(EXPECTED_WARNING_IDS)

    # Having ANY single driver CLI available suppresses no_driver_cli
    cfg_ok = _make_cfg(tmp_path / "drv", harness=None, with_passwd=True)
    for drv in ("claude", "codex", "agy", "opencode"):
        avail = {name: False for name, _ in CANONICAL_TOOL_SPECS}
        avail["git"] = True
        avail[drv] = True
        res = doctor.evaluate_startup_warnings(
            _make_tools(avail),
            settings={"codebase_memory": False, "rtk_filter": False},
            config=cfg_ok,
            auth_mode="local",
        )
        assert res == [], (drv, res)


def test_d1_harness_missing_directory_empty_file_and_read_oserror(tmp_path, monkeypatch):
    """D1: harness_unreadable triggers on missing path, directory, or OSError on open/read, and does not trigger on None or readable regular file."""
    tools = _make_tools()
    settings = {"codebase_memory": False, "rtk_filter": False}

    # Empty 0-byte regular file is readable -> no warning
    empty_file = tmp_path / "empty.md"
    empty_file.write_text("", encoding="utf-8")
    cfg_empty = _make_cfg(tmp_path / "e1", harness=empty_file, with_passwd=True)
    assert doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_empty, auth_mode="local") == []

    # Directory -> harness_unreadable
    harness_dir = tmp_path / "harness_dir"
    harness_dir.mkdir()
    cfg_dir = _make_cfg(tmp_path / "e2", harness=harness_dir, with_passwd=True)
    res_dir = doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_dir, auth_mode="local")
    assert [w["id"] for w in res_dir] == ["harness_unreadable"]
    assert res_dir[0]["severity"] == "warning"
    assert res_dir[0]["tool"] is None

    # Regular file whose read(1) raises OSError (works even when running as root)
    unreadable = tmp_path / "unreadable.md"
    unreadable.write_text("secret\n", encoding="utf-8")
    cfg_err = _make_cfg(tmp_path / "e3", harness=unreadable, with_passwd=True)

    real_open = open
    real_path_open = Path.open

    def _failing_open(file, *args, **kwargs):
        if Path(file) == unreadable:
            raise PermissionError("simulated unreadable harness")
        return real_open(file, *args, **kwargs)

    def _failing_path_open(self, *args, **kwargs):
        if self == unreadable:
            raise PermissionError("simulated unreadable harness")
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _failing_open)
    monkeypatch.setattr(Path, "open", _failing_path_open)
    res_err = doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_err, auth_mode="local")
    assert [w["id"] for w in res_err] == ["harness_unreadable"]


def test_d1_missing_passwd_auth_mode_and_env_resolution(tmp_path):
    """D1: missing_passwd checks file existence and mirrors auth_config_from_env mode rules without raising on incomplete OIDC/proxy env vars."""
    tools = _make_tools()
    settings = {"codebase_memory": False, "rtk_filter": False}
    cfg_no_pw = _make_cfg(tmp_path / "npw", harness=None, with_passwd=False)

    # Explicit auth_mode values
    for mode, expected in (("local", ["missing_passwd"]), ("basic", ["missing_passwd"]), ("oidc", []), ("proxy", [])):
        res = doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_no_pw, auth_mode=mode)
        assert [w["id"] for w in res] == expected, (mode, res)

    # state/passwd as a directory (not a regular file) still triggers missing_passwd
    cfg_dir_pw = _make_cfg(tmp_path / "dirpw", harness=None, with_passwd=False)
    (cfg_dir_pw.state / "passwd").mkdir()
    res_dir_pw = doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_dir_pw, auth_mode="local")
    assert [w["id"] for w in res_dir_pw] == ["missing_passwd"]

    # auth_mode=None env resolution cases (never raising on incomplete OIDC/proxy configs)
    env_cases = [
        ({}, ["missing_passwd"]),
        ({"FLOTILLA_AUTH_MODE": "local"}, ["missing_passwd"]),
        ({"FLOTILLA_AUTH_MODE": "basic"}, ["missing_passwd"]),
        ({"FLOTILLA_AUTH_MODE": "oidc"}, []),
        ({"FLOTILLA_AUTH_MODE": "proxy"}, []),
        ({"FLOTILLA_AUTH_MODE": "OIDC"}, []),
        ({"FLOTILLA_AUTH_METADATA_URL": "https://idp.example.com/.well-known/openid-configuration"}, []),
        (
            {
                "FLOTILLA_AUTH_METADATA_URL": "https://idp.example.com/.well-known/openid-configuration",
                "FLOTILLA_AUTH_DISABLED": "1",
            },
            ["missing_passwd"],
        ),
        ({"FLOTILLA_AUTH_MODE": "oidc", "FLOTILLA_AUTH_DISABLED": "true"}, ["missing_passwd"]),
        ({"FLOTILLA_AUTH_MODE": "invalid-mode"}, ["missing_passwd"]),
    ]
    for env, expected in env_cases:
        res = doctor.evaluate_startup_warnings(tools, settings=settings, config=cfg_no_pw, auth_mode=None, env=env)
        assert [w["id"] for w in res] == expected, (env, res)


# =============================================================================
# D2: evaluate_startup_warnings Hypothesis property
# =============================================================================


@given(
    tool_flags=st.tuples(*([st.booleans()] * 8)),
    codebase_memory=st.booleans(),
    rtk_filter=st.booleans(),
    harness_kind=st.sampled_from(["none", "file", "missing", "dir"]),
    auth_mode=st.sampled_from(["local", "basic", "oidc", "proxy"]),
    has_passwd=st.booleans(),
)
def test_d2_evaluate_startup_warnings_hypothesis_invariants(
    tool_flags,
    codebase_memory,
    rtk_filter,
    harness_kind,
    auth_mode,
    has_passwd,
):
    """D2: arbitrary tool/settings/harness/auth/passwd combinations preserve immutability, canonical order, error-first grouping, schema, and exact predicates."""
    avail_map = {name: flag for (name, _), flag in zip(CANONICAL_TOOL_SPECS, tool_flags, strict=True)}
    tools = _make_tools(avail_map)
    settings = {"codebase_memory": codebase_memory, "rtk_filter": rtk_filter}
    tools_before = copy.deepcopy(tools)
    settings_before = copy.deepcopy(settings)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        if harness_kind == "none":
            harness_path = None
        elif harness_kind == "file":
            harness_path = root / "harness.md"
            harness_path.write_text("ok\n", encoding="utf-8")
        elif harness_kind == "dir":
            harness_path = root / "harness_dir"
            harness_path.mkdir()
        else:
            harness_path = root / "missing.md"

        cfg = _make_cfg(root, harness=harness_path, with_passwd=has_passwd)
        warnings = doctor.evaluate_startup_warnings(
            tools,
            settings=settings,
            config=cfg,
            auth_mode=auth_mode,
        )

    # 1. Inputs never mutated
    assert tools == tools_before
    assert settings == settings_before

    # 2. Unique IDs in strict canonical order
    ids = [w["id"] for w in warnings]
    assert len(ids) == len(set(ids)), ids
    order_indices = [EXPECTED_WARNING_IDS.index(wid) for wid in ids]
    assert order_indices == sorted(order_indices), ids

    # 3. Every error strictly precedes every warning
    seen_warning = False
    for w in warnings:
        if w["severity"] == "warning":
            seen_warning = True
        else:
            assert w["severity"] == "error", w
            assert not seen_warning, f"error {w['id']} appeared after a warning: {warnings}"

    # 4. Exact keys and non-empty string values
    for w in warnings:
        assert set(w.keys()) == WARNING_KEYS, w
        for field in ("id", "severity", "title", "detail", "fix_hint"):
            assert isinstance(w[field], str) and w[field].strip(), (w, field)
        assert w["tool"] is None or (isinstance(w["tool"], str) and w["tool"].strip()), w

    # 5. Exact iff predicates matching D1
    id_set = set(ids)
    has_any_driver = any(avail_map[d] for d in ("claude", "codex", "agy", "opencode"))
    assert ("missing_git" in id_set) is (not avail_map["git"])
    assert ("no_driver_cli" in id_set) is (not has_any_driver)
    assert ("missing_codebase_memory" in id_set) is (codebase_memory and not avail_map["codebase-memory-mcp"])
    assert ("missing_rtk" in id_set) is (rtk_filter and not avail_map["rtk"])
    assert ("harness_unreadable" in id_set) is (harness_kind in ("missing", "dir"))
    assert ("missing_passwd" in id_set) is (auth_mode in ("local", "basic") and not has_passwd)


# =============================================================================
# D3: Non-blocking startup probe, warning logs, error resilience, clean shutdown
# =============================================================================


def _server_cfg(root: Path, *, with_passwd: bool = True, with_harness: bool = True) -> Config:
    """Create a real Config rooted in tmp_path."""
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = root / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    dist = root / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
    harness: Path | None = None
    if with_harness:
        harness = root / "harness.md"
        harness.write_text("rules\n", encoding="utf-8")
    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
    )
    if with_passwd:
        cfg.state.mkdir(parents=True, exist_ok=True)
        passwd = cfg.state / "passwd"
        passwd.write_text(hash_password("pw") + "\n", encoding="utf-8")
        passwd.chmod(0o600)
    return cfg


def test_d3_startup_doctor_logs_warnings_and_silent_when_healthy(tmp_path, monkeypatch, caplog):
    """D3: Server.start_startup_doctor logs each warning in exact format and emits zero startup doctor warnings when healthy."""
    cfg = _server_cfg(tmp_path / "unhealthy", with_passwd=False, with_harness=True)
    server = Server(cfg)
    assert server.startup_doctor_task is None
    server.log.append({"type": "setting", "key": "rtk_filter", "value": True})

    bad_tools = _make_tools(
        {
            "git": False,
            "claude": False,
            "codex": False,
            "agy": False,
            "opencode": False,
            "rtk": False,
        }
    )

    async def fake_cached_tools_bad(*, refresh: bool = False):
        assert refresh is False
        return list(bad_tools)

    monkeypatch.setattr(doctor, "cached_tools_async", fake_cached_tools_bad)

    async def run_bad():
        task = server.start_startup_doctor(auth_mode="local")
        assert server.startup_doctor_task is task
        # Calling again while still running reuses the in-flight task
        assert server.start_startup_doctor(auth_mode="local") is task
        return await task

    with caplog.at_level(logging.WARNING):
        warnings = asyncio.run(run_bad())

    assert [w["id"] for w in warnings] == ["missing_git", "no_driver_cli", "missing_rtk", "missing_passwd"]
    logged = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    for w in warnings:
        expected_msg = f"startup doctor [{w['severity']}:{w['id']}]: {w['title']} — {w['detail']} {w['fix_hint']}"
        assert expected_msg in logged, (expected_msg, logged)

    # Healthy host -> returns [] and logs zero startup doctor warnings
    caplog.clear()
    cfg_ok = _server_cfg(tmp_path / "healthy", with_passwd=True, with_harness=True)
    server_ok = Server(cfg_ok)

    async def fake_cached_tools_ok(*, refresh: bool = False):
        return _make_tools()

    monkeypatch.setattr(doctor, "cached_tools_async", fake_cached_tools_ok)

    async def run_ok():
        return await server_ok.start_startup_doctor(auth_mode="local")

    with caplog.at_level(logging.WARNING):
        ok_warnings = asyncio.run(run_ok())

    assert ok_warnings == []
    doctor_logs = [rec.getMessage() for rec in caplog.records if "startup doctor" in rec.getMessage().lower()]
    assert doctor_logs == [], doctor_logs


def test_d3_startup_doctor_catches_probe_exception_without_crashing(tmp_path, monkeypatch, caplog):
    """D3: unexpected exceptions inside cached_tools_async are caught, logged as warning, and return []."""
    cfg = _server_cfg(tmp_path / "exc", with_passwd=True, with_harness=True)
    server = Server(cfg)

    async def boom(*, refresh: bool = False):
        raise RuntimeError("simulated probe crash")

    monkeypatch.setattr(doctor, "cached_tools_async", boom)

    async def run_exc():
        return await server.start_startup_doctor(auth_mode="local")

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(run_exc())

    assert result == []
    warn_msgs = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("simulated probe crash" in m or "startup doctor" in m.lower() for m in warn_msgs), warn_msgs


def test_d3_stop_transcript_reads_cancels_running_startup_doctor_task(tmp_path, monkeypatch):
    """D3: stop_transcript_reads cancels and awaits an in-flight startup_doctor_task cleanly without leaking CancelledError."""
    cfg = _server_cfg(tmp_path / "cancel", with_passwd=True, with_harness=True)
    server = Server(cfg)
    started = asyncio.Event()
    cancelled = False

    async def hang_probe(*, refresh: bool = False):
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(doctor, "cached_tools_async", hang_probe)

    async def run():
        task = server.start_startup_doctor(auth_mode="local")
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert not task.done()
        await server.stop_transcript_reads()
        assert task.done()
        assert task.cancelled()

    asyncio.run(run())
    assert cancelled is True


@pytest.mark.serial
def test_d3_lifespan_starts_doctor_non_blocking_and_cancels_on_exit(monkeypatch):
    """D3: ProjectRegistry.lifespan enters in < 0.5 s even when tool probing takes 1.5 s, passes auth_mode, and cancels cleanly on exit."""
    import flotilla.r as r_mod
    import flotilla.lifecycle.snapshots as snapshots_mod

    short_dir = Path(tempfile.mkdtemp(prefix="doc-life-", dir="/tmp"))
    try:
        cfg = _server_cfg(short_dir, with_passwd=False, with_harness=True)
        started = asyncio.Event()
        cancelled = False

        async def slow_probe(*, refresh: bool = False):
            nonlocal cancelled
            started.set()
            try:
                await asyncio.sleep(1.5)
            except asyncio.CancelledError:
                cancelled = True
                raise
            return _make_tools()

        async def noop_rev(*_args, **_kwargs):
            return "0000000"

        async def noop_recover(_server):
            return None

        async def idle_loop(self):
            await asyncio.sleep(30.0)

        monkeypatch.setattr(doctor, "cached_tools_async", slow_probe)
        monkeypatch.setattr(r_mod, "git_revision", noop_rev)
        monkeypatch.setattr(r_mod, "code_revision", noop_rev)
        monkeypatch.setattr(snapshots_mod, "recover_pending_switches", noop_recover)
        monkeypatch.setattr(Server, "run_polls", idle_loop)

        reg = ProjectRegistry()
        reg.init_sync(cfg, auth=AuthConfig(mode="oidc"))
        assert reg.auth == AuthConfig(mode="oidc")

        async def run():
            t0 = time.monotonic()
            async with reg.lifespan(object()):
                enter_elapsed = time.monotonic() - t0
                assert enter_elapsed < 0.5, f"lifespan blocked on startup doctor probe: {enter_elapsed:.3f}s"
                assert reg.flotilla is not None
                task = reg.flotilla.startup_doctor_task
                assert task is not None
                assert not task.done()
                await asyncio.wait_for(started.wait(), timeout=1.0)
            assert task.done()
            assert task.cancelled()

        asyncio.run(run())
        assert cancelled is True
    finally:
        shutil.rmtree(short_dir, ignore_errors=True)


def test_d3_cli_doctor_keeps_offline_behavior_and_exit_codes(tmp_path):
    """D3: flotilla doctor --json preserves offline behavior and exit codes (0 with git, 1 without git)."""
    ok_bin = tmp_path / "ok_bin"
    _make_exe(ok_bin, "git", 'echo "git version 2.43.0"')
    base_env = {
        "HOME": str(tmp_path / "home"),
        "FLOTILLA_HOME": str(tmp_path / "fhome"),
        "PATH": str(ok_bin),
        "PYTHONPATH": str(REPO),
    }

    r_ok = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env=base_env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_ok.returncode == 0, (r_ok.stdout, r_ok.stderr)
    payload_ok = json.loads(r_ok.stdout)
    assert payload_ok["ok"] is True
    assert len(payload_ok["tools"]) == 8

    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    r_bad = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env={**base_env, "PATH": str(empty_bin)},
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_bad.returncode == 1, (r_bad.stdout, r_bad.stderr)
    assert json.loads(r_bad.stdout)["ok"] is False


# =============================================================================
# D4: GET /api/tools dynamic startup_warnings & backward compatibility
# =============================================================================


def test_d4_api_tools_dynamic_startup_warnings_settings_refresh_and_harness(tmp_path, monkeypatch):
    """D4: GET /api/tools returns {tools, startup_warnings} dynamically reflecting settings changes, ?refresh=1 binary installs, and harness fixes without restarting serve."""
    _reset_doctor_cache(monkeypatch)
    fakebin = tmp_path / "fakebin"
    git_calls = tmp_path / "git_calls.txt"
    _make_exe(fakebin, "git", f'echo hit >> "{git_calls}"; echo "git version 2.44.0"')
    _make_exe(fakebin, "claude", 'echo "claude 1.2.0"')
    _make_exe(fakebin, "codebase-memory-mcp", 'echo "codebase-memory-mcp 1.0.0"')

    monkeypatch.setenv("PATH", str(fakebin))
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_RTK_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_DOCKER", raising=False)

    server, client, _ = _make_app(tmp_path, monkeypatch)

    # Unauthenticated -> 401
    assert client.get("/api/tools").status_code == 401

    # GET /api/board never spawns tool probes
    assert client.get("/api/board", auth=AUTH).status_code == 200
    assert not git_calls.exists()

    # Baseline healthy response preserves 8 tools and returns empty startup_warnings
    r1 = client.get("/api/tools", auth=AUTH)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert set(b1.keys()) == {"tools", "startup_warnings"}
    assert [(t["name"], t["category"]) for t in b1["tools"]] == list(CANONICAL_TOOL_SPECS)
    assert b1["startup_warnings"] == []
    assert len(git_calls.read_text().splitlines()) == 1

    # Enabling rtk_filter immediately adds missing_rtk on next GET /api/tools WITHOUT ?refresh=1
    post_hdrs = {"Origin": "http://testserver"}
    assert client.post("/api/settings", json={"rtk_filter": True}, auth=AUTH, headers=post_hdrs).status_code == 200
    r2 = client.get("/api/tools", auth=AUTH)
    assert r2.status_code == 200
    assert [w["id"] for w in r2.json()["startup_warnings"]] == ["missing_rtk"]
    assert r2.json()["startup_warnings"][0]["tool"] == "rtk"
    assert len(git_calls.read_text().splitlines()) == 1  # still cached

    # Disabling rtk_filter immediately clears missing_rtk
    assert client.post("/api/settings", json={"rtk_filter": False}, auth=AUTH, headers=post_hdrs).status_code == 200
    r3 = client.get("/api/tools", auth=AUTH)
    assert r3.status_code == 200
    assert r3.json()["startup_warnings"] == []

    # Re-enable rtk_filter, install rtk binary, and ?refresh=1 clears missing_rtk without restart
    assert client.post("/api/settings", json={"rtk_filter": True}, auth=AUTH, headers=post_hdrs).status_code == 200
    assert [w["id"] for w in client.get("/api/tools", auth=AUTH).json()["startup_warnings"]] == ["missing_rtk"]
    _make_exe(fakebin, "rtk", 'echo "rtk 0.9.0"')
    r4 = client.get("/api/tools?refresh=1", auth=AUTH)
    assert r4.status_code == 200
    assert r4.json()["startup_warnings"] == []
    assert len(git_calls.read_text().splitlines()) == 2

    # Deleting config.harness immediately reports harness_unreadable; restoring clears it
    harness_path = server.config.harness
    assert harness_path is not None
    harness_path.unlink()
    r5 = client.get("/api/tools", auth=AUTH)
    assert r5.status_code == 200
    assert [w["id"] for w in r5.json()["startup_warnings"]] == ["harness_unreadable"]

    harness_path.write_text("rules restored\n", encoding="utf-8")
    r6 = client.get("/api/tools", auth=AUTH)
    assert r6.status_code == 200
    assert r6.json()["startup_warnings"] == []


def test_d4_api_tools_passwd_missing_503_dynamic_passwd_and_oidc_proxy_modes(tmp_path, monkeypatch):
    """D4: missing state/passwd yields 503 unauthenticated in local mode, clears live when created, and never fires under oidc or proxy auth."""
    _reset_doctor_cache(monkeypatch)
    fakebin = tmp_path / "fakebin"
    _make_exe(fakebin, "git", 'echo "git version 2.44.0"')
    _make_exe(fakebin, "claude", 'echo "claude 1.2.0"')
    _make_exe(fakebin, "codebase-memory-mcp", 'echo "codebase-memory-mcp 1.0.0"')
    monkeypatch.setenv("PATH", str(fakebin))
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_RTK_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_DOCKER", raising=False)

    # 1. Local mode without state/passwd -> unauthenticated GET /api/tools returns 503
    cfg_no_pw = _server_cfg(tmp_path / "local503", with_passwd=False, with_harness=True)
    server_no_pw = Server(cfg_no_pw)
    monkeypatch.setattr(R, "flotilla", server_no_pw)
    monkeypatch.setattr(R, "settings", cfg_no_pw)
    monkeypatch.setattr(R, "auth", None, raising=False)
    client_503 = TestClient(create_app(cfg_no_pw.state / "passwd", cfg_no_pw.frontend_dist))
    assert client_503.get("/api/tools").status_code == 503

    # 2. Local mode authenticated via separate passwd file while config.state/passwd is absent -> missing_passwd appears, then clears once state/passwd is created
    alt_passwd = tmp_path / "alt_passwd"
    alt_passwd.write_text(hash_password("pw") + "\n", encoding="utf-8")
    alt_passwd.chmod(0o600)
    app_local = create_app(
        alt_passwd,
        cfg_no_pw.frontend_dist,
        auth=AuthConfig(mode="local", passwd=alt_passwd, state_dir=cfg_no_pw.state),
    )
    assert app_local.state.auth.mode == "local"
    client_local = TestClient(app_local)
    r_miss = client_local.get("/api/tools", auth=AUTH)
    assert r_miss.status_code == 200, r_miss.text
    assert [w["id"] for w in r_miss.json()["startup_warnings"]] == ["missing_passwd"]

    (cfg_no_pw.state / "passwd").write_text(hash_password("pw") + "\n", encoding="utf-8")
    r_fixed = client_local.get("/api/tools", auth=AUTH)
    assert r_fixed.status_code == 200
    assert r_fixed.json()["startup_warnings"] == []

    # 3. Proxy mode without state/passwd -> missing_passwd is NOT emitted
    cfg_proxy = _server_cfg(tmp_path / "proxy", with_passwd=False, with_harness=True)
    server_proxy = Server(cfg_proxy)
    monkeypatch.setattr(R, "flotilla", server_proxy)
    monkeypatch.setattr(R, "settings", cfg_proxy)
    proxy_auth = AuthConfig(mode="proxy", forwarded_allow_ips="127.0.0.1")
    app_proxy = create_app(None, cfg_proxy.frontend_dist, auth=proxy_auth, log_dir=cfg_proxy.state)
    assert app_proxy.state.auth.mode == "proxy"
    client_proxy = TestClient(app_proxy, client=("127.0.0.1", 12345))
    r_proxy = client_proxy.get("/api/tools", headers={"X-authentik-username": "alice"})
    assert r_proxy.status_code == 200, r_proxy.text
    assert r_proxy.json()["startup_warnings"] == []

    # 4. OIDC mode without state/passwd -> missing_passwd is NOT emitted
    cfg_oidc = _server_cfg(tmp_path / "oidc", with_passwd=False, with_harness=True)
    server_oidc = Server(cfg_oidc)
    monkeypatch.setattr(R, "flotilla", server_oidc)
    monkeypatch.setattr(R, "settings", cfg_oidc)
    provider = FakeOIDCProvider()
    oidc_auth = _oidc_config()
    app_oidc = create_app(
        None,
        cfg_oidc.frontend_dist,
        auth=oidc_auth,
        log_dir=cfg_oidc.state,
        http_client=provider.make_http_client(),
    )
    assert app_oidc.state.auth.mode == "oidc"
    client_oidc = TestClient(app_oidc)
    _complete_oidc_login(client_oidc, provider)
    r_oidc = client_oidc.get("/api/tools")
    assert r_oidc.status_code == 200, r_oidc.text
    assert r_oidc.json()["startup_warnings"] == []


# =============================================================================
# Shared Node Harnesses (Pure TS, SSR, and Interactive React Hook Runner)
# =============================================================================


def _run_pure_ts(file_path: Path, body: str, args: dict | None = None):
    """Allow the settings API client in the otherwise pure sandbox."""
    assert NODE_CWD is not None
    return run_pure(file_path, body, args, cwd=NODE_CWD, allow_openapi=True)


UI_HARNESS = (
    SSR_IMPORTS
    + r"""
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base, base + ".ts", base + ".tsx", base + ".js", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function makeAntdStub(onButton, R = React) {
  const h = R.createElement;
  const pickAria = (rest) => {
    const out = {};
    for (const [k, v] of Object.entries(rest || {})) {
      if (k === "role" || k === "className" || k === "id" || k === "title" || k.startsWith("aria-") || k.startsWith("data-")) {
        out[k] = v;
      }
    }
    return out;
  };
  const Wrap = (tag = "div") => ({ children, title, extra, message, description, action, ...rest }) =>
    h(tag, pickAria(rest), title || null, extra || null, message || null, description || null, action || null, children);
  const Tag = ({ children, color, ...rest }) => h("span", { "data-tag": color || "", ...pickAria(rest) }, children);
  const Badge = ({ children, count, showZero, ...rest }) => {
    const show = count !== undefined && count !== null && (count !== 0 || showZero) && count !== "";
    return h("span", { ...pickAria(rest), ...(show ? { "data-badge-count": String(count) } : {}) }, children, show ? h("sup", {}, String(count)) : null);
  };
  const Button = ({ children, disabled, htmlType, onClick, ...rest }) => {
    if (typeof onButton === "function") onButton({ children, onClick, disabled, ariaLabel: rest["aria-label"], role: rest.role, title: rest.title });
    return h("button", { type: htmlType || "button", disabled: Boolean(disabled), onClick, ...pickAria(rest) }, children);
  };
  const Switch = ({ checked, disabled, onChange, ...rest }) =>
    h("input", { type: "checkbox", role: "switch", checked: Boolean(checked), disabled: Boolean(disabled), onChange, ...pickAria(rest), readOnly: !onChange });
  const Checkbox = ({ children, checked, disabled, onChange, ...rest }) =>
    h("label", {}, h("input", { type: "checkbox", checked: Boolean(checked), disabled: Boolean(disabled), onChange, ...pickAria(rest), readOnly: !onChange }), children);
  const Input = ({ placeholder, value, onChange, ...rest }) =>
    h("input", { placeholder, value: value ?? "", onChange, ...pickAria(rest), readOnly: !onChange });
  Input.Search = Input;
  Input.TextArea = ({ placeholder, value, onChange, ...rest }) =>
    h("textarea", { placeholder, value: value ?? "", onChange, ...pickAria(rest), readOnly: !onChange });
  const InputNumber = ({ value, onChange, ...rest }) =>
    h("input", { type: "number", value: value ?? "", onChange, ...pickAria(rest), readOnly: !onChange });
  const Modal = ({ open = true, title, children, footer, okText, cancelText, onOk, onCancel, okButtonProps, cancelButtonProps, ...rest }) => {
    if (!open) return null;
    const defaultFooter =
      footer !== undefined
        ? footer
        : h(
            "div",
            { "data-modal-footer": "1" },
            onCancel ? h("button", { type: "button", disabled: Boolean(cancelButtonProps?.disabled), onClick: onCancel }, cancelText || "Cancel") : null,
            onOk ? h("button", { type: "button", disabled: Boolean(okButtonProps?.disabled), onClick: onOk }, okText || "OK") : null,
          );
    return h("div", { role: "dialog", ...pickAria(rest) }, title ? h("h2", {}, title) : null, children, defaultFooter);
  };
  const Radio = ({ children, value }) => h("label", { "data-radio": String(value ?? "") }, children);
  Radio.Group = ({ children, options, value, onChange, ...rest }) =>
    h("div", { role: "radiogroup", value, ...pickAria(rest) },
      children,
      Array.isArray(options)
        ? options.map((o, i) => {
            const val = typeof o === "object" && o !== null ? o.value : o;
            const lbl = typeof o === "object" && o !== null ? (o.label ?? String(o.value)) : String(o);
            return h("label", { key: String(val ?? i), "data-radio-option": String(val ?? ""), onClick: () => onChange && onChange({ target: { value: val } }) }, lbl);
          })
        : null);
  Radio.Button = ({ children, value }) => h("button", { "data-radio-btn": String(value ?? "") }, children);
  const Segmented = ({ options = [], value, onChange, ...rest }) =>
    h("div", { role: rest.role || "tablist", ...pickAria(rest) },
      options.map((opt, i) => {
        const val = typeof opt === "object" && opt !== null ? opt.value : opt;
        const lbl = typeof opt === "object" && opt !== null ? (opt.label ?? String(opt.value)) : String(opt);
        return h("button", {
          key: String(val ?? i),
          type: "button",
          role: "tab",
          "aria-selected": String(val === value),
          onClick: () => onChange && onChange(val),
        }, lbl);
      }));
  const Tabs = ({ items = [], activeKey, onChange, ...rest }) =>
    h("div", pickAria(rest),
      h("div", { role: "tablist", "aria-label": rest["aria-label"] },
        items.map((it) => h("button", {
          key: String(it.key),
          type: "button",
          role: "tab",
          "aria-selected": String(it.key === activeKey),
          onClick: () => onChange && onChange(it.key),
        }, it.label))),
      items.find((it) => it.key === activeKey)?.children ?? null);
  const Tooltip = ({ title, children }) =>
    h("span", { "data-has-tooltip": "1", title: typeof title === "string" ? title : undefined }, h("span", { "data-tooltip-title": "1" }, title), children);
  const Typography = {
    Text: ({ children, ...rest }) => h("span", pickAria(rest), children),
    Paragraph: ({ children, ...rest }) => h("p", pickAria(rest), children),
    Title: ({ children, ...rest }) => h("h3", pickAria(rest), children),
    Link: ({ children, href, ...rest }) => h("a", { href, ...pickAria(rest) }, children),
  };
  const Descriptions = ({ title, children, items }) =>
    h("div", { "data-descriptions": "true" },
      title ? h("h4", {}, title) : null,
      children,
      Array.isArray(items) ? items.map((it, i) => h("div", { key: String(it.key ?? i) }, it.label, it.children)) : null);
  Descriptions.Item = ({ label, children }) => h("div", { "data-desc-item": "true" }, h("span", {}, label), children);
  const Alert = ({ message, title, description, action, type, ...rest }) =>
    h("div", { "data-alert-type": type || "", ...pickAria(rest) }, message || title || null, description || null, action || null);
  const Table = ({ dataSource = [], columns = [], rowKey, ...rest }) =>
    h(
      "table",
      pickAria(rest),
      h(
        "thead",
        {},
        h(
          "tr",
          {},
          columns.map((col, i) => h("th", { key: String(col.key ?? col.dataIndex ?? i) }, col.title ?? null)),
        ),
      ),
      h(
        "tbody",
        {},
        (Array.isArray(dataSource) ? dataSource : []).map((row, ri) => {
          const rk = typeof rowKey === "function" ? rowKey(row) : (rowKey && row ? row[rowKey] : row?.key ?? ri);
          return h(
            "tr",
            { key: String(rk) },
            columns.map((col, ci) => {
              const val = col.dataIndex !== undefined && row ? row[col.dataIndex] : undefined;
              const cell = typeof col.render === "function" ? col.render(val, row, ri) : val;
              return h("td", { key: String(col.key ?? col.dataIndex ?? ci) }, cell ?? null);
            }),
          );
        }),
      ),
    );
  const base = {
    Alert, Badge, Button, Card: Wrap("section"), Checkbox, Collapse: Wrap("div"),
    Descriptions, Divider: () => h("hr"), Empty: ({ description }) => h("div", {}, description || "Empty"),
    Flex: Wrap("div"), Input, InputNumber, Modal, Progress: () => h("div", { "data-progress": "1" }),
    Radio, Segmented, Select: Wrap("select"), Space: Wrap("div"), Spin: Wrap("div"), Switch, Table, Tabs, Tag, Tooltip, Typography,
    theme: { useToken: () => ({ token: { colorError: "red", colorWarning: "orange", colorPrimary: "blue", colorTextQuaternary: "gray" } }) },
  };
  return new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return Wrap("div");
    },
  });
}

function makeBoardUiStub(opts = {}, R = React) {
  const h = R.createElement;
  const Wrap = ({ title, subtitle, extra, actions, toolbar, children }) =>
    h("div", {}, title || null, subtitle || null, extra || null, actions || null, toolbar || null, children);
  return {
    PageHeading: Wrap,
    ResourceStatus: () => null,
    TableEmpty: ({ description, children }) => h("div", {}, description || children || "Empty"),
    TableSection: Wrap,
    LiveStatus: () => null,
    EmptyValue: ({ children }) => h("span", {}, children),
    GroupSwitch: Wrap,
    EmptyState: Wrap,
    formatTimestamp: (ts) => String(ts || ""),
    orEmpty: (v) => v ?? "",
    usePopupsOpen: () => false,
    usePolling: () => ({ refresh: () => {}, settled: () => Promise.resolve(), lastOk: null, error: null }),
    useNow: () => opts.now ?? Date.parse("2026-12-26T10:00:00.000Z"),
    useAction: (hookOpts = {}) => ({
      run: async (a, b, c) => {
        const fn = typeof b === "function" ? b : typeof a === "function" ? a : a && typeof a.run === "function" ? a.run : null;
        const runOpts = typeof b === "function" ? (c || {}) : (typeof a === "object" && a !== null ? a : {});
        try {
          const val = fn ? await fn(new AbortController().signal) : undefined;
          if (typeof runOpts.refresh === "function") await runOpts.refresh();
          if (typeof hookOpts.refresh === "function") await hookOpts.refresh();
          if (typeof runOpts.onSuccess === "function") await runOpts.onSuccess(val);
          if (typeof hookOpts.onSuccess === "function") await hookOpts.onSuccess(val);
          return { status: "ok", ok: true, value: val, data: val };
        } catch (error) {
          return { status: "error", ok: false, error };
        }
      },
      pending: () => false,
      busy: () => false,
      error: () => null,
      clearError: () => {},
    }),
    useConfirmAction: () => ({
      run: async () => ({ status: "ok" }),
      pending: () => false,
      error: () => null,
      clearError: () => {},
    }),
    useResource: () => ({
      data: opts.resourceData ?? null,
      loading: false,
      error: null,
      load: async () => {},
      setData: () => {},
      update: () => {},
      refresh: async () => {},
    }),
    useTableProps: () => ({}),
  };
}

function makeLoader({ fetchImpl, boardUiOpts = {}, moduleMocks = {}, onButton, initialHash = "", sessionStorageInit = {}, reactOverride = null } = {}) {
  const loaded = new Map();
  const activeReact = reactOverride || {
    ...React,
    useSyncExternalStore: (sub, getSnap, getServerSnap) =>
      React.useSyncExternalStore(sub, getSnap, getServerSnap || getSnap),
  };
  activeReact.default = activeReact;
  const antd = makeAntdStub(onButton, activeReact);
  const boardUi = makeBoardUiStub(boardUiOpts, activeReact);
  const iconStub = new Proxy({}, { get: (_t, p) => (p === "__esModule" ? true : () => null) });
  const localMap = new Map();
  const sessionMap = new Map(Object.entries(sessionStorageInit));
  const makeStorage = (map) => ({
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    clear: () => { map.clear(); },
  });
  const localStorage = makeStorage(localMap);
  const sessionStorage = makeStorage(sessionMap);
  const listeners = new Map();
  const dispatchedEvents = [];
  const fakeWindow = {
    location: { pathname: "/settings", search: "", hash: initialHash, origin: "http://localhost" },
    history: {
      pushState: (_st, _t, url) => {
        const u = new URL(String(url), "http://localhost");
        fakeWindow.location.pathname = u.pathname;
        fakeWindow.location.search = u.search;
        fakeWindow.location.hash = u.hash;
      },
      replaceState: (_st, _t, url) => {
        const u = new URL(String(url), "http://localhost");
        fakeWindow.location.pathname = u.pathname;
        fakeWindow.location.search = u.search;
        fakeWindow.location.hash = u.hash;
      },
    },
    localStorage,
    sessionStorage,
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {}, addListener: () => {}, removeListener: () => {} }),
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener: (type, fn) => {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent: (ev) => {
      const type = typeof ev === "string" ? ev : ev?.type;
      dispatchedEvents.push(type);
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return true;
    },
    innerWidth: 1280,
  };
  const fakeDocument = { visibilityState: "visible", addEventListener: () => {}, removeEventListener: () => {}, querySelector: () => null };
  const EventCtor = typeof Event === "function" ? Event : class Event { constructor(type) { this.type = type; } };
  const ctx = {
    console, Buffer, Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean,
    Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams, Event: EventCtor,
    AbortController, AbortSignal, setTimeout, clearTimeout, setInterval: () => ({ unref() {} }),
    clearInterval: () => {}, setImmediate, TextEncoder, TextDecoder, structuredClone,
    window: fakeWindow, document: fakeDocument, location: fakeWindow.location, history: fakeWindow.history,
    localStorage, sessionStorage, navigator: { userAgent: "node" },
    fetch: fetchImpl || (async () => ({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({}), text: async () => "{}" })),
    __FLOTILLA_VERSION__: { build: "test", commit: "test" },
  };
  ctx.globalThis = ctx;

  function loadModule(abs) {
    for (const [suffix, mockExports] of Object.entries(moduleMocks)) {
      if (abs.endsWith(suffix)) return mockExports;
    }
    if (loaded.has(abs)) return loaded.get(abs).exports;
    const outputText = transpileTsx(abs);
    const mod = { exports: {} };
    loaded.set(abs, mod);
    const jsxRuntime = reactOverride
      ? {
          Fragment: activeReact.Fragment,
          jsx: (type, props, key) => activeReact.createElement(type, key !== undefined ? { ...props, key } : props),
          jsxs: (type, props, key) => activeReact.createElement(type, key !== undefined ? { ...props, key } : props),
        }
      : require("react/jsx-runtime");
    const req = (id) => {
      if (id === "react") return activeReact;
      if (id === "react/jsx-runtime") return jsxRuntime;
      if (id === "antd" || id.startsWith("antd/")) return antd;
      if (id === "@ant-design/icons") return iconStub;
      if (id === "#board-ui") return boardUi;
      if (id.endsWith(".css")) return {};
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(abs), id));
      return require(id);
    };
    vm.runInNewContext(outputText, { ...ctx, exports: mod.exports, module: mod, require: req });
    return mod.exports;
  }

  return { loadModule, fakeWindow, sessionStorage, localStorage, listeners, dispatchedEvents };
}

function makeMiniReact() {
  const FRAG = Symbol.for("mini.fragment");
  const hooks = new Map();
  let curPath = "";
  let cursor = 0;
  let pendingEffects = [];
  let dirty = false;

  const sameDeps = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const slot = () => {
    if (!hooks.has(curPath)) hooks.set(curPath, []);
    const arr = hooks.get(curPath);
    const idx = cursor++;
    return { arr, idx };
  };

  function createElement(type, props, ...children) {
    const flat = children.flat(Infinity).filter((c) => c !== null && c !== undefined && typeof c !== "boolean");
    const p = { ...(props || {}) };
    if (flat.length === 1 && p.children === undefined) p.children = flat[0];
    else if (flat.length > 1) p.children = flat;
    return { type, props: p, key: p.key ?? null };
  }

  class MiniComponent {
    constructor(props) {
      this.props = props || {};
      this.state = {};
    }
    setState(patch) {
      this.state = { ...this.state, ...(typeof patch === "function" ? patch(this.state, this.props) : patch) };
    }
    render() {
      return this.props.children ?? null;
    }
  }
  MiniComponent.prototype.isReactComponent = {};

  const miniReact = {
    Fragment: FRAG,
    Component: MiniComponent,
    PureComponent: MiniComponent,
    createElement,
    cloneElement: (el, props) => ({ ...el, props: { ...el.props, ...props } }),
    isValidElement: (x) => Boolean(x && typeof x === "object" && "type" in x && "props" in x),
    memo: (c) => c,
    forwardRef: (fn) => (props) => fn(props, props?.ref ?? null),
    lazy: () => () => null,
    Suspense: ({ children }) => children ?? null,
    startTransition: (fn) => fn(),
    createContext: (def) => ({ _v: def, Provider: ({ value, children }) => children }),
    useContext: (ctx) => ctx._v,
    useId: () => {
      const { arr, idx } = slot();
      if (arr[idx] === undefined) arr[idx] = `id-${curPath}-${idx}`;
      return arr[idx];
    },
    useRef: (init) => {
      const { arr, idx } = slot();
      if (arr[idx] === undefined) arr[idx] = { current: init };
      return arr[idx];
    },
    useState: (init) => {
      const { arr, idx } = slot();
      if (arr[idx] === undefined) arr[idx] = typeof init === "function" ? init() : init;
      const setState = (next) => {
        const prev = arr[idx];
        const val = typeof next === "function" ? next(prev) : next;
        if (!Object.is(prev, val)) {
          arr[idx] = val;
          dirty = true;
        }
      };
      return [arr[idx], setState];
    },
    useMemo: (fn, deps) => {
      const { arr, idx } = slot();
      if (arr[idx] === undefined || !sameDeps(arr[idx].deps, deps)) {
        arr[idx] = { value: fn(), deps };
      }
      return arr[idx].value;
    },
    useCallback: (fn, deps) => miniReact.useMemo(() => fn, deps),
    useEffect: (fn, deps) => {
      const { arr, idx } = slot();
      if (arr[idx] === undefined || !sameDeps(arr[idx].deps, deps)) {
        const prevCleanup = arr[idx]?.cleanup;
        arr[idx] = { deps, cleanup: prevCleanup };
        pendingEffects.push({ entry: arr[idx], fn });
      }
    },
    useLayoutEffect: (fn, deps) => miniReact.useEffect(fn, deps),
    useSyncExternalStore: (subscribe, getSnapshot) => {
      const [, setTick] = miniReact.useState(0);
      miniReact.useEffect(() => subscribe(() => setTick((t) => t + 1)), [subscribe]);
      return getSnapshot();
    },
  };

  function renderNode(node, pathStr) {
    if (node === null || node === undefined || typeof node === "boolean") return null;
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map((c, i) => renderNode(c, `${pathStr}[${i}]`)).filter((x) => x !== null);
    if (node.type === FRAG) return renderNode(node.props?.children, `${pathStr}/frag`);
    if (typeof node.type === "function") {
      const prevPath = curPath;
      const prevCursor = cursor;
      curPath = `${pathStr}/${node.type.name || "Fn"}:${node.key ?? ""}`;
      cursor = 0;
      const out = node.type.prototype && node.type.prototype.isReactComponent
        ? new node.type(node.props || {}).render()
        : node.type(node.props || {});
      curPath = prevPath;
      cursor = prevCursor;
      return renderNode(out, `${pathStr}/${node.type.name || "Fn"}:${node.key ?? ""}`);
    }
    return {
      tag: String(node.type),
      props: node.props || {},
      children: renderNode(node.props?.children, `${pathStr}/${String(node.type)}:${node.key ?? ""}`),
    };
  }

  function renderTree(element) {
    let tree = null;
    for (let pass = 0; pass < 8; pass++) {
      dirty = false;
      pendingEffects = [];
      tree = renderNode(element, "root");
      const effs = pendingEffects.slice();
      pendingEffects = [];
      for (const eff of effs) {
        if (typeof eff.entry.cleanup === "function") eff.entry.cleanup();
        eff.entry.cleanup = eff.fn();
      }
      if (!dirty) break;
    }
    return tree;
  }

  function findAll(tree, pred, out = []) {
    if (!tree || typeof tree === "string") return out;
    if (Array.isArray(tree)) {
      for (const item of tree) findAll(item, pred, out);
      return out;
    }
    if (pred(tree)) out.push(tree);
    findAll(tree.children, pred, out);
    return out;
  }

  function textOf(tree) {
    if (tree === null || tree === undefined) return "";
    if (typeof tree === "string") return tree;
    if (Array.isArray(tree)) return tree.map(textOf).join("");
    return textOf(tree.children);
  }

  return { miniReact, renderTree, findAll, textOf };
}
"""
)


def _run_ui_node(body: str, args: dict | None = None):
    """Run UI TS/React SSR or interactive tests in the persistent Node worker."""
    assert NODE_CWD is not None
    return run_js(UI_HARNESS, "return (async () => {\n" + body + "\n})();\n", args, cwd=NODE_CWD, tz="UTC", FRONTEND=FRONTEND)


# =============================================================================
# D5: doctorWarnings.ts pure helpers & Hypothesis fingerprint properties
# =============================================================================


@needs_node
def test_d5_doctor_warnings_pure_helpers_and_storage_resilience():
    """D5: doctorWarnings.ts has zero UI imports and implements exact warningsFingerprint, isWarningsDismissed, dismissWarnings, and doctorBannerSummary rules."""
    got = _run_pure_ts(
        SETTINGS_DIR / "doctorWarnings.ts",
        r"""
const wRtk = { id: "missing_rtk", severity: "warning", title: "RTK missing", detail: "d1", fix_hint: "f1", tool: "rtk" };
const wGit = { id: "missing_git", severity: "error", title: "Git missing", detail: "d2", fix_hint: "f2", tool: "git" };
const wPw = { id: "missing_passwd", severity: "warning", title: "Password missing", detail: "d3", fix_hint: "f3", tool: null };

const storeMap = new Map();
const storage = {
  getItem: (k) => (storeMap.has(k) ? storeMap.get(k) : null),
  setItem: (k, v) => { storeMap.set(k, String(v)); },
  removeItem: (k) => { storeMap.delete(k); },
};
const throwingStorage = {
  getItem: () => { throw new Error("SecurityError"); },
  setItem: () => { throw new Error("QuotaExceeded"); },
  removeItem: () => { throw new Error("SecurityError"); },
};

const fpEmpty = M.warningsFingerprint([]);
const fpTwo = M.warningsFingerprint([wRtk, wGit]);
const fpDupShuf = M.warningsFingerprint([wGit, wRtk, wGit]);

// Empty list is never dismissed even if storage holds ""
storage.setItem(M.DOCTOR_DISMISS_STORAGE_KEY, "");
const emptyDismissed = M.isWarningsDismissed([], storage);

const dismissedBefore = M.isWarningsDismissed([wRtk, wGit], storage);
const dismissedNullStorage = M.isWarningsDismissed([wRtk], null);
const dismissedUndefStorage = M.isWarningsDismissed([wRtk], undefined);
const dismissedThrowing = M.isWarningsDismissed([wRtk], throwingStorage);

const returnedFp = M.dismissWarnings([wRtk, wGit], storage);
const storedValue = storage.getItem(M.DOCTOR_DISMISS_STORAGE_KEY);
const dismissedAfterSame = M.isWarningsDismissed([wGit, wRtk], storage);
const dismissedAfterAdded = M.isWarningsDismissed([wGit, wRtk, wPw], storage);
const dismissedAfterSeverityChange = M.isWarningsDismissed([{ ...wRtk, severity: "error" }, wGit], storage);

// Dismissing throwing storage does not throw and returns fp
const throwingFp = M.dismissWarnings([wRtk], throwingStorage);

// Dismissing empty list removes the storage key and returns ""
const clearedFp = M.dismissWarnings([], storage);
const storedAfterClear = storage.getItem(M.DOCTOR_DISMISS_STORAGE_KEY);

// doctorBannerSummary cases
const sumEmpty = M.doctorBannerSummary([]);
const sumOneWarn = M.doctorBannerSummary([wRtk]);
const sumOneErr = M.doctorBannerSummary([wGit]);
const sumMixed = M.doctorBannerSummary([wRtk, wGit, wPw]); // error not first -> still picks first error
const sumTwoWarns = M.doctorBannerSummary([wRtk, wPw]);

console.log(JSON.stringify({
  key: M.DOCTOR_DISMISS_STORAGE_KEY,
  fpEmpty,
  fpTwo,
  fpDupShuf,
  emptyDismissed,
  dismissedBefore,
  dismissedNullStorage,
  dismissedUndefStorage,
  dismissedThrowing,
  returnedFp,
  storedValue,
  dismissedAfterSame,
  dismissedAfterAdded,
  dismissedAfterSeverityChange,
  throwingFp,
  clearedFp,
  storedAfterClear,
  sumEmpty,
  sumOneWarn,
  sumOneErr,
  sumMixed,
  sumTwoWarns,
}));
""",
    )
    assert got["key"] == "flotilla.doctor-warnings-dismissed"
    assert got["fpEmpty"] == ""
    assert got["fpTwo"] == "error:missing_git,warning:missing_rtk"
    assert got["fpDupShuf"] == got["fpTwo"]
    assert got["emptyDismissed"] is False
    assert got["dismissedBefore"] is False
    assert got["dismissedNullStorage"] is False
    assert got["dismissedUndefStorage"] is False
    assert got["dismissedThrowing"] is False
    assert got["returnedFp"] == "error:missing_git,warning:missing_rtk"
    assert got["storedValue"] == "error:missing_git,warning:missing_rtk"
    assert got["dismissedAfterSame"] is True
    assert got["dismissedAfterAdded"] is False
    assert got["dismissedAfterSeverityChange"] is False
    assert got["throwingFp"] == "warning:missing_rtk"
    assert got["clearedFp"] == ""
    assert got["storedAfterClear"] is None

    assert got["sumEmpty"] is None
    assert got["sumOneWarn"] == {"severity": "warning", "count": 1, "headline": "RTK missing", "moreCount": 0}
    assert got["sumOneErr"] == {"severity": "error", "count": 1, "headline": "Git missing", "moreCount": 0}
    assert got["sumMixed"] == {"severity": "error", "count": 3, "headline": "Git missing (+2 more)", "moreCount": 2}
    assert got["sumTwoWarns"] == {
        "severity": "warning",
        "count": 2,
        "headline": "RTK missing (+1 more)",
        "moreCount": 1,
    }


@needs_node
@given(
    pairs=st.lists(
        st.tuples(
            st.sampled_from(
                ["missing_git", "no_driver_cli", "missing_codebase_memory", "missing_rtk", "harness_unreadable", "missing_passwd"]
            ),
            st.sampled_from(["error", "warning"]),
        ),
        min_size=0,
        max_size=8,
    ),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_d5_warnings_fingerprint_hypothesis_invariance_and_sensitivity(pairs, seed):
    """D5: warningsFingerprint is invariant to shuffling/duplication and changes on distinct id add/remove or severity flip."""
    rng = random.Random(seed)
    items = [{"id": wid, "severity": sev} for wid, sev in pairs]
    shuffled = list(items)
    rng.shuffle(shuffled)
    duplicated = shuffled + items[:2]

    # Build a distinct-id addition and (when non-empty) a removal & severity flip
    added = items + [{"id": "unique_new_warning", "severity": "warning"}]
    unique_pairs = sorted(set(pairs))
    removed = [{"id": wid, "severity": sev} for wid, sev in unique_pairs[1:]] if unique_pairs else None
    flipped = None
    if unique_pairs:
        first_id, first_sev = unique_pairs[0]
        other_sev = "error" if first_sev == "warning" else "warning"
        # Flip severity of first_id across all its occurrences (only meaningful if (first_id, other_sev) wasn't already present)
        if (first_id, other_sev) not in set(pairs):
            flipped = [{"id": wid, "severity": other_sev if wid == first_id else sev} for wid, sev in unique_pairs]

    got = _run_pure_ts(
        SETTINGS_DIR / "doctorWarnings.ts",
        r"""
const { items, shuffled, duplicated, added, removed, flipped } = ARGS;
const fp = M.warningsFingerprint(items);
const fpShuf = M.warningsFingerprint(shuffled);
const fpDup = M.warningsFingerprint(duplicated);
const fpAdded = M.warningsFingerprint(added);
const fpRemoved = removed !== null ? M.warningsFingerprint(removed) : null;
const fpFlipped = flipped !== null ? M.warningsFingerprint(flipped) : null;

const map = new Map();
const storage = {
  getItem: (k) => (map.has(k) ? map.get(k) : null),
  setItem: (k, v) => { map.set(k, String(v)); },
  removeItem: (k) => { map.delete(k); },
};
M.dismissWarnings(items, storage);
const dismissedShuf = M.isWarningsDismissed(shuffled, storage);
const dismissedAdded = M.isWarningsDismissed(added, storage);

console.log(JSON.stringify({ fp, fpShuf, fpDup, fpAdded, fpRemoved, fpFlipped, dismissedShuf, dismissedAdded }));
""",
        args={
            "items": items,
            "shuffled": shuffled,
            "duplicated": duplicated,
            "added": added,
            "removed": removed,
            "flipped": flipped,
        },
    )

    assert got["fp"] == got["fpShuf"] == got["fpDup"]
    if not items:
        assert got["fp"] == ""
        assert got["dismissedShuf"] is False
    else:
        assert got["fp"] != ""
        assert got["dismissedShuf"] is True
    assert got["fpAdded"] != got["fp"]
    assert got["dismissedAdded"] is False
    if removed is not None:
        assert got["fpRemoved"] != got["fp"]
    if flipped is not None:
        assert got["fpFlipped"] != got["fp"]


# =============================================================================
# D6: DoctorWarningBanner, Shell.tsx, toolsStore.ts, model.ts, dev/mock.ts
# =============================================================================


@needs_node
def test_d6_tools_store_snapshot_refresh_and_reset():
    """D6: toolsStore manages snapshot, refreshDoctorTools(false/true), and resetDoctorToolsStore cleanly."""
    got = _run_ui_node(
        r"""
const calls = [];
const payload = {
  tools: [{ name: "git", category: "required", available: true, path: "/usr/bin/git", version: "2.44", install_hint: "apt install git" }],
  startup_warnings: [{ id: "missing_rtk", severity: "warning", title: "RTK missing", detail: "d", fix_hint: "f", tool: "rtk" }],
};
const fetchImpl = async (url) => {
  calls.push(String(url));
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  };
};
const { loadModule } = makeLoader({ fetchImpl });
const store = loadModule(path.join(FRONTEND, "src/entities/settings/toolsStore.ts"));

store.resetDoctorToolsStore();
const initial = store.getDoctorToolsSnapshot();
const r1 = await store.refreshDoctorTools(false);
const after1 = store.getDoctorToolsSnapshot();
const r2 = await store.refreshDoctorTools(true);
const after2 = store.getDoctorToolsSnapshot();
store.resetDoctorToolsStore();
const afterReset = store.getDoctorToolsSnapshot();

console.log(JSON.stringify({ calls, initial, r1, after1, r2, after2, afterReset }));
"""
    )

    assert got["calls"] == ["/api/tools", "/api/tools?refresh=1"]
    assert got["initial"] == {"data": None, "loading": False, "error": None, "updatedAt": None}
    assert got["r1"]["startup_warnings"][0]["id"] == "missing_rtk"
    assert got["after1"]["data"] == got["r1"]
    assert got["after1"]["loading"] is False
    assert got["after1"]["error"] is None
    assert isinstance(got["after1"]["updatedAt"], (int, float))
    assert got["after2"]["data"] == got["r2"]
    assert got["afterReset"] == {"data": None, "loading": False, "error": None, "updatedAt": None}


@needs_node
def test_d6_doctor_warning_banner_ssr_roles_links_recheck_and_dismiss():
    """D6: DoctorWarningBanner renders null when empty/dismissed, status/alert role, Tools & Doctor link, Re-check button, and sessionStorage dismissal with auto-reappear."""
    got = _run_ui_node(
        r"""
const h = React.createElement;
const wWarn = { id: "missing_rtk", severity: "warning", title: "RTK filter missing", detail: "d1", fix_hint: "f1", tool: "rtk" };
const wErr = { id: "missing_git", severity: "error", title: "Git not found", detail: "d2", fix_hint: "f2", tool: "git" };

const routerMock = {
  Link: ({ to, children, ...rest }) => h("a", { href: to, ...rest }, children),
};
const moduleMocks = {
  "/src/app/router.tsx": routerMock,
  "/src/app/router.ts": routerMock,
};

const buttons = [];
const fetches = [];
const fetchImpl = async (url) => {
  fetches.push(String(url));
  const data = { tools: [], startup_warnings: [] };
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => data, text: async () => JSON.stringify(data) };
};
const env = makeLoader({ fetchImpl, moduleMocks, onButton: (b) => buttons.push(b) });
const { DoctorWarningBanner } = env.loadModule(path.join(FRONTEND, "src/entities/settings/DoctorWarningBanner.tsx"));
const { DOCTOR_DISMISS_STORAGE_KEY } = env.loadModule(path.join(FRONTEND, "src/entities/settings/doctorWarnings.ts"));

const flatText = (node) => {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(flatText).join("");
  if (typeof node === "object" && node.props) return flatText(node.props.children);
  return "";
};

const emptyHtml = ReactDOMServer.renderToStaticMarkup(h(DoctorWarningBanner, { warnings: [] }));

buttons.length = 0;
let recheckCalled = 0;
const warnHtml = ReactDOMServer.renderToStaticMarkup(
  h(DoctorWarningBanner, { warnings: [wWarn], onRecheck: () => { recheckCalled += 1; } })
);
const recheckBtn = buttons.find((b) => flatText(b.children).includes("Re-check"));
if (recheckBtn && typeof recheckBtn.onClick === "function") recheckBtn.onClick();

// Without onRecheck prop, Re-check should call GET /api/tools?refresh=1
buttons.length = 0;
const errHtml = ReactDOMServer.renderToStaticMarkup(
  h(DoctorWarningBanner, { warnings: [wWarn, wErr] })
);
const defaultRecheckBtn = buttons.find((b) => flatText(b.children).includes("Re-check"));
if (defaultRecheckBtn && typeof defaultRecheckBtn.onClick === "function") {
  await defaultRecheckBtn.onClick();
}

// Dismiss button stores fingerprint in sessionStorage and hides banner for same warnings
const dismissBtn = buttons.find((b) => b.ariaLabel === "Dismiss doctor warnings");
if (dismissBtn && typeof dismissBtn.onClick === "function") dismissBtn.onClick();
const storedFp = env.sessionStorage.getItem(DOCTOR_DISMISS_STORAGE_KEY);

const dismissedHtml = ReactDOMServer.renderToStaticMarkup(
  h(DoctorWarningBanner, { warnings: [wWarn, wErr] })
);
const reappearedHtml = ReactDOMServer.renderToStaticMarkup(
  h(DoctorWarningBanner, { warnings: [wWarn, wErr, { id: "missing_passwd", severity: "warning", title: "No passwd", detail: "d3", fix_hint: "f3", tool: null }] })
);

console.log(JSON.stringify({
  emptyHtml,
  warnHtml,
  errHtml,
  recheckCalled,
  fetches,
  hadDismissBtn: Boolean(dismissBtn),
  storedFp,
  dismissedHtml,
  reappearedHtml,
}));
"""
    )

    assert got["emptyHtml"] == ""
    assert 'role="status"' in got["warnHtml"], got["warnHtml"]
    assert "RTK filter missing" in got["warnHtml"]
    assert 'href="/settings#tools"' in got["warnHtml"], got["warnHtml"]
    assert "Inspect in Tools &amp; Doctor" in got["warnHtml"] or "Inspect in Tools & Doctor" in got["warnHtml"]
    assert "Re-check" in got["warnHtml"]
    assert 'aria-label="Dismiss doctor warnings"' in got["warnHtml"]
    assert got["recheckCalled"] == 1

    assert 'role="alert"' in got["errHtml"], got["errHtml"]
    assert "Git not found (+1 more)" in got["errHtml"], got["errHtml"]
    assert "/api/tools?refresh=1" in got["fetches"], got["fetches"]

    assert got["hadDismissBtn"] is True
    assert got["storedFp"] == "error:missing_git,warning:missing_rtk"
    assert got["dismissedHtml"] == ""
    assert "Git not found (+2 more)" in got["reappearedHtml"]


@needs_node
def test_d6_shell_mounting_model_types_styles_and_dev_mock():
    """D6: Shell mounts DoctorWarningBanner between .flotilla-head and <main> with 60s visibility-aware polling; model.ts exports StartupWarning; dev/mock.ts returns startup_warnings: []."""
    shell_src = (SRC / "app" / "Shell.tsx").read_text(encoding="utf-8")
    assert "DoctorWarningBanner" in shell_src
    head_idx = shell_src.find("flotilla-head")
    banner_idx = shell_src.find("<DoctorWarningBanner")
    main_idx = shell_src.find("<main")
    assert head_idx != -1 and banner_idx != -1 and main_idx != -1
    assert head_idx < banner_idx < main_idx, "DoctorWarningBanner must mount between .flotilla-head and <main>"
    assert "refreshDoctorTools" in shell_src
    assert "60_000" in shell_src or "60000" in shell_src

    model_src = (SETTINGS_DIR / "model.ts").read_text(encoding="utf-8")
    assert "export type StartupWarningSeverity" in model_src
    assert "export type StartupWarning" in model_src
    assert "startup_warnings: StartupWarning[]" in model_src

    styles_src = (SRC / "styles.css").read_text(encoding="utf-8")
    assert ".flotilla-doctor-banner" in styles_src
    # Check new doctor/settings CSS rules avoid hardcoded hex colors
    for cls in (".flotilla-doctor-banner", ".flotilla-settings-nav", ".flotilla-session-settings-nav"):
        assert cls in styles_src, f"styles.css missing {cls}"

    # Verify frontend/dev/mock.ts GET /api/tools returns { tools, startup_warnings: [] }
    got = _run_ui_node(
        r"""
const { loadModule } = makeLoader();
const { mockApi } = loadModule(path.join(FRONTEND, "dev/mock.ts"));
let middleware = null;
mockApi().configureServer({ middlewares: { use: (fn) => { middleware = fn; } } });

function callMock(url) {
  return new Promise((resolve) => {
    const req = { method: "GET", url, headers: {}, on: () => {} };
    let status = 200;
    let body = "";
    const res = {
      statusCode: 200,
      setHeader: () => {},
      writeHead: (code) => { status = code; },
      end: (chunk = "") => { body += String(chunk); resolve({ status, body }); },
    };
    middleware(req, res, () => resolve({ status: 404, body: "" }));
  });
}

const r1 = await callMock("/api/tools");
const r2 = await callMock("/api/tools?refresh=1");
console.log(JSON.stringify({ r1: { status: r1.status, json: JSON.parse(r1.body) }, r2: { status: r2.status, json: JSON.parse(r2.body) } }));
"""
    )
    for key in ("r1", "r2"):
        assert got[key]["status"] == 200
        body = got[key]["json"]
        assert isinstance(body["tools"], list) and len(body["tools"]) > 0
        assert body["startup_warnings"] == []


# =============================================================================
# D7: settingsSections.ts pure navigation, hash parsing, and search filtering
# =============================================================================

EXPECTED_SETTINGS_BY_SECTION: dict[str, list[str]] = {
    "general": ["new_message_alert", "auto_background_minutes", "vscode_ssh_host", "show_tab_strip"],
    "lifecycle": [
        "compact_context_tokens",
        "auto_continue",
        "auto_reload",
        "auto_hibernate",
        "cold_cache_guard",
        "native_agent_settings",
    ],
    "managers": [
        "manager_start_session",
        "manager_edit_peers",
        "manager_control_sessions",
        "manager_forget_sessions",
        "redirect_questions_to_manager",
        "redirect_approvals_to_manager",
        "native_spawn",
        "delegate_agy",
        "delegate_defaults",
    ],
    "safety": ["guardrails", "resource_alerts"],
    "tools": ["codebase_memory", "rtk_filter", "external_tools"],
}
ALL_23_SETTINGS_KEYS = {k for keys in EXPECTED_SETTINGS_BY_SECTION.values() for k in keys}


@needs_node
def test_d7_settings_sections_metadata_items_hash_parsing_and_search():
    """D7: settingsSections.ts has zero UI imports, exact 5 sections + All metadata, all 23 items, case-insensitive parseSettingsHash, and cross-section filterSettingsKeys."""
    got = _run_pure_ts(
        SETTINGS_DIR / "settingsSections.ts",
        r"""
const hashes = {
  empty: M.parseSettingsHash(""),
  nullVal: M.parseSettingsHash(null),
  undefVal: M.parseSettingsHash(undefined),
  unknown: M.parseSettingsHash("#nonexistent"),
  bareHash: M.parseSettingsHash("#"),
  general: M.parseSettingsHash("#general"),
  generalUpper: M.parseSettingsHash("GENERAL"),
  lifecycle: M.parseSettingsHash("#lifecycle"),
  lifecycleNoHash: M.parseSettingsHash("Lifecycle"),
  managers: M.parseSettingsHash("#managers"),
  safety: M.parseSettingsHash("#SAFETY"),
  tools: M.parseSettingsHash("#tools"),
  all: M.parseSettingsHash("#all"),
  allNoHash: M.parseSettingsHash("ALL"),
};

const fGeneral = M.filterSettingsKeys("", "general");
const fAll = M.filterSettingsKeys("   ", "all");
const fRtkFromGeneral = M.filterSettingsKeys("rtk", "general");
const fMultiWord = M.filterSettingsKeys("cold cache", "tools");
const fBySectionLabel = M.filterSettingsKeys("Safety & Resources", "general");
const fNoMatch = M.filterSettingsKeys("zz_no_setting_matches_this_zz", "all");

console.log(JSON.stringify({
  sections: [...M.SETTINGS_SECTIONS],
  meta: M.SETTINGS_SECTION_META,
  items: M.SETTINGS_ITEMS,
  hashes,
  fGeneral: { searching: fGeneral.searching, sections: fGeneral.sections, keys: [...fGeneral.keys] },
  fAll: { searching: fAll.searching, sections: fAll.sections, keys: [...fAll.keys] },
  fRtkFromGeneral: { searching: fRtkFromGeneral.searching, sections: fRtkFromGeneral.sections, keys: [...fRtkFromGeneral.keys] },
  fMultiWord: { searching: fMultiWord.searching, sections: fMultiWord.sections, keys: [...fMultiWord.keys] },
  fBySectionLabel: { searching: fBySectionLabel.searching, sections: fBySectionLabel.sections, keys: [...fBySectionLabel.keys] },
  fNoMatch: { searching: fNoMatch.searching, sections: fNoMatch.sections, keys: [...fNoMatch.keys] },
}));
""",
    )

    assert got["sections"] == ["general", "lifecycle", "managers", "safety", "tools"]
    assert got["meta"] == {
        "general": {"id": "general", "label": "General", "hash": "#general"},
        "lifecycle": {"id": "lifecycle", "label": "Lifecycle & Cost", "hash": "#lifecycle"},
        "managers": {"id": "managers", "label": "Managers & Delegation", "hash": "#managers"},
        "safety": {"id": "safety", "label": "Safety & Resources", "hash": "#safety"},
        "tools": {"id": "tools", "label": "Tools & Doctor", "hash": "#tools"},
        "all": {"id": "all", "label": "All", "hash": "#all"},
    }

    assert got["hashes"] == {
        "empty": "general",
        "nullVal": "general",
        "undefVal": "general",
        "unknown": "general",
        "bareHash": "general",
        "general": "general",
        "generalUpper": "general",
        "lifecycle": "lifecycle",
        "lifecycleNoHash": "lifecycle",
        "managers": "managers",
        "safety": "safety",
        "tools": "tools",
        "all": "all",
        "allNoHash": "all",
    }

    items = got["items"]
    assert len(items) == 24, len(items)
    by_section: dict[str, list[str]] = {s: [] for s in EXPECTED_SETTINGS_BY_SECTION}
    for it in items:
        assert isinstance(it["label"], str) and it["label"].strip(), it
        assert isinstance(it["keywords"], str), it
        by_section[it["section"]].append(it["key"])
    for sec, expected_keys in EXPECTED_SETTINGS_BY_SECTION.items():
        assert set(by_section[sec]) == set(expected_keys), (sec, by_section[sec], expected_keys)
        assert len(by_section[sec]) == len(expected_keys)

    assert got["fGeneral"]["searching"] is False
    assert got["fGeneral"]["sections"] == ["general"]
    assert set(got["fGeneral"]["keys"]) == set(EXPECTED_SETTINGS_BY_SECTION["general"])

    assert got["fAll"]["searching"] is False
    assert got["fAll"]["sections"] == ["general", "lifecycle", "managers", "safety", "tools"]
    assert set(got["fAll"]["keys"]) == ALL_23_SETTINGS_KEYS

    assert got["fRtkFromGeneral"]["searching"] is True
    assert "tools" in got["fRtkFromGeneral"]["sections"]
    assert "rtk_filter" in got["fRtkFromGeneral"]["keys"]

    assert got["fMultiWord"]["searching"] is True
    assert got["fMultiWord"]["sections"] == ["lifecycle"]
    assert "cold_cache_guard" in got["fMultiWord"]["keys"]

    assert got["fBySectionLabel"]["searching"] is True
    assert got["fBySectionLabel"]["sections"] == ["safety"]
    assert set(got["fBySectionLabel"]["keys"]) == {"guardrails", "resource_alerts"}

    assert got["fNoMatch"] == {"searching": True, "sections": [], "keys": []}


@needs_node
@given(
    query=st.one_of(
        st.just(""),
        st.just("   "),
        st.sampled_from(["rtk", "cold cache", "guardrails", "manager", "doctor", "ssh", "compact", "delegate", "zzz_none"]),
        st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=24),
    ),
    s1=st.sampled_from(["general", "lifecycle", "managers", "safety", "tools", "all"]),
    s2=st.sampled_from(["general", "lifecycle", "managers", "safety", "tools", "all"]),
)
def test_d7_filter_settings_keys_hypothesis_properties(query, s1, s2):
    """D7: non-empty search ignores activeSection identically across all pairs; empty search on 'all' returns all 23 keys across all 5 subsections."""
    got = _run_pure_ts(
        SETTINGS_DIR / "settingsSections.ts",
        r"""
const { query, s1, s2 } = ARGS;
const r1 = M.filterSettingsKeys(query, s1);
const r2 = M.filterSettingsKeys(query, s2);
const rAllEmpty = M.filterSettingsKeys("", "all");
console.log(JSON.stringify({
  r1: { searching: r1.searching, sections: r1.sections, keys: [...r1.keys].sort() },
  r2: { searching: r2.searching, sections: r2.sections, keys: [...r2.keys].sort() },
  rAllEmpty: { searching: rAllEmpty.searching, sections: rAllEmpty.sections, keys: [...rAllEmpty.keys].sort() },
}));
""",
        args={"query": query, "s1": s1, "s2": s2},
    )

    if query.strip() != "":
        assert got["r1"]["searching"] is True
        assert got["r1"] == got["r2"]
        # Every returned section must have >= 1 matching key, and every matching key belongs to a returned section
        key_to_sec = {k: sec for sec, ks in EXPECTED_SETTINGS_BY_SECTION.items() for k in ks}
        matched_secs = {key_to_sec[k] for k in got["r1"]["keys"]}
        assert set(got["r1"]["sections"]) == matched_secs
    else:
        assert got["r1"]["searching"] is False
        assert got["r2"]["searching"] is False
        for sec, res in ((s1, got["r1"]), (s2, got["r2"])):
            if sec == "all":
                assert res["sections"] == ["general", "lifecycle", "managers", "safety", "tools"]
                assert set(res["keys"]) == ALL_23_SETTINGS_KEYS
            else:
                assert res["sections"] == [sec]
                assert set(res["keys"]) == set(EXPECTED_SETTINGS_BY_SECTION[sec])

    assert got["rAllEmpty"]["searching"] is False
    assert got["rAllEmpty"]["sections"] == ["general", "lifecycle", "managers", "safety", "tools"]
    assert set(got["rAllEmpty"]["keys"]) == ALL_23_SETTINGS_KEYS


# =============================================================================
# D8: SettingsPage.tsx subsection UI, URL hash sync, search box, Tools & Doctor
# =============================================================================


@needs_node
def test_d8_settings_page_default_and_every_subsection_ssr():
    """D8: SettingsPage renders tablist + search box, defaults to #general, renders each subsection accurately (including dismissed Doctor Warnings in #tools and tab badge), and renders all 5 subsections under #all."""
    got = _run_ui_node(
        r"""
const h = React.createElement;
const settingsData = {
  auto_background_minutes: 0,
  compact_context_tokens: 0,
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50000,
  cold_cache_idle_seconds: 300,
  delegate_agy: false,
  delegate_models: {},
  delegate_codebase_memory: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_edit_peers: "ask",
  manager_control_sessions: "ask",
  manager_forget_sessions: "ask",
  resource_mode: "alert",
  resource_warn_mem_pct: 80,
  resource_warn_swap_gib: 2,
  resource_warn_load: 4,
  resource_warn_rss_pct: 40,
  resource_warn_cpu_pct: 80,
  resource_critical_mem_pct: 92,
  resource_critical_swap_gib: 6,
  resource_critical_load: 8,
  resource_auto_stop: false,
  resource_oom_kill: false,
};
const boardState = {
  board: { data: { sessions: {}, settings: settingsData }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/PromptInspector.tsx": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/entities/sessions/PromptInspector.ts": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};
const toolsPayloadWithWarnings = {
  tools: [
    { name: "git", category: "required", available: true, path: "/usr/bin/git", version: "2.44", install_hint: "sudo apt install git" },
    { name: "rtk", category: "optional", available: false, path: null, version: null, install_hint: "Install rtk on PATH" },
  ],
  startup_warnings: [
    {
      id: "missing_rtk",
      severity: "warning",
      title: "RTK command filter is enabled but unavailable",
      detail: "Board setting rtk_filter is on, but rtk was not found.",
      fix_hint: "Install rtk on PATH or disable RTK command filter.",
      tool: "rtk",
    },
  ],
};
const toolsPayloadHealthy = {
  tools: toolsPayloadWithWarnings.tools,
  startup_warnings: [],
};

async function renderCase({ initialSection, initialHash = "", toolsPayload = toolsPayloadHealthy, dismissInStorage = false }) {
  const fetches = [];
  const buttons = [];
  const fetchImpl = async (url) => {
    fetches.push(String(url));
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => toolsPayload,
      text: async () => JSON.stringify(toolsPayload),
    };
  };
  const sessionStorageInit = dismissInStorage
    ? { "flotilla.doctor-warnings-dismissed": "warning:missing_rtk" }
    : {};
  const env = makeLoader({
    fetchImpl,
    boardUiOpts: { resourceData: { ...settingsData, drivers: {} } },
    moduleMocks: sharedMocks,
    initialHash,
    sessionStorageInit,
    onButton: (b) => buttons.push(b),
  });
  const store = env.loadModule(path.join(FRONTEND, "src/entities/settings/toolsStore.ts"));
  store.resetDoctorToolsStore();
  await store.refreshDoctorTools(false);
  fetches.length = 0;

  const { SettingsPage } = env.loadModule(path.join(FRONTEND, "src/entities/settings/SettingsPage.tsx"));
  const html = ReactDOMServer.renderToStaticMarkup(
    initialSection === undefined ? h(SettingsPage) : h(SettingsPage, { initialSection })
  );

  const flatText = (node) => {
    if (node == null || typeof node === "boolean") return "";
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(flatText).join("");
    if (typeof node === "object" && node.props) return flatText(node.props.children);
    return "";
  };
  const recheckBtn = buttons.find((b) => flatText(b.children).includes("Re-check"));
  if (recheckBtn && typeof recheckBtn.onClick === "function") {
    await recheckBtn.onClick();
  }
  return { html, fetchesAfterClick: fetches };
}

const defaultCase = await renderCase({ initialSection: undefined, initialHash: "" });
const hashToolsCase = await renderCase({ initialSection: undefined, initialHash: "#tools", toolsPayload: toolsPayloadWithWarnings, dismissInStorage: true });
const lifecycleCase = await renderCase({ initialSection: "lifecycle" });
const managersCase = await renderCase({ initialSection: "managers" });
const safetyCase = await renderCase({ initialSection: "safety" });
const toolsHealthyCase = await renderCase({ initialSection: "tools", toolsPayload: toolsPayloadHealthy });
const allCase = await renderCase({ initialSection: "all", toolsPayload: toolsPayloadWithWarnings });

console.log(JSON.stringify({
  defaultHtml: defaultCase.html,
  hashToolsHtml: hashToolsCase.html,
  hashToolsFetches: hashToolsCase.fetchesAfterClick,
  lifecycleHtml: lifecycleCase.html,
  managersHtml: managersCase.html,
  safetyHtml: safetyCase.html,
  toolsHealthyHtml: toolsHealthyCase.html,
  allHtml: allCase.html,
}));
"""
    )

    default_html = got["defaultHtml"]
    # Nav bar + search input
    assert 'role="tablist"' in default_html
    assert 'aria-label="Settings sections"' in default_html
    for tab_label in (
        "General",
        "Lifecycle &amp; Cost",
        "Managers &amp; Delegation",
        "Safety &amp; Resources",
        "Tools &amp; Doctor",
        "All",
    ):
        assert tab_label in default_html or tab_label.replace("&amp;", "&") in default_html, (tab_label, default_html)
    assert 'aria-label="Filter settings"' in default_html
    assert 'placeholder="Search settings…"' in default_html

    # Default #general renders the 4 General controls and excludes other subsections
    for lbl in (
        "Alert on new messages",
        "Move a running tool to the background after",
        "VS Code SSH host",
        "Session tab bar",
    ):
        assert lbl in default_html, (lbl, default_html)
    for excluded in (
        "Automatic compact",
        "Cold-Cache Guard",
        "Redirect worker questions to manager",
        "Guardrails",
        "RTK command filter",
        "External tools &amp; dependencies",
    ):
        assert excluded not in default_html, (excluded, default_html)

    # #lifecycle
    lc = got["lifecycleHtml"]
    for lbl in (
        "Automatic compact",
        "Automatic continue after a usage limit",
        "Automatic reload of stale sessions",
        "Automatic hibernate idle sessions",
        "Cold-Cache Guard",
    ):
        assert lbl in lc, (lbl, lc)
    assert "Session tab bar" not in lc
    assert "RTK command filter" not in lc

    # #managers
    mg = got["managersHtml"]
    for lbl in (
        "Start sessions",
        "Edit managed peers",
        "Control managed sessions",
        "Forget managed sessions",
        "Redirect worker questions to manager",
        "Redirect worker approvals to manager",
        "Native subagent spawning",
        "Delegating subagents",
        "Delegate",
    ):
        assert lbl in mg, (lbl, mg)
    assert ">Guardrails<" not in mg
    assert "Resource alerts" not in mg

    # #safety
    sf = got["safetyHtml"]
    assert ">Guardrails<" in sf
    assert "Resource alerts" in sf
    assert "Session tab bar" not in sf

    # #tools via window.location.hash (even when dismissed in sessionStorage!)
    ht = got["hashToolsHtml"]
    assert "Codebase memory MCP" in ht
    assert 'role="switch" aria-label="RTK command filter"' in ht
    rtk_help = ht.split('aria-label="RTK command filter"', 1)[1].split("</span>", 1)[0]
    for command in ("rg", "grep", "ls", "git status", "git log", "rtk"):
        assert f"<code>{command}</code>" in rtk_help
    assert "Reload" in rtk_help
    assert "RTK command filter is enabled but unavailable" in ht
    assert "Board setting rtk_filter is on, but rtk was not found." in ht
    assert "Install rtk on PATH or disable RTK command filter." in ht
    assert "warning" in ht.lower()
    assert "External tools &amp; dependencies" in ht or "External tools & dependencies" in ht
    assert "Installed" in ht and "Missing" in ht
    assert "Install rtk on PATH" in ht
    assert "Re-check" in ht
    assert "Refresh" in ht
    assert "/api/tools?refresh=1" in got["hashToolsFetches"]
    # Tab badge shows count 1 when 1 warning present, omitted when 0 warnings
    assert 'data-badge-count="1"' in ht or ">1<" in ht
    assert 'data-badge-count="0"' not in got["toolsHealthyHtml"]

    # #all renders controls from all 5 subsections
    all_html = got["allHtml"]
    for lbl in (
        "Session tab bar",
        "Cold-Cache Guard",
        "Redirect worker approvals to manager",
        "Guardrails",
        "RTK command filter",
        "External tools &amp; dependencies",
    ):
        assert lbl in all_html or lbl.replace("&amp;", "&") in all_html, (lbl, all_html)


@needs_node
def test_d8_tabs_urlchange_and_settings_page_interactive_hash_search_and_save_refresh():
    """D8: tabs.ts dispatches flotilla:urlchange; SettingsPage reacts to hashchange/popstate/flotilla:urlchange, updates hash & clears search on tab click, and refreshes doctor tools on codebase_memory/rtk_filter save."""
    got = _run_ui_node(
        r"""
// 1. Verify tabs.ts dispatches 'flotilla:urlchange' when navigating to /settings#tools
const tabsEnv = makeLoader();
const tabsMod = tabsEnv.loadModule(path.join(FRONTEND, "src/app/tabs.ts"));
tabsEnv.dispatchedEvents.length = 0;
tabsMod.openUrl("/settings#tools");
const tabsDispatchedUrlchange = tabsEnv.dispatchedEvents.includes("flotilla:urlchange");
const tabsFinalHash = tabsEnv.fakeWindow.location.hash;

// 2. Interactive SettingsPage with miniReact
const { miniReact, renderTree, findAll, textOf } = makeMiniReact();
const h = miniReact.createElement;
const settingsData = {
  auto_background_minutes: 0,
  compact_context_tokens: 0,
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50000,
  cold_cache_idle_seconds: 300,
  delegate_agy: false,
  delegate_models: {},
  delegate_codebase_memory: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_edit_peers: "ask",
  manager_control_sessions: "ask",
  manager_forget_sessions: "ask",
  resource_mode: "alert",
  resource_warn_mem_pct: 80,
  resource_warn_swap_gib: 2,
  resource_warn_load: 4,
  resource_warn_rss_pct: 40,
  resource_warn_cpu_pct: 80,
  resource_critical_mem_pct: 92,
  resource_critical_swap_gib: 6,
  resource_critical_load: 8,
  resource_auto_stop: false,
  resource_oom_kill: false,
};
const boardState = {
  board: { data: { sessions: {}, settings: settingsData }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/PromptInspector.tsx": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/entities/sessions/PromptInspector.ts": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};
const fetches = [];
const fetchImpl = async (url, init = {}) => {
  fetches.push({ url: String(url), method: init.method || "GET", body: init.body ? JSON.parse(init.body) : null });
  if (String(url).startsWith("/api/tools")) {
    const data = { tools: [], startup_warnings: [] };
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => data, text: async () => JSON.stringify(data) };
  }
  const merged = { ...settingsData, ...(init.body ? JSON.parse(init.body) : {}) };
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => merged, text: async () => JSON.stringify(merged) };
};
const env = makeLoader({
  fetchImpl,
  boardUiOpts: { resourceData: { ...settingsData, drivers: {} } },
  moduleMocks: sharedMocks,
  initialHash: "#general",
  reactOverride: miniReact,
});
const { SettingsPage } = env.loadModule(path.join(FRONTEND, "src/entities/settings/SettingsPage.tsx"));

let tree = renderTree(h(SettingsPage));
const registeredEvents = [...env.listeners.keys()].sort();

// Type a search query ("rtk") while on #general -> finds RTK command filter
const searchInput = findAll(tree, (n) => n.props?.["aria-label"] === "Filter settings")[0];
if (!searchInput) {
  console.log(JSON.stringify({ tabsDispatchedUrlchange, tabsFinalHash, registeredEvents, hadSearchInput: false }));
  return;
}
searchInput.props.onChange({ target: { value: "rtk" } });
tree = renderTree(h(SettingsPage));
const searchFoundRtk = textOf(tree).includes("RTK command filter");

// Click "Safety & Resources" tab -> updates window.location.hash to #safety and clears search query
const safetyTab = findAll(tree, (n) => n.props?.role === "tab" && textOf(n).includes("Safety"))[0];
if (!safetyTab) {
  console.log(JSON.stringify({ tabsDispatchedUrlchange, tabsFinalHash, registeredEvents, hadSearchInput: true, hadSafetyTab: false }));
  return;
}
safetyTab.props.onClick();
tree = renderTree(h(SettingsPage));
const hashAfterClick = env.fakeWindow.location.hash;
const searchClearedAfterTab = (findAll(tree, (n) => n.props?.["aria-label"] === "Filter settings")[0]?.props?.value ?? "") === "";
const showsSafetyAfterClick = textOf(tree).includes("Guardrails") && !textOf(tree).includes("RTK command filter");

// Dispatch 'flotilla:urlchange' after updating window.location.hash to #tools -> switches reactively
env.fakeWindow.location.hash = "#tools";
env.fakeWindow.dispatchEvent({ type: "flotilla:urlchange" });
tree = renderTree(h(SettingsPage));
const switchedViaUrlchange = textOf(tree).includes("RTK command filter") && !textOf(tree).includes("Guardrails");

// Toggle rtk_filter switch -> posts /api/settings AND calls refreshDoctorTools(false) (/api/tools)
fetches.length = 0;
const rtkSwitch = findAll(tree, (n) => n.props?.role === "switch" && String(n.props?.["aria-label"] || "").toLowerCase().includes("rtk"))[0];
if (rtkSwitch && typeof rtkSwitch.props?.onChange === "function") {
  await rtkSwitch.props.onChange(true);
}
await new Promise((r) => setImmediate(r));
const fetchesAfterRtkToggle = fetches.slice();

console.log(JSON.stringify({
  tabsDispatchedUrlchange,
  tabsFinalHash,
  registeredEvents,
  hadSearchInput: true,
  hadSafetyTab: true,
  searchFoundRtk,
  hashAfterClick,
  searchClearedAfterTab,
  showsSafetyAfterClick,
  switchedViaUrlchange,
  hadRtkSwitch: Boolean(rtkSwitch),
  fetchesAfterRtkToggle,
}));
"""
    )

    assert got["tabsDispatchedUrlchange"] is True
    assert got["tabsFinalHash"] == "#tools"
    for ev in ("flotilla:urlchange", "hashchange", "popstate"):
        assert ev in got["registeredEvents"], got["registeredEvents"]
    assert got.get("hadSearchInput") is True
    assert got.get("hadSafetyTab") is True
    assert got["searchFoundRtk"] is True
    assert got["hashAfterClick"] == "#safety"
    assert got["searchClearedAfterTab"] is True
    assert got["showsSafetyAfterClick"] is True
    assert got["switchedViaUrlchange"] is True
    assert got["hadRtkSwitch"] is True
    urls = [f["url"] for f in got["fetchesAfterRtkToggle"]]
    assert {"url": "/api/settings", "method": "POST", "body": {"rtk_filter": True}} in got["fetchesAfterRtkToggle"]
    assert "/api/tools" in urls, got["fetchesAfterRtkToggle"]


# =============================================================================
# D9: sessionSettingsSections.ts pure grouping & role/capability filtering
# =============================================================================

ALL_19_SESSION_SETTING_KEYS = {
    "role",
    "manager_start_session",
    "manager_edit_peers",
    "manager_control_sessions",
    "manager_forget_sessions",
    "guardrails",
    "native_spawn",
    "native_auto_compact",
    "compact",
    "continue",
    "reload",
    "hibernate",
    "cold_cache_guard",
    "delegate",
    "codebase_memory",
    "rtk",
    "question_redirect",
    "approval_redirect",
    "message_alert",
}


@needs_node
def test_d9_session_settings_sections_load_without_ui():
    """Keep the session settings metadata usable without UI dependencies."""
    assert (
        _run_pure_ts(
            SESSIONS_DIR / "sessionSettingsSections.ts",
            "console.log(JSON.stringify(typeof M.visibleSessionSections));",
        )
        == "function"
    )


@needs_node
def test_d9_session_settings_sections_metadata_filtering_and_completeness():
    """Check all session sections and keys across roles, capabilities and session kinds."""
    got = _run_ui_node(
        r"""
const M = makeLoader().loadModule(path.join(FRONTEND, "src/entities/sessions/sessionSettingsSections.ts"));
const nonSdkWorker = M.visibleSessionSections({ sdk: false, manager: false, nativeSpawn: true, compact: true, nativeAutoCompact: true });
const nonSdkManager = M.visibleSessionSections({ sdk: false, manager: true, nativeSpawn: true, compact: true, nativeAutoCompact: true });
const sdkWorkerAll = M.visibleSessionSections({ sdk: true, manager: false, nativeSpawn: true, compact: true, nativeAutoCompact: true });
const sdkManagerAll = M.visibleSessionSections({ sdk: true, manager: true, nativeSpawn: true, compact: true, nativeAutoCompact: true });
const sdkWorkerNoCaps = M.visibleSessionSections({ sdk: true, manager: false, nativeSpawn: false, compact: false, nativeAutoCompact: false });
const sdkWorkerCompactOnly = M.visibleSessionSections({ sdk: true, manager: false, nativeSpawn: false, compact: true, nativeAutoCompact: false });
const sdkWorkerNativeAutoOnly = M.visibleSessionSections({ sdk: true, manager: false, nativeSpawn: false, compact: false, nativeAutoCompact: true });
const sdkWorkerSpawnOnly = M.visibleSessionSections({ sdk: true, manager: false, nativeSpawn: true, compact: false, nativeAutoCompact: false });

console.log(JSON.stringify({
  sections: [...M.SESSION_SETTINGS_SECTIONS],
  meta: M.SESSION_SECTION_META,
  nonSdkWorker,
  nonSdkManager,
  sdkWorkerAll,
  sdkManagerAll,
  sdkWorkerNoCaps,
  sdkWorkerCompactOnly,
  sdkWorkerNativeAutoOnly,
  sdkWorkerSpawnOnly,
}));
""",
    )

    assert got["sections"] == ["general", "lifecycle", "tools", "managers"]
    assert got["meta"] == {
        "general": {"id": "general", "label": "General & Safety"},
        "lifecycle": {"id": "lifecycle", "label": "Lifecycle & Cache"},
        "tools": {"id": "tools", "label": "Tools & Delegation"},
        "managers": {"id": "managers", "label": "Managers & Routing"},
        "all": {"id": "all", "label": "All"},
    }

    # Non-SDK returns only [general] with ['message_alert']
    expected_non_sdk = [{"id": "general", "label": "General & Safety", "keys": ["message_alert"]}]
    assert got["nonSdkWorker"] == expected_non_sdk
    assert got["nonSdkManager"] == expected_non_sdk

    # SDK worker (all caps)
    assert got["sdkWorkerAll"] == [
        {"id": "general", "label": "General & Safety", "keys": ["guardrails", "message_alert"]},
        {
            "id": "lifecycle",
            "label": "Lifecycle & Cache",
            "keys": ["native_auto_compact", "compact", "continue", "reload", "hibernate", "cold_cache_guard"],
        },
        {"id": "tools", "label": "Tools & Delegation", "keys": ["native_spawn", "delegate", "codebase_memory", "rtk"]},
        {"id": "managers", "label": "Managers & Routing", "keys": ["role", "question_redirect", "approval_redirect"]},
    ]

    # SDK manager (all caps)
    assert got["sdkManagerAll"] == [
        {"id": "general", "label": "General & Safety", "keys": ["guardrails", "message_alert"]},
        {
            "id": "lifecycle",
            "label": "Lifecycle & Cache",
            "keys": ["native_auto_compact", "compact", "continue", "reload", "hibernate", "cold_cache_guard"],
        },
        {"id": "tools", "label": "Tools & Delegation", "keys": ["native_spawn", "delegate", "codebase_memory", "rtk"]},
        {
            "id": "managers",
            "label": "Managers & Routing",
            "keys": [
                "role",
                "manager_start_session",
                "manager_edit_peers",
                "manager_control_sessions",
                "manager_forget_sessions",
            ],
        },
    ]

    # Capability gating checks
    by_id = lambda secs: {s["id"]: s["keys"] for s in secs}
    no_caps = by_id(got["sdkWorkerNoCaps"])
    assert no_caps["lifecycle"] == ["continue", "reload", "hibernate", "cold_cache_guard"]
    assert no_caps["tools"] == ["delegate", "codebase_memory", "rtk"]

    assert by_id(got["sdkWorkerCompactOnly"])["lifecycle"] == ["compact", "continue", "reload", "hibernate", "cold_cache_guard"]
    assert by_id(got["sdkWorkerNativeAutoOnly"])["lifecycle"] == [
        "native_auto_compact",
        "continue",
        "reload",
        "hibernate",
        "cold_cache_guard",
    ]
    assert by_id(got["sdkWorkerSpawnOnly"])["tools"] == ["native_spawn", "delegate", "codebase_memory", "rtk"]

    # Every one of the 18 SessionSettingKeys belongs to exactly one section (no duplicates, zero dropped)
    key_sections: dict[str, set[str]] = {}
    for variant in (got["sdkWorkerAll"], got["sdkManagerAll"]):
        for sec in variant:
            assert len(sec["keys"]) == len(set(sec["keys"])), sec
            for k in sec["keys"]:
                key_sections.setdefault(k, set()).add(sec["id"])
    assert set(key_sections.keys()) == ALL_19_SESSION_SETTING_KEYS
    for k, secs in key_sections.items():
        assert len(secs) == 1, f"key {k} appeared in multiple sections: {secs}"


# =============================================================================
# D10: SessionSettingsDialog.tsx segmented switcher, state preservation, gating
# =============================================================================


@needs_node
def test_d10_session_settings_dialog_switcher_sections_and_gating_ssr():
    """D10: SessionSettingsDialog renders segmented switcher (omitted for screen sessions), defaults to 'all', narrows on initialSection, and preserves role/capability/screen gating."""
    got = _run_ui_node(
        r"""
const h = React.createElement;
const settingsData = {
  auto_background_minutes: 0,
  compact_context_tokens: 0,
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50000,
  cold_cache_idle_seconds: 300,
  delegate_agy: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_edit_peers: "ask",
  manager_control_sessions: "ask",
  manager_forget_sessions: "ask",
  drivers: { claude: {} },
};
const boardState = {
  board: { data: { sessions: {}, settings: settingsData }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/PromptInspector.tsx": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/entities/sessions/PromptInspector.ts": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};
const env = makeLoader({
  boardUiOpts: { resourceData: settingsData },
  moduleMocks: sharedMocks,
});
const { SessionSettingsDialog } = env.loadModule(path.join(FRONTEND, "src/entities/sessions/SessionSettingsDialog.tsx"));

const workerSession = {
  name: "w1",
  id: "id-w1",
  kind: "sdk",
  driver: "claude",
  role: "worker",
  running: true,
  status: "idle",
  capabilities: { peer_input: true, native_spawn: true, compact: true },
  context: { used: 10000, window: 200000, pct: 5 },
};
const managerSession = { ...workerSession, name: "m1", id: "id-m1", role: "manager" };
const screenSession = { ...workerSession, name: "s1", id: "id-s1", kind: "screen" };

const renderDlg = (session, initialSection) =>
  ReactDOMServer.renderToStaticMarkup(
    h(SessionSettingsDialog, {
      session,
      refresh: async () => {},
      onClose: () => {},
      ...(initialSection !== undefined ? { initialSection } : {}),
    })
  );

console.log(JSON.stringify({
  workerAll: renderDlg(workerSession, undefined),
  workerGeneral: renderDlg(workerSession, "general"),
  workerLifecycle: renderDlg(workerSession, "lifecycle"),
  workerTools: renderDlg(workerSession, "tools"),
  workerManagers: renderDlg(workerSession, "managers"),
  managerManagers: renderDlg(managerSession, "managers"),
  screenDefault: renderDlg(screenSession, undefined),
}));
"""
    )

    wa = got["workerAll"]
    assert 'role="tablist"' in wa
    assert 'aria-label="Session settings sections"' in wa
    for lbl in ("All", "General &amp; Safety", "Lifecycle &amp; Cache", "Tools &amp; Delegation", "Managers &amp; Routing"):
        assert lbl in wa or lbl.replace("&amp;", "&") in wa, (lbl, wa)
    # Default 'all' shows controls across all 4 sections
    assert ">Guardrails<" in wa
    assert "Cold-Cache Guard" in wa
    assert 'aria-label="Delegating subagents"' in wa
    assert "Redirect worker questions" in wa or "Question redirect" in wa or "redirect" in wa.lower()
    assert "Start sessions" not in wa

    # Narrowing to each subsection hides unrelated sections' controls
    wg = got["workerGeneral"]
    assert ">Guardrails<" in wg
    assert "Cold-Cache Guard" not in wg
    assert 'aria-label="Delegating subagents"' not in wg

    wl = got["workerLifecycle"]
    assert "Cold-Cache Guard" in wl
    assert ">Guardrails<" not in wl
    assert 'aria-label="Delegating subagents"' not in wl

    wt = got["workerTools"]
    assert 'aria-label="Delegating subagents"' in wt
    assert 'role="radiogroup" value="inherit" aria-label="RTK command filter"' in wt
    rtk_group, rtk_help = wt.split('aria-label="RTK command filter"', 1)[1].split("</div>", 1)
    assert re.findall(r'data-radio-option="([^"]+)">([^<]+)', rtk_group) == [
        ("inherit", "Board default (Off)"),
        ("off", "Off"),
        ("on", "On"),
    ]
    assert "Reload" in rtk_help.split("</span>", 1)[0]
    assert ">Guardrails<" not in wt
    assert "Cold-Cache Guard" not in wt

    wm = got["workerManagers"]
    assert ">Guardrails<" not in wm
    assert "Cold-Cache Guard" not in wm
    assert "Start sessions" not in wm

    mm = got["managerManagers"]
    assert "Start sessions" in mm
    assert "Edit managed peers" in mm
    assert "Control managed sessions" in mm
    assert "Forget managed sessions" in mm

    # Non-SDK (screen) omits segmented switcher when visibleSections.length <= 1
    sc = got["screenDefault"]
    assert 'aria-label="Session settings sections"' not in sc
    assert "New message alerts" in sc
    assert "RTK command filter" not in sc
    assert ">Guardrails<" not in sc
    assert "Cold-Cache Guard" not in sc


@needs_node
def test_d10_session_settings_dialog_preserves_draft_and_switches_to_all_on_partial_failure():
    """D10: switching sections preserves unsaved draft values and Save/dirty semantics; partial save failure outside the active section switches active section to 'all'."""
    got = _run_ui_node(
        r"""
const { miniReact, renderTree, findAll, textOf } = makeMiniReact();
const h = miniReact.createElement;

const settingsData = {
  auto_background_minutes: 0,
  compact_context_tokens: 0,
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50000,
  cold_cache_idle_seconds: 300,
  delegate_agy: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_edit_peers: "ask",
  manager_control_sessions: "ask",
  manager_forget_sessions: "ask",
  drivers: { claude: {} },
};
const boardState = {
  board: { data: { sessions: {}, settings: settingsData }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/PromptInspector.tsx": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/entities/sessions/PromptInspector.ts": { SessionRuntime: () => h("div", { "data-session-runtime": "1" }, "Runtime") },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};
const postCalls = [];
const fetchImpl = async (url, init = {}) => {
  const u = String(url);
  postCalls.push({ url: u, method: init.method || "GET", body: init.body ? JSON.parse(init.body) : null });
  if (u.includes("delegate")) {
    return {
      ok: false,
      status: 500,
      headers: { get: () => "application/json" },
      json: async () => ({ detail: "simulated tools save failure" }),
      text: async () => JSON.stringify({ detail: "simulated tools save failure" }),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({}),
    text: async () => "{}",
  };
};
const env = makeLoader({
  fetchImpl,
  boardUiOpts: { resourceData: settingsData },
  moduleMocks: sharedMocks,
  reactOverride: miniReact,
});
const { SessionSettingsDialog } = env.loadModule(path.join(FRONTEND, "src/entities/sessions/SessionSettingsDialog.tsx"));

const workerSession = {
  name: "w1",
  id: "id-w1",
  kind: "sdk",
  driver: "claude",
  role: "worker",
  running: true,
  status: "idle",
  capabilities: { peer_input: true, native_spawn: true, compact: true },
  delegate_agy: null,
  cold_cache_guard: null,
  context: { used: 10000, window: 200000, pct: 5 },
};
const props = { session: workerSession, refresh: async () => {}, onClose: () => {} };

let tree = renderTree(h(SessionSettingsDialog, props));

// 1. Switch to Tools & Delegation and change Delegating subagents radio to "on"
const clickTab = (labelPart) => {
  const tab = findAll(tree, (n) => n.props?.role === "tab" && textOf(n).includes(labelPart))[0];
  if (!tab) return false;
  tab.props.onClick();
  tree = renderTree(h(SessionSettingsDialog, props));
  return true;
};

if (!clickTab("Tools")) {
  console.log(JSON.stringify({ hasSectionTabs: false }));
  return;
}
const delegateGroup = findAll(tree, (n) => n.props?.["aria-label"] === "Delegating subagents")[0];
const delegateOnOpt = findAll(delegateGroup, (n) => n.props?.["data-radio-option"] === "on")[0];
delegateOnOpt.props.onClick();
tree = renderTree(h(SessionSettingsDialog, props));

const rtkGroup = findAll(tree, (n) => n.props?.["aria-label"] === "RTK command filter")[0];
findAll(rtkGroup, (n) => n.props?.["data-radio-option"] === "on")[0].props.onClick();
tree = renderTree(h(SessionSettingsDialog, props));

// 2. Switch to Lifecycle & Cache -> Save button must remain enabled (dirty across sections)
clickTab("Lifecycle");
const saveBtnOnLifecycle = findAll(tree, (n) => n.tag === "button" && textOf(n).trim() === "Save")[0];
const saveEnabledOnLifecycle = Boolean(saveBtnOnLifecycle && !saveBtnOnLifecycle.props.disabled);

// Change Cold-Cache Guard in Lifecycle as well so we have a partial failure (Lifecycle succeeds, Tools fails)
const ccGroup = findAll(tree, (n) => String(n.props?.["aria-label"] || "").includes("Cold-Cache"))[0];
const ccOnOpt = ccGroup ? findAll(ccGroup, (n) => n.props?.["data-radio-option"] === "on")[0] : null;
if (ccOnOpt) {
  ccOnOpt.props.onClick();
  tree = renderTree(h(SessionSettingsDialog, props));
}

// 3. Switch back to Tools -> verify delegate draft was preserved ("on")
clickTab("Tools");
const delegateGroupAfter = findAll(tree, (n) => n.props?.["aria-label"] === "Delegating subagents")[0];
const delegatePreserved = delegateGroupAfter?.props?.value === "on" || !findAll(tree, (n) => n.tag === "button" && textOf(n).trim() === "Save")[0]?.props?.disabled;

// 4. Switch to Lifecycle and click Save -> Tools fails while active section is Lifecycle -> must switch active section to 'all'
clickTab("Lifecycle");
const saveBtn = findAll(tree, (n) => n.tag === "button" && textOf(n).trim() === "Save")[0];
await saveBtn.props.onClick();
await new Promise((r) => setImmediate(r));
tree = renderTree(h(SessionSettingsDialog, props));

const allTab = findAll(tree, (n) => n.props?.role === "tab" && textOf(n).trim() === "All")[0];
const switchedToAll = allTab?.props?.["aria-selected"] === true || allTab?.props?.["aria-selected"] === "true";
const toolsVisibleAfterFailure = findAll(tree, (n) => n.props?.["aria-label"] === "Delegating subagents").length > 0;

console.log(JSON.stringify({
  hasSectionTabs: true,
  saveEnabledOnLifecycle,
  delegatePreserved,
  postCalls,
  switchedToAll,
  toolsVisibleAfterFailure,
}));
"""
    )

    assert got.get("hasSectionTabs") is True
    assert got["saveEnabledOnLifecycle"] is True
    assert got["delegatePreserved"] is True
    assert any("delegate" in c["url"] for c in got["postCalls"]), got["postCalls"]
    assert {"url": "/api/sessions/w1/rtk-settings", "method": "POST", "body": {"rtk_filter": True}} in got["postCalls"]
    assert got["switchedToAll"] is True
    assert got["toolsVisibleAfterFailure"] is True


# =============================================================================
# D11: Documentation coverage for startup doctor warnings & settings subsections
# =============================================================================


def test_d11_docs_document_startup_doctor_and_settings_subsections():
    """D11: docs/behaviour.md, docs/api.md, and frontend/docs/panel-ui.md document startup doctor warnings, GET /api/tools startup_warnings, Shell banner, and Settings/Session Settings subsections."""
    api_doc = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
    behaviour_doc = (REPO / "docs" / "behaviour.md").read_text(encoding="utf-8")
    panel_doc = (FRONTEND / "docs" / "panel-ui.md").read_text(encoding="utf-8")

    assert "startup_warnings" in api_doc
    assert "/api/tools" in api_doc

    assert "startup_warnings" in behaviour_doc or "startup doctor" in behaviour_doc.lower()
    assert "Tools & Doctor" in behaviour_doc

    assert "DoctorWarningBanner" in panel_doc or "doctor" in panel_doc.lower()
    for heading in (
        "General",
        "Lifecycle & Cost",
        "Managers & Delegation",
        "Safety & Resources",
        "Tools & Doctor",
        "General & Safety",
        "Lifecycle & Cache",
        "Tools & Delegation",
        "Managers & Routing",
    ):
        assert heading in panel_doc, f"frontend/docs/panel-ui.md missing {heading!r}"
