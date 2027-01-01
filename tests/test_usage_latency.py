"""Regression coverage for usage publication across switched conversations."""

from types import SimpleNamespace

from board_fixtures import T0, assistant, at, text, tool_result, tool_use, usage
from flotilla.lifecycle.transcripts import Transcript, transcript_view
from flotilla.server import Config, Server
from flotilla.usage.usage import UsageCounter
from test_auto_reload import _session_new


def _server(home, switched=True):
    """Create an isolated session with two restored conversations or two switches."""
    home.mkdir()
    server = Server(
        Config(home=home, claude_home=home, harness=None, port=0, bind="127.0.0.1", frontend_dist=home)
    )
    log = server.log
    log.append(_session_new("worker", "owner", "a"))
    log.conversations["worker"] = ["a", "b"]
    log.session_ids["worker"] = "b"
    if switched:
        log.conversations["worker"].append("c")
        log.session_ids["worker"] = "c"
        log.conversation_drivers.update(a="claude", b="codex", c="claude")
        log.driver_switches["owner"] = [
            {"from_driver": "claude", "driver": "codex", "ts": at(T0, 10)},
            {"from_driver": "codex", "driver": "claude", "ts": at(T0, 20)},
        ]
        log.board["delegates"]["d1"] = {"started": at(T0, 15)}
    return server


def _reply(key, tokens, second=1, content=None):
    """Charge ten dollars per million input tokens regardless of model defaults."""
    counts = dict(usage(tokens, 0, 0, 0), rates={"input": 10})
    return assistant(at(T0, second), key, content or [text(key)], counts)


def _counter(*records):
    """Feed synthetic records to a real usage counter."""
    counter = UsageCounter()
    for record in records:
        counter.add(record)
    return counter


def _part(*records, delegate=None):
    """Represent a newly published conversation with its own result identity."""
    subs = {} if delegate is None else {"d1": SimpleNamespace(usage=delegate)}
    return SimpleNamespace(main=SimpleNamespace(usage=_counter(*records)), subagents=subs, usage={})


def _publish(server, parts):
    """Collect both visible results and the counters used by stats and limits."""
    server.transcripts.update(parts)
    counters = {}
    for driver in [None, *server.conversation_providers("worker")]:
        server.merge_usage("worker", server.conversation_transcripts("worker", driver), driver)
        main, subs = server.usage_counters("worker", driver)
        counters[driver] = vars(main), {key: vars(value) for key, value in subs.items()}
    return server.cached_usage("worker"), server.cached_driver_usage("worker"), counters


def test_switched_append_and_replacements_match_cold_usage(tmp_path):
    """D1, D3. Attribute shared delegates at start and invalidate changed views."""
    server = _server(tmp_path / "warm")
    delegate = _counter(_reply("d", 40, 15))
    parts = {
        "a": _part(_reply("a", 10), delegate=delegate),
        "b": _part(_reply("b", 20, 11), delegate=delegate),
        "c": _part(_reply("c", 30, 21), delegate=delegate),
    }
    _, before, _ = _publish(server, parts)
    parts["c"] = _part(_reply("c", 30, 21), _reply("new", 50, 22), delegate=delegate)
    warm = _publish(server, parts)
    assert warm == _publish(_server(tmp_path / "append"), parts)
    combined, providers, _ = warm
    assert providers["codex"] == before["codex"]
    assert providers["codex"]["total"]["cost_usd"] == 0.0006
    assert providers["claude"]["total"]["cost_usd"] == 0.0009
    assert providers["claude"]["subagents"] == []
    assert [sub["id"] for sub in combined["subagents"]] == ["d1"]
    assert combined["total"]["cost_usd"] == 0.0015

    parts["a"] = _part(_reply("a", 80), delegate=delegate)
    replaced = _publish(server, parts)
    assert replaced == _publish(_server(tmp_path / "replace"), parts)
    assert replaced[0]["total"]["tokens"]["input"] == 220

    changed = _counter(_reply("d", 90, 15))
    parts = {
        key: SimpleNamespace(main=p.main, subagents={"d1": SimpleNamespace(usage=changed)}, usage={})
        for key, p in parts.items()
    }
    updated = _publish(server, parts)
    assert updated == _publish(_server(tmp_path / "delegate"), parts)
    assert updated[1]["codex"]["total"]["tokens"]["input"] == 110
    assert _publish(server, parts) == updated


def test_restored_ids_keep_first_charge_and_duration(tmp_path):
    """D2. Keep the first IDs and the latest distinct message's usage."""
    server = _server(tmp_path / "warm", switched=False)
    call = [tool_use("t", "Read", {})]
    parts = {
        "a": _part(_reply("same", 10, 1, call), tool_result(at(T0, 3), "t")),
        "b": _part(_reply("same", 80, 5, call), tool_result(at(T0, 12), "t")),
    }
    _publish(server, parts)
    latest = _reply("new", 20, 13)
    parts["b"] = _part(_reply("same", 80, 5, call), tool_result(at(T0, 12), "t"), latest)
    warm = _publish(server, parts)
    assert warm == _publish(_server(tmp_path / "cold", switched=False), parts)
    total = warm[0]["total"]
    assert total["tokens"]["input"] == 30
    assert total["cost_usd"] == 0.0003
    assert total["tools"] == {"Read": {"calls": 1, "seconds": 2}}
    assert warm[2][None][0]["last_usage"] == _counter(latest).last_usage


def test_published_charges_survive_reader_updates(tmp_path):
    """D3. A reader changing a message charge leaves the published snapshot intact."""
    reader = Transcript(tmp_path / "delegate.jsonl")
    reader.usage.add(_reply("same", 10))
    view = transcript_view(reader, None)
    reader.usage.add(_reply("same", 80, 2))
    assert view.usage.result()["cost_usd"] == 0.0001
    assert reader.usage.result()["cost_usd"] == 0.0008


def test_main_append_does_not_rescan_unchanged_delegate(tmp_path):
    """D4. Detect full delegate message traversal without a clock threshold."""
    class Messages(dict):
        """Count full message scans during synchronous publication."""

        scans = 0

        def items(self):
            """Record a request for all messages."""
            self.scans += 1
            return super().items()

    server = _server(tmp_path / "warm")
    server.log.board["delegates"]["d1"]["started"] = at(T0, 21)
    delegate = _counter(*(_reply(str(i), 10, 22 + i) for i in range(20)))
    messages = delegate.messages = Messages(delegate.messages)
    parts = {key: _part(_reply(key, 1), delegate=delegate) for key in "abc"}
    _publish(server, parts)
    messages.scans = 0
    parts["c"] = _part(_reply("c", 1), _reply("append", 2, 45), delegate=delegate)
    combined, providers, _ = _publish(server, parts)
    assert messages.scans == 0
    assert combined["total"]["tokens"]["input"] == 205
    assert providers["claude"]["total"]["tokens"]["input"] == 204
