"""Tests for specs/rtk-command-filter.md D6-D9 and D11: bin/rtk/{rg,grep,ls,git} shims, safe routing,
unsafe flag/subcommand passthrough, pipe/redirect/script/process-tree passthrough, failure fallback,
recursion/loop protection, and isolated real-rtk verification."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st

RTK_DIR = REPO / "bin" / "rtk"
SHIM_NAMES = ("rg", "grep", "ls", "git")
BASH = shutil.which("bash") or "/bin/bash"

# Builtins-only fake `rtk` binary: records argv (NUL-separated), call count, and FLOTILLA_RTK_SHIM;
# optionally re-executes a shimmed command from PATH to verify recursion guarding.
FAKE_RTK_SCRIPT = r"""#!/bin/bash
printf x >> "@STATE@/rtk_count"
: > "@STATE@/rtk_args"
for a in "$@"; do printf '%s\0' "$a" >> "@STATE@/rtk_args"; done
printf '%s' "${FLOTILLA_RTK_SHIM-}" > "@STATE@/rtk_shim_env"
if [ -n "${FAKE_RTK_REEXEC_CMD-}" ]; then
  "$FAKE_RTK_REEXEC_CMD" "$@"
  exit $?
fi
if [ "${FAKE_RTK_STDOUT+set}" = "set" ]; then
  printf '%s' "$FAKE_RTK_STDOUT"
else
  printf 'RTK_OUT\n'
fi
if [ "${FAKE_RTK_STDERR+set}" = "set" ]; then
  printf '%s' "$FAKE_RTK_STDERR" >&2
fi
exit "${FAKE_RTK_EXIT:-0}"
"""

# Builtins-only fake real binary (`rg`, `grep`, `ls`, `git`, or non-shimmed command):
# records pid, call count, argv (NUL-separated), prints configurable stdout/stderr, exits with FAKE_REAL_EXIT.
FAKE_REAL_SCRIPT = r"""#!/bin/bash
printf '%s\n' "$$" > "@STATE@/@CMD@_pid"
printf x >> "@STATE@/@CMD@_count"
: > "@STATE@/@CMD@_args"
for a in "$@"; do printf '%s\0' "$a" >> "@STATE@/@CMD@_args"; done
if [ "${FAKE_REAL_STDOUT+set}" = "set" ]; then
  printf '%s' "$FAKE_REAL_STDOUT"
else
  printf 'REAL_@CMD@_OUT\n'
fi
if [ "${FAKE_REAL_STDERR+set}" = "set" ]; then
  printf '%s' "$FAKE_REAL_STDERR" >&2
