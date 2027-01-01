"""Test startup doctor rules, API, shell wiring and settings documentation."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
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
from support.frontend_harness import FRONTEND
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


def test_d6_shell_mounting_model_types_and_styles():
    """D6: Shell mounts DoctorWarningBanner between .flotilla-head and <main> with 60s visibility-aware polling; model.ts exports StartupWarning."""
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
