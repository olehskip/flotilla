"""Tests for specs/backend-ops-wave2.md (D16-D18): flotilla trim-decision-log trimmer and archiver."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st

from flotilla.lifecycle.decision_log import (
    DEFAULT_KEEP_ENTRIES,
    DEFAULT_MAX_KB,
    parse_decision_log,
    trim_decision_log,
)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, **GIT_ENV}
    env.pop("FLOTILLA_RTK_FILTER", None)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        text=True,
        check=check,
        timeout=20,
    )


def _entry(idx: int, body: str = "Decided option A.\nNext: proceed.") -> str:
    return f"## 2026-12-25 10:{idx:02d} Entry {idx}\n{body}\n"


def _cli(cwd: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
    }
    env.pop("FLOTILLA_RTK_FILTER", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "flotilla", "trim-decision-log", *args],
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=20,
    )


# ---- D16: Splitting, retaining by --keep and --max-kb, and archiving


def test_d16_parse_decision_log_ignores_fenced_headings_and_subheadings():
    """D16: parse_decision_log splits only at top-level '## ' lines outside ``` and ~~~ fenced blocks, preserving preamble and ### subheadings."""
    text = (
        "# Decision Log\n\n"
        "Intro note.\n\n"
        "## 2026-12-25 10:00 First\n"
        "### Details\n"
        "```markdown\n"
        "## Not a split inside backticks\n"
        "```\n"
        "After backticks.\n\n"
        "## 2026-12-25 10:01 Second\n"
        "~~~md\n"
        "## Not a split inside tildes\n"
        "~~~\n"
        "Done.\n"
    )
    preamble, entries = parse_decision_log(text)
    assert "# Decision Log" in preamble and "Intro note." in preamble
    assert len(entries) == 2, entries
    assert entries[0].startswith("## 2026-12-25 10:00 First")
    assert "## Not a split inside backticks" in entries[0]
    assert "### Details" in entries[0]
    assert entries[1].startswith("## 2026-12-25 10:01 Second")
    assert "## Not a split inside tildes" in entries[1]

    # No preamble when starting immediately with '## '
    no_pre_p, no_pre_e = parse_decision_log("## 2026-12-25 10:00 Only\nBody.\n")
    assert no_pre_p == ""
    assert len(no_pre_e) == 1

    # No entries
    only_pre_p, only_pre_e = parse_decision_log("# Decision Log\n\nNo entries yet.\n")
    assert "No entries yet." in only_pre_p
    assert only_pre_e == []


