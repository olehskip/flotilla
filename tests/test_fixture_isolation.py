"""D6 / D11: cleanup must remain isolated from processes outside a test's FLOTILLA_HOME."""

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import Flotilla, _process_start, wait_for

TESTS_DIR = Path(__file__).resolve().parent


def test_cleanup_ignores_unrelated_pid_written_to_serve_pid():
    """D11: a bogus state/serve.pid holding the test process's own PID is never signaled on cleanup."""
    f = Flotilla()
    try:
        f.state.mkdir(mode=0o700, exist_ok=True)
        (f.state / "serve.pid").write_text(json.dumps({"pid": os.getpid(), "start": _process_start(os.getpid())}))
    finally:
        f.cleanup()
    # We are still alive and base folder is removed.
    assert not f.base.exists()


def test_cleanup_kills_detached_process_with_matching_flotilla_home():
    """D11: Flotilla.cleanup() terminates a detached setsid process carrying FLOTILLA_HOME=<f.home>."""
    f = Flotilla()
    env = f.env()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pid = proc.pid
    assert _process_start(pid) is not None
    f.cleanup()
    proc.wait(timeout=5)
    assert wait_for(lambda: _process_start(pid) is None, 5, 0.02)


def test_preloaded_servers_are_separate_and_keep_the_launch_gate(sdk_preloader):
    """D3: fork fresh servers with distinct homes, private gates and real SIGTERM shutdown."""
    for name in ("first", "second"):
        board = Flotilla()
        try:
            board.warm_serve = sdk_preloader
            board.start_server()
            pid = board.server.pid
            assert os.getsid(pid) == pid
            assert board.board()["sessions"] == {}
            assert board.http("/")[2] == board.index_html.encode()
            (board.out / f"launch-gate-{name}").write_text("fail")
            result = board.cli("new", name)
            assert result.returncode != 0, result
            assert (board.out / f"launch-paused-{name}").exists()
            assert board.stop_server() == 0
            assert _process_start(pid) is None
            assert not board.sock.exists()
        finally:
            board.cleanup()


def test_preloaded_server_recovers_after_external_down_and_cleanup(sdk_preloader):
    """External flotilla down and bypassed stop_server leave the shared preloader clean."""
    board = Flotilla()
    try:
        board.warm_serve = sdk_preloader
        board.start_server()
        first_pid = board.server.pid
        assert board.cli("down").returncode == 0
        assert wait_for(lambda: _process_start(first_pid) is None, 5, 0.02)
        board.start_server()
        second_pid = board.server.pid
        assert second_pid != first_pid
        board.server = None  # simulate bypassed stop_server
    finally:
        board.cleanup()
    assert wait_for(lambda: _process_start(second_pid) is None, 5, 0.02)
    assert sdk_preloader.poll() is not None


def test_xdist_group_and_serial_pin_to_single_worker(tmp_path):
    """conftest keeps module-level xdist_group and @pytest.mark.serial tests on one worker under --dist loadgroup."""
    records = tmp_path / "records"
    records.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "conftest.py").write_text(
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
pytest_collection_modifyitems = _mod.pytest_collection_modifyitems
""".lstrip()
    )
    (tmp_path / "test_grouped.py").write_text(
        f"""
import json
import os
import time
from pathlib import Path
import pytest

pytestmark = pytest.mark.xdist_group("alpha")
RECORDS = Path({str(records)!r})


def _record(request, name):
    time.sleep(0.05)
    (RECORDS / f"alpha_{{name}}.json").write_text(
        json.dumps({{"group": "alpha", "nodeid": request.node.nodeid, "worker": os.environ.get("PYTEST_XDIST_WORKER")}})
    )


def test_alpha_one(request):
    _record(request, "one")


@pytest.mark.parametrize("idx", [1, 2, 3])
def test_alpha_param(request, idx):
    _record(request, f"p{{idx}}")
""".lstrip()
    )
    (tmp_path / "test_serial.py").write_text(
        f"""
import json
import os
import time
from pathlib import Path
import pytest

RECORDS = Path({str(records)!r})


def _record(request, name):
    time.sleep(0.05)
    (RECORDS / f"serial_{{name}}.json").write_text(
        json.dumps({{"group": "serial", "nodeid": request.node.nodeid, "worker": os.environ.get("PYTEST_XDIST_WORKER")}})
    )


@pytest.mark.serial
def test_serial_one(request):
    _record(request, "one")


@pytest.mark.serial
@pytest.mark.parametrize("idx", [1, 2, 3])
def test_serial_param(request, idx):
    _record(request, f"p{{idx}}")
""".lstrip()
    )

    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_XDIST_")}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(tmp_path / "pytest.ini"),
            "-n",
            "2",
            "--dist",
            "loadgroup",
            str(tmp_path / "test_grouped.py"),
            str(tmp_path / "test_serial.py"),
        ],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    rows = [json.loads(p.read_text()) for p in sorted(records.glob("*.json"))]
    alpha = [r for r in rows if r["group"] == "alpha"]
    serial = [r for r in rows if r["group"] == "serial"]
    assert len(alpha) == 4, rows
    assert len(serial) == 4, rows
    assert all(r["nodeid"].endswith("@alpha") for r in alpha), alpha
    assert all(r["nodeid"].endswith("@serial") for r in serial), serial

    alpha_workers = {r["worker"] for r in alpha}
    serial_workers = {r["worker"] for r in serial}
    assert len(alpha_workers) == 1 and next(iter(alpha_workers)).startswith("gw"), alpha
    assert len(serial_workers) == 1 and next(iter(serial_workers)).startswith("gw"), serial
    assert alpha_workers != serial_workers, (alpha_workers, serial_workers)