fi
exit "${FAKE_REAL_EXIT:-0}"
"""


def _assert_shims_exist() -> None:
    for name in SHIM_NAMES:
        p = RTK_DIR / name
        assert p.is_file(), f"{p} does not exist yet: the shim under test is missing"


class ShimWorld:
    """Isolated test environment with builtins-only fake rtk and fake real binaries."""

    def __init__(self, root: Path):
        self.root = root
        self.state = root / "state"
        self.state.mkdir()
        self.fake_bin = root / "fake_bin"
        self.fake_bin.mkdir()
        self.rtk_bin_dir = root / "rtk_bin"
        self.rtk_bin_dir.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.tools = root / "tools"
        self.tools.mkdir()

        for tool in ("bash", "cat", "true", "echo"):
            resolved = shutil.which(tool)
            if resolved:
                (self.tools / tool).symlink_to(resolved)

        self.fake_rtk = self.rtk_bin_dir / "rtk"
        self.fake_rtk.write_text(FAKE_RTK_SCRIPT.replace("@STATE@", str(self.state)))
        self.fake_rtk.chmod(0o755)

        for cmd in (*SHIM_NAMES, "cat", "sed", "head", "tail", "find", "diff", "pytest"):
            if cmd == "cat":
                # Keep fake_bin/cat separate from tools/cat so pipe tests using tools/cat still work.
                continue
            self._install_fake(self.fake_bin, cmd)

        self.unshimmed_bin = root / "unshimmed_bin"
        self.unshimmed_bin.mkdir()
        for cmd in ("cat", "sed", "head", "tail", "find", "diff", "pytest"):
            self._install_fake(self.unshimmed_bin, cmd)

    def _install_fake(self, folder: Path, cmd: str) -> Path:
        p = folder / cmd
        p.write_text(
            FAKE_REAL_SCRIPT.replace("@STATE@", str(self.state)).replace("@CMD@", cmd)
        )
        p.chmod(0o755)
        return p

    def reset(self) -> None:
        for p in self.state.iterdir():
            p.unlink()

    def count(self, name: str) -> int:
        p = self.state / f"{name}_count"
        return len(p.read_bytes()) if p.exists() else 0

    def args(self, name: str) -> list[str] | None:
        p = self.state / f"{name}_args"
        if not p.exists():
            return None
        raw = p.read_bytes()
        if not raw:
            return []
        return [x.decode() for x in raw.split(b"\0")[:-1]]

    def pid(self, name: str) -> int | None:
        p = self.state / f"{name}_pid"
        return int(p.read_text().strip()) if p.exists() else None

    def rtk_shim_env(self) -> str | None:
        p = self.state / "rtk_shim_env"
        return p.read_text() if p.exists() else None

    def base_env(self, *, path: str | None = None, rtk_bin: str | None = ..., extra: dict | None = None) -> dict[str, str]:
        env: dict[str, str] = {
            "PATH": path if path is not None else f"{RTK_DIR}:{self.fake_bin}",
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.root / "xdg_data"),
            "XDG_CONFIG_HOME": str(self.root / "xdg_cfg"),
        }
        if rtk_bin is ...:
            env["FLOTILLA_RTK_BIN"] = str(self.fake_rtk)
        elif rtk_bin is not None:
            env["FLOTILLA_RTK_BIN"] = rtk_bin
        for k, v in (extra or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return env

    def run_shim(
        self,
        cmd: str,
        args: list[str],
        *,
        path: str | None = None,
        rtk_bin: str | None = ...,
        extra: dict | None = None,
        timeout: float = 15.0,
    ) -> tuple[subprocess.Popen, str, str]:
        shim = RTK_DIR / cmd
        assert shim.is_file(), f"{shim} does not exist yet: the shim under test is missing"
        self.reset()
        env = self.base_env(path=path, rtk_bin=rtk_bin, extra=extra)
        p = subprocess.Popen(
            [str(shim), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = p.communicate(timeout=timeout)
        return p, out, err

    def run_bash(
        self,
        script: str,
        *,
        flag: str = "-c",
        path: str | None = None,
        rtk_bin: str | None = ...,
        extra: dict | None = None,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        _assert_shims_exist()
        self.reset()
        env = self.base_env(
            path=path if path is not None else f"{RTK_DIR}:{self.fake_bin}:{self.tools}",
            rtk_bin=rtk_bin,
            extra=extra,
        )
        return subprocess.run(
            [BASH, flag, script],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )


@pytest.fixture
def world(tmp_path) -> ShimWorld:
    return ShimWorld(tmp_path)


# ---- D6: Safe command routing through rtk


def test_d6_shims_exist_executable_have_marker_and_no_unshimmed_binaries(world):
    """D6 (shared setup): bin/rtk/{rg,grep,ls,git} exist, are executable, carry '# flotilla-rtk-shim' in first 10 lines; no shims exist for cat/sed/head/tail/find/diff/pytest."""
    _assert_shims_exist()
    for name in SHIM_NAMES:
        p = RTK_DIR / name
        assert os.access(p, os.X_OK), f"{p} must be executable"
        head = p.read_text(encoding="utf-8").splitlines()[:10]
        assert any("# flotilla-rtk-shim" in line for line in head), (name, head)

    unshimmed = ("cat", "sed", "head", "tail", "find", "diff", "pytest")
    for name in unshimmed:
        assert not (RTK_DIR / name).exists(), f"bin/rtk/{name} must not exist"
        r = world.run_bash(
            f"{name} arg1",
            path=f"{RTK_DIR}:{world.unshimmed_bin}",
        )
        assert r.returncode == 0, (name, r.stdout, r.stderr)
        assert world.count("rtk") == 0, (name, world.args("rtk"))
        assert world.count(name) == 1 and world.args(name) == ["arg1"], (name, world.args(name))


@pytest.mark.parametrize(
    ("cmd", "args"),
    [
        ("rg", ["def ", "flotilla/"]),
        ("rg", ["-n", "foo", "dir/"]),
        ("rg", ["--", "-l", "dir/"]),
        ("grep", ["-rn", "def ", "flotilla/"]),
        ("ls", []),
        ("ls", ["bin/"]),
        ("ls", ["-la", "bin/"]),
        ("ls", ["-lh", "bin/"]),
        ("git", ["status"]),
        ("git", ["-C", "/some/repo", "status"]),
        ("git", ["--no-pager", "status"]),
        ("git", ["log"]),
        ("git", ["log", "-n", "5"]),
        ("git", ["log", "-5"]),
        ("git", ["log", "--oneline", "-n", "5"]),
        ("git", ["-C", "/some/repo", "log", "-n", "3", "--", "path.py"]),
    ],
    ids=[
        "rg-basic", "rg-n", "rg-after-double-dash", "grep-rn",
        "ls-bare", "ls-dir", "ls-la", "ls-lh",
        "git-status", "git-C-status", "git-no-pager-status",
        "git-log", "git-log-n-5", "git-log-5", "git-log-oneline", "git-C-log-path",
    ],
)
def test_d6_safe_commands_route_through_rtk_with_builtins_only_path(world, cmd, args):
    """D6: safe rg, grep, ls, git status, and git log commands route through FLOTILLA_RTK_BIN with FLOTILLA_RTK_SHIM=1 using a builtins-only PATH (no coreutils)."""
    p, out, err = world.run_shim(cmd, args)
    assert (p.returncode, out, err) == (0, "RTK_OUT\n", ""), (p.returncode, out, err)
    assert world.count("rtk") == 1
    assert world.args("rtk") == [cmd, *args]
    assert world.rtk_shim_env() == "1"
    assert world.count(cmd) == 0


@pytest.mark.parametrize(
    ("cmd", "args"),
    [("rg", ["no_match", "dir/"]), ("grep", ["-rn", "no_match", "dir/"])],
    ids=["rg-no-match", "grep-no-match"],
)
def test_d6_rg_and_grep_exit_1_with_empty_stderr_do_not_fallback(world, cmd, args):
    """D6: rg and grep exiting 1 with empty stderr return exit code 1 directly without invoking the real binary."""
    p, out, err = world.run_shim(
        cmd,
        args,
        extra={"FAKE_RTK_EXIT": "1", "FAKE_RTK_STDOUT": "", "FAKE_RTK_STDERR": ""},
    )
    assert (p.returncode, out, err) == (1, "", ""), (p.returncode, out, err)
    assert world.count("rtk") == 1
    assert world.count(cmd) == 0


# ---- D7: Unsafe subcommands and machine-readable/porcelain flags pass through


@pytest.mark.parametrize(
    "args",
    [
        ["diff"],
        ["diff", "--stat"],
        ["show"],
        ["rev-parse", "HEAD"],
        ["commit", "-m", "x"],
        ["push"],
        ["branch"],
        ["--version"],
        [],
        ["-C", "repo", "diff"],
    ],
    ids=["diff", "diff-stat", "show", "rev-parse", "commit", "push", "branch", "version", "bare-git", "C-diff"],
)
def test_d7_git_unsafe_subcommands_pass_through(world, args):
    """D7: git subcommands other than status and log invoke fake_bin/git directly and never call fake_rtk."""
    p, out, err = world.run_shim("git", args)
    assert (p.returncode, out, err) == (0, "REAL_git_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("git") == 1
    assert world.args("git") == args


@pytest.mark.parametrize(
    "args",
    [
        ["status", "--porcelain"],
        ["status", "--porcelain=v2"],
        ["status", "-s"],
        ["status", "--short"],
        ["status", "-sb"],
        ["status", "-z"],
        ["status", "--null"],
        ["status", "-h"],
        ["status", "--help"],
        ["status", "--version"],
        ["-C", "repo", "status", "--porcelain"],
    ],
)
def test_d7_git_status_unsafe_flags_pass_through(world, args):
    """D7: git status with porcelain/short/null/help/version flags invokes fake_bin/git directly."""
    p, out, err = world.run_shim("git", args)
    assert (p.returncode, out, err) == (0, "REAL_git_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("git") == 1
    assert world.args("git") == args


@pytest.mark.parametrize(
    "flag",
    [
        "--format=%H",
        "--format",
        "--pretty=oneline",
        "--tformat=%s",
        "-p",
        "--patch",
        "-u",
        "--raw",
        "--numstat",
        "--shortstat",
        "--dirstat",
        "--name-only",
        "--name-status",
        "--stat",
        "--summary",
        "-z",
        "--null",
        "--graph",
        "--decorate",
        "-h",
        "--help",
        "--version",
        "-np",
        "-nu",
        "-nz",
        "-nh",
    ],
)
def test_d7_git_log_unsafe_flags_pass_through(world, flag):
    """D7: git log with formatting, diff/stat, null, graph/decorate, help/version, or short clusters containing p/u/z/h passes through."""
    args = ["log", flag]
    p, out, err = world.run_shim("git", args)
    assert (p.returncode, out, err) == (0, "REAL_git_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("git") == 1
    assert world.args("git") == args


@pytest.mark.parametrize(
    "args",
    [
        ["foo", "-"],
        ["-l", "foo", "dir/"],
        ["--files-with-matches", "foo", "dir/"],
        ["--files-without-match", "foo", "dir/"],
        ["--files", "dir/"],
        ["-c", "foo", "dir/"],
        ["--count", "foo", "dir/"],
        ["--count-matches", "foo", "dir/"],
        ["-q", "foo", "dir/"],
        ["--quiet", "foo", "dir/"],
        ["--json", "foo", "dir/"],
        ["--vimgrep", "foo", "dir/"],
        ["-0", "foo", "dir/"],
        ["--null", "foo", "dir/"],
        ["--null-data", "foo", "dir/"],
        ["--passthru", "foo", "dir/"],
        ["--passthrough", "foo", "dir/"],
        ["-o", "foo", "dir/"],
        ["--only-matching", "foo", "dir/"],
        ["-r", "x", "foo", "dir/"],
        ["--replace", "x", "foo", "dir/"],
        ["--replace=x", "foo", "dir/"],
        ["--stats", "foo", "dir/"],
        ["--trace", "foo", "dir/"],
        ["--debug", "foo", "dir/"],
        ["--type-list"],
        ["-h"],
        ["--help"],
        ["-V"],
        ["--version"],
        ["-nl", "foo", "dir/"],
        ["-nc", "foo", "dir/"],
        ["-nq", "foo", "dir/"],
        ["-n0", "foo", "dir/"],
        ["-no", "foo", "dir/"],
        ["-nr", "x", "foo", "dir/"],
        ["-nh", "foo", "dir/"],
        ["-nV", "foo", "dir/"],
    ],
)
def test_d7_rg_unsafe_flags_pass_through(world, args):
    """D7: rg with machine-readable/porcelain/stdin/help/version flags or short clusters containing l/c/q/0/o/r/h/V passes through."""
    p, out, err = world.run_shim("rg", args)
    assert (p.returncode, out, err) == (0, "REAL_rg_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("rg") == 1
    assert world.args("rg") == args


@pytest.mark.parametrize(
    "args",
    [
        ["foo", "-"],
        ["-l", "foo", "dir/"],
        ["--files-with-matches", "foo", "dir/"],
        ["-L", "foo", "dir/"],
        ["--files-without-match", "foo", "dir/"],
        ["-c", "foo", "dir/"],
        ["--count", "foo", "dir/"],
        ["-q", "foo", "dir/"],
        ["--quiet", "foo", "dir/"],
        ["--silent", "foo", "dir/"],
        ["-o", "foo", "dir/"],
        ["--only-matching", "foo", "dir/"],
        ["-Z", "foo", "dir/"],
        ["--null", "foo", "dir/"],
        ["-z", "foo", "dir/"],
        ["--null-data", "foo", "dir/"],
        ["-b", "foo", "dir/"],
        ["--byte-offset", "foo", "dir/"],
        ["--help"],
        ["-V"],
        ["--version"],
        ["-rl", "foo", "dir/"],
        ["-rL", "foo", "dir/"],
        ["-rc", "foo", "dir/"],
        ["-rq", "foo", "dir/"],
        ["-ro", "foo", "dir/"],
        ["-rZ", "foo", "dir/"],
        ["-rz", "foo", "dir/"],
        ["-rb", "foo", "dir/"],
        ["-rV", "foo", "dir/"],
    ],
)
def test_d7_grep_unsafe_flags_pass_through(world, args):
    """D7: grep with machine-readable/stdin/help/version flags or short clusters containing l/L/c/q/o/Z/z/b/V passes through."""
    p, out, err = world.run_shim("grep", args)
    assert (p.returncode, out, err) == (0, "REAL_grep_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("grep") == 1
    assert world.args("grep") == args


@pytest.mark.parametrize(
    "args",
    [
        ["-1", "bin/"],
        ["-d", "bin/"],
        ["--directory", "bin/"],
        ["-i", "bin/"],
        ["--inode", "bin/"],
        ["-Z", "bin/"],
        ["--context", "bin/"],
        ["-Q", "bin/"],
        ["--quote-name", "bin/"],
        ["--quoting-style=shell", "bin/"],
        ["--full-time", "bin/"],
        ["--time-style=long-iso", "bin/"],
        ["--zero", "bin/"],
        ["--help"],
        ["--version"],
        ["-l1", "bin/"],
        ["-ld", "bin/"],
        ["-li", "bin/"],
        ["-lZ", "bin/"],
        ["-lQ", "bin/"],
    ],
)
def test_d7_ls_unsafe_flags_pass_through(world, args):
    """D7: ls with machine-readable/porcelain/help/version flags or short clusters containing 1/d/i/Z/Q passes through."""
    p, out, err = world.run_shim("ls", args)
    assert (p.returncode, out, err) == (0, "REAL_ls_OUT\n", "")
    assert world.count("rtk") == 0
    assert world.count("ls") == 1
    assert world.args("ls") == args


@given(
    subcmd=st.from_regex(r"[a-z][a-z0-9-]{0,14}", fullmatch=True).filter(lambda s: s not in {"status", "log"}),
    trailing=st.lists(
        st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=12),
        max_size=4,
    ),
)
def test_d7_property_git_non_status_log_subcommands_pass_through(subcmd, trailing):
    """D7 (property): any git subcommand not in {status, log} with arbitrary trailing arguments always invokes fake_bin/git with identical argv and never calls fake_rtk."""
    with tempfile.TemporaryDirectory() as td:
        w = ShimWorld(Path(td))
        argv = [subcmd, *trailing]
        p, out, err = w.run_shim("git", argv)
        assert (p.returncode, out, err) == (0, "REAL_git_OUT\n", "")
        assert w.count("rtk") == 0
        assert w.count("git") == 1
        assert w.args("git") == argv


# ---- D8: Pipes, command substitutions, redirections, scripts, and nested subprocesses


def test_d8_pipes_redirections_cmdsub_subshells_and_scripts_pass_through(world, tmp_path):
    """D8: piped stdout/stdin, file redirections, /dev/null redirections, command substitutions, piped subshells, and script files all pass through to the real binary."""
    infile = tmp_path / "in.txt"
    infile.write_text("foo\n")
    outfile = tmp_path / "out.txt"
    script_sh = tmp_path / "script.sh"
    script_sh.write_text('#!/bin/bash\ngit status\nrg "foo" dir/\n')
    script_sh.chmod(0o755)

    cases = [
        ('rg "foo" dir/ | cat', "rg"),
        ('echo "foo" | grep "foo"', "grep"),
        ('echo "foo" | rg "foo"', "rg"),
        (f'grep "foo" < "{infile}"', "grep"),
        ('x=$(git status); printf "%s\\n" "$x"', "git"),
        ('x=$(true; git status; true); printf "%s\\n" "$x"', "git"),
        (f'ls bin/ > "{outfile}"', "ls"),
        ("git status > /dev/null", "git"),
        ('( rg "foo" dir/ ) | cat', "rg"),
    ]
    for cmdline, expected_cmd in cases:
        r = world.run_bash(cmdline)
        assert r.returncode == 0, (cmdline, r.stdout, r.stderr)
        assert world.count("rtk") == 0, (cmdline, world.args("rtk"))
        assert world.count(expected_cmd) == 1, (cmdline, expected_cmd)

    r_script = world.run_bash(f'bash "{script_sh}"')
    assert r_script.returncode == 0, (r_script.stdout, r_script.stderr)
    assert world.count("rtk") == 0, world.args("rtk")
    assert world.count("git") == 1 and world.count("rg") == 1


@pytest.mark.parametrize(
    ("flag", "cmdline"),
    [
        ("-c", 'rg "foo" dir/'),
        ("-c", 'true; rg "foo" dir/; true'),
        ("-lc", 'true; rg "foo" dir/; true'),
    ],
    ids=["bash-c-single", "bash-c-compound", "bash-lc-compound"],
)
def test_d8_direct_unpiped_commands_in_bash_c_and_lc_invoke_rtk(world, flag, cmdline):
    """D8: direct unpiped commands in bash -c and bash -lc invoke fake_rtk."""
    r = world.run_bash(cmdline, flag=flag)
    assert r.returncode == 0, (flag, cmdline, r.stdout, r.stderr)
    assert r.stdout == "RTK_OUT\n", (flag, cmdline, r.stdout)
    assert world.count("rtk") == 1
    assert world.args("rtk") == ["rg", "foo", "dir/"]
    assert world.count("rg") == 0


def test_d8_runner_pid_direct_child_and_nested_tools_pass_through_while_agent_shell_uses_rtk(world):
    """D8: with FLOTILLA_RUNNER_PID set, direct runner child and nested tool subprocesses pass through, while agent -> bash -c/-lc invokes fake_rtk."""
    _assert_shims_exist()
    runner_pid_str = str(os.getpid())
    env = world.base_env(
        path=f"{RTK_DIR}:{world.fake_bin}:{world.tools}",
        extra={"FLOTILLA_RUNNER_PID": runner_pid_str},
    )

    # 1. Command spawned directly by FLOTILLA_RUNNER_PID ($PPID == FLOTILLA_RUNNER_PID) passes through.
    p_direct, out_direct, err_direct = world.run_shim(
        "git", ["status"], extra={"FLOTILLA_RUNNER_PID": runner_pid_str}
    )
    assert (p_direct.returncode, out_direct, err_direct) == (0, "REAL_git_OUT\n", "")
    assert world.count("rtk") == 0 and world.count("git") == 1

    # Helper: run python code inside an `agent` process whose PPID is os.getpid() (== FLOTILLA_RUNNER_PID).
    def run_as_agent(py_code: str) -> subprocess.CompletedProcess[str]:
        world.reset()
        return subprocess.run(
            [sys.executable, "-c", py_code],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    # 2a. Nested tool: agent -> bash -c "python3 ..." -> git status (bash stays alive)
    r_nested_bash = run_as_agent(
        f'import subprocess; subprocess.run([{BASH!r}, "-c", '
        f'"{sys.executable} -c \'import subprocess; subprocess.run([\\"git\\", \\"status\\"], check=True)\'; true"], '
        f'stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_nested_bash.returncode == 0, r_nested_bash.stderr
    assert world.count("rtk") == 0 and world.count("git") == 1

    # 2b. Nested tool: agent -> (exec) python3 -> git status
    r_nested_exec = run_as_agent(
        f'import subprocess; subprocess.run([{sys.executable!r}, "-c", '
        f'"import subprocess; subprocess.run([\'git\', \'status\'], check=True)"], '
        f'stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_nested_exec.returncode == 0, r_nested_exec.stderr
    assert world.count("rtk") == 0 and world.count("git") == 1

    # 2c. Nested tool: agent -> bash -c "python3 ..." -> subprocess.run("git status", shell=True)
    r_nested_shell = run_as_agent(
        f'import subprocess; subprocess.run([{BASH!r}, "-c", '
        f'"{sys.executable} -c \'import subprocess; subprocess.run(\\"git status\\", shell=True, check=True)\'; true"], '
        f'stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_nested_shell.returncode == 0, r_nested_shell.stderr
    assert world.count("rtk") == 0 and world.count("git") == 1

    # 3a. Direct command: agent -> bash -c "git status" (bash may tail-call exec git)
    r_agent_c = run_as_agent(
        f'import subprocess; subprocess.run([{BASH!r}, "-c", "git status"], stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_agent_c.returncode == 0, r_agent_c.stderr
    assert r_agent_c.stdout == "RTK_OUT\n", r_agent_c.stdout
    assert world.count("rtk") == 1 and world.args("rtk") == ["git", "status"] and world.count("git") == 0

    # 3b. Direct command: agent -> bash -c "true; git status; true" (bash stays alive)
    r_agent_c_multi = run_as_agent(
        f'import subprocess; subprocess.run([{BASH!r}, "-c", "true; git status; true"], stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_agent_c_multi.returncode == 0, r_agent_c_multi.stderr
    assert r_agent_c_multi.stdout == "RTK_OUT\n", r_agent_c_multi.stdout
    assert world.count("rtk") == 1 and world.args("rtk") == ["git", "status"] and world.count("git") == 0

    # 3c. Direct command: agent -> bash -lc "true; git status; true"
    r_agent_lc = run_as_agent(
        f'import subprocess; subprocess.run([{BASH!r}, "-lc", "true; git status; true"], stdin=subprocess.DEVNULL, check=True)'
    )
    assert r_agent_lc.returncode == 0, r_agent_lc.stderr
    assert r_agent_lc.stdout == "RTK_OUT\n", r_agent_lc.stdout
    assert world.count("rtk") == 1 and world.args("rtk") == ["git", "status"] and world.count("git") == 0


# ---- D9: Fallback on failure, missing rtk, opt-out, recursion guard, duplicate shims


@pytest.mark.parametrize(
    ("cmd", "args", "rtk_exit", "rtk_err", "real_exit"),
    [
        ("ls", ["missing/"], "1", "", "2"),
        ("git", ["status"], "1", "", "128"),
        ("rg", ["pat", "dir/"], "2", "", "2"),
        ("rg", ["pat", "dir/"], "1", "rtk error text\n", "1"),
        ("grep", ["-rn", "pat", "dir/"], "2", "", "2"),
        ("grep", ["-rn", "pat", "dir/"], "1", "rtk error text\n", "1"),
    ],
    ids=["ls-exit-1", "git-exit-1", "rg-exit-2", "rg-exit-1-stderr", "grep-exit-2", "grep-exit-1-stderr"],
)
def test_d9_fallback_on_rtk_failure_discards_rtk_output_and_returns_real_verbatim(
    world, cmd, args, rtk_exit, rtk_err, real_exit
):
    """D9: on rtk failure (rc!=0 for ls/git; rc>=2 or rc==1 with non-empty stderr for rg/grep), shim discards rtk stdout/stderr and execs real binary preserving stdout, stderr, and exit code."""
    p, out, err = world.run_shim(
        cmd,
        args,
        extra={
            "FAKE_RTK_EXIT": rtk_exit,
            "FAKE_RTK_STDOUT": "REWRITTEN_RTK_STDOUT\n",
            "FAKE_RTK_STDERR": rtk_err,
            "FAKE_REAL_STDOUT": f"RAW_{cmd}_STDOUT\n",
            "FAKE_REAL_STDERR": f"RAW_{cmd}_STDERR\n",
            "FAKE_REAL_EXIT": real_exit,
        },
    )
    assert (p.returncode, out, err) == (int(real_exit), f"RAW_{cmd}_STDOUT\n", f"RAW_{cmd}_STDERR\n")
    assert world.count("rtk") == 1
    assert world.count(cmd) == 1
    assert world.args(cmd) == args


_SAFE_ASCII = st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=40)


@given(
    cmd_and_exit=st.one_of(
        st.tuples(st.sampled_from(["rg", "grep"]), st.integers(2, 125)),
        st.tuples(st.sampled_from(["ls", "git"]), st.integers(1, 125)),
    ),
    rtk_out=_SAFE_ASCII,
    rtk_err=_SAFE_ASCII,
    real_exit=st.integers(0, 125),
    real_out=_SAFE_ASCII,
    real_err=_SAFE_ASCII,
)
def test_d9_property_failure_exit_codes_discard_rtk_and_return_real_exact(
    cmd_and_exit, rtk_out, rtk_err, real_exit, real_out, real_err
):
    """D9 (property): for every failure exit code c (2..125 for rg/grep, 1..125 for ls/git), arbitrary rtk stdout/stderr is discarded and real stdout, stderr, and exit code are returned verbatim."""
    cmd, rtk_exit = cmd_and_exit
    cmd_args = {"rg": ["pat", "dir/"], "grep": ["-rn", "pat", "dir/"], "ls": ["bin/"], "git": ["status"]}[cmd]
    with tempfile.TemporaryDirectory() as td:
        w = ShimWorld(Path(td))
        p, out, err = w.run_shim(
            cmd,
            cmd_args,
            extra={
                "FAKE_RTK_EXIT": str(rtk_exit),
                "FAKE_RTK_STDOUT": rtk_out,
                "FAKE_RTK_STDERR": rtk_err,
                "FAKE_REAL_EXIT": str(real_exit),
                "FAKE_REAL_STDOUT": real_out,
                "FAKE_REAL_STDERR": real_err,
            },
        )
        assert (p.returncode, out, err) == (real_exit, real_out, real_err)
        assert w.count("rtk") == 1 and w.count(cmd) == 1


@pytest.mark.parametrize("rtk_bin", ["", "/nonexistent/rtk", None], ids=["empty", "nonexistent", "unset-missing"])
def test_d9_missing_or_unusable_rtk_execs_real_silently(world, rtk_bin):
    """D9: when FLOTILLA_RTK_BIN is empty, nonexistent, or unset with no rtk on PATH, shim execs real binary with zero added stderr."""
    for cmd, args in (("rg", ["pat", "dir/"]), ("grep", ["-rn", "pat", "dir/"]), ("ls", ["bin/"]), ("git", ["status"])):
        p, out, err = world.run_shim(cmd, args, rtk_bin=rtk_bin)
        assert (p.returncode, out, err) == (0, f"REAL_{cmd}_OUT\n", "")
        assert world.count("rtk") == 0
        assert world.count(cmd) == 1
        assert world.pid(cmd) == p.pid


def test_d9_unset_flotilla_rtk_bin_finds_rtk_on_path(world):
    """D9/Interface: when FLOTILLA_RTK_BIN is unset and executable rtk is on PATH, shim finds and invokes it."""
    p, out, err = world.run_shim(
        "git",
        ["status"],
        path=f"{RTK_DIR}:{world.rtk_bin_dir}:{world.fake_bin}",
        rtk_bin=None,
    )
    assert (p.returncode, out, err) == (0, "RTK_OUT\n", "")
    assert world.count("rtk") == 1 and world.count("git") == 0


def test_d9_flotilla_rtk_filter_0_passes_through(world):
    """D9: FLOTILLA_RTK_FILTER=0 passes through directly to the real binary."""
    for cmd, args in (("rg", ["pat", "dir/"]), ("grep", ["-rn", "pat", "dir/"]), ("ls", ["bin/"]), ("git", ["status"])):
        p, out, err = world.run_shim(cmd, args, extra={"FLOTILLA_RTK_FILTER": "0"})
        assert (p.returncode, out, err) == (0, f"REAL_{cmd}_OUT\n", "")
        assert world.count("rtk") == 0 and world.count(cmd) == 1


def test_d9_recursion_guard_with_flotilla_rtk_shim_1(world):
    """D9: FLOTILLA_RTK_SHIM=1 immediately execs the real binary without recursing, including when rtk itself invokes a shimmed command from PATH."""
    for cmd, args in (("rg", ["pat", "dir/"]), ("grep", ["-rn", "pat", "dir/"]), ("ls", ["bin/"]), ("git", ["status"])):
        p, out, err = world.run_shim(cmd, args, extra={"FLOTILLA_RTK_SHIM": "1"})
        assert (p.returncode, out, err) == (0, f"REAL_{cmd}_OUT\n", "")
        assert world.count("rtk") == 0 and world.count(cmd) == 1

    # Realistic recursion: fake_rtk itself runs `rg ...` from PATH where bin/rtk is first.
    p2, out2, err2 = world.run_shim(
        "rg",
        ["pat", "dir/"],
        extra={"FAKE_RTK_REEXEC_CMD": "rg"},
        timeout=5.0,
    )
    assert (p2.returncode, out2, err2) == (0, "REAL_rg_OUT\n", "")
    assert world.count("rtk") == 1
    assert world.count("rg") == 1


def test_d9_duplicate_shims_and_symlinks_on_path_run_real_once(world, tmp_path):
    """D9: duplicate shim dirs, copied shims, and symlinks to the shim on PATH are skipped so the real binary runs once."""
    _assert_shims_exist()
    symlink_dir = tmp_path / "sym"
    symlink_dir.mkdir()
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    for name in SHIM_NAMES:
        (symlink_dir / name).symlink_to(RTK_DIR / name)
        shutil.copy(RTK_DIR / name, copy_dir / name)
        (copy_dir / name).chmod(0o755)

    path = f"{RTK_DIR}:{RTK_DIR}:{symlink_dir}:{copy_dir}:{world.fake_bin}"
    # Passthrough (git diff)
    p1, out1, err1 = world.run_shim("git", ["diff"], path=path, timeout=5.0)
    assert (p1.returncode, out1, err1) == (0, "REAL_git_OUT\n", "")
    assert world.count("git") == 1 and world.count("rtk") == 0

    # Fallback after rtk failure (git status)
    p2, out2, err2 = world.run_shim("git", ["status"], path=path, extra={"FAKE_RTK_EXIT": "1"}, timeout=5.0)
    assert (p2.returncode, out2, err2) == (0, "REAL_git_OUT\n", "")
    assert world.count("rtk") == 1 and world.count("git") == 1


@pytest.mark.parametrize("cmd", SHIM_NAMES)
def test_d9_no_real_binary_on_path_exits_127_with_exact_stderr(world, cmd):
    """D9: when no real binary exists on PATH besides the shim, prints 'flotilla: no <cmd> found on PATH besides <self>' to stderr and exits 127."""
    p, out, err = world.run_shim(cmd, ["arg"], path=str(RTK_DIR), rtk_bin="")
    assert p.returncode == 127, (p.returncode, out, err)
    assert out == ""
    assert err.strip() == f"flotilla: no {cmd} found on PATH besides {RTK_DIR / cmd}", err


# ---- D11: Real rtk 1.4.0 end-to-end verification (isolated HOME / XDG)


def _find_real_rtk() -> str | None:
    cand = shutil.which("rtk") or str(Path.home() / ".local" / "bin" / "rtk")
    return cand if cand and os.path.isfile(cand) and os.access(cand, os.X_OK) else None


def _isolated_real_env(tmp_path: Path, *, with_shim: bool, real_rtk: str) -> dict[str, str]:
    home = tmp_path / "home"
    data = tmp_path / "data"
    cfg = tmp_path / "cfg"
    for d in (home, data, cfg):
        d.mkdir(exist_ok=True)
    sys_path_parts = [
        p for p in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep)
        if p and Path(p).parts[-2:] != ("bin", "rtk")
    ]
    path = f"{RTK_DIR}:{os.pathsep.join(sys_path_parts)}" if with_shim else os.pathsep.join(sys_path_parts)
    env = {
        "PATH": path,
        "HOME": str(home),
        "XDG_DATA_HOME": str(data),
        "XDG_CONFIG_HOME": str(cfg),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    if with_shim:
        env["FLOTILLA_RTK_BIN"] = real_rtk
    return env


def _require_real_rtk() -> str:
    real_rtk = _find_real_rtk()
    if real_rtk is None:
        pytest.skip("rtk is not installed on this host")
    if shutil.which("rg") is None:
        pytest.skip("rg is not installed on this host")
    return real_rtk


@pytest.mark.parametrize(
    "cmdline",
    [
        "ls -la flotilla/",
        'rg "def " flotilla/api/',
        "git status",
        "git log -n 10",
    ],
    ids=["ls-la", "rg-def", "git-status", "git-log-10"],
)
def test_d11_real_rtk_compresses_safe_commands(tmp_path, cmdline):
    """D11: with isolated HOME/XDG, bin/rtk shims against real rtk exit 0 and produce strictly fewer bytes than unfiltered system binaries."""
    _assert_shims_exist()
    real_rtk = _require_real_rtk()
    raw = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=False, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    filtered = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=True, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    assert raw.returncode == 0, raw.stderr
    assert filtered.returncode == 0, filtered.stderr
    assert len(filtered.stdout) < len(raw.stdout), (cmdline, len(filtered.stdout), len(raw.stdout))


@pytest.mark.parametrize(
    "cmdline",
    [
        "git status --porcelain",
        "git diff HEAD~1",
        'rg -l --sort path "def " flotilla/api/',
        'rg --sort path "def " flotilla/api/ | head -5',
    ],
    ids=["git-porcelain", "git-diff", "rg-l", "rg-piped-head"],
)
def test_d11_real_rtk_passthrough_is_byte_identical(tmp_path, cmdline):
    """D11: porcelain flags, git diff, rg -l, and piped rg produce byte-for-byte identical stdout and exit code to unfiltered system binaries."""
    _assert_shims_exist()
    real_rtk = _require_real_rtk()
    raw = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=False, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    filtered = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=True, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    assert (filtered.returncode, filtered.stdout) == (raw.returncode, raw.stdout)


@pytest.mark.parametrize(
    ("cmdline", "want_rc"),
    [
        ("git -C /tmp status", 128),
        ("ls /nonexistent_flotilla_rtk_test_path", 2),
    ],
    ids=["git-not-a-repo", "ls-nonexistent"],
)
def test_d11_real_rtk_failure_fallback_is_byte_identical(tmp_path, cmdline, want_rc):
    """D11: git -C /tmp status (exit 128) and ls /nonexistent_flotilla_rtk_test_path (exit 2) produce byte-for-byte identical stdout, stderr, and exit code to unfiltered system binaries."""
    _assert_shims_exist()
    real_rtk = _require_real_rtk()
    raw = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=False, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    filtered = subprocess.run(
        [BASH, "-c", cmdline],
        cwd=str(REPO),
        env=_isolated_real_env(tmp_path, with_shim=True, real_rtk=real_rtk),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    assert raw.returncode == want_rc
    assert (filtered.returncode, filtered.stdout, filtered.stderr) == (raw.returncode, raw.stdout, raw.stderr)
