"""Literal output evidence used to discover files in the Files view."""

from pathlib import Path

import pytest

from flotilla.infra.file_evidence import output_candidates


@pytest.mark.parametrize(
    ("tool", "args", "result", "paths"),
    [
        ("Write", {"file_path": "a/out.parquet"}, "ok", ["/work/a/out.parquet"]),
        ("Edit", {"file_path": "/work/model.bin"}, "ok", ["/work/model.bin"]),
        ("Edit", {"changes": [{"path": "one"}, {"path": "two"}, {"path": "one"}]}, "ok", ["/work/one", "/work/two"]),
        ("Bash", {"command": 'cd /work && generate > "a/out file"; curl -o two.bin example; make | tee three.bin'},
         "ok", ["/work/a/out file", "/work/two.bin", "/work/three.bin"]),
        ("Bash", {"command": "generate"}, "Wrote /work/four.parquet", ["/work/four.parquet"]),
        ("Read", {"file_path": "/work/input"}, "Ordinary text contains /work/out", []),
        ("Bash", {"command": "cat /work/input; printenv > \"$DEST\"; build > results/*.out"}, "ok", []),
        ("Bash", {"command": "ssh other 'generate > /work/out'"}, "ok", []),
        ("Bash", {"command": "echo '> /work/not-an-operator'; generate > $(printf /work/out)"}, "ok", []),
        ("Bash", {"command": "cat <<'END'\ngenerate > /work/not-a-command\nEND"}, "ok", []),
        ("Bash", {"command": "echo ok"}, "generate > /work/not-a-command", []),
    ],
    ids=["write-relative", "edit", "codex-edit-deduplicates", "shell-destinations", "result-path",
         "input-only", "dynamic-destinations", "ssh", "opaque-arguments", "heredoc", "result-is-not-shell"],
)
def test_d2_output_candidates_return_literal_destinations(tool, args, result, paths):
    """D2: return supported output paths in evidence order without interpreting input-only paths."""
    assert output_candidates(tool, args, result, Path("/work")) == [Path(path) for path in paths]


@pytest.mark.parametrize(
    ("command", "result", "paths"),
    [
        ("docker run -v /work/exports:/data image app -o /data/x.parquet", "ok", ["/work/exports/x.parquet", "/work/exports"]),
        ("docker run -v /work/exports:/data image app", "Wrote /data/x.parquet", ["/work/exports/x.parquet", "/work/exports"]),
        ("docker run -v /work/exports:/data image app", "ok", ["/work/exports"]),
        ("docker run -v outputs:/data image app -o /data/x.parquet", "ok", []),
        ("docker run -v /work/exports:/data:ro image app -o /data/x.parquet", "ok", []),
        ("docker run -v /work/exports:/data image app -o /database/x.parquet", "ok", ["/work/exports"]),
        ("docker run image app -o /data/x.parquet", "ok", []),
        ("ssh other 'docker run -v /work/exports:/data image app -o /data/x.parquet'", "ok", []),
    ],
    ids=["bind-output", "bind-result", "bind-alone", "named-volume", "readonly-bind", "outside-bind",
         "no-bind", "remote-bind"],
)
def test_d3_local_docker_output_maps_only_to_a_writable_bind(command, result, paths):
    """D3: return mapped local output paths before the exact writable bind."""
    assert output_candidates("Bash", {"command": command}, result, Path("/work")) == [Path(path) for path in paths]


def test_d2_output_candidates_are_bounded():
    """D2: at most the first 32 distinct literal candidates are taken from one tool."""
    command = "; ".join(f"generate > out{i}" for i in range(36))
    assert output_candidates("Bash", {"command": command}, "ok", Path("/work")) == [
        Path(f"/work/out{i}") for i in range(32)
    ]
