"""D14: keep persistent Node worker response deadlines and independent calls."""

import json
import subprocess
import sys

import pytest

import node_runner


@pytest.fixture
def worker(tmp_path):
    """Install an isolated subprocess using the worker's line protocol."""
    processes = []

    def install(script):
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", script],
            cwd=tmp_path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        node_runner._WORKERS[str(tmp_path), None] = proc
        processes.append(proc)
        return proc

    yield install
    node_runner._WORKERS.pop((str(tmp_path), None), None)
    for proc in processes:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()


@pytest.mark.parametrize("partial", [False, True])
def test_worker_response_timeout_reaps_worker(tmp_path, worker, monkeypatch, partial):
    """D14: silence or a partial line cannot hang a persistent worker call."""
    monkeypatch.setattr(node_runner, "_RESPONSE_TIMEOUT_SECONDS", 0.25, raising=False)
    response = json.dumps({"returncode": 0, "stdout": "late", "stderr": ""}) + "\n"
    prefix = response[:8] if partial else ""
    proc = worker(f"""
import sys, time
sys.stdin.readline()
sys.stdout.write({prefix!r})
sys.stdout.flush()
time.sleep(1)
sys.stdout.write({response[len(prefix):]!r})
sys.stdout.flush()
sys.stdin.readline()
""")

    with pytest.raises(subprocess.TimeoutExpired, match="0.25"):
        node_runner.run_node_eval("ignored", tmp_path)

    assert proc.returncode is not None
    assert (str(tmp_path), None) not in node_runner._WORKERS


def test_worker_reads_large_unicode_responses_and_reuses_process(tmp_path, worker):
    """D14: one complete response per call, including data spanning pipe reads."""
    proc = worker("""
import json, sys
for line in sys.stdin:
    payload = json.loads(line)
    print(json.dumps({"returncode": 0, "stdout": payload["script"] + "ø" * 100000, "stderr": ""}, ensure_ascii=False), flush=True)
""")

    for script in ("first", "second"):
        result = node_runner.run_node_eval(script, tmp_path)
        assert (result.returncode, result.stdout, result.stderr) == (0, script + "ø" * 100000, "")
        assert node_runner._WORKERS[str(tmp_path), None] is proc


@pytest.mark.parametrize("broken_write", [False, True])
def test_broken_worker_keeps_standalone_fallback(tmp_path, worker, monkeypatch, broken_write):
    """D14: a broken worker still falls back to standalone Node once."""
    proc = worker("import sys; sys.stdin.read(1)" if broken_write else "import sys; sys.stdin.readline()")
    script = "script" * (100000 if broken_write else 1)
    calls = []

    def standalone(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 3, "output", "error")

    monkeypatch.setattr(node_runner.subprocess, "run", standalone)
    result = node_runner.run_node_eval(script, tmp_path, argv=["argument"])

    assert (result.returncode, result.stdout, result.stderr) == (3, "output", "error")
    assert len(calls) == 1
    assert calls[0][0] == ["node", "-e", script, "argument"]
    assert calls[0][1]["timeout"] == 60
    assert proc.returncode is not None
    assert (str(tmp_path), None) not in node_runner._WORKERS
