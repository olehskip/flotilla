"""P1: every flotilla launch runs with `-P` (safe path), so a folder's own files never shadow the flotilla package."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from acp_fake import acp_dir, acp_sid_of
from test_antigravity_driver import DriverEnv
from test_failed_write_turn import CodexEnv

from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.control import runner_command


def _record_codex_argv(env: CodexEnv) -> Path:
    """Replace bin/codex with a wrapper that prints each invocation's arguments to out/argv.txt, then runs the fake."""
    real = env.bin / "codex-fake"
    (env.bin / "codex").rename(real)
    log = env.out / "argv.txt"
    wrapper = env.bin / "codex"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"for a in \"$@\"; do printf '%s\\n' \"$a\"; done >> '{log}'\n"
        f"exec '{real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)
    return log


def _codex_flotilla_mcp_args(log: Path) -> list[str]:
    """Return the args of the `mcp_servers.flotilla` override that the Codex driver passed on its command line."""
    for line in log.read_text().splitlines():
        if line.startswith("mcp_servers.flotilla.args="):
            return json.loads(line.split("=", 1)[1])
    raise AssertionError(f"no mcp_servers.flotilla.args override in {log.read_text()!r}")


def test_p1_runner_codex_and_antigravity_mcp_launches_put_dash_p_before_dash_m(tmp_path, monkeypatch):
    """P1: the runner command, the Codex MCP server and the Antigravity MCP server all launch
    `<python> -P -m flotilla ...`, with -P right after the interpreter and before -m."""
    prompt = tmp_path / "prompt.md"
    runner = runner_command("codex", "sid-p1", False, None, None, prompt, "worker")
    assert runner[1:4] == ["-P", "-m", "flotilla"], runner
    assert runner.index("-P") < runner.index("-m"), runner

    codex_env = CodexEnv(tmp_path / "codex", monkeypatch)
    codex_log = _record_codex_argv(codex_env)
    codex_cfg = codex_env.config()

    async def codex_start():
        drv = CodexDriver(lambda _: None)
        await drv.start(codex_cfg)
        try:
            pass
        finally:
            await drv.stop()

    asyncio.run(codex_start())
    codex_args = _codex_flotilla_mcp_args(codex_log)
    assert codex_args[:2] == ["-P", "-m"], codex_args
    assert codex_args.index("-P") < codex_args.index("-m"), codex_args

    agy_env = DriverEnv(tmp_path / "agy", monkeypatch)
    agy_cfg = agy_env.config(role="manager")

    async def agy_start():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(agy_cfg)
        try:
            acp_sid = acp_sid_of(agy_env, agy_cfg.session_id)
            return json.loads((acp_dir(agy_env, acp_sid) / "mcp_servers.json").read_text())
        finally:
            await drv.stop()

    servers = asyncio.run(agy_start())
    [flotilla] = [s for s in servers if s["name"] == "flotilla"]
    assert flotilla["args"][:2] == ["-P", "-m"], flotilla
    assert flotilla["args"].index("-P") < flotilla["args"].index("-m"), flotilla


def test_p1_safe_path_ignores_a_flotilla_package_in_the_cwd(tmp_path):
    """P1: `python -P -c` run from a folder holding a broken flotilla/__init__.py imports the installed package,
    not the one in the folder."""
    shadow = tmp_path / "flotilla"
    shadow.mkdir()
    (shadow / "__init__.py").write_text('raise ImportError("shadowed by the folder")\n')
    result = subprocess.run(
        [sys.executable, "-P", "-c", "import flotilla, sys; print(flotilla.__file__)"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    printed = Path(result.stdout.strip()).resolve()
    assert not printed.is_relative_to(tmp_path.resolve()), printed
