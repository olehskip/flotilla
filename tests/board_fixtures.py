"""Transcript fixtures F and G of specs/flotilla-board.md, and helpers to compare usage numbers."""

from datetime import datetime, timedelta, timezone

MODEL = "claude-opus-5-5"
T0 = "2026-11-15T00:00:00.000Z"


def parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def at(t0: str, seconds: float) -> str:
    """`+N`: t0 plus seconds, in the transcript timestamp form."""
    t = parse_ts(t0) + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def user_prompt(ts, text, sid="s"):
    return {"type": "user", "timestamp": ts, "sessionId": sid, "uuid": f"u-{ts}",
            "message": {"role": "user", "content": text}}


def tool_result(ts, tool_use_id, sid="s"):
    return {"type": "user", "timestamp": ts, "sessionId": sid, "uuid": f"r-{tool_use_id}",
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": "ok"}]}}


def assistant(ts, msg_id, content, usage, model=MODEL, sid="s"):
    return {"type": "assistant", "timestamp": ts, "sessionId": sid, "uuid": f"a-{msg_id}-{ts}",
            "message": {"id": msg_id, "type": "message", "role": "assistant", "model": model,
                        "content": content, "usage": usage}}


def text(t):
    return {"type": "text", "text": t}


def tool_use(uid, name, inp):
    return {"type": "tool_use", "id": uid, "name": name, "input": inp}


def usage(i, o, cw, cr, cw5=None, cw1h=None):
    u = {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr}
    if cw5 is not None:
        u["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1h}
    return u


def fixture_f(t0=T0, sid="s"):
    """Transcript fixture F: records 1-9 with timestamps from t0."""
    p = lambda n: at(t0, n)  # noqa: E731
    return [
        user_prompt(p(0), "list the files", sid),
        assistant(p(5), "a1", [text("I will list them.")], usage(10, 20, 100, 0, 100, 0), sid=sid),
        assistant(p(6), "a1", [tool_use("u1", "Bash", {"command": "ls"})], usage(10, 30, 100, 0, 100, 0), sid=sid),
        tool_result(p(16), "u1", sid),
        assistant(p(20), "b1", [tool_use("u2", "Read", {"file_path": "/a"}), tool_use("u3", "Read", {"file_path": "/b"})],
                  usage(5, 10, 0, 200), sid=sid),
        tool_result(p(21), "u2", sid),
        tool_result(p(23), "u3", sid),
        assistant(p(30), "c1", [text("done")], usage(1, 5, 0, 0), sid=sid),
        user_prompt(p(100), "thanks", sid),
    ]


def usage_f(t0=T0):
    """flotilla-board D1 (+ night D2 by_day): transcript_usage of fixture F, all on the UTC day of t0."""
    tokens = {"input": 16, "output": 45, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 200}
    by_day = {t0[:10]: {"busy_s": 31.0, "model_s": 17.0, "tools_s": 14.0, "tokens": tokens, "cost_usd": 0.001504}}
    return {"wall_s": 100.0, "model_s": 17.0, "tools_s": 14.0, "busy_s": 31.0,
            "tools": {"Bash": {"calls": 1, "seconds": 10.0}, "Read": {"calls": 2, "seconds": 4.0}},
            "slowest": [{"tool": "Bash", "seconds": 10.0, "at": at(t0, 6)},
                        {"tool": "Read", "seconds": 3.0, "at": at(t0, 20)},
                        {"tool": "Read", "seconds": 1.0, "at": at(t0, 20)}],
            "tokens": tokens,
            "by_model": {MODEL: {**tokens, "cost_usd": 0.001504}},
            "cost_usd": 0.001504,
            "by_day": by_day}


ZERO_TOKENS = {"input": 0, "output": 0, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0}
ZERO_USAGE = {"wall_s": 0, "model_s": 0, "tools_s": 0, "busy_s": 0, "tools": {}, "slowest": [],
              "tokens": ZERO_TOKENS, "by_model": {}, "cost_usd": 0, "by_day": {}}


def subagent(t0, start, model_s, prompt, msg_id, sid="s"):
    """A subagent transcript: one prompt at +start, one text answer model_s later using 2 input and 3 output tokens."""
    return [user_prompt(at(t0, start), prompt, sid),
            assistant(at(t0, start + model_s), msg_id, [text("answer")], usage(2, 3, 0, 0), sid=sid)]


def usage_subagent(model_s, day=T0[:10]):
    """transcript_usage of subagent(...): 2 input + 3 output tokens on claude-opus-5-5 cost 0.000068."""
    tokens = {"input": 2, "output": 3, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0}
    by_day = {day: {"busy_s": float(model_s), "model_s": float(model_s), "tools_s": 0.0, "tokens": tokens,
                    "cost_usd": 0.000068}}
    return {"by_day": by_day, "wall_s": float(model_s), "model_s": float(model_s), "tools_s": 0.0, "busy_s": float(model_s),
            "tools": {}, "slowest": [], "tokens": tokens,
            "by_model": {MODEL: {**tokens, "cost_usd": 0.000068}}, "cost_usd": 0.000068}


LONG_PROMPT = "review the parser " + "x" * 140  # 158 characters


def session_with_subagents_expected(t0=T0):
    """D5 for F as the main transcript plus subagents aaa (first record +200) and bbb (+150): bbb comes first."""
    total_tokens = {"input": 20, "output": 51, "cache_write_5m": 100, "cache_write_1h": 0, "cache_read": 200}
    return {
        "session": usage_f(t0),
        "subagents": [
            {"id": "bbb", "description": LONG_PROMPT[:120], **usage_subagent(2, t0[:10])},
            {"id": "aaa", "description": "check the tests", **usage_subagent(10, t0[:10])},
        ],
        "total": {"wall_s": 112.0, "model_s": 29.0, "tools_s": 14.0, "busy_s": 43.0,
                  "tools": {"Bash": {"calls": 1, "seconds": 10.0}, "Read": {"calls": 2, "seconds": 4.0}},
                  "slowest": usage_f(t0)["slowest"],
                  "tokens": total_tokens,
                  "by_model": {MODEL: {**total_tokens, "cost_usd": 0.00164}},
                  "cost_usd": 0.00164,
                  "by_day": {t0[:10]: {"busy_s": 43.0, "model_s": 29.0, "tools_s": 14.0, "tokens": total_tokens,
                                       "cost_usd": 0.00164}}},
    }


def subagent_files(t0=T0, sid="s"):
    """{subagent id: records} for session_with_subagents_expected."""
    return {"aaa": subagent(t0, 200, 10, "check the tests", "sa1", sid),
            "bbb": subagent(t0, 150, 2, LONG_PROMPT, "sb1", sid)}


def rounded(value):
    """Round every float in a nested structure to 6 decimals, so sums like 0.001504 + 0.000136 compare exactly."""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [rounded(v) for v in value]
    return value


# ---- fixture G and message records

def cross_session(from_attr, from_name, body, order=("from", "hop-chain", "from-name", "from-mode")):
    attrs = {"from": from_attr, "hop-chain": "e80e", "from-name": from_name, "from-mode": "bypass"}
    head = " ".join(f'{k}="{attrs[k]}"' for k in order)
    return f"<cross-session-message {head}>\n{body}\n</cross-session-message>"


def queue_op(ts, operation, content, sid="s"):
    return {"type": "queue-operation", "operation": operation, "timestamp": ts, "sessionId": sid, "content": content}


def send_message(ts, inp, msg_id=None, sid="s"):
    uid = f"toolu_{ts}"
    return assistant(ts, msg_id or f"m-{ts}", [tool_use(uid, "SendMessage", inp)], usage(1, 1, 0, 0), sid=sid)


def incoming(ts, pid, from_name, body, sid="s"):
    """An enqueue record of a cross-session message from the session with this pid."""
    return queue_op(ts, "enqueue", cross_session(f"uds:/run/user/1000/cc-socks/{pid}.sock", from_name, body), sid)


G_IN = cross_session("uds:/run/user/1000/cc-socks/4064136.sock", "acme-app-081126", "please review MR 19")


def fixture_g(t0=T0):
    p = lambda n: at(t0, n)  # noqa: E731
    return [
        queue_op(p(0), "enqueue", G_IN),
        queue_op(p(1), "remove", G_IN),
        queue_op(p(2), "enqueue", "a line the user typed while busy"),
        send_message(p(40), {"to": "acme-app-081126", "summary": "review done", "message": "two findings"}),
        send_message(p(50), {"to": "a044fd2d1e477355e", "message": "check the fix", "recipient_kind": "agent"}),
        queue_op(p(0), "enqueue", G_IN),
    ]
