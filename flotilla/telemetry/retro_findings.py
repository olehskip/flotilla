"""Group measured problems into ranked, privacy-safe recommendations."""

import re
from collections import defaultdict

UNSAFE = re.compile(
    r"^(?:AKIA|ASIA|github_pat_|eyJ)|[a-z0-9]{28}|private|password|passwd|secret|bearer|token|api[_-]?key|^sk-|^gh[pousr]_|^xox[baprs]-",
    re.IGNORECASE,
)
DIAGNOSTICS = {
    "connection refused": r"connection refused|econnrefused",
    "connection reset": r"connection reset|econnreset",
    "timeout": r"timed out|deadline exceeded|\b(?:request|read|connect(?:ion)?|gateway) timeout\b|\btimeout(?:error|exception)\b|^timeout(?:$|:| after )",
    "permission denied": r"permission denied|access denied|forbidden|eacces|\b403\b",
    "authentication failed": r"unauth|authenticat|\b401\b",
    "rate limit": r"rate.limit|too many requests|\b429\b",
    "out of memory": r"out of memory|\boom\b|memoryerror",
    "no space left on device": r"no space|disk full|enospc",
    "command not found": r"command not found",
    "file not found": r"no such file|file not found|filenotfound|enoent",
    "not found": r"not found|\b404\b",
    "DNS failure": r"resolve host|name resolution|dns",
    "service unavailable": r"unavailable|\b503\b",
    "bad gateway": r"bad gateway|\b502\b",
    "internal server error": r"internal server error|\b500\b",
    "context limit": r"context (window|length|limit)|prompt too long",
    "compaction failure": r"\bcompact(?:ion)? (?:has )?failed|failed to compact",
    "assertion failure": r"assertion|assert failed",
    "syntax error": r"syntaxerror|syntax error",
    "import error": r"importerror|no module named",
    "traceback": r"traceback",
    "process killed": r"killed|sigkill",
    "connection failure": r"failed to connect",
    "invalid argument": r"invalid argument|invalid input|validation error",
}


def identifier(value, default):
    """Allow short identifiers without addresses, paths or credential markers."""
    if (
        isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", value)
        and not UNSAFE.search(value)
    ):
        return value
    return default


def reason(text):
    """Reduce untrusted diagnostic text to a fixed class or exit status."""
    if isinstance(text, str):
        for label, pattern in DIAGNOSTICS.items():
            if re.search(pattern, text, re.IGNORECASE):
                return label
        if match := re.search(
            r"\bexit(?:ed)?(?: with)?(?: code| status)?[ :=]+(\d{1,3})\b",
            text,
            re.IGNORECASE,
        ):
            return f"exit code {int(match[1])}"
    return "unclassified failure"


