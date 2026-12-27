"""Measure input cache hits through the board and session usage routes."""

import asyncio
import builtins
import io
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from acp_fake import acp_config, acp_op, acp_requests, acp_sid_of
from board_fixtures import T0, ZERO_TOKENS, assistant, at, text, usage
from hypothesis import given
from hypothesis import strategies as st
from test_agy_background_tasks import IDLE_STATUS, _await, agy_bg_env  # noqa: F401
from test_starred import AUTH, add_session, make_starred_app
from test_usage import write_jsonl

from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.codex_usage import ThreadUsage


@contextmanager
def session(root, records=(), driver="claude"):
    """Open an isolated board with no background transcript refresh."""
    with pytest.MonkeyPatch.context() as patch:
        server, client, home = make_starred_app(root, patch)
        with closing(server.log.db), closing(client):
            stable, sid = add_session(
                server,
                root,
                "A",
                driver=driver,
                running=False,
                ts=T0,
                transcript_records=records if driver == "claude" else None,
            )
            folder = home / "projects" / "x" if driver == "claude" else server.config.state / driver
            folder.mkdir(exist_ok=True, parents=True)
            yield client, server, stable, folder / f"{sid}.jsonl"


def check_rates(client, expected, **tokens):
    """Refresh usage once and check two successive board polls."""
    response = client.get("/api/sessions/A/usage", auth=AUTH)
    assert response.status_code == 200, response.text
    total = response.json()["total"]
    polls = []
    for _ in range(2):
        response = client.get("/api/board", auth=AUTH)
        assert response.status_code == 200, response.text
        polls.append(response.json()["sessions"]["A"]["usage"])
    assert polls[0] == polls[1]
    for result in (total, *polls):
        assert "cache_hit_rate" not in result["tokens"]
        assert result["tokens"] == {**ZERO_TOKENS, **tokens}
        assert "cache_hit_rate" in result
        value = result["cache_hit_rate"]
        if expected is None:
            assert value is None
        else:
            assert type(value) in (float, int) and 0 <= value <= 1
            assert value == pytest.approx(expected)


def fragment(counts, n=1, msg="m"):
    """Make one Claude assistant fragment."""
    return assistant(at(T0, n), msg, [text(str(n))], counts)


@pytest.mark.parametrize("split", [True, False])
def test_claude_cache_creation_and_duplicate_fragments(tmp_path, split):
    """D9. Count creation once and coalesce repeated message fragments."""
    counts = usage(10, 999, 30, 60, 20, 10) if split else usage(10, 999, 30, 60)
    with session(tmp_path, [fragment(counts), fragment(counts, 2)]) as (client, *_):
        check_rates(
            client,
            0.6,
            input=10,
            output=999,
            cache_read=60,
            cache_write_5m=20 if split else 30,
            cache_write_1h=10 if split else 0,
        )


@pytest.mark.parametrize(
    "counts,expected,tokens",
    [
        (None, None, {}),
        (usage(0, 7, 0, 0), None, {"output": 7}),
        (usage(20, 0, 0, 0), 0.0, {"input": 20}),
        (usage(0, 0, 0, 20), 1.0, {"cache_read": 20}),
        (usage(0, 0, 20, 0), 0.0, {"cache_write_5m": 20}),
        ({"input_tokens": 20}, None, {"input": 20}),
    ],
)
def test_cache_measurement_boundaries(tmp_path, counts, expected, tokens):
    """D12. Distinguish no measurement from an explicit zero."""
    with session(tmp_path, [] if counts is None else [fragment(counts)]) as (client, *_):
        check_rates(client, expected, **tokens)


def test_opencode_without_usage(tmp_path):
    """D12. Return null for an OpenCode conversation without usage."""
    with session(tmp_path, driver="opencode") as (client, *_):
        check_rates(client, None)


def test_unknown_session_keeps_404(tmp_path):
    """D12. Preserve the existing unknown-session response."""
    with session(tmp_path) as (client, *_):
        response = client.get("/api/sessions/absent/usage", auth=AUTH)
        assert (response.status_code, response.json()) == (404, {"detail": "unknown session absent"})


def test_board_polls_use_cached_measurement(tmp_path, monkeypatch):
    """D13. Read a transcript on refresh only and keep the cached totals on board polls."""
    with session(tmp_path, [fragment(usage(10, 0, 0, 90))]) as (client, _, _, path):
        opened = []
        original = io.open

        def observe(file, *args, **kwargs):
            """Record transcript opens without replacing the underlying file read."""
            if str(file) == str(path):
                opened.append(file)
            return original(file, *args, **kwargs)

        monkeypatch.setattr(io, "open", observe)
        monkeypatch.setattr(builtins, "open", observe)
        response = client.get("/api/sessions/A/usage", auth=AUTH)
        assert response.status_code == 200 and opened
        opened.clear()
        for _ in range(2):
            board = client.get("/api/board", auth=AUTH)
            assert board.status_code == 200
            summary = board.json()["sessions"]["A"]["usage"]
            assert opened == []
            assert summary["tokens"] == {**ZERO_TOKENS, "input": 10, "cache_read": 90}
            assert summary.get("cache_hit_rate") == pytest.approx(0.9)