def test_d16_defaults_keep_only_max_kb_only_both_and_chronological_append(tmp_path):
    """D16: default (20 / 32 KB), --keep only, --max-kb only (always >=1), both caps, and chronological archive append."""
    assert DEFAULT_KEEP_ENTRIES == 20
    assert DEFAULT_MAX_KB == 32

    # 1. Default (both None): 25 small entries -> keeps newest 20, archives oldest 5
    d1 = tmp_path / "default_keep"
    d1.mkdir()
    p1 = d1 / "decision_log.md"
    p1.write_text("# Decision Log\n\n" + "\n".join(_entry(i) for i in range(25)))
    res1 = trim_decision_log(p1)
    assert set(res1.keys()) == {
        "path",
        "archive_path",
        "total",
        "retained",
        "archived",
        "before_bytes",
        "after_bytes",
        "excluded",
        "dry_run",
    }
    assert (res1["total"], res1["retained"], res1["archived"], res1["dry_run"]) == (25, 20, 5, False)
    arch1 = d1 / "decision_log_archive.md"
    assert arch1.exists()
    assert arch1.read_text().startswith("# Decision Log Archive\n\n")
    _, arch_e = parse_decision_log(arch1.read_text())
    pre_act, act_e = parse_decision_log(p1.read_text())
    assert "# Decision Log" in pre_act
    assert [e.splitlines()[0] for e in arch_e] == [f"## 2026-12-25 10:{i:02d} Entry {i}" for i in range(5)]
    assert [e.splitlines()[0] for e in act_e] == [f"## 2026-12-25 10:{i:02d} Entry {i}" for i in range(5, 25)]

    # Second trim cycle appends chronologically after existing archive entries without duplicating header
    with p1.open("a") as fh:
        fh.write("\n" + "\n".join(_entry(i) for i in range(25, 28)))
    res1b = trim_decision_log(p1, keep=20)
    assert (res1b["total"], res1b["retained"], res1b["archived"]) == (23, 20, 3)
    arch_text = arch1.read_text()
    assert arch_text.count("# Decision Log Archive") == 1
    _, arch_e2 = parse_decision_log(arch_text)
    assert [e.splitlines()[0] for e in arch_e2] == [f"## 2026-12-25 10:{i:02d} Entry {i}" for i in range(8)]

    # 2. Only keep=5 with large entries (> 32 KB total) -> NO byte cap applied, keeps all 5
    d2 = tmp_path / "keep_only"
    d2.mkdir()
    p2 = d2 / "decision_log.md"
    big_body = "x" * 10000
    p2.write_text("# Log\n\n" + "\n".join(_entry(i, big_body) for i in range(7)))
    res2 = trim_decision_log(p2, keep=5)
    assert (res2["retained"], res2["archived"]) == (5, 2)
    assert p2.stat().st_size > 32 * 1024

    # 3. Only max_kb=1 with entries larger than 1 KB -> always retains at least 1 newest entry
    d3 = tmp_path / "max_kb_min_one"
    d3.mkdir()
    p3 = d3 / "decision_log.md"
    p3.write_text("# Log\n\n" + "\n".join(_entry(i, "y" * 2048) for i in range(4)))
    res3 = trim_decision_log(p3, max_kb=1)
    assert (res3["retained"], res3["archived"]) == (1, 3)
    _, act3 = parse_decision_log(p3.read_text())
    assert [e.splitlines()[0] for e in act3] == ["## 2026-12-25 10:03 Entry 3"]

    # 4. Both keep=10 and max_kb=2 -> enforces stricter cap (byte cap)
    d4 = tmp_path / "both_caps"
    d4.mkdir()
    p4 = d4 / "decision_log.md"
    p4.write_text("# Log\n\n" + "\n".join(_entry(i, "z" * 600) for i in range(12)))
    res4 = trim_decision_log(p4, keep=10, max_kb=2)
    assert 1 <= res4["retained"] < 10
    assert p4.stat().st_size <= 2 * 1024
    # No stray temp files left in directory
    assert sorted(p.name for p in d4.iterdir()) == ["decision_log.md", "decision_log_archive.md"]


# ---- D17: Git exclude (repo & linked worktree), edge cases, --dry-run, CLI


