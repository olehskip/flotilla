"""Tests for Wave 3 Part 1 (D1, D2, D4, D5): pytest speedup, sharding, and local FLOTILLA_PROGRESS overlay."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import conftest
from conftest import (
    REPO,
    _SHARED_MODULE_FIXTURES,
    _SHARED_SHARD_SIZE,
    _auto_num_workers,
    _load_local_progress_plugin,
)
from hypothesis import given, strategies as st

from flotilla.telemetry.runs import parse_progress_line

TESTS_DIR = Path(__file__).resolve().parent
DOCS_PROGRESS = REPO / "docs" / "local-pytest-progress.md"


def _clean_env(**extra: str) -> dict[str, str]:
    """Return an isolated subprocess environment without xdist or RTK wrappers."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_XDIST_")
        and k not in ("FLOTILLA_RTK_FILTER", "FLOTILLA_RUNNER_PID", "FLOTILLA_PYTEST_PROGRESS",
                      "FLOTILLA_PYTEST_PROGRESS_PLUGIN", "FLOTILLA_PYTEST_PROGRESS_INTERVAL",
                      "FLOTILLA_PROGRESS_FILE", "FLOTILLA_PYTEST_WORKERS")
    }
    env["PYTHONPATH"] = str(REPO)
    env.update(extra)
    return env


def _extract_progress_plugin(dest: Path) -> Path:
    """Extract the single fenced `# flotilla-local-pytest-progress` plugin source from docs/local-pytest-progress.md."""
    text = DOCS_PROGRESS.read_text()
    blocks = re.findall(r"```python\n(# flotilla-local-pytest-progress\n.*?)```", text, flags=re.DOTALL)
    assert len(blocks) == 1, f"expected 1 fenced # flotilla-local-pytest-progress block, found {len(blocks)}"
    plugin_path = dest / "pytest_flotilla_progress.py"
    plugin_path.write_text(blocks[0])
    return plugin_path


# ---- D1: Load-aware & capped xdist auto worker count


@pytest.mark.parametrize(
    ("cpu_count", "load_1m", "env_override", "expected"),
    [
        (64, 10.0, None, 16),
        (64, 70.0, None, 12),
        (64, 100.0, None, 8),
        (8, 2.0, None, 4),
        (8, 20.0, None, 4),
        (2, 0.5, None, 1),
        (1, 0.0, None, 1),
        (64, None, None, 16),
        (32, 32.0, None, 12),
        (32, 48.0, None, 8),
        (64, 100.0, "20", 20),
        (64, 10.0, "6", 6),
        (64, 10.0, "", 16),
        (64, 10.0, "0", 16),
        (64, 10.0, "-2", 16),
        (64, 10.0, "abc", 16),
    ],
)
def test_d1_auto_num_workers_examples_and_overrides(cpu_count, load_1m, env_override, expected):
    """D1: _auto_num_workers honours valid positive overrides, ignores invalid ones, and scales down under load."""
    assert _auto_num_workers(cpu_count, load_1m, env_override) == expected


@given(
    cpu_count=st.integers(min_value=1, max_value=256),
    load_a=st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
    load_b=st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
)
def test_d1_auto_num_workers_bounds_and_monotonicity_property(cpu_count, load_a, load_b):
    """D1: _auto_num_workers stays in [1, 16] without override and is monotonically non-increasing in load_1m."""
    lo, hi = sorted((load_a, load_b))
    w_lo = _auto_num_workers(cpu_count, lo, None)
    w_hi = _auto_num_workers(cpu_count, hi, None)
    assert 1 <= w_lo <= 16
    assert 1 <= w_hi <= 16
    assert w_hi <= w_lo


def test_d1_pytest_xdist_auto_num_workers_hook(monkeypatch):
    """D1: pytest_xdist_auto_num_workers reads FLOTILLA_PYTEST_WORKERS override and falls back to capped auto sizing."""
    assert hasattr(conftest, "pytest_xdist_auto_num_workers"), "missing pytest_xdist_auto_num_workers hook in conftest.py"
    hook = conftest.pytest_xdist_auto_num_workers
    monkeypatch.setenv("FLOTILLA_PYTEST_WORKERS", "7")
    assert hook(SimpleNamespace()) == 7
    monkeypatch.delenv("FLOTILLA_PYTEST_WORKERS", raising=False)
    auto = hook(SimpleNamespace())
    assert isinstance(auto, int) and 1 <= auto <= 16


# ---- D2: Bounded xdist sharding for module-scoped server fixtures


