"""specs/flotilla-round2.md T1: the board fields model and effort."""

import json

from conftest import needs_screen
from ctl_fixtures import new_idle, now_ts, post, start, wait_user_texts

pytestmark = needs_screen


def api_request(ts, model, effort, source="repl_main_thread"):
    """An api-request transcript record as Claude writes it (T1)."""
    return {"type": "api-request", "timestamp": ts, "querySource": source,
            "params": {"model": model, "output_config": {"effort": effort}}}


def model_effort(flotilla, n, want, timeout=5.0):
    """Wait until the board's (model, effort) of n is want; return what it is."""
    s = flotilla.wait_board(lambda b: (b["sessions"].get(n, {}).get("model"),
                                       b["sessions"].get(n, {}).get("effort")) == want, timeout)["sessions"].get(n, {})
    return s.get("model", "missing"), s.get("effort", "missing")


def test_model_and_effort_from_argv_without_api_request(ctl):
    """D7 / T1: argv defaults until a main API record, switched model until a later main API record."""
    start(ctl)
    n, fake = new_idle(ctl, "--model", "sonnet", "--effort", "high")
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "hi"})[0] == 200
    assert wait_user_texts(ctl, fake["session_id"], ["hi"]) == ["hi"]
    assert model_effort(ctl, n, ("sonnet", "high")) == ("sonnet", "high")

    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-opus-5-5", "xhigh")])
    assert model_effort(ctl, n, ("claude-opus-5-5", "xhigh")) == ("claude-opus-5-5", "xhigh")
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-sonnet-5", "high")])
    assert model_effort(ctl, n, ("claude-sonnet-5", "high")) == ("claude-sonnet-5", "high")
    status, body = post(ctl, f"/api/sessions/{n}/model", {"model": "claude-opus-5-5"})
    assert status == 200, body
    assert model_effort(ctl, n, ("claude-opus-5-5", "high")) == ("claude-opus-5-5", "high")
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-haiku-5", "low")])
    assert model_effort(ctl, n, ("claude-haiku-5", "low")) == ("claude-haiku-5", "low")

    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-opus-5-5", "max")])
    assert model_effort(ctl, n, ("claude-opus-5-5", "max")) == ("claude-opus-5-5", "max")
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-haiku-5", "low", source="agent:custom")])
    assert model_effort(ctl, n, ("claude-haiku-5", "low"), timeout=3.0) == ("claude-opus-5-5", "max")


def test_cli_new_defaults_to_opus_and_null_effort(ctl):
    """D7 / T1: CLI defaults to opus/null; the last main-thread api-request record wins."""
    start(ctl)
    n, _ = new_idle(ctl)
    s = ctl.board()["sessions"][n]
    assert ("model" in s, "effort" in s, s.get("model"), s.get("effort")) == (True, True, "opus", None)
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-opus-5-5", "high")])
    assert model_effort(ctl, n, ("claude-opus-5-5", "high")) == ("claude-opus-5-5", "high")
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-sonnet-5", "low")])
    assert model_effort(ctl, n, ("claude-sonnet-5", "low")) == ("claude-sonnet-5", "low")


def test_other_query_source_alone_falls_back_to_argv(ctl):
    """D8 / T1: a compact record or a subagent-only transcript leaves the session's argv model and effort."""
    start(ctl)
    n, _ = new_idle(ctl, "--model", "sonnet", "--effort", "medium")
    ctl.fake_append(f"flotilla_{n}", [api_request(now_ts(), "claude-haiku-5", "low", source="compact")])
    assert model_effort(ctl, n, ("claude-haiku-5", "low"), timeout=3.0) == ("sonnet", "medium")

    n, fake = new_idle(ctl, "--model", "sonnet", "--effort", "high")
    path = ctl.claude_home / "projects" / "x" / fake["session_id"] / "subagents" / "agent-a1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(api_request(now_ts(), "claude-haiku-5", "low")) + "\n")
    assert model_effort(ctl, n, ("claude-haiku-5", "low"), timeout=3.0) == ("sonnet", "high")
