"""Where a session's time and tokens went, from its transcripts."""

import os
from datetime import UTC, datetime
from pathlib import Path

from flotilla.infra.host import find_transcript
from flotilla.infra.jsonl import file_records
from flotilla.usage.activity_stats import parse_mcp_tool
from flotilla.usage.prices import cost

TOKEN_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
SLOWEST = 5
DESCRIPTION_CHARS = 120
SYNTHETIC = "<synthetic>"
HOUR_MS = 3_600_000


def ms_of(ts: str) -> int:
    """Return a transcript timestamp as epoch milliseconds."""
    return round(datetime.fromisoformat(ts).timestamp() * 1000)


def day_of(ms: int) -> str:
    """Return the UTC day of epoch milliseconds as 2026-11-15."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


def message_tokens(usage: dict) -> tuple[int, ...]:
    """Return the token counts of one API message in TOKEN_FIELDS order."""
    creation = usage.get("cache_creation")
    if creation:
        write_5m = creation.get("ephemeral_5m_input_tokens") or 0
        write_1h = creation.get("ephemeral_1h_input_tokens") or 0
    else:
        write_5m, write_1h = usage.get("cache_creation_input_tokens") or 0, 0
    return (
        usage.get("input_tokens") or 0,
        usage.get("output_tokens") or 0,
        write_5m,
        write_1h,
        usage.get("cache_read_input_tokens") or 0,
    )


def prompt_text(message: dict) -> str | None:
    """Return the text of a user message, or None if it holds no text (a tool result)."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    return next(
        (
            b.get("text")
            for b in content or []
            if isinstance(b, dict) and b.get("type") == "text"
        ),
        None,
    )


class UsageTotals(dict):
    """Keep unmeasured inputs with the cached totals, outside the serialized breakdown."""

    unmeasured_input = 0

    @property
    def cache_hit_rate(self) -> float | None:
        """Return the share of measured input tokens read from cache."""
        tokens = self["tokens"]
        measured = sum(tokens.values()) - tokens["output"] - self.unmeasured_input
        return tokens["cache_read"] / measured if measured else None