def test_d17_git_exclude_regular_repo_linked_worktree_and_outside_git(tmp_path):
    """D17: adds repo-relative archive path to info/exclude idempotently in regular repo and linked worktree; skips outside git or archive outside root."""
    # 1. Regular git repo
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("hi\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    log_path = repo / "decision_log.md"
    log_path.write_text("# Decision Log\n\n" + "\n".join(_entry(i) for i in range(6)))
    res = trim_decision_log(log_path, keep=3)
    assert res["excluded"] is True
    assert _git(repo, "check-ignore", "-q", "decision_log_archive.md", check=False).returncode == 0

    exclude_file = Path(_git(repo, "rev-parse", "--git-path", "info/exclude").stdout.strip())
    if not exclude_file.is_absolute():
        exclude_file = repo / exclude_file
    raw_after_first = exclude_file.read_text()
    assert raw_after_first.endswith("\n")
    assert raw_after_first.splitlines().count("decision_log_archive.md") == 1

    # Re-trimming after adding more entries does NOT duplicate the exclude entry
    with log_path.open("a") as fh:
        fh.write("\n" + _entry(6))
    trim_decision_log(log_path, keep=3)
    assert exclude_file.read_text().splitlines().count("decision_log_archive.md") == 1

    # 2. Linked git worktree (.git is a file, not a directory)
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", "wt-branch", str(wt), "main")
    assert (wt / ".git").is_file()
    sub = wt / "nested"
    sub.mkdir()
    wt_log = sub / "decision_log.md"
    wt_log.write_text("# WT Log\n\n" + "\n".join(_entry(i) for i in range(5)))
    res_wt = trim_decision_log(wt_log, keep=2)
    assert res_wt["excluded"] is True
    assert _git(wt, "check-ignore", "-q", "nested/decision_log_archive.md", check=False).returncode == 0

    # 3. Outside git repo -> skips exclude silently
    non_git = tmp_path / "plain"
    non_git.mkdir()
    plain_log = non_git / "decision_log.md"
    plain_log.write_text("# Plain\n\n" + "\n".join(_entry(i) for i in range(5)))
    res_plain = trim_decision_log(plain_log, keep=2)
    assert res_plain["excluded"] is False
    assert (non_git / "decision_log_archive.md").exists()

    # 4. Custom archive outside repo root -> excluded is False
    ext_arch = tmp_path / "outside_archive.md"
    log_path2 = repo / "sub2" / "decision_log.md"
    log_path2.parent.mkdir()
    log_path2.write_text("# Log2\n\n" + "\n".join(_entry(i) for i in range(5)))
    res_ext = trim_decision_log(log_path2, keep=2, archive_path=ext_arch)
    assert res_ext["excluded"] is False
    assert ext_arch.exists()


def test_d17_edge_cases_dry_run_and_cli(tmp_path):
    """D17: missing file -> exit 2; empty/within-limits -> 0 archived & untouched; invalid flags -> exit 2; --dry-run mutates nothing; dir positional & FLOTILLA_NAME allowed."""
    # Library exceptions
    with pytest.raises(FileNotFoundError):
        trim_decision_log(tmp_path / "does_not_exist.md")
    existing = tmp_path / "decision_log.md"
    existing.write_text("# Log\n\n" + _entry(0))
    for bad_keep in (0, -1):
        with pytest.raises(ValueError):
            trim_decision_log(existing, keep=bad_keep)
    for bad_kb in (0, -5):
        with pytest.raises(ValueError):
            trim_decision_log(existing, max_kb=bad_kb)

    # CLI missing file -> exit 2 with stderr error
    r_miss = _cli(tmp_path, str(tmp_path / "missing.md"))
    assert r_miss.returncode == 2
    assert r_miss.stderr.strip()

    # CLI invalid flags -> exit 2
    assert _cli(tmp_path, str(existing), "--keep", "0").returncode == 2
    assert _cli(tmp_path, str(existing), "--max-kb", "0").returncode == 2

    # Empty file & already-within-limits file -> exit 0, prints '0 archived', no archive created, no rewrite
    for name, content in (("empty", ""), ("no_entries", "# Just a header\n"), ("small", "# Log\n\n" + _entry(0))):
        d = tmp_path / name
        d.mkdir()
        p = d / "decision_log.md"
        p.write_text(content)
        before_stat = p.stat()
        r = _cli(tmp_path, str(d), extra_env={"FLOTILLA_NAME": "worker1"})
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert "0 archived" in r.stdout.lower(), r.stdout
        assert not (d / "decision_log_archive.md").exists()
        assert p.read_text() == content
        assert p.stat().st_mtime_ns == before_stat.st_mtime_ns

    # --dry-run inside a git repo creates/modifies nothing (log, archive, info/exclude)
    repo = tmp_path / "dry_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "init")
    dlog = repo / "decision_log.md"
    orig_text = "# Decision Log\n\n" + "\n".join(_entry(i) for i in range(6))
    dlog.write_text(orig_text)
    excl = repo / ".git" / "info" / "exclude"
    excl_before = excl.read_bytes() if excl.exists() else None

    r_dry = _cli(tmp_path, str(repo), "--keep", "2", "--dry-run", "--json", extra_env={"FLOTILLA_NAME": "worker1"})
    assert r_dry.returncode == 0, (r_dry.stdout, r_dry.stderr)
    data = json.loads(r_dry.stdout)
    assert (data["total"], data["retained"], data["archived"], data["dry_run"]) == (6, 2, 4, True)
    assert dlog.read_text() == orig_text
    assert not (repo / "decision_log_archive.md").exists()
    assert (excl.read_bytes() if excl.exists() else None) == excl_before

    # Directory positional with custom --archive
    custom_arch = tmp_path / "custom_arch.md"
    r_run = _cli(tmp_path, str(repo), "--keep", "2", "--archive", str(custom_arch), extra_env={"FLOTILLA_NAME": "worker1"})
    assert r_run.returncode == 0, (r_run.stdout, r_run.stderr)
    assert custom_arch.exists()
    assert not (repo / "decision_log_archive.md").exists()


# ---- D18: Lossless & idempotency property (Hypothesis)


@st.composite
def _decision_entry(draw, idx: int) -> str:
    """Generate one valid ## entry, optionally containing fenced code blocks with '## ' lines."""
    title = draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -_", min_size=1, max_size=30)).strip() or f"e{idx}"
    body_lines = [f"Decision {idx}: " + draw(st.text(alphabet="abcdefghij ", min_size=1, max_size=250))]
    fence_kind = draw(st.sampled_from([None, "```", "~~~"]))
    if fence_kind is not None:
        body_lines.append(f"{fence_kind}markdown")
        body_lines.append(f"## Fake heading inside fence {idx}")
        body_lines.append("some code line")
        body_lines.append(fence_kind)
    return f"## 2026-12-25 12:{idx % 60:02d} {title}\n" + "\n".join(body_lines) + "\n"


@st.composite
def _cycles_strategy(draw):
    preamble = draw(st.sampled_from(["", "# Decision Log\n\n", "# Decision Log\n\nWorking notes.\n\n"]))
    n_cycles = draw(st.integers(min_value=1, max_value=3))
    counts = draw(st.lists(st.integers(min_value=0, max_value=14), min_size=n_cycles, max_size=n_cycles))
    cycles: list[list[str]] = []
    idx = 0
    for count in counts:
        batch = []
        for _ in range(count):
            batch.append(draw(_decision_entry(idx)))
            idx += 1
        cycles.append(batch)
    keep = draw(st.one_of(st.none(), st.integers(min_value=1, max_value=25)))
    max_kb = draw(st.one_of(st.none(), st.integers(min_value=1, max_value=64)))
    return preamble, cycles, keep, max_kb


@given(data=_cycles_strategy())
def test_d18_lossless_bounds_and_idempotency_property(data):
    """D18: across append-and-trim cycles, archive+active preserves all entries in order, respects keep/max_kb (min 1), and immediate re-trim is a byte-identical no-op."""
    preamble, cycles, keep, max_kb = data
    eff_keep = DEFAULT_KEEP_ENTRIES if (keep is None and max_kb is None) else keep
    eff_max_kb = DEFAULT_MAX_KB if (keep is None and max_kb is None) else max_kb

    with tempfile.TemporaryDirectory(prefix="dlog_prop_") as td:
        root = Path(td)
        active = root / "decision_log.md"
        archive = root / "decision_log_archive.md"
        active.write_text(preamble)

        all_written: list[str] = []
        for batch in cycles:
            if batch:
                existing = active.read_text()
                sep = "\n" if existing and not existing.endswith("\n\n") else ""
                active.write_text(existing + sep + "\n".join(batch))
                all_written.extend(batch)

            trim_decision_log(active, keep=keep, max_kb=max_kb)

            # Canonical expected entries parsed from the full chronological stream
            _, expected_entries = parse_decision_log(preamble + "\n".join(all_written))
            _, active_entries = parse_decision_log(active.read_text())
            _, archive_entries = parse_decision_log(archive.read_text()) if archive.exists() else ("", [])

            # 1. Lossless exact chronological preservation
            assert [e.strip() for e in archive_entries + active_entries] == [e.strip() for e in expected_entries]

            # 2. Retention bounds
            if expected_entries:
                assert len(active_entries) >= 1
                if eff_keep is not None:
                    assert len(active_entries) <= eff_keep
                if eff_max_kb is not None and len(active_entries) > 1:
                    assert len(active.read_bytes()) <= eff_max_kb * 1024

            # 3. Immediate idempotency (byte-identical)
            active_bytes_before = active.read_bytes()
            archive_bytes_before = archive.read_bytes() if archive.exists() else None
            again = trim_decision_log(active, keep=keep, max_kb=max_kb)
            assert again["archived"] == 0
            assert active.read_bytes() == active_bytes_before
            assert (archive.read_bytes() if archive.exists() else None) == archive_bytes_before