def test_d2_shared_module_fixtures_constants():
    """D2: conftest exports the expected _SHARED_MODULE_FIXTURES set and _SHARED_SHARD_SIZE == 12."""
    assert _SHARED_MODULE_FIXTURES == frozenset(
        {"shared_rb", "shared_tg", "shared_runs", "model_sdk", "board_agent", "served", "processes_module"}
    )
    assert _SHARED_SHARD_SIZE == 12


def test_d2_synthetic_25_tests_sharded_and_existing_markers_preserved(tmp_path):
    """D2: 25 tests using a shared module fixture shard into groups 0 (0..11), 1 (12..23), 2 (24); serial/browser/xdist_group stay intact; board_agent shards per driver param."""
    dump_path = tmp_path / "groups.json"
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "conftest.py").write_text(
        f"""
import importlib.util
import json
import sys
from pathlib import Path
import pytest

_tests_dir = Path({str(TESTS_DIR)!r})
sys.path.insert(0, str(_tests_dir))
_spec = importlib.util.spec_from_file_location("_repo_conftest", _tests_dir / "conftest.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

pytest_configure = _mod.pytest_configure
pytest_collection_modifyitems = _mod.pytest_collection_modifyitems


@pytest.fixture(scope="module")
def shared_rb():
    return "rb"


@pytest.fixture(scope="module", params=["claude", "codex"])
def board_agent(request):
    return request.param


def pytest_collection_finish(session):
    out = {{}}
    for item in session.items:
        groups = [m.args[0] for m in item.iter_markers("xdist_group") if m.args]
        out[item.name] = groups
    Path({str(dump_path)!r}).write_text(json.dumps(out))
""".lstrip()
    )
    test_lines = [
        "import pytest",
        "",
        *[f"def test_s_{i:02d}(shared_rb): pass" for i in range(25)],
        "",
        "@pytest.mark.serial",
        "def test_keep_serial(shared_rb): pass",
        "",
        "@pytest.mark.browser",
        "def test_keep_browser(shared_rb): pass",
        "",
        '@pytest.mark.xdist_group("custom-grp")',
        "def test_keep_custom_group(shared_rb): pass",
        "",
        *[f"def test_agent_{i:02d}(board_agent): pass" for i in range(14)],
        "",
    ]
    (tmp_path / "test_synth.py").write_text("\n".join(test_lines))

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(tmp_path / "pytest.ini"), "--collect-only", "-q",
         str(tmp_path / "test_synth.py")],
        env=_clean_env(),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    groups = json.loads(dump_path.read_text())

    for i in range(12):
        assert groups[f"test_s_{i:02d}"] == ["shared:test_synth:shared_rb:0"], (i, groups[f"test_s_{i:02d}"])
    for i in range(12, 24):
        assert groups[f"test_s_{i:02d}"] == ["shared:test_synth:shared_rb:1"], (i, groups[f"test_s_{i:02d}"])
    assert groups["test_s_24"] == ["shared:test_synth:shared_rb:2"]

    distinct_shared = {g for i in range(25) for g in groups[f"test_s_{i:02d}"]}
    assert distinct_shared == {
        "shared:test_synth:shared_rb:0",
        "shared:test_synth:shared_rb:1",
        "shared:test_synth:shared_rb:2",
    }

    assert groups["test_keep_serial"] == ["serial"]
    assert not any(g.startswith("shared:") for g in groups["test_keep_browser"]), groups["test_keep_browser"]
    assert groups["test_keep_custom_group"] == ["custom-grp"]

    claude_0 = groups["test_agent_00[claude]"]
    claude_11 = groups["test_agent_11[claude]"]
    claude_12 = groups["test_agent_12[claude]"]
    codex_0 = groups["test_agent_00[codex]"]
    codex_12 = groups["test_agent_12[codex]"]
    assert len(claude_0) == 1 and claude_0[0].startswith("shared:test_synth:board_agent:") and claude_0[0].endswith(":0")
    assert claude_0 == claude_11
    assert len(claude_12) == 1 and claude_12[0].endswith(":1") and claude_12 != claude_0
    assert len(codex_0) == 1 and codex_0[0].startswith("shared:test_synth:board_agent:") and codex_0[0].endswith(":0")
    assert codex_0 != claude_0
    assert len(codex_12) == 1 and codex_12[0].endswith(":1") and codex_12 != codex_0


# ---- D4: Git-ignored /local/ overlay & docs/local-pytest-progress.md