class UsageCounter:
    """Running time, tool and token totals of one transcript, fed one record at a time."""

    def __init__(self):
        """Start with nothing counted."""
        self.first_ms = self.last_ms = self.last_user_ms = self.last_assistant_ms = None
        self.last_cache_ttl_seconds = self.last_model_segment_ms = None
        self.first_prompt: str | None = None
        # message id -> [start ms, last ms, model, tokens, UTC day of its first record]
        self.messages: dict[str, list] = {}
        self.unmeasured: dict[str, int] = {}
        # UTC day -> [model ms, tool ms]
        self.days: dict[str, list[int]] = {}
        self.day_tokens: dict[tuple[str, str], list[int]] = {}
        self.hour_tokens: dict[tuple[int, str], list[int]] = {}
        self.message_hours: dict[str, int] = {}
        self.model_ms = 0
        self.by_model: dict[str, list[int]] = {}
        self.open_tools: dict[str, tuple[str, str, int]] = {}
        # tool_use id -> [tool name, timestamp, start ms, ms it took or None while open], for merging conversations
        self.calls: dict[str, list] = {}
        self.tools: dict[str, list[int]] = {}
        self.tools_ms = 0
        self.slowest: list[tuple[int, str, str]] = []
        self.last_usage: tuple[str, dict] | None = None
        self.reported_context: dict | None = None
        self.charges: dict[str, float | None] = {}

    def add(self, record: dict) -> None:
        """Count one transcript record; only user and assistant records count, synthetic assistant ones not."""
        ts = record.get("timestamp")
        kind = record.get("type")
        message = record.get("message")
        if (
            not ts
            or kind not in ("user", "assistant")
            or not isinstance(message, dict)
            or (kind == "assistant" and message.get("model") == SYNTHETIC)
        ):
            return
        ms = ms_of(ts)
        if self.first_ms is None:
            self.first_ms = ms
        self.last_ms = ms
        if kind == "user":
            self.add_user(message, ms)
        else:
            self.add_assistant(record, message, ts, ms)

    def add_user(self, message: dict, ms: int) -> None:
        """Close the tool calls this user record answers and remember its time."""
        if self.first_prompt is None:
            self.first_prompt = prompt_text(message)
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            opened = self.open_tools.pop(block.get("tool_use_id"), None)
            if opened is None:
                continue
            name, at, start_ms = opened
            self.calls[block.get("tool_use_id")] = [name, at, start_ms, ms - start_ms]
            self._duration(name, at, start_ms, ms - start_ms)
        self.last_user_ms = ms

    def _duration(self, name, at, start_ms, ms):
        """Count a completed tool call and retain the slowest calls."""
        self.tools[name][1] += ms
        self.tools_ms += ms
        self.days.setdefault(day_of(start_ms), [0, 0])[1] += ms
        self.slowest.append((ms, name, at))
        self.slowest.sort(key=lambda call: -call[0])
        del self.slowest[SLOWEST:]

    def _tokens(self, day, hour, model, tokens, *, subtract=False):
        """Update all three indexes when inserting or replacing a message."""
        for index, key in (
            (self.by_model, model),
            (self.day_tokens, (day, model)),
            (self.hour_tokens, (hour, model)),
        ):
            counts = index.setdefault(key, [0] * len(TOKEN_FIELDS))
            for i, count in enumerate(tokens):
                counts[i] = counts[i] - count if subtract else counts[i] + count

    def add_assistant(self, record: dict, message: dict, ts: str, ms: int) -> None:
        """Open its tool calls, extend its message's model time and take its usage as the message's."""
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name") or "?"
                if name in ("call_mcp_tool", "Run call_mcp_tool"):
                    parsed = parse_mcp_tool(name, block.get("input"))
                    if parsed is not None:
                        name = f"mcp__{parsed[0]}__{parsed[1]}"
                self.open_tools[block.get("id")] = (name, ts, ms)
                self.calls[block.get("id")] = [name, ts, ms, None]
                self.tools.setdefault(name, [0, 0])[0] += 1
        message_id = message.get("id") or record.get("uuid") or ts
        usage = message.get("usage") or {}
        usage_only = record.get("usageOnly")
        sequential = record.get("sequentialModelTime")
        tokens = message_tokens(usage)
        model = message.get("model") or "?"
        known = self.messages.get(message_id)
        if usage_only and known is None and not any(tokens):
            self.reported_context = usage.get("context")
            return
        if (not usage_only or any(tokens)) and (
            self.last_assistant_ms is None or ms > self.last_assistant_ms
        ):
            self.last_assistant_ms = ms
        write_5m, write_1h = tokens[2], tokens[3]
        if write_1h > 0:
            self.last_cache_ttl_seconds = 3600
        elif write_5m > 0:
            self.last_cache_ttl_seconds = 300
        if known is None:
            start = (
                self.last_user_ms
                if self.last_user_ms is not None and not usage_only
                else ms
            )
            if sequential and self.last_model_segment_ms is not None:
                start = max(start, self.last_model_segment_ms)
            known = self.messages[message_id] = [
                start,
                start,
                model,
                (0,) * len(TOKEN_FIELDS),
                day_of(ms),
            ]
        start, last, old_model, old_tokens, day = known
        hour = self.message_hours.setdefault(message_id, ms // HOUR_MS)
        if not usage_only:
            self.model_ms += ms - last
            self.days.setdefault(day, [0, 0])[0] += ms - last
            if sequential:
                self.last_model_segment_ms = ms
        self._tokens(day, hour, old_model, old_tokens, subtract=True)
        self._tokens(day, hour, model, tokens)
        self.messages[message_id] = [
            ms if usage_only else start,
            ms,
            model,
            tokens,
            day,
        ]
        if "rates" in usage:
            self.charges[message_id] = cost(
                model, dict(zip(TOKEN_FIELDS, tokens)), usage["rates"]
            )
        else:
            self.charges.pop(message_id, None)
        if usage.get("cache_read_input_tokens") is None and (
            inputs := sum(tokens) - tokens[1]
        ):
            self.unmeasured[message_id] = inputs
        else:
            self.unmeasured.pop(message_id, None)
        if usage_only:
            self.reported_context = usage.get("context")
        else:
            self.last_usage = (model, usage)

    def result(self) -> UsageTotals:
        """Return the usage of what was counted so far, as transcript_usage does."""
        charges: dict[str, list[float | None]] = {}
        unrated: dict[str, list[int]] = {}
        for message_id, (_, _, model, tokens, _) in self.messages.items():
            if message_id in self.charges:
                charges.setdefault(model, []).append(self.charges[message_id])
            else:
                counts = unrated.setdefault(model, [0] * len(TOKEN_FIELDS))
                for i, count in enumerate(tokens):
                    counts[i] += count
        by_model = _priced_models(self.by_model, charges, unrated)
        wall_ms = self.last_ms - self.first_ms if self.first_ms is not None else 0
        result = {
            "wall_s": wall_ms / 1000,
            **_summary(self.model_ms, self.tools_ms, by_model),
            "tools": {
                name: {"calls": calls, "seconds": ms / 1000}
                for name, (calls, ms) in self.tools.items()
            },
            "slowest": [
                {"tool": name, "seconds": ms / 1000, "at": at}
                for ms, name, at in self.slowest
            ],
            "by_model": by_model,
            "by_day": self.by_day(),
        }
        totals = UsageTotals(result)
        totals.unmeasured_input = sum(self.unmeasured.values())
        return totals

    def by_day(self) -> dict:
        """Return time, tokens and cost per UTC day: model time and tokens on the day a message started, tool time on the day a call started."""
        charges: dict[str, dict[str, list[float | None]]] = {}
        unrated: dict[str, dict[str, list[int]]] = {}
        for message_id, (_, _, model, tokens, day) in self.messages.items():
            if message_id in self.charges:
                charges.setdefault(day, {}).setdefault(model, []).append(
                    self.charges[message_id]
                )
            else:
                counts = unrated.setdefault(day, {}).setdefault(
                    model, [0] * len(TOKEN_FIELDS)
                )
                for i, count in enumerate(tokens):
                    counts[i] += count
        models = {day: {} for day in self.days}
        for (day, model), counts in self.day_tokens.items():
            models.setdefault(day, {})[model] = counts
        return {
            day: _summary(
                *self.days.get(day, (0, 0)),
                _priced_models(models[day], charges.get(day, {}), unrated.get(day, {})),
            )
            for day in sorted(models)
        }

    def description(self) -> str | None:
        """Return the first prompt cut to DESCRIPTION_CHARS characters."""
        return (
            self.first_prompt[:DESCRIPTION_CHARS]
            if self.first_prompt is not None
            else None
        )


def _priced_models(counts_by_model, charges, unrated):
    """Price each model once for the selected period."""
    result = {}
    for model, counts in counts_by_model.items():
        tokens = dict(zip(TOKEN_FIELDS, counts))
        parts = list(charges.get(model, ()))
        if model in unrated:
            unrated_tokens = dict(zip(TOKEN_FIELDS, unrated[model]))
            if any(unrated_tokens.values()) or not parts:
                parts.append(cost(model, unrated_tokens))
        price = total_cost(parts) if parts else cost(model, tokens)
        result[model] = {**tokens, "cost_usd": price}
    return result


def _summary(model_ms, tools_ms, models):
    """Total a day or a whole transcript using the same priced model rows."""
    return {
        "model_s": model_ms / 1000,
        "tools_s": tools_ms / 1000,
        "busy_s": (model_ms + tools_ms) / 1000,
        "tokens": {
            field: sum(row[field] for row in models.values()) for field in TOKEN_FIELDS
        },
        "cost_usd": total_cost(row["cost_usd"] for row in models.values()),
    }


def merged(counters: list["UsageCounter"]) -> UsageCounter:
    """Merge transcripts, counting only the first occurrence of each message and tool call ID."""
    total = UsageCounter()
    latest_ttl_ms = None
    for counter in counters:
        for message_id, known in counter.messages.items():
            if message_id not in total.messages:
                total.messages[message_id] = known
                if message_id in counter.charges:
                    total.charges[message_id] = counter.charges[message_id]
                if message_id in counter.unmeasured:
                    total.unmeasured[message_id] = counter.unmeasured[message_id]
                total.message_hours[message_id] = counter.message_hours[message_id]
        for call_id, call in counter.calls.items():
            total.calls.setdefault(call_id, call)
        if total.first_prompt is None:
            total.first_prompt = counter.first_prompt
        if counter.last_usage is not None:
            total.last_usage = counter.last_usage
        if counter.last_cache_ttl_seconds is not None:
            ms = counter.last_assistant_ms
            if ms is None:
                ms = -1
            if latest_ttl_ms is None or ms >= latest_ttl_ms:
                latest_ttl_ms = ms
                total.last_cache_ttl_seconds = counter.last_cache_ttl_seconds
    total.first_ms = min(
        (c.first_ms for c in counters if c.first_ms is not None), default=None
    )
    total.last_ms = max(
        (c.last_ms for c in counters if c.last_ms is not None), default=None
    )
    total.last_assistant_ms = max(
        (c.last_assistant_ms for c in counters if c.last_assistant_ms is not None),
        default=None,
    )
    for message_id, (start, last, model, tokens, day) in total.messages.items():
        hour = total.message_hours[message_id]
        total.model_ms += last - start
        total.days.setdefault(day, [0, 0])[0] += last - start
        total._tokens(day, hour, model, tokens)
    for name, at, start_ms, ms in total.calls.values():
        total.tools.setdefault(name, [0, 0])[0] += 1
        if ms is not None:
            total._duration(name, at, start_ms, ms)
    return total


def total_cost(costs) -> float | None:
    """Return the sum of costs rounded to 6 decimals, or None if any is None."""
    costs = list(costs)
    return None if any(part is None for part in costs) else round(sum(costs), 6)


def transcript_usage(path: Path) -> dict:
    """Return time per model and tool, tokens and cost of one transcript."""
    return _count(path).result()


def _count(path):
    """Fold one JSONL transcript into its counter."""
    counter = UsageCounter()
    for record in file_records(path):
        counter.add(record)
    return counter


def combine(parts: list[dict]) -> UsageTotals:
    """Return the total of several usages: numbers summed, tools merged by name, slowest re-ranked."""
    total = UsageCounter().result()
    for field in ("wall_s", "model_s", "tools_s", "busy_s"):
        total[field] = round(sum(part[field] for part in parts), 3)
    for part in parts:
        if isinstance(part, UsageTotals):
            total.unmeasured_input += part.unmeasured_input
        for name, tool in part["tools"].items():
            merged = total["tools"].setdefault(name, {"calls": 0, "seconds": 0})
            merged["calls"] += tool["calls"]
            merged["seconds"] = round(merged["seconds"] + tool["seconds"], 3)
        for field in TOKEN_FIELDS:
            total["tokens"][field] += part["tokens"][field]
        for model, usage in part["by_model"].items():
            merged = total["by_model"].setdefault(
                model, {**dict.fromkeys(TOKEN_FIELDS, 0), "cost_usd": 0}
            )
            for field in TOKEN_FIELDS:
                merged[field] += usage[field]
            merged["cost_usd"] = total_cost([merged["cost_usd"], usage["cost_usd"]])
        for day, usage in part["by_day"].items():
            merged = total["by_day"].setdefault(day, zero_day())
            for field in ("busy_s", "model_s", "tools_s"):
                merged[field] = round(merged[field] + usage[field], 3)
            for field in TOKEN_FIELDS:
                merged["tokens"][field] += usage["tokens"][field]
            merged["cost_usd"] = total_cost([merged["cost_usd"], usage["cost_usd"]])
    total["by_day"] = dict(sorted(total["by_day"].items()))
    slowest = [call for part in parts for call in part["slowest"]]
    total["slowest"] = sorted(slowest, key=lambda call: -call["seconds"])[:SLOWEST]
    total["cost_usd"] = total_cost(part["cost_usd"] for part in parts)
    return total


def zero_day() -> dict:
    """Return the usage of a day with nothing in it."""
    return {
        "busy_s": 0,
        "model_s": 0,
        "tools_s": 0,
        "tokens": dict.fromkeys(TOKEN_FIELDS, 0),
        "cost_usd": 0,
    }


def session_result(
    main: dict, subagents: list[tuple[str, str | None, int | None, dict]]
) -> dict:
    """Return the D5 shape from the main usage and (id, description, first record ms, usage) of each subagent."""
    ordered = sorted(subagents, key=lambda sub: (sub[2] is None, sub[2] or 0, sub[0]))
    return {
        "session": main,
        "subagents": [
            {"id": agent_id, "description": description, **usage}
            for agent_id, description, _, usage in ordered
        ],
        "total": combine([main] + [usage for *_, usage in ordered]),
    }


def subagent_files(transcript: Path) -> list[tuple[str, Path]]:
    """Return (agent id, path) of each subagent transcript of a session transcript."""
    folder = transcript.parent / transcript.stem / "subagents"
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return []
    return [
        (name.removeprefix("agent-").removesuffix(".jsonl"), folder / name)
        for name in names
        if name.startswith("agent-") and name.endswith(".jsonl")
    ]


def session_usage(claude_home: Path, session_id: str) -> dict:
    """Return the usage of a session's transcript, each subagent and their total."""
    transcript = find_transcript(claude_home, session_id)
    if transcript is None:
        return session_result(UsageCounter().result(), [])
    main = _count(transcript)
    subagents = []
    for agent_id, path in subagent_files(transcript):
        counter = _count(path)
        subagents.append(
            (agent_id, counter.description(), counter.first_ms, counter.result())
        )
    return session_result(main.result(), subagents)
