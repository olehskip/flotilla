"""Daily retro accounting, signals, and ranked evidence."""

import json
import re

import pytest
from _telemetry_fixtures import session_new
from board_fixtures import (
    T0,
    assistant,
    at,
    text,
    tool_result,
    tool_use,
    usage,
    user_prompt,
)
from test_daily_retro import NOW, audit, call, run_events

from flotilla.drivers import DRIVERS
from flotilla.log import fold
from flotilla.telemetry.daily_retro import collect


def step(offset, sample, message_id=None):
    """Emit a measured assistant message."""
    return assistant(at(T0, offset), message_id or str(offset), [text("ok")], sample)


def assert_metrics(report, **expected):
    """Check totals and the only active session against independent expectations."""
    for row in (report["sessions"]["alpha"], report["summary"]):
        assert {k: row.get(k) for k in expected} == expected


def evidence(report, category):
    """Read only the evidence for one family of findings."""
    return json.dumps(
        [f["evidence"] for f in report["findings"] if f.get("category") == category]
    ).lower()


@pytest.mark.parametrize("driver", sorted(DRIVERS))
@pytest.mark.parametrize(
    "sample",
    [
        usage(30000, 5, 0, 0),
        usage(0, 5, 30000, 0),
        usage(0, 5, 30000, 0, 10000, 20000),
        {
            k: v
            for k, v in usage(0, 5, 0, 0, 10000, 20000).items()
            if k != "cache_creation_input_tokens"
        },
    ],
)
def test_normalized_usage(driver, sample):
    """D2. Sum each read, write and new input once on every registered driver."""
    report = audit(
        [step(-60, usage(10000, 5, 0, 90000)), step(0, sample)], driver=driver
    )
    assert_metrics(
        report,
        steps=2,
        input_tokens=130000,
        output_tokens=10,
        uncached_tokens=40000,
        cache_busts=1,
        cache_bust_tokens=30000,
        max_context_tokens=100000,
        avg_input_per_step=65000,
    )
    assert report["summary"]["drivers"] == {driver: 1}
    assert report["sessions"]["alpha"]["driver"] == driver


@pytest.mark.parametrize(
    "gap,new,reads,ttl,bust,wake",
    [
        (None, 30000, 0, None, 0, 0),
        (60, 21000, 9000, None, 0, 0),
        (60, 21001, 8999, None, 1, 0),
        (60, 29999, 0, None, 0, 0),
        (3600, 30000, 0, None, 0, 1),
        (3600, 30000, 90000, None, 0, 1),
        (3600, 21001, 8999, None, 0, 0),
        (299, 30000, 0, 300, 1, 0),
        (300, 30000, 0, 300, 0, 1),
        (3599, 30000, 0, 3600, 1, 0),
        (3600, 30000, 0, 3600, 0, 1),
    ],
)
def test_cache_boundaries(gap, new, reads, ttl, bust, wake):
    """D3. Apply the size, hit rate and idle thresholds without double charging."""
    sample = usage(10000, 5, 0, 90000)
    if ttl:
        sample = usage(
            0, 5, 10000, 90000, 10000 if ttl == 300 else 0, 10000 if ttl == 3600 else 0
        )
    rows = [step(-gap, sample)] if gap else []
    report = audit([*rows, step(0, usage(new, 5, 0, reads))])
    assert_metrics(
        report,
        cache_busts=bust,
        cold_wakes=wake,
        cache_bust_tokens=new * bust,
        cold_wake_tokens=new * wake,
    )


def test_idle_history_and_final_usage():
    """D3. Use old activity only for idle time and the final duplicate for totals."""
    report = audit(
        [
            step(-90000, usage(100, 2, 0, 500)),
            {},
            step(-86400, usage(1, 1, 0, 0), "same"),
            step(-86400, usage(30000, 5, 0, 0), "same"),
        ]
    )
    assert_metrics(
        report,
        steps=1,
        input_tokens=30000,
        output_tokens=5,
        cold_wakes=1,
        cold_wake_tokens=30000,
        cache_busts=0,
    )