def test_d4_gitignore_ignores_local_overlay():
    """D4: .gitignore contains /local/ and git ignores local/pytest_flotilla_progress.py."""
    lines = [line.strip() for line in (REPO / ".gitignore").read_text().splitlines()]
    assert "/local/" in lines
    check = subprocess.run(
        ["git", "check-ignore", "-q", "local/pytest_flotilla_progress.py"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stderr


def test_d4_no_progress_plugin_code_in_flotilla_or_contract():
    """D4: no pytest progress plugin code lives under flotilla/ or prompts/contract-mcp.md."""
    forbidden = ("FLOTILLA_PYTEST_PROGRESS", "pytest_flotilla_progress", "flotilla-local-pytest-progress")
    for py_file in (REPO / "flotilla").rglob("*.py"):
        text = py_file.read_text()
        for token in forbidden:
            assert token not in text, f"unexpected {token!r} in {py_file}"
    contract = (REPO / "prompts" / "contract-mcp.md").read_text()
    for token in (*forbidden, "local-pytest-progress"):
        assert token not in contract, f"unexpected {token!r} in prompts/contract-mcp.md"


def test_d4_docs_local_pytest_progress_documents_and_embeds_valid_plugin(tmp_path):
    """D4: docs/local-pytest-progress.md documents env vars and cross-repo invocation and embeds one valid plugin fence."""
    assert DOCS_PROGRESS.is_file(), f"missing {DOCS_PROGRESS}"
    text = DOCS_PROGRESS.read_text()
    for required in (
        "FLOTILLA_PYTEST_PROGRESS=0",
        "FLOTILLA_PYTEST_PROGRESS_INTERVAL",
        "FLOTILLA_PROGRESS_FILE",
        "-p pytest_flotilla_progress",
    ):
        assert required in text, f"missing {required!r} in docs/local-pytest-progress.md"
    plugin = _extract_progress_plugin(tmp_path)
    compile(plugin.read_text(), str(plugin), "exec")


# ---- D5: FLOTILLA_PROGRESS plugin behaviour & conftest.py auto-loader


def _write_mini_suite(suite_dir: Path, *, include_failure: bool) -> Path:
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "pytest.ini").write_text("[pytest]\n")
    (suite_dir / "conftest.py").write_text(
        f"""
import importlib.util
import sys
from pathlib import Path

_tests_dir = Path({str(TESTS_DIR)!r})
sys.path.insert(0, str(_tests_dir))
_spec = importlib.util.spec_from_file_location("_repo_conftest", _tests_dir / "conftest.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
pytest_configure = _mod.pytest_configure
""".lstrip()
    )
    first_test = (
        "def test_01_fail():\n    assert False, 'intentional failure'\n"
        if include_failure
        else "def test_01_pass():\n    assert True\n"
    )
    (suite_dir / "test_mini.py").write_text(
        "import pytest\n\n"
        + first_test
        + "\n"
        + "@pytest.mark.skip(reason='intentional skip')\n"
        + "def test_02_skip():\n    pass\n\n"
        + "def test_03_pass():\n    assert 1 + 1 == 2\n\n"
        + "def test_04_pass():\n    assert 2 + 2 == 4\n\n"
        + "def test_05_pass():\n    assert 3 + 3 == 6\n"
    )
    return suite_dir / "test_mini.py"


def _progress_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("FLOTILLA_PROGRESS ")]


def test_d5_conftest_loader_ignores_workers_and_missing_files(monkeypatch):
    """D5: _load_local_progress_plugin skips xdist workers, skips opt-out, and silently ignores missing plugin files."""
    registered = []

    class DummyPM:
        def register(self, plugin, name=None):
            registered.append((plugin, name))

    worker_cfg = SimpleNamespace(workerinput={"workerid": "gw0"}, pluginmanager=DummyPM())
    monkeypatch.setenv("FLOTILLA_PYTEST_PROGRESS_PLUGIN", str(DOCS_PROGRESS))
    _load_local_progress_plugin(worker_cfg)
    assert registered == []

    controller_cfg = SimpleNamespace(pluginmanager=DummyPM())
    monkeypatch.setenv("FLOTILLA_PYTEST_PROGRESS_PLUGIN", "/nonexistent/pytest_flotilla_progress.py")
    _load_local_progress_plugin(controller_cfg)
    assert registered == []