RULES = {
    "cache_busts": (
        "high",
        "cost_cache",
        "Low cache reuse during active work",
        "Check the largest low-hit steps for full file or log dumps. Request just the changed lines next time.",
    ),
    "cold_wakes": (
        "medium",
        "cost_cache",
        "Large requests after idle time",
        "Batch follow-ups from the same source before cache expiry.",
    ),
    "cost_usd": (
        "high",
        "cost_cache",
        "High session spend",
        "Set a spend checkpoint before extending these sessions.",
    ),
    "context": (
        "high",
        "cost_cache",
        "Large context without compaction",
        "At the next task boundary, save the open decisions and use Safe compact.",
    ),
    "compacts": (
        "medium",
        "cost_cache",
        "Repeated compaction",
        "Save a short task handoff and keep long tool output in files.",
    ),
    "early_compacts": (
        "low",
        "cost_cache",
        "Compaction below 50k tokens",
        "Check the compact threshold against the model context window.",
    ),
    "failed_compacts": (
        "high",
        "failures_loops",
        "Failed compactions",
        "Inspect the compact failure before retrying with less context.",
    ),
    "missing_handoffs": (
        "high",
        "failures_loops",
        "Missing handoffs",
        "Verify the handoff is saved before clearing the session.",
    ),
    "command_loops": (
        "medium",
        "failures_loops",
        "Repeated command failures",
        "Check command prerequisites and stop retries on the same error.",
    ),
    "tool_loops": (
        "medium",
        "failures_loops",
        "Repeated tool failures",
        "Validate tool arguments against the reported error before retrying.",
    ),
    "repeated_errors": (
        "medium",
        "failures_loops",
        "Repeated session errors",
        "Require a change of approach before retrying the same turn error.",
    ),
    "oom_kills": (
        "high",
        "runs_resources",
        "Out-of-memory kills",
        "Reduce worker concurrency before restarting the affected jobs.",
    ),
    "stalled_runs": (
        "medium",
        "runs_resources",
        "Stalled runs",
        "Check whether the run emits a progress signal within its stall timeout.",
    ),
    "failed_runs": (
        "high",
        "runs_resources",
        "Repeated run failures",
        "Check the last successful checkpoint before restarting the run.",
    ),
    "overdue": (
        "low",
        "coordination_ux",
        "Overdue replies",
        "Open the overdue requests and answer or reassign each one.",
    ),
    "refused": (
        "low",
        "coordination_ux",
        "Refused messages",
        "Check peer routing and task ownership before dispatch.",
    ),
    "declined_secrets": (
        "medium",
        "coordination_ux",
        "Repeated secret declines",
        "Confirm access requirements before requesting credentials again.",
    ),
    "client_errors": (
        "medium",
        "coordination_ux",
        "Browser errors",
        "Review client-errors for the failing page and reproduce the error.",
    ),
    "oversized_results": (
        "medium",
        "tooling_gaps",
        "Large tool results",
        "Limit result output to relevant lines and save the full output locally.",
    ),
    "polls": (
        "low",
        "tooling_gaps",
        "Repeated status checks",
        "Replace identical status checks with a Flotilla watch.",
    ),
    "raw_searches": (
        "low",
        "tooling_gaps",
        "Repeated source searches",
        "Try search_code in codebase-memory-mcp for repeated symbol lookups.",
    ),
}


def _signals(row):
    """Emit the dimensions and impact of supported diagnoses."""
    for key, threshold in (
        ("cost_usd", 100),
        ("compacts", 3),
        ("declined_secrets", 2),
        ("failed_compacts", 1),
        ("missing_handoffs", 1),
        ("early_compacts", 1),
        ("oom_kills", 1),
        ("overdue", 1),
        ("refused", 1),
    ):
        if row[key] >= threshold:
            metrics = {key: row[key]}
            if key in ("compacts", "early_compacts"):
                metrics.update(
                    safe_compacts=row["safe_compacts"],
                    native_compacts=row["native_compacts"],
                )
            yield key, {}, metrics
    if row["cache_busts"]:
        yield (
            "cache_busts",
            {},
            {
                "cache_bust_tokens": row["cache_bust_tokens"],
                "cache_busts": row["cache_busts"],
            },
        )
    for source, counts in row["triggers"].items():
        if counts["cold_wake_tokens"]:
            yield (
                "cold_wakes",
                {"trigger": source},
                {
                    "cold_wake_tokens": counts["cold_wake_tokens"],
                    "cold_wakes": counts["cold_wakes"],
                },
            )
    if (
        row["steps"] >= 100
        and row["avg_input_per_step"] >= 100_000
        and not row["compacts"]
    ):
        yield (
            "context",
            {},
            {
                "input_tokens": row["input_tokens"],
                "steps": row["steps"],
                "avg_input_per_step": row["avg_input_per_step"],
            },
        )
    for retry in row.get("retries", []):
        yield (
            retry["kind"],
            {"tool": retry["tool"], "reason": retry["reason"]},
            {"count": retry["count"]},
        )
    for error in row.get("errors", []):
        yield (
            "repeated_errors",
            {"reason": error["reason"]},
            {"count": error["count"]},
        )
    for stall in row.get("stalls", []):
        dimensions = {k: v for k, v in stall.items() if k != "stalled_runs"}
        yield "stalled_runs", dimensions, {"stalled_runs": stall["stalled_runs"]}
    for failure in row.get("run_failures", []):
        if (
            failure["run"] == "[unnamed run]"
            or failure["reason"] == "unclassified failure"
        ):
            continue
        yield (
            "failed_runs",
            {"run": failure["run"], "reason": failure["reason"]},
            {"count": failure["count"]},
        )
    for tool, stats in row["tools"].items():
        if stats["oversized_results"]:
            yield (
                "oversized_results",
                {"tool": tool},
                {
                    "max_bytes": stats["max_bytes"],
                    "oversized_results": stats["oversized_results"],
                },
            )
    if row.get("matching_polls", 0) >= 5:
        yield "polls", {}, {"polls": row["matching_polls"]}
    if row["source_searches"] >= 50 and row["memory_calls"]:
        yield (
            "raw_searches",
            {},
            {
                "source_searches": row["source_searches"],
                "code_searches": row["code_searches"],
            },
        )


