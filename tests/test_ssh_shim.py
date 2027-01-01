"""Tests for specs/remote-processes.md D1-D17: bin/ssh, the shim that tags a remote command run over ssh with the
session's FLOTILLA_NAME and FLOTILLA_ID (the remote prefix), passes everything else through unchanged, and writes a host
record for serve under <home>/state/ssh-hosts/.

Every test puts a fake `ssh` (a bash script that records its arguments) on PATH after the shim, so no ssh ever runs to a
real host. The system tools come from a folder of symlinks to /bin and /usr/bin that leaves out `ssh`.
"""

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(os.environ.get("FLOTILLA_REPO") or os.getcwd()).resolve()
SHIM = REPO / "bin" / "ssh"
BASH = shutil.which("bash") or "/bin/bash"
SH = shutil.which("sh") or "/bin/sh"
HOST = "worker1.remote.example.com"
CMD = "cd /tmp/x && setsid nohup ./run.sh > run.log 2>&1 < /dev/null & echo started"
# D1's command, as the user writes it; the destination is index 6 and the first command word (CMD) is index 7, where
# the prefix goes (D1: it goes right before the first command word, after the destination)
D1_ARGS = ["-p", "255", "-i", "~/.ssh/art", "-o", "IdentitiesOnly=yes", "root@worker1.remote.example.com", CMD]
D1_AT = 7

# The remote prefix (Interface, "Remote prefix"): @I@, @N@ and @H@ stand for the id, the name and the home.
PREFIX_TEMPLATE = (
    "export FLOTILLA_ID=@I@ FLOTILLA_NAME=@N@ FLOTILLA_HOME='@H@'; "
    'docker() { case "${1-}" in run|create) _f=$1; shift; command docker "$_f" --label flotilla.session=@N@ --label flotilla.id=@I@ "$@";; '
    'container) case "${2-}" in run|create) _f=$2; shift 2; command docker container "$_f" --label flotilla.session=@N@ --label flotilla.id=@I@ "$@";; *) command docker "$@";; esac;; '
    '*) command docker "$@";; esac; }; [ -n "${BASH_VERSION-}" ] && export -f docker; :; '
)

FAKE_SSH = r"""#!/bin/bash
# fake ssh for tests/test_ssh_shim.py: records its pid and parent pid, counts its runs, prints its arguments one per line
# and writes them NUL-separated to args, copies stdin to FAKE_STDIN_OUT when that is set, exits with FAKE_EXIT (0 by default)
printf '%s %s\n' "$$" "$PPID" > "@DIR@/pid"
printf x >> "@DIR@/count"
: > "@DIR@/args"
for a in "$@"; do printf '%s\n' "$a"; printf '%s\0' "$a" >> "@DIR@/args"; done
if [ -n "$FAKE_STDIN_OUT" ]; then cat > "$FAKE_STDIN_OUT"; fi
exit "${FAKE_EXIT:-0}"
"""

FAKE_DOCKER = r"""#!/bin/bash
# fake docker for tests/test_ssh_shim.py: prints its arguments one per line
for a in "$@"; do printf '%s\n' "$a"; done
"""


def prefix(home, name="a", id_="abc"):
    """The remote prefix (Interface, "Remote prefix") for name, id and home; each ' in home becomes '\\''."""
    quoted = str(home).replace("'", "'\\''")
    return PREFIX_TEMPLATE.replace("@I@", id_).replace("@N@", name).replace("@H@", quoted)


def without_ts(text):
    """The record's lines without the ts line."""
    return [line for line in text.splitlines() if not line.startswith("ts=")]


@pytest.fixture(scope="session")
def farm(tmp_path_factory):
    """A folder of symlinks to every executable in /bin and /usr/bin except ssh, so the shim's own tools resolve while the
    real ssh stays off the PATH."""
    d = tmp_path_factory.mktemp("farm")
    for src in ("/usr/bin", "/bin"):
        for name in os.listdir(src):
            p = os.path.join(src, name)
            if name == "ssh" or (d / name).exists() or (d / name).is_symlink():
                continue
            if os.path.isfile(p) and os.access(p, os.X_OK):
                os.symlink(p, d / name)
    return d


class Fake:
    """The fake ssh in its folder: what it was called with, how often, and as which pid."""

    def __init__(self, folder):
        self.dir = folder

    def reset(self):
        """Forget the previous run."""
        for name in ("args", "count", "pid"):
            (self.dir / name).unlink(missing_ok=True)

    def args(self):
        """The arguments of the last run, byte for byte, or None when the fake was not reached."""
        p = self.dir / "args"
        if not p.exists():
            return None
        return [x.decode() for x in p.read_bytes().split(b"\0")[:-1]]

    def count(self):
        """How many times the fake ran."""
        p = self.dir / "count"
        return len(p.read_bytes()) if p.exists() else 0

    def pids(self):
        """(pid, parent pid) of the last run."""
        pid, ppid = (self.dir / "pid").read_text().split()
        return int(pid), int(ppid)