def test_legacy_inputs_preserve_totals_without_diluting_rate(tmp_path):
    """D12. Exclude only the unmeasured input from the denominator."""
    records = [fragment({"input_tokens": 20}), fragment(usage(2, 0, 0, 1), 2, "other")]
    with session(tmp_path, records) as (client, *_):
        check_rates(client, 1 / 3, input=22, cache_read=1)


@pytest.mark.parametrize("source", ["subagent", "conversation", "driver"])
def test_weighted_cache_across_sources(tmp_path, source):
    """D13. Weight cache reads by measured input across session history."""
    with session(tmp_path, [fragment(usage(10, 0, 0, 90))]) as (client, server, stable, path):
        if source == "subagent":
            other = path.with_suffix("") / "subagents" / "agent-child.jsonl"
        else:
            event = {"ts": at(T0, 3), "previous": path.stem, "session_id": "second"}
            if source == "conversation":
                server.log.append(dict(event, type="session_conversation", name="A", reason="clear"))
                other = path.with_name("second.jsonl")
            else:
                server.log.append(
                    dict(
                        event,
                        type="session_driver",
                        session=stable,
                        driver="antigravity",
                        from_driver="claude",
                        model="gemini-2.5-flash",
                        effort=None,
                    )
                )
                other = server.config.state / "antigravity" / "second.jsonl"
        write_jsonl(other, [fragment(usage(200, 0, 0, 0), 4, "other")])
        check_rates(client, 0.3, input=210, cache_read=90)


counter = st.integers(0, 10**6)


@given(i=counter, reads=counter, short=counter, long=counter, output=counter)
def test_cache_rate_ignores_output(i, reads, short, long, output):
    """D13. Bound the unrounded rate and exclude output for all measured counters."""
    total = i + reads + short + long
    for o in (output, output + 1):
        with TemporaryDirectory() as root:
            counts = usage(i, o, short + long, reads, short, long)
            with session(Path(root), [fragment(counts)]) as (client, *_):
                check_rates(
                    client,
                    reads / total if total else None,
                    input=i,
                    output=o,
                    cache_read=reads,
                    cache_write_5m=short,
                    cache_write_1h=long,
                )


@pytest.mark.parametrize("write", [0, 10])
def test_codex_inclusive_snapshots(tmp_path, write):
    """D11. Keep the inclusive denominator unchanged across repeated snapshots."""
    with session(tmp_path, driver="codex") as (client, _, _, path):
        thread = ThreadUsage(path)
        counts = {"inputTokens": 100, "cachedInputTokens": 60, "outputTokens": 8, "totalTokens": 108}
        if write:
            counts["cacheWriteInputTokens"] = write
        payload = {"turnId": "t1", "tokenUsage": {"total": counts, "last": counts}}
        for _ in range(2):
            thread.update(payload, active=True, thread_id="th1", model="gpt-5.2-codex")
            check_rates(client, 0.6, input=40 - write, output=8, cache_read=60, cache_write_5m=write)


@pytest.mark.parametrize("mode", ["planner", "acp", "both"])
def test_antigravity_native_cache(tmp_path, agy_bg_env, mode):
    """D10. Count native planner and matching final ACP usage once."""
    env, _ = agy_bg_env
    cfg = env.config()
    final = {"inputTokens": 25, "cachedReadTokens": 75, "outputTokens": 8, "totalTokens": 108}
    if mode == "acp":
        final.update(inputTokens=15, cachedWriteTokens=10)
    acp_config(env, prompt_usage=None if mode == "planner" else final)

    async def turn():
        """Complete a turn after emitting any planner step."""
        events = []
        driver = AntigravityDriver(events.append)
        await driver.start(cfg)
        try:
            sid = acp_sid_of(env, cfg.session_id)
            await _await(lambda: IDLE_STATUS in events)
            events.clear()
            await driver.send("ping" if mode == "acp" else "ping [hold]", [])
            if mode != "acp":
                await _await(lambda: acp_requests(env, sid, "session/prompt"))
                await asyncio.to_thread(
                    acp_op,
                    env,
                    sid,
                    {
                        "op": "usage_step",
                        "step": 1,
                        "model": "gemini-4-neon-high",
                        "input_tokens": 25,
                        "cache_read_tokens": 75,
                        "output_tokens": 8,
                    },
                )
                await asyncio.to_thread(acp_op, env, sid, {"op": "release"})
            await _await(lambda: events[-1:] == [IDLE_STATUS])
        finally:
            await driver.stop()

    asyncio.run(turn())
    with session(tmp_path, driver="antigravity") as (client, _, _, path):
        path.write_bytes((env.state / "antigravity" / f"{cfg.session_id}.jsonl").read_bytes())
        check_rates(
            client,
            0.75,
            input=final["inputTokens"],
            cache_read=75,
            output=8,
            cache_write_5m=final.get("cachedWriteTokens", 0),
        )
