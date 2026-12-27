"""Tests for specs/delegate-usage.md U1-U3: live tokens, context and list prices for delegate runs and Antigravity sessions."""

import json
import os

import pytest
from acp_fake import acp_config, acp_dir, acp_jsonl, acp_op, install_acp_fake
from conftest import needs_screen, wait_for
from ctl_fixtures import post, start
from mcp_fixtures import connect, stable_id
from sdk_fixtures import sdk, sdk_new  # noqa: F401

from flotilla.usage.prices import context_window, cost

GEMINI_MODELS = [
    {"modelId": "gemini-2.5-pro", "name": "Gemini Pro"},
    {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon High"},
    {"modelId": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
    {"modelId": "gemini-4-carbon", "name": "Gemini 4 Carbon"},
    {"modelId": "gemini-4-argon", "name": "Gemini 4 Argon"},
]

# Two model calls of one turn, as agy writes them on PLANNER_RESPONSE lines of the step transcript
# (the fields the live file carries: model, input_tokens, cache_read_tokens, output_tokens).
STEP1 = {"model": "gemini-4-neon-high", "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 10}
STEP2 = {"model": "gemini-4-neon-high", "input_tokens": 200, "output_tokens": 30, "cache_read_tokens": 6}
# The turn-end usage is the sum of the two steps: the run must show it once, not twice.
TURN_END_USAGE = {
    "inputTokens": 300,
    "outputTokens": 50,
    "cachedReadTokens": 16,
    "cachedWriteTokens": 5,
    "thoughtTokens": 5,
    "totalTokens": 376,
}
# The per-step keys the live file gives (the repo's token dict names); cache write and thought are not on those lines.
TOKENS_AFTER_STEP1 = {"input": 100, "output": 20, "cache_read": 10}
TOKENS_AFTER_STEP2 = {"input": 300, "output": 50, "cache_read": 16}

# 1,000,000 input and 100,000 output tokens: 3 x 1 + 15 x 0.1 = 4.5 dollars at gemini-4-neon list prices.
ONE_MILLION_IN_100K_OUT = {
    "inputTokens": 1_000_000,
    "outputTokens": 100_000,
    "cachedReadTokens": 0,
    "cachedWriteTokens": 0,
    "thoughtTokens": 0,
    "totalTokens": 1_100_000,
}

# The context is {used, window, pct}: pct = used / window x 100, rounded to one decimal as sessions round it.
# The ACP usage_update carries the window as "size"; the delegate keeps it as "window".
CONTEXT_EARLY = {"used": 1200, "window": 100000, "pct": 1.2}  # 1.2 %
CONTEXT_LATE = {"used": 5000, "window": 1048576, "pct": 0.5}  # 0.4768 % rounds to 0.5

PRICE_TOKENS = {"input": 200_000, "output": 10_000, "cache_read": 50_000, "cache_write_5m": 0, "cache_write_1h": 0}


def _setup_agy(sdk, monkeypatch, **start_env):
    """Install acp_fake alongside sdk_fake and start serve (as test_delegate.py does)."""
    install_acp_fake(sdk)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    start(sdk, **start_env)


def _acp_sid_of_run(sdk, fid: str, run_id: str, timeout: float = 10.0) -> str:
    """The ACP session id of a delegate run, from its metadata file."""
    p = sdk.state / "delegates" / fid / f"{run_id}.json"
    assert wait_for(p.exists, timeout, 0.05), f"missing delegate metadata {p}"
    return json.loads(p.read_text())["acp_session_id"]


def _view(tools, run_id: str) -> dict:
    """delegate_result for a run; works while the run is still running."""
    return tools.call("delegate_result", id=run_id)


def _tokens_of(row: dict) -> dict:
    """The input, output and cache-read counts of a delegate row (the keys the live transcript gives)."""
    t = row.get("tokens") or {}
    return {k: t.get(k) for k in ("input", "output", "cache_read")}


def _context_of(row: dict | None):
    """The {used, window, pct} context dict of a delegate row, under whatever key the row keeps it."""
    if not row:
        return None
    for value in row.values():
        if isinstance(value, dict) and set(value) == {"used", "window", "pct"}:
            return value
    return None


def _session_usage(sdk, name: str) -> dict:
    return sdk.get_json(f"/api/sessions/{name}/usage")


# ---- U3: list prices in flotilla/usage/prices.py (pure)


@pytest.mark.parametrize(
    "model, expected",
    [
        ("gemini-4-neon", 0.765),
        ("gemini-4-hydrogen", 0.3825),
        ("gemini-4-carbon", 1.02),
        ("gemini-4-argon", 1.02),
    ],
)
def test_u3_list_prices_per_million_with_cache_read_at_a_tenth_of_input(model, expected):
    """U3: 200k input, 10k output and 50k cache-read tokens cost the spec's per-million list prices (cache read = 0.1 x input)."""
    assert cost(model, PRICE_TOKENS) == pytest.approx(expected)


@pytest.mark.parametrize("suffix", ["-low", "-medium", "-high", "-xhigh"])
def test_u3_effort_suffix_maps_to_the_base_model_price(suffix):
    """U3: gemini-4-neon with an effort suffix (gemini-4-neon-high and the others) is priced as the base model."""
    assert cost("gemini-4-neon" + suffix, PRICE_TOKENS) == pytest.approx(0.765)


@pytest.mark.parametrize(
    "model, expected",
    [
        ("gemini-4-hydrogen-high", 0.3825),
        ("gemini-4-carbon-high", 1.02),
        ("gemini-4-argon-high", 1.02),
    ],
)
def test_u3_effort_suffix_maps_to_base_price_for_other_gemini_4_models(model, expected):
    """U3: an effort suffix on hydrogen, carbon or argon maps to their base model price."""
    assert cost(model, PRICE_TOKENS) == pytest.approx(expected)


@pytest.mark.parametrize(
    "model, input_price",
    [
        ("gemini-4-neon", 3.0),
        ("gemini-4-hydrogen", 1.5),
        ("gemini-4-carbon", 4.0),
        ("gemini-4-argon", 4.0),
    ],
)
def test_u3_cache_read_costs_a_tenth_of_the_input_price(model, input_price):
    """U3: 1,000,000 cache-read tokens cost a tenth of the model's input price per million."""
    only_cache = {"input": 0, "output": 0, "cache_read": 1_000_000, "cache_write_5m": 0, "cache_write_1h": 0}
    assert cost(model, only_cache) == pytest.approx(input_price * 0.1)


@pytest.mark.parametrize(
    "model",
    ["gemini-4-neon", "gemini-4-neon-high", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon"],
)
def test_u3_gemini_4_context_window_is_1048576(model):
    """U3: the four gemini-4 models (effort suffix included) have a context window of 1,048,576 tokens."""
    assert context_window(model) == 1_048_576


# ---- U1: tokens of a running delegate


@needs_screen
def test_u1_running_delegate_tokens_grow_per_step_and_turn_end_is_not_double_counted(sdk, monkeypatch):
    """U1: a running delegate's tokens grow with each model call's usage before its turn ends, and the turn-end usage does not add them again."""
    agy_home = sdk.base / "agy_home"
    agy_home.mkdir()
    _setup_agy(sdk, monkeypatch, FLOTILLA_AGY_HOME=str(agy_home))
    acp_config(sdk, available_models=GEMINI_MODELS, prompt_usage=TURN_END_USAGE)
    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)
    tools = connect(sdk, n)

    r = tools.call("delegate", prompt="live tokens [hold]")
    assert r["status"] == "running"
    run_id = r["id"]
    acp_sid = _acp_sid_of_run(sdk, fid, run_id)
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    def running_with(expected_tokens) -> bool:
        v = _view(tools, run_id)
        return v.get("status") == "running" and _tokens_of(v) == expected_tokens

    # Each step is one PLANNER_RESPONSE line the delegate polls (about every 2 s) while the turn is still held.
    acp_op(sdk, acp_sid, {"op": "usage_step", "step": 1, **STEP1})
    assert wait_for(lambda: running_with(TOKENS_AFTER_STEP1), 10, 0.1), _view(tools, run_id)

    acp_op(sdk, acp_sid, {"op": "usage_step", "step": 2, **STEP2})
    assert wait_for(lambda: running_with(TOKENS_AFTER_STEP2), 10, 0.1), _view(tools, run_id)

    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: _view(tools, run_id).get("status") == "done", 15, 0.1), _view(tools, run_id)
    done = _view(tools, run_id)
    assert _tokens_of(done) == TOKENS_AFTER_STEP2, done
    listed = {d["id"]: d for d in tools.call("delegates")}
    assert _tokens_of(listed[run_id]) == TOKENS_AFTER_STEP2, listed[run_id]


# ---- U2: context of a delegate run


@needs_screen
def test_u2_delegate_context_is_latest_usage_update_in_result_delegates_and_session_usage(sdk, monkeypatch):
    """U2: a delegate's latest context {used, window, pct} is what delegate_result and delegates() return while it runs and after it ends."""
    _setup_agy(sdk, monkeypatch)
    acp_config(sdk, available_models=GEMINI_MODELS)
    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)
    tools = connect(sdk, n)

    r = tools.call("delegate", prompt="context [hold]", model="gemini-4-neon-high")
    run_id = r["id"]
    assert r["status"] == "running"
    acp_sid = _acp_sid_of_run(sdk, fid, run_id)
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    def running_with_context(expected) -> bool:
        v = _view(tools, run_id)
        return v.get("status") == "running" and _context_of(v) == expected

    acp_op(
        sdk,
        acp_sid,
        {"op": "emit", "notifications": [{"sessionUpdate": "usage_update", "used": 1200, "size": 100000}]},
    )
    assert wait_for(lambda: running_with_context(CONTEXT_EARLY), 10, 0.1), _view(tools, run_id)

    acp_op(
        sdk,
        acp_sid,
        {"op": "emit", "notifications": [{"sessionUpdate": "usage_update", "used": 5000, "size": 1048576}]},
    )
    assert wait_for(lambda: running_with_context(CONTEXT_LATE), 10, 0.1), _view(tools, run_id)

    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: _view(tools, run_id).get("status") == "done", 15, 0.1), _view(tools, run_id)
    assert _context_of(_view(tools, run_id)) == CONTEXT_LATE, _view(tools, run_id)
    listed = {d["id"]: d for d in tools.call("delegates")}
    assert _context_of(listed[run_id]) == CONTEXT_LATE, listed[run_id]