class World:
    """One test's setup: a fake ssh behind the shim, the home (HOME), the flotilla home with its record folder, a cwd."""

    def __init__(self, root, farm):
        self.root = root
        self.farm = farm
        self.home = root / "home"
        self.flot = root / "h"
        self.hosts = self.flot / "state" / "ssh-hosts"
        self.cwd = root / "cwd"
        self.home.mkdir()
        self.hosts.mkdir(parents=True)
        self.cwd.mkdir()
        fake_dir = root / "fake"
        fake_dir.mkdir()
        (fake_dir / "ssh").write_text(FAKE_SSH.replace("@DIR@", str(fake_dir)))
        (fake_dir / "ssh").chmod(0o755)
        self.fake = Fake(fake_dir)
        remote = root / "remote-docker"
        remote.mkdir()
        (remote / "docker").write_text(FAKE_DOCKER)
        (remote / "docker").chmod(0o755)
        self.remote_docker = remote

    @property
    def path(self):
        """PATH as the tests set it: the shim's folder, the fake's folder, then the system tools without ssh."""
        return f"{SHIM.parent}:{self.fake.dir}:{self.farm}"

    def env_for(self, extra=None, path=None):
        """The shim's environment: the session a with id abc and this home; `extra` sets or, with None, unsets."""
        e = {"PATH": path or self.path, "HOME": str(self.home), "PWD": str(self.cwd), "FLOTILLA_NAME": "a",
             "FLOTILLA_ID": "abc", "FLOTILLA_HOME": str(self.flot), "FLOTILLA_SSH_HOSTS": "*.remote.example.com"}
        for k, v in (extra or {}).items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def run(self, args, env=None, path=None, stdin_text=None):
        """Run the shim with args; returns (the Popen, stdout, stderr)."""
        assert SHIM.is_file(), f"{SHIM} does not exist yet: the shim under test is missing"
        self.fake.reset()
        p = subprocess.Popen([str(SHIM), *args], env=self.env_for(env, path), cwd=self.cwd,
                             stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = p.communicate(stdin_text, timeout=30)
        return p, out, err

    def sh(self, script, path, extra=None):
        """Run a bash command line with `ssh` found on PATH (as a caller would run it); returns the CompletedProcess."""
        assert SHIM.is_file(), f"{SHIM} does not exist yet: the shim under test is missing"
        self.fake.reset()
        try:
            return subprocess.run([BASH, "-c", script], env=self.env_for(extra, path), cwd=self.cwd,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{script!r} did not return within 20 s: the shims loop")

    def remote(self, shell, text):
        """Run the joined words as a remote login shell would: with the fake docker on PATH and no flotilla variables."""
        return subprocess.run([shell, "-c", text], env={"PATH": f"{self.remote_docker}:{self.farm}"}, cwd=self.cwd,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)

    def remote_text(self, cmd, extra=None):
        """The text ssh sends for the command `cmd` run by the shim: the fake's words after the destination, joined."""
        p, out, err = self.run([HOST, cmd], env=extra)
        assert p.returncode == 0, (p.returncode, out, err)
        got = self.fake.args()
        assert got is not None and got[0] == HOST, got
        return " ".join(got[1:])

    def tagged(self, args, at, home=None):
        """What the fake should get: args with the prefix inserted once, right before the word at index `at`."""
        return args[:at] + [prefix(home or self.flot)] + args[at:]

    def records(self):
        """The record files under the record folder: name -> text."""
        if not self.hosts.is_dir():
            return {}
        return {p.name: p.read_text() for p in self.hosts.iterdir()}

    def record(self, name):
        """The text of the record file `name`; fails, naming the files there are, when it is missing."""
        recs = self.records()
        assert name in recs, f"no record {name} (have {sorted(recs)})"
        return recs[name]

    def clear_records(self):
        """Delete the record files."""
        for p in self.hosts.iterdir():
            p.unlink()


@pytest.fixture
def world(tmp_path, farm):
    """A fresh World for one test."""
    return World(tmp_path, farm)


# ---- D1: the shim tags the remote command, and only that


def test_d1_prefix_goes_once_before_the_command_and_the_rest_is_unchanged(world):
    """D1: `ssh -p 255 -i ~/.ssh/art -o IdentitiesOnly=yes root@worker1.remote.example.com '<cmd>'` reaches the fake as the same
    words, with the remote prefix (Interface) inserted as one argument right before the command."""
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == world.tagged(D1_ARGS, D1_AT)


# ---- D2: what the remote shell does with the prefix


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_remote_shell_exports_the_three_variables(world, shell):
    """D2: `env | grep ^FLOTILLA_` run on the remote side prints FLOTILLA_HOME=/h/flot, FLOTILLA_ID=abc and
    FLOTILLA_NAME=a, under sh -c and bash -c."""
    text = world.remote_text("env | grep ^FLOTILLA_", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert sorted(p.stdout.splitlines()) == ["FLOTILLA_HOME=/h/flot", "FLOTILLA_ID=abc", "FLOTILLA_NAME=a"]


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_docker_run_gets_the_labels(world, shell):
    """D2: `docker run -d redis` on the remote side makes the fake docker get
    `run --label flotilla.session=a --label flotilla.id=abc -d redis`, under sh -c and bash -c."""
    text = world.remote_text("docker run -d redis", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["run", "--label", "flotilla.session=a", "--label", "flotilla.id=abc", "-d", "redis"]


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_docker_container_create_gets_the_labels(world, shell):
    """D2: `docker container create x` on the remote side makes the fake docker get
    `container create --label flotilla.session=a --label flotilla.id=abc x`, under sh -c and bash -c."""
    text = world.remote_text("docker container create x", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["container", "create", "--label", "flotilla.session=a", "--label",
                                     "flotilla.id=abc", "x"]


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_docker_ps_is_passed_through(world, shell):
    """D2: `docker ps` on the remote side makes the fake docker get `ps`, under sh -c and bash -c."""
    text = world.remote_text("docker ps", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["ps"]


def test_d2_bash_child_gets_the_exported_docker_function(world):
    """D2: under bash -c, `bash -c 'docker run x'` inside the command gets the labels too, because the function is
    exported."""
    text = world.remote_text("bash -c 'docker run x'", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(BASH, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["run", "--label", "flotilla.session=a", "--label", "flotilla.id=abc", "x"]


def test_d2_under_sh_the_prefix_prints_nothing(world):
    """D2: under sh -c (dash), the prefix alone prints nothing to stdout or stderr."""
    text = world.remote_text("true")
    p = world.remote(SH, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout == "" and p.stderr == "", (p.stdout, p.stderr)


def test_d2_under_sh_the_exit_code_is_the_commands(world):
    """D2: under sh -c (dash), the exit code of the whole run is the user's command's: `exit 3` gives 3."""
    text = world.remote_text("exit 3")
    p = world.remote(SH, text)
    assert p.returncode == 3, (p.returncode, p.stdout, p.stderr)


def test_d2_home_with_a_quote_is_quoted_in_the_prefix(world):
    """D2 and the Remote prefix (Interface): a quote in FLOTILLA_HOME is written '\\'' in the prefix, so the remote shell
    sees FLOTILLA_HOME=/h/o'x."""
    text = world.remote_text("env | grep ^FLOTILLA_HOME", extra={"FLOTILLA_HOME": "/h/o'x"})
    p = world.remote(SH, text)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["FLOTILLA_HOME=/h/o'x"]


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_set_u_with_a_bare_docker_call_does_not_fail_on_the_prefix(world, shell):
    """D2: a remote script `set -u; docker; echo inner=$?` (docker with no arguments, after the prefix) runs under sh -c
    and bash -c without the shell exiting: the bare docker exits 0, so inner=0 is printed."""
    text = world.remote_text("set -u; docker; echo inner=$?", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0 and "inner=0" in p.stdout.splitlines(), (p.returncode, p.stdout, p.stderr)


@pytest.mark.parametrize("shell", [SH, BASH], ids=["sh", "bash"])
def test_d2_set_u_with_a_bare_docker_container_call_does_not_fail_on_the_prefix(world, shell):
    """D2: a remote script `set -u; docker container; echo inner=$?` (docker container with no subcommand, after the
    prefix) runs under sh -c and bash -c without the shell exiting: inner=0 is printed."""
    text = world.remote_text("set -u; docker container; echo inner=$?", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(shell, text)
    assert p.returncode == 0 and "inner=0" in p.stdout.splitlines(), (p.returncode, p.stdout, p.stderr)


def test_d2_under_sh_the_remote_commands_first_status_is_zero(world):
    """D2: under sh -c (dash), the remote command's first `echo $?` prints 0: the prefix leaves a status of 0 behind."""
    text = world.remote_text("echo $?", extra={"FLOTILLA_HOME": "/h/flot"})
    p = world.remote(SH, text)
    assert p.returncode == 0 and p.stdout.strip() == "0", (p.returncode, p.stdout, p.stderr)


# ---- D3: command forms


@pytest.mark.parametrize("args, at", [
    (["root@worker1.remote.example.com", "-p", "255", "uptime"], 3),
    (["-p255", "-iKEY", "root@worker1.remote.example.com", "uptime"], 3),
    (["-tt", "-p", "255", "worker1.remote.example.com", "uptime"], 4),
    (["-np", "255", "worker1.remote.example.com", "uptime"], 3),
    (["-o", "Port=255", "-oUser=root", "-o", "IdentityFile /k", "worker1.remote.example.com", "uptime"], 6),
    (["--", "worker1.remote.example.com", "uptime"], 2),
    (["ssh://root@worker1.remote.example.com:255", "uptime"], 1),
    (["WORKER1.REMOTE.EXAMPLE.COM", "uptime"], 1),
    (["-f", "worker1.remote.example.com", "sleep 9"], 2),
], ids=["options-after-destination", "attached-p-and-i", "tt", "combined-np", "o-options", "double-dash", "url",
        "upper-case-host", "f-flag"])
def test_d3_command_forms_are_tagged_before_the_first_command_word(world, args, at):
    """D3: each command form gets the prefix once, right before its first command word; options before and after the
    destination, combined flags, -o forms, `--`, an ssh:// URL and an upper-case host are all recognised."""
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == world.tagged(args, at)


# ---- D4: other callers that find ssh on PATH


@pytest.mark.parametrize("script, want_args", [
    ('R="ssh -p 255 worker1.remote.example.com"; $R \'uptime\'', ["-p", "255", HOST, "uptime"]),
    ("timeout 110 ssh worker1.remote.example.com uptime", [HOST, "uptime"]),
    ("env X=1 ssh worker1.remote.example.com uptime", [HOST, "uptime"]),
], ids=["variable", "timeout", "env"])
def test_d4_other_callers_reach_the_shim_and_tag_the_command(world, script, want_args):
    """D4: `$R 'uptime'` with R="ssh -p 255 worker1.remote.example.com", `timeout 110 ssh ...` and `env X=1 ssh ...` each reach the
    shim, because they find ssh on PATH, and the fake gets the prefix before `uptime`."""
    p = world.sh(script, world.path)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    at = want_args.index("uptime")
    assert world.fake.args() == world.tagged(want_args, at)


# ---- D5: what passes through unchanged


@pytest.mark.parametrize("args", [
    ["root@worker1.remote.example.com"],
    ["-N", "-L", "8005:127.0.0.1:8005", HOST],
    ["-W", "[x]:22", HOST],
    ["-O", "check", HOST],
    ["-s", HOST, "sftp"],
    ["-G", HOST],
    ["-V"],
    ["git@gitlab.example.com"],
    ["git@gitlab.example.com", "git-upload-pack", "alice/flotilla.git"],
    ["-T", "git@gitlab.example.com"],
    ["git@worker1.remote.example.com", "uptime"],
    ["db01.example.com", "uptime"],
    ["ssh6.vast.ai", "uptime"],
], ids=["login", "forward", "stdio-forward", "control", "subsystem", "config", "version", "git-login",
        "git-upload", "git-test", "git-user-on-raven", "host-not-listed", "vast"])
def test_d5_passes_through_unchanged_and_records_nothing(world, args):
    """D5: a login with no command, -N -L, -W, -O, -s, -G, -V, the git host, the user git on any host, and hosts not in
    the list reach the fake exactly as given, with no prefix and no record."""
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


# ---- D6: protocol commands are never tagged


@pytest.mark.parametrize("cmd", [
    "rsync --server -vlogDtpre.iLsfxC . /tmp/x",
    "  /usr/bin/rsync --server -vlogDtpre.iLsfxC . /tmp/x",
    "scp -t /x",
    "/usr/lib/openssh/sftp-server",
    "git-receive-pack 'alice/flotilla.git'",
    "git-upload-archive 'alice/flotilla.git'",
    "git-upload-pack 'alice/flotilla.git'",
], ids=["rsync-server", "rsync-with-blanks-and-path", "scp", "sftp-server", "receive-pack", "upload-archive",
        "upload-pack"])
def test_d6_protocol_commands_are_never_tagged(world, cmd):
    """D6: a command whose first word, with leading blanks and a path stripped, is rsync, scp, sftp-server,
    git-upload-pack, git-receive-pack or git-upload-archive reaches the fake unchanged, on a listed host."""
    args = [HOST, cmd]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


# ---- D7: not a session


def test_d7_without_flotilla_id_nothing_is_tagged_or_recorded(world):
    """D7: without FLOTILLA_ID, `ssh worker1.remote.example.com uptime` passes through unchanged and nothing is recorded."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_ID": None})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


@pytest.mark.parametrize("name", ["a b", "A", "a/b", "a.b"])
def test_d7_a_name_outside_the_allowed_characters_passes_through(world, name):
    """D7: with a FLOTILLA_NAME that does not match [a-z0-9_-]+, the command passes through unchanged and nothing is
    recorded."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_NAME": name})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


@pytest.mark.parametrize("id_", ["ABC", "a b", "x/y"])
def test_d7_an_id_outside_the_allowed_characters_passes_through(world, id_):
    """D7: with a FLOTILLA_ID that does not match [a-z0-9_-]+, the command passes through unchanged and nothing is
    recorded."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_ID": id_})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


# ---- D8: the host list


def test_d8_the_list_decides_which_hosts_are_tagged(world):
    """D8: with FLOTILLA_SSH_HOSTS='*.remote.example.com,box*.example.com', `ssh box3.example.com uptime` is tagged and
    `ssh edge1.example.com uptime` is not."""
    env = {"FLOTILLA_SSH_HOSTS": "*.remote.example.com,box*.example.com"}
    p, out, err = world.run(["box3.example.com", "uptime"], env=env)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == world.tagged(["box3.example.com", "uptime"], 1)
    p, out, err = world.run(["edge1.example.com", "uptime"], env=env)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == ["edge1.example.com", "uptime"]


def test_d8_the_globs_match_without_regard_to_case(world):
    """D8 and the Interface (FLOTILLA_SSH_HOSTS is matched without regard to case): with FLOTILLA_SSH_HOSTS='BOX*.EXAMPLE.COM',
    `ssh box3.example.com uptime` is tagged."""
    p, out, err = world.run(["box3.example.com", "uptime"], env={"FLOTILLA_SSH_HOSTS": "BOX*.EXAMPLE.COM"})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == world.tagged(["box3.example.com", "uptime"], 1)


def test_d8_an_empty_list_tags_nothing(world):
    """D8/D9: with FLOTILLA_SSH_HOSTS set but empty, `ssh worker1.remote.example.com uptime` is not tagged and nothing is recorded."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_SSH_HOSTS": ""})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


def test_d9_unset_ssh_hosts_tags_nothing_and_records_nothing(world):
    """D9: with FLOTILLA_SSH_HOSTS unset, `ssh worker1.remote.example.com uptime` passes through untagged and writes no record."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_SSH_HOSTS": None})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args
    assert world.records() == {}


# ---- D9: exit code, stdin, exec, and argument bytes


def test_d9_the_exit_code_is_the_fakes(world):
    """D9: the shim exits with the fake's exit code: FAKE_EXIT=255 gives 255."""
    p, out, err = world.run([HOST, "uptime"], env={"FAKE_EXIT": "255"})
    assert p.returncode == 255, (p.returncode, out, err)


def test_d9_stdin_reaches_the_fake(world, tmp_path):
    """D9: stdin reaches the fake: the text piped to `ssh worker1.remote.example.com cat` is what the fake reads."""
    got = tmp_path / "stdin.txt"
    p, out, err = world.run([HOST, "cat"], env={"FAKE_STDIN_OUT": str(got)}, stdin_text="hi\n")
    assert p.returncode == 0, (p.returncode, out, err)
    assert got.read_text() == "hi\n"


def test_d9_the_shim_execs_the_fake_so_the_fakes_parent_is_the_callers(world):
    """D9: the shim execs the fake: the fake runs as the shim's process (same pid), and its parent is the process that
    ran the shim."""
    p, out, err = world.run([HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    fake_pid, fake_ppid = world.fake.pids()
    assert fake_pid == p.pid, (fake_pid, p.pid)
    assert fake_ppid == os.getpid(), (fake_ppid, os.getpid())


def test_d9_an_argument_with_space_quote_and_newline_arrives_byte_for_byte(world):
    """D9: an argument with a space, a quote and a newline reaches the fake unchanged; the command word gets the prefix
    before it."""
    cmd = "printf '%s\\n' 'a b' \"q\"\nline2"
    args = [HOST, cmd]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == world.tagged(args, 1)


# ---- D10: no loop


def test_d10_with_the_shim_on_the_path_twice_and_a_symlink_the_fake_is_reached_once(world, tmp_path):
    """D10: with PATH=<repo>/bin:<repo>/bin:<dir with a symlink ssh -> <repo>/bin/ssh>:<fake dir>:<tools>, `ssh raven1
    uptime` reaches the fake once, and the prefix is inserted once."""
    link_dir = tmp_path / "linked"
    link_dir.mkdir()
    (link_dir / "ssh").symlink_to(SHIM)
    path = f"{SHIM.parent}:{SHIM.parent}:{link_dir}:{world.fake.dir}:{world.farm}"
    p = world.sh(f"ssh {HOST} uptime", path)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert world.fake.count() == 1, world.fake.count()
    assert world.fake.args() == world.tagged([HOST, "uptime"], 1)


def test_d10_with_flotilla_ssh_shim_set_the_shim_adds_nothing(world):
    """D10: with FLOTILLA_SSH_SHIM=1 already in the environment, the shim adds nothing: `ssh raven1 uptime` reaches the
    fake as given."""
    args = [HOST, "uptime"]
    p, out, err = world.run(args, env={"FLOTILLA_SSH_SHIM": "1"})
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.fake.args() == args


def test_d10_without_a_real_ssh_it_says_so_and_exits_127(world):
    """D10: with no ssh on the PATH besides the shim, it prints `flotilla: no ssh found on PATH besides <repo>/bin/ssh`
    to stderr and exits 127."""
    p, out, err = world.run([HOST, "uptime"], path=f"{SHIM.parent}:{world.farm}")
    assert p.returncode == 127, (p.returncode, out, err)
    assert err.strip() == f"flotilla: no ssh found on PATH besides {SHIM}", err


# D11 (ssh by absolute path and scp bypass the shim) needs no test: the spec says so.


# ---- D12: the record


def expected_d1_lines(world, ts):
    """The record of D1 in the order the spec gives, with ts as given."""
    return ["host=worker1.remote.example.com", "user=root", "port=255", f"identity={world.home}/.ssh/art", "identities_only=yes",
            "session=abc", f"ts={ts}", "end"]


def test_d12_the_record_after_d1_has_the_fields_in_order_and_mode_600(world):
    """D12: after D1, the record folder holds one file `root@worker1.remote.example.com_255`, mode 600, with the lines host, user,
    port, identity (with $HOME expanded), identities_only, session, ts and end, in that order."""
    before = int(time.time())
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert list(recs) == ["root@worker1.remote.example.com_255"], list(recs)
    path = world.hosts / "root@worker1.remote.example.com_255"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, oct(os.stat(path).st_mode)
    lines = recs["root@worker1.remote.example.com_255"].splitlines()
    assert len(lines) == 8, lines
    assert without_ts(recs["root@worker1.remote.example.com_255"]) == [l for l in expected_d1_lines(world, 0) if not l.startswith("ts=")]
    assert lines[6].startswith("ts=") and lines[7] == "end", lines
    ts = int(lines[6][len("ts="):])
    assert before - 2 <= ts <= int(time.time()) + 2, (ts, before)


def test_d12_a_relative_identity_is_made_absolute_with_pwd(world):
    """D12: a relative identity path is made absolute with $PWD: `-i keys/art` is recorded as <PWD>/keys/art."""
    args = ["-i", "keys/art", HOST, "uptime"]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    text = world.record("-@worker1.remote.example.com_-")
    assert f"identity={world.cwd}/keys/art" in text.splitlines(), text


def test_d12_the_host_is_lowercased_in_the_record_and_its_name(world):
    """D12: the host is lowercased: `ssh WORKER1.REMOTE.EXAMPLE.COM uptime` writes host=worker1.remote.example.com, in the file
    `-@worker1.remote.example.com_-`, where a field that was not given is `-`."""
    p, out, err = world.run(["WORKER1.REMOTE.EXAMPLE.COM", "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert list(recs) == ["-@worker1.remote.example.com_-"], list(recs)
    assert "host=worker1.remote.example.com" in recs["-@worker1.remote.example.com_-"].splitlines()


def test_d12_a_field_that_was_not_given_is_empty(world):
    """D12: `ssh worker1.remote.example.com uptime` gives `user=` and `port=` with no value, and no identity line has a value."""
    p, out, err = world.run([HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    lines = world.record("-@worker1.remote.example.com_-").splitlines()
    assert "user=" in lines and "port=" in lines, lines
    assert all(l == "identity=" for l in lines if l.startswith("identity=")), lines


def test_d12_the_file_name_replaces_characters_outside_the_set_with_underscore(world):
    """D12: the file name uses `_` for each character outside [A-Za-z0-9.@_-]: user `a+b` gives `a_b@worker1.remote.example.com_-`,
    and the user line keeps the value `a+b`."""
    p, out, err = world.run(["a+b@worker1.remote.example.com", "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert list(recs) == ["a_b@worker1.remote.example.com_-"], list(recs)
    assert "user=a+b" in recs["a_b@worker1.remote.example.com_-"].splitlines()


def test_d12_identities_are_one_line_each_in_the_order_given(world):
    """D12: each identity is a line of its own, in the order given: `-i /k/one -i /k/two` gives identity=/k/one then
    identity=/k/two."""
    p, out, err = world.run(["-i", "/k/one", "-i", "/k/two", HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert len(recs) == 1, list(recs)
    lines = next(iter(recs.values())).splitlines()
    assert [l for l in lines if l.startswith("identity=")] == ["identity=/k/one", "identity=/k/two"], lines


# ---- D13: the same record from -o options, and from the URL


def test_d13_the_same_options_as_o_give_the_same_record(world):
    """D13: `-o User=root -o Port=255 -o IdentityFile=~/.ssh/art -oIdentitiesOnly=yes` gives the same file name and the
    same lines as D1, except ts."""
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    first = world.records()
    world.clear_records()
    args = ["-o", "User=root", "-o", "Port=255", "-o", "IdentityFile=~/.ssh/art", "-oIdentitiesOnly=yes", HOST, CMD]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    second = world.records()
    assert list(second) == list(first) == ["root@worker1.remote.example.com_255"], (list(first), list(second))
    name = "root@worker1.remote.example.com_255"
    assert without_ts(second[name]) == without_ts(first[name]), (first[name], second[name])


def test_d13_the_url_gives_the_user_and_the_port(world):
    """D13: `ssh ssh://root@worker1.remote.example.com:255 uptime` writes user=root and port=255 from the URL, in the file
    `root@worker1.remote.example.com_255`."""
    p, out, err = world.run(["ssh://root@worker1.remote.example.com:255", "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert list(recs) == ["root@worker1.remote.example.com_255"], list(recs)
    lines = recs["root@worker1.remote.example.com_255"].splitlines()
    assert "user=root" in lines and "port=255" in lines and "host=worker1.remote.example.com" in lines, lines


# ---- D14: a second call rewrites; another port is another file


def test_d14_a_second_call_with_the_same_user_host_and_port_rewrites_the_file_with_a_new_ts(world):
    """D14: a second call with the same user, host and port rewrites the file with a new ts. The file is seeded with an
    old record, so the test does not need to wait a second."""
    name = "root@worker1.remote.example.com_255"
    (world.hosts / name).write_text("host=worker1.remote.example.com\nuser=root\nport=255\nsession=old\nts=1\nend\n")
    before = int(time.time())
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    recs = world.records()
    assert list(recs) == [name], list(recs)
    lines = recs[name].splitlines()
    assert "session=abc" in lines and "session=old" not in lines, lines
    ts = int(next(l for l in lines if l.startswith("ts="))[3:])
    assert ts >= before - 2 and ts > 1, (ts, before)


def test_d14_another_port_writes_a_second_file(world):
    """D14: after D1 (port 255), a call with another port (`-p 2222`) writes a second file, and the first stays."""
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    p, out, err = world.run(["-p", "2222", "root@worker1.remote.example.com", "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert set(world.records()) == {"root@worker1.remote.example.com_255", "root@worker1.remote.example.com_2222"}, list(world.records())


# ---- D15: what is never recorded


def test_d15_the_command_is_never_recorded(world):
    """D15: after D1, no record file contains the command: grepping the record folder for run.sh finds nothing."""
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    assert world.records(), "no record was written, so the check would be empty"
    for text in world.records().values():
        assert "run.sh" not in text and "setsid" not in text, text


def test_d15_other_options_and_proxy_settings_are_never_recorded(world):
    """D15: -F, -J and other -o options (ProxyCommand, SendEnv) are never recorded, only the fields D12 lists."""
    args = ["-F", "/cfgmarker/ssh_config", "-J", "jumpmarker.example", "-o", "ProxyCommand=echo otheroptmarker",
            "-o", "SendEnv=LC_*", "-p", "255", "root@worker1.remote.example.com", "uptime"]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    text = world.record("root@worker1.remote.example.com_255")
    for marker in ("cfgmarker", "jumpmarker", "otheroptmarker", "ProxyCommand", "ProxyJump", "SendEnv"):
        assert marker not in text, (marker, text)
    lines = text.splitlines()
    keys = {l.split("=", 1)[0] for l in lines}
    # D12: a given identity is one line each; with no -i given there is no identity line with a value
    assert keys <= {"host", "user", "port", "identity", "identities_only", "session", "ts", "end"}, keys
    assert {"host", "user", "port", "identities_only", "session", "ts", "end"} <= keys, keys
    assert all(l == "identity=" for l in lines if l.startswith("identity=")), lines


def test_d15_environment_values_and_key_contents_are_never_recorded(world, tmp_path):
    """D15: environment values and the key's contents are not recorded: the shim's own environment carries a marker
    value, and the identity file holds a marker, and neither appears in the record."""
    key = tmp_path / "art"
    key.write_text("KEYBODY-marker-123\n")
    p, out, err = world.run(["-i", str(key), HOST, "uptime"], env={"MARKER_ENV_VALUE": "envmarker-xyz"})
    assert p.returncode == 0, (p.returncode, out, err)
    text = world.record("-@worker1.remote.example.com_-")
    assert "KEYBODY" not in text and "envmarker" not in text, text
    assert f"identity={key}" in text.splitlines(), text


# ---- D16: a record folder that is missing or not writable


def test_d16_a_missing_record_folder_still_tags_and_runs_silently(world, tmp_path):
    """D16: with FLOTILLA_HOME set but its state/ssh-hosts missing, the command is still tagged, runs, and nothing is
    printed on stderr."""
    home = tmp_path / "nohome"
    p, out, err = world.run(D1_ARGS, env={"FLOTILLA_HOME": str(home)})
    assert p.returncode == 0, (p.returncode, out, err)
    assert err == "", err
    assert world.fake.args() == world.tagged(D1_ARGS, D1_AT, home=home)


def test_d16_a_record_folder_that_cannot_be_written_still_tags_and_runs_silently(world):
    """D16: when <home>/state/ssh-hosts cannot be written (here it is a file), the command is still tagged, runs, and
    nothing is printed on stderr."""
    world.hosts.rmdir()
    world.hosts.write_text("not a folder\n")
    p, out, err = world.run(D1_ARGS)
    assert p.returncode == 0, (p.returncode, out, err)
    assert err == "", err
    assert world.fake.args() == world.tagged(D1_ARGS, D1_AT)


def test_d16_without_flotilla_home_the_record_goes_to_home_flotilla(world):
    """D16: with FLOTILLA_HOME unset, the record folder is $HOME/flotilla/state/ssh-hosts, and the record goes there.
    The prefix's FLOTILLA_HOME text is not pinned here (the spec does not say what it is when unset)."""
    hh = world.root / "hh"
    folder = hh / "flotilla" / "state" / "ssh-hosts"
    folder.mkdir(parents=True)
    p, out, err = world.run(D1_ARGS, env={"HOME": str(hh), "FLOTILLA_HOME": None})
    assert p.returncode == 0, (p.returncode, out, err)
    assert [x.name for x in folder.iterdir()] == ["root@worker1.remote.example.com_255"]
    got = world.fake.args()
    assert len(got) == len(D1_ARGS) + 1, got
    assert got[:D1_AT] == D1_ARGS[:D1_AT] and got[D1_AT + 1:] == D1_ARGS[D1_AT:], got
    assert got[D1_AT].startswith("export FLOTILLA_ID=abc FLOTILLA_NAME=a"), got[D1_AT]


# ---- D17: builtins only


def test_d17_the_shim_runs_and_records_with_no_coreutils_on_the_path(world, tmp_path):
    """D17: with a PATH that holds no coreutils (only bash, and the fake's folder), the shim still tags the command and
    writes the record with mode 600, and prints nothing."""
    bashonly = tmp_path / "bashonly"
    bashonly.mkdir()
    (bashonly / "bash").symlink_to(BASH)
    path = f"{SHIM.parent}:{world.fake.dir}:{bashonly}"
    p, out, err = world.run(D1_ARGS, path=path)
    assert p.returncode == 0, (p.returncode, out, err)
    assert err == "", err
    assert world.fake.args() == world.tagged(D1_ARGS, D1_AT)
    recs = world.records()
    assert list(recs) == ["root@worker1.remote.example.com_255"], list(recs)
    assert stat.S_IMODE(os.stat(world.hosts / "root@worker1.remote.example.com_255").st_mode) == 0o600


# ---- K1 to K4: the session's known_hosts file (specs/ssh-known-hosts.md)


def known_lines(world):
    """The known_hosts= values of the one record file, in the order written; fails when there is not one record."""
    recs = world.records()
    assert len(recs) == 1, (sorted(recs), "one record file is expected")
    return [l[len("known_hosts="):] for l in next(iter(recs.values())).splitlines() if l.startswith("known_hosts=")]


KH_FORMS = {
    "equals": ["-o", "UserKnownHostsFile=/k/kh"],
    "no_space": ["-oUserKnownHostsFile=/k/kh"],
    "key_value_in_one_arg": ["-o", "UserKnownHostsFile /k/kh"],
}


@pytest.mark.parametrize("opts", list(KH_FORMS.values()), ids=list(KH_FORMS))
def test_k1_each_of_the_three_o_forms_records_the_file(world, opts):
    """K1: `-o UserKnownHostsFile=X`, `-oUserKnownHostsFile=X` and `-o UserKnownHostsFile X` each give one record line
    known_hosts=/k/kh."""
    p, out, err = world.run([*opts, HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == ["/k/kh"], known_lines(world)


def test_k1_several_files_in_the_option_are_kept_in_order(world):
    """K1: `-o UserKnownHostsFile=/k/one /k/two /k/three` (space-separated) gives known_hosts=/k/one, then /k/two, then
    /k/three."""
    p, out, err = world.run(["-o", "UserKnownHostsFile=/k/one /k/two /k/three", HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == ["/k/one", "/k/two", "/k/three"], known_lines(world)


def test_k1_a_relative_file_is_made_absolute_with_pwd(world):
    """K1: a relative `-o UserKnownHostsFile=kh/jarvis` is recorded as known_hosts=<PWD>/kh/jarvis."""
    p, out, err = world.run(["-o", "UserKnownHostsFile=kh/jarvis", HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == [f"{world.cwd}/kh/jarvis"], known_lines(world)


def test_k1_a_tilde_in_the_file_is_expanded_with_home(world):
    """K1: `-o UserKnownHostsFile=~/.ssh/kh` is recorded with ~ expanded to $HOME: known_hosts=<HOME>/.ssh/kh."""
    p, out, err = world.run(["-o", "UserKnownHostsFile=~/.ssh/kh", HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == [f"{world.home}/.ssh/kh"], known_lines(world)


def test_k3_a_path_with_a_newline_is_not_recorded_and_the_others_are(world):
    """K3: in `-o UserKnownHostsFile=/k/good /k/bad<newline>name` the second path has a newline the record format cannot
    hold, so only known_hosts=/k/good is recorded and the record file still holds its other lines."""
    p, out, err = world.run(["-o", "UserKnownHostsFile=/k/good /k/bad\nname", HOST, "uptime"])
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == ["/k/good"], known_lines(world)
    text = next(iter(world.records().values()))
    assert "host=worker1.remote.example.com" in text.splitlines(), text


def test_k4_global_known_hosts_and_strict_host_checking_are_not_recorded(world):
    """K4: `-o GlobalKnownHostsFile=/g/known -o StrictHostKeyChecking=no` given with `-o UserKnownHostsFile=/k/mine` leave
    no trace in the record: only known_hosts=/k/mine is there, and no /g/known, GlobalKnownHostsFile or
    StrictHostKeyChecking line."""
    args = ["-o", "GlobalKnownHostsFile=/g/known", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/k/mine",
            HOST, "uptime"]
    p, out, err = world.run(args)
    assert p.returncode == 0, (p.returncode, out, err)
    assert known_lines(world) == ["/k/mine"], known_lines(world)
    text = next(iter(world.records().values()))
    for marker in ("/g/known", "GlobalKnownHostsFile", "StrictHostKeyChecking"):
        assert marker not in text, (marker, text)
