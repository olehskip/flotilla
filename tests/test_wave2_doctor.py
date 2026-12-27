"""Tests for specs/backend-ops-wave2.md (D9-D12): external tools probing, GET /api/tools, flotilla doctor, and Settings UI."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import REPO
from node_runner import run_node_eval
from test_overdue_actions import _make_app
from test_sessions_table import TS_DIR
from test_starred import AUTH
from test_ui_polish import FRONTEND, NODE_LOADER

from flotilla.infra import doctor

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

EXPECTED_ORDER = [
    ("git", "required"),
    ("claude", "driver"),
    ("codex", "driver"),
    ("agy", "driver"),
    ("opencode", "driver"),
    ("codebase-memory-mcp", "optional"),
    ("rtk", "optional"),
    ("docker", "optional"),
]

TOOL_KEYS = {"name", "category", "available", "path", "version", "install_hint"}


def _make_exe(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FLOTILLA_CODEBASE_MEMORY_BIN", "FLOTILLA_RTK_BIN", "FLOTILLA_DOCKER", "FLOTILLA_RTK_FILTER")
    }
    if extra:
        env.update(extra)
    return env


# ---- D9: probe_tools accuracy, version parsing, env overrides, shim stripping, async concurrency


def test_d9_probe_tools_canonical_order_versions_missing_and_edge_cases(tmp_path):
    """D9: probe_tools returns all 8 tools in canonical order with exact schema, stdout/stderr/truncated/error/empty/timeout version handling, and missing entries."""
    fakebin = tmp_path / "fakebin"
    # stdout with leading blank line and multiple lines -> first non-empty stripped line (git via stderr too)
    _make_exe(fakebin, "git", 'printf "\\n   git version 2.43.0   \\nsecond line\\n" >&2')
    # long version line > 120 chars -> capped to <= 120 chars
    _make_exe(fakebin, "claude", 'printf "claude %s\\n" "' + ("v" * 200) + '"')
    # non-zero exit code -> available=True, version=None
    _make_exe(fakebin, "codex", 'printf "codex broken\\n"; exit 1')
    # empty output -> available=True, version=None
    _make_exe(fakebin, "agy", "exit 0")
    # timeout -> available=True, version=None
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    _make_exe(fakebin, "opencode", f"{sleep_bin} 2; echo opencode 1.0")
    # leave codebase-memory-mcp, rtk, docker missing from fakebin

    tools = doctor.probe_tools(path=str(fakebin), env=_clean_env(), timeout=0.15)
    assert [(t["name"], t["category"]) for t in tools] == EXPECTED_ORDER
    for entry in tools:
        assert set(entry.keys()) == TOOL_KEYS, entry
        assert isinstance(entry["install_hint"], str) and entry["install_hint"].strip(), entry

    by_name = {t["name"]: t for t in tools}

    assert by_name["git"]["available"] is True
    assert Path(by_name["git"]["path"]).resolve() == (fakebin / "git").resolve()
    assert by_name["git"]["version"] == "git version 2.43.0"

    assert by_name["claude"]["available"] is True
    assert by_name["claude"]["version"] is not None
    assert len(by_name["claude"]["version"]) <= 120
    assert by_name["claude"]["version"].startswith("claude ")

    assert by_name["codex"]["available"] is True
    assert by_name["codex"]["version"] is None

    assert by_name["agy"]["available"] is True
    assert by_name["agy"]["version"] is None

    assert by_name["opencode"]["available"] is True
    assert by_name["opencode"]["version"] is None

    for missing in ("codebase-memory-mcp", "rtk", "docker"):
        assert by_name[missing]["available"] is False, by_name[missing]
        assert by_name[missing]["path"] is None
        assert by_name[missing]["version"] is None
        assert by_name[missing]["install_hint"].strip()


def test_d9_probe_tools_respects_env_overrides_and_strips_flotilla_shims(tmp_path):
    """D9: respects FLOTILLA_CODEBASE_MEMORY_BIN, FLOTILLA_RTK_BIN (empty => unavailable), FLOTILLA_DOCKER, and strips <REPO>/bin and <REPO>/bin/rtk."""
    fakebin = tmp_path / "fakebin"
    custom = tmp_path / "custom"
    _make_exe(fakebin, "git", 'echo "host-git 2.99.0"')
    _make_exe(fakebin, "docker", 'echo "host-docker 27.1.0"')
    _make_exe(fakebin, "codebase-memory-mcp", 'echo "cbm-on-path 1.0"')
    _make_exe(fakebin, "rtk", 'echo "rtk-on-path 0.5"')

    custom_cbm = _make_exe(custom, "my-cbm", 'echo "custom-cbm 2.0"')
    custom_rtk = _make_exe(custom, "my-rtk", 'echo "custom-rtk 0.9"')
    custom_docker = _make_exe(custom, "my-docker", 'echo "custom-docker 28.0"')

    # 1. Prepend <REPO>/bin and <REPO>/bin/rtk before fakebin -> must resolve host fakebin, never shims
    shimmed_path = os.pathsep.join([str(REPO / "bin" / "rtk"), str(REPO / "bin"), str(fakebin)])
    tools = doctor.probe_tools(path=shimmed_path, env=_clean_env())
    by_name = {t["name"]: t for t in tools}
    assert Path(by_name["git"]["path"]).resolve() == (fakebin / "git").resolve()
    assert by_name["git"]["version"] == "host-git 2.99.0"
    assert Path(by_name["docker"]["path"]).resolve() == (fakebin / "docker").resolve()
    assert by_name["docker"]["version"] == "host-docker 27.1.0"

    # 2. Empty string env overrides disable codebase-memory-mcp and rtk even when on PATH
    disabled_env = _clean_env({"FLOTILLA_CODEBASE_MEMORY_BIN": "", "FLOTILLA_RTK_BIN": ""})
    tools_disabled = doctor.probe_tools(path=str(fakebin), env=disabled_env)
    by_dis = {t["name"]: t for t in tools_disabled}
    assert by_dis["codebase-memory-mcp"]["available"] is False
    assert by_dis["codebase-memory-mcp"]["path"] is None
    assert by_dis["rtk"]["available"] is False
    assert by_dis["rtk"]["path"] is None

    # 3. Explicit path env overrides resolve to custom binaries
    override_env = _clean_env(
        {
            "FLOTILLA_CODEBASE_MEMORY_BIN": str(custom_cbm),
            "FLOTILLA_RTK_BIN": str(custom_rtk),
            "FLOTILLA_DOCKER": str(custom_docker),
        }
    )
    tools_over = doctor.probe_tools(path=str(fakebin), env=override_env)
    by_over = {t["name"]: t for t in tools_over}
    assert Path(by_over["codebase-memory-mcp"]["path"]).resolve() == custom_cbm.resolve()
    assert by_over["codebase-memory-mcp"]["version"] == "custom-cbm 2.0"
    assert Path(by_over["rtk"]["path"]).resolve() == custom_rtk.resolve()
    assert by_over["rtk"]["version"] == "custom-rtk 0.9"
    assert Path(by_over["docker"]["path"]).resolve() == custom_docker.resolve()
    assert by_over["docker"]["version"] == "custom-docker 28.0"


def test_d9_probe_tools_async_runs_concurrently(tmp_path):
    """D9: probe_tools_async probes all 8 tools concurrently without serializing their timeouts."""
    fakebin = tmp_path / "fakebin"
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    for name, _ in EXPECTED_ORDER:
        _make_exe(fakebin, name, f'{sleep_bin} 0.15; echo "{name} 1.0"')

    t0 = time.monotonic()
    tools = asyncio.run(doctor.probe_tools_async(path=str(fakebin), env=_clean_env(), timeout=2.0))
    elapsed = time.monotonic() - t0
    assert len(tools) == 8
    assert all(t["available"] and t["version"] == f"{t['name']} 1.0" for t in tools)
    # 8 tools * 0.15s = 1.20s serial; concurrent should finish well under 1.0s
    assert elapsed < 1.0, f"expected concurrent async probe, took {elapsed:.2f}s"


# ---- D10: GET /api/tools endpoint, auth, caching, refresh, and /api/board isolation


def test_d10_api_tools_auth_caching_refresh_and_board_no_probe(tmp_path, monkeypatch):
    """D10: GET /api/tools requires auth, caches for 60s, refreshes on refresh=1/true and env change; GET /api/board does not probe."""
    fakebin = tmp_path / "fakebin"
    counter = tmp_path / "git_calls.txt"
    _make_exe(fakebin, "git", f'echo hit >> "{counter}"; echo "git 2.44.0"')
    monkeypatch.setenv("PATH", str(fakebin))
    monkeypatch.delenv("FLOTILLA_CODEBASE_MEMORY_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_RTK_BIN", raising=False)
    monkeypatch.delenv("FLOTILLA_DOCKER", raising=False)

    _, client, _ = _make_app(tmp_path, monkeypatch)

    # Unauthenticated -> 401
    r_unauth = client.get("/api/tools")
    assert r_unauth.status_code == 401

    # GET /api/board must NOT run --version subprocesses
    r_board = client.get("/api/board", auth=AUTH)
    assert r_board.status_code == 200
    assert not counter.exists(), "GET /api/board should not invoke tool --version probes"

    # First authenticated GET /api/tools probes once
    r1 = client.get("/api/tools", auth=AUTH)
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert "tools" in body1 and len(body1["tools"]) == 8
    assert [(t["name"], t["category"]) for t in body1["tools"]] == EXPECTED_ORDER
    assert len(counter.read_text().splitlines()) == 1

    # Second call within TTL returns cached result without spawning subprocesses
    r2 = client.get("/api/tools", auth=AUTH)
    assert r2.status_code == 200
    assert r2.json() == body1
    assert len(counter.read_text().splitlines()) == 1

    # ?refresh=1 forces fresh probe
    r3 = client.get("/api/tools?refresh=1", auth=AUTH)
    assert r3.status_code == 200
    assert len(counter.read_text().splitlines()) == 2

    # ?refresh=true forces fresh probe
    r4 = client.get("/api/tools?refresh=true", auth=AUTH)
    assert r4.status_code == 200
    assert len(counter.read_text().splitlines()) == 3

    # Changing override env invalidates cache key and re-probes
    monkeypatch.setenv("FLOTILLA_RTK_BIN", "")
    r5 = client.get("/api/tools", auth=AUTH)
    assert r5.status_code == 200
    assert len(counter.read_text().splitlines()) == 4


# ---- D11: flotilla doctor CLI (offline, text & --json, exit codes, FLOTILLA_NAME allowed)


def test_d11_doctor_helpers_ok_and_format_report():
    """D11: doctor_ok requires only git; format_doctor_report lists all 8 tools with status, category, version/-, path/hint."""
    sample = [
        {
            "name": name,
            "category": cat,
            "available": cat == "required",
            "path": f"/usr/bin/{name}" if cat == "required" else None,
            "version": f"{name} 1.2.3" if name == "git" else None,
            "install_hint": f"install {name}",
        }
        for name, cat in EXPECTED_ORDER
    ]
    assert doctor.doctor_ok(sample) is True

    report = doctor.format_doctor_report(sample)
    for entry in sample:
        line = next((ln for ln in report.splitlines() if entry["name"] in ln), None)
        assert line is not None, (entry["name"], report)
        assert entry["category"] in line, line
        if entry["available"]:
            assert "OK" in line, line
            assert entry["path"] in line, line
            assert (entry["version"] or "-") in line, line
        else:
            assert "MISSING" in line, line
            assert entry["install_hint"] in line, line

    # Missing git -> doctor_ok False
    missing_git = [{**t, "available": False, "path": None} if t["name"] == "git" else t for t in sample]
    assert doctor.doctor_ok(missing_git) is False


def test_d11_cli_flotilla_doctor_offline_json_exit_codes_and_inside_session(tmp_path):
    """D11: flotilla doctor runs offline, prints 8 tools or JSON, exits 0 when git present (even without screen) else 1, works with FLOTILLA_NAME set."""
    ok_bin = tmp_path / "ok_bin"
    _make_exe(ok_bin, "git", 'echo "git version 2.43.0"')
    # Need sh on PATH for scripts, but avoid picking up host git/etc.: only ok_bin
    base_env = {
        "HOME": str(tmp_path / "home"),
        "FLOTILLA_HOME": str(tmp_path / "fhome"),
        "PATH": str(ok_bin),
        "PYTHONPATH": str(REPO),
        "FLOTILLA_NAME": "worker1",
    }

    r_text = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor"],
        env=base_env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_text.returncode == 0, (r_text.stdout, r_text.stderr)
    for name, _ in EXPECTED_ORDER:
        assert name in r_text.stdout, (name, r_text.stdout)
    assert "OK" in r_text.stdout and "MISSING" in r_text.stdout

    r_json = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env=base_env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_json.returncode == 0, (r_json.stdout, r_json.stderr)
    payload = json.loads(r_json.stdout)
    assert payload["ok"] is True
    assert [(t["name"], t["category"]) for t in payload["tools"]] == EXPECTED_ORDER

    # Missing required tool (git missing) -> exit 1 and ok=False
    bad_bin = tmp_path / "bad_bin"
    bad_bin.mkdir()
    bad_env = {**base_env, "PATH": str(bad_bin)}
    r_bad = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env=bad_env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_bad.returncode == 1, (r_bad.stdout, r_bad.stderr)
    bad_payload = json.loads(r_bad.stdout)
    assert bad_payload["ok"] is False
    assert next(t for t in bad_payload["tools"] if t["name"] == "git")["available"] is False


# ---- D12: Settings page External Tools section and frontend mock


def test_d12_frontend_settings_external_tools_sources_and_mock():
    """D12: model.ts exports ToolStatus & fetchTools; ExternalToolsSection.tsx renders tools & refresh; SettingsPage mounts it; mock.ts serves GET /api/tools."""
    settings_dir = FRONTEND / "src" / "entities" / "settings"
    model_ts = settings_dir / "model.ts"
    section_tsx = settings_dir / "ExternalToolsSection.tsx"
    page_tsx = settings_dir / "SettingsPage.tsx"
    mock_ts = FRONTEND / "dev" / "mock.ts"

    model_src = model_ts.read_text()
    assert "ToolStatus" in model_src
    assert "fetchTools" in model_src
    assert "/api/tools" in model_src

    assert section_tsx.is_file(), f"missing {section_tsx}"
    section_src = section_tsx.read_text()
    assert "External tools & dependencies" in section_src or "External tools &amp; dependencies" in section_src
    assert "Refresh" in section_src
    assert "Installed" in section_src and "Missing" in section_src
    assert "install_hint" in section_src

    page_src = page_tsx.read_text()
    assert "ExternalToolsSection" in page_src

    mock_src = mock_ts.read_text()
    assert "/api/tools" in mock_src


@needs_node
def test_d12_frontend_fetch_tools_and_component_via_node():
    """D12: fetchTools calls GET /api/tools and GET /api/tools?refresh=1; ExternalToolsSection is exported."""
    settings_dir = FRONTEND / "src" / "entities" / "settings"
    script = (
        f"const MODEL = {json.dumps(str(settings_dir / 'model.ts'))};\n"
        f"const SECTION = {json.dumps(str(settings_dir / 'ExternalToolsSection.tsx'))};\n"
        + NODE_LOADER
        + r"""
const seen = [];
const signals = [];
const sandbox = createTsSandbox({
  globals: {
    fetch: async (url, init) => {
      const request = new Request(new URL(url, "https://board.test"), init);
      signals.push(request.signal);
      seen.push({ url: String(url), method: request.method });
      return Response.json({ tools: [] });
    },
  },
});
const model = sandbox.loadTs(MODEL);
const section = sandbox.loadTs(SECTION);
const controller = new AbortController();
Promise.all([
  model.fetchTools(controller.signal),
  model.fetchTools(controller.signal, false),
  model.fetchTools(controller.signal, true),
]).then(() => {
  controller.abort();
  console.log(JSON.stringify({
    aborted: signals.map(signal => signal.aborted),
    seen,
    hasComponent: typeof section.ExternalToolsSection === "function",
  }));
});
"""
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got["hasComponent"] is True, got
    assert got["aborted"] == [True, True, True]
    assert got["seen"] == [
        {"url": "/api/tools", "method": "GET"},
        {"url": "/api/tools", "method": "GET"},
        {"url": "/api/tools?refresh=1", "method": "GET"},
    ], got