def test_turn_sources():
    """D4. Keep tool follow-ups in the user turn and price the watch wake separately."""
    rows = [
        user_prompt(at(T0, -3610), "begin"),
        assistant(
            at(T0, -3609),
            "a",
            [tool_use("t", "Read", {"file_path": "a.py"})],
            usage(100, 10, 0, 0),
        ),
        tool_result(at(T0, -3608), "t"),
        step(-3607, usage(40, 5, 0, 0)),
        user_prompt(at(T0, -1), '<flotilla-alert kind="watch">ready</flotilla-alert>'),
        step(0, usage(150000, 2, 0, 0)),
    ]
    report = audit(rows)
    for row in (report["summary"], report["sessions"]["alpha"]):
        for source, tokens in (("user", 155), ("watch", 150002)):
            item = row.get("triggers", {}).get(source, {})
            assert (item.get("turns"), item.get("tokens")) == (1, tokens)
    detail = evidence(report, "cost_cache")
    assert "watch" in detail and re.search(r"150(000|k)", detail)


def test_other_sources():
    """D4. Keep unattributed steps separate from alerts, peer messages and user text."""
    rows = [step(-10, usage(900, 1, 0, 0))]
    for i, source in enumerate(("session", "radar", "peer")):
        prompt = (
            '<flotilla-peer from="beta" kind="ask" id="m12">ready?</flotilla-peer>'
            if source == "peer"
            else f'<flotilla-alert kind="{source}">ready</flotilla-alert>'
        )
        rows.extend(
            [
                user_prompt(at(T0, 2 * i - 6), prompt),
                step(2 * i - 5, usage(i + 1, 1, 0, 0)),
            ]
        )
    triggers = audit(rows)["summary"].get("triggers", {})
    assert triggers.get("user", {}).get("tokens", 0) == 0
    assert {
        s: t["tokens"] for s, t in triggers.items() if s in ("session", "radar", "peer")
    } == {"session": 2, "radar": 3, "peer": 4}


def test_large_context():
    """D5. Identify sustained large contexts without compaction."""
    report = audit([step(i, usage(10000, 1, 0, 190000)) for i in range(-200, 0)])
    findings = [
        f
        for f in report["findings"]
        if "context" in (f["kind"] + f.get("headline", "")).lower()
    ]
    assert len(findings) == 1
    detail = json.dumps(findings[0]["evidence"]).lower()
    assert re.search(r"\b200\b", detail) and re.search(r"200(000|k)", detail)


def failures(name, errors):
    """Pair varying calls with duplicate deliveries of each failed result."""
    rows = []
    for i, error in enumerate(errors):
        offset = 2 * i - 8
        result = tool_result(at(T0, offset + 1), str(offset))
        result["message"]["content"][0].update(is_error=True, content=error)
        rows.extend(
            [call(offset, f"curl https://example.invalid/{i}", name), result, result]
        )
    return rows


@pytest.mark.parametrize("tool", ["Bash", "Read"])
def test_failed_calls(tool):
    """D6. Group distinct calls by executable or tool and normalized diagnostic."""
    report = audit(
        failures(tool, [f"Connection refused on port {i}" for i in range(3)])
    )
    assert_metrics(report, failed_tools=3)
    if tool == "Bash":
        assert_metrics(report, command_loops=1)
    detail = evidence(report, "failures_loops").replace("_", " ")
    assert ("curl" if tool == "Bash" else "read") in detail
    assert "connection refused" in detail and re.search(r"\b3\b", detail)


def test_separate_failure_classes():
    """D6. Distinguish failures of one command and suppress one-off pytest retries."""
    rows = failures(
        "Bash", ["Permission denied", "Connection refused", "No such file or directory"]
    )
    result = tool_result(at(T0, -2), "-3")
    result["message"]["content"][0].update(is_error=True, content="AssertionError")
    report = audit(
        [*rows, call(-3, "pytest"), result, call(-1, "pytest"), tool_result(T0, "-1")]
    )
    assert_metrics(report, failed_tools=4, command_loops=0)
    assert evidence(report, "failures_loops") == "[]"


def test_repeated_diagnostics():
    """D6. Group equivalent session errors across varying arguments."""
    report = audit(
        events=[
            {
                "type": "session_error",
                "name": "alpha",
                "text": f"Connection refused on port {n}",
                "ts": at(T0, n - 3),
            }
            for n in range(3)
        ]
    )
    assert_metrics(report, repeated_errors=1)
    assert "connection refused" in evidence(report, "failures_loops").replace("_", " ")


