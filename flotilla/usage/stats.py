"""Stats over all sessions, for the Stats tab."""

from bisect import bisect_right
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from flotilla.coordination.messages import epoch
from flotilla.log import resolve_renames
from flotilla.usage.prices import cost
from flotilla.usage.usage import (
    HOUR_MS,
    TOKEN_FIELDS,
    UsageCounter,
    combine,
    ms_of,
    total_cost,
    zero_day,
)

MAX_HOURS = 24 * 62


def utc_day(ts: str) -> str:
    """Return the UTC day of a timestamp as 2026-11-15."""
    return datetime.fromisoformat(ts).astimezone(UTC).strftime("%Y-%m-%d")


def _session_id(event: dict) -> str:
    """Fall back to the legacy timestamp and screen identifier."""
    return event.get("id") or f"{event['ts']}/{event.get('screen') or event['name']}"


def messages_for_driver(
    items: list[dict], events: list[dict], driver: str
) -> list[dict]:
    """Return messages with a sender or recipient that used driver when sent."""
    kinds = {
        "session_new",
        "session_convert",
        "session_driver",
        "session_forget",
        "session_rename",
    }
    relevant = [event for event in events if event["type"] in kinds]
    by_name, final_names = {}, {}
    owners, instances, resolved = {}, {}, {}
    # Some messages still use literal names, others were rewritten by session_rename.
    for event, final in zip(relevant, resolve_renames(relevant)):
        kind, when = event["type"], epoch(event["ts"])
        if kind == "session_rename":
            old, new = event["old"], event["new"]
            sid = by_name.pop(old, None)
            if sid is not None:
                by_name[new] = sid
                owners.setdefault(old, []).append((when, None))
                owners.setdefault(new, []).append((when, sid))
            continue
        if kind == "session_driver":
            sid, used = event["session"], event["driver"]
            final_name = final_names.get(sid)
        else:
            name, final_name = event["name"], final["name"]
            if kind == "session_new":
                sid = by_name[name] = _session_id(event)
                owners.setdefault(name, []).append((when, sid))
                final_names[_session_id(final)] = final_name
                used = event.get("driver") or (
                    "claude" if event.get("kind") == "sdk" else "screen"
                )
            elif kind == "session_forget":
                sid, used = by_name.pop(name, None), None
                owners.setdefault(name, []).append((when, None))
            else:
                sid, used = by_name.get(name), "claude"
        if sid is not None:
            instances.setdefault(sid, []).append((when, used))
        if final_name is not None:
            resolved.setdefault(final_name, []).append((when, used))
    for history in (owners, instances, resolved):
        for changes in history.values():
            changes.sort(key=lambda change: change[0])

    def at_time(history, key, sent):
        changes = history.get(key, ())
        after = bisect_right(changes, sent, key=lambda change: change[0])
        return changes[after - 1][1] if after else None

    def used_driver(party, sent):
        head = (party or "").partition("/")[0]
        sid = at_time(owners, head, sent)
        return (
            at_time(instances, sid, sent)
            if sid is not None
            else at_time(resolved, head, sent)
        )

    matched = []
    for item in items:
        sent = epoch(item["sent"])
        if (
            used_driver(item["from"], sent) == driver
            or used_driver(item["to"], sent) == driver
        ):
            matched.append(item)
    return matched


def stats(
    totals: dict[str, dict],
    items: list[dict],
    days: int,
    today: date,
    drivers: dict[str, str] | None = None,
    provider_totals: dict[str, dict[str, dict]] | None = None,
) -> dict:
    """Aggregate daily, driver, session, tool and model usage, including historical providers."""

    def metrics(usage):
        return {key: usage[key] for key in ("cost_usd", "busy_s", "tokens")}

    def by_cost(row):
        return -(row["cost_usd"] or 0)

    combined = combine(list(totals.values()))
    sent = Counter(utc_day(item["sent"]) for item in items)
    rows = []
    for offset in range(days - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        usage = combined["by_day"].get(day, zero_day())
        rows.append(
            {
                "day": day,
                "busy_s": usage["busy_s"],
                "cost_usd": usage["cost_usd"],
                "tokens": usage["tokens"],
                "messages": sent[day],
            }
        )
    sessions, groups = [], {} if provider_totals is None else provider_totals
    for name, total in totals.items():
        driver = drivers.get(name) if drivers else None
        sessions.append({"name": name, "driver": driver, **metrics(total)})
        if provider_totals is None:
            groups.setdefault(driver or "unknown", {})[name] = total
    driver_rows = [
        {
            "driver": key,
            "sessions": len(group),
            **metrics(combine(list(group.values()))),
        }
        for key, group in groups.items()
    ]
    tools = [
        {"tool": tool, "calls": usage["calls"], "seconds": usage["seconds"]}
        for tool, usage in combined["tools"].items()
    ]
    models = [
        {
            "model": model,
            "tokens": {field: usage[field] for field in TOKEN_FIELDS},
            "cost_usd": usage["cost_usd"],
        }
        for model, usage in combined["by_model"].items()
    ]
    return {
        "days": rows,
        "drivers": sorted(
            driver_rows, key=lambda row: (by_cost(row), -row["busy_s"], row["driver"])
        ),
        "sessions": sorted(sessions, key=by_cost),
        "tools": sorted(tools, key=lambda row: -row["seconds"]),
        "models": sorted(models, key=by_cost),
    }


def hourly(
    counters: list[UsageCounter], prompts: list[str], first: int, count: int
) -> list[dict]:
    """Return tokens, cost and prompts per UTC hour since first, including empty hours."""
    tokens: dict[int, dict[str, list[int]]] = {}
    for counter in counters:
        for (hour, model), counts in counter.hour_tokens.items():
            if first <= hour < first + count:
                bucket = tokens.setdefault(hour, {}).setdefault(
                    model, [0] * len(TOKEN_FIELDS)
                )
                for i, each in enumerate(counts):
                    bucket[i] += each
    typed = Counter(ms_of(ts) // HOUR_MS for ts in prompts)
    rows = []
    for hour in range(first, first + count):
        models = {
            model: dict(zip(TOKEN_FIELDS, counts))
            for model, counts in tokens.get(hour, {}).items()
        }
        total = {
            field: sum(each[field] for each in models.values())
            for field in TOKEN_FIELDS
        }
        moment = datetime.fromtimestamp(hour * HOUR_MS / 1000, UTC)
        rows.append(
            {
                "hour": moment.strftime("%Y-%m-%dT%H:00:00Z"),
                "input": total["input"],
                "output": total["output"],
                "cache_read": total["cache_read"],
                "cache_write": total["cache_write_5m"] + total["cache_write_1h"],
                "cost_usd": total_cost(
                    cost(model, each) for model, each in models.items()
                ),
                "prompts": typed[hour],
            }
        )
    return rows