# ---- U3: cost of delegate runs and Antigravity sessions on the gemini-4 models


@needs_screen
def test_u3_delegate_on_gemini_4_neon_high_reports_list_price_cost(sdk, monkeypatch):
    """U3: a delegate run on gemini-4-neon-high (effort suffix) reports $3 per million input and $15 per million output tokens."""
    _setup_agy(sdk, monkeypatch)
    acp_config(sdk, available_models=GEMINI_MODELS, prompt_usage=ONE_MILLION_IN_100K_OUT)
    n, _ = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)

    r = tools.call("delegate", prompt="price check", model="gemini-4-neon-high", wait_seconds=15)
    assert r["status"] == "done", r
    assert r["model"] == "gemini-4-neon-high"
    assert r["cost_usd"] == pytest.approx(4.5), r


@needs_screen
def test_u3_antigravity_session_on_gemini_4_neon_high_has_a_price_not_null(sdk, monkeypatch):
    """U3: an Antigravity session on gemini-4-neon-high shows its cost at the list prices, not null."""
    _setup_agy(sdk, monkeypatch)
    acp_config(sdk, available_models=GEMINI_MODELS, prompt_usage=ONE_MILLION_IN_100K_OUT)
    n, _ = sdk_new(sdk, "--driver", "antigravity", "--model", "gemini-4-neon-high", name="g4")
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "price check"})[0] == 200

    def session_cost():
        return _session_usage(sdk, n).get("session", {}).get("cost_usd")

    # Cost is 0 until the turn's tokens are recorded, so wait for a positive cost, not just a non-null one.
    assert wait_for(lambda: (session_cost() or 0) > 0, 20, 0.2), _session_usage(sdk, n)
    assert session_cost() == pytest.approx(4.5), _session_usage(sdk, n)