def test_result_bytes():
    """D8. Apply the strict byte limit and expose size and tool without content."""
    rows = []
    for offset, size in ((-4, 50000), (-2, 60000)):
        result = tool_result(at(T0, offset + 1), str(offset))
        result["message"]["content"][0]["content"] = "é" * (size // 2)
        rows.extend([call(offset, "path", "Read", "file_path"), result])
    report = audit(rows)
    assert_metrics(report, oversized_results=1)
    detail = evidence(report, "tooling_gaps")
    assert "read" in detail and re.search("60(000|k)", detail)
    assert "é" not in json.dumps(report, ensure_ascii=False)


@pytest.mark.parametrize(
    "count,command,expected",
    [(7, "rg error logs/run.log", False), (50, "rg needle src --type py", True)],
)
def test_indexed_search(count, command, expected, tmp_path):
    """D8. Recommend indexed tools only for substantial source searching."""
    rows = [
        call(-count - 1, "needle", "mcp__codebase-memory-mcp__search_graph", "query")
    ]
    rows.extend(call(i, command) for i in range(-count, 0))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("needle = 1\n")
    (tmp_path / ".git").mkdir()
    events = [
        dict(
            session_new("alpha", "id-alpha", at(T0, -90)),
            dir=str(tmp_path),
            repo=str(tmp_path),
        )
    ]
    report = collect(fold(events), events, {"alpha": rows}, now=NOW)
    actions = " ".join(f.get("recommendation", "") for f in report["findings"])
    assert (
        bool(re.search(r"index|search_graph|codebase.memory", actions, re.IGNORECASE))
        is expected
    )


def test_ranked_findings():
    """D5, D9. Merge impacts by issue and name contributors in descending order."""

    def rows(size, cost):
        """Generate one warm cache followed by a priced reset."""
        return [
            step(-60, usage(10000, 2, 0, 90000)),
            step(0, dict(usage(size, 5, 0, 0), cost_usd=cost)),
        ]

    report = audit(rows(30000, 100), beta=rows(70000, 200))
    findings = report["findings"]
    for kind in ("cache_busts", "cost_usd"):
        matches = [f for f in findings if f["kind"] == kind]
        assert len(matches) == 1
        assert matches[0]["session"] == "beta"
        assert matches[0]["category"] == "cost_cache"
        detail = json.dumps(matches[0]["evidence"]).lower()
        assert "alpha" in detail and "beta" in detail
        if kind == "cache_busts":
            for value in (30, 70, 100):
                assert re.search(rf"\b{value}(000|k)\b", detail)
    ranks = [["high", "medium", "low"].index(f["severity"]) for f in findings]
    assert ranks == sorted(ranks)
    md = report["markdown"]
    assert "shared prompt prefix" not in md.lower()
    for f in findings:
        assert f["headline"] and f["recommendation"].strip()
        assert md.count(f["recommendation"]) == 1
    lines = [
        line
        for line in md.splitlines()
        if line.startswith("|") and re.search(r"\b(alpha|beta)\b", line)
    ]
    assert len(lines) >= 2 and "beta" in lines[0] and "alpha" in lines[1]


def test_markdown_units():
    """D5. Use compact readable quantities and report the executive totals."""
    sample = dict(usage(8551400, 517000, 0, 380148600), cost_usd=211.71)
    md = audit([step(0, sample)])["markdown"]
    for fragment in ("388.7M", "517k", "97.8%", "$211.71"):
        assert fragment in md
    assert not re.search(r"\d[eE][+-]\d", md)
    for word in (
        "driver",
        "steps",
        "calls",
        "fail",
        "input",
        "output",
        "uncached",
        "hit|cache reuse|cached input|from cache",
        "bust|cache (loss|miss|reset)|low cache|lost cache",
        "wake",
        "compact",
        "oom|out of memory|out-of-memory|memory kill",
        "run",
    ):
        assert re.search(word, md, re.IGNORECASE), word


def test_cumulative_usage():
    """D3. Use deltas within a cumulative stream and the reported context peak."""
    rows = []
    for offset, new, out, used in [(-60, 1000, 3, 83000), (0, 31000, 5, 89000)]:
        sample = dict(usage(new, out, 0, 90000), context={"used": used})
        rows.append(
            dict(assistant(at(T0, offset), "usage-1", [], sample), usageOnly=True)
        )
    assert_metrics(
        audit(rows),
        steps=2,
        input_tokens=121000,
        output_tokens=5,
        uncached_tokens=31000,
        cache_busts=1,
        cache_bust_tokens=30000,
        max_context_tokens=89000,
    )


def test_inline_actions():
    """D6. Show actions inline and quantify omitted sessions."""
    rows = [call(i, "git status") for i in range(-5, 0)]
    rows.extend([step(0, dict(usage(50000, 1, 0, 0), cost_usd=120.0))])
    event = {
        "type": "oom_kill",
        "id": "oom1",
        "session": "id-alpha",
        "dedup_key": "k",
        "ts": T0,
    }
    others = {f"worker{i:02}": [step(0, usage(i + 1, 1, 0, 0))] for i in range(60)}
    report = audit(rows, events=[event], **others)
    assert len(report["sessions"]) == 61
    md = report["markdown"]
    for bucket in (
        "Workflow / Prompt / Harness",
        "Tooling / Scripts / MCP",
        "Flotilla / Infra",
    ):
        assert bucket not in md
    assert (
        md.count("Why it matters") == md.count("What to do") == len(report["findings"])
    )
    assert "worker concurrency" in md.lower()
    shown = len(set(re.findall(r"\bworker\d{2}\b", md)))
    if shown < 60:
        assert re.search(
            rf"\b{60 - shown}\b[^\n]*(?:omitted|more|other)|(?:omitted|more|other)[^\n]*\b{60 - shown}\b",
            md,
            re.IGNORECASE,
        )


def failed_curl_calls(command, errors):
    """Pair each shell call with one curl diagnostic."""
    rows = []
    for offset, error in zip((-6, -4, -2), errors, strict=True):
        result = tool_result(at(T0, offset + 1), str(offset))
        result["message"]["content"][0].update(is_error=True, content=error)
        rows.extend([call(offset, command), result])
    return rows


def test_private_env_filename():
    """D6, D10. Exclude the value of a wrapper option from command evidence."""
    rows = failed_curl_calls(
        "uv run --env-file confidentialfilename curl localhost",
        ["Connection refused"] * 3,
    )
    report = audit(rows)
    assert "confidentialfilename" not in json.dumps(report)
    assert_metrics(report, failed_tools=3, command_loops=1)


def test_curl_timeout_is_not_refusal():
    """D6. Keep a curl timeout separate from two refused connections."""
    rows = failed_curl_calls(
        "curl localhost",
        [
            "Connection refused",
            "Connection refused",
            "curl: (28) Failed to connect to localhost port 80 after 1000 ms: Connection timed out",
        ],
    )
    report = audit(rows)
    assert_metrics(report, failed_tools=3, command_loops=0)
    assert evidence(report, "failures_loops") == "[]"


def test_repeated_run_named_run():
    """D7. Surface three failures even when the registered name is literally run."""
    report = audit(events=run_events("run"))
    assert_metrics(report, failed_runs=3)
    findings = [f for f in report["findings"] if f.get("category") == "runs_resources"]
    assert len(findings) == 1
    detail = json.dumps(findings[0]["evidence"]).lower().replace("_", " ")
    assert re.search(r"\brun\b", detail) and "connection refused" in detail


def test_echo_is_not_polling():
    """D8. Ignore git status when it is only an argument to echo."""
    report = audit([call(i, "echo git status") for i in range(-5, 0)])
    assert_metrics(report, polls=0)
    assert not any(
        "watch" in f.get("recommendation", "").lower() for f in report["findings"]
    )


def test_oversized_timestamp():
    """D3. Skip an unrepresentable timestamp and count the following valid step."""
    damaged = dict(step(-1, usage(90000, 2, 0, 0)), timestamp=10**400)
    report = audit([damaged, step(0, usage(50, 1, 0, 0))])
    assert_metrics(report, steps=1, input_tokens=50, output_tokens=1)


def test_first_measured_reads():
    """D3. Do not infer a warm cache from a sample without measured reads."""
    unmeasured = usage(10000, 5, 0, 0)
    del unmeasured["cache_read_input_tokens"]
    report = audit([step(-60, unmeasured), step(0, usage(30000, 5, 0, 0))])
    assert_metrics(report, cache_busts=0, cold_wakes=0)
