"""Read the ACP model picker and account for turns from optional CLI prices."""

import asyncio
import json
import math
from uuid import uuid4

from flotilla.drivers import base as shared
from flotilla.infra.subproc import communicate, spawn
from flotilla.lifecycle.doing import context
from flotilla.usage.prices import cost
from flotilla.usage.usage import TOKEN_FIELDS, message_tokens


def _mapping(value):
    """Treat absent or unfamiliar optional metadata as unknown."""
    return value if isinstance(value, dict) else {}


def _count(value):
    """Accept only nonnegative ACP token counts."""
    return value if type(value) is int and value >= 0 else 0


def _catalog_rows(text):
    """Decode each provider/model line and its following multiline JSON object."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        end = text.find("\n", pos)
        if end < 0:
            return
        key = text[pos:end].strip()
        pos = end + 1
        if "/" not in key:
            continue
        while pos < len(text) and text[pos].isspace():
            pos += 1
        try:
            row, pos = decoder.raw_decode(text, pos)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield key, row


def _rates(row):
    """Translate per-million prices into the board's token categories."""
    prices = _mapping(row.get("cost"))
    cache = _mapping(prices.get("cache"))
    values = (
        prices.get("input"),
        prices.get("output"),
        cache.get("write"),
        cache.get("write"),
        cache.get("read"),
    )
    return {
        key: value
        for key, value in zip(TOKEN_FIELDS, values)
        if type(value) in (float, int) and math.isfinite(value) and value >= 0
    }


class _Models:
    """Keep the live ACP model in sync with the next launch and transcript."""

    def _save_metadata(self):
        """Atomically replace only the board-owned session mapping."""
        if self._metadata_path is None:
            return
        if self.model:
            self._metadata["model"] = self.model
        temporary = self._metadata_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._metadata))
        temporary.replace(self._metadata_path)

    def _read_options(self, result):
        """Publish the model selector, ignoring unrelated mode options."""
        for option in result.get("configOptions") or []:
            if _mapping(option).get("id") != "model":
                continue
            current = option.get("currentValue")
            if shared.stripped(current):
                self.model = current
            options = option.get("options")
            if isinstance(options, list) and options:
                self._has_options = True
                self.emit_models(
                    options, id_key="value", name_key="name", default=self.model
                )

    async def set_model(self, model: str) -> None:
        """Switch via ACP and persist the acknowledged selection."""
        if not self._session_alive():
            raise shared.DriverError("OpenCode is not running")
        if self.model == model:
            return
        try:
            result = await self._rpc(
                "session/set_config_option",
                {
                    "sessionId": self._acp_session_id,
                    "configId": "model",
                    "value": model,
                },
                timeout=15,
            )
        except (shared.DriverError, TimeoutError):
            raise shared.DriverError(
                "OpenCode could not select the requested model"
            ) from None
        self.model = model
        self._read_options(result or {})
        self._save_metadata()

    async def _load_catalog(self, cli, cwd):
        """Cache metadata for this ACP process without delaying startup."""
        try:
            proc = await spawn(
                [cli, "models", "--verbose"], cwd=cwd, stderr=asyncio.subprocess.DEVNULL
            )
            streams = await communicate(proc, 8)
        except OSError:
            return
        if streams and not proc.returncode:
            self._catalog = dict(_catalog_rows(streams[0].decode(errors="replace")))
            if not self._has_options:
                self.emit_models(
                    [
                        {"id": key, "name": row.get("name")}
                        for key, row in self._catalog.items()
                    ],
                    id_key="id",
                    name_key="name",
                    default=self.model,
                )

    def _usage_update(self, update):
        """Display interim context without charging cumulative usage twice."""
        fields = {**update, **_mapping(update.get("usage"))}
        self._turn_usage.update(fields)
        used = _count(fields.get("used")) or _count(fields.get("totalTokens"))
        if used:
            self._context = context(used, _count(fields.get("size")) or self._window())
            self._emit_usage(self._context, cost_usd=None)

    def _window(self):
        """Read the selected model's context limit."""
        return (
            _count(
                _mapping(self._catalog.get(self.model, {}).get("limit")).get("context")
            )
            or None
        )

    def _record_usage(self, usage):
        """Price the final prompt once and persist its reported context."""
        fields = {**self._turn_usage, **_mapping(usage)}
        if not fields:
            return
        inputs, output, read, written = (
            _count(fields.get(key))
            for key in (
                "inputTokens",
                "outputTokens",
                "cachedReadTokens",
                "cachedWriteTokens",
            )
        )
        used = (
            _count(fields.get("totalTokens"))
            or _count(fields.get("used"))
            or inputs + output
        )
        if not used and not (inputs or output or read or written):
            return
        self._context = context(used, _count(fields.get("size")) or self._window())
        counts = {
            "input_tokens": max(0, inputs - read - written),
            "output_tokens": output,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": written,
            "context": self._context,
        }
        rates = _rates(self._catalog.get(self.model, {}))
        counts["rates"] = rates
        tokens = dict(zip(TOKEN_FIELDS, message_tokens(counts)))
        charge = cost(self.model or "?", tokens, rates)
        for key, value in tokens.items():
            self._usage_tokens[key] += value
        self._usage_cost = (
            None
            if charge is None or self._usage_cost is None
            else self._usage_cost + charge
        )
        message = {
            "id": uuid4().hex,
            "model": self.model,
            "content": [],
            "usage": counts,
        }
        record = shared.transcript_record("assistant", shared.now_ts(), message)
        shared.append_record(self._transcript, {**record, "usageOnly": True})
        self._emit_usage(self._context, cost_usd=charge)
        if self.policy.interactive and not self.config.handoff:
            self.emit({"type": "compact_context", "used": used})