REMEDIES = {
    "connection refused": "Verify that the target service is listening before retrying.",
    "out of memory": "Reduce parallelism and measure peak memory before retrying.",
    "permission denied": "Check access to the target resource before retrying.",
    "timeout": "Measure response time and set a bounded retry delay for slow calls.",
    "assertion failure": "Run the first failing test in isolation and compare its expected and actual values.",
    "not found": "Refresh the target and check that the requested item still exists.",
    "file not found": "Verify the working directory and input paths before rerunning.",
    "command not found": "Check that the executable is installed on the runner's PATH.",
    "rate limit": "Wait for the provider's reset time before resuming calls.",
}


TOOL_REMEDIES = {
    (
        "edit_file",
        "not found",
    ): "Read the current file and match the exact text before editing again.",
    (
        "ls",
        "file not found",
    ): "Check the parent directory first. If a file is optional, test for it before listing it.",
}

WAKE_ACTIONS = {
    "user": "Before a long break, save a handoff and use Safe compact if the next request can start with less history.",
    "peer": "Batch peer updates. Enable Cold-Cache Guard in Session settings to hold nonurgent FYIs.",
    "alert": "Review the notices that triggered the wakeups. Cold-Cache Guard can hold routine notices while idle.",
    "session": "Use Cold-Cache Guard to hold routine session notices until the next active turn.",
    "radar": "Review the radar alert filters and remove updates that require no action.",
    "watch": "Narrow the watch condition and reduce repeat notifications.",
    "run": "Review stall timeouts and report progress during long run stages.",
    "delegate": "Group related delegate tasks so their results arrive together.",
    "unknown": "Check the first turn after each long pause before changing wake settings.",
}


def findings(summary, sessions):
    """Group shared causes, keeping every affected session in impact order."""
    groups = defaultdict(list)
    for name, row in sessions.items():
        for kind, dimensions, metrics in _signals(row):
            scope = name if dimensions.get("reason") == "unclassified failure" else None
            groups[kind, scope, tuple(dimensions.items())].append(
                dict(session=name, **metrics)
            )
    if summary["client_errors"] >= 5:
        groups["client_errors", None, ()] = []
    ranked = []
    for (kind, _scope, dimensions), contributors in groups.items():
        if contributors:
            keys = [key for key in contributors[0] if key != "session"]
            totals = {key: sum(c[key] for c in contributors) for key in keys}
            if kind == "failed_runs" and totals["count"] < 3:
                continue
            if kind == "oversized_results":
                totals["max_bytes"] = max(c["max_bytes"] for c in contributors)
            if kind == "context":
                totals["avg_input_per_step"] = round(
                    totals["input_tokens"] / totals["steps"]
                )
            contributors.sort(key=lambda c: -c[keys[0]])
            leader = contributors[0]["session"]
        else:
            leader = "board"
            totals = {"client_errors": summary["client_errors"]}
        severity, category, headline, action = RULES[kind]
        details = dict(dimensions)
        if error := details.get("reason"):
            action = REMEDIES.get(error, action)
        if kind == "cold_wakes":
            action = WAKE_ACTIONS.get(details["trigger"], action)
        if kind in ("command_loops", "tool_loops"):
            tool = details["tool"]
            action = TOOL_REMEDIES.get(
                (tool, error), f"For {tool}, {action[0].lower()}{action[1:]}"
            )
        impact = next(iter(totals.values()))
        item = {
            "kind": kind,
            "session": leader,
            "severity": severity,
            "category": category,
            "headline": headline,
            "recommendation": action,
            "evidence": dict(dimensions, **totals, contributors=contributors),
        }
        ranked.append((("high", "medium", "low").index(severity), -impact, item))
    return [item for _, _, item in sorted(ranked, key=lambda entry: entry[:2])]
