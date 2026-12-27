"""Tests for specs/processes.md D36-D39: bin/docker, the shim that adds the session's flotilla.session and flotilla.id
labels to `docker run` and `docker create`, passes everything else through unchanged, and never runs itself.

Every test puts a fake `docker` (a bash script that prints its arguments one per line) on PATH after the shim. The real
docker is never run: the system tools come from a folder of symlinks to /bin and /usr/bin that leaves out `docker`.
"""

import os
import shutil
import subprocess

import pytest
from conftest import REPO

SHIM = REPO / "bin" / "docker"

FAKE_DOCKER = r"""#!/bin/bash
# fake docker for tests/test_docker_shim.py: records its pid, prints its arguments one per line, copies stdin to
# FAKE_STDIN_OUT when that is set, and exits with FAKE_EXIT (0 by default)
printf '%s\n' "$$" > "@DIR@/pid"
for a in "$@"; do printf '%s\n' "$a"; done
if [ -n "$FAKE_STDIN_OUT" ]; then cat > "$FAKE_STDIN_OUT"; fi
exit "${FAKE_EXIT:-0}"
"""

# the labels the shim adds for session a with stable id abc (D36's L)
S = ["--label", "flotilla.session=a"]
I = ["--label", "flotilla.id=abc"]
L = [*S, *I]


@pytest.fixture(scope="session")
def farm(tmp_path_factory):
    """A folder of symlinks to every executable in /bin and /usr/bin except docker, so the shim's own tools resolve
    while the real docker stays off the PATH."""
    d = tmp_path_factory.mktemp("farm")
    for src in ("/usr/bin", "/bin"):
        for name in os.listdir(src):
            p = os.path.join(src, name)
            if name == "docker" or (d / name).exists() or (d / name).is_symlink():
                continue
            if os.path.isfile(p) and os.access(p, os.X_OK):
                os.symlink(p, d / name)
    return d


@pytest.fixture
def fake(tmp_path, farm):
    """A folder with the fake docker; returns the folder."""
    d = tmp_path / "fake"
    d.mkdir()
    script = d / "docker"
    script.write_text(FAKE_DOCKER.replace("@DIR@", str(d)))
    script.chmod(0o755)
    return d


def path_for(fake, farm):
    return f"{SHIM.parent}:{fake}:{farm}"


