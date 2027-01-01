"""Render the measured daily audit without reading any source text."""

SOURCES = {
    "user": "User requests",
    "peer": "Peer messages",
    "alert": "Other board alerts",
    "watch": "Watch notifications",
    "run": "Run notifications",
    "delegate": "Delegate notifications",
    "session": "Session notifications",
    "radar": "Radar alerts",
    "unknown": "Source unavailable",
}

WHY = {
    "cache_busts": "These steps reused less than 30% of their input despite recent activity, which can increase costs.",
    "cold_wakes": "Resuming after a long pause can require processing much of the conversation again.",
    "cost_usd": "Each listed session accounted for at least $100 in known charges.",
    "context": "Carrying a long history into each step leaves less room for new work.",
    "compacts": "Frequent summaries can lose decisions that later steps need.",
    "early_compacts": "Summarizing short conversations can discard useful detail.",
    "failed_compacts": "The original context may still be near its limit.",
    "missing_handoffs": "The next conversation may lack the previous task state.",
    "command_loops": "Repeating the command without addressing the error can waste more steps.",
    "tool_loops": "Retries can keep failing if they use an outdated target.",
    "repeated_errors": "A recurring error can prevent a session from completing a turn.",
    "oom_kills": "The system stopped work to free memory. Unsaved progress may be lost.",
    "stalled_runs": "A silent job may be blocked or just missing progress reports.",
    "failed_runs": "Restarting from scratch may repeat the same failure and lose completed work.",
    "overdue": "Other sessions may be waiting for a decision.",
    "refused": "The sender may need another session to take the task.",
    "declined_secrets": "The task may depend on access that has not been granted.",
    "client_errors": "Repeated browser errors can disrupt board controls.",
    "oversized_results": "Large responses can fill the context with irrelevant text.",
    "polls": "Each manual check can add a model step while work is still running.",
    "raw_searches": "Repeated searches can return the same source text many times.",
}


def _number(value):
    """Show at most one fractional digit and never use scientific notation."""
    for scale, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1000, "k"), (1, "")):
        if value >= scale or scale == 1:
            return f"{value / scale:.1f}".removesuffix(".0") + suffix


def _bytes(value):
    """Use decimal units consistent with the large-result threshold."""
    for unit, scale in (("GB", 10**9), ("MB", 10**6), ("kB", 1000)):
        if value >= scale:
            return f"{value / scale:.1f} {unit}"
    return f"{value} B"


def _hit(row):
    """Distinguish unavailable measurements from a zero hit rate."""
    ratio = row["cache_hit_ratio"]
    return "n/a" if ratio is None else f"{ratio:.1%}"


def _cost(row, *, partial=True):
    """Show only the subtotal covered by telemetry."""
    if row["unpriced_tokens"] == row["tokens"]:
        return "n/a"
    amount = row["cost_usd"]
    value = "<$0.01" if 0 < amount < 0.005 else f"${amount:,.2f}"
    return value + (" partial" if partial and row["unpriced_tokens"] else "")


def _omitted(total, limit, unit):
    """Account for every entry left in JSON only."""
    return f" ({total - limit} {unit} omitted)" if total > limit else ""


EVIDENCE = {
    "context": "{avg_input_per_step} input tokens per step across {steps} steps",
    "cache_busts": "{cache_bust_tokens} uncached tokens across {cache_busts} steps with low cache reuse",
    "cold_wakes": "{cold_wakes} cold wake{plural} · {cold_wake_tokens} uncached tokens",
    "compacts": "{safe_compacts} safe and {native_compacts} native compactions",
    "oversized_results": "{oversized_results} result{plural} over 50 kB · largest {max_bytes}",
    "raw_searches": "{source_searches} direct source searches · {code_searches} via the index",
    "cost_usd": "${cost_usd:,.2f} in known charges",
    "stalled_runs": "{stalled_runs} stall{plural}{limit}",
}
WAKE_REASONS = {
    "peer": "A single routine update can reload a large conversation before anyone needs a reply.",
    "alert": "Routine notices can trigger a large request while a session is idle.",
}


def _evidence(kind, facts):
    """Describe the measured impact in units appropriate to the finding."""
    if "reason" in facts:
        return f"{facts['count']} failures · {facts['reason']}"
    if kind not in EVIDENCE:
        return f"{facts[kind]} in this period"
    values = dict(facts)
    for field in ("avg_input_per_step", "cache_bust_tokens", "cold_wake_tokens"):
        if field in facts:
            values[field] = _number(facts[field])
    if "max_bytes" in facts:
        values["max_bytes"] = _bytes(facts["max_bytes"])
    minutes = facts.get("stall_minutes")
    values["limit"] = f" at {minutes} min" if minutes else ""
    values["plural"] = "" if facts.get(kind) == 1 else "s"
    return EVIDENCE[kind].format_map(values)