@pytest.mark.parametrize("workers", ["0", "2"], ids=["serial-n0", "xdist-n2"])
def test_d5_progress_plugin_emits_valid_stream_on_mixed_suite(tmp_path, workers):
    """D5: plugin emits parseable FLOTILLA_PROGRESS lines with exact counts, rate, ETA, note, and terminal failed summary under -n 0 and -n 2."""
    plugin = _extract_progress_plugin(tmp_path)
    suite_dir = tmp_path / f"suite_n{workers}"
    test_file = _write_mini_suite(suite_dir, include_failure=True)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(suite_dir / "pytest.ini"), "-n", workers, str(test_file)],
        env=_clean_env(
            FLOTILLA_PYTEST_PROGRESS_PLUGIN=str(plugin),
            FLOTILLA_PYTEST_PROGRESS_INTERVAL="0",
        ),
        cwd=str(suite_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    lines = _progress_lines(proc.stdout)
    assert len(lines) >= 2, proc.stdout

    parsed = [parse_progress_line(line) for line in lines]
    assert all(p is not None for p in parsed), lines
    for p in parsed:
        assert p["total"] == 5, p
        assert p["unit"] == "tests", p
        assert isinstance(p["done"], int) and 1 <= p["done"] <= 5, p

    non_final = [p for p in parsed if not p["finished"] and not p["failed"]]
    assert non_final, parsed
    for p in non_final:
        assert isinstance(p["rate"], str) and p["rate"].endswith(" tests/s"), p
        assert isinstance(p["eta_seconds"], (int, float)) and p["eta_seconds"] >= 0, p

    dones = [p["done"] for p in non_final]
    assert dones == sorted(dones), dones
    if workers == "0":
        assert dones == [1, 2, 3, 4, 5], dones
        assert non_final[-1]["note"] == "1 failed, 1 skipped", non_final[-1]
    else:
        assert any(
            isinstance(p.get("note"), str) and ("failed" in p["note"] or "skipped" in p["note"])
            for p in non_final
        ), non_final

    final = parsed[-1]
    assert final["done"] == 5 and final["total"] == 5, final
    assert final["failed"] is True and final["finished"] is False, final
    summary = final["summary"]
    assert isinstance(summary, dict), final
    assert {k: summary[k] for k in ("passed", "failed", "errors", "skipped")} == {
        "passed": 3,
        "failed": 1,
        "errors": 0,
        "skipped": 1,
    }, summary
    assert isinstance(summary["duration_seconds"], (int, float)) and summary["duration_seconds"] >= 0


def test_d5_progress_plugin_finished_true_on_passing_suite_and_progress_file(tmp_path):
    """D5: passing/skipped suite emits finished=true with exact summary, and FLOTILLA_PROGRESS_FILE writes there."""
    plugin = _extract_progress_plugin(tmp_path)
    suite_dir = tmp_path / "suite_pass"
    test_file = _write_mini_suite(suite_dir, include_failure=False)
    progress_file = tmp_path / "progress.log"

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(suite_dir / "pytest.ini"), "-n", "0", str(test_file)],
        env=_clean_env(
            FLOTILLA_PYTEST_PROGRESS_PLUGIN=str(plugin),
            FLOTILLA_PYTEST_PROGRESS_INTERVAL="0",
            FLOTILLA_PROGRESS_FILE=str(progress_file),
        ),
        cwd=str(suite_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert progress_file.is_file()
    lines = _progress_lines(progress_file.read_text())
    assert len(lines) >= 2, progress_file.read_text()
    parsed = [parse_progress_line(line) for line in lines]
    assert all(p is not None for p in parsed), lines
    final = parsed[-1]
    assert final["finished"] is True and final["failed"] is False, final
    assert final["done"] == 5 and final["total"] == 5, final
    assert {k: final["summary"][k] for k in ("passed", "failed", "errors", "skipped")} == {
        "passed": 4,
        "failed": 0,
        "errors": 0,
        "skipped": 1,
    }


def test_d5_progress_plugin_opt_out_emits_zero_lines(tmp_path):
    """D5: FLOTILLA_PYTEST_PROGRESS=0 suppresses all FLOTILLA_PROGRESS lines even when the plugin exists."""
    plugin = _extract_progress_plugin(tmp_path)
    suite_dir = tmp_path / "suite_optout"
    test_file = _write_mini_suite(suite_dir, include_failure=False)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(suite_dir / "pytest.ini"), "-n", "0", str(test_file)],
        env=_clean_env(
            FLOTILLA_PYTEST_PROGRESS="0",
            FLOTILLA_PYTEST_PROGRESS_PLUGIN=str(plugin),
            FLOTILLA_PYTEST_PROGRESS_INTERVAL="0",
        ),
        cwd=str(suite_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert _progress_lines(proc.stdout) == []
    assert _progress_lines(proc.stderr) == []