def run_shim(args, env, stdin_text=None):
    """Run the shim with these arguments and env; return (the Popen, stdout, stderr)."""
    assert SHIM.is_file(), f"{SHIM} does not exist yet: the shim under test is missing"
    p = subprocess.Popen([str(SHIM), *args], env=env,
                         stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate(stdin_text, timeout=30)
    return p, out, err


def fake_args(fake, args, farm, name="a", id_="abc", extra_env=None):
    """Run the shim with FLOTILLA_NAME and FLOTILLA_ID (or the ones given) and return what the fake got."""
    env = {"PATH": path_for(fake, farm)}
    if name is not None:
        env["FLOTILLA_NAME"] = name
    if id_ is not None:
        env["FLOTILLA_ID"] = id_
    env.update(extra_env or {})
    p, out, err = run_shim(args, env)
    assert p.returncode == 0, (p.returncode, out, err)
    return out.splitlines()


# ---- D36: the shim adds the labels after run and create


@pytest.mark.parametrize("args, want", [
    (["run", "-d", "redis"], ["run", *L, "-d", "redis"]),
    (["create", "busybox"], ["create", *L, "busybox"]),
    (["container", "run", "x"], ["container", "run", *L, "x"]),
    (["container", "create", "x"], ["container", "create", *L, "x"]),
    (["--context", "ctx", "run", "x"], ["--context", "ctx", "run", *L, "x"]),
], ids=["run", "create", "container-run", "container-create", "global-option-context"])
def test_d36_run_and_create_get_both_labels(fake, farm, args, want):
    """D36: with FLOTILLA_NAME=a and FLOTILLA_ID=abc, the shim adds --label flotilla.session=a and --label
    flotilla.id=abc right after the run or create word, after any global option that takes a value."""
    assert fake_args(fake, args, farm) == want


@pytest.mark.parametrize("args, env, want", [
    (["run", "x"], {"FLOTILLA_NAME": "a"}, ["run", "--label", "flotilla.session=a", "x"]),
    (["run", "x"], {"FLOTILLA_ID": "abc"}, ["run", "--label", "flotilla.id=abc", "x"]),
], ids=["only-name", "only-id"])
def test_d36_only_one_flotilla_variable_adds_only_its_label(fake, farm, args, env, want):
    """D36: with only FLOTILLA_NAME=a set, `docker run x` gives `run --label flotilla.session=a x`; with only
    FLOTILLA_ID=abc, `run --label flotilla.id=abc x`."""
    got = fake_args(fake, args, farm, name=env.get("FLOTILLA_NAME"), id_=env.get("FLOTILLA_ID"))
    assert got == want


@pytest.mark.parametrize("args, want", [
    (["run", "--label", "flotilla.session=b", "x"],
     ["run", "--label", "flotilla.id=abc", "--label", "flotilla.session=b", "x"]),
    (["run", "--label", "flotilla.id=zzz", "x"],
     ["run", "--label", "flotilla.session=a", "--label", "flotilla.id=zzz", "x"]),
], ids=["session-label-given", "id-label-given"])
def test_d36_a_label_already_given_is_not_added_again(fake, farm, args, want):
    """D36: each label is added only when the command has no label of that key: a given flotilla.session=b keeps
    its place and the shim adds only flotilla.id=abc, and the other way round."""
    assert fake_args(fake, args, farm) == want


# ---- D37: what the user gives is unchanged


@pytest.mark.parametrize("args", [
    ["run", "--label", "flotilla.session=b", "--label", "flotilla.id=zzz", "x"],
    ["run", "--label=flotilla.session=b", "--label=flotilla.id=zzz", "x"],
    ["run", "-l", "flotilla.session=b", "-l", "flotilla.id=zzz", "x"],
    ["run", "-lflotilla.session=b", "-lflotilla.id=zzz", "x"],
    ["ps", "-a"],
    ["compose", "up", "-d"],
    ["stop", "x"],
], ids=["long-label", "long-label-equals", "short-label", "short-label-attached", "ps", "compose", "stop"])
def test_d37_given_labels_and_other_commands_reach_docker_unchanged(fake, farm, args):
    """D37: with FLOTILLA_NAME=a and FLOTILLA_ID=abc, a command that already has both labels (in any of the four label
    forms), or is not run or create, reaches docker exactly as given."""
    assert fake_args(fake, args, farm) == args


def test_d37_without_flotilla_variables_run_is_unchanged(fake, farm):
    """D37: without FLOTILLA_NAME and FLOTILLA_ID, `docker run x` reaches docker as `run x`."""
    assert fake_args(fake, ["run", "x"], farm, name=None, id_=None) == ["run", "x"]


# ---- D38: exit code, stdin and exec


def test_d38_exit_code_is_the_fakes(fake, farm):
    """D38: the shim exits with the fake's exit code: FAKE_EXIT=3 gives 3."""
    env = {"PATH": path_for(fake, farm), "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc", "FAKE_EXIT": "3"}
    p, _, _ = run_shim(["run", "x"], env)
    assert p.returncode == 3


def test_d38_stdin_reaches_the_fake(fake, farm, tmp_path):
    """D38: stdin reaches the fake: the text piped to `docker run -i x` is what the fake reads."""
    got = tmp_path / "stdin.txt"
    env = {"PATH": path_for(fake, farm), "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc",
           "FAKE_STDIN_OUT": str(got)}
    p, _, err = run_shim(["run", "-i", "x"], env, stdin_text="hello from the pipe\n")
    assert p.returncode == 0, err
    assert got.read_text() == "hello from the pipe\n"


def test_d38_the_shim_execs_the_fake(fake, farm):
    """D38: the shim execs the fake, so the fake runs in the shim's own process: its pid is the pid the shim was
    started with."""
    env = {"PATH": path_for(fake, farm), "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc"}
    p, _, err = run_shim(["run", "x"], env)
    assert p.returncode == 0, err
    fake_pid = int((fake / "pid").read_text())
    assert fake_pid == p.pid, (fake_pid, p.pid)


# ---- D39: no loop


def test_d39_fake_is_reached_once_when_the_shim_is_linked_on_the_path(fake, farm, tmp_path):
    """D39: with PATH=<repo>/bin:<repo>/bin:<dir with a symlink docker -> <repo>/bin/docker>:<fake dir>, docker run x
    resolves to the shim, the shim skips itself and the symlink, and the fake is reached once with the labels."""
    link_dir = tmp_path / "linked"
    link_dir.mkdir()
    (link_dir / "docker").symlink_to(SHIM)
    path = f"{SHIM.parent}:{SHIM.parent}:{link_dir}:{fake}:{farm}"
    env = {"PATH": path, "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc"}
    p = subprocess.run(["docker", "run", "x"], env=env, capture_output=True, text=True, timeout=20)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["run", *L, "x"], p.stdout


def test_d39_without_a_real_docker_it_says_so_and_exits_127(farm, tmp_path):
    """D39: with no docker on the PATH besides the shim, it prints `flotilla: no docker found on PATH besides
    <repo>/bin/docker` to stderr and exits 127."""
    env = {"PATH": f"{SHIM.parent}:{farm}", "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc"}
    p, out, err = run_shim(["run", "x"], env)
    assert p.returncode == 127, (p.returncode, out, err)
    assert err.strip() == f"flotilla: no docker found on PATH besides {SHIM}", err


# ---- D39: two copies of the shim on the PATH (two worktrees' bin folders, or a worktree and ~/flotilla/bin)


def two_copies(tmp_path):
    """Two folders, each with its own copy of the shim (a copy is a different file, so the shim's same-file test
    does not see it as itself); returns their paths in PATH order."""
    folders = []
    for name in ("copy1", "copy2"):
        d = tmp_path / name
        d.mkdir()
        shutil.copy(SHIM, d / "docker")
        (d / "docker").chmod(0o755)
        folders.append(d)
    return folders


def test_d39_two_shim_copies_on_the_path_reach_the_fake_once_for_docker_ps(fake, farm, tmp_path):
    """D39: with PATH=<copy1>:<copy2>:<fake dir>:<tools>, `docker ps` reaches the fake exactly once and returns within
    5 s: the first copy hands the command to the fake, not to the second copy, which would hand it back."""
    c1, c2 = two_copies(tmp_path)
    env = {"PATH": f"{c1}:{c2}:{fake}:{farm}"}
    try:
        p = subprocess.run(["docker", "ps"], env=env, capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        pytest.fail("docker ps with two shim copies on PATH did not return within 5 s: the shims loop")
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    assert p.stdout.splitlines() == ["ps"], p.stdout


def test_d39_two_shim_copies_on_the_path_add_each_label_once_to_docker_run(fake, farm, tmp_path):
    """D39: with PATH=<copy1>:<copy2>:<fake dir>:<tools>, FLOTILLA_NAME=a and FLOTILLA_ID=abc, `docker run x` reaches
    the fake once, with --label flotilla.session=a and --label flotilla.id=abc each present exactly once."""
    c1, c2 = two_copies(tmp_path)
    env = {"PATH": f"{c1}:{c2}:{fake}:{farm}", "FLOTILLA_NAME": "a", "FLOTILLA_ID": "abc"}
    try:
        p = subprocess.run(["docker", "run", "x"], env=env, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        pytest.fail("docker run with two shim copies on PATH did not return within 10 s: the shims loop")
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    got = p.stdout.splitlines()
    assert got.count("flotilla.session=a") == 1, got
    assert got.count("flotilla.id=abc") == 1, got
    assert got == ["run", *L, "x"], got


# ---- D39: a shim that is already running adds nothing


def test_d39_with_flotilla_docker_shim_set_the_shim_adds_no_labels_and_reaches_the_fake(fake, farm):
    """D39: with FLOTILLA_DOCKER_SHIM=1 already in the environment (a shim has run before), the shim adds no labels
    even with FLOTILLA_NAME=a and FLOTILLA_ID=abc set, and `docker run x` reaches the fake as `run x`."""
    got = fake_args(fake, ["run", "x"], farm, extra_env={"FLOTILLA_DOCKER_SHIM": "1"})
    assert got == ["run", "x"], got