def markdown(summary, sessions, findings, hours) -> str:
    """Pair every ranked diagnosis with evidence, affected sessions and an action."""
    s = summary
    lines = [f"# Daily retro ({hours} h)", "", "## Snapshot", ""]
    spend = f"- **Known spend** {_cost(s, partial=False)}"
    if s["unpriced_tokens"]:
        share = s["unpriced_tokens"] / s["tokens"]
        spend += (
            f". {_number(s['unpriced_tokens'])} tokens ({share:.1%}) were unpriced."
        )
    lines.append(spend)
    if s["cost_usd"]:
        top = max(sessions, key=lambda name: sessions[name]["cost_usd"])
        lines.append(
            f"- **Largest known subtotal** {top} accounted for {_cost(sessions[top], partial=False)}."
        )
    if s["cold_wakes"]:
        source, wake = max(
            s["triggers"].items(), key=lambda item: item[1]["cold_wake_tokens"]
        )
        lines.append(
            f"- **After idle time** {SOURCES[source]} accounted for {_number(wake['cold_wake_tokens'])} of {_number(s['cold_wake_tokens'])} uncached tokens on cold wakes."
        )
    inferred = s["inferred_compacts"]
    estimate = f" ({inferred} inferred from context drops)" if inferred else ""
    lines.extend(
        [
            f"- **Activity** {s['sessions']} sessions, {s['steps']:,} steps, {_number(s['input_tokens'])} input and {_number(s['output_tokens'])} output tokens.",
            f"- **Cache** {_hit(s)} hit rate, {_number(s['uncached_tokens'])} uncached input tokens, {s['cache_busts']} steps with low cache reuse and {s['cold_wakes']} cold wakes.",
            f"- **Compactions** {s['safe_compacts']} safe, {s['native_compacts']} native{estimate}, {s['failed_compacts']} failed.",
            f"- **Tools and browser** {s['failed_tools']:,} failed calls out of {s['tool_calls']:,} tool calls, {s['client_errors']} browser errors.",
            f"- **Jobs** {s['oom_kills']} out-of-memory (OOM) kills, {s['stalled_runs']} stalled runs, {s['failed_runs']} failed runs.",
        ]
    )
    if findings:
        lines.extend(["", "## Findings" + _omitted(len(findings), 20, "findings")])
        for index, item in enumerate(findings[:20], 1):
            facts = item["evidence"]
            kind = item["kind"]
            title = item["headline"]
            if kind == "cold_wakes":
                title = f"{SOURCES[facts['trigger']]} after idle time"
            elif target := facts.get("tool") or facts.get("run"):
                title += f" ({target})"
            lines.extend(
                [
                    "",
                    f"### {index}. {title} · {item['severity'].title()}",
                    "",
                    _evidence(kind, facts),
                ]
            )
            names = []
            for contributor in facts["contributors"]:
                name = contributor["session"]
                if kind == "compacts":
                    types = [
                        f"{contributor[key]} {label}"
                        for key, label in (
                            ("safe_compacts", "safe"),
                            ("native_compacts", "native"),
                        )
                        if contributor[key]
                    ]
                    name += " (" + ", ".join(types) + ")"
                names.append(name)
            if names:
                lines.extend(
                    [
                        "",
                        ("**Session** " if len(names) == 1 else "**Sessions** ")
                        + ", ".join(names[:10])
                        + _omitted(len(names), 10, "sessions"),
                    ]
                )
            why = WAKE_REASONS.get(facts.get("trigger"), WHY[kind])
            if kind == "command_loops" and facts["reason"] == "assertion failure":
                why = "The test result differed from what the test expected. A retry alone may reproduce it."
            lines.extend(
                [
                    "",
                    f"- **Why it matters** {why}",
                    f"- **What to do** {item['recommendation']}",
                ]
            )
    if sessions:
        lines.extend(
            [
                "",
                "## Sessions" + _omitted(len(sessions), 25, "sessions"),
                "",
                "Totals include delegates and subagents. The driver shown is the session’s current driver. A partial cost covers only priced tokens.",
                "",
                "| Session | Driver | Known cost | Tokens | Cache hit | Peak context | Compactions | Failed calls |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for name, row in list(sessions.items())[:25]:
            lines.append(
                f"| {name} | {row['driver']} | {_cost(row)} | {_number(row['tokens'])} | {_hit(row)} | {_number(row['max_context_tokens'])} | {row['compacts']} | {row['failed_tools']} |"
            )
    if s["triggers"]:
        lines.extend(
            [
                "",
                "## What woke sessions up",
                "",
                "A cold wake means at least 30k uncached input tokens after an estimated cache expiry.",
                "",
                "| Source | Turns | Tokens | Cold wakes | Uncached on wake |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for source, row in sorted(
            s["triggers"].items(), key=lambda pair: -pair[1]["tokens"]
        ):
            lines.append(
                f"| {SOURCES[source]} | {row['turns']} | {_number(row['tokens'])} | {row['cold_wakes']} | {_number(row['cold_wake_tokens'])} |"
            )
    tools = s["tools"]
    if tools:
        lines.extend(
            [
                "",
                "## Top tools" + _omitted(len(tools), 10, "others"),
                "",
                "| Tool | Calls | Failures | Bytes returned |",
                "| --- | ---: | ---: | ---: |",
            ]
        )
        for name, row in sorted(tools.items(), key=lambda pair: -pair[1]["calls"])[:10]:
            lines.append(
                f"| {name} | {row['calls']:,} | {row['failures']} | {_bytes(row['bytes'])} |"
            )
    return "\n".join(lines) + "\n"
