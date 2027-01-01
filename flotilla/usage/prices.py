"""Model prices per million tokens, the cost of a token count, and context windows."""

import re

# USD per million tokens: (input, output, cache read), from the claude-api skill (cached 2026-11-03).
# Where the skill gives no cache-read price it is 0.1 x input.
PRICES = {
    "claude-opus-5-5": (4, 20, 0.20),
    "claude-opus-5": (5, 25, 0.50),
    "claude-opus-4-8": (5, 25, 0.50),
    "claude-opus-4-7": (5, 25, 0.50),
    "claude-opus-4-6": (5, 25, 0.50),
    "claude-sonnet-5-5": (2, 10, 0.10),
    "claude-sonnet-5": (2, 10, 0.20),
    "claude-sonnet-4-6": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1, 5, 0.10),
    "claude-fable-5-2": (8, 40, 0.20),
    "claude-fable-5-1": (10, 50, 0.25),
    "claude-fable-5": (10, 50, 1.00),
    # OpenAI standard short-context rates, https://developers.openai.com/api/docs/pricing.
    "gpt-6.2-sol": (2, 10, 0.10),
    "gpt-6.2-astra": (8, 40, 0.40),
    "gpt-5.3-codex": (1.75, 14, 0.175),
    # Google's Gemini API list prices (gemini-4-carbon's from 2026-12-01), cache read 0.1 x input. Antigravity's plan is
    # flat-rate, so the costs of Antigravity sessions and delegates are estimates.
    "gemini-4-neon": (3, 15, 0.30),
    "gemini-4-hydrogen": (1.50, 7.50, 0.15),
    "gemini-4-carbon": (4, 20, 0.40),
    "gemini-4-argon": (4, 20, 0.40),
}
# Context window in tokens of each current model.
WINDOWS = {
    "claude-opus-5-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-fable-5-2": 1_000_000,
    "gemini-4-neon": 1_048_576,
    "gemini-4-hydrogen": 1_048_576,
    "gemini-4-carbon": 1_048_576,
    "gemini-4-argon": 1_048_576,
}
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2
DATE_SUFFIX = re.compile(r"-\d{8}$")
EFFORT_SUFFIX = re.compile(r"-(?:low|medium|high|xhigh)$")


def base_model(model: str) -> str:
    """Return the model id without its date suffix or its effort suffix (gemini-4-neon-high is gemini-4-neon)."""
    return EFFORT_SUFFIX.sub("", DATE_SUFFIX.sub("", model))


def cost(model: str, tokens: dict, rates: dict | None = None) -> float | None:
    """Return the cost in USD of these tokens on this model, or None if the model has no price."""
    if rates:
        if any(value and key not in rates for key, value in tokens.items()):
            return None
        return round(
            sum(value * rates.get(key, 0) for key, value in tokens.items()) / 1_000_000,
            6,
        )
    price = PRICES.get(base_model(model))
    if price is None:
        return None
    input_price, output_price, read_price = price
    total = (
        tokens["input"] * input_price
        + tokens["output"] * output_price
        + tokens["cache_write_5m"] * input_price * CACHE_WRITE_5M
        + tokens["cache_write_1h"] * input_price * CACHE_WRITE_1H
        + tokens["cache_read"] * read_price
    )
    return round(total / 1_000_000, 6)


def context_window(model: str) -> int | None:
    """Return the context window in tokens of a model, or None if the model is not in WINDOWS."""
    return WINDOWS.get(base_model(model))
