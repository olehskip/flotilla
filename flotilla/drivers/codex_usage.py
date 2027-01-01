"""Translate Codex quota windows and thread accounting into board usage."""

from pathlib import Path

from flotilla.drivers.base import append_record
from flotilla.infra.jsonl import file_records
from flotilla.lifecycle.doing import context
from flotilla.log import now_ts
from flotilla.usage.prices import cost
from flotilla.usage.usage import TOKEN_FIELDS, message_tokens

WINDOWS = {300: "codex_five_hour", 10080: "codex_seven_day"}
TOTAL_FIELDS = (
    "inputTokens",
    "outputTokens",
    "cachedInputTokens",
    "cacheWriteInputTokens",
)


def quota_events(snapshot: dict) -> list[dict]:
    """Return the two plan windows present in a Codex rate-limit snapshot."""
    if snapshot.get("limitId") not in (None, "codex"):
        return []
    events = []
    for key in ("primary", "secondary"):
        window = snapshot.get(key) or {}
        name = WINDOWS.get(window.get("windowDurationMins"))
        if name is None:
            continue
        used = max(0, min(window["usedPercent"], 100))
        events.append(
            {
                "type": "rate_limit",
                "rate_limit_type": name,
                "status": "rejected"
                if used == 100
                else "allowed_warning"
                if used >= 80
                else "allowed",
                "utilization": used / 100,
                "resets_at": window.get("resetsAt"),
            }
        )
    return events


class ThreadUsage:
    """Track cumulative native usage and persist the billing delta of each board turn."""

    def __init__(self, path: Path):
        """Recover the last accepted native counters from the board transcript."""
        self.path = path
        self.total = dict.fromkeys(TOTAL_FIELDS, 0)
        self.turn: str | None = None
        self.segment = 0
        self.start = self.total
        self.context_used: int | None = None
        for record in file_records(path):
            if totals := record.get("codexTokenTotal"):
                self.total = totals
                fill = record["message"]["usage"].get("context") or {}
                self.context_used = fill.get("used")

    def advance_segment(self) -> None:
        """Start a new billing segment within the active turn after a mid-turn steer."""
        self.segment += 1
        self.start = self.total

    def update(self, payload: dict, active: bool, thread_id: str, model: str) -> dict:
        """Append an idempotent turn usage record and return the runner context event."""
        usage = payload["tokenUsage"]
        total = {key: usage["total"].get(key, 0) for key in TOTAL_FIELDS}
        last = usage["last"]
        fill = context(last["totalTokens"], usage.get("modelContextWindow"))
        charge = None
        if not active:
            self.total = total
        elif total != self.total and all(
            total[key] >= self.total[key] for key in TOTAL_FIELDS
        ):
            turn = payload["turnId"]
            if self.turn != turn:
                self.turn = turn
                self.segment = 0
                self.start = self.total
            inputs, output, read, written = (
                total[key] - self.start[key] for key in TOTAL_FIELDS
            )
            counts = {
                "input_tokens": max(0, inputs - read - written),
                "output_tokens": output,
                "cache_creation_input_tokens": written,
                "context": fill,
            }
            if usage["total"].get("cachedInputTokens") is not None:
                counts["cache_read_input_tokens"] = read
            message_id = f"codex-usage-{thread_id}-{turn}"
            if self.segment:
                message_id += f"-{self.segment}"
            message = {"id": message_id, "model": model, "content": [], "usage": counts}
            append_record(
                self.path,
                {
                    "type": "assistant",
                    "timestamp": now_ts(),
                    "usageOnly": True,
                    "codexTokenTotal": total,
                    "message": message,
                },
                ensure_ascii=True,
            )
            self.total = total
            charge = cost(model, dict(zip(TOKEN_FIELDS, message_tokens(counts))))
        return {"type": "usage", "context": fill, "cost_usd": charge}
